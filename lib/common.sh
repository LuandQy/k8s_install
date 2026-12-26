#!/usr/bin/env bash
# Shared shell functions. This file does not execute node operations when sourced.
#
# The delivery is Linux-only: mapfile (Bash 4.0+) and indirect expansion with
# defaults (${var:-}) are used throughout. macOS Bash 3.2 would otherwise fail
# much later with an unrelated "unbound variable" message, so fail up front.
if [ "${BASH_VERSINFO[0]:-0}" -lt 4 ] ||
   { [ "${BASH_VERSINFO[0]}" -eq 4 ] && [ "${BASH_VERSINFO[1]:-0}" -lt 4 ]; }; then
    printf '[ERROR] 需要 Bash 4.4 或更高版本，当前为 %s。部署控制端必须使用 Linux（如 Ubuntu 22.04/24.04，Bash 5.x）。\n' "${BASH_VERSION:-unknown}" >&2
    exit 1
fi
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
resolve_assets_dir() {
    if [ -n "${RISE_ASSETS_DIR:-}" ]; then
        printf '%s\n' "${RISE_ASSETS_DIR%/}"
        return 0
    fi
    if [ -d "$ROOT/assets" ]; then
        printf '%s\n' "$ROOT/assets"
        return 0
    fi
    local sibling
    sibling="$(dirname -- "$ROOT")/assets"
    if [ -d "$sibling" ] && { [ -e "$sibling/artifact" ] || [ -e "$sibling/deps" ] || [ -e "$sibling/tools" ]; }; then
        printf '%s\n' "$sibling"
        return 0
    fi
    printf '%s\n' "$ROOT/assets"
}
resolve_asset_subpath() {
    local rel="$1" base
    base="$(resolve_assets_dir)"
    if [ -e "$base/$rel" ]; then
        printf '%s/%s\n' "$base" "$rel"
    elif [ -z "${RISE_ASSETS_DIR:-}" ] && [ -e "$ROOT/$rel" ]; then
        printf '%s/%s\n' "$ROOT" "$rel"
    else
        printf '%s/%s\n' "$base" "$rel"
    fi
}
refresh_assets_env() {
    ASSETS_DIR="$(resolve_assets_dir)"
    export ASSETS_DIR
    local tdir=''
    case "$(uname -s):$(uname -m)" in
        Linux:x86_64|Linux:amd64) tdir="$(resolve_asset_subpath tools/amd64)" ;;
        Linux:aarch64|Linux:arm64) tdir="$(resolve_asset_subpath tools/arm64)" ;;
    esac
    if [ -n "$tdir" ] && [ -x "$tdir/jq" ]; then
        case ":$PATH:" in
            *":$tdir:"*) ;;
            *) export PATH="$tdir:$PATH" ;;
        esac
    fi
}
normalize_delivery_permissions() {
    [ "${_RISE_PERMS_NORMALIZED:-0}" != 1 ] || return 0
    _RISE_PERMS_NORMALIZED=1
    export _RISE_PERMS_NORMALIZED
    if [ -w "$ROOT" ]; then
        find "$ROOT" \
            \( -path "$ROOT/assets" -o -path "$ROOT/runtime" -o -path "$ROOT/.git" -o -path "$ROOT/.test-tmp" \) -prune -o \
            -type f -name '*.sh' ! -perm -u+x -exec chmod a+rx {} + 2>/dev/null || true
    fi
    local assets_base arch_dir tool_file
    assets_base="$(resolve_assets_dir)"
    for arch_dir in "$assets_base/tools/amd64" "$assets_base/tools/arm64" "$ROOT/tools/amd64" "$ROOT/tools/arm64"; do
        [ -d "$arch_dir" ] && [ -w "$arch_dir" ] || continue
        for tool_file in "$arch_dir"/*; do
            [ -f "$tool_file" ] && [ -w "$tool_file" ] && [ ! -x "$tool_file" ] || continue
            case "${tool_file##*/}" in
                *.sha256|SHA256SUMS|*.txt|*.md|*.json|*.yaml|*.yml|*.env) continue ;;
            esac
            chmod a+rx "$tool_file" 2>/dev/null || true
        done
    done
}
normalize_delivery_permissions
refresh_assets_env
[ ! -f "$ROOT/lib/extensions.sh" ] || . "$ROOT/lib/extensions.sh"
# 日志级别：RISE_LOG_LEVEL=quiet|info|debug（默认 info）。
# info 输出 INFO/WARN/ERROR；debug 额外输出 DEBUG、模板/命令追踪和失败位置。
# 交付要求日志不做脱敏，因此 debug 及正常日志都可能包含完整命令与凭据；
# 日志目录须按凭据资料保管，不能随公开包或问题截图外发。
RISE_LOG_LEVEL="${RISE_LOG_LEVEL:-info}"
case "$RISE_LOG_LEVEL" in
    quiet|info|debug) ;;
    *) printf '[ERROR] RISE_LOG_LEVEL 必须为 quiet/info/debug，当前为 %s\n' "$RISE_LOG_LEVEL" >&2; exit 1;;
esac
export RISE_LOG_LEVEL
log_is_debug() { [ "$RISE_LOG_LEVEL" = debug ]; }
log_is_quiet() { [ "$RISE_LOG_LEVEL" = quiet ]; }
# 错误上下文只输出阶段和目录，不输出命令、参数或环境。
# 不覆盖部署回执的 EXIT trap；已有失败状态保存逻辑仍负责记录实际部署进度。
die() {
    printf '[ERROR] %s\n' "$*" >&2
    printf '当前阶段：%s\n' "${ERROR_PHASE:-${stage:-配置与前置校验}}" >&2
    [ -z "${RUN_DIR:-}" ] || printf '运行记录：%s\n' "$RUN_DIR" >&2
    if log_is_debug; then
        printf '[DEBUG] 失败位置：%s:%s；函数 %s\n' "${BASH_SOURCE[1]##*/}" "${BASH_LINENO[0]}" "${FUNCNAME[1]:-main}" >&2
    fi
    recovery_hint >&2
    exit 1
}
# 调用入口显式设置上下文，子脚本继承；不能仅凭有日志目录就推荐续跑安装。
# 扩容优先级最高，避免其 init/check 子进程误导用户重装已有集群。
recovery_hint() {
    case "${RECOVERY_CONTEXT:-${stage:-config}}" in
        expansion) printf '处理建议：人工核对扩容记录、新旧节点及集群成员；不要直接重试、删除记录或续跑整套安装。\n';;
        init|keys|storage|kernel) printf '处理建议：核对日志与实际磁盘/挂载后，先确认接入已完成（./deploy.sh access --env 原配置文件），再执行 ./deploy.sh prepare --env 原配置文件；没有接入记录时使用 ./deploy.sh all。不要直接续跑安装。\n';;
        check|verify) printf '处理建议：根据报告修复后重新检查，使用原来的 check/verify 命令；检查失败本身不代表需要重装。\n';;
        deploy|install|resume|redeploy-run)
            printf '处理建议：先核对 ./deploy.sh status 和运行日志；仅有匹配的未完成部署回执时选择 resume，并保留原 --env 与 --components 参数。\n';;
        reset|redeploy) printf '处理建议：核对本地状态与实际集群，保留原参数进入维护操作；不要手动删除回执或绕过确认。\n';;
        *) printf '处理建议：修正输入或前置条件后重新执行；先用 ./deploy.sh status 查看记录，部分节点操作可能已生效。\n';;
    esac
}
log() { log_is_quiet || printf '[%s] [INFO] %s\n' "$(date '+%F %T')" "$*" >&2; }
log_warn() { log_is_quiet || printf '[%s] [WARN] %s\n' "$(date '+%F %T')" "$*" >&2; }
log_error() { printf '[%s] [ERROR] %s\n' "$(date '+%F %T')" "$*" >&2; }
log_debug() { log_is_debug || return 0; printf '[%s] [DEBUG] %s\n' "$(date '+%F %T')" "$*" >&2; }
# --debug 在解析参数后才生效，因此追踪必须可延迟开启。
log_debug_apply_trace() {
    log_is_debug || return 0
    [ "${RISE_LOG_TRACE:-1}" = 0 ] && return 0
    PS4='+ ${BASH_SOURCE##*/}:${LINENO}: '
    set -x
    trap 'rc=$?; printf "[%s] [DEBUG] 命令失败 rc=%s：%s:%s\n" "$(date "+%F %T")" "$rc" "${BASH_SOURCE[0]##*/}" "${LINENO}" >&2' ERR
}
need() { command -v "$1" >/dev/null 2>&1 || die "缺少命令: $1"; }
json_quote() { printf '%s' "$1" | jq -Rs .; }
safe_path() {
    [[ "$1" =~ ^/[a-zA-Z0-9_./-]+$ && "$1" != *'..'* ]] || die "无效路径: $1"
    case "${1%/}" in ''|/etc|/var|/var/lib|/usr|/boot) die "拒绝危险路径: $1";; esac
}
ipv4() {
    local part oldifs="$IFS"; local -a octets
    IFS=. read -r -a octets <<< "$1"
    [ "${#octets[@]}" -eq 4 ] || return 1
    for part in "${octets[@]}"; do
        [[ "$part" =~ ^[0-9]{1,3}$ ]] && [ "$((10#$part))" -le 255 ] || return 1
    done
}
ip_number() {
    local a b c d
    ipv4 "$1" || die "无效 IPv4: $1"
    IFS=. read -r a b c d <<< "$1"
    printf '%s\n' "$(( (10#$a << 24) + (10#$b << 16) + (10#$c << 8) + 10#$d ))"
}
cidr_bounds() {
    local address="${1%/*}" prefix="${1##*/}" number mask
    [[ "$1" = */* && "$prefix" =~ ^[0-9]{1,2}$ ]] && [ "$prefix" -le 32 ] || die "无效 CIDR: $1"
    number="$(ip_number "$address")"
    if [ "$prefix" -eq 0 ]; then mask=0; else mask=$(( (0xffffffff << (32-prefix)) & 0xffffffff )); fi
    [ "$((number & mask))" -eq "$number" ] || die "CIDR 不是网络地址: $1"
    printf '%s %s\n' "$number" "$((number | (0xffffffff ^ mask)))"
}
has_role() { [[ ",$NODE_ROLES," = *",$1,"* ]]; }
parse_node() {
    IFS='|' read -r NODE_NAME NODE_ADDRESS NODE_INTERNAL NODE_USER NODE_PORT NODE_ARCH NODE_OS NODE_ROLES NODE_CONNECTION NODE_DATA NODE_DATA_MODE NODE_DEVICE NODE_PASS_ENV <<< "$1"
}
node_lines() { printf '%s\n' "$NODES" | sed '/^[[:space:]]*#/d; /^[[:space:]]*$/d'; }
 . "$ROOT/lib/components.sh"
. "$ROOT/lib/config.sh"
new_run() {
    umask 077
    if [ -n "${RUN_DIR:-}" ]; then
        # --output 指定路径时仍禁止复用目录，避免覆盖上一次运行记录。
        [ ! -e "$RUN_DIR" ] || die 'RUN_DIR 已存在，请每次使用新目录'
        mkdir -p "$(dirname -- "$RUN_DIR")"
        mkdir "$RUN_DIR"
    else
        # redeploy 会 exec 回部署入口，PID 不变且可能仍处于同一秒。
        # mktemp 原子创建唯一目录，避免依赖时间精度或为了避碰而 sleep。
        local runs_base
        if [ -n "${RISE_RUNS_DIR:-}" ]; then
            safe_path "$RISE_RUNS_DIR"
            runs_base="${RISE_RUNS_DIR%/}"
        elif [ -n "${CLUSTER_NAME:-}" ]; then
            runs_base="$ROOT/runtime/cli/$CLUSTER_NAME/runs"
        else
            runs_base="$ROOT/runtime/cli/runs"
        fi
        mkdir -p "$runs_base"
        RUN_DIR=$(mktemp -d "$runs_base/$(date +%Y%m%dT%H%M%S)-$$.XXXXXX")
    fi
    RUN_DIR="$(cd "$RUN_DIR" && pwd)"
    export RUN_DIR
}
linux_root() {
    [ "$(uname -s)" = Linux ] && [ "$(id -u)" -eq 0 ] || die '实际执行要求 Linux root，render 可在 macOS 执行'
}
ensure_root() {
    [ "$#" -gt 0 ] || die 'ensure_root 缺少执行命令参数'
    [ "$(uname -s)" = Linux ] || return 0
    [ "$(id -u)" -ne 0 ] || return 0
    command -v sudo >/dev/null 2>&1 || die '需要 Linux root 权限且未安装 sudo；请切换到 root 后重试'
    if [ -t 0 ] && [ -t 1 ] && [ "${NONINTERACTIVE:-false}" != true ]; then
        shopt -s execfail
        exec sudo -E -- "$@" || die 'sudo 提权执行失败；请切换到 root 后重试'
    fi
    if sudo -n true >/dev/null 2>&1; then
        shopt -s execfail
        exec sudo -n -E -- "$@" || die 'sudo 非交互提权执行失败；请切换到 root 后重试'
    fi
    die '需要 Linux root 权限；非交互模式请使用 root 运行或配置免密 sudo（sudo -n）'
}
controller_lock() {
    need flock
    # A child must retain the inherited open-file description. Reopening the
    # same inode creates a competing lock, even within one deployment tree.
    if [ ! /dev/fd/8 -ef /run/lock/rise-deploy-controller.lock ]; then
        exec 8>/run/lock/rise-deploy-controller.lock
    fi
    flock -n 8 || die '控制端已有部署操作执行中'
}
cluster_lock() {
    [ -n "${STATE_DIR:-}" ] || return 0
    local real_state lock_file
    if command -v python3 >/dev/null 2>&1; then
        real_state=$(PYTHONDONTWRITEBYTECODE=1 python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$STATE_DIR")
    else
        real_state="$STATE_DIR"
    fi
    # Web executor or a parent CLI script already holds <state_dir>.lock.
    if [ -n "${RISE_CLUSTER_LOCK_HELD:-}" ] && [ "$RISE_CLUSTER_LOCK_HELD" = "$real_state" ]; then
        return 0
    fi
    need flock
    mkdir -p "$(dirname -- "$STATE_DIR")"
    lock_file="${STATE_DIR}.lock"
    if [ ! /dev/fd/9 -ef "$lock_file" ]; then
        exec 9>"$lock_file"
    fi
    flock -n 9 || die "此集群已有进程正在执行操作，请等待完成（锁: ${lock_file}）"
    RISE_CLUSTER_LOCK_HELD="$real_state"
    export RISE_CLUSTER_LOCK_HELD
    RISE_CLI_STATE_OWNER_PID="$$"
}
state_store_sync() {
    [ -n "${STATE_DIR:-}" ] && [ -f "$ROOT/lib/state_store.py" ] && command -v python3 >/dev/null 2>&1 || return 0
    PYTHONDONTWRITEBYTECODE=1 python3 "$ROOT/lib/state_store.py" "$@" >/dev/null 2>&1 || true
}
assert_no_pending_expansion() {
    [ ! -e "${STATE_DIR}.expansion" ] || die "存在未完成扩容，禁止按旧清单继续部署或删除；请先核对 ${STATE_DIR}.expansion 中的运行记录和全部节点"
}
nfs_notice() {
    [ "${_RISE_NFS_NOTICED:-false}" != true ] || return 0
    [ "${COMPONENTS:-all}" != harbor ] && [ "${NFS_MODE:-none}" != none ] || return 0
    case "${WF_ACTIVE:-${stage:-}}" in
        harbor|harbor-*|images-*|node-images-*|ledger|verify|status|render) return 0;;
    esac
    _RISE_NFS_NOTICED=true
    log '已选择 NFS：deps 安装匹配系统的服务端依赖，离线介质缺包即停止；services-init 配置并验收挂载读写。'
    log 'services-verify 验证临时挂载读写；CSI/PVC 和业务 UID/GID 权限仍需实机验收。'
}
nfs_preflight() {
    [ "${DELIVERY_PREPARE:-false}" != true ] || return 0
    [ "${COMPONENTS:-all}" != harbor ] && [ "$NFS_MODE" = new ] || return 0
    local row found=false
    while IFS= read -r row; do
        parse_node "$row"
        if [ "$NODE_NAME" = "$NFS_NODE" ]; then
            node_run "$ROOT/node_scripts/nfs-preflight.sh"
            found=true
        fi
    done < <(active_node_lines)
    [ "$found" = true ] || [ "${VALIDATION_SCOPE:-cluster}" = workers ] || die 'NFS 服务端不在活动节点清单中'
}
choose_kk() {
    local rel
    case "$(uname -m)" in x86_64|amd64) rel=tools/amd64/kk;; aarch64|arm64) rel=tools/arm64/kk;; *) die '控制机架构不支持';; esac
    KK="$(resolve_asset_subpath "$rel")"
    [ -x "$KK" ] || die "缺少可执行文件 $KK（自动查找 ./assets 与同级 ../assets，或通过 --assets-dir / RISE_ASSETS_DIR 指定）；请确认离线资产包已解压或运行 ./tools/kk-fetch.sh --version $KK_VERSION --apply"
    local version_output actual_version
    version_output=$("$KK" version 2>&1) || die "kk version 执行失败: $version_output"
    actual_version=$(printf '%s\n' "$version_output" | jq -er '.gitVersion | select(type=="string")') || die "无法解析 kk 版本 JSON: $version_output"
    [ "$actual_version" = "$KK_VERSION" ] || die "kk 版本必须为 $KK_VERSION，实际为 $actual_version"
}
supported_kubernetes_versions() {
    python3 "$ROOT/lib/kubernetes-versions.py" --root "$ROOT" list
}
default_kubernetes_version() {
    python3 "$ROOT/lib/kubernetes-versions.py" --root "$ROOT" default
}
schema_default() {
    python3 "$ROOT/lib/schema-defaults.py" --root "$ROOT" --get "$1"
}
supported_kubekey_versions() {
    python3 - "$ROOT/web/schema.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding='utf-8'))
for field in data.get('settings', []):
    if field.get('key') == 'KK_VERSION':
        for ver in field.get('enum', []):
            print(ver)
        break
PY
}
ssh_host_options() {
    SSH_HOST_OPTIONS=(-o StrictHostKeyChecking=accept-new)
    [ -n "${SSH_KNOWN_HOSTS:-}" ] || return 0
    safe_path "$SSH_KNOWN_HOSTS"
    [ -f "$SSH_KNOWN_HOSTS" ] && [ -r "$SSH_KNOWN_HOSTS" ] || die "SSH_KNOWN_HOSTS 文件不存在或不可读: $SSH_KNOWN_HOSTS"
    # No user/global config or alternate trust source; never add/update host keys.
    SSH_HOST_OPTIONS=(-F /dev/null -o "UserKnownHostsFile=$SSH_KNOWN_HOSTS" -o GlobalKnownHostsFile=/dev/null
        -o StrictHostKeyChecking=yes -o UpdateHostKeys=no -o VerifyHostKeyDNS=no)
}
ssh_with_password() {
    local pw="$1"; shift
    if command -v sshpass >/dev/null 2>&1; then
        SSHPASS="$pw" sshpass -e "$@"
    elif command -v python3 >/dev/null 2>&1 && [ -f "$ROOT/lib/ssh-pass.py" ]; then
        SSHPASS="$pw" python3 "$ROOT/lib/ssh-pass.py" "$@"
    else
        die '缺少命令: sshpass（且未找到 python3 / lib/ssh-pass.py）'
    fi
}
_node_password_value() {
    local var="${NODE_PASS_ENV:-}"
    if [ -n "$var" ] && [ -n "${!var:-}" ]; then
        printf '%s' "${!var}"
        return 0
    fi
    if [ -z "$var" ] && [ -n "${RISE_SSH_PASSWORD:-}" ]; then
        printf '%s' "$RISE_SSH_PASSWORD"
        return 0
    fi
    return 1
}
_sudo_stdin_remote_cmd() {
    local target_cmd="$1"
    printf 'bash -c '\''IFS= read -r _p || exit 1; if sudo -n true 2>/dev/null; then unset _p; exec sudo -n %s; fi; if printf "%%s\\n" "$_p" | sudo -S -p "" -v >/dev/null 2>&1; then unset _p; sudo -n %s; exit $?; fi; unset _p; printf "sudo: password authentication failed for %%s\\n" "$(id -un)" >&2; exit 1'\''' "$target_cmd" "$target_cmd"
}
node_run() {
    local script_file="$1" input remote sudo_pw=''; shift
    input="$(mktemp "$RUN_DIR/.input.XXXXXX")"
    local -a opts=( -T -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -p "$NODE_PORT" )
    if [ "$NODE_CONNECTION" = ssh ]; then
        ssh_host_options; opts+=("${SSH_HOST_OPTIONS[@]}")
        if [ "${SSH_AUTH_MODE:-bootstrap}" != password ] && [ "${BOOTSTRAP:-0}" != 1 ] && [ -n "${SSH_MUX_DIR:-}" ] && [ -d "${SSH_MUX_DIR}" ]; then
            opts+=(-o ControlMaster=auto -o "ControlPath=${SSH_MUX_DIR}/%C" -o ControlPersist=120)
        fi
    fi
    remote='bash -se'
    if [ "${RUN_AS_USER:-0}" != 1 ] && [ "$NODE_USER" != root ]; then
        if [ "$NODE_CONNECTION" = ssh ] && sudo_pw="$(_node_password_value)"; then
            remote="$(_sudo_stdin_remote_cmd 'bash -se')"
        else
            remote='sudo -n bash -se'
        fi
    fi
    {
        [ -z "$sudo_pw" ] || printf '%s\n' "$sudo_pw"
        printf 'set --'; printf ' %q' "$@"; printf '\n'
        cat "$script_file"
    } > "$input"
    local rc=0
    if [ "$NODE_CONNECTION" = local ]; then
        bash -se < "$input" || rc=$?
    elif [ "${SSH_AUTH_MODE:-bootstrap}" = password ] || { [ "${BOOTSTRAP:-0}" = 1 ] && [ -n "${NODE_PASS_ENV:-}" ] && [ -n "${!NODE_PASS_ENV:-}" ]; }; then
        [ -n "$NODE_PASS_ENV" ] && [ -n "${!NODE_PASS_ENV:-}" ] || die "缺少 $NODE_NAME 的 SSH 密码环境变量"
        ssh_with_password "${!NODE_PASS_ENV}" ssh -o PreferredAuthentications=password,keyboard-interactive -o PubkeyAuthentication=no "${opts[@]}" "$NODE_USER@$NODE_ADDRESS" "$remote" < "$input" || rc=$?
    else
        ssh "${opts[@]}" -o BatchMode=yes -o IdentitiesOnly=yes -i "$SSH_KEY" "$NODE_USER@$NODE_ADDRESS" "$remote" < "$input" || rc=$?
    fi
    rm -f "$input"
    return "$rc"
}
node_run_parallel() {
    local worker_fn="$1" lines_data="$2" max_jobs="${SSH_PARALLEL:-5}"
    [[ "$max_jobs" =~ ^[1-9][0-9]*$ ]] || max_jobs=5
    local pdir idx=0 total=0 rc=0 row pid
    local -a pids=()
    pdir="$(mktemp -d "${RUN_DIR:-/tmp}/.parallel.XXXXXX")"
    while IFS= read -r row; do
        [ -n "$row" ] || continue
        idx=$((idx + 1))
        total="$idx"
        (
            set +e
            parse_node "$row"
            "$worker_fn" > "$pdir/$idx.out" 2>&1
            printf '%s\n' "$?" > "$pdir/$idx.rc"
        ) &
        pids+=("$!")
        if [ "${#pids[@]}" -ge "$max_jobs" ]; then
            wait "${pids[0]}" 2>/dev/null || true
            pids=("${pids[@]:1}")
        fi
    done <<< "$lines_data"
    if [ "${#pids[@]}" -gt 0 ]; then
        for pid in "${pids[@]}"; do
            wait "$pid" 2>/dev/null || true
        done
    fi
    idx=1
    while [ "$idx" -le "$total" ]; do
        [ ! -f "$pdir/$idx.out" ] || cat "$pdir/$idx.out"
        if [ ! -f "$pdir/$idx.rc" ] || [ "$(cat "$pdir/$idx.rc")" -ne 0 ]; then
            rc=1
        fi
        idx=$((idx + 1))
    done
    rm -rf "$pdir"
    return "$rc"
}
node_upload() {
    local src="$1" dst="$2" quoted remote sudo_pw='' payload='' rc=0
    printf -v quoted '%q' "$dst"
    remote="umask 077; cat > $quoted"
    if [ "$NODE_CONNECTION" = local ]; then install -D -m 600 "$src" "$dst"; return; fi
    ssh_host_options
    local -a opts=(-T -o ConnectTimeout=10 -p "$NODE_PORT" "${SSH_HOST_OPTIONS[@]}")
    if [ "${SSH_AUTH_MODE:-bootstrap}" != password ] && [ -n "${SSH_MUX_DIR:-}" ] && [ -d "${SSH_MUX_DIR}" ]; then
        opts+=(-o ControlMaster=auto -o "ControlPath=${SSH_MUX_DIR}/%C" -o ControlPersist=120)
    fi
    if [ "$NODE_USER" != root ]; then
        printf -v quoted '%q' "$remote"
        if sudo_pw="$(_node_password_value)"; then
            remote="$(_sudo_stdin_remote_cmd "bash -c $quoted")"
            payload="$(mktemp "${RUN_DIR:-/tmp}/.upload.XXXXXX")"
            { printf '%s\n' "$sudo_pw"; cat "$src"; } > "$payload"
        else
            remote="sudo -n bash -c $quoted"
        fi
    fi
    local input_src="${payload:-$src}"
    if [ "${SSH_AUTH_MODE:-bootstrap}" = password ]; then
        [ -n "$NODE_PASS_ENV" ] && [ -n "${!NODE_PASS_ENV:-}" ] || { [ -z "$payload" ] || rm -f "$payload"; die "缺少 $NODE_NAME 的 SSH 密码环境变量"; }
        ssh_with_password "${!NODE_PASS_ENV}" ssh -o PreferredAuthentications=password,keyboard-interactive -o PubkeyAuthentication=no "${opts[@]}" "$NODE_USER@$NODE_ADDRESS" "$remote" < "$input_src" || rc=$?
    else
        ssh "${opts[@]}" -o BatchMode=yes -o IdentitiesOnly=yes -i "$SSH_KEY" "$NODE_USER@$NODE_ADDRESS" "$remote" < "$input_src" || rc=$?
    fi
    [ -z "$payload" ] || rm -f "$payload"
    return "$rc"
}
kk_ssh_preflight() {
    return 0
}
sha256_file() { if command -v sha256sum >/dev/null; then sha256sum "$1" | awk '{print $1}'; else shasum -a 256 "$1" | awk '{print $1}'; fi; }
file_mode() { if stat -L -c '%a' "$1" >/dev/null 2>&1; then stat -L -c '%a' "$1"; else stat -L -f '%Lp' "$1"; fi; }
check_work_disk() {
    safe_path "$1"; mkdir -p "$1"
    local rootdev workdev
    rootdev="$(findmnt -n -o MAJ:MIN -T /)"; workdev="$(findmnt -n -o MAJ:MIN -T "$1")"
    [ -n "$workdev" ] || die '无法识别工作目录所在分区'
    if [ "$rootdev" = "$workdev" ]; then
        local line allowed="$ALLOW_ROOT_WORKDIR" available
        while IFS= read -r line; do
            parse_node "$line"
            if [ "$NODE_CONNECTION" = local ] && [ "$NODE_DATA_MODE" = native ]; then allowed=true; fi
        done < <(node_lines)
        [ "$allowed" = true ] || log_warn "控制端工作目录位于根分区（ALLOW_ROOT_WORKDIR=${ALLOW_ROOT_WORKDIR:-false}）；建议独立数据盘，将继续检查根分区可用空间"
        available=$(df -Pk "$1" | awk 'NR==2{print $4}')
        [[ "$available" =~ ^[0-9]+$ ]] && [ "$available" -ge "$((MIN_ROOT_FREE_GIB*1024*1024))" ] || die '控制端根分区可用空间不足'
        log "控制端工作目录使用根分区：$1；至少保留 ${MIN_ROOT_FREE_GIB} GiB 可用空间"
    fi
}
check_external_endpoint() {
    [ "$ENDPOINT_TYPE" = external ] || return 0
    bash "$ROOT/node_scripts/endpoint.sh" "$ENDPOINT_ADDRESS" "$ENDPOINT_PORT"
    local line
    while IFS= read -r line; do
        parse_node "$line"
        node_run "$ROOT/node_scripts/endpoint.sh" "$ENDPOINT_ADDRESS" "$ENDPOINT_PORT"
    done < <(node_lines)
}
# RISE_LOG_LEVEL=debug 时在 source 阶段开启追踪；子脚本继承变量后自行生效。
log_is_debug && log_debug_apply_trace
render_template() {
    local line name token prefix suffix
    while IFS= read -r line || [ -n "$line" ]; do
        while [[ "$line" =~ \$\{([A-Z][A-Z0-9_]*)\} ]]; do
            name="${BASH_REMATCH[1]}"; token="${BASH_REMATCH[0]}"
            [ "${!name+x}" = x ] || die "模板变量未定义: $name"
            prefix="${line%%"$token"*}"; suffix="${line#*"$token"}"
            line="$prefix${!name}$suffix"
        done
        printf '%s\n' "$line"
    done < "$1"
}
