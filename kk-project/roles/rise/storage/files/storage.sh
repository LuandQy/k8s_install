#!/usr/bin/env bash
# Parameters: mode path device confirmation harbor_source roles [min_free_gib] [managed_spec] [dropin_name]
# Read-only probe: filesystem-check path (does not require root).
set -euo pipefail
die() { echo "[ERROR] $*" >&2; exit 1; }
DEFAULT_MANAGED_SPEC='containerd|/var/lib/containerd|containerd|registry,control_plane,worker;docker|/var/lib/docker|docker|registry;harbor|__HARBOR_SOURCE__|harbor|registry;kubelet|/var/lib/kubelet|kubelet|control_plane,worker'
check_runtime_filesystem() {
    local path="$1" probe="$1" fs options mount_root details
    [[ "$path" = /* ]] || die '文件系统检查需要绝对路径'
    # An existing data mount may contain a not-yet-created application directory.
    # Resolve its nearest existing ancestor without creating anything.
    while [ ! -e "$probe" ]; do probe="$(dirname "$probe")"; done
    fs="$(findmnt -n -o FSTYPE -T "$probe")" || die "无法识别 $path 的文件系统"
    options="$(findmnt -n -o OPTIONS -T "$probe")" || die "无法读取 $path 的挂载选项"
    case ",$options," in *,ro,*) die "$path 位于只读文件系统，不能作为运行时数据盘";; esac
    case "$fs" in
        ext4) ;;
        xfs)
            command -v xfs_info >/dev/null || die "$path 使用 XFS，但缺少 xfs_info，无法证明 ftype=1；请先离线准备 xfsprogs 并核验"
            mount_root="$(findmnt -n -o TARGET -T "$probe")" || die "无法识别 $path 的 XFS 挂载点"
            details="$(xfs_info "$mount_root" 2>&1)" || die "XFS ftype 核验失败（${mount_root}）：$details"
            [[ "$details" =~ (^|[[:space:],])ftype=1([[:space:],]|$) ]] || die "$path 的 XFS 未证明 ftype=1，不能作为运行时数据盘；请核验 xfs_info 输出"
            ;;
        *) die "$path 的文件系统为 ${fs:-未知}，不支持作为 Docker/containerd/Harbor 数据盘；仅支持 ext4 或已验证 ftype=1 的 XFS，不会转换或格式化现有文件系统";;
    esac
    printf '[OK] 运行时数据盘文件系统：%s（%s）\n' "$fs" "$path"
}
if [ "${1:-}" = filesystem-check ]; then
    [ "$#" -eq 2 ] || die '用法：storage.sh filesystem-check /绝对路径'
    check_runtime_filesystem "$2"
    exit 0
fi
mode="$1"; target="${2%/}"; device="$3"; confirmation="$4"; harbor_source="$5"; roles=",$6,"; minimum="${7:-20}"
managed_spec="${8:-$DEFAULT_MANAGED_SPEC}"; [ -n "$managed_spec" ] || managed_spec="$DEFAULT_MANAGED_SPEC"
dropin_name="${9:-rise-data.conf}"; [ -n "$dropin_name" ] || dropin_name='rise-data.conf'
[ -n "$target" ] || target=/data
[[ "$minimum" =~ ^[1-9][0-9]{0,4}$ ]] || die '可用空间阈值无效'
test "$(uname -s)" = Linux && test "$(id -u)" -eq 0 || die '需要 Linux root'

resource_matches_roles() {
    local req_roles="$1" r
    local -a rlist=()
    IFS=, read -r -a rlist <<< "$req_roles"
    for r in "${rlist[@]}"; do
        [ -n "$r" ] || continue
        if [[ "$roles" = *",$r,"* ]]; then return 0; fi
    done
    return 1
}

for_each_managed_resource() {
    local cb="$1" entry unit src subdir rroles
    local -a entries=()
    IFS=';' read -r -a entries <<< "$managed_spec"
    for entry in "${entries[@]}"; do
        [ -n "$entry" ] || continue
        IFS='|' read -r unit src subdir rroles <<< "$entry"
        if [ "$src" = '__HARBOR_SOURCE__' ]; then src="$harbor_source"; fi
        resource_matches_roles "$rroles" || continue
        "$cb" "$unit" "$src" "$subdir"
    done
}

check_min_free_space() {
    local check_path="$1" label="$2" available
    available=$(df -Pk "$check_path" | awk 'NR==2{print $4}')
    [[ "$available" =~ ^[0-9]+$ ]] && [ "$available" -ge "$((minimum*1024*1024))" ] ||
        die "${label}可用空间不足，至少需要 ${minimum} GiB（当前 $(awk -v kib="${available:-0}" 'BEGIN{printf "%.1f",kib/1024/1024}') GiB）"
    printf '%s\n' "$available"
}

is_managed_harbor_node() {
    [[ "$roles" = *,registry,* ]] || return 1
    [ -f /etc/kubekey/rise/harbor-deployment-id ] || [ -f /etc/kubekey/rise/deployment-id ] ||
        { systemctl cat harbor.service >/dev/null 2>&1 && ls /opt/harbor/*/harbor/prepare >/dev/null 2>&1; }
}

native_check() {
    local min_gib="${7:-20}" available
    minimum="$min_gib"
    [[ "$minimum" =~ ^[1-9][0-9]{0,4}$ ]] || die '根分区空间阈值无效'
    available="$(check_min_free_space / '根分区')"
    check_native_dir() {
        local unit="$1" path="$2"
        if [ -L "$path" ]; then
            printf '[WARN] %s 已有软链接，native 模式跳过并保留现有链接\n' "$path" >&2
        elif [ -e "$path" ]; then
            if [ -d "$path" ] && [ -n "$(ls -A "$path" 2>/dev/null || true)" ]; then
                printf '[WARN] %s 已有数据，native 模式跳过覆盖并保留现有目录\n' "$path" >&2
            elif [ ! -d "$path" ]; then
                die "$path 不是目录，请人工处理"
            fi
        fi
        if systemctl is-active --quiet "$unit" 2>/dev/null; then
            if is_managed_harbor_node && { [ "$unit" = harbor ] || [ "$unit" = docker ] || [ "$unit" = containerd ]; }; then
                printf '[INFO] 受管 Harbor 节点 %s 已运行，跳过冲突检查\n' "$unit" >&2
            else
                die "$unit 正在运行，请人工处理"
            fi
        fi
        return 0
    }
    for_each_managed_resource check_native_dir
    printf '[OK] native 模式：跳过软链接，保留原生数据目录；根分区可用 %s GiB（最低 %s GiB）\n' "$(awk -v kib="$available" 'BEGIN{printf "%.1f",kib/1024/1024}')" "$minimum"
}
if [ "$mode" = native-check ]; then native_check "$@"; exit 0; fi

root_dev="$(findmnt -n -o MAJ:MIN -T /)"
if [ "$mode" = reuse ]; then
    probe="$target"
    while [ ! -e "$probe" ] && [ "$probe" != / ]; do probe="$(dirname "$probe")"; done
    probe_dev="$(findmnt -n -o MAJ:MIN -T "$probe")"
    if [ "$probe_dev" = "$root_dev" ]; then
        mode=native
    else
        mode=existing
    fi
fi

# Fail before creating a target directory, acquiring a writable lock, or linking
# component data. A mounted exFAT/NTFS disk is not a Linux runtime data volume.
if [ "$mode" = existing ]; then check_runtime_filesystem "$target"; fi
for c in findmnt lsblk blkid wipefs flock; do command -v "$c" >/dev/null || die "缺少 $c"; done
exec 9>/run/lock/rise-deploy-storage.lock
flock -n 9 || die '其他磁盘准备进程正在运行'
if [ "$mode" = native ]; then
    native_check "$@"
    mkdir -p /etc/kubekey/rise
    printf 'native\n' > /etc/kubekey/rise/storage-mode
    exit 0
fi
[[ "$target" = /* && "$target" != / && "$target" != *'..'* ]] || die '数据目录无效'
mkdir -p "$target"

# Refuse conflicting symlinks or active non-managed runtimes; skip non-empty /var/lib/* directories safely.
precheck_link() {
    local unit="$1" src="$2" subdir="$3" dst="$target/$3"
    if [ -L "$src" ]; then
        test "$(readlink -m "$src")" = "$(readlink -m "$dst")" || die "$src 指向其他位置，请人工处理"
    elif [ -e "$src" ] && [ "$src" != "$dst" ]; then
        if [ -d "$src" ] && [ -n "$(ls -A "$src" 2>/dev/null || true)" ]; then
            printf '[WARN] %s 已有数据，将跳过该目录软链接迁移并保留原目录\n' "$src" >&2
        elif [ ! -d "$src" ]; then
            die "$src 不是目录，请人工处理"
        fi
    fi
    if systemctl is-active --quiet "$unit" 2>/dev/null; then
        if is_managed_harbor_node && { [ "$unit" = harbor ] || [ "$unit" = docker ] || [ "$unit" = containerd ]; }; then
            printf '[INFO] 受管 Harbor 节点 %s 已运行，跳过冲突检查\n' "$unit" >&2
        else
            die "$unit 正在运行，请人工处理"
        fi
    fi
    return 0
}
for_each_managed_resource precheck_link

empty_disk() {
    test -b "$device" || die '所选设备不是块设备'
    test "$(lsblk -dn -o TYPE "$device")" = disk || die '仅允许整盘创建 GPT'
    test "$(lsblk -dn -o RO "$device" | xargs)" = 0 || die '只读设备'
    test "$(lsblk -nr -o NAME "$device" | wc -l | xargs)" = 1 || die '设备已有分区或映射'
    test -z "$(lsblk -dn -o FSTYPE "$device")" || die '设备已有文件系统'
    test -z "$(wipefs -n --noheadings "$device")" || die '设备存在数据签名'
    test -z "$(lsblk -dn -o MOUNTPOINT "$device")" || die '设备已挂载'
    test "$(lsblk -dn -o MAJ:MIN "$device")" != "$root_dev" || die '拒绝系统盘'
    local name
    name="$(basename "$(readlink -f "$device")")"
    test -z "$(ls -A "/sys/class/block/$name/holders")" || die '设备正在被 LVM/RAID/映射占用'
    ! swapon --noheadings --raw --show=NAME | grep -qxF "$device" || die '设备用于 swap'
}
fstab_target_exists() {
    local tab="${1:-/etc/fstab}"
    awk -v p="$target" '$0 !~ /^[[:space:]]*#/ && $2==p {found=1} END{exit !found}' "$tab"
}
fstab_uuid_exists() {
    local want_uuid="$1" tab="${2:-/etc/fstab}"
    awk -v u="UUID=$want_uuid" '$0 !~ /^[[:space:]]*#/ && $1==u {found=1} END{exit !found}' "$tab"
}
fstab_matches_target_uuid() {
    local want_uuid="$1" tab="${2:-/etc/fstab}"
    awk -v p="$target" -v u="UUID=$want_uuid" '$0 !~ /^[[:space:]]*#/ && $2==p && $1==u {found=1} END{exit !found}' "$tab"
}

is_already_provisioned() {
    mountpoint -q "$target" || return 1
    local cur_dev cur_fs src_part cur_uuid req_base pkname
    cur_dev="$(findmnt -n -o MAJ:MIN -T "$target" 2>/dev/null || true)"
    [ -n "$cur_dev" ] && [ "$cur_dev" != "$root_dev" ] || return 1
    cur_fs="$(findmnt -n -o FSTYPE -T "$target" 2>/dev/null || true)"
    [ "$cur_fs" = ext4 ] || return 1
    src_part="$(findmnt -n -o SOURCE -T "$target" 2>/dev/null || true)"
    [ -n "$src_part" ] || return 1
    cur_uuid="$(findmnt -n -o UUID -T "$target" 2>/dev/null || blkid -s UUID -o value "$src_part" 2>/dev/null || true)"
    [ -n "$cur_uuid" ] || return 1
    fstab_matches_target_uuid "$cur_uuid" /etc/fstab || return 1
    findmnt --verify --tab-file /etc/fstab >/dev/null 2>&1 || return 1
    if [ -n "$device" ] && [ "$device" != - ]; then
        req_base="$(basename "$(readlink -f "$device")")"
        pkname="$(lsblk -no PKNAME "$src_part" 2>/dev/null || true)"
        [ "$pkname" = "$req_base" ] || [ "$(basename "$(readlink -f "$src_part")")" = "$req_base" ] || return 1
    fi
    IDEMPOTENT_UUID="$cur_uuid"
    return 0
}

MOUNTED_BY_US=false
FSTAB_BACKUP=''
FSTAB_TMP=''
_rollback_provision() {
    local rc=$?
    trap - ERR
    set +e
    [ -z "$FSTAB_TMP" ] || rm -f "$FSTAB_TMP"
    if [ -n "$FSTAB_BACKUP" ] && [ -f "$FSTAB_BACKUP" ]; then
        cp -a "$FSTAB_BACKUP" /etc/fstab && printf '[WARN] 已从 %s 回滚 /etc/fstab\n' "$FSTAB_BACKUP" >&2
    fi
    if [ "$MOUNTED_BY_US" = true ] && mountpoint -q "$target"; then
        umount "$target" && printf '[WARN] 已卸载回滚挂载点 %s\n' "$target" >&2
    fi
    exit "$rc"
}

if [ "$mode" = format ] || [ "$mode" = provision ]; then
    if is_already_provisioned; then
        printf '[OK] 数据盘已格式化并持久化挂载至 %s（UUID=%s），幂等跳过分区与 /etc/fstab 写入\n' "$target" "$IDEMPOTENT_UUID"
    else
        for c in parted partprobe udevadm mkfs.ext4; do command -v "$c" >/dev/null || die "缺少 $c"; done
        mountpoint -q "$target" && die '目标已经挂载，不允许格式化覆盖'
        test -z "$(ls -A "$target")" || die '目标目录非空，禁止挂载遮蔽数据'
        ! fstab_target_exists /etc/fstab || die 'fstab 已有目标路径，请人工检查'
        [ -n "$device" ] && [ "$device" != - ] || die '检测并新建挂载数据盘必须提供目标设备路径'
        empty_disk
        size="$(lsblk -bdn -o SIZE "$device" | xargs)"
        expected="FORMAT:$device:$size"
        test "$confirmation" = "$expected" || die '格式化确认内容不匹配'
        # Recheck after confirmation, immediately before the destructive action.
        empty_disk
        parted -s "$device" mklabel gpt
        parted -s "$device" mkpart primary ext4 1MiB 100%
        partprobe "$device"
        udevadm settle
        partition="$(lsblk -nrpo NAME,TYPE "$device" | awk '$2=="part"{print $1}')"
        test "$(printf '%s\n' "$partition" | wc -l | xargs)" = 1 && test -b "$partition" || die '分区识别失败'
        mkfs.ext4 -F "$partition" </dev/null
        uuid="$(blkid -s UUID -o value "$partition")"
        test -n "$uuid" || die '未获得 UUID'
        trap _rollback_provision ERR
        mount "UUID=$uuid" "$target"
        MOUNTED_BY_US=true
        FSTAB_TMP="/etc/fstab.rise.$$.tmp"
        cp -a /etc/fstab "$FSTAB_TMP"
        ! fstab_target_exists "$FSTAB_TMP" || die 'fstab 已存在该路径条目，请人工检查'
        ! fstab_uuid_exists "$uuid" "$FSTAB_TMP" || die 'fstab 已存在相同 UUID 条目，请人工检查'
        printf 'UUID=%s %s ext4 defaults 0 2\n' "$uuid" "$target" >> "$FSTAB_TMP"
        findmnt --verify --tab-file "$FSTAB_TMP" >/dev/null || die '/etc/fstab 语法预校验失败，已自动回滚'
        FSTAB_BACKUP="/etc/fstab.rise.$(date +%s).$$.bak"
        cp -a /etc/fstab "$FSTAB_BACKUP"
        mv "$FSTAB_TMP" /etc/fstab
        FSTAB_TMP=''
        findmnt --verify --tab-file /etc/fstab >/dev/null
        findmnt --fstab --target "$target" >/dev/null
        actual_uuid="$(findmnt -n -o UUID -T "$target" 2>/dev/null || blkid -s UUID -o value "$(findmnt -n -o SOURCE -T "$target")")"
        [ "$actual_uuid" = "$uuid" ] || die "挂载 UUID 核对失败（期望 $uuid，实际 ${actual_uuid:-无}）"
        probe_file="$target/.rise-mount-probe.$$"
        printf 'ok\n' > "$probe_file" && rm -f "$probe_file"
        trap - ERR
        printf '[OK] 已原子写入 /etc/fstab 并验证挂载生效: UUID=%s %s ext4 defaults 0 2\n' "$uuid" "$target"
    fi
elif [ "$mode" != existing ]; then
    die '必须选择 reuse(native/existing) 或 provision(format)'
fi

data_dev="$(findmnt -n -o MAJ:MIN -T "$target")"
test "$data_dev" != "$root_dev" || die '选择的目录仍位于根分区，请选择其他大容量挂载盘'
findmnt -T "$target" -o TARGET,SOURCE,FSTYPE,UUID,SIZE,AVAIL
mount_root="$(findmnt -n -o TARGET -T "$target")"
test "$mount_root" != / || die '未找到独立数据盘挂载点'
findmnt --fstab --target "$mount_root" >/dev/null || die '现有数据盘未配置持久挂载，请人工配置 fstab 后重试'
check_min_free_space "$target" '独立数据盘' >/dev/null

link_dir() {
    local unit="$1" src="$2" subdir="$3" dst="$target/$3"
    mkdir -p "$dst"
    if [ "$src" != "$dst" ]; then
        if [ -L "$src" ]; then
            test "$(readlink -f "$src")" = "$(readlink -f "$dst")" || die "$src 指向其他位置，请人工处理"
        elif [ -e "$src" ]; then
            if [ -d "$src" ] && [ -n "$(ls -A "$src" 2>/dev/null || true)" ]; then
                printf '[WARN] %s 已有数据，跳过软链接迁移并保留原目录\n' "$src" >&2
                return 0
            fi
            [ -d "$src" ] || die "$src 不是目录，请人工处理"
            if systemctl is-active --quiet "$unit" 2>/dev/null; then
                printf '[WARN] %s 正在运行，跳过软链接迁移\n' "$unit" >&2
                return 0
            fi
            rmdir "$src"
            ln -s "$dst" "$src"
        else
            mkdir -p "$(dirname "$src")"
            ln -s "$dst" "$src"
        fi
    fi
    mkdir -p "/etc/systemd/system/$unit.service.d"
    printf '[Unit]\nRequiresMountsFor=%s\n' "$dst" > "/etc/systemd/system/$unit.service.d/$dropin_name"
    echo "[OK] $src -> $dst"
}
for_each_managed_resource link_dir
systemctl daemon-reload
mkdir -p /etc/kubekey/rise
printf 'existing\n' > /etc/kubekey/rise/storage-mode
