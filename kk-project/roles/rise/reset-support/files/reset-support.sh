#!/usr/bin/env bash
# Back up / restore preparation metadata around the KubeKey uninstall role.
set -euo pipefail
action="$1"; backup="$2"; token="$3"; roles=",$4,"; purge="$5"
data_path="${6:-/data}"; data_path="${data_path%/}"; [ -n "$data_path" ] || data_path=/data
harbor_source="${7:-/var/lib/harbor/data}"; harbor_source="${harbor_source%/}"
[[ "$backup" =~ ^/[a-zA-Z0-9_./-]+$ && "$backup" != *..* && "$backup" = */rise-reset-backups/reset-* ]] || exit 1
[[ "$token" =~ ^[a-zA-Z0-9-]+$ ]] || exit 1
case "$action" in
 backup)
    [ "$(cat /etc/kubekey/rise/deployment-id)" = "$token" ]
    [ ! -e "$backup" ] && [ ! -L "$backup" ]
    # Reject symlink ancestors before creating a backup directory.
    probe="$backup"; while [ "$probe" != / ]; do [ ! -L "$probe" ]; probe=$(dirname "$probe"); done
    mkdir -p "$backup"; chmod 700 "$backup"
    cp -a /etc/kubekey/rise "$backup/node-markers"
    cp -a /etc/fstab "$backup/fstab"
    for f in /etc/etcd.env /etc/systemd/system/etcd.service; do [ ! -f "$f" ] || cp -a "$f" "$backup/"; done
    if [ -f /etc/systemd/system/kubelet.service.d/rise-data.conf ]; then
        cp -a /etc/systemd/system/kubelet.service.d/rise-data.conf "$backup/kubelet-rise-data.conf"
    fi
    if [[ "$roles" = *,etcd,* ]]; then
        [ ! -L /var/lib/etcd ] || { echo 'etcd 数据目录是软链接，需人工核对'; exit 1; }
        if systemctl is-active --quiet etcd; then
            ETCDCTL_API=3 etcdctl --endpoints=https://127.0.0.1:2379 --cacert=/etc/ssl/etcd/ssl/ca.crt --cert=/etc/ssl/etcd/ssl/server.crt --key=/etc/ssl/etcd/ssl/server.key --command-timeout=60s snapshot save "$backup/etcd-snapshot.db" > "$backup/snapshot.log" 2>&1
            test -s "$backup/etcd-snapshot.db"
        elif [ -d /var/lib/etcd ]; then
            size=$(du -sk /var/lib/etcd | awk '{print $1}')
            free=$(df -Pk "$backup" | awk 'NR==2{print $4}')
            [ "$free" -gt "$((size + 102400))" ] || { echo 'etcd 备份空间不足'; exit 1; }
            tar -czf "$backup/etcd-data.tgz" -C /var/lib etcd
            tar -tzf "$backup/etcd-data.tgz" > /dev/null
        fi
    fi
    printf '[OK] 节点备份: %s\n' "$backup"
    ;;
 restore)
    test -d "$backup/node-markers"
    mkdir -p /etc/kubekey/rise
    cp -a "$backup/node-markers/." /etc/kubekey/rise/
    [ "$(cat /etc/kubekey/rise/deployment-id)" = "$token" ]
    cmp /etc/fstab "$backup/fstab"
    if [ -f "$backup/kubelet-rise-data.conf" ]; then
        mkdir -p /etc/systemd/system/kubelet.service.d
        chmod 755 /etc/systemd/system/kubelet.service.d
        cp -a "$backup/kubelet-rise-data.conf" /etc/systemd/system/kubelet.service.d/rise-data.conf
        if command -v systemctl >/dev/null 2>&1; then
            systemctl daemon-reload 2>/dev/null || true
        fi
    fi
    # Upstream reset flushes iptables. Rebuild Docker/Harbor rules when installed.
    if [[ "$roles" = *,registry,* ]]; then
        if systemctl cat docker.service >/dev/null 2>&1; then
            systemctl restart docker
        fi
        if systemctl cat harbor.service >/dev/null 2>&1; then
            systemctl restart harbor
        fi
    fi
    ;;
 verify)
    ! systemctl is-active --quiet kubelet
    if [[ "$roles" = *,etcd,* ]]; then
        ! systemctl is-active --quiet etcd
        if [ "$purge" = true ] && [ -d /var/lib/etcd ]; then test -z "$(ls -A /var/lib/etcd)"; fi
    fi
    if [[ "$roles" = *,registry,* ]] && systemctl cat harbor.service >/dev/null 2>&1; then
        systemctl is-active --quiet harbor
    fi
    cmp /etc/fstab "$backup/fstab"
    if [ -f "$backup/kubelet-rise-data.conf" ]; then
        cmp -s /etc/systemd/system/kubelet.service.d/rise-data.conf "$backup/kubelet-rise-data.conf"
    fi
    printf '[OK] K8s/etcd 已卸载，Harbor 与挂载保留\n'
    ;;
 cleanup_all)
    if [ -f /etc/hosts ]; then
        tmp_hosts=$(mktemp /etc/.hosts.rise-reset.XXXXXX)
        awk '!/# rise-deploy (cluster|registry)([[:space:]]|$)/' /etc/hosts > "$tmp_hosts"
        chmod 0644 "$tmp_hosts"
        mv -f "$tmp_hosts" /etc/hosts
    fi
    for unit in kubelet containerd docker harbor; do
        rm -f "/etc/systemd/system/${unit}.service.d/rise-data.conf"
        rmdir "/etc/systemd/system/${unit}.service.d" 2>/dev/null || true
    done
    for link_path in /var/lib/containerd /var/lib/docker /var/lib/kubelet "$harbor_source"; do
        [ -n "$link_path" ] && [ "$link_path" != / ] || continue
        if [ -L "$link_path" ]; then
            rm -f "$link_path"
        elif [ -d "$link_path" ]; then
            rmdir "$link_path" 2>/dev/null || true
        fi
    done
    if [[ "$data_path" =~ ^/[a-zA-Z0-9_./-]+$ && "$data_path" != / && "$data_path" != *..* ]]; then
        for sub in containerd docker kubelet harbor; do
            rm -rf "${data_path}/${sub}"
        done
    fi
    if [[ "$roles" = *,registry,* ]]; then
        rm -f /usr/local/bin/docker-compose
    fi
    rm -rf /etc/kubekey/rise
    if command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload 2>/dev/null || true
    fi
    printf '[OK] 已对称清理 hosts 标记、运行时数据目录与软链、systemd drop-in 与节点标记（保留 %s 挂载与 chrony/NFS）\n' "$data_path"
    ;;
 verify_all)
    if [[ "$roles" = *,control_plane,* || "$roles" = *,worker,* ]]; then
        ! systemctl is-active --quiet kubelet
    fi
    if [[ "$roles" = *,etcd,* ]]; then
        ! systemctl is-active --quiet etcd
        if [ "$purge" = true ] && [ -d /var/lib/etcd ]; then test -z "$(ls -A /var/lib/etcd)"; fi
    fi
    if [[ "$roles" = *,registry,* ]]; then
        ! systemctl is-active --quiet harbor
        ! systemctl is-active --quiet docker
    fi
    if [[ "$roles" = *,control_plane,* || "$roles" = *,worker,* || "$roles" = *,registry,* ]]; then
        ! systemctl is-active --quiet containerd
    fi
    printf '[OK] 全量清理验收通过（K8s/etcd/CRI/Harbor/hosts 已清理）\n'
    ;;
 *) exit 1;;
esac
