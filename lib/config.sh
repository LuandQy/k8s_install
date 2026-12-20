#!/usr/bin/env bash
# Trusted env loading, defaults and validation; source via common.sh.
# No menu, credential prompt or node execution is performed by this module.
load_env() {
    local forced_noninteractive="${NONINTERACTIVE:-false}"
    ENV_FILE="${1:-$ROOT/cluster-vars.env}"
    [ -f "$ENV_FILE" ] || die "请先复制 cluster-vars.env.example 为 cluster-vars.env 并填写现场参数"
    ENV_FILE="$(cd -- "$(dirname -- "$ENV_FILE")" && pwd)/$(basename -- "$ENV_FILE")"
    # This is explicitly a trusted shell configuration, not an untrusted dotenv parser.
    . "$ENV_FILE"
    : "${COMPONENTS:=all}" "${IMPORT_IMAGES:=true}"
    [ -z "${CLI_COMPONENTS:-}" ] || COMPONENTS="$CLI_COMPONENTS"
    [ -z "${CLI_IMPORT_IMAGES:-}" ] || IMPORT_IMAGES="$CLI_IMPORT_IMAGES"
    case "$COMPONENTS" in all|harbor|k8s) ;; *) die 'COMPONENTS 必须为 all/harbor/k8s';; esac
    [[ "$IMPORT_IMAGES" = true || "$IMPORT_IMAGES" = false ]] || die 'IMPORT_IMAGES 必须为 true/false'
    [ "$forced_noninteractive" != true ] || NONINTERACTIVE=true
    local default_kube_version
    default_kube_version="$(default_kubernetes_version)" || die '无法从 configs/v*.yaml 发现 Kubernetes 版本'
    : "${KUBE_VERSION:=$default_kube_version}" "${KK_VERSION:=v4.0.10}" "${WORK_DIR:=/data/rise-deploy}"
    : "${PACKAGE_WORK_DIR:=/data/kubekey-package}" "${SSH_KEY:=/root/.ssh/rise_deploy}" "${ZONE:=cn}"
    : "${K8S_DOMAIN:=lb.rise.io}" "${ENDPOINT_TYPE:=$(schema_default ENDPOINT_TYPE)}"
    if [ "$ENDPOINT_TYPE" = kube-vip ] || [ "$ENDPOINT_TYPE" = external ]; then
        : "${ENDPOINT_ADDRESS:=$(schema_default ENDPOINT_ADDRESS)}"
    else
        : "${ENDPOINT_ADDRESS:=}"
    fi
    : "${POD_CIDR:=10.233.64.0/18}" "${SERVICE_CIDR:=10.233.0.0/18}"
    : "${REGISTRY_MODE:=harbor}" "${HARBOR_DOMAIN:=harbor.rise.io}" "${HARBOR_PORT:=443}" "${HARBOR_HTTP:=false}" "${HARBOR_VRRP_ID:=31}"
    : "${EXTERNAL_REGISTRY_URL:=}" "${REGISTRY_USERNAME:=}" "${REGISTRY_UPLOAD:=true}" "${REGISTRY_SKIP_TLS_VERIFY:=false}"
    : "${HARBOR_SOURCE_DIR:=/var/lib/harbor/data}" "${HARBOR_VIP:=}" "${HARBOR_PASSWORD:=}"
    DEFAULT_HARBOR_PASSWORD='Harbor@123456'
    : "${HARBOR_CA:=}" "${HARBOR_CERT:=}" "${HARBOR_KEY:=}"
    : "${PKI_ROOT_CERT:=}" "${PKI_ROOT_KEY:=}"
    : "${HARBOR_ADDRESS:=}" "${CLUSTER_VERIFY_MODE:=$(schema_default CLUSTER_VERIFY_MODE)}" "${INSTALL_NERDCTL:=$(schema_default INSTALL_NERDCTL)}"
    : "${LOCAL_STORAGE:=$(schema_default LOCAL_STORAGE)}" "${LOCAL_PATH:=/data/local-pv}" "${NFS_MODE:=$(schema_default NFS_MODE)}" "${NFS_NODE:=}" "${NFS_SERVER:=}" "${NFS_PATH:=$(schema_default NFS_PATH)}"
    if [ -z "${NFS_SUBDIRS+x}" ]; then NFS_SUBDIRS="$(schema_default NFS_SUBDIRS)"; fi
    : "${NFS_CSI_ENABLED:=$(schema_default NFS_CSI_ENABLED)}"
    : "${ARTIFACT_FILE:=}" "${ARTIFACT_SHA256:=}" "${DEPS_DIR:=}" "${DEPS_MODE:=bundle}" "${NTP_SERVERS:=}" "${SSH_PARALLEL:=5}" "${NONINTERACTIVE:=false}" "${PRE_DEPLOY_EXTENSIONS:=}"
    : "${CLUSTER_NAME:=rise}" "${STATE_DIR:=$ROOT/runtime/cli/$CLUSTER_NAME/state}" "${VALIDATION_SCOPE:=cluster}"
    : "${MIN_ROOT_FREE_GIB:=20}" "${ALLOW_ROOT_WORKDIR:=false}"
    : "${ENDPOINT_PORT:=6443}"
    : "${SSH_AUTH_MODE:=bootstrap}" "${NTP_MODE:=$(schema_default NTP_MODE)}" "${NTP_NODE:=}" "${NTP_ALLOW_LOCAL:=$(schema_default NTP_ALLOW_LOCAL)}"
    : "${SSH_KNOWN_HOSTS:=}" "${SSH_KNOWN_HOSTS_SHA256:=}"
    : "${NTP_MAX_CORRECTION:=0.5}" "${NFS_VERSION:=4}" "${NFS_ANON_UID:=65534}" "${NFS_ANON_GID:=65534}"
    need jq
    resolve_artifact_sha256_auto
    validate_env
    nfs_notice
    if [ "$COMPONENTS" != all ]; then
        ARCHES=()
        while IFS= read -r active; do parse_node "$active"; ARCHES+=("$NODE_ARCH"); done < <(active_node_lines)
    fi
}
resolve_artifact_sha256_auto() {
    [ -n "${ARTIFACT_FILE:-}" ] && [ -z "${ARTIFACT_SHA256:-}" ] || return 0
    local cand sha='' base manifest
    if [ -d "$ARTIFACT_FILE" ] && [ -f "$ARTIFACT_FILE/SHA256SUMS" ] && [ -f "$ARTIFACT_FILE/manifests.yaml" ]; then
        sha="$(sha256_file "$ARTIFACT_FILE/SHA256SUMS" 2>/dev/null || true)"
    elif [ -f "$ARTIFACT_FILE" ]; then
        for cand in "${ARTIFACT_FILE}.sha256" "${ARTIFACT_FILE%.*}.sha256"; do
            [ -f "$cand" ] || continue
            sha="$(grep -Eo '[a-fA-F0-9]{64}' "$cand" 2>/dev/null | head -n 1 || true)"
            [ -z "$sha" ] || break
        done
        if [ -z "$sha" ]; then
            base="$(basename -- "$ARTIFACT_FILE")"
            for manifest in "$(dirname -- "$ARTIFACT_FILE")/SHA256SUMS" "$(resolve_asset_subpath artifact)/SHA256SUMS"; do
                [ -f "$manifest" ] || continue
                sha="$(awk -v b="$base" '$1 ~ /^[a-fA-F0-9]{64}$/ {name=$2; sub(/^\*/,"",name); sub(/^\.\//,"",name); if (name==b || name ~ ("/" b "$")) {print tolower($1); exit}}' "$manifest" 2>/dev/null || true)"
                [ -z "$sha" ] || break
            done
        fi
    fi
    if [[ "$sha" =~ ^[a-fA-F0-9]{64}$ ]]; then
        ARTIFACT_SHA256="$(printf '%s' "$sha" | tr A-F a-f)"
    fi
}
validate_env() {
    supported_kubernetes_versions | grep -Fxq -- "$KUBE_VERSION" || die "Kubernetes 版本不在 configs/v*.yaml 支持范围: $KUBE_VERSION"
    case "$KK_VERSION" in v4.0.9|v4.0.10) ;; *) die "KubeKey 版本必须为 v4.0.9 或 v4.0.10，当前为 $KK_VERSION";; esac
    [[ "$HARBOR_VRRP_ID" =~ ^[0-9]{1,3}$ ]] && [ "$HARBOR_VRRP_ID" -ge 1 ] && [ "$HARBOR_VRRP_ID" -le 255 ] ||
        die 'HARBOR_VRRP_ID 必须为 1-255 的整数（仅 ha-harbor 使用）'
    [ "$REGISTRY_MODE" = ha-harbor ] || [ "$HARBOR_VRRP_ID" = 31 ] || log_warn 'HARBOR_VRRP_ID 只用于 ha-harbor；当前仓库模式会忽略该值'
    case "$ENDPOINT_TYPE" in local|kube-vip|haproxy|external) ;; *) die 'ENDPOINT_TYPE 无效';; esac
    case "$REGISTRY_MODE" in harbor|ha-harbor|external-registry) ;; *) die 'REGISTRY_MODE 无效';; esac
    case "${CLUSTER_VERIFY_MODE:-selected-node}" in selected-node|cross-node) ;; *) die 'CLUSTER_VERIFY_MODE 必须为 selected-node/cross-node';; esac
    [[ "${REGISTRY_UPLOAD:-true}" = true || "${REGISTRY_UPLOAD:-true}" = false ]] || die 'REGISTRY_UPLOAD 必须为 true/false'
    [[ "${REGISTRY_SKIP_TLS_VERIFY:-false}" = true || "${REGISTRY_SKIP_TLS_VERIFY:-false}" = false ]] || die 'REGISTRY_SKIP_TLS_VERIFY 必须为 true/false'
    [ "${REGISTRY_SKIP_TLS_VERIFY:-false}" = false ] || [ "$REGISTRY_MODE" = external-registry ] ||
        die 'REGISTRY_SKIP_TLS_VERIFY=true 仅允许用于 external-registry 模式'
    [[ "${REGISTRY_USERNAME:-}" != *$'\n'* && "${REGISTRY_USERNAME:-}" != *$'\r'* ]] || die 'REGISTRY_USERNAME 不能包含换行符'
    REGISTRY_AUTHORITY=''; REGISTRY_PROJECT_PREFIX=''; REGISTRY_REF=''; REGISTRY_HOST_IS_IP=false; REGISTRY_TLS_MODE=''
    if [ "$REGISTRY_MODE" = external-registry ]; then
        [ "$COMPONENTS" = k8s ] || die 'external-registry 仅支持 COMPONENTS=k8s；不安装或管理外部仓库'
        need python3
        local parsed_url=''
        parsed_url=$(PYTHONDONTWRITEBYTECODE=1 python3 "$ROOT/lib/oci-registry.py" parse-url "${EXTERNAL_REGISTRY_URL:-}" --shell) || exit 1
        local PARSED_SCHEME='' PARSED_PLAIN_HTTP='' PARSED_HOST='' PARSED_PORT='' PARSED_AUTHORITY='' PARSED_PROJECT_PREFIX='' PARSED_REGISTRY_REF='' PARSED_HOST_IS_IP=''
        eval "$parsed_url"
        HARBOR_DOMAIN="$PARSED_HOST"
        HARBOR_PORT="$PARSED_PORT"
        HARBOR_HTTP="$PARSED_PLAIN_HTTP"
        REGISTRY_AUTHORITY="$PARSED_AUTHORITY"
        REGISTRY_PROJECT_PREFIX="$PARSED_PROJECT_PREFIX"
        REGISTRY_REF="$PARSED_REGISTRY_REF"
        REGISTRY_HOST_IS_IP="$PARSED_HOST_IS_IP"
        [ "$HARBOR_HTTP" = false ] || [ "$REGISTRY_SKIP_TLS_VERIFY" = false ] || die 'http:// 仓库无需且禁止开启 REGISTRY_SKIP_TLS_VERIFY'
        [ "$HARBOR_HTTP" = false ] || [ -z "$HARBOR_CA" ] || die 'http:// 仓库不接收 HARBOR_CA'
        [ "$REGISTRY_SKIP_TLS_VERIFY" = false ] || [ -z "$HARBOR_CA" ] || die '开启跳过 TLS 校验时请留空 HARBOR_CA（两者互斥）'
        [ -z "$HARBOR_CA" ] || safe_path "$HARBOR_CA"
        if [ -n "$HARBOR_ADDRESS" ]; then
            ipv4 "$HARBOR_ADDRESS" || die 'HARBOR_ADDRESS 必须为有效 IPv4'
            number=$(ip_number "$HARBOR_ADDRESS")
            [ "$number" -ge 16777216 ] && [ "$number" -lt 3758096384 ] &&
                { [ "$number" -lt 2130706432 ] || [ "$number" -gt 2147483647 ]; } &&
                { [ "$number" -lt 2851995648 ] || [ "$number" -gt 2852061183 ]; } || die '外部仓库解析 IP 不能为回环、未指定、链路本地或组播地址'
            [ "$REGISTRY_HOST_IS_IP" != true ] || [ "$HARBOR_ADDRESS" = "$HARBOR_DOMAIN" ] || die '仓库地址已填 IPv4，HARBOR_ADDRESS 必须与之一致或留空'
        fi
        [ -z "$HARBOR_CERT$HARBOR_KEY$HARBOR_VIP" ] || die 'external-registry 不接收服务器证书/私钥或受管 VIP'
        [ "$HARBOR_DOMAIN" != "$K8S_DOMAIN" ] || die '外部仓库域名与 Kubernetes API 域名不能相同'
        if [ "$HARBOR_HTTP" = true ]; then
            REGISTRY_TLS_MODE='plain-http'
        elif [ "$REGISTRY_SKIP_TLS_VERIFY" = true ]; then
            REGISTRY_TLS_MODE='skip-verify'
        elif [ -n "$HARBOR_CA" ]; then
            REGISTRY_TLS_MODE='custom-ca'
        else
            REGISTRY_TLS_MODE='system-ca'
        fi
    else
        [ -z "$HARBOR_ADDRESS" ] || die 'HARBOR_ADDRESS 仅用于 external-registry 模式'
        REGISTRY_USERNAME='admin'
        REGISTRY_AUTHORITY="$HARBOR_DOMAIN:$HARBOR_PORT"
        REGISTRY_REF="$REGISTRY_AUTHORITY"
        if [ "$HARBOR_HTTP" = true ]; then REGISTRY_TLS_MODE='plain-http'; else REGISTRY_TLS_MODE='custom-ca'; fi
    fi
    if [ -n "${PKI_ROOT_CERT}${PKI_ROOT_KEY}" ]; then
        [ -n "$PKI_ROOT_CERT" ] && [ -n "$PKI_ROOT_KEY" ] ||
            die '自带根 CA 需要同时填写 PKI_ROOT_CERT 和 PKI_ROOT_KEY'
        safe_path "$PKI_ROOT_CERT"; safe_path "$PKI_ROOT_KEY"
        [ "$PKI_ROOT_CERT" != "$PKI_ROOT_KEY" ] || die 'PKI_ROOT_CERT 与 PKI_ROOT_KEY 不能相同'
    fi
    case "$DEPS_MODE" in preinstalled|bundle) ;; *) die 'DEPS_MODE 无效（仅支持 bundle 或 preinstalled，iso 模式已移除）';; esac
    case "${SSH_AUTH_MODE:-bootstrap}" in bootstrap|key|password) ;; *) die 'SSH_AUTH_MODE 无效';; esac
    if [ -n "${SSH_KNOWN_HOSTS:-}" ]; then
        safe_path "$SSH_KNOWN_HOSTS"
    fi
    case "${NTP_MODE:-existing}" in existing|external|node) ;; *) die 'NTP_MODE 无效';; esac
    [[ "${NTP_ALLOW_LOCAL:-false}" = true || "${NTP_ALLOW_LOCAL:-false}" = false ]] || die 'NTP_ALLOW_LOCAL 无效'
    [[ "${NTP_MAX_CORRECTION:-0.5}" =~ ^[0-9]+([.][0-9]+)?$ ]] || die 'NTP_MAX_CORRECTION 无效'
    awk -v n="${NTP_MAX_CORRECTION:-0.5}" 'BEGIN {exit !(n>0)}' || die 'NTP_MAX_CORRECTION 必须大于零'
    [[ "${NFS_VERSION:-4}" = 4 || "${NFS_VERSION:-4}" = 3 ]] || die 'NFS_VERSION 只支持 3/4'
    [[ "${NFS_ANON_UID:-65534}" =~ ^[0-9]{1,9}$ && "${NFS_ANON_GID:-65534}" =~ ^[0-9]{1,9}$ ]] || die 'NFS UID/GID 无效'
    local source
    # Declare first: read -a on an empty line leaves an undeclared array unset,
    # which breaks the expansion below under "set -u" on older Bash.
    local -a sources=()
    IFS=, read -r -a sources <<< "${NTP_SERVERS:-}"
    for source in "${sources[@]}"; do [[ "$source" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || die 'NTP_SERVERS 必须是逗号分隔的 IP/域名'; done
    [ "${NTP_MODE:-existing}" != external ] || [ -n "${NTP_SERVERS:-}" ] || die 'external NTP 需要 NTP_SERVERS'
    case "$NFS_MODE" in none|new|existing) ;; *) die 'NFS_MODE 无效';; esac
    case "$LOCAL_STORAGE:$HARBOR_HTTP:$NONINTERACTIVE:${INSTALL_NERDCTL:-true}:${NFS_CSI_ENABLED:-false}" in *[!a-z:]* ) die '布尔配置无效';; esac
    local val line role names=' ' addresses=' ' locals=0 first last lo hi number explicit_etcd=0
    for val in "$LOCAL_STORAGE" "$HARBOR_HTTP" "$NONINTERACTIVE" "${INSTALL_NERDCTL:-true}" "${NFS_CSI_ENABLED:-false}"; do [[ "$val" = true || "$val" = false ]] || die '布尔字段只能是 true/false'; done
    [ "$COMPONENTS" = harbor ] || [ "${NFS_CSI_ENABLED:-false}" != true ] || [ "$NFS_MODE" != none ] || die '启用 K8s NFS CSI（NFS_CSI_ENABLED=true）时，NFS_MODE 不能为 none'
    if [ -n "${NFS_SUBDIRS:-}" ]; then
        [[ "$NFS_SUBDIRS" != ,* && "$NFS_SUBDIRS" != *, && "$NFS_SUBDIRS" != *,,* ]] ||
            die 'NFS_SUBDIRS 不能包含空子目录名'
        local raw_subdir seg normalized_subdirs='' seen_subdirs=','
        local -a raw_subdirs=()
        IFS=, read -r -a raw_subdirs <<< "$NFS_SUBDIRS"
        for raw_subdir in "${raw_subdirs[@]}"; do
            seg="${raw_subdir#/}"
            [[ "$seg" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]] ||
                die "NFS_SUBDIRS 包含非法子目录名（仅允许单级目录名，可带前导 /，禁止 .. 或空格）: $raw_subdir"
            [[ "$seen_subdirs" != *",$seg,"* ]] || die "NFS_SUBDIRS 包含重复子目录名: $seg"
            seen_subdirs="$seen_subdirs$seg,"
            normalized_subdirs="${normalized_subdirs:+$normalized_subdirs,}$seg"
        done
        NFS_SUBDIRS="$normalized_subdirs"
    fi
    for val in "$K8S_DOMAIN" "$HARBOR_DOMAIN"; do [[ "$val" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || die '域名格式无效'; done
    [[ "$HARBOR_PORT" =~ ^[0-9]+$ && "$ENDPOINT_PORT" =~ ^[0-9]+$ && "$SSH_PARALLEL" =~ ^[0-9]+$ ]] || die '端口或并发数无效'
    [ "$HARBOR_PORT" -ge 1 ] && [ "$HARBOR_PORT" -le 65535 ] && [ "$ENDPOINT_PORT" -ge 1 ] && [ "$ENDPOINT_PORT" -le 65535 ] || die '端口越界'
    [ "$SSH_PARALLEL" -ge 1 ] && [ "$SSH_PARALLEL" -le 32 ] || die '并发数必须为 1-32'
    [[ "$CLUSTER_NAME" =~ ^[a-z][a-z0-9-]*$ ]] || die 'CLUSTER_NAME 无效'
    case "$VALIDATION_SCOPE" in cluster|workers) ;; *) die '校验范围无效';; esac
    [[ "$MIN_ROOT_FREE_GIB" =~ ^[1-9][0-9]{0,4}$ ]] || die 'MIN_ROOT_FREE_GIB 必须为1-99999的整数'
    [[ "$ALLOW_ROOT_WORKDIR" = true || "$ALLOW_ROOT_WORKDIR" = false ]] || die 'ALLOW_ROOT_WORKDIR 必须为 true/false'
    [ -z "$ENDPOINT_ADDRESS" ] || ipv4 "$ENDPOINT_ADDRESS" || die 'ENDPOINT_ADDRESS 无效'
    [ "$ENDPOINT_TYPE" != haproxy ] || [ -z "$ENDPOINT_ADDRESS" ] || die 'haproxy 模式无需填写 ENDPOINT_ADDRESS'
    [ "$ENDPOINT_TYPE" != kube-vip ] || [ -n "$ENDPOINT_ADDRESS" ] || die 'kube-vip 需要 ENDPOINT_ADDRESS'
    [ "$ENDPOINT_TYPE" != external ] || [ -n "$ENDPOINT_ADDRESS" ] || die 'external 需要 ENDPOINT_ADDRESS'
    for val in "$WORK_DIR" "$PACKAGE_WORK_DIR" "$HARBOR_SOURCE_DIR" "$LOCAL_PATH" "$NFS_PATH"; do safe_path "$val"; done
    [ -z "$DEPS_DIR" ] || safe_path "$DEPS_DIR"
    WORK_DIR="${WORK_DIR%/}"; HARBOR_SOURCE_DIR="${HARBOR_SOURCE_DIR%/}"
    case "$HARBOR_SOURCE_DIR" in /var/lib/docker|/var/lib/containerd|/var/lib/kubelet) die 'Harbor 源目录与其他组件冲突';; esac
    read -r first last <<< "$(cidr_bounds "$POD_CIDR")"
    read -r lo hi <<< "$(cidr_bounds "$SERVICE_CIDR")"
    [ "$first" -gt "$hi" ] || [ "$lo" -gt "$last" ] || die 'Pod 与 Service CIDR 重叠'
    CONTROL_PLANES=(); WORKERS=(); ETCD_NODES=(); REGISTRY_NODES=(); NFS_NODES=(); ARCHES=()
    local normalized_nodes='' k8s_nodes_count=0
    [ -n "${NODES:-}" ] || die '节点清单为空'
    while IFS= read -r line; do
        parse_node "$line"
        [[ "$NODE_NAME" =~ ^[a-z][a-z0-9-]*$ && "$names" != *" $NODE_NAME "* ]] || die '节点名称无效或重复'
        names="$names$NODE_NAME "
        ipv4 "$NODE_ADDRESS" && ipv4 "$NODE_INTERNAL" || die '节点 IPv4 无效'
        [[ "$addresses" != *" $NODE_INTERNAL "* ]] || die '内部 IP 重复'
        addresses="$addresses$NODE_INTERNAL "
        for val in "$NODE_ADDRESS" "$NODE_INTERNAL"; do
            number="$(ip_number "$val")"
            { [ "$number" -lt "$first" ] || [ "$number" -gt "$last" ]; } && { [ "$number" -lt "$lo" ] || [ "$number" -gt "$hi" ]; } || die '节点地址与集群 CIDR 冲突'
            if [ "$REGISTRY_MODE" = external-registry ]; then
                [ -z "$HARBOR_ADDRESS" ] || [ "$number" -ne "$(ip_number "$HARBOR_ADDRESS")" ] || die '外部仓库解析 IP 不能与受管节点相同'
                [ "${REGISTRY_HOST_IS_IP:-false}" != true ] || [ "$number" -ne "$(ip_number "$HARBOR_DOMAIN")" ] || die '外部仓库 IP 不能与受管节点相同'
            fi
        done
        [[ "$NODE_USER" =~ ^[a-z_][a-z0-9_-]*$ && "$NODE_PORT" =~ ^[0-9]+$ ]] || die 'SSH 用户或端口无效'
        [ "$NODE_PORT" -ge 1 ] && [ "$NODE_PORT" -le 65535 ] || die 'SSH 端口越界'
        case "$NODE_ARCH" in amd64|arm64) ;; *) die '节点架构无效';; esac
        case "$NODE_OS" in
            ubuntu-24.04-debs|ubuntu-22.04-debs|kylin-v10SP3-2403-rpms) ;;
            *)
                if ! python3 "$ROOT/lib/os-deps.py" validate "$NODE_OS" --deps-dir "${DEPS_DIR:-$(resolve_asset_subpath deps)}" >/dev/null 2>&1; then
                    die 'OS 依赖包无效'
                fi;;
        esac
        case "$NODE_CONNECTION" in local) locals=$((locals+1));; ssh) ;; *) die '连接方式无效';; esac
        [ "$locals" -le 1 ] || die '仅允许一个 local 节点'
        safe_path "$NODE_DATA"
    if declare -F extensions_validate_csv >/dev/null 2>&1; then
        extensions_validate_csv "${PRE_DEPLOY_EXTENSIONS:-}"
    fi
    case "$NODE_DATA_MODE" in auto|format|existing|native|provision|reuse) ;; *) die '数据盘模式无效';; esac
        [[ -z "$NODE_DEVICE" || "$NODE_DEVICE" =~ ^/dev/[a-zA-Z0-9_./-]+$ ]] || die '设备路径无效'
        [[ -z "$NODE_PASS_ENV" || "$NODE_PASS_ENV" =~ ^[A-Z_][A-Z0-9_]*$ ]] || die '密码变量名无效'
        IFS=, read -r -a role_list <<< "$NODE_ROLES"
        for role in "${role_list[@]}"; do case "$role" in control_plane|worker|etcd|registry|nfs|ntp) ;; *) die '角色无效';; esac; done
        if [ "$VALIDATION_SCOPE" = workers ]; then
            [ "$NODE_ROLES" = worker ] || die '新增节点仅允许 worker 角色'
        else
            if has_role etcd; then explicit_etcd=$((explicit_etcd + 1)); fi
            if has_role etcd && ! has_role control_plane; then die 'etcd 必须与 master 同机'; fi
            if has_role control_plane && ! has_role etcd; then NODE_ROLES="$NODE_ROLES,etcd"; fi
        fi
        normalized_nodes="$normalized_nodes$NODE_NAME|$NODE_ADDRESS|$NODE_INTERNAL|$NODE_USER|$NODE_PORT|$NODE_ARCH|$NODE_OS|$NODE_ROLES|$NODE_CONNECTION|$NODE_DATA|$NODE_DATA_MODE|$NODE_DEVICE|$NODE_PASS_ENV
"
        has_role control_plane && CONTROL_PLANES+=("$NODE_NAME")
        has_role worker && WORKERS+=("$NODE_NAME")
        if has_role control_plane || has_role worker; then k8s_nodes_count=$((k8s_nodes_count + 1)); fi
        has_role etcd && ETCD_NODES+=("$NODE_NAME")
        has_role registry && REGISTRY_NODES+=("$NODE_NAME")
        ARCHES+=("$NODE_ARCH")
    done < <(node_lines)
    NODES="$normalized_nodes"
    # Self-hosted NTP/NFS defaults deliberately select the first control plane.
    # Explicit node names are never invented when an operator supplied a topology.
    if [ "${NTP_MODE:-existing}" = node ] && [ -z "${NTP_NODE:-}" ] && [ "${#CONTROL_PLANES[@]}" -gt 0 ]; then
        NTP_NODE="${CONTROL_PLANES[0]}"
    fi
    if [ "${NFS_MODE:-none}" = new ] && [ -z "${NFS_NODE:-}" ] && [ "${#CONTROL_PLANES[@]}" -gt 0 ]; then
        NFS_NODE="${CONTROL_PLANES[0]}"
    fi
    if [ "$VALIDATION_SCOPE" != workers ] && [ "$COMPONENTS" != harbor ] && [ "${CLUSTER_VERIFY_MODE:-selected-node}" = cross-node ]; then
        if [ "$k8s_nodes_count" -lt 2 ]; then
            if [ "${_RISE_VERIFY_FALLBACK_NOTICED:-false}" != true ]; then
                _RISE_VERIFY_FALLBACK_NOTICED=true
                log_warn '当前仅 1 个 Kubernetes 节点，跨节点网络验收（cross-node）至少需要 2 个节点；已自动切换为单控制节点验收（selected-node）。'
            fi
            CLUSTER_VERIFY_MODE=selected-node
        else
            [ "$(printf '%s\n' "${ARCHES[@]}" | sort -u | wc -l)" -eq 1 ] || die 'cross-node 暂不支持混合架构'
        fi
    fi
    [ "$VALIDATION_SCOPE" != workers ] || return 0
    if [ "$COMPONENTS" != harbor ]; then
    [ "$explicit_etcd" -eq 0 ] || [ "$explicit_etcd" -eq "${#CONTROL_PLANES[@]}" ] || die '显式声明 etcd 时必须与全部 master 一一对应，禁止部分 master 挂载 etcd'
    [ "${#CONTROL_PLANES[@]}" -ge 1 ] && [ "$(( ${#CONTROL_PLANES[@]} % 2 ))" -eq 1 ] || die 'master 与 etcd 节点数量必须为 1、3、5 等正奇数，避免高可用脑裂'
    [ "${#CONTROL_PLANES[@]}" -eq "${#ETCD_NODES[@]}" ] || die 'etcd 必须与 master 一一对应'
    [ "${#CONTROL_PLANES[@]}" -lt 3 ] || [ "$ENDPOINT_TYPE" != local ] || die '多 master 高可用（3、5… 节点）必须使用 kube-vip、haproxy 或 external'
    [ "$ENDPOINT_TYPE" != kube-vip ] || [[ "$addresses" != *" $ENDPOINT_ADDRESS "* ]] || die 'API VIP 与节点地址冲突'
    fi
    if [ "$REGISTRY_MODE" = external-registry ]; then
        [ "${#REGISTRY_NODES[@]}" -eq 0 ] || die 'external-registry 不能声明 registry 节点；外部仓库不进入 inventory'
        local ext_reg_ip="${HARBOR_ADDRESS:-}"
        [ -n "$ext_reg_ip" ] || [ "${REGISTRY_HOST_IS_IP:-false}" != true ] || ext_reg_ip="$HARBOR_DOMAIN"
        if [ -n "$ext_reg_ip" ]; then
            number=$(ip_number "$ext_reg_ip")
            { [ "$number" -lt "$first" ] || [ "$number" -gt "$last" ]; } && { [ "$number" -lt "$lo" ] || [ "$number" -gt "$hi" ]; } || die '外部仓库地址与集群 CIDR 冲突'
            [ -z "$ENDPOINT_ADDRESS" ] || [ "$ext_reg_ip" != "$ENDPOINT_ADDRESS" ] || die '外部仓库 IP 与 API 入口地址不能相同'
        fi
    elif [ "$REGISTRY_MODE" = ha-harbor ]; then
        [ "${#REGISTRY_NODES[@]}" -ge 2 ] && ipv4 "$HARBOR_VIP" || die 'HA Harbor 需要两台仓库节点和 VIP'
        [[ "$addresses" != *" $HARBOR_VIP "* ]] || die 'Harbor VIP 与节点 IP 冲突'
        [ -z "$ENDPOINT_ADDRESS" ] || [ "$HARBOR_VIP" != "$ENDPOINT_ADDRESS" ] || die 'Harbor VIP 与 API 入口不能相同'
    else
        [ "${#REGISTRY_NODES[@]}" -eq 1 ] && [ -z "$HARBOR_VIP" ] || die 'Harbor 模式只允许一台仓库节点且不能配置 VIP'
    fi
    if [ "${NTP_MODE:-existing}" = node ]; then
        [[ "$names" = *" $NTP_NODE "* && -n "$NTP_NODE" ]] || die 'NTP_NODE 不存在'
        [ -n "$NTP_SERVERS" ] || [ "$NTP_ALLOW_LOCAL" = true ] || die '离线本地时间源必须显式设置 NTP_ALLOW_LOCAL=true'
    fi
    if [ "$COMPONENTS" != harbor ]; then
        if [ "$NFS_MODE" = new ]; then [[ "$names" = *" $NFS_NODE "* ]] || die 'NFS_NODE 不存在'; NFS_NODES=("$NFS_NODE"); fi
        [ "$NFS_MODE" != existing ] || [[ "$NFS_SERVER" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || die '需要有效 NFS_SERVER'
    fi
    if [ "$REGISTRY_MODE" != external-registry ] && [ -n "$HARBOR_CERT$HARBOR_KEY" ]; then
        log_warn '受管 Harbor 的服务证书由 KubeKey 生成并校验 SAN；HARBOR_CERT/HARBOR_KEY 不会改变 Harbor 实际证书。需要自带 CA 时请预置 WORK_DIR/pki/root.crt 与 root.key，再让 KubeKey 以此签发'
    fi
    if [ "$COMPONENTS" = k8s ] && [ -n "$HARBOR_CA" ] && [ -z "$HARBOR_CERT$HARBOR_KEY" ]; then
        [ "$HARBOR_HTTP" = false ] || die 'HTTP 仓库不能设置 CA'
    elif [ -n "$HARBOR_CA$HARBOR_CERT$HARBOR_KEY" ]; then
        [ -n "$HARBOR_CA" ] && [ -n "$HARBOR_CERT" ] && [ -n "$HARBOR_KEY" ] && [ "$HARBOR_HTTP" = false ] || die '外部 TLS 需同时提供 CA、证书和密钥'
    fi
    if [ "$COMPONENTS" != harbor ] && [ "$REGISTRY_MODE" != external-registry ] && [ "$HARBOR_HTTP" = true ]; then
        die '含 K8s 的部署流程（COMPONENTS=all/k8s）要求 Harbor 启用 HTTPS（HARBOR_HTTP=false）；仅 COMPONENTS=harbor 时可使用 HTTP'
    fi
}
silent_preflight() {
    local line
    if [ "${stage:-}" = all ] || [ "${stage:-}" = init ]; then
        while IFS= read -r line; do
            parse_node "$line"
            if [ "$NODE_DATA_MODE" != existing ] && [ "$NODE_DATA_MODE" != native ] && [ "$NODE_DATA_MODE" != reuse ]; then
                if [ "${RISE_ALLOW_FORMAT:-false}" = true ] && [ "${RISE_CONFIRM_CLUSTER:-}" = "$CLUSTER_NAME" ]; then
                    :
                else
                    die '未授权磁盘格式化：provision/format/auto 策略必须显式传入 --allow-format --confirm-cluster <集群名>'
                fi
            fi
        done < <(node_lines)
    fi
    if [ "$COMPONENTS" != k8s ] && { [ "${stage:-}" = all ] || [ "${stage:-}" = install ]; }; then validate_password; fi
}
