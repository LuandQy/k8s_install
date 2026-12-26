#!/usr/bin/env bash
# Controlled cleanup for idle containerd/docker runtime services or preinstalled podman on a target node.
# Strictly refuses when K8s/etcd/Harbor state or services exist on the node.
set -euo pipefail
test "$(uname -s)" = Linux || { echo '仅支持 Linux 节点' >&2; exit 1; }
test "$(id -u)" -eq 0 || { echo '清理需要 root 或免密 sudo' >&2; exit 1; }
[ "$#" -ge 1 ] || { echo '至少指定一个允许清理的服务（docker/containerd/podman/harbor）' >&2; exit 1; }

want_harbor=0
for svc in "$@"; do
    case "$svc" in
        docker|containerd|podman) ;;
        harbor) want_harbor=1 ;;
        *) echo "拒绝清理非白名单服务: $svc（仅允许 docker、containerd、podman 或受管 harbor）" >&2; exit 1 ;;
    esac
done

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
        echo "存在已有 K8s/etcd 数据目录 ($d)，禁止自动清理，请改用受管集群 reset 或人工处理" >&2
        exit 2
    fi
done

cni_dir="${RISE_CNI_DIR:-/etc/cni/net.d}"
if [ -d "$cni_dir" ] && [ -n "$(ls -A "$cni_dir")" ]; then
    if ! _is_podman_only_cni_dir "$cni_dir"; then
        echo "存在已有非 Podman CNI 配置目录 ($cni_dir)，禁止自动清理，请改用受管集群 reset 或人工处理" >&2
        exit 2
    fi
fi

for blocker in kubelet etcd harbor; do
    if [ "$blocker" = harbor ] && [ "$want_harbor" = 1 ]; then
        if [ ! -f /etc/kubekey/rise/harbor-deployment-id ] && [ ! -f /etc/kubekey/rise/deployment-id ]; then
            echo '未检测到本工具受管部署标记（/etc/kubekey/rise/*deployment-id），拒绝自动清理非受管 Harbor' >&2
            exit 2
        fi
        continue
    fi
    if systemctl is-active --quiet "$blocker" 2>/dev/null; then
        echo "存在运行中的关键组件服务 ($blocker)，禁止自动清理，请改用受管集群 reset 或人工处理" >&2
        exit 2
    fi
done

for svc in "$@"; do
    if [ "$svc" = docker ]; then
        systemctl stop docker.socket docker.service >/dev/null 2>&1 || true
        systemctl disable docker.socket docker.service >/dev/null 2>&1 || true
        if systemctl is-active --quiet docker 2>/dev/null; then
            echo 'docker 服务停止后仍处于 active 状态，请人工排查' >&2
            exit 1
        fi
        printf 'RISE_CLEANED=docker\n'
    elif [ "$svc" = containerd ]; then
        systemctl stop containerd.service >/dev/null 2>&1 || true
        systemctl disable containerd.service >/dev/null 2>&1 || true
        if systemctl is-active --quiet containerd 2>/dev/null; then
            echo 'containerd 服务停止后仍处于 active 状态，请人工排查' >&2
            exit 1
        fi
        printf 'RISE_CLEANED=containerd\n'
    elif [ "$svc" = podman ]; then
        systemctl stop podman.socket podman.service >/dev/null 2>&1 || true
        systemctl disable podman.socket podman.service >/dev/null 2>&1 || true
        if command -v rpm >/dev/null 2>&1 && rpm -q podman >/dev/null 2>&1; then
            if command -v dnf >/dev/null 2>&1; then
                dnf remove -y --disablerepo='*' podman >/dev/null 2>&1 || rpm -e podman
            elif command -v yum >/dev/null 2>&1; then
                yum remove -y --disablerepo='*' podman >/dev/null 2>&1 || rpm -e podman
            else
                rpm -e podman
            fi
        elif command -v dpkg >/dev/null 2>&1 && dpkg -s podman >/dev/null 2>&1; then
            DEBIAN_FRONTEND=noninteractive apt-get purge -y podman >/dev/null 2>&1 || dpkg --purge podman
        fi
        if [ -d "$cni_dir" ]; then
            while IFS= read -r -d '' f; do
                if [ -f "$f" ] && [ ! -L "$f" ]; then
                    base="$(basename "$f")"
                    case "$base" in
                        *podman*.conf|*podman*.conflist) rm -f "$f" ;;
                    esac
                fi
            done < <(find "$cni_dir" -mindepth 1 -maxdepth 1 -print0 2>/dev/null)
        fi
        if systemctl is-active --quiet podman 2>/dev/null; then
            echo 'podman 服务停止后仍处于 active 状态，请人工排查' >&2
            exit 1
        fi
        if [ -d "$cni_dir" ] && _is_podman_only_cni_dir "$cni_dir"; then
            echo "清理后 $cni_dir 仍残留 Podman CNI 配置，请人工排查" >&2
            exit 1
        fi
        printf 'RISE_CLEANED=podman\n'
    elif [ "$svc" = harbor ]; then
        systemctl stop harbor.service >/dev/null 2>&1 || true
        systemctl disable harbor.service >/dev/null 2>&1 || true
        if [ -f /opt/harbor/docker-compose.yml ] && command -v docker-compose >/dev/null 2>&1; then
            (cd /opt/harbor && docker-compose down -v >/dev/null 2>&1 || true)
        fi
        systemctl stop docker.socket docker.service containerd.service >/dev/null 2>&1 || true
        systemctl disable docker.socket docker.service containerd.service >/dev/null 2>&1 || true
        rm -rf /var/lib/harbor /opt/harbor /etc/kubekey/rise/harbor-deployment-id
        if systemctl is-active --quiet harbor 2>/dev/null || systemctl is-active --quiet docker 2>/dev/null; then
            echo '受管 Harbor/Docker 停止后仍处于 active 状态，请人工排查' >&2
            exit 1
        fi
        printf 'RISE_CLEANED=harbor\n'
    fi
done
