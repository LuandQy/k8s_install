#!/usr/bin/env bash
# Explicit KubeKey reset of a toolkit-managed cluster, preserving Harbor.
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
env_file="$ROOT/cluster-vars.env"; preview=false; purge=true; confirm_reset=''
while [ "$#" -gt 0 ]; do
    case "$1" in --env|--output|--confirm-reset) [ "$#" -ge 2 ] || die "$1 需要参数值";; esac
    case "$1" in
        --env) env_file="$2"; explicit_env=true; shift 2;;
        --output) RUN_DIR="$2"; shift 2;;
        --preview) preview=true; shift;;
        --purge-etcd) purge=true; shift;;
        --confirm-reset) confirm_reset="$2"; shift 2;;
        --debug) RISE_LOG_LEVEL=debug; export RISE_LOG_LEVEL; shift;;
        -y|--yes|--non-interactive) die 'reset 禁止使用 -y；必须使用 --confirm-reset <RESET-AND-PURGE-ETCD:集群名|RESET:集群名>';;
        -h|--help) printf '%s\n' '用法: ./deploy.sh reset [--env 文件] --confirm-reset <确认串> [--purge-etcd] [--preview] [--output 新目录] [--debug]' '默认删除 K8s、etcd 服务及 etcd 数据，先备份再执行；--purge-etcd 保留为兼容参数。' 'K8s 配置、kubelet/CNI 状态及节点 /etc/kubernetes、/etc/ssl/etcd 会清理。' '保留 Harbor、CRI、PV 数据目录、WORK_DIR/pki、离线包和挂载；保留工作目录 PKI 不代表保留节点证书。' '清理后重新部署使用 redeploy（先 --preview）；不能用 resume 复用旧分步成功记录。'; exit 0;;
        *) die '不支持的 reset 参数，请使用 --help';;
    esac
done
log_debug_apply_trace
if [ "$preview" != true ]; then
    ensure_root bash "$ROOT/reset.sh" "${ORIG_ARGS[@]}"
fi
load_env "$env_file"
assert_no_pending_expansion
[ "$COMPONENTS" != harbor ] || die 'reset 只删除 K8s/etcd，不用于 Harbor 独立部署'
RECEIPT="${STATE_DIR}.deployment"
load_maintenance_env "$explicit_env"
for f in id last-run identity.json inventory.yaml; do [ -s "$RECEIPT/$f" ] || die "缺少本工具部署记录 ${f}，禁止接管其他集群"; done
original=$(cat "$RECEIPT/last-run")
[ -f "$original/config.yaml" ] && [ -f "$original/inventory.yaml" ] || die '原始运行配置不完整'
DEPLOYMENT_ID=$(cat "$RECEIPT/id")
new_run
# Render inventory from requested parameters and compare it with the managed one.
OPS_LIVE_SSH=true render_configs
resume_check_cluster_and_roles
cp "$original/config.yaml" "$RUN_DIR/reset-config.yaml"
chmod 600 "$RUN_DIR/reset-config.yaml"
reset_id="reset-$(date +%Y%m%dT%H%M%S)-$$"
_reset_hostvars() {
    local backup
    if [ "$NODE_DATA_MODE" = native ]; then backup="/var/backups/rise-reset-backups/$reset_id"; else backup="$NODE_DATA/rise-reset-backups/$reset_id"; fi
    printf '      rise_reset_backup: %s\n' "$(json_quote "$backup")"
    printf '      rise_roles: %s\n' "$(json_quote "$NODE_ROLES")"
}
kk_ops_write_inventory "$RUN_DIR/reset-inventory.yaml" "$(active_node_lines)" _reset_hostvars
args=(run --workdir "$WORK_DIR" playbooks/rise_reset.yaml --project-addr "$ROOT/kk-project" -i "$RUN_DIR/reset-inventory.yaml" -c "$RUN_DIR/reset-config.yaml" --set rise.reset_phase=uninstall --set delete.etcd=true --set "delete.data=$purge" --set delete.cri=false --set delete.image_registry=false --set delete.dns=false)
preview_kk="$(resolve_asset_subpath "tools/amd64/kk")"; case "$(uname -m)" in aarch64|arm64) preview_kk="$(resolve_asset_subpath "tools/arm64/kk")";; esac
printf '%q ' "$preview_kk" "${args[@]}" > "$RUN_DIR/command.txt"; printf '\n' >> "$RUN_DIR/command.txt"
printf '集群: %s\n清理: K8s 配置、kubelet/CNI 状态、etcd 服务及节点 /etc/kubernetes、/etc/ssl/etcd\n清空 etcd 数据: %s\n保留: Harbor/镜像、CRI、PV 数据目录、WORK_DIR/pki、离线包、/data 与 fstab（节点证书须另行备份）\n' "$CLUSTER_NAME" "$purge"
printf '节点:\n'; node_lines | awk -F '|' '{printf "  %s %s [%s]\n",$1,$2,$8}'
if [ "$preview" = true ]; then log "删除预览: ${RUN_DIR}；未连接节点或卸载"; exit; fi
linux_root; controller_lock; choose_kk
assert_no_pending_expansion
resume_check_cluster_and_roles
# Always collect all node identities before any node is changed.
RUN_DIR="$RUN_DIR/check" bash "$ROOT/check.sh" --env "$ENV_FILE" --collect-only || die '节点采集失败，未执行删除'
resume_identity "$RUN_DIR/check/summary.json" > "$RUN_DIR/node-identity.json"
cmp -s "$RUN_DIR/node-identity.json" "$RECEIPT/identity.json" || die '节点身份与部署记录不同，未执行删除'
resume_marker verify
confirmation="RESET:$CLUSTER_NAME"; [ "$purge" != true ] || confirmation="RESET-AND-PURGE-ETCD:$CLUSTER_NAME"
[ "$confirm_reset" = "$confirmation" ] || die "reset 需要显式传入 --confirm-reset $confirmation，未执行卸载"
cp -a "$RECEIPT" "$RUN_DIR/deployment-before"
if [ -e "$STATE_DIR" ]; then cp -a "$STATE_DIR" "$RUN_DIR/cluster-state-before"; fi
reset_phase() {
    local phase="$1" log_name="$2"
    kk_ops_run "KubeKey reset ($phase)" rise_reset.yaml "$RUN_DIR/$log_name" \
        "$RUN_DIR/reset-inventory.yaml" "$RUN_DIR/reset-config.yaml" \
        --set "rise.reset_phase=$phase" \
        --set "rise.deployment_id=$DEPLOYMENT_ID" \
        --set "rise.purge_etcd=$purge"
}
reset_phase backup reset-backup.log || die '节点备份未全部完成，未执行 KubeKey 删除'
log "调用 KubeKey 删除，日志: $RUN_DIR/kubekey-reset.log"
restore_needed=true
restore_on_exit() {
    local result=$?
    trap - EXIT
    if [ "$restore_needed" = true ]; then
        reset_phase restore reset-restore.log || printf '[ERROR] 删除中断后的节点标记恢复失败，备份编号: %s\n' "$reset_id" >&2
    fi
    exit "$result"
}
trap restore_on_exit EXIT
status=0
progress_run 'KubeKey 删除 K8s/etcd' "$RUN_DIR/kubekey-reset.log" "$KK" "${args[@]}" || status=$?
# Even on partial uninstall, restore preparation metadata for diagnostics/retry.
reset_phase restore reset-restore.log || die "节点准备标记或 Harbor 恢复失败，请检查 $RUN_DIR"
restore_needed=false
[ "$status" -eq 0 ] || die "KubeKey 删除失败，保留原状态记录，详见 $RUN_DIR/kubekey-reset.log"
reset_phase verify reset-verify.log || die '卸载验收失败，未标记完成'
if [ -e "$STATE_DIR/identity.json" ]; then mv "$STATE_DIR" "${STATE_DIR}.before-$reset_id"; fi
printf 'reset\n' > "$RECEIPT/status"
printf '%s\n' "$RUN_DIR" > "$RECEIPT/last-reset"
printf '%s\n' "$purge" > "$RECEIPT/etcd-data-cleared"
# The original plan, PKI and ownership stay bound to this deployment.
log "K8s/etcd 删除完成；重新部署请先 ./deploy.sh redeploy --preview；不能用 resume 复用旧分步成功记录；日志与状态备份: $RUN_DIR"
if [ "$purge" != true ]; then log 'etcd 数据已保留；此模式不能用于 etcd 降级或全新集群重建'; fi
