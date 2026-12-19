#!/usr/bin/env bash
services_run() {
    local action="$1" row ntp_kind sources clients='' ntp_address='' nfs_server="$NFS_SERVER"
    while IFS= read -r row; do
        parse_node "$row"; clients+="$NODE_INTERNAL "
        if [ "$NTP_MODE" = node ] && [ "$NODE_NAME" = "$NTP_NODE" ]; then ntp_address="$NODE_INTERNAL"; fi
        if [ "$NFS_MODE" = new ] && [ "$NODE_NAME" = "$NFS_NODE" ]; then nfs_server="$NODE_INTERNAL"; fi
    done < <(node_lines)
    clients="${clients% }"
    local nfs_clients="$clients $POD_CIDR"
    OPS_LIVE_SSH=true render_configs
    local nfs_subdirs_initialized=false
    _services_hostvars() {
        local kind="$NTP_MODE" src="$NTP_SERVERS" is_k8s=false ensure=false
        if [ "$NTP_MODE" = node ]; then
            kind=client; src="$ntp_address"
            if [ "$NODE_NAME" = "$NTP_NODE" ]; then kind=server; src="$NTP_SERVERS"; fi
        fi
        if has_role control_plane || has_role worker; then
            is_k8s=true
            if [ "$action" = apply ] && [ "$NFS_MODE" = existing ] && [ "$nfs_subdirs_initialized" = false ]; then
                ensure=true
                nfs_subdirs_initialized=true
            fi
        fi
        printf '      rise_ntp_kind: %s\n' "$(json_quote "$kind")"
        printf '      rise_ntp_sources: %s\n' "$(json_quote "$src")"
        printf '      rise_is_k8s: %s\n' "$is_k8s"
        printf '      rise_nfs_ensure_subdirs: %s\n' "$(json_quote "$ensure")"
    }
    local evidence_dir="$RUN_DIR/services-evidence"
    mkdir -p "$evidence_dir"
    kk_ops_write_config "$RUN_DIR/services-config.yaml"
    cat <<EOF >> "$RUN_DIR/services-config.yaml"
    services_action: $(json_quote "$action")
    components: $(json_quote "${COMPONENTS:-all}")
    ntp_mode: $(json_quote "${NTP_MODE:-existing}")
    ntp_node: $(json_quote "${NTP_NODE:-}")
    ntp_clients: $(json_quote "$clients")
    ntp_allow_local: $(json_quote "${NTP_ALLOW_LOCAL:-false}")
    ntp_max_correction: $(json_quote "${NTP_MAX_CORRECTION:-0.1}")
    nfs_mode: $(json_quote "${NFS_MODE:-none}")
    nfs_node: $(json_quote "${NFS_NODE:-}")
    nfs_server: $(json_quote "$nfs_server")
    nfs_path: $(json_quote "$NFS_PATH")
    nfs_version: $(json_quote "${NFS_VERSION:-4.1}")
    nfs_clients: $(json_quote "$nfs_clients")
    nfs_anon_uid: $(json_quote "${NFS_ANON_UID:-0}")
    nfs_anon_gid: $(json_quote "${NFS_ANON_GID:-0}")
    nfs_subdirs: $(json_quote "${NFS_SUBDIRS:-}")
    evidence_dir: $(json_quote "$evidence_dir")
EOF
    chmod 600 "$RUN_DIR/services-config.yaml"
    kk_ops_write_inventory "$RUN_DIR/services-inventory.yaml" "$(active_node_lines)" _services_hostvars
    kk_ops_run "服务初始化/验收 ($action)" rise_services.yaml "$RUN_DIR/services.log" \
        "$RUN_DIR/services-inventory.yaml" "$RUN_DIR/services-config.yaml" || return 1

    : > "$RUN_DIR/services.jsonl"
    while IFS= read -r row; do
        parse_node "$row"; ntp_kind="$NTP_MODE"; sources="$NTP_SERVERS"
        if [ "$NTP_MODE" = node ]; then
            ntp_kind=client; sources="$ntp_address"
            if [ "$NODE_NAME" = "$NTP_NODE" ]; then ntp_kind=server; sources="$NTP_SERVERS"; fi
        fi
        local ntp_log="$RUN_DIR/$NODE_NAME.ntp.log" nfs_log="$RUN_DIR/$NODE_NAME.nfs.log"
        if [ -f "$evidence_dir/$NODE_NAME.ntp.log" ]; then
            cp "$evidence_dir/$NODE_NAME.ntp.log" "$ntp_log"
        else
            : > "$ntp_log"
        fi
        if [ -f "$evidence_dir/$NODE_NAME.nfs-server.log" ]; then
            cp "$evidence_dir/$NODE_NAME.nfs-server.log" "$RUN_DIR/$NODE_NAME.nfs-server.log"
        fi
        if [ "$NFS_MODE" != none ] && { has_role control_plane || has_role worker; } && [ -f "$evidence_dir/$NODE_NAME.nfs.log" ]; then
            cp "$evidence_dir/$NODE_NAME.nfs.log" "$nfs_log"
        else
            printf 'not_selected\n' > "$nfs_log"
        fi
        local nfs_subdirs_val=''
        [ "$NFS_MODE" = none ] || nfs_subdirs_val="${NFS_SUBDIRS:-}"
        jq -n --arg node "$NODE_NAME" --arg mode "$ntp_kind" --arg source "$sources" \
            --arg nfs_server "$nfs_server" --arg nfs_path "$NFS_PATH" --arg nfs_subdirs "$nfs_subdirs_val" \
            --rawfile ntp "$ntp_log" --rawfile nfs "$nfs_log" \
            '{node:$node,ntp:{mode:$mode,sources:$source,evidence:$ntp},nfs:{server:$nfs_server,path:$nfs_path,subdirs:$nfs_subdirs,evidence:$nfs}}' >> "$RUN_DIR/services.jsonl"
    done < <(active_node_lines)
    jq -s '{schema:1,nodes:.}' "$RUN_DIR/services.jsonl" > "$RUN_DIR/services-evidence.json"
}
