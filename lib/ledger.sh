#!/usr/bin/env bash
# Export a strict allowlist. Never pass sourced environment/config files to reports.
ledger_require_runtime() {
    need python3
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 7))' || die '环境台账要求控制端 Python 3.7+（标准库即可），请先离线准备'
}
ledger_build() {
    local row
    ledger_require_runtime
    : > "$RUN_DIR/ledger-nodes.jsonl"
    while IFS= read -r row; do
        parse_node "$row"
        jq -n --arg name "$NODE_NAME" --arg address "$NODE_ADDRESS" --arg internal "$NODE_INTERNAL" \
            --arg user "$NODE_USER" --arg port "$NODE_PORT" --arg arch "$NODE_ARCH" --arg os "$NODE_OS" \
            --arg roles "$NODE_ROLES" --arg mode "$NODE_DATA_MODE" --arg path "$NODE_DATA" --arg device "$NODE_DEVICE" \
            '{name:$name,address:$address,internal_ip:$internal,user:$user,port:$port,arch:$arch,os_package:$os,roles:$roles,storage_mode:$mode,data_path:$path,device:$device}' >> "$RUN_DIR/ledger-nodes.jsonl"
    done < <(node_lines)
    jq -s --arg cluster "$CLUSTER_NAME" --arg version "$KUBE_VERSION" --arg kk "$KK_VERSION" \
        --argjson import_images "$IMPORT_IMAGES" --arg domain "$HARBOR_DOMAIN" --arg port "$HARBOR_PORT" --arg vip "$HARBOR_VIP" --arg scope "$COMPONENTS" \
        --arg registry_mode "$REGISTRY_MODE" --arg registry_address "$(component_registry_address || true)" \
        --arg external_url "${EXTERNAL_REGISTRY_URL:-}" --arg username "${REGISTRY_USERNAME:-}" \
        --argjson upload "${REGISTRY_UPLOAD:-true}" --argjson skip_tls_verify "${REGISTRY_SKIP_TLS_VERIFY:-false}" \
        --arg tls_mode "${REGISTRY_TLS_MODE:-}" --arg authority "${REGISTRY_AUTHORITY:-$HARBOR_DOMAIN:$HARBOR_PORT}" \
        --arg project_prefix "${REGISTRY_PROJECT_PREFIX:-}" --arg registry_ref "${REGISTRY_REF:-$HARBOR_DOMAIN:$HARBOR_PORT}" \
        --arg endpoint "$ENDPOINT_ADDRESS" --arg endpoint_type "$ENDPOINT_TYPE" --arg pod "$POD_CIDR" --arg svc "$SERVICE_CIDR" \
        --argjson local_storage "$LOCAL_STORAGE" --arg local_path "$LOCAL_PATH" \
        --arg verification_mode "${CLUSTER_VERIFY_MODE:-selected-node}" \
        --arg ntp_mode "$NTP_MODE" --arg ntp_node "$NTP_NODE" --arg ntp_sources "$NTP_SERVERS" \
        --arg nfs_mode "$NFS_MODE" --arg nfs_node "$NFS_NODE" --arg nfs_server "$NFS_SERVER" --arg nfs_path "$NFS_PATH" \
        --arg nfs_subdirs "${NFS_SUBDIRS:-}" --argjson nfs_csi_enabled "${NFS_CSI_ENABLED:-false}" \
        '{cluster:$cluster,scope:$scope,import_images:$import_images,kubernetes:$version,kubekey:$kk,registry:{mode:$registry_mode,address:$registry_address,domain:$domain,port:$port,vip:$vip,external_url:$external_url,username:$username,upload:$upload,skip_tls_verify:$skip_tls_verify,tls_mode:$tls_mode,authority:$authority,project_prefix:$project_prefix,registry_ref:$registry_ref},
          network:{endpoint:$endpoint,type:$endpoint_type,pod_cidr:$pod,service_cidr:$svc},storage:{local_enabled:$local_storage,local_path:$local_path},
          verification:{mode:$verification_mode},
          ntp:{mode:$ntp_mode,node:$ntp_node,sources:$ntp_sources},nfs:{mode:$nfs_mode,node:$nfs_node,server:$nfs_server,path:$nfs_path,subdirs:$nfs_subdirs,csi_enabled:$nfs_csi_enabled},nodes:.}' \
        "$RUN_DIR/ledger-nodes.jsonl" > "$RUN_DIR/ledger-input.json"
    python3 "$ROOT/lib/ledger.py" "$RUN_DIR/ledger-input.json" "$STATE_DIR" "$WF_FINGERPRINT" "$RUN_DIR"
    # One stable deliverable name for both CLI and Web downloads; the original
    # environment-ledger name remains for compatibility with existing runbooks.
    cp -f "$RUN_DIR/environment-ledger.xlsx" "$RUN_DIR/k8s_harbor_deployment_inventory.xlsx"
    local latest_dir='' tmp_stage
    if [ -n "${RISE_LEDGER_DIR:-}" ]; then
        safe_path "$RISE_LEDGER_DIR"
        latest_dir="${RISE_LEDGER_DIR%/}"
    elif [[ "$RUN_DIR" == "$ROOT/runtime/cli/"* ]]; then
        latest_dir="$ROOT/runtime/cli/${CLUSTER_NAME:-default}/ledger"
    elif [[ "$RUN_DIR" == "$ROOT/logs/"* ]]; then
        latest_dir="$ROOT/logs/${CLUSTER_NAME:-default}/ledger"
    elif [[ "$RUN_DIR" == "$ROOT/runs/"* ]]; then
        latest_dir="$ROOT/runs/${CLUSTER_NAME:-default}/ledger"
    fi
    if [ -n "$latest_dir" ] && [ "$RUN_DIR" != "$latest_dir" ]; then
        (
            umask 077
            mkdir -p "$latest_dir"
            chmod 700 "$latest_dir"
            tmp_stage=$(mktemp -d "${latest_dir}/.publish.XXXXXX")
            trap 'rm -rf -- "$tmp_stage"' EXIT
            cp -f "$RUN_DIR/environment-ledger.xlsx" "$RUN_DIR/k8s_harbor_deployment_inventory.xlsx" \
                "$RUN_DIR/environment-ledger.html" "$RUN_DIR/environment-ledger.json" "$tmp_stage/"
            local csv_file
            shopt -s nullglob
            for csv_file in "$RUN_DIR"/*.csv; do
                cp -f "$csv_file" "$tmp_stage/"
            done
            chmod 600 "$tmp_stage"/*
            rm -f "$latest_dir"/environment-ledger.* "$latest_dir/k8s_harbor_deployment_inventory.xlsx" "$latest_dir"/*.csv
            mv -f "$tmp_stage"/* "$latest_dir/"
            rmdir "$tmp_stage"
            trap - EXIT
        )
        log "台账已生成: $latest_dir/k8s_harbor_deployment_inventory.xlsx（最新固定目录: $latest_dir/；本次归档: $RUN_DIR/；兼容 environment-ledger.xlsx/HTML/JSON/CSV；不含密码）"
    else
        log "台账已生成: $RUN_DIR/k8s_harbor_deployment_inventory.xlsx（兼容 environment-ledger.xlsx；同时生成 JSON、HTML 和 CSV；不含密码）"
    fi
}
