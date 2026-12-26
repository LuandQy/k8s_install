#!/usr/bin/env bash
# Explicit KubeKey reset of a toolkit-managed cluster via native KubeKey playbooks.
# Default mode resets K8s/etcd while preserving Harbor; --all cleans K8s + etcd + CRI + Harbor + hosts.
set -euo pipefail
ORIG_ARGS=("$@")
. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"
# 扩容子流程始终保留人工恢复提示，其他入口按各自操作提供建议。
[ "${RECOVERY_CONTEXT:-}" = expansion ] || RECOVERY_CONTEXT=reset
export RECOVERY_CONTEXT
. "$ROOT/lib/render.sh"
. "$ROOT/lib/cluster-state.sh"
. "$ROOT/lib/resume.sh"
. "$ROOT/lib/progress.sh"
. "$ROOT/lib/prepared-config.sh"
. "$ROOT/lib/kk-ops.sh"
explicit_env=false
env_file="$ROOT/cluster-vars.env"; preview=false; purge=true; reset_all=false; stateless=false; confirm_reset=''
while [ "$#" -gt 0 ]; do
    case "$1" in --env|--output|--confirm-reset) [ "$#" -ge 2 ] || die "$1 需要参数值";; esac
    case "$1" in
        --env) env_file="$2"; explicit_env=true; shift 2;;
        --output) RUN_DIR="$2"; shift 2;;
        --preview) preview=true; shift;;
        --purge-etcd) purge=true; shift;;
        --all) reset_all=true; purge=true; shift;;
        --stateless) stateless=true; shift;;
        --confirm-reset) confirm_reset="$2"; shift 2;;
        --debug) RISE_LOG_LEVEL=debug; export RISE_LOG_LEVEL; shift;;
        -y|--yes|--non-interactive) die 'reset 禁止使用 -y；必须使用 --confirm-reset <RESET-AND-PURGE-ETCD:集群名|RESET-ALL:集群名>';;
        -h|--help) printf '%s\n' \
            '用法: ./deploy.sh reset [--env 文件] [--all] --confirm-reset <确认串> [--purge-etcd] [--preview] [--output 新目录] [--debug]' \
            '默认模式（保留 Harbor）：调用 KubeKey 原生 delete_cluster.yaml 删除 K8s/etcd（先备份再执行），保留 Harbor、CRI、PV 数据目录、WORK_DIR/pki、离线包和挂载；确认串为 RESET-AND-PURGE-ETCD:<集群名>。清理后使用 redeploy 重建。' \
            '全量模式（--all）：调用 KubeKey 原生 delete_cluster.yaml / delete_registry.yaml 清理 K8s + etcd + CRI + Harbor + hosts（不动 chrony/NFS 与 /data 挂载），并归档本地状态以便全新安装；确认串为 RESET-ALL:<集群名>。'; exit 0;;
        *) die '不支持的 reset 参数，请使用 --help';;
    esac
done
log_debug_apply_trace
if [ "$preview" != true ]; then
    ensure_root bash "$ROOT/reset.sh" "${ORIG_ARGS[@]}"
fi
load_env "$env_file"
assert_no_pending_expansion
if [ "$COMPONENTS" = harbor ] && [ "$reset_all" != true ]; then
    die '默认 reset 只删除 K8s/etcd，不用于 Harbor 独立部署；彻底清理 Harbor 请使用 --all --confirm-reset RESET-ALL:<集群名>'
fi
if [ "$stateless" = true ] && [ "$reset_all" != true ]; then
    die '--stateless 仅支持配合 --all --confirm-reset RESET-ALL:<集群名> 使用'
fi
if [ "$COMPONENTS" = harbor ]; then
    RECEIPT="${STATE_DIR}.harbor.deployment"
else
    RECEIPT="${STATE_DIR}.deployment"
fi
if [ "$stateless" = true ]; then
    DEPLOYMENT_ID="stateless-$(date +%Y%m%dT%H%M%S)"
    new_run
    OPS_LIVE_SSH=true render_configs
    cp "$RUN_DIR/config.yaml" "$RUN_DIR/reset-config.yaml"
else
    load_maintenance_env "$explicit_env"
    for f in id last-run identity.json inventory.yaml; do [ -s "$RECEIPT/$f" ] || die "缺少本工具部署记录 ${f}，禁止接管其他集群（若本地 runtime 已清理且确认要清空当前节点，请改用 --all --stateless）"; done
    original=$(cat "$RECEIPT/last-run")
    [ -f "$original/config.yaml" ] && [ -f "$original/inventory.yaml" ] || die '原始运行配置不完整'
    DEPLOYMENT_ID=$(cat "$RECEIPT/id")
    new_run
    # Render inventory from requested parameters and compare it with the managed one.
    OPS_LIVE_SSH=true render_configs
    resume_check_cluster_and_roles
    cp "$original/config.yaml" "$RUN_DIR/reset-config.yaml"
fi
python3 "$ROOT/lib/managed_resources.py" --inject-yaml "$RUN_DIR/reset-config.yaml"
chmod 600 "$RUN_DIR/reset-config.yaml"
reset_id="reset-$(date +%Y%m%dT%H%M%S)-$$"
_reset_hostvars() {
    local backup
    if [ "$NODE_DATA_MODE" = native ]; then backup="/var/backups/rise-reset-backups/$reset_id"; else backup="$NODE_DATA/rise-reset-backups/$reset_id"; fi
    printf '      rise_reset_backup: %s\n' "$(json_quote "$backup")"
    printf '      rise_roles: %s\n' "$(json_quote "$NODE_ROLES")"
    printf '      rise_data_path: %s\n' "$(json_quote "${NODE_DATA:-/data}")"
    printf '      rise_harbor_source: %s\n' "$(json_quote "${HARBOR_SOURCE_DIR:-/var/lib/harbor/data}")"
}
kk_ops_write_inventory "$RUN_DIR/reset-inventory.yaml" "$(active_node_lines)" _reset_hostvars

if [ "$reset_all" = true ]; then
    if [ "$COMPONENTS" = harbor ]; then
        native_playbook="playbooks/delete_registry.yaml"
        args=(run --workdir "$WORK_DIR" "$native_playbook" --project-addr "$ROOT/kk-project" -i "$RUN_DIR/reset-inventory.yaml" -c "$RUN_DIR/reset-config.yaml" --set delete.cri=true --set delete.image_registry=true --set delete.data=true --set delete.dns=true)
    else
        native_playbook="playbooks/delete_cluster.yaml"
        args=(run --workdir "$WORK_DIR" "$native_playbook" --project-addr "$ROOT/kk-project" -i "$RUN_DIR/reset-inventory.yaml" -c "$RUN_DIR/reset-config.yaml" --set delete.etcd=true --set delete.data=true --set delete.cri=true --set delete.image_registry=true --set delete.dns=true)
    fi
else
    native_playbook="playbooks/delete_cluster.yaml"
    args=(run --workdir "$WORK_DIR" "$native_playbook" --project-addr "$ROOT/kk-project" -i "$RUN_DIR/reset-inventory.yaml" -c "$RUN_DIR/reset-config.yaml" --set delete.etcd=true --set "delete.data=$purge" --set delete.cri=false --set delete.image_registry=false --set delete.dns=false)
fi

preview_kk="$(resolve_asset_subpath "tools/amd64/kk")"; case "$(uname -m)" in aarch64|arm64) preview_kk="$(resolve_asset_subpath "tools/arm64/kk")";; esac
printf '%q ' "$preview_kk" "${args[@]}" > "$RUN_DIR/command.txt"; printf '\n' >> "$RUN_DIR/command.txt"
if [ "$reset_all" = true ]; then
    printf '集群: %s（全量清理 --all）\n原生剧本: %s\n清理: K8s、etcd（含数据）、CRI（Docker/containerd）、Harbor（含数据与 keepalived）、/etc/hosts 集群记录与节点标记\n保留: /data 盘挂载与 fstab、chrony/NFS 配置、离线包\n' "$CLUSTER_NAME" "$native_playbook"
else
    printf '集群: %s\n原生剧本: %s\n清理: K8s 配置、kubelet/CNI 状态、etcd 服务及节点 /etc/kubernetes、/etc/ssl/etcd\n清空 etcd 数据: %s\n保留: Harbor/镜像、CRI、PV 数据目录、WORK_DIR/pki、离线包、/data 与 fstab（节点证书须另行备份）\n' "$CLUSTER_NAME" "$native_playbook" "$purge"
fi
printf '节点:\n'; node_lines | awk -F '|' '{printf "  %s %s [%s]\n",$1,$2,$8}'
if [ "$preview" = true ]; then log "删除预览: ${RUN_DIR}；未连接节点或卸载"; exit; fi
linux_root; controller_lock; cluster_lock; choose_kk
assert_no_pending_expansion
if [ "$stateless" != true ]; then
    resume_check_cluster_and_roles
    # Always collect all node identities before any node is changed.
    RUN_DIR="$RUN_DIR/check" bash "$ROOT/check.sh" --env "$ENV_FILE" --collect-only || die '节点采集失败，未执行删除'
    resume_identity "$RUN_DIR/check/summary.json" > "$RUN_DIR/node-identity.json"
    cmp -s "$RUN_DIR/node-identity.json" "$RECEIPT/identity.json" || die '节点身份与部署记录不同，未执行删除'
    receipt_status="$(cat "$RECEIPT/status" 2>/dev/null || true)"
    if [ "$reset_all" = true ] || [ "$receipt_status" = running ] || [ "$receipt_status" = interrupted ]; then
        resume_marker verify-or-absent
    else
        resume_marker verify
    fi
fi
if [ "$reset_all" = true ]; then
    confirmation="RESET-ALL:$CLUSTER_NAME"
else
    confirmation="RESET:$CLUSTER_NAME"; [ "$purge" != true ] || confirmation="RESET-AND-PURGE-ETCD:$CLUSTER_NAME"
fi
[ "$confirm_reset" = "$confirmation" ] || die "reset 需要显式传入 --confirm-reset $confirmation，未执行卸载"
if [ "${RISE_CLI_STATE_OWNER_PID:-}" = "$$" ]; then
    state_store_sync op-start --state-dir "$STATE_DIR" --cluster "${CLUSTER_NAME:-}" --op reset --stage reset --job-id "cli-$$"
fi
if [ -e "$RECEIPT" ]; then cp -a "$RECEIPT" "$RUN_DIR/deployment-before"; fi
if [ -e "$STATE_DIR" ]; then cp -a "$STATE_DIR" "$RUN_DIR/cluster-state-before"; fi
eval "$(python3 "$ROOT/lib/managed_resources.py" --shell-env)"
reset_phase() {
    local phase="$1" log_name="$2"
    kk_ops_run "KubeKey reset ($phase)" rise_reset.yaml "$RUN_DIR/$log_name" \
        "$RUN_DIR/reset-inventory.yaml" "$RUN_DIR/reset-config.yaml" \
        --set "rise.reset_phase=$phase" \
        --set "rise.deployment_id=$DEPLOYMENT_ID" \
        --set "rise.purge_etcd=$purge"
}

if [ "$reset_all" = true ]; then
    log "调用 KubeKey 原生全量清理 ($native_playbook)，日志: $RUN_DIR/kubekey-reset.log"
    status=0
    progress_run 'KubeKey 原生全量清理' "$RUN_DIR/kubekey-reset.log" "$KK" "${args[@]}" || status=$?
    [ "$status" -eq 0 ] || die "KubeKey 全量清理失败，详见 $RUN_DIR/kubekey-reset.log"
    reset_phase cleanup_all reset-cleanup-all.log || die "收尾清理 Calico 路由或 hosts 标记失败，请检查 $RUN_DIR"
    reset_phase verify_all reset-verify-all.log || die '全量清理验收失败，未归档本地状态'
    if [ -f /etc/hosts ]; then
        tmp_ctrl_hosts=$(mktemp /etc/.hosts.rise-reset.XXXXXX)
        awk -v pat="$MANAGED_REGISTRY_HOSTS_REGEX" '$0 !~ pat' /etc/hosts > "$tmp_ctrl_hosts"
        chmod 0644 "$tmp_ctrl_hosts"
        mv -f "$tmp_ctrl_hosts" /etc/hosts
    fi
    archive_dir="${STATE_DIR}.reset-all-${reset_id}"
    mkdir -p "$archive_dir"
    for p in "$STATE_DIR" "${STATE_DIR}.deployment" "${STATE_DIR}.workflow" "${STATE_DIR}.harbor" "${STATE_DIR}.harbor.deployment" "${STATE_DIR}.state.json"; do
        [ ! -e "$p" ] || mv "$p" "$archive_dir/$(basename "$p")"
    done
    state_store_sync archive-all --state-dir "$STATE_DIR"
    if [ -d "$WORK_DIR/pki" ]; then
        mv "$WORK_DIR/pki" "$archive_dir/work-pki"
    fi
    log "全量清理完成（K8s/etcd/CRI/Harbor/hosts 已清）；原状态已归档至 $archive_dir，可直接执行 ./deploy.sh cli --step all 重新全新安装；日志: $RUN_DIR"
else
    reset_phase backup reset-backup.log || die '节点备份未全部完成，未执行 KubeKey 删除'
    log "调用 KubeKey 原生删除 ($native_playbook)，日志: $RUN_DIR/kubekey-reset.log"
    restore_needed=true
    restore_on_exit() {
        local result=$?
        trap - EXIT
        if [ "$restore_needed" = true ]; then
            reset_phase restore reset-restore.log || printf '[ERROR] 删除中断后的节点标记恢复失败，备份编号: %s\n' "$reset_id" >&2
        fi
        if [ "$result" -ne 0 ] && [ "${RISE_CLI_STATE_OWNER_PID:-}" = "$$" ]; then
            state_store_sync op-finish --state-dir "$STATE_DIR" --state failed --stage reset --cluster "${CLUSTER_NAME:-}" --job-id "cli-$$"
        fi
        exit "$result"
    }
    trap restore_on_exit EXIT
    status=0
    progress_run 'KubeKey 删除 K8s/etcd' "$RUN_DIR/kubekey-reset.log" "$KK" "${args[@]}" || status=$?
    # Even on partial uninstall, clean Calico routes and restore preparation metadata/Harbor.
    reset_phase restore reset-restore.log || die "节点准备标记或 Harbor 恢复失败，请检查 $RUN_DIR"
    restore_needed=false
    [ "$status" -eq 0 ] || die "KubeKey 删除失败，保留原状态记录，详见 $RUN_DIR/kubekey-reset.log"
    reset_phase verify reset-verify.log || die '卸载验收失败，未标记完成'
    if [ -e "$STATE_DIR/identity.json" ]; then mv "$STATE_DIR" "${STATE_DIR}.before-$reset_id"; fi
    printf 'reset\n' > "$RECEIPT/status"
    printf '%s\n' "$RUN_DIR" > "$RECEIPT/last-reset"
    printf '%s\n' "$purge" > "$RECEIPT/etcd-data-cleared"
    if [ "${RISE_CLI_STATE_OWNER_PID:-}" = "$$" ]; then
        state_store_sync op-finish --state-dir "$STATE_DIR" --state succeeded --stage reset --cluster "${CLUSTER_NAME:-}" --job-id "cli-$$"
    fi
    # The original plan, PKI and ownership stay bound to this deployment.
    log "K8s/etcd 删除完成；重新部署请先 ./deploy.sh redeploy --preview；不能用 resume 复用旧分步成功记录；日志与状态备份: $RUN_DIR"
    if [ "$purge" != true ]; then log 'etcd 数据已保留；此模式不能用于 etcd 降级或全新集群重建'; fi
fi
