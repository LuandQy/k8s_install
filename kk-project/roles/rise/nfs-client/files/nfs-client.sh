#!/usr/bin/env bash
# A bounded mount/read/write probe. Never add fstab entries or delete user files.
set -euo pipefail
server="$1"; path="$2"; version="$3"
action="${4:-verify}"
subdirs="${5:-}"
ensure_subdirs="${6:-false}"
test "$(id -u)" = 0
command -v timeout >/dev/null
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
        subdir_list+=("$seg")
    done
fi
tmp=$(mktemp -d /tmp/rise-nfs-probe.XXXXXX)
probe_files=()
cleanup() {
    local rc=$? pf
    if mountpoint -q "$tmp"; then
        for pf in "${probe_files[@]+"${probe_files[@]}"}"; do
            [ -n "$pf" ] || continue
            timeout 10 rm -f -- "$pf" || rc=1
        done
        timeout 10 umount "$tmp" || rc=1
    fi
    if ! mountpoint -q "$tmp"; then rmdir "$tmp" || rc=1; else echo "验收挂载未卸载: $tmp" >&2; fi
    trap - EXIT; exit "$rc"
}
trap cleanup EXIT
timeout 20 mount -t nfs -o "vers=$version,soft,timeo=20,retrans=1" "$server:$path" "$tmp"
probe=$(timeout 10 mktemp "$tmp/.rise-probe.XXXXXXXX") || { echo "NFS 共享根目录不可写: $path" >&2; exit 1; }
probe_files+=("$probe")
token="rise-nfs-$$-$(date +%s)"
printf '%s\n' "$token" | timeout 10 tee "$probe" >/dev/null
[ "$(timeout 10 cat "$probe")" = "$token" ]

read_mode() {
    stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"
}

created_or_verified=()
mode_entries=()
warn_entries=()
for seg in "${subdir_list[@]+"${subdir_list[@]}"}"; do
    target="$tmp/$seg"
    if [ "$action" = apply ] && [ "$ensure_subdirs" = true ]; then
        if [ ! -e "$target" ]; then
            (umask 000; timeout 10 mkdir -p "$target")
        fi
        test ! -L "$target"
        test -d "$target"
        timeout 10 chmod 0777 "$target" 2>/dev/null || true
    else
        test ! -L "$target"
        test -d "$target" || { echo "NFS 默认子目录缺失: ${path%/}/$seg" >&2; exit 1; }
    fi
    sub_probe=$(timeout 10 mktemp "$target/.rise-probe.XXXXXXXX") || {
        cur_mode=$(read_mode "$target" 2>/dev/null || echo unknown)
        echo "NFS 默认子目录不可写: ${path%/}/$seg (mode=$cur_mode；请在 NFS 服务端设置 chmod 0777 或 no_root_squash)" >&2
        exit 1
    }
    probe_files+=("$sub_probe")
    sub_token="rise-nfs-sub-$$-$(date +%s)"
    printf '%s\n' "$sub_token" | timeout 10 tee "$sub_probe" >/dev/null
    [ "$(timeout 10 cat "$sub_probe")" = "$sub_token" ]
    timeout 10 rm -f -- "$sub_probe"
    sub_mode=$(read_mode "$target")
    mode_entries+=("/$seg($sub_mode)")
    if (( (8#$sub_mode & 8#7) != 8#7 )); then
        warn_entries+=("/$seg=$sub_mode")
    fi
    created_or_verified+=("${path%/}/$seg")
done

printf 'mount_read_write=passed\n'
if [ "${#created_or_verified[@]}" -gt 0 ]; then
    printf 'default_subdirs=%s\n' "$(IFS=,; printf '%s' "${created_or_verified[*]}")"
    printf 'subdir_modes=%s\n' "$(IFS=,; printf '%s' "${mode_entries[*]}")"
    if [ "${#warn_entries[@]}" -gt 0 ]; then
        warn_str=$(IFS=,; printf '%s' "${warn_entries[*]}")
        printf '[WARN] 外部 NFS 子目录权限不足（非 root 容器可能无法写入：%s）；请在 NFS 服务端执行 chmod 0777（非递归）放行\n' "$warn_str" >&2
        printf 'permission_warning=%s\n' "$warn_str"
    fi
fi
