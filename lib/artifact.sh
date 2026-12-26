#!/usr/bin/env bash
. "$ROOT/lib/artifact-requirements.sh"
preflight_artifact() {
    if [ "$DEPS_MODE" = bundle ]; then
        local line
        while IFS= read -r line; do
            parse_node "$line"
            resolve_deps_bundle_archive "$NODE_OS" "$NODE_ARCH" >/dev/null
        done < <(active_node_lines)
    fi
    if [ -n "$ARTIFACT_FILE" ]; then
        verify_artifact
        stage_tools
    fi
}
verify_artifact() {
    [ -f "$ARTIFACT_FILE" ] || [ -d "$ARTIFACT_FILE" ] || die '离线制品不存在'
    [[ "$ARTIFACT_SHA256" =~ ^[a-fA-F0-9]{64}$ ]] || die '离线部署必须填写 ARTIFACT_SHA256'
    local expected_sha real_art stat_sig cache_dir='' cache_hit=false
    expected_sha="$(printf '%s' "$ARTIFACT_SHA256" | tr A-F a-f)"
    # Never derive an empty requirement list: an unparsable version template would
    # otherwise turn the member check below into a no-op.
    artifact_vars_check || die '组件版本文件不完整；不能生成离线包必需成员清单'
    if [ -d "$ARTIFACT_FILE" ]; then
        [ -f "$ARTIFACT_FILE/SHA256SUMS" ] || die '离线制品目录缺少 SHA256SUMS'
        [ -f "$ARTIFACT_FILE/manifests.yaml" ] || die '离线制品目录缺少 manifests.yaml'
        real_art="$(cd "$ARTIFACT_FILE" && pwd -P)"
        stat_sig="$(stat -c '%s:%Y' "$real_art/SHA256SUMS" 2>/dev/null || stat -f '%z:%m' "$real_art/SHA256SUMS" 2>/dev/null || printf 'none')"
        local line arch_list='' req_sha img_sha='none' cache_meta=''
        local -a req_all=() req_arches=()
        while IFS= read -r line; do
            parse_node "$line"
            if [ "${COMPONENTS:-all}" = harbor ] && ! has_role registry; then
                continue
            fi
            artifact_required_members > "$RUN_DIR/artifact-required.node" ||
                die '无法生成离线包必需成员清单；请核对版本模板与组件范围'
            mapfile -t node_reqs < "$RUN_DIR/artifact-required.node"
            [ "${#node_reqs[@]}" -gt 0 ] || die '离线包必需成员清单为空；请核对版本模板与组件范围'
            req_all+=("${node_reqs[@]}")
            req_arches+=("$NODE_ARCH")
        done < <(active_node_lines)
        rm -f "$RUN_DIR/artifact-required.node"
        printf '%s\n' "${req_all[@]}" | awk 'NF && !seen[$0]++' > "$RUN_DIR/artifact-required.txt"
        [ -s "$RUN_DIR/artifact-required.txt" ] || die '离线包必需成员清单为空；请核对版本模板与组件范围'
        arch_list="$(printf '%s\n' "${req_arches[@]}" | LC_ALL=C sort -u | paste -sd, -)"
        rm -f "$RUN_DIR/selected-images-verify.json"
        if [ "${COMPONENTS:-all}" != harbor ] && declare -F selected_target_images >/dev/null 2>&1; then
            selected_target_images > "$RUN_DIR/selected-images-verify.json" ||
                die '无法生成目标镜像校验清单；请核对组件版本配置'
            img_sha="$(sha256_file "$RUN_DIR/selected-images-verify.json")"
        fi
        req_sha="$(sha256_file "$RUN_DIR/artifact-required.txt")"
        cache_meta="${real_art}|${stat_sig}|${expected_sha}|${req_sha}|${img_sha}|${arch_list}"
        if [ -n "${WORK_DIR:-}" ] && [ "${RISE_NO_ARTIFACT_CACHE:-false}" != true ]; then
            cache_dir="${WORK_DIR}/artifact-cache/${expected_sha}"
            if [ -f "$cache_dir/verified-dir.meta" ] && [ -s "$cache_dir/archive-index.txt" ] &&
               [ "$(cat "$cache_dir/verified-dir.meta" 2>/dev/null || true)" = "$cache_meta" ]; then
                cp "$cache_dir/archive-index.txt" "$RUN_DIR/archive-index.txt"
                return 0
            fi
        fi
        local -a verify_cmd=(python3 "$ROOT/lib/artifact-store.py" verify-dir "$real_art"
            --expected-sha "$expected_sha"
            --required-members-file "$RUN_DIR/artifact-required.txt"
            --write-index "$RUN_DIR/archive-index.txt")
        if [ -s "$RUN_DIR/selected-images-verify.json" ]; then
            verify_cmd+=(--selected-images-json "$RUN_DIR/selected-images-verify.json" --arches "$arch_list")
        fi
        PYTHONDONTWRITEBYTECODE=1 "${verify_cmd[@]}" || die "离线制品目录不满足 $KUBE_VERSION/${arch_list}，未执行安装"
        if [ -n "$cache_dir" ]; then
            mkdir -p "$cache_dir"
            chmod 700 "$cache_dir" 2>/dev/null || true
            cp "$RUN_DIR/archive-index.txt" "$cache_dir/archive-index.txt"
            printf '%s\n' "$cache_meta" > "$cache_dir/verified-dir.meta.tmp"
            chmod 600 "$cache_dir/verified-dir.meta.tmp" 2>/dev/null || true
            mv "$cache_dir/verified-dir.meta.tmp" "$cache_dir/verified-dir.meta"
        fi
        return 0
    fi
    real_art="$(readlink -f "$ARTIFACT_FILE" 2>/dev/null || printf '%s' "$ARTIFACT_FILE")"
    stat_sig="$(stat -c '%s:%Y' "$real_art" 2>/dev/null || stat -f '%z:%m' "$real_art" 2>/dev/null || printf 'none')"
    if [ -n "${WORK_DIR:-}" ] && [ "${RISE_NO_ARTIFACT_CACHE:-false}" != true ]; then
        cache_dir="${WORK_DIR}/artifact-cache/${expected_sha}"
        if [ -f "$cache_dir/verified.meta" ] && [ -s "$cache_dir/archive-names.txt" ] && [ -s "$cache_dir/archive-index.txt" ]; then
            if [ "$(cat "$cache_dir/verified.meta" 2>/dev/null || true)" = "${real_art}|${stat_sig}|${expected_sha}" ]; then
                cp "$cache_dir/archive-names.txt" "$RUN_DIR/archive-names.txt"
                cp "$cache_dir/archive-index.txt" "$RUN_DIR/archive-index.txt"
                cache_hit=true
            fi
        fi
    fi
    # Capture the generator's exit status across active nodes: non-registry nodes
    # legitimately have no Harbor packages when COMPONENTS=harbor.
    local line
    local -a req_all=()
    while IFS= read -r line; do
        parse_node "$line"
        if [ "${COMPONENTS:-all}" = harbor ] && ! has_role registry; then
            continue
        fi
        artifact_required_members > "$RUN_DIR/artifact-required.node" ||
            die '无法生成离线包必需成员清单；请核对版本模板与组件范围'
        mapfile -t node_reqs < "$RUN_DIR/artifact-required.node"
        [ "${#node_reqs[@]}" -gt 0 ] || die '离线包必需成员清单为空；请核对版本模板与组件范围'
        req_all+=("${node_reqs[@]}")
    done < <(active_node_lines)
    rm -f "$RUN_DIR/artifact-required.node"
    printf '%s\n' "${req_all[@]}" | awk 'NF && !seen[$0]++' > "$RUN_DIR/artifact-required.txt"
    [ -s "$RUN_DIR/artifact-required.txt" ] || die '离线包必需成员清单为空；请核对版本模板与组件范围'
    if [ "$cache_hit" != true ]; then
        local fifo="$RUN_DIR/.art-sha.fifo" sha_out="$RUN_DIR/.art-sha.txt" pid_sha=0 pipe_rc=0
        rm -f "$fifo" "$sha_out"
        mkfifo "$fifo"
        sha256_file "$fifo" > "$sha_out" &
        pid_sha=$!
        if command -v pigz >/dev/null 2>&1; then
            tee "$fifo" < "$ARTIFACT_FILE" | pigz -dc | tar -tvf - > "$RUN_DIR/archive-types.txt" || pipe_rc=$?
        else
            tee "$fifo" < "$ARTIFACT_FILE" | tar -tvzf - > "$RUN_DIR/archive-types.txt" || pipe_rc=$?
        fi
        wait "$pid_sha" || true
        rm -f "$fifo"
        [ "$pipe_rc" -eq 0 ] || { rm -f "$sha_out"; die '离线包读取或解压校验失败'; }
        [ "$(cat "$sha_out" 2>/dev/null || true)" = "$expected_sha" ] || { rm -f "$sha_out"; die '离线包 SHA256 不匹配'; }
        rm -f "$sha_out"
        if grep -Eq '^[^d-]' "$RUN_DIR/archive-types.txt"; then die '归档含链接或特殊设备，拒绝自动解压'; fi
        sed -E 's/^([^[:space:]]+[[:space:]]+){5}//' "$RUN_DIR/archive-types.txt" > "$RUN_DIR/archive-names.txt"
        local member
        while IFS= read -r member; do
            case "$member" in /*|../*|*/../*|*/..) die '归档包含不安全路径';; esac
        done < "$RUN_DIR/archive-names.txt"
        sed 's@^\./@@' "$RUN_DIR/archive-names.txt" > "$RUN_DIR/archive-index.txt"
        grep -qx manifests.yaml "$RUN_DIR/archive-index.txt" || die '归档缺少 manifests.yaml'
        if [ -n "$cache_dir" ]; then
            mkdir -p "$cache_dir"
            chmod 700 "$cache_dir" 2>/dev/null || true
            cp "$RUN_DIR/archive-names.txt" "$cache_dir/archive-names.txt"
            cp "$RUN_DIR/archive-index.txt" "$cache_dir/archive-index.txt"
            printf '%s\n' "${real_art}|${stat_sig}|${expected_sha}" > "$cache_dir/verified.meta.tmp"
            chmod 600 "$cache_dir/verified.meta.tmp" 2>/dev/null || true
            mv "$cache_dir/verified.meta.tmp" "$cache_dir/verified.meta"
        fi
    fi
    while IFS= read -r line; do
        parse_node "$line"
        if [ "${COMPONENTS:-all}" = harbor ] && ! has_role registry; then
            continue
        fi
        artifact_required_members > "$RUN_DIR/artifact-required.node" ||
            die '无法生成离线包必需成员清单；请核对版本模板与组件范围'
        mapfile -t node_reqs < "$RUN_DIR/artifact-required.node"
        local missing=0
        for member in "${node_reqs[@]}"; do
            if ! grep -Fxq "$member" "$RUN_DIR/archive-index.txt"; then
                printf '[ERROR] 离线依赖缺失: %s\n' "$member" >&2; missing=1
            fi
        done
        [ "$missing" -eq 0 ] || die "离线包不满足 $KUBE_VERSION/${NODE_ARCH}，未执行安装；请重新制作完整离线包"
    done < <(active_node_lines)
    rm -f "$RUN_DIR/artifact-required.node"
}
ensure_artifact_extracted() {
    [ -n "${ARTIFACT_FILE:-}" ] || return 0
    [ -n "${WORK_DIR:-}" ] || return 0
    local binary_dir="$WORK_DIR/kubekey" real_art stat_sig meta want
    if [ -d "$ARTIFACT_FILE" ]; then
        real_art="$(cd "$ARTIFACT_FILE" && pwd -P)"
        mkdir -p "$WORK_DIR"
        if [ -d "$binary_dir" ] && [ ! -L "$binary_dir" ]; then
            rm -rf "$binary_dir"
        fi
        ln -sfn "$real_art" "$binary_dir"
        return 0
    fi
    [ -f "$ARTIFACT_FILE" ] || return 0
    if [ -L "$binary_dir" ]; then
        rm -f "$binary_dir"
    fi
    real_art="$(readlink -f "$ARTIFACT_FILE" 2>/dev/null || printf '%s' "$ARTIFACT_FILE")"
    stat_sig="$(stat -c '%s:%Y' "$real_art" 2>/dev/null || stat -f '%z:%m' "$real_art" 2>/dev/null || printf 'none')"
    meta="$binary_dir/.artifact-extracted.meta"
    want="${real_art}|${stat_sig}"
    if [ -f "$meta" ] && [ -f "$binary_dir/manifests.yaml" ] && [ "$(cat "$meta" 2>/dev/null || true)" = "$want" ]; then
        return 0
    fi
    mkdir -p "$binary_dir"
    rm -f "$meta"
    if command -v pigz >/dev/null 2>&1; then
        pigz -dc "$ARTIFACT_FILE" | tar -x -C "$binary_dir"
    else
        tar -zxf "$ARTIFACT_FILE" -C "$binary_dir"
    fi
    printf '%s\n' "$want" > "$meta"
}
elf_arch() {
    [ "$(od -An -tx1 -N4 "$1" | tr -d ' \n')" = 7f454c46 ] || die "不是 Linux ELF: $1"
    local machine
    machine="$(od -An -tu2 -j18 -N2 "$1" | tr -d ' \n')"
    case "$2:$machine" in amd64:62|arm64:183) ;; *) die "ELF 架构不匹配: $1";; esac
}
resolve_deps_bundle_archive() {
    local node_os="$1" node_arch="$2" deps_dir="${DEPS_DIR:-$(resolve_asset_subpath deps)}"
    python3 "$ROOT/lib/os-deps.py" resolve "$node_os" "$node_arch" --deps-dir "$deps_dir" ||
        die "无法匹配系统依赖包: $node_os/$node_arch (DEPS_DIR=$deps_dir)"
}
resolve_static_busybox() {
    local arch="$1"
    local bin
    bin="$(resolve_asset_subpath "tools/$arch/busybox")"
    [ -f "$bin" ] || return 1
    elf_arch "$bin" "$arch"
    python3 - "$bin" <<'PY' || die "BusyBox 必须为静态 ELF: $bin"
import pathlib, struct, sys
data = pathlib.Path(sys.argv[1]).read_bytes()
e_phoff = struct.unpack('<Q', data[32:40])[0]
e_phentsize, e_phnum = struct.unpack('<HH', data[54:58])
for i in range(e_phnum):
    p_type = struct.unpack('<I', data[e_phoff + i * e_phentsize : e_phoff + i * e_phentsize + 4])[0]
    if p_type == 3:
        raise SystemExit(1)
PY
    printf '%s\n' "$bin"
}
resolve_nerdctl_archive() {
    local arch="$1" filename tools_base archive expected
    filename="nerdctl-2.2.1-linux-$arch.tar.gz"
    local -a search_bases=()
    if [ -n "${ARTIFACT_FILE:-}" ]; then
        local art_parent
        art_parent="$(cd "$(dirname "$ARTIFACT_FILE")" && pwd)"
        search_bases+=("$art_parent")
        if [ -d "$ARTIFACT_FILE" ]; then
            local art_self
            art_self="$(cd "$ARTIFACT_FILE" && pwd)"
            if [ "$art_self" != "$art_parent" ]; then
                search_bases+=("$art_self")
            fi
        fi
    fi
    local asset_art
    asset_art="$(resolve_asset_subpath artifact)"
    if [ -d "$asset_art" ]; then
        local root_art already=false b
        root_art="$(cd "$asset_art" && pwd)"
        for b in "${search_bases[@]}"; do
            [ "$b" != "$root_art" ] || already=true
        done
        [ "$already" = true ] || search_bases+=("$root_art")
    fi
    for tools_base in "${search_bases[@]}"; do
        archive="$tools_base/tools/$arch/$filename"
        if [ -f "$archive" ]; then
            [ -f "$tools_base/SHA256SUMS" ] || die '需要离线包同目录的 SHA256SUMS，必须传递整个交付目录'
            expected="$(awk -v path="tools/$arch/$filename" '{name=$2;sub(/^\.\//,"",name);if(name==path) print $1}' "$tools_base/SHA256SUMS")"
            [ -n "$expected" ] && [ "$(sha256_file "$archive")" = "$expected" ] || die "工具缺失或摘要不匹配: $archive"
            printf '%s\n' "$archive"
            return 0
        fi
    done
    if [ "${DEPS_MODE:-bundle}" != online ]; then
        die "离线交付缺少随包 nerdctl 归档: tools/$arch/$filename（禁止离线模式联网下载）"
    fi
    archive="$WORK_DIR/tools/$arch/$filename"
    mkdir -p "$(dirname "$archive")"
    if [ ! -f "$archive" ]; then curl -fL --connect-timeout 15 --max-time 600 "https://github.com/containerd/nerdctl/releases/download/v2.2.1/$filename" -o "$archive"; fi
    printf '%s\n' "$archive"
}
stage_tools() {
    [ "${INSTALL_NERDCTL:-true}" = true ] || return 0
    if [ "${COMPONENTS:-all}" = harbor ] && [ "${IMPORT_IMAGES:-true}" = false ]; then return 0; fi
    local arch archive
    while IFS= read -r arch; do
        archive="$(resolve_nerdctl_archive "$arch")"
        mkdir -p "$RUN_DIR/tools/$arch"
        tar -xOzf "$archive" nerdctl > "$RUN_DIR/tools/$arch/nerdctl"
        elf_arch "$RUN_DIR/tools/$arch/nerdctl" "$arch"
        chmod 700 "$RUN_DIR/tools/$arch/nerdctl"
    done < <(printf '%s\n' "${ARCHES[@]}" | sort -u)
}
install_k8s_nodes_nerdctl() {
    [ "${INSTALL_NERDCTL:-true}" = true ] && [ "${COMPONENTS:-all}" != harbor ] || return 0
    kk_ops_write_config "$RUN_DIR/ops-config.yaml"
    _nerdctl_hostvars() {
        local is_k8s=false archive=''
        if has_role control_plane || has_role worker; then
            is_k8s=true
            archive="$(resolve_nerdctl_archive "$NODE_ARCH")" || return 1
        fi
        printf '      rise_is_k8s: %s\n' "$is_k8s"
        printf '      rise_arch: %s\n' "$(json_quote "$NODE_ARCH")"
        printf '      rise_nerdctl_archive: %s\n' "$(json_quote "$archive")"
    }
    kk_ops_write_inventory "$RUN_DIR/nerdctl-inventory.yaml" "$(active_node_lines)" _nerdctl_hostvars
    local cfg="$RUN_DIR/ops-config.yaml"
    [ ! -f "$RUN_DIR/config.yaml" ] || cfg="$RUN_DIR/config.yaml"
    kk_ops_run 'KubeKey 并发预装 nerdctl' rise_prepare.yaml "$RUN_DIR/nerdctl.log" \
        "$RUN_DIR/nerdctl-inventory.yaml" "$cfg" \
        --set rise.run_nerdctl=true || die 'K8s 节点 nerdctl 预装失败'
}
prepare_dependencies() {
    kk_ops_write_config "$RUN_DIR/ops-config.yaml"
    _deps_hostvars() {
        local nfs=0 iso='-' archive='' remote='-'
        if [ "${COMPONENTS:-all}" != harbor ] && [ "$NFS_MODE" = new ] && [ "$NFS_NODE" = "$NODE_NAME" ]; then nfs=1; fi
        if [ "$DEPS_MODE" = bundle ]; then
            archive="$(resolve_deps_bundle_archive "$NODE_OS" "$NODE_ARCH")" || return 1
            remote=/etc/kubekey/rise/deps-bundle.tgz
        fi
        local is_k8s=false nerd_archive='' busybox_bin=''
        if [ "${INSTALL_NERDCTL:-true}" = true ] && [ "${COMPONENTS:-all}" != harbor ] && { has_role control_plane || has_role worker; }; then
            is_k8s=true
            nerd_archive="$(resolve_nerdctl_archive "$NODE_ARCH")" || return 1
        fi
        local busybox_candidate
        busybox_candidate="$(resolve_asset_subpath "tools/$NODE_ARCH/busybox")"
        if [ -f "$busybox_candidate" ]; then
            busybox_bin="$(resolve_static_busybox "$NODE_ARCH")" || return 1
        fi
        printf '      rise_deps_archive: %s\n' "$(json_quote "$archive")"
        printf '      rise_deps_remote: %s\n' "$(json_quote "$remote")"
        printf '      rise_deps_need_nfs: %s\n' "$nfs"
        printf '      rise_is_k8s: %s\n' "$is_k8s"
        printf '      rise_arch: %s\n' "$(json_quote "$NODE_ARCH")"
        printf '      rise_nerdctl_archive: %s\n' "$(json_quote "$nerd_archive")"
        printf '      rise_busybox_local: %s\n' "$(json_quote "$busybox_bin")"
    }
    kk_ops_write_inventory "$RUN_DIR/deps-inventory.yaml" "$(active_node_lines)" _deps_hostvars
    local run_nerdctl=false
    if [ "${INSTALL_NERDCTL:-true}" = true ] && [ "${COMPONENTS:-all}" != harbor ]; then run_nerdctl=true; fi
    kk_ops_run 'KubeKey 并发安装离线 OS 依赖' rise_deps.yaml "$RUN_DIR/deps.log" \
        "$RUN_DIR/deps-inventory.yaml" "$RUN_DIR/ops-config.yaml" \
        --set "rise.run_nerdctl=$run_nerdctl" || die '节点离线 OS 依赖或 nerdctl 安装失败'
}
