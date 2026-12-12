#!/usr/bin/env bash
# 全量频道维护或仅更新节目单；所有路径均可迁移。
set -euo pipefail

usage() {
    cat <<'HELP'
用法: update_iptv.sh [--rescan] [频道检测参数...]
      update_iptv.sh --epg-only
      update_iptv.sh --check-epg
      update_iptv.sh --help

默认同步 origin/master，仅从上游导入指定数据，随后检测、生成并推送播放列表。
--check-epg 只读检查本地节目单，过期、即将过期或覆盖不足时告警并返回非零。
--epg-only  仅取上游 epg.xml，验证节目时效后更新、提交和推送；不检测频道、不重启服务。
--rescan    忽略探测缓存，重新检测全部频道。
其余参数传给 scripts/test_streams.py，可用该脚本的 --help 查看。
仓库及输出目录请用下方环境变量设置；本入口不接受 --repo 或 --output-dir。

环境变量:
  IPTV_REPO_DIR  数据仓库路径，默认本脚本的上级目录
  IPTV_WORK_DIR  缓存和检测结果目录，默认数据仓库的上级目录
  IPTV_ROUTER    rtp2httpd 所在 SSH 主机，默认 10.220.10.1
  IPTV_RESTART   完整更新后是否重启 rtp2httpd，默认 never，可选 always

两种更新模式共用非阻塞锁，已有更新运行时返回非零。
同步或频道检测失败会停止发布；EPG 验证失败会保留原节目单并告警，频道照常更新。
仓库必须在 master 分支且没有已跟踪文件的改动。
HELP
}

EPG_ONLY=0
CHECK_EPG=0
PROBE_ARGS=()
for arg in "$@"; do
    case "$arg" in
        --help|-h) usage; exit 0 ;;
        --epg-only) EPG_ONLY=1 ;;
        --check-epg) CHECK_EPG=1 ;;
        --repo|--repo=*|--output-dir|--output-dir=*)
            echo "错误: 请使用 IPTV_REPO_DIR / IPTV_WORK_DIR 环境变量设置目录，不能传入 $arg。" >&2
            exit 2
            ;;
        *) PROBE_ARGS+=("$arg") ;;
    esac
done
if (( (EPG_ONLY || CHECK_EPG) && $# != 1 )); then
    echo "错误: --epg-only 和 --check-epg 必须单独使用。" >&2
    exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${IPTV_REPO_DIR:-$(dirname -- "$SCRIPT_DIR")}"
REPO_DIR="$(cd -- "$REPO_DIR" && pwd)"
if (( CHECK_EPG )); then
    if status="$(python3 "${SCRIPT_DIR}/update_epg.py" --check "${REPO_DIR}/epg.xml" 2>&1)"; then
        echo "$status"
        exit 0
    fi
    echo "$status" >&2
    if [[ -S /dev/log ]] && command -v logger >/dev/null; then
        logger -t gdiptv -p user.warning -- "$status" || true
    fi
    exit 1
fi
RESTART="${IPTV_RESTART:-never}"
if [[ "$RESTART" != never && "$RESTART" != always ]]; then
    echo "错误: IPTV_RESTART 仅支持 never 或 always。" >&2
    exit 2
fi
WORK_DIR="${IPTV_WORK_DIR:-$(dirname -- "$REPO_DIR")}"
UPSTREAM_URL="https://github.com/Tzwcard/ChinaTelecom-GuangdongIPTV-RTP-List.git"
ROUTER="${IPTV_ROUTER:-10.220.10.1}"
mkdir -p -- "$WORK_DIR"
WORK_DIR="$(cd -- "$WORK_DIR" && pwd)"
cd -- "$REPO_DIR"

# 锁绑定仓库而非输出目录，避免不同环境变量导致并发修改同一仓库。
GIT_COMMON_DIR="$(git rev-parse --git-common-dir)"
exec 9>"${GIT_COMMON_DIR}/iptv-update.lock"
if ! flock -n 9; then
    echo "错误: 已有 IPTV 更新任务正在运行，本次退出。" >&2
    exit 1
fi

EPG_WARNING=0
STAGE="$(mktemp -d "${WORK_DIR}/.iptv-stage.XXXXXX")"
trap 'rm -rf -- "$STAGE"' EXIT

echo "[任务] $(date '+%Y-%m-%d %H:%M:%S %z') 开始 IPTV 更新（EPG-only=$EPG_ONLY）"

if [[ "$(git symbolic-ref --quiet --short HEAD)" != master ]]; then
    echo "错误: 请在 master 分支执行更新。" >&2
    exit 1
fi
if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "错误: 仓库存在已跟踪文件的未提交或暂存改动，请先处理后再更新。" >&2
    exit 1
fi
for state in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-merge rebase-apply; do
    if [[ -e "$(git rev-parse --git-path "$state")" ]]; then
        echo "错误: 仓库存在未完成的 Git 操作 ($state)，请先处理。" >&2
        exit 1
    fi
done

git remote get-url origin >/dev/null
if ! git remote get-url upstream >/dev/null 2>&1; then
    git remote add upstream "$UPSTREAM_URL"
fi

push_if_ahead() {
    # 即使播放列表未改变，同步上游产生的提交、上次推送失败留下的提交仍需发布。
    if ! git show-ref --verify --quiet refs/remotes/origin/master ||
        [[ "$(git rev-list --count origin/master..HEAD)" -gt 0 ]]; then
        git push origin master
        echo "  推送成功"
    else
        echo "  没有待推送的提交"
    fi
}

publish() {
    local summary="$1"
    shift
    # 检测需要数分钟，发布前再次检查，避免覆盖期间产生的本地修改。
    if ! git diff --quiet || ! git diff --cached --quiet ||
        [[ -n "$(git ls-files --others -- "$@")" ]]; then
        echo "错误: 仓库存在本地改动或待发布路径被未跟踪文件占用，停止发布。" >&2
        exit 1
    fi
    # 仅将通过检查的文件加入索引。探测失败时工作树和索引均未变更。
    git --work-tree="$STAGE" add -- "$@"
    if ! git diff --cached --quiet; then
        if ! git --work-tree="$STAGE" commit -m "$summary $(date '+%Y-%m-%d %H:%M')" \
            -m "Upstream: $UPSTREAM_REV" -- "$@"; then
            git restore --staged -- "$@"
            exit 1
        fi
        git restore --worktree -- "$@"
    else
        echo "  发布文件无变化"
    fi
    push_if_ahead
}

CHANNEL_FILES=(GuangdongIPTV_rtp_all.m3u GuangdongIPTV_rtp_ext.txt IPTV.json)
if (( ! EPG_ONLY )); then
    echo "[1/4] 同步频道数据仓库..."
    git fetch origin master
    git merge --ff-only origin/master
fi
# 固定一次抓取的提交，只从普通 blob 提取白名单数据，不合并上游提交或执行其代码。
git fetch upstream master --no-tags --no-recurse-submodules
UPSTREAM_REV="$(git rev-parse --verify 'FETCH_HEAD^{commit}')"
echo "上游数据版本: $UPSTREAM_REV"
IMPORT=(python3 "${SCRIPT_DIR}/import_upstream.py" "$UPSTREAM_REV")
if (( ! EPG_ONLY )); then
    "${IMPORT[@]}" "$STAGE" "${CHANNEL_FILES[@]}"
    for file in README.md iptv-epg.m3u; do
        if [[ -f "$file" && ! -L "$file" ]]; then
            cp -- "$file" "$STAGE/"
        fi
    done
fi

echo "[EPG] 独立验证上游节目单..."
mkdir -- "$STAGE/candidate"
if [[ -f epg.xml && ! -L epg.xml ]]; then
    cp -- epg.xml "$STAGE/"
fi
if "${IMPORT[@]}" "$STAGE/candidate" epg.xml &&
    python3 "${SCRIPT_DIR}/update_epg.py" "$STAGE/candidate/epg.xml" "$STAGE/epg.xml"; then
    if (( EPG_ONLY )); then
        publish "更新 EPG 节目单" epg.xml
        echo "节目单更新完成。"
        exit 0
    fi
else
    if (( EPG_ONLY )); then
        exit 1
    fi
    EPG_WARNING=1
    echo "告警: 上游 EPG 更新失败，保留原节目单，继续频道检测与发布。" >&2
    python3 "${SCRIPT_DIR}/update_epg.py" --check "${REPO_DIR}/epg.xml" || true
fi

echo "[2/4] 检测频道并生成播放列表..."
# 固定目录放在最后，连 argparse 允许的参数缩写也不能覆盖编排层的目录。
python3 "${SCRIPT_DIR}/test_streams.py" "${PROBE_ARGS[@]}" --repo "$STAGE" --output-dir "$WORK_DIR"

# 检测进程必须成功且全部文件存在，才开始复制发布文件。
OUTPUTS=(result.m3u result_all.m3u result_epg.m3u result_all_epg.m3u)
PLAYLISTS=(iptv.m3u iptv-all.m3u iptv-epg.m3u iptv-all-epg.m3u)
for output in "${OUTPUTS[@]}"; do
    if [[ ! -s "${WORK_DIR}/${output}" ]]; then
        echo "错误: 检测结果缺失或为空: $output，停止发布。" >&2
        exit 1
    fi
done
for i in "${!OUTPUTS[@]}"; do
    cp -- "${WORK_DIR}/${OUTPUTS[$i]}" "${STAGE}/${PLAYLISTS[$i]}"
done

echo "[3/4] 提交并推送更新..."
PUBLISH_FILES=("${CHANNEL_FILES[@]}" "${PLAYLISTS[@]}")
if [[ -f "$STAGE/README.md" ]]; then
    PUBLISH_FILES+=(README.md)
fi
if (( ! EPG_WARNING )); then
    PUBLISH_FILES+=(epg.xml)
fi
publish "更新 IPTV 播放列表" "${PUBLISH_FILES[@]}"

if [[ "$RESTART" == always ]]; then
    echo "[4/4] 重启 rtp2httpd..."
    if ! timeout 30s ssh -o BatchMode=yes -o ConnectTimeout=10 "$ROUTER" /etc/init.d/rtp2httpd restart; then
        echo "告警: 频道发布流程已完成，无法确认 rtp2httpd 重启成功，请检查网关。" >&2
    fi
else
    echo "[4/4] 跳过 rtp2httpd 重启。"
fi
if (( EPG_WARNING )); then
    echo "频道更新完成，告警: EPG 未更新，请检查上游及本地节目单有效期。"
else
    echo "更新完成。"
fi
