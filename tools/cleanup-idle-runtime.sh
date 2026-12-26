#!/usr/bin/env bash
# Controlled controller-side helper to stop/disable idle docker/containerd runtimes on one configured node.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
. "$ROOT/lib/common.sh"

env_file=''
target_node=''
services_csv=''
while [ "$#" -gt 0 ]; do
    case "$1" in --env|--node|--services) [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != -* ]] || die "$1 需要参数值";; esac
    case "$1" in
        --env) env_file="$2"; shift 2;;
        --node) target_node="$2"; shift 2;;
        --services) services_csv="$2"; shift 2;;
        *) die '用法: cleanup-idle-runtime.sh --env 参数.env --node 节点名 --services docker,containerd,podman,harbor';;
    esac
done

[ -n "$env_file" ] && [ -n "$target_node" ] && [ -n "$services_csv" ] || die '缺少 --env、--node 或 --services 参数'
IFS=',' read -r -a services <<< "$services_csv"
[ "${#services[@]}" -ge 1 ] || die '未指定需要清理的服务'
for svc in "${services[@]}"; do
    case "$svc" in
        docker|containerd|podman|harbor) ;;
        *) die "仅允许清理空闲 docker/containerd、预装 podman 或受管 harbor，拒绝: $svc";;
    esac
done

load_env "$env_file"
new_run
found=0
while IFS= read -r line; do
    [ -n "$line" ] || continue
    parse_node "$line"
    if [ "$NODE_NAME" = "$target_node" ]; then
        found=1
        node_run "$ROOT/node_scripts/cleanup-idle-runtime.sh" "${services[@]}"
        break
    fi
done < <(node_lines)

[ "$found" = 1 ] || die "配置中未找到节点: $target_node"
