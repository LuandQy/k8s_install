#!/usr/bin/env bash
# Controlled controller-side helper to regenerate /etc/machine-id on specified configured nodes.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
. "$ROOT/lib/common.sh"

env_file=''
nodes_csv=''
while [ "$#" -gt 0 ]; do
    case "$1" in --env|--node|--nodes) [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != -* ]] || die "$1 需要参数值";; esac
    case "$1" in
        --env) env_file="$2"; shift 2;;
        --node|--nodes) nodes_csv="${nodes_csv:+${nodes_csv},}$2"; shift 2;;
        *) die '用法: reset-machine-id.sh --env 参数.env --nodes node2,node3';;
    esac
done

[ -n "$env_file" ] && [ -n "$nodes_csv" ] || die '缺少 --env 或 --nodes 参数'
IFS=',' read -r -a requested <<< "$nodes_csv"
[ "${#requested[@]}" -ge 1 ] || die '未指定需要重建 machine-id 的节点'

load_env "$env_file"
new_run

for target in "${requested[@]}"; do
    [ -n "$target" ] || continue
    found=0
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        parse_node "$line"
        if [ "$NODE_NAME" = "$target" ]; then
            found=1
            printf 'RISE_NODE=%s\n' "$NODE_NAME"
            node_run "$ROOT/node_scripts/reset-machine-id.sh"
            break
        fi
    done < <(node_lines)
    [ "$found" = 1 ] || die "配置中未找到节点: $target"
done
