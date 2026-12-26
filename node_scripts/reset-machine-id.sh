#!/usr/bin/env bash
# Controlled regeneration of /etc/machine-id (and /var/lib/dbus/machine-id) on a fresh cloned node.
# Strictly refuses when K8s/etcd/Harbor state or services exist on the node.
set -euo pipefail
test "$(uname -s)" = Linux || { echo '仅支持 Linux 节点' >&2; exit 1; }
test "$(id -u)" -eq 0 || { echo '重建 machine-id 需要 root 或免密 sudo' >&2; exit 1; }

_is_podman_only_cni_dir() {
    local dir="$1" f base count=0
    [ -d "$dir" ] || return 1
    while IFS= read -r -d '' f; do
        count=$((count + 1))
        [ -f "$f" ] && [ ! -L "$f" ] || return 1
        base="$(basename "$f")"
        case "$base" in
            *podman*.conf|*podman*.conflist) ;;
            *) return 1 ;;
        esac
    done < <(find "$dir" -mindepth 1 -maxdepth 1 -print0 2>/dev/null)
    [ "$count" -gt 0 ]
}

for d in /etc/kubernetes /var/lib/etcd; do
    if [ -d "$d" ] && [ -n "$(ls -A "$d")" ]; then
        echo "存在已有 K8s/etcd 数据目录 ($d)，禁止自动重建 machine-id，请改用受管集群 reset 或人工处理" >&2
        exit 2
    fi
done

cni_dir="${RISE_CNI_DIR:-/etc/cni/net.d}"
if [ -d "$cni_dir" ] && [ -n "$(ls -A "$cni_dir")" ]; then
    if ! _is_podman_only_cni_dir "$cni_dir"; then
        echo "存在已有非 Podman CNI 配置目录 ($cni_dir)，禁止自动重建 machine-id，请改用受管集群 reset 或人工处理" >&2
        exit 2
    fi
fi

for blocker in kubelet etcd harbor; do
    if systemctl is-active --quiet "$blocker" 2>/dev/null; then
        echo "存在运行中的关键组件服务 ($blocker)，禁止自动重建 machine-id，请改用受管集群 reset 或人工处理" >&2
        exit 2
    fi
done

mid_file="${RISE_MACHINE_ID_FILE:-/etc/machine-id}"
dbus_file="${RISE_DBUS_MACHINE_ID_FILE:-/var/lib/dbus/machine-id}"
old_id="$(cat "$mid_file" 2>/dev/null || true)"

rm -f "$mid_file" "$dbus_file"

if [ "$mid_file" = /etc/machine-id ] && command -v systemd-machine-id-setup >/dev/null 2>&1; then
    systemd-machine-id-setup >/dev/null
elif command -v dbus-uuidgen >/dev/null 2>&1; then
    dbus-uuidgen > "$mid_file"
elif [ -r /proc/sys/kernel/random/uuid ]; then
    tr -d '-' < /proc/sys/kernel/random/uuid > "$mid_file"
elif command -v uuidgen >/dev/null 2>&1; then
    uuidgen | tr -d '-' | tr '[:upper:]' '[:lower:]' > "$mid_file"
else
    echo '缺少 systemd-machine-id-setup / dbus-uuidgen / uuidgen，无法重建 machine-id' >&2
    exit 1
fi

chmod 444 "$mid_file" 2>/dev/null || true
if [ -d "$(dirname "$dbus_file")" ] && [ ! -e "$dbus_file" ]; then
    ln -sf "$mid_file" "$dbus_file" 2>/dev/null || cp -f "$mid_file" "$dbus_file"
fi

new_id="$(cat "$mid_file" 2>/dev/null || true)"
if [ -z "$new_id" ] || [ "$new_id" = "$old_id" ]; then
    echo '重建后的 machine-id 为空或未变化，请人工排查' >&2
    exit 1
fi

printf 'RISE_OLD_MACHINE_ID=%s\n' "$old_id"
printf 'RISE_NEW_MACHINE_ID=%s\n' "$new_id"
