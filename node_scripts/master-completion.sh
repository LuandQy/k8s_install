#!/usr/bin/env bash
# Configure static bash completion scripts on control-plane nodes idempotently.
set -euo pipefail
umask 022

target_user="${1:-root}"
dest_root="${COMPLETION_DEST_ROOT:-}"
dest_root="${dest_root%/}"

if [ -z "$dest_root" ]; then
    test "$(id -u)" = 0
    # RHEL/Kylin sudo secure_path often omits /usr/local/bin where helm/kubectl/nerdctl/crictl live.
    export PATH="/usr/local/bin:/usr/local/sbin:$PATH"
fi

comp_dir="${dest_root}/etc/kubekey/rise/completions"
profile_dir="${dest_root}/etc/profile.d"
profile_file="${profile_dir}/rise-k8s-completion.sh"

mkdir -p "$comp_dir" "$profile_dir"
test ! -L "$comp_dir"
test ! -L "$profile_dir"
test ! -L "$profile_file"

configured=()
skipped=()
tmp_gen=''
tmp_prof=''
tmp_rc=''
cleanup_tmp_files() {
    local f
    for f in "${tmp_gen:-}" "${tmp_prof:-}" "${tmp_rc:-}"; do
        [ -z "$f" ] || rm -f -- "$f"
    done
}
trap cleanup_tmp_files EXIT

for cmd in helm kubectl nerdctl crictl; do
    out_file="${comp_dir}/${cmd}.bash"
    test ! -L "$out_file"
    if command -v "$cmd" >/dev/null 2>&1; then
        tmp_gen=$(mktemp "${out_file}.XXXXXX")
        if "$cmd" completion bash > "$tmp_gen" 2>/dev/null && [ -s "$tmp_gen" ]; then
            chmod 0644 "$tmp_gen"
            mv "$tmp_gen" "$out_file"
            tmp_gen=''
            configured+=("$cmd")
        else
            rm -f "$tmp_gen"
            tmp_gen=''
            skipped+=("$cmd")
            printf '[WARN] %s completion bash 生成失败，已跳过\n' "$cmd" >&2
        fi
    else
        skipped+=("$cmd")
    fi
done

tmp_prof=$(mktemp "${profile_file}.XXXXXX")
cat <<'EOF' > "$tmp_prof"
# Managed by kubekey-shell: Kubernetes & container CLI bash completions.
[ -n "${BASH_VERSION:-}" ] || return 0
case "$-" in
    *i*) ;;
    *) return 0 ;;
esac
! shopt -oq posix || return 0
[ -z "${_RISE_K8S_COMPLETION_LOADED:-}" ] || return 0
_RISE_K8S_COMPLETION_LOADED=1

if ! declare -F _init_completion >/dev/null 2>&1; then
    if [ -r /usr/share/bash-completion/bash_completion ]; then
        . /usr/share/bash-completion/bash_completion
    elif [ -r /etc/bash_completion ]; then
        . /etc/bash_completion
    fi
fi

for _rise_comp in "${RISE_COMPLETION_DIR:-/etc/kubekey/rise/completions}"/*.bash; do
    if [ -r "$_rise_comp" ]; then
        . "$_rise_comp"
    fi
done
unset _rise_comp
EOF
chmod 0644 "$tmp_prof"
mv "$tmp_prof" "$profile_file"
tmp_prof=''

update_bashrc() {
    local rc_path="$1" owner_user="${2:-root}" rc_dir mode=''
    rc_dir=$(dirname "$rc_path")
    mkdir -p "$rc_dir"
    test ! -L "$rc_dir"
    test ! -L "$rc_path"
    tmp_rc=$(mktemp "${rc_path}.rise.XXXXXX")
    if [ -f "$rc_path" ]; then
        mode=$(stat -c '%a' "$rc_path" 2>/dev/null || stat -f '%Lp' "$rc_path" 2>/dev/null || printf '0644')
        awk '
            /^# >>> rise-k8s-completion >>>$/ { skip=1; next }
            /^# <<< rise-k8s-completion <<<$/ { skip=0; next }
            !skip { print }
        ' "$rc_path" > "$tmp_rc"
    else
        : > "$tmp_rc"
        mode=0644
    fi
    cat <<'EOF' >> "$tmp_rc"
# >>> rise-k8s-completion >>>
if [ -r "${RISE_PROFILE_COMPLETION:-/etc/profile.d/rise-k8s-completion.sh}" ]; then
    . "${RISE_PROFILE_COMPLETION:-/etc/profile.d/rise-k8s-completion.sh}"
fi
# <<< rise-k8s-completion <<<
EOF
    chmod "${mode:-0644}" "$tmp_rc"
    if [ -z "$dest_root" ] && [ "$owner_user" != root ]; then
        chown "$owner_user:" "$tmp_rc" 2>/dev/null || chown "$owner_user" "$tmp_rc" 2>/dev/null || true
    fi
    mv "$tmp_rc" "$rc_path"
    tmp_rc=''
}

update_bashrc "${dest_root}/root/.bashrc" root
if [ "$target_user" != root ] && [[ "$target_user" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
    user_home=''
    if [ -n "$dest_root" ]; then
        [ -d "${dest_root}/home/${target_user}" ] && user_home="${dest_root}/home/${target_user}"
    else
        user_home=$(getent passwd "$target_user" 2>/dev/null | cut -d: -f6 || true)
        [ -n "$user_home" ] || [ ! -d "/home/${target_user}" ] || user_home="/home/${target_user}"
    fi
    if [ -n "$user_home" ] && [ "$user_home" != /root ] && [ -d "$user_home" ] && [ ! -L "$user_home" ]; then
        update_bashrc "${user_home}/.bashrc" "$target_user"
    fi
fi

if [ -r "${dest_root}/usr/share/bash-completion/bash_completion" ] || [ -r "${dest_root}/etc/bash_completion" ]; then
    printf 'bash_completion=installed\n'
else
    printf 'bash_completion=missing_builtin_fallback\n'
    printf '[WARN] 未检测到 bash-completion（/usr/share/bash-completion/bash_completion）；helm/kubectl/nerdctl 将使用内置基础补全，部分含 =/: 参数建议补充 bash-completion 包\n' >&2
fi
if [ "${#configured[@]}" -gt 0 ]; then
    printf 'configured_tools=%s\n' "$(IFS=,; printf '%s' "${configured[*]}")"
else
    printf 'configured_tools=none\n'
fi
if [ "${#skipped[@]}" -gt 0 ]; then
    printf 'skipped_tools=%s\n' "$(IFS=,; printf '%s' "${skipped[*]}")"
else
    printf 'skipped_tools=none\n'
fi
