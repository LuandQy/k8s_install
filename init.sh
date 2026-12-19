#!/usr/bin/env bash
# SSH, storage and kernel preparation. Does not install Kubernetes.
set -euo pipefail
ORIG_ARGS=("$@")
. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"
# 扩容子流程始终保留人工恢复提示，其他入口按各自操作提供建议。
[ "${RECOVERY_CONTEXT:-}" = expansion ] || RECOVERY_CONTEXT=init
export RECOVERY_CONTEXT
. "$ROOT/lib/disks.sh"
. "$ROOT/lib/artifact.sh"
. "$ROOT/lib/access.sh"
. "$ROOT/lib/prepared-config.sh"
. "$ROOT/lib/progress.sh"
. "$ROOT/lib/render.sh"
. "$ROOT/lib/kk-ops.sh"
check_storage_path_noninteractive() {
    local mode="$1" path="$NODE_DATA"
    node_run "$ROOT/node_scripts/storage-path-check.sh" "$mode" "$path" ||
        die "$NODE_NAME 数据目录检查失败（mode=$mode, path=$path）"
    NODE_DATA="${path%/}"
}
assert_format_authorized() {
    [ "${RISE_ALLOW_FORMAT:-false}" = true ] && [ "${RISE_CONFIRM_CLUSTER:-}" = "$CLUSTER_NAME" ] ||
        die '未授权磁盘格式化：非交互 format/auto 策略必须显式传入 --allow-format --confirm-cluster <集群名>'
}
stage=all
if [ "$#" -gt 0 ] && [[ "$1" != -* ]]; then stage="$1";shift;fi
env_file="$ROOT/cluster-vars.env"
RISE_ALLOW_FORMAT="${RISE_ALLOW_FORMAT:-false}"
RISE_CONFIRM_CLUSTER="${RISE_CONFIRM_CLUSTER:-}"
while [ "$#" -gt 0 ]; do
    case "$1" in --env|--output|--confirm-cluster) [ "$#" -ge 2 ] || die "$1 需要参数值";; esac
    case "$1" in
        --env) env_file="$2";shift 2;;
        --output) RUN_DIR="$2";shift 2;;
        --allow-format) RISE_ALLOW_FORMAT=true;shift;;
        --confirm-cluster) RISE_CONFIRM_CLUSTER="$2";shift 2;;
        --non-interactive) shift;;
        -h|--help) printf '%s\n' '用法: init.sh {keys|storage|kernel|all} [--env 文件] [--output 新目录] [--allow-format --confirm-cluster 集群名]' '准备节点 SSH 免密、数据盘存储与内核参数（纯非交互）。'; exit 0;;
        *) die '用法: init.sh {keys|storage|kernel|all} --env 文件';;
    esac
done
case "$stage" in keys|storage|kernel|all) ;; *) die '初始化阶段无效';; esac
NONINTERACTIVE=true
export NONINTERACTIVE RISE_ALLOW_FORMAT RISE_CONFIRM_CLUSTER
ensure_root bash "$ROOT/init.sh" "${ORIG_ARGS[@]}"
load_env "$env_file"
# 记录初始化开始时的用户配置摘要，防止执行期间被改写后错误绑定快照。
initial_source_sha=$(sha256_file "$ENV_FILE")
ERROR_PHASE="初始化前置检查"
linux_root; controller_lock; new_run
assert_no_pending_expansion
preflight_artifact
# worker 扩容只准备新节点，不改变原集群配置的准备索引。
# 其他初始化（包括单阶段）必须先作废旧成功标记，失败时保持 pending。
if [ "$VALIDATION_SCOPE" = cluster ]; then prepared_invalidate "$ENV_FILE"; fi
full_nodes="$NODES"
if [ "${DELIVERY_ACCESS_READY:-false}" != true ] && { [ "$stage" = keys ] || [ "$stage" = all ]; }; then
    ERROR_PHASE="验证 SSH 与配置免密"
    # Low-level initialization and worker expansion use the same authentication
    # and key-conflict policy as the public access stage. Keep their existing
    # component/new-worker scope, then restore the complete effective topology.
    # Run in this shell: hidden password prompts export credentials needed by
    # the following preparation steps. The normal workflow checked all nodes.
    NODES=$(active_node_lines)
    access_run || die '初始化接入检查失败；保留接入日志，未继续存储或内核初始化'
    NODES="$full_nodes"
fi
if [ "$stage" = storage ] || [ "$stage" = all ]; then
    ERROR_PHASE="检查和初始化存储"
    nfs_preflight
    # Check every node before any destructive operation.
    RUN_DIR="$RUN_DIR/precheck" bash "$ROOT/check.sh" --env "$ENV_FILE"
    selected_nodes=''
    while IFS= read -r line; do
        parse_node "$line"
        reports="$RUN_DIR/precheck/reports/$NODE_NAME"
        disk_candidates "$reports/BLOCKS.json" > "$RUN_DIR/$NODE_NAME.candidates"
        show_storage_overview "$NODE_NAME" "$NODE_ADDRESS" "$reports/BLOCKS.json" "$reports/MOUNTS.json" "$RUN_DIR/$NODE_NAME.candidates"
        recommendation=$(recommended_storage_mode "$reports/BLOCKS.json" "$reports/MOUNTS.json")
        if [ "$NODE_DATA_MODE" = reuse ]; then
            if [ "$recommendation" = existing ]; then
                NODE_DATA_MODE=existing
                NODE_DEVICE=''
            else
                NODE_DATA_MODE=native
                NODE_DEVICE=''
                log "${NODE_NAME}：reuse 检测到目录位于系统盘，按原生路径执行"
            fi
        elif [ "$NODE_DATA_MODE" = provision ]; then
            assert_format_authorized
            check_storage_path_noninteractive provision
            if node_run "$ROOT/node_scripts/storage-path-check.sh" provision "$NODE_DATA" >/dev/null 2>&1 &&
               [ -z "$NODE_DEVICE" ] && [ "$(awk 'NF{c++} END{print c+0}' "$RUN_DIR/$NODE_NAME.candidates")" -eq 0 ]; then
                log "${NODE_NAME}：provision 检测到 ${NODE_DATA} 已完成持久挂载，按幂等校验继续"
            elif [ -z "$NODE_DEVICE" ]; then
                candidate_count=$(awk 'NF{c++} END{print c+0}' "$RUN_DIR/$NODE_NAME.candidates")
                if [ "$candidate_count" -eq 0 ]; then
                    die "$NODE_NAME provision 未检测到可用空盘，请切换为复用已有挂载/根盘策略"
                elif [ "$candidate_count" -eq 1 ]; then
                    NODE_DEVICE="$(head -n 1 "$RUN_DIR/$NODE_NAME.candidates" | cut -f1)"
                    log "${NODE_NAME}：provision 自动选定唯一候选空盘 ${NODE_DEVICE}"
                else
                    die "$NODE_NAME provision 检测到 ${candidate_count} 块候选空盘，请在配置中显式指定目标设备（device）"
                fi
            fi
        elif [ "$NODE_DATA_MODE" = auto ]; then
            if [ "$recommendation" = existing ]; then
                NODE_DATA_MODE=existing
                NODE_DEVICE=''
            elif [ "$recommendation" = native ]; then
                NODE_DATA_MODE=native
                NODE_DEVICE=''
                log "${NODE_NAME}：auto 检测到仅系统盘，选用 native 模式"
            else
                assert_format_authorized
                candidate_count=$(awk 'NF{c++} END{print c+0}' "$RUN_DIR/$NODE_NAME.candidates")
                [ "$candidate_count" -eq 1 ] ||
                    die "$NODE_NAME auto 发现 ${candidate_count} 块候选空盘；非交互模式下请显式指定 data_mode=format 与具体设备路径"
                NODE_DATA_MODE=format
                NODE_DEVICE="$(head -n 1 "$RUN_DIR/$NODE_NAME.candidates" | cut -f1)"
                log "${NODE_NAME}：auto 选定唯一候选空盘 ${NODE_DEVICE} 执行 format"
            fi
        fi
        if [ "$NODE_DATA_MODE" = native ]; then
            NODE_DEVICE=''
            log "${NODE_NAME}：保留 Docker/containerd/kubelet/Harbor 原生目录；根盘最低可用空间 ${MIN_ROOT_FREE_GIB} GiB"
        fi
        confirmation='-'
        if [ "$NODE_DATA_MODE" = existing ]; then
            check_storage_path_noninteractive existing
        elif [ "$NODE_DATA_MODE" = format ] || [ "$NODE_DATA_MODE" = provision ]; then
            assert_format_authorized
            candidate="$(awk -F '\t' -v device="$NODE_DEVICE" '$1==device' "$RUN_DIR/$NODE_NAME.candidates")"
            if [ "$NODE_DATA_MODE" = provision ] && [ -z "$candidate" ]; then
                # Allow idempotent re-entry if target is already mounted + in fstab.
                check_storage_path_noninteractive provision
                confirmation="IDEMPOTENT"
            else
                [ -n "$candidate" ] || die "$NODE_NAME 所选设备 ${NODE_DEVICE:-未指定} 不在候选空盘清单中，拒绝格式化"
                size="$(printf '%s' "$candidate" | cut -f2)"
                check_storage_path_noninteractive "$NODE_DATA_MODE"
                show_format_confirmation "$NODE_NAME" "$NODE_ADDRESS" "$NODE_DEVICE" "$size" "$(printf '%s' "$candidate" | cut -f3)" "$(printf '%s' "$candidate" | cut -f4)" "$NODE_DATA"
                confirmation="FORMAT:$NODE_DEVICE:$size"
            fi
        fi
        printf '%s\n' "$confirmation" > "$RUN_DIR/$NODE_NAME.confirmation"
        row="$NODE_NAME|$NODE_ADDRESS|$NODE_INTERNAL|$NODE_USER|$NODE_PORT|$NODE_ARCH|$NODE_OS|$NODE_ROLES|$NODE_CONNECTION|${NODE_DATA%/}|$NODE_DATA_MODE|$NODE_DEVICE|$NODE_PASS_ENV"
        selected_nodes="${selected_nodes}${row}
"
    done < <(active_node_lines)
    # Save selected paths before mutations, so partial failure does not lose choices.
    cp "$ENV_FILE" "$RUN_DIR/selected.env"
    printf '\nNODES=%q\n' "$selected_nodes" >> "$RUN_DIR/selected.env"
    kk_ops_write_config "$RUN_DIR/ops-config.yaml"
    _storage_hostvars() {
        local conf='-' roles
        [ ! -f "$RUN_DIR/$NODE_NAME.confirmation" ] || conf="$(cat "$RUN_DIR/$NODE_NAME.confirmation")"
        roles="$(component_effective_roles "$NODE_ROLES")"
        printf '      rise_data_mode: %s\n' "$(json_quote "$NODE_DATA_MODE")"
        printf '      rise_data_path: %s\n' "$(json_quote "$NODE_DATA")"
        printf '      rise_device: %s\n' "$(json_quote "${NODE_DEVICE:--}")"
        printf '      rise_storage_confirmation: %s\n' "$(json_quote "$conf")"
        printf '      rise_effective_roles: %s\n' "$(json_quote "$roles")"
    }
    kk_ops_write_inventory "$RUN_DIR/storage-inventory.yaml" "$selected_nodes" _storage_hostvars
    kk_ops_run 'KubeKey 并发初始化节点存储' rise_prepare.yaml "$RUN_DIR/storage.log" \
        "$RUN_DIR/storage-inventory.yaml" "$RUN_DIR/ops-config.yaml" \
        --set rise.run_storage=true \
        --set "rise.min_root_free_gib=$MIN_ROOT_FREE_GIB" || die '节点存储初始化失败'
    effective_nodes=''
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        parse_node "$line"
        effective_mode=existing; [ "$NODE_DATA_MODE" != native ] || effective_mode=native
        effective_nodes="$effective_nodes$NODE_NAME|$NODE_ADDRESS|$NODE_INTERNAL|$NODE_USER|$NODE_PORT|$NODE_ARCH|$NODE_OS|$NODE_ROLES|$NODE_CONNECTION|$NODE_DATA|$effective_mode|$NODE_DEVICE|$NODE_PASS_ENV
"
    done <<< "$selected_nodes"
    NODES="$effective_nodes"
    roots="$(node_lines | cut -d'|' -f10 | sort -u)"
    if [ "$(printf '%s\n' "$roots" | wc -l | tr -d ' ')" = 1 ] && [ "$LOCAL_PATH" = /data/local-pv ]; then LOCAL_PATH="$roots/local-pv"; fi
    while IFS= read -r line; do
        parse_node "$line"
        if [ "$NODE_CONNECTION" = local ] && [ "$NODE_DATA_MODE" != native ] && [ "$WORK_DIR" = /data/rise-deploy ]; then WORK_DIR="$NODE_DATA/rise-deploy"; fi
        if [ "$NFS_MODE" = new ] && [ "$NFS_NODE" = "$NODE_NAME" ] && [ "$NFS_PATH" = /data/share/nfs-data ]; then NFS_PATH="$NODE_DATA/share/nfs-data"; fi
    done < <(active_node_lines)
fi
# 存储选择只处理当前组件涉及的节点，但生效配置必须保留完整拓扑。
# 例如仅初始化 k8s 时，独立 registry 行仍用于后续渲染和仓库校验。
# 按节点名合并，保留原顺序与非活动节点；不能用子集直接覆盖完整 NODES。
if [ "$stage" = storage ] || [ "$stage" = all ]; then
    merged_nodes=''
    while IFS= read -r original_row; do
        [ -n "$original_row" ] || continue
        node_name="${original_row%%|*}"
        replacement=$(printf '%s\n' "$effective_nodes" | awk -F '|' -v name="$node_name" '$1==name {print;exit}')
        merged_nodes="${merged_nodes}${replacement:-$original_row}
"
    done <<< "$full_nodes"
    NODES="$merged_nodes"
fi
if [ "$stage" = kernel ] || [ "$stage" = all ]; then
    ERROR_PHASE="初始化内核参数"
    kk_ops_write_config "$RUN_DIR/ops-config.yaml"
    local_run_nerdctl=false
    if [ "${INSTALL_NERDCTL:-true}" = true ] && [ "${COMPONENTS:-all}" != harbor ]; then local_run_nerdctl=true; fi
    _kernel_hostvars() {
        local is_k8s=false archive=''
        if has_role control_plane || has_role worker; then
            is_k8s=true
            if [ "$local_run_nerdctl" = true ]; then
                archive="$(resolve_nerdctl_archive "$NODE_ARCH")" || return 1
            fi
        fi
        printf '      rise_is_k8s: %s\n' "$is_k8s"
        printf '      rise_arch: %s\n' "$(json_quote "$NODE_ARCH")"
        printf '      rise_nerdctl_archive: %s\n' "$(json_quote "$archive")"
    }
    kk_ops_write_inventory "$RUN_DIR/kernel-inventory.yaml" "$(active_node_lines)" _kernel_hostvars
    kk_ops_run 'KubeKey 并发锁定内核并预装 nerdctl' rise_prepare.yaml "$RUN_DIR/kernel.log" \
        "$RUN_DIR/kernel-inventory.yaml" "$RUN_DIR/ops-config.yaml" \
        --set rise.run_kernel=true \
        --set "rise.run_nerdctl=$local_run_nerdctl" || die '节点内核参数初始化或 nerdctl 预装失败'
fi
cp "$ENV_FILE" "$RUN_DIR/effective.env"
printf '\nNODES=%q\n' "$NODES" >> "$RUN_DIR/effective.env"
printf 'WORK_DIR=%q\nLOCAL_PATH=%q\nNFS_PATH=%q\n' "$WORK_DIR" "$LOCAL_PATH" "$NFS_PATH" >> "$RUN_DIR/effective.env"
printf 'PKI_ROOT_CERT=%q\nPKI_ROOT_KEY=%q\n' "$PKI_ROOT_CERT" "$PKI_ROOT_KEY" >> "$RUN_DIR/effective.env"
printf 'COMPONENTS=%q\nIMPORT_IMAGES=%q\nINSTALL_NERDCTL=%q\n' "$COMPONENTS" "$IMPORT_IMAGES" "${INSTALL_NERDCTL:-true}" >> "$RUN_DIR/effective.env"
# 发布前再次完整校验快照；无效快照保留用于诊断，但不能成为可复用索引。
(load_env "$RUN_DIR/effective.env")
log "初始化完成，有效参数: $RUN_DIR/effective.env"

# keys/storage/kernel 单阶段不表示完整初始化完成，不能供 all 跳过初始化。
# worker 扩容的临时配置由扩容回执管理，不登记为用户的常规配置。
if [ "$stage" = all ] && [ "$VALIDATION_SCOPE" = cluster ]; then
    prepared_publish "$ENV_FILE" "$RUN_DIR/effective.env" "$initial_source_sha"
fi
