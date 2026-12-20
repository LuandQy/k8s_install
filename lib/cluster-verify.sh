#!/usr/bin/env bash
# Execute from one control-plane node; optional probes cover all Kubernetes nodes.
cluster_verify() {
    local row selected='' remote rc=0 ca base="$RUN_DIR/cluster-verify-input.json" summary_items=''
    jq -n '{schema:1,status:"failed",phase:"controller-preflight",error:"Controller prerequisite did not complete; see stage error log",resources_retained:false,cleanup:{status:"not_started"}}' > "$RUN_DIR/cluster-verify-evidence.json"
    need python3
    while IFS= read -r row; do
        parse_node "$row"
        if has_role control_plane; then selected="$row"; break; fi
    done < <(node_lines)
    [ -n "$selected" ] || die 'cluster-verify 需要一个已配置的控制平面'
    ca="${HARBOR_CA:-$WORK_DIR/pki/root.crt}"
    if [ "${REGISTRY_MODE:-harbor}" = external-registry ]; then
        if [ "${REGISTRY_TLS_MODE:-system-ca}" = custom-ca ]; then
            [ -s "$ca" ] || die 'cluster-verify 自定义 CA 模式缺少 HARBOR_CA'
        else
            ca="$RUN_DIR/harbor-ca-placeholder.pem"
            printf 'No custom registry CA (%s)\n' "${REGISTRY_TLS_MODE:-system-ca}" > "$ca"
        fi
    else
        [ -s "$ca" ] || die 'cluster-verify 缺少公开 Harbor CA'
        [ "$HARBOR_HTTP" = false ] || die 'cluster-verify 的严格 TLS 验收不支持 HTTP Harbor'
    fi
    parse_node "$selected"
    node_lines | jq -Rn '[inputs|split("|")|{name:.[0],ip:.[2],arch:.[5],roles:(.[7]|split(",")),data_path:.[9],data_mode:.[10]}]' > "$RUN_DIR/cluster-verify-nodes.json"
    local api_ips_json
    if [ "${ENDPOINT_TYPE:-local}" = haproxy ]; then
        api_ips_json=$(jq -c '[.[] | select(.roles | index("control_plane") != null) | .ip] | unique' "$RUN_DIR/cluster-verify-nodes.json")
    else
        api_ips_json=$(jq -nc --arg ip "${ENDPOINT_ADDRESS:-$NODE_INTERNAL}" '[$ip]')
    fi
    local verify_mode="${CLUSTER_VERIFY_MODE:-selected-node}" k8s_arch_count=1
    k8s_arch_count=$(jq -r '[.[] | select((.roles | index("control_plane") != null) or (.roles | index("worker") != null)) | .arch] | unique | length' "$RUN_DIR/cluster-verify-nodes.json")
    if [ "$verify_mode" = cross-node ] && [ "${k8s_arch_count:-1}" -gt 1 ]; then
        log_warn "检测到异构多架构 K8s 节点（共 ${k8s_arch_count} 种架构），cross-node 工具包跨架构传输暂不支持，已自动降级为 selected-node 模式"
        verify_mode=selected-node
    fi
    jq -n --slurpfile nodes "$RUN_DIR/cluster-verify-nodes.json" \
        --arg cluster "$CLUSTER_NAME" --arg version "$KUBE_VERSION" --arg api "$K8S_DOMAIN" \
        --arg api_ip "${ENDPOINT_ADDRESS:-$NODE_INTERNAL}" --argjson api_ips "$api_ips_json" \
        --arg endpoint_type "${ENDPOINT_TYPE:-local}" --argjson api_port "$ENDPOINT_PORT" \
        --arg harbor "$HARBOR_DOMAIN" --arg harbor_ip "$(component_registry_address || true)" --argjson harbor_port "$HARBOR_PORT" \
        --arg registry_mode "${REGISTRY_MODE:-harbor}" --arg authority "${REGISTRY_REF:-$HARBOR_DOMAIN:$HARBOR_PORT}" \
        --arg tls_mode "${REGISTRY_TLS_MODE:-custom-ca}" --argjson plain_http "${HARBOR_HTTP:-false}" \
        --argjson skip_tls "${REGISTRY_SKIP_TLS_VERIFY:-false}" \
        --argjson storage "$LOCAL_STORAGE" --arg local_path "$LOCAL_PATH" \
        --arg verification_mode "$verify_mode" \
        --arg fingerprint "$(cat "$WF_DIR/fingerprint")" \
        '{schema:1,cluster:$cluster,version:$version,nodes:$nodes[0],api:{host:$api,port:$api_port,ip:$api_ip,ips:$api_ips,type:$endpoint_type},harbor:{mode:$registry_mode,host:$harbor,port:$harbor_port,ip:$harbor_ip,authority:$authority,tls_mode:$tls_mode,plain_http:$plain_http,skip_tls_verify:$skip_tls},storage:{enabled:$storage,path:$local_path},verification:{mode:$verification_mode},fingerprint:$fingerprint}' > "$base"
    # Receipt checks and image selection finish before any node or cluster mutation.
    python3 "$ROOT/lib/cluster_verify.py" config --base "$base" \
        --registry-receipt "$WF_DIR/images-verify.json" --node-receipt "$WF_DIR/node-images-verify.json" \
        --identity-dir "$STATE_DIR" --ca "$ca" --output "$RUN_DIR/cluster-verify-config.json" || {
        die 'cluster-verify 前置校验失败；请查看上方 [cluster-verify ERROR] 具体原因（如单节点误用 cross-node 或诊断镜像未通过验收）'; }
    parse_node "$selected"
    cat > "$RUN_DIR/cluster-verify-allocate.sh" <<'EOF'
set -eu
[ "$(id -u)" = 0 ]
command -v python3 >/dev/null
umask 077
mktemp -d /var/tmp/rise-cluster-verify.XXXXXXXX
EOF
    remote=$(node_run "$RUN_DIR/cluster-verify-allocate.sh") || die '无法准备功能验收节点工作目录'
    [[ "$remote" =~ ^/var/tmp/rise-cluster-verify\.[a-zA-Z0-9]{8}$ ]] || die '功能验收返回了不安全的工作目录'
    printf '%s\n' "$remote" > "$RUN_DIR/cluster-verify-remote-dir"
    node_upload "$ROOT/lib/cluster_verify.py" "$remote/cluster_verify.py"
    node_upload "$RUN_DIR/cluster-verify-config.json" "$remote/config.json"
    node_upload "$ca" "$remote/harbor-ca.pem"
    cat > "$RUN_DIR/cluster-verify-execute.sh" <<'EOF'
set -eu
cd "$1"
printf '%s  cluster_verify.py\n%s  config.json\n%s  harbor-ca.pem\n' "$2" "$3" "$4" | sha256sum -c - >&2
exec python3 ./cluster_verify.py run --config ./config.json --output-dir "$1"
EOF
    log "功能验收模式=${verify_mode}（执行节点=${NODE_NAME}；LocalPV PVC=${LOCAL_STORAGE}）；HA 演练需另行测试。节点证据: $remote"
    log "功能验收内容：① CoreDNS 与 API 域名解析 ② API Server TLS 证书与错误 CA 拒连 ③ 镜像仓库连通/TLS ④ Service ClusterIP/FQDN 转发 ⑤ LocalPV PVC 写入与重建持久化(若开启) ⑥ 跨节点全对连通(仅 cross-node) ⑦ 临时资源按 UID 清理与内核 I/O 守卫"
    node_run "$RUN_DIR/cluster-verify-execute.sh" "$remote" \
        "$(sha256_file "$ROOT/lib/cluster_verify.py")" "$(sha256_file "$RUN_DIR/cluster-verify-config.json")" "$(sha256_file "$ca")" \
        > "$RUN_DIR/cluster-verify-return.json" 2> "$RUN_DIR/cluster-verify-node.log" || rc=$?
    if jq -e '.schema==1 and (.status=="passed" or .status=="failed")' "$RUN_DIR/cluster-verify-return.json" >/dev/null 2>&1; then
        mv "$RUN_DIR/cluster-verify-return.json" "$RUN_DIR/cluster-verify-evidence.json"
    else
        jq -n --arg node "$NODE_NAME" --arg path "$remote" --argjson code "$rc" \
            '{schema:1,status:"failed",phase:"node-execution",error:"Node did not return complete evidence; inspect remote evidence and node log",exit_code:$code,node:$node,resources_retained:true,remote_evidence_dir:$path,cleanup:{status:"unknown"}}' > "$RUN_DIR/cluster-verify-evidence.json"
        [ "$rc" -ne 0 ] || rc=1
    fi
    if [ "$rc" -ne 0 ]; then
        if declare -F progress_error_summary >/dev/null; then progress_error_summary "$RUN_DIR/cluster-verify-node.log"; fi
        jq -r '"[cluster-verify ERROR] phase="+(.phase//"unknown")+" "+(.error//"node execution failed")' "$RUN_DIR/cluster-verify-evidence.json" >&2
        log "功能验收停止，保留本次资源和证据；节点=$NODE_NAME 目录=$remote 日志=$RUN_DIR/cluster-verify-node.log"
        return "$rc"
    fi
    jq -e '.status=="passed" and .cleanup.status=="passed" and .cleanup.namespace_absent==true and .io_guard.status=="passed"' \
        "$RUN_DIR/cluster-verify-evidence.json" >/dev/null || die '功能验收未返回完整成功证据'
    summary_items=$(jq -r '[(.checks | to_entries[] | "\(.key)=\(.value.status // .value)"), "cleanup=" + (.cleanup.status // "unknown"), "io_guard=" + (.io_guard.status // "unknown")] | join(", ")' "$RUN_DIR/cluster-verify-evidence.json" 2>/dev/null || true)
    [ -z "$summary_items" ] || log "集群功能验收逐项通过：$summary_items"
}
