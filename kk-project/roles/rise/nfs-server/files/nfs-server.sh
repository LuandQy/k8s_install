#!/usr/bin/env bash
set -euo pipefail
path="$1"
while [[ "$path" == */ ]] && [ "$path" != / ]; do path="${path%/}"; done
clients="$2"; cluster="$3"; uid="$4"; gid="$5"
action="${6:-apply}"
subdirs="${7-nfs-data,tensorboard-logs,models,aicp-init,volcano-data}"
dest_root="${NFS_DEST_ROOT:-}"
dest_root="${dest_root%/}"
[ -n "$path" ] && [ "$path" != / ] || { echo 'NFS_PATH 不能为空' >&2; exit 1; }
if [ -z "$dest_root" ]; then
    test "$(id -u)" = 0
fi
umask 022
command -v exportfs >/dev/null
test ! -L "$path"
subdir_list=()
if [ -n "$subdirs" ]; then
    if [[ "$subdirs" == ,* || "$subdirs" == *, || "$subdirs" == *,,* ]]; then
        echo "NFS 默认子目录列表包含空项: $subdirs" >&2; exit 1
    fi
    seen_subdirs=','
    IFS=, read -r -a raw_subdirs <<< "$subdirs"
    for raw_sub in "${raw_subdirs[@]}"; do
        seg="${raw_sub#/}"
        if [[ ! "$seg" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
            echo "NFS 默认子目录名不安全: $raw_sub" >&2; exit 1
        fi
        if [[ "$seen_subdirs" == *",$seg,"* ]]; then
            echo "NFS 默认子目录名重复: $seg" >&2; exit 1
        fi
        seen_subdirs="$seen_subdirs$seg,"
        subdir_list+=("$path/$seg")
    done
fi
exports_file="${dest_root}/etc/exports"
exports_dir="${dest_root}/etc/exports.d"
[ "$action" != apply ] || mkdir -p "$exports_dir"
config="${exports_dir}/rise-${cluster}.exports"
test ! -L "$config"
export_covers_clients() {
    local file="$1"
    awk -v path="$path" -v clients="$clients" '
        $0 !~ /^[[:space:]]*#/ && NF >= 2 {
            sub(/#.*/, "")
            ep = $1; sub(/\/+$/, "", ep); if (ep == "") ep = "/"
            if (ep != path) next
            for (i = 2; i <= NF; i++) {
                p = index($i, "(")
                if (p <= 1) continue
                cl = substr($i, 1, p - 1)
                opts = substr($i, p + 1); sub(/\).*$/, "", opts)
                n = split(opts, arr, ",")
                rw = 0; nrs = 0
                for (j = 1; j <= n; j++) {
                    if (arr[j] == "rw") rw = 1
                    if (arr[j] == "no_root_squash") nrs = 1
                }
                if (rw && nrs) ok[cl] = 1
            }
        }
        END {
            m = split(clients, req, /[[:space:]]+/)
            checked = 0
            for (k = 1; k <= m; k++) {
                if (req[k] == "") continue
                checked = 1
                if (!ok[req[k]] && !ok["*"]) exit 1
            }
            if (!checked && !ok["*"]) exit 1
            exit 0
        }
    ' "$file"
}

# Adopt superseded # rise-managed:<old-cluster> exports for the same path;
# reuse compatible site exports (rw + no_root_squash covering all clients) without overwriting them;
# block incompatible site exports.
old_managed_files=()
compat_site_export=''
shopt -s nullglob
for file in "$exports_file" "${exports_dir}"/*.exports; do
    [ -f "$file" ] && [ "$file" != "$config" ] || continue
    if awk -v p="$path" '$0 !~ /^[[:space:]]*#/ && NF >= 1 {ep=$1; sub(/\/+$/, "", ep); if (ep=="") ep="/"; if (ep==p) found=1} END {exit !found}' "$file"; then
        if grep -q '^# rise-managed:' "$file"; then
            old_managed_files+=("$file")
        elif export_covers_clients "$file"; then
            compat_site_export="$file"
        else
            echo 'NFS 路径已有现场导出配置，请改用 existing 模式' >&2; exit 1
        fi
    fi
done
if [ "$action" = apply ]; then
    if [ ! -e "$path" ]; then
        mkdir -p "$path"
        chown "$uid:$gid" "$path"
    fi
    test -d "$path"
    chmod 0777 "$path"
fi
test -d "$path"
root_mode=$(stat -c '%a' "$path" 2>/dev/null || stat -f '%Lp' "$path")
(( (8#$root_mode & 8#777) == 8#777 )) || { echo "NFS 共享根目录权限不足（当前 $root_mode，期望包含 0777）: $path" >&2; exit 1; }
created_or_verified=()
for sub_path in "${subdir_list[@]+"${subdir_list[@]}"}"; do
    test ! -L "$sub_path"
    if [ "$action" = apply ]; then
        if [ ! -e "$sub_path" ]; then
            mkdir -p "$sub_path"
            chown "$uid:$gid" "$sub_path"
        fi
        test -d "$sub_path"
        chmod 0777 "$sub_path"
    fi
    test -d "$sub_path" || { echo "NFS 默认子目录缺失: $sub_path" >&2; exit 1; }
    sub_mode=$(stat -c '%a' "$sub_path" 2>/dev/null || stat -f '%Lp' "$sub_path")
    (( (8#$sub_mode & 8#777) == 8#777 )) || { echo "NFS 默认子目录权限不足（当前 $sub_mode，期望包含 0777）: $sub_path" >&2; exit 1; }
    created_or_verified+=("$sub_path")
done
if [ -n "$compat_site_export" ]; then
    printf '[WARN] 检测到目标 NFS 路径已有兼容现场导出配置 (%s)，跳过覆盖 exports，仅校验目录与服务状态\n' "$compat_site_export" >&2
else
    tmp=$(mktemp "${TMPDIR:-/tmp}/rise-exports.XXXXXX")
    installed=''
    cleanup_exports_tmp() {
        [ -z "${tmp:-}" ] || rm -f -- "$tmp"
        [ -z "${installed:-}" ] || rm -f -- "$installed"
    }
    trap cleanup_exports_tmp EXIT
    {
        printf '# rise-managed:%s\n' "$cluster"
        printf '%s' "$path"
        for client in $clients; do printf ' %s(rw,sync,no_root_squash,no_subtree_check,anonuid=%s,anongid=%s)' "$client" "$uid" "$gid"; done
        printf '\n'
    } > "$tmp"
    if [ -e "$config" ]; then
        grep -qxF "# rise-managed:$cluster" "$config" || { echo '拒绝覆盖非受管 NFS 配置' >&2; exit 1; }
    fi
    if [ "$action" = apply ]; then
        # Atomic replace on the target filesystem.
        installed=$(mktemp "${exports_dir}/.rise.XXXXXX")
        cat "$tmp" > "$installed"; chmod 644 "$installed"; mv "$installed" "$config"
        installed=''
        for old_f in "${old_managed_files[@]+"${old_managed_files[@]}"}"; do
            [ -n "$old_f" ] || continue
            printf '[INFO] 检测到旧集群的 NFS 受管导出配置 (%s)，已接管更新为当前集群: %s\n' "$old_f" "$cluster" >&2
            rm -f -- "$old_f"
        done
    else cmp -s "$tmp" "$config" || { echo 'NFS 导出配置与计划不一致' >&2; exit 1; }; fi
fi
if [ -n "$dest_root" ] && [ -f "${dest_root}/etc/os-release" ]; then
    . "${dest_root}/etc/os-release"
else
    . "${OS_RELEASE_FILE:-/etc/os-release}"
fi
unit=nfs-server
if [ "${ID:-}" = ubuntu ] || [ "${ID:-}" = debian ]; then
    unit=nfs-kernel-server
elif command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files nfs-kernel-server.service >/dev/null 2>&1; then
    if systemctl list-unit-files nfs-kernel-server.service 2>/dev/null | grep -q nfs-kernel-server; then
        unit=nfs-kernel-server
    fi
fi
if [ "$action" = apply ]; then
    systemctl enable --now "$unit" >&2
    if [ -z "$compat_site_export" ]; then exportfs -ra; fi
fi
systemctl is-active --quiet "$unit"
if [ "${#created_or_verified[@]}" -gt 0 ]; then
    printf 'default_subdirs=%s\n' "$(IFS=,; printf '%s' "${created_or_verified[*]}")"
else
    printf 'default_subdirs=none\n'
fi
printf 'dir_mode=0777\n'
exportfs -v
