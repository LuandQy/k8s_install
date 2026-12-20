#!/usr/bin/env bash
# 只读本地部署状态查询，不加载现场 Bash 配置，不探测远程节点。
# 状态记录不是实时健康检查；无权读取或记录损坏时返回非零并明确提示未知。

status_read_error() {
    printf '状态未知：无法读取 %s（权限不足、路径不可访问或记录类型异常）；请由有权限的管理员核对原配置和记录，不要据此首装或删除数据。\n' "$1" >&2
}

status_readable_path() {
    local path="$1" kind="$2" parent current i
    local -a ancestors=()
    if [ -z "$path" ] || [[ "$path" = *$'\n'* ]]; then status_read_error "$path"; return 2; fi
    [[ "$path" = /* ]] || path="$PWD/$path"
    current="$path"
    while :; do
        ancestors+=("$current")
        parent=$(dirname -- "$current")
        [ "$parent" != "$current" ] || break
        current="$parent"
    done
    for ((i=${#ancestors[@]}-1; i>=0; i--)); do
        current="${ancestors[i]}"
        if [ ! -e "$current" ]; then
            if [ -L "$current" ]; then status_read_error "$current"; return 2; fi
            return 1
        fi
        if [ "$i" -gt 0 ]; then
            if [ ! -d "$current" ] || [ ! -x "$current" ]; then status_read_error "$current"; return 2; fi
        elif [ "$kind" = dir ]; then
            if [ ! -d "$current" ] || [ ! -r "$current" ] || [ ! -x "$current" ]; then status_read_error "$current"; return 2; fi
        elif [ ! -f "$current" ] || [ ! -r "$current" ]; then
            status_read_error "$current"; return 2
        fi
    done
    return 0
}

deployment_status() {
    local config="$1" base record status found=false readable=true rc line file
    printf '\n=== 本地部署记录（实时健康请使用 verify）===\n'
    if status_readable_path "$config" file; then
        printf '现场配置：%s\n' "$config"
    else
        rc=$?
        if [ "$rc" -eq 1 ]; then printf '现场配置：尚未生成\n'; else readable=false; fi
    fi
    # Do not source env. Default enumeration must check read/search permission
    # before globbing; a literal unmatched glob is not evidence of absence.
    local -a records=() receipt_status=()
    if [ -n "${STATUS_STATE_DIR:-}" ]; then
        records=("$STATUS_STATE_DIR" "${STATUS_STATE_DIR}.deployment" "${STATUS_STATE_DIR}.harbor.deployment" "${STATUS_STATE_DIR}.expansion" "${STATUS_STATE_DIR}.workflow")
        [ ! -e "${STATUS_STATE_DIR}.state.json" ] || records+=("${STATUS_STATE_DIR}.state.json")
    else
        if status_readable_path "$ROOT/runtime/cli" dir; then
            records+=("$ROOT"/runtime/cli/*/state*)
        else
            rc=$?; [ "$rc" -ne 2 ] || readable=false
        fi
        if [ -e "$ROOT/state" ] || [ -L "$ROOT/state" ]; then
            if status_readable_path "$ROOT/state" dir; then
                records+=("$ROOT"/state/*)
            else
                rc=$?; [ "$rc" -ne 2 ] || readable=false
            fi
        fi
        local web_cluster_root="${RISE_WEB_EXECUTOR_DATA_DIR:-$ROOT/runtime/web-executor}/cluster"
        if [ -d "$web_cluster_root" ] && [ -r "$web_cluster_root" ] && [ -x "$web_cluster_root" ] && status_readable_path "$web_cluster_root" dir; then
            records+=("$web_cluster_root"/*/state*)
        fi
        if [ -z "${RISE_WEB_EXECUTOR_DATA_DIR:-}" ]; then
            local legacy_dir legacy_web_cluster_root
            for legacy_dir in "$ROOT/logs/web-executor" "/var/lib/rise-web-executor"; do
                legacy_web_cluster_root="$legacy_dir/cluster"
                if [ -d "$legacy_web_cluster_root" ] && [ -r "$legacy_web_cluster_root" ] && [ -x "$legacy_web_cluster_root" ] && status_readable_path "$legacy_web_cluster_root" dir; then
                    records+=("$legacy_web_cluster_root"/*/state*)
                fi
            done
        fi
    fi
    for record in "${records[@]}"; do
        if ! [ -e "$record" ] && ! [ -L "$record" ] && [ -z "${STATUS_STATE_DIR:-}" ]; then continue; fi
        base=$(basename "$record")
        case "$base" in
            *.lock) continue;;
            *.state.json)
                if status_readable_path "$record" file; then
                    found=true
                    local st_summary lock_label='未锁定' st_dir_base="${record%.state.json}"
                    if command -v python3 >/dev/null 2>&1 && [ -f "$ROOT/lib/state_store.py" ]; then
                        if PYTHONDONTWRITEBYTECODE=1 python3 "$ROOT/lib/state_store.py" lock-status --state-dir "$st_dir_base" 2>/dev/null | grep -q '"locked": true'; then
                            lock_label='执行中'
                        fi
                    fi
                    if st_summary=$(jq -er 'select(type=="object" and .schema==1) | "lifecycle=\(.lifecycle // "unknown")，操作=\(.active_op.op // .last_op.op // "-")，状态=\(.active_op.stage // .last_op.state // "-")"' "$record" 2>/dev/null); then
                        printf '统一状态：%s（%s，锁=%s）\n' "$record" "$st_summary" "$lock_label"
                    else
                        status_read_error "$record"; readable=false
                    fi
                else
                    rc=$?; [ "$rc" -ne 2 ] || readable=false
                fi
                continue;;
        esac
        if status_readable_path "$record" dir; then :; else
            rc=$?; [ "$rc" -ne 2 ] || readable=false; continue
        fi
        case "$base" in
            *.workflow)
                found=true
                printf '分步记录：%s\n' "$record"
                for step in access prepare deps services-init services-verify harbor-install harbor-projects images-import images-verify k8s-install node-images-verify cluster-verify ledger; do
                    file="$record/$step.json"
                    if status_readable_path "$file" file; then
                        if line=$(jq -er 'select(type=="object" and (.stage|type=="string") and (.status|type=="string") and (.run|type=="string")) | [.stage,.status,.run]|join(" | ")' "$file" 2>/dev/null); then printf '%s\n' "$line"
                        else status_read_error "$file"; readable=false; fi
                    else rc=$?; [ "$rc" -ne 2 ] || readable=false; fi
                done;;
            *.expansion)
                found=true
                printf '未完成扩容：%s\n需人工核对运行记录和全部节点；不能直接续跑安装或删除。\n' "$record";;
            *.deployment)
                found=true
                if status_readable_path "$record/status" file; then
                    # Read at most two lines so a valid first value cannot hide
                    # a trailing corrupt value; writers create exactly one line.
                    if mapfile -t -n 2 receipt_status < "$record/status" 2>/dev/null; then
                        status=unknown
                        [ "${#receipt_status[@]}" -ne 1 ] || status="${receipt_status[0]}"
                    else
                        status_read_error "$record/status"; readable=false; status=unknown
                    fi
                else
                    rc=$?; [ "$rc" -ne 1 ] || status_read_error "$record/status"
                    readable=false; status=unknown
                fi
                case "$status" in
                    complete) status='已完成（需 verify 确认当前健康）';;
                    reset) status='已删除 K8s/etcd，可选择重新部署';;
                    running|interrupted) status='部署未完成；请先核对日志和现场，再选择对应维护操作';;
                    *)
                        printf '状态未知：部署状态记录为空、无法读取或值无效：%s；请核对原始回执，不能据此继续部署。\n' "$record/status" >&2
                        readable=false
                        status='状态未知；需人工核对原始回执';;
                esac
                printf '%s：%s\n记录位置：%s\n' "$base" "$status" "$record"
                if status_readable_path "$record/last-run" file; then
                    if line=$(head -n 1 "$record/last-run" 2>/dev/null); then printf '最近运行：%s\n' "$line"
                    else status_read_error "$record/last-run"; readable=false; fi
                else rc=$?; [ "$rc" -ne 2 ] || readable=false; fi;;
            *)
                if status_readable_path "$record/identity.json" file; then
                    found=true; printf '%s：已有受管集群记录\n' "$record"
                else rc=$?; [ "$rc" -ne 2 ] || readable=false; fi;;
        esac
    done
    if ! deployment_preparation_status "$config"; then readable=false; fi
    if [ "$found" = false ] && [ "$readable" = true ]; then
        printf '尚未发现部署记录；如使用自定义 STATE_DIR，请加 --state-dir 路径。此结果不代表现场没有集群或数据。\n'
    fi
    printf '提示：部署后请保留 cluster-vars.env、state/ 和 logs/。\n\n'
    [ "$readable" = true ]
}

deployment_preparation_status() (
    local config="$1" source index effective status rc source_digest effective_digest
    if status_readable_path "$config" file; then :; else
        rc=$?; [ "$rc" -eq 1 ] && return 0; return 1
    fi
    . "$ROOT/lib/prepared-config.sh"
    if ! source=$(prepared_source_path "$config" 2>/dev/null); then status_read_error "$config"; return 1; fi
    if ! index=$(prepared_index_path "$source"); then status_read_error "$ROOT/state/prepared"; return 1; fi
    if status_readable_path "$index" file; then :; else
        rc=$?
        if [ "$rc" -eq 1 ]; then
            printf '当前配置：尚无初始化记录；是否可首装仍须核对现有集群、数据和全部回执。\n'; return 0
        fi
        return 1
    fi
    if ! command -v jq >/dev/null 2>&1; then printf '准备记录状态未知：需安装 jq 后查看；未判断是否完成。\n' >&2; return 1; fi
    if ! jq -e --arg source "$source" '.version==1 and .source==$source' "$index" >/dev/null 2>&1; then
        printf '准备记录状态未知：索引损坏或无法读取，请核对原运行记录。\n' >&2; return 1
    fi
    if ! status=$(jq -r '.status // "complete"' "$index" 2>/dev/null); then status_read_error "$index"; return 1; fi
    if [ "$status" = pending ]; then
        printf '当前配置：初始化未完成；核对日志与实际挂载后执行完整 init。\n运行记录：%s\n' "$(jq -r '.run // "未知"' "$index")"
        return
    fi
    if ! effective=$(jq -r '.effective // empty' "$index" 2>/dev/null); then status_read_error "$index"; return 1; fi
    if status_readable_path "$effective" file; then :; else
        rc=$?
        if [ "$rc" -eq 1 ]; then printf '准备记录已失效：生效快照丢失；先核对记录，已有集群走维护或扩容。\n'; fi
        return 1
    fi
    if ! source_digest=$(sha256_file "$source") || ! effective_digest=$(sha256_file "$effective"); then
        status_read_error "$source / $effective"; return 1
    fi
    if [ "$status" != complete ] ||
       [ "$source_digest" != "$(jq -r .source_sha256 "$index")" ] ||
       [ "$effective_digest" != "$(jq -r .effective_sha256 "$index")" ]; then
        printf '准备记录已失效：配置或快照变化/丢失；先核对记录，已有集群走维护或扩容。\n'; return 1
    fi
    printf '准备阶段：初始化已完成，可安装（仅适用于尚未部署的集群；已有回执以回执状态为准）。\n组件范围：%s\n生效配置：%s\n' "$(jq -r .components "$index")" "$effective"
)
