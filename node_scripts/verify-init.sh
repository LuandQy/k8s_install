#!/usr/bin/env bash
set -Eeuo pipefail
umask 022
trap 'printf "[ERROR] 初始化验收失败（行 %s）：请核对内核锁定、数据挂载及组件目录链接\n" "$LINENO" >&2' ERR
DEFAULT_MANAGED_SPEC='containerd|/var/lib/containerd|containerd|registry,control_plane,worker;docker|/var/lib/docker|docker|registry;harbor|__HARBOR_SOURCE__|harbor|registry;kubelet|/var/lib/kubelet|kubelet|control_plane,worker'
data="$1"; harbor="$2"; roles=",$3,"; local_path="$4"; nfs_path="$5"; mode="${6:-existing}"
managed_spec="${7:-$DEFAULT_MANAGED_SPEC}"; [ -n "$managed_spec" ] || managed_spec="$DEFAULT_MANAGED_SPEC"
test -f /etc/kubekey/rise/locked-kernel
test "$(cat /etc/kubekey/rise/locked-kernel)" = "$(uname -r)"
rootdev="$(findmnt -n -o MAJ:MIN -T /)"
verify_link() { test -d "$2"; test "$(readlink -f "$1")" = "$(readlink -f "$2")"; }
resource_matches_roles() {
    local req_roles="$1" r
    local -a rlist=()
    IFS=, read -r -a rlist <<< "$req_roles"
    for r in "${rlist[@]}"; do
        [ -n "$r" ] || continue
        if [[ "$roles" = *",$r,"* ]]; then return 0; fi
    done
    return 1
}
for_each_managed_resource() {
    local cb="$1" entry unit src subdir rroles
    local -a entries=()
    IFS=';' read -r -a entries <<< "$managed_spec"
    for entry in "${entries[@]}"; do
        [ -n "$entry" ] || continue
        IFS='|' read -r unit src subdir rroles <<< "$entry"
        if [ "$src" = '__HARBOR_SOURCE__' ]; then src="$harbor"; fi
        resource_matches_roles "$rroles" || continue
        "$cb" "$unit" "$src" "$subdir"
    done
}
effective_mode="$mode"
if [ "$mode" = reuse ]; then
    effective_mode="$(cat /etc/kubekey/rise/storage-mode 2>/dev/null || printf native)"
fi
if [ "$effective_mode" = native ]; then
    test "$(cat /etc/kubekey/rise/storage-mode)" = native
else
    # auto/format/provision describe the initial preparation request. This script only
    # verifies its result and never prepares or formats storage.
    case "$effective_mode" in existing|auto|format|provision) ;; *) printf '[ERROR] 未知数据策略: %s\n' "$mode" >&2; exit 1;; esac
    test "$(findmnt -n -o MAJ:MIN -T "$data")" != "$rootdev"
    mount_root="$(findmnt -n -o TARGET -T "$data")"
    findmnt --fstab --target "$mount_root" >/dev/null
    _verify_link_item() {
        # Match storage.sh: if /var/lib/* already had data, storage.sh preserves the directory instead of forcing a symlink.
        if [ ! -L "$2" ] && [ -d "$2" ] && [ -n "$(ls -A "$2" 2>/dev/null || true)" ]; then
            return 0
        fi
        verify_link "$2" "$data/$3"
    }
    for_each_managed_resource _verify_link_item
fi
for path in "$local_path" "$nfs_path"; do
    [ "$path" != - ] || continue
    if [ -e "$path" ] || [ -L "$path" ]; then
        test -d "$path"
    fi
    probe="$path"
    while [ ! -e "$probe" ] && [ "$probe" != / ] && [ "$probe" != . ]; do
        probe="$(dirname "$probe")"
    done
    [ "$effective_mode" = native ] || test "$(findmnt -n -o MAJ:MIN -T "$probe")" != "$rootdev"
done
