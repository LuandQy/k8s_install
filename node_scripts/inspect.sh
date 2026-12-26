#!/usr/bin/env bash
# Read-only node identity, conflict and storage inspection.
set -euo pipefail
test "$(uname -s)" = Linux || { echo '仅支持 Linux 节点' >&2; exit 1; }
test "$(id -u)" -eq 0 || { echo '检查需要 root 或免密 sudo' >&2; exit 1; }
for c in lsblk findmnt ip systemctl blkid wipefs; do
    command -v "$c" >/dev/null || { echo "缺少检查命令: $c" >&2; exit 1; }
done
. "${OS_RELEASE_FILE:-/etc/os-release}"
printf 'RISE_OS=%s\nRISE_OS_VERSION=%s\n' "$ID" "$VERSION_ID"
printf 'RISE_OS_DETAIL=%s\n' "${VERSION:-}"
printf 'RISE_ARCH=%s\nRISE_KERNEL=%s\nRISE_HOSTNAME=%s\n' "$(uname -m)" "$(uname -r)" "$(hostname)"
printf 'RISE_CPU_CORES=%s\nRISE_MEM_KB=%s\n' "$(nproc)" "$(awk '/^MemTotal:/{print $2}' "${RISE_MEMINFO_FILE:-/proc/meminfo}")"
printf 'RISE_IPS=%s\n' "$(ip -o -4 addr show | awk '{print $4}' | cut -d/ -f1 | xargs)"
printf 'RISE_MACHINE_ID=%s\n' "$(cat "${RISE_MACHINE_ID_FILE:-/etc/machine-id}")"
printf 'RISE_UUID=%s\n' "$(cat /sys/class/dmi/id/product_uuid 2>/dev/null || true)"
cgroup_fs="$(stat -fc %T /sys/fs/cgroup 2>/dev/null || true)"
case "$cgroup_fs" in
    cgroup2fs) printf 'RISE_CGROUP_VERSION=v2\n' ;;
    tmpfs) printf 'RISE_CGROUP_VERSION=v1\n' ;;
    *) printf 'RISE_CGROUP_VERSION=unknown\n' ;;
esac
resolv_file="${RISE_RESOLV_FILE:-/etc/resolv.conf}"
if [ -f "$resolv_file" ] && grep -qE '^[[:space:]]*nameserver[[:space:]]+[^[:space:]#]+' "$resolv_file"; then
    printf 'RISE_RESOLV_STATUS=ok\n'
else
    printf 'RISE_RESOLV_STATUS=empty\n'
    printf 'RISE_INFO=节点 /etc/resolv.conf 未配置 nameserver，prepare 阶段将自动补写默认网关或 114.114.114.114 兜底 DNS 以保障 CoreDNS/NodeLocalDNS 启动\n'
fi
comp="${6:-all}"
roles_arg="${7:-}"
check_k8s=1
check_harbor=1
if [ "$comp" = harbor ]; then check_k8s=0; fi
if [ "$comp" = k8s ]; then check_harbor=0; fi
if [ -n "$roles_arg" ]; then
    case ",$roles_arg," in *,control_plane,*|*,worker,*|*,etcd,*) ;; *) check_k8s=0 ;; esac
    case ",$roles_arg," in *,registry,*) ;; *) check_harbor=0 ;; esac
fi
for c in kubelet kubeadm kubectl containerd docker nerdctl podman; do
    if command -v "$c" >/dev/null; then
        printf 'RISE_BINARY=%s\n' "$c"
        if [ "$check_k8s" = 1 ] && { [ "$c" = kubelet ] || [ "$c" = kubeadm ]; }; then printf 'RISE_CONFLICT=已有K8s二进制:%s\n' "$c"; fi
    fi
done
managed_harbor=0
if [ "$check_harbor" = 1 ]; then
    if [ -f /etc/kubekey/rise/harbor-deployment-id ] || [ -f /etc/kubekey/rise/deployment-id ]; then
        managed_harbor=1
    elif systemctl cat harbor.service >/dev/null 2>&1 && ls /opt/harbor/*/harbor/prepare >/dev/null 2>&1; then
        managed_harbor=1
    fi
fi
if [ "$managed_harbor" = 1 ]; then
    printf 'RISE_MANAGED_HARBOR=1\n'
fi
for s in kubelet containerd docker etcd harbor; do
    if [ "$s" = kubelet ] || [ "$s" = etcd ]; then [ "$check_k8s" = 1 ] || continue; fi
    if [ "$s" = docker ] || [ "$s" = harbor ]; then [ "$check_harbor" = 1 ] || continue; fi
    if systemctl is-active --quiet "$s"; then
        if [ "$managed_harbor" = 1 ] && { [ "$s" = harbor ] || [ "$s" = docker ] || { [ "$s" = containerd ] && [ "$check_k8s" = 0 ]; }; }; then
            printf 'RISE_INFO=检测到KubeKey受管Harbor已运行(%s)，部署时将自动复用\n' "$s"
        else
            printf 'RISE_CONFLICT=运行中的服务:%s\n' "$s"
        fi
    fi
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
if [ "$check_k8s" = 1 ]; then
    for d in /etc/kubernetes /var/lib/etcd; do
        if [ -d "$d" ] && [ -n "$(ls -A "$d")" ]; then printf 'RISE_CONFLICT=已有配置或数据:%s\n' "$d"; fi
    done
    cni_dir="${RISE_CNI_DIR:-/etc/cni/net.d}"
    if [ -d "$cni_dir" ] && [ -n "$(ls -A "$cni_dir")" ]; then
        if _is_podman_only_cni_dir "$cni_dir"; then
            printf 'RISE_CONFLICT=预装Podman默认CNI:/etc/cni/net.d\n'
        else
            printf 'RISE_CONFLICT=已有配置或数据:/etc/cni/net.d\n'
        fi
    fi
    _detect_ipt_backend() {
        local cmd="$1" out=""
        if command -v "$cmd" >/dev/null 2>&1; then
            out=$("$cmd" -V 2>/dev/null || true)
            case "$out" in
                *"(nf_tables)"*) printf 'nf_tables\n' ;;
                *"(legacy)"*) printf 'legacy\n' ;;
            esac
        fi
    }
    _has_k8s_chains() {
        local save_cmd="$1"
        command -v "$save_cmd" >/dev/null 2>&1 || return 1
        ("$save_cmd" 2>/dev/null || true) | grep -qE '^:(KUBE-|cali-|DOCKER)'
    }
    ipt_backend="$(_detect_ipt_backend iptables)"
    ip6t_backend="$(_detect_ipt_backend ip6tables)"
    printf 'RISE_IPTABLES_BACKEND=%s\n' "${ipt_backend:-unknown}"
    printf 'RISE_IP6TABLES_BACKEND=%s\n' "${ip6t_backend:-unknown}"
    if [ -n "$ipt_backend" ] && [ -n "$ip6t_backend" ] && [ "$ipt_backend" != "$ip6t_backend" ]; then
        printf 'RISE_CONFLICT=iptables后端不一致:iptables=%s,ip6tables=%s(请用update-alternatives统一后端)\n' "$ipt_backend" "$ip6t_backend"
    elif [ "$ipt_backend" = nf_tables ]; then
        if _has_k8s_chains iptables-legacy-save || _has_k8s_chains ip6tables-legacy-save; then
            printf 'RISE_CONFLICT=iptables双表残留:当前使用nf_tables但iptables-legacy存在历史K8s/Calico/Docker链(请先清理legacy规则)\n'
        fi
    elif [ "$ipt_backend" = legacy ]; then
        if _has_k8s_chains iptables-nft-save || _has_k8s_chains ip6tables-nft-save; then
            printf 'RISE_CONFLICT=iptables双表残留:当前使用legacy但iptables-nft存在历史K8s/Calico/Docker链(请先清理nft规则)\n'
        fi
    fi
fi
if command -v ss >/dev/null; then
    ss_proc() {
        ss -H -lntp 2>/dev/null | awk -v port="$1" '
            $4 ~ (":" port "$") {
                if (match($0, /users:\(\("[^"]+"/)) {
                    print substr($0, RSTART + 9, RLENGTH - 10)
                    exit
                }
            }'
    }
    if [ "$check_k8s" = 1 ]; then
        for p in 2379 2380 6443 "${3:-8443}" 10250 10257 10259; do
            if ss -H -lnt | awk '{print $4}' | grep -qE ":${p}$"; then
                proc="$(ss_proc "$p" || true)"
                if [ -n "$proc" ]; then
                    printf 'RISE_CONFLICT=端口占用:%s(%s)\n' "$p" "$proc"
                else
                    printf 'RISE_CONFLICT=端口占用:%s\n' "$p"
                fi
            fi
        done
    fi
    if [ "${1:-0}" != 0 ] && [ "$check_harbor" = 1 ] && ss -H -lnt | awk '{print $4}' | grep -qE ":${1}$"; then
        proc="$(ss_proc "${1}" || true)"
        if [ "$managed_harbor" = 1 ]; then
            printf 'RISE_INFO=检测到KubeKey受管Harbor已监听端口:%s(%s)，部署时将自动复用\n' "$1" "${proc:-harbor}"
        elif [ -n "$proc" ]; then
            printf 'RISE_CONFLICT=仓库端口占用:%s(%s)\n' "$1" "$proc"
        else
            printf 'RISE_CONFLICT=仓库端口占用:%s\n' "$1"
        fi
    fi
else
    echo 'RISE_CONFLICT=无法检查端口:缺少ss'
fi
if [ "${2:-0}" = 1 ]; then
    nfs_target="${4:-}"
    while [[ "$nfs_target" == */ ]] && [ "$nfs_target" != / ]; do nfs_target="${nfs_target%/}"; done
    nfs_clients="${8:-}"
    shopt -s nullglob
    for file in /etc/exports /etc/exports.d/*.exports; do
        [ -f "$file" ] || continue
        if [ "$file" = "/etc/exports.d/rise-${5:-}.exports" ] && grep -qxF "# rise-managed:${5:-}" "$file"; then continue; fi
        if awk -v path="$nfs_target" '$0 !~ /^[[:space:]]*#/ && NF >= 1 {ep=$1; sub(/\/+$/, "", ep); if (ep=="") ep="/"; if (ep==path) found=1} END {exit !found}' "$file"; then
            if grep -q '^# rise-managed:' "$file"; then
                printf 'RISE_INFO=目标NFS路径已有旧集群受管导出配置(%s)，部署时将自动接管更新\n' "$file"
            elif awk -v path="$nfs_target" -v clients="$nfs_clients" '
                $0 !~ /^[[:space:]]*#/ && NF >= 2 {
                    sub(/#.*/, "")
                    ep = $1; sub(/\/+$/, "", ep); if (ep == "") ep = "/"
                    if (ep != path) next
                    for (i = 2; i <= NF; i++) {
                        p = index($i, "(")
                        if (p <= 1) continue
                        cl = substr($i, 1, p - 1)
                        opts = substr($i, p + 1); sub(/\).*$/, "", opts)
                        n = split(opts, arr, ",")
                        rw = 0; nrs = 0
                        for (j = 1; j <= n; j++) {
                            if (arr[j] == "rw") rw = 1
                            if (arr[j] == "no_root_squash") nrs = 1
                        }
                        if (rw && nrs) ok[cl] = 1
                    }
                }
                END {
                    m = split(clients, req, /[[:space:]]+/)
                    checked = 0
                    for (k = 1; k <= m; k++) {
                        if (req[k] == "") continue
                        checked = 1
                        if (!ok[req[k]] && !ok["*"]) exit 1
                    }
                    if (!checked && !ok["*"]) exit 1
                    exit 0
                }
            ' "$file"; then
                printf 'RISE_INFO=目标NFS路径已有兼容现场导出配置(%s)，部署时将跳过覆盖 exports\n' "$file"
            else
                echo 'RISE_CONFLICT=目标NFS路径已有非受管导出配置，请改为 existing'
            fi
        fi
    done
fi
chrony_cfg=/etc/chrony.conf
if [ -d /etc/chrony ] && [ -f /etc/chrony/chrony.conf ]; then chrony_cfg=/etc/chrony/chrony.conf; fi
if [ -f "$chrony_cfg" ]; then
    if grep -q '^# rise-managed:' "$chrony_cfg"; then
        chrony_owner="$(sed -n 's/^# rise-managed://p' "$chrony_cfg" | head -n 1)"
        printf 'RISE_NTP_STATUS=managed:%s\n' "$chrony_owner"
    elif command -v chronyc >/dev/null 2>&1; then
        chrony_track="$(chronyc -n -c tracking 2>/dev/null || true)"
        chrony_synced="$(printf '%s\n' "$chrony_track" | awk -F, 'NR==1 && NF==14 && $14=="Normal" && $1!="00000000" && $1!="7F7F0101" && ($3+0)>0 && ($3+0)<16 {print ($2 != "" ? $2 : $1) ":" $3}')"
        if [ -n "$chrony_synced" ]; then
            printf 'RISE_NTP_STATUS=unmanaged:synced:%s\n' "$chrony_synced"
        else
            printf 'RISE_NTP_STATUS=unmanaged:unsynced\n'
        fi
    fi
fi
echo 'RISE_ROUTES_BEGIN'
ip -j -4 route show
echo 'RISE_ROUTES_END'
echo 'RISE_LINKS_BEGIN'
ip -j link show
echo 'RISE_LINKS_END'
echo 'RISE_MOUNTS_BEGIN'
findmnt -J -o TARGET,SOURCE,FSTYPE,OPTIONS,SIZE,AVAIL
echo 'RISE_MOUNTS_END'
echo 'RISE_BLOCKS_BEGIN'
lsblk -b -J -p -o NAME,TYPE,SIZE,MODEL,SERIAL,FSTYPE,MOUNTPOINT,RO,PKNAME
echo 'RISE_BLOCKS_END'
