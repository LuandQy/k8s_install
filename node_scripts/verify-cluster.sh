#!/usr/bin/env bash
set -euo pipefail
export KUBECONFIG=/etc/kubernetes/admin.conf
if ! kubectl wait --for=condition=Ready nodes --all --timeout=300s >&2; then
    if command -v ip >/dev/null && [ -z "$(ip -4 route show default 2>/dev/null || true)" ]; then
        printf '[DIAG] 检测到节点缺少默认路由 (default)，离线环境无默认路由会导致 tigera-operator/Calico 无法访问 Service CIDR；请为各节点配置默认路由（或 on-link 默认路由）后重试。\n' >&2
    fi
    exit 1
fi
kubectl -n kube-system rollout status deployment/coredns --timeout=300s >&2
kubectl -n tigera-operator rollout status deployment/tigera-operator --timeout=300s >&2
kubectl -n calico-system rollout status daemonset/calico-node --timeout=300s >&2
kubectl -n calico-system rollout status deployment/calico-kube-controllers --timeout=300s >&2
kubectl get --raw=/readyz >&2
kubectl get nodes -o json
