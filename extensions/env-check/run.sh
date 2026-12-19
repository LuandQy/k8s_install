#!/usr/bin/env bash
# Built-in read-only pre-deploy extension example: run extended hardware/kernel diagnostics.
set -euo pipefail

action="${1:-check}"
root="${ROOT:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)}"
env_file="${ENV_FILE:-$root/cluster-vars.env}"

[ -f "$root/env_check.sh" ] || { echo "[ERROR] 缺少 $root/env_check.sh" >&2; exit 1; }
[ -f "$root/check.sh" ] || { echo "[ERROR] 缺少 $root/check.sh" >&2; exit 1; }

case "$action" in
    check|verify)
        bash -n "$root/env_check.sh"
        echo "[OK] env-check 扩展脚本就绪"
        ;;
    apply)
        [ -f "$env_file" ] || { echo "[ERROR] env-check 扩展需要有效 ENV_FILE: $env_file" >&2; exit 1; }
        echo "[INFO] 执行扩展 env-check：并发采集节点硬件与内核状态（check.sh --extended）"
        bash "$root/check.sh" --env "$env_file" --extended
        ;;
    *)
        echo "[ERROR] 不支持的扩展动作: $action（仅支持 check/apply/verify）" >&2
        exit 2
        ;;
esac
