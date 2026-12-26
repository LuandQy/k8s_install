#!/usr/bin/env bash
# KubeKey Playbook 驱动的远端运维封装，替代控制端手工 SSH 循环。

kk_ops_host_connector() {
    local ssh_password
    cat <<EOF
    $NODE_NAME:
      connector:
        type: $NODE_CONNECTION
        host: $NODE_ADDRESS
        port: $NODE_PORT
        user: $NODE_USER
EOF
    if [ "$NODE_CONNECTION" = ssh ]; then
        if [ "${SSH_AUTH_MODE:-bootstrap}" = password ]; then
            [ -n "${NODE_PASS_ENV:-}" ] && [ -n "${!NODE_PASS_ENV:-}" ] || die "缺少 $NODE_NAME 的 SSH 密码环境变量"
            ssh_password="${!NODE_PASS_ENV}"
            printf '        password: %s\n' "$(json_quote "$ssh_password")"
        else
            printf '        private_key: %s\n' "$(json_quote "$SSH_KEY")"
            if [ "$NODE_USER" != root ] && ssh_password="$(_node_password_value)"; then
                printf '        password: %s\n' "$(json_quote "$ssh_password")"
            fi
        fi
    fi
    printf '      internal_ipv4: %s\n' "$NODE_INTERNAL"
}

# 用法: kk_ops_write_inventory <输出yaml> <节点行数据> [hostvar回调函数]
kk_ops_write_inventory() {
    local out_yaml="$1" lines_data="$2" hostvars_fn="${3:-}"
    local row
    local -a active=() k8s=() masters=() workers=() etcd_list=() regs=() nfs_list=()
    local hosts_block=''
    while IFS= read -r row; do
        [ -n "$row" ] || continue
        parse_node "$row"
        active+=("$NODE_NAME")
        if has_role control_plane || has_role worker; then k8s+=("$NODE_NAME"); fi
        if has_role control_plane; then masters+=("$NODE_NAME"); fi
        if has_role worker; then workers+=("$NODE_NAME"); fi
        if has_role etcd; then etcd_list+=("$NODE_NAME"); fi
        if has_role registry; then regs+=("$NODE_NAME"); fi
        if [ "${NFS_MODE:-none}" = new ] && [ "${NFS_NODE:-}" = "$NODE_NAME" ]; then nfs_list+=("$NODE_NAME"); fi
        hosts_block+="$(kk_ops_host_connector)"$'\n'
        if [ -n "$hostvars_fn" ]; then
            hosts_block+="$("$hostvars_fn")"$'\n'
        fi
    done <<< "$lines_data"
    umask 077
    cat <<EOF > "$out_yaml"
apiVersion: kubekey.kubesphere.io/v1
kind: Inventory
metadata:
  name: ${CLUSTER_NAME}
spec:
  hosts:
${hosts_block}  groups:
    rise_active:
      hosts: $(json_array "${active[@]:-}")
    k8s_cluster:
      groups: [kube_control_plane, kube_worker]
    kube_control_plane:
      hosts: $(json_array "${masters[@]:-}")
    kube_worker:
      hosts: $(json_array "${workers[@]:-}")
    etcd:
      hosts: $(json_array "${etcd_list[@]:-}")
    image_registry:
      hosts: $(json_array "${regs[@]:-}")
    nfs:
      hosts: $(json_array "${nfs_list[@]:-}")
EOF
    chmod 600 "$out_yaml"
}

kk_ops_write_config() {
    local out_yaml="$1"
    local MANAGED_RESOURCES_SPEC='' MANAGED_DROPIN_NAME='' MANAGED_HOSTS_REGEX='' MANAGED_REGISTRY_HOSTS_REGEX='' MANAGED_NODE_MARKER_DIR='' MANAGED_REGISTRY_EXTRA_FILES=''
    eval "$(python3 "$ROOT/lib/managed_resources.py" --shell-env)"
    umask 077
    cat <<EOF > "$out_yaml"
apiVersion: kubekey.kubesphere.io/v1
kind: Config
spec:
  zone: $(json_quote "${ZONE:-cn}")
  work_dir: $(json_quote "$WORK_DIR")
  kubernetes:
    cluster_name: $(json_quote "$CLUSTER_NAME")
  image_registry:
    harbor:
      data_dir: $(json_quote "${HARBOR_SOURCE_DIR:-/var/lib/harbor}")
  cni:
    pod_cidr: $(json_quote "${POD_CIDR:-10.233.64.0/18}")
  rise:
    install_nerdctl: ${INSTALL_NERDCTL:-true}
    deps_mode: $(json_quote "${DEPS_MODE:-bundle}")
    min_root_free_gib: ${MIN_ROOT_FREE_GIB:-20}
    managed_resources_spec: $(json_quote "$MANAGED_RESOURCES_SPEC")
    managed_dropin_name: $(json_quote "$MANAGED_DROPIN_NAME")
    managed_hosts_regex: $(json_quote "$MANAGED_HOSTS_REGEX")
    managed_node_marker_dir: $(json_quote "$MANAGED_NODE_MARKER_DIR")
    managed_registry_extra_files: $(json_quote "$MANAGED_REGISTRY_EXTRA_FILES")
EOF
    chmod 600 "$out_yaml"
}

kk_ops_run() {
    local title="$1" playbook="$2" log_file="$3" inv_yaml="$4" cfg_yaml="$5"
    shift 5
    choose_kk
    local -a args=(run --workdir "$WORK_DIR" "playbooks/$playbook" --project-addr "$ROOT/kk-project" -i "$inv_yaml" -c "$cfg_yaml" "$@")
    progress_run "$title" "$log_file" "$KK" "${args[@]}"
}
