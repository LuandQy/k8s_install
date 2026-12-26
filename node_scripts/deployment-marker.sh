#!/usr/bin/env bash
set -euo pipefail
action="$1"; token="$2"; dir=/etc/kubekey/rise
namespace="${3:-cluster}"
case "$namespace" in cluster) marker=deployment-id;; harbor) marker=harbor-deployment-id;; *) exit 1;; esac
[[ "$token" =~ ^[a-zA-Z0-9-]+$ ]] || exit 1
[ ! -L "$dir" ] && [ ! -L "$dir/$marker" ] || exit 1
case "$action" in
    create)
        mkdir -p "$dir"
        if [ -e "$dir/$marker" ]; then
            if [ "$(cat "$dir/$marker")" != "$token" ]; then
                printf '已有其他部署标记，拒绝覆盖: %s\n' "$dir/$marker" >&2
                exit 1
            fi
        else
            (umask 077; set -o noclobber; printf '%s\n' "$token" > "$dir/$marker")
        fi;;
    verify)
        if [ ! -e "$dir/$marker" ]; then
            printf '[ERROR] 节点缺少部署归属标记 %s（可能上次安装未完成或已被清理）\n' "$dir/$marker" >&2
            printf '[HINT] 若为半途失败部署，请改用「全量清理 (reset --all)」或从对应阶段断点续跑。\n' >&2
            exit 1
        fi
        if [ "$(cat "$dir/$marker")" != "$token" ]; then
            printf '[ERROR] 节点部署归属标记不匹配 (%s)，拒绝跨集群操作\n' "$dir/$marker" >&2
            exit 1
        fi;;
    verify-or-absent)
        if [ -e "$dir/$marker" ]; then
            if [ "$(cat "$dir/$marker")" != "$token" ]; then
                printf '[ERROR] 节点部署归属标记不匹配 (%s)，拒绝跨集群操作\n' "$dir/$marker" >&2
                exit 1
            fi
        fi;;
    *) exit 1;;
esac
