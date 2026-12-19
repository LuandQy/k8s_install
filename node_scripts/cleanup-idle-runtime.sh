#!/usr/bin/env bash
# Controlled cleanup for idle containerd/docker runtime services on a target node.
# Strictly refuses when K8s/etcd/Harbor state or services exist on the node.
set -euo pipefail
test "$(uname -s)" = Linux || { echo '仅支持 Linux 节点' >&2; exit 1; }
test "$(id -u)" -eq 0 || { echo '清理需要 root 或免密 sudo' >&2; exit 1; }
[ "$#" -ge 1 ] || { echo '至少指定一个允许清理的运行时服务（docker/containerd）' >&2; exit 1; }

for svc in "$@"; do
    case "$svc" in
        docker|containerd) ;;
        *) echo "拒绝清理非白名单服务: $svc（仅允许 docker 或 containerd）" >&2; exit 1 ;;
    esac
done

for d in /etc/kubernetes /var/lib/etcd /etc/cni/net.d; do
    if [ -d "$d" ] && [ -n "$(ls -A "$d")" ]; then
        echo "存在已有 K8s/etcd 数据目录 ($d)，禁止自动清理，请改用受管集群 reset 或人工处理" >&2
        exit 2
    fi
done

for blocker in kubelet etcd harbor; do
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
    fi
done
