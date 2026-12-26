#!/usr/bin/env bash
# All connections are proven before any public key is distributed.
ssh_key_preflight() {
    need python3
    SSH_PUBLIC_KEY=$(python3 "$ROOT/lib/ssh-key-policy.py" "$SSH_AUTH_MODE" "$SSH_KEY") ||
        die '部署 SSH 密钥检查失败；原文件保留，请核对路径、权限、公私钥配对和加密状态'
}
access_has_ssh_nodes() {
    local row
    while IFS= read -r row; do
        parse_node "$row"
        [ "$NODE_CONNECTION" != ssh ] || return 0
    done < <(node_lines)
    return 1
}
access_validate_identity() {
    local file="$1" issues line
    issues=$(jq -r '
        if length == 0 then
            "未采集到任何节点身份记录"
        else
            [
                (.[] | select((.machine_id // "") | length == 0)
                    | "节点 \(.name)(\(.ip)) machine_id 为空（/etc/machine-id 缺失或为空）"),
                (.[] | select((.hostname // "") | length == 0)
                    | "节点 \(.name)(\(.ip)) hostname 为空"),
                (group_by(.machine_id)[] | select(length > 1 and ((.[0].machine_id // "") | length > 0))
                    | "machine_id 重复（\(.[0].machine_id)）：\([.[] | "\(.name)(\(.ip))"] | join("、"))"),
                (map(select((.uuid // "") != "")) | group_by(.uuid)[] | select(length > 1)
                    | "product_uuid 重复（\(.[0].uuid)）：\([.[] | "\(.name)(\(.ip))"] | join("、"))")
            ] | .[]
        end
    ' "$file") || die '节点身份记录校验失败'
    if [ -n "$issues" ]; then
        printf '[ERROR] 检测到节点身份异常（多见于同模板克隆虚机）：\n' >&2
        while IFS= read -r line; do
            [ -n "$line" ] && printf '  - %s\n' "$line" >&2
        done <<< "$issues"
        printf '[HINT] 修复方法：在冲突节点执行 sudo rm -f /etc/machine-id /var/lib/dbus/machine-id && sudo systemd-machine-id-setup 重建 machine-id；若 product_uuid 重复请在虚拟化平台重新生成唯一 BIOS UUID 后重试。\n' >&2
        die "节点身份为空或重复（$(printf '%s' "$issues" | paste -sd '；' -)）"
    fi
}
_access_emit_node_error() {
    local label="$1" log_file="$2" snippet=''
    if [ -s "$log_file" ]; then
        snippet=$(tail -n 6 "$log_file" | sed '/^[[:space:]]*$/d' | tr '\n' ' ' | sed 's/[[:space:]]\+/ /g; s/^ //; s/ $//')
    fi
    printf '[ERROR] 节点 %s(%s) %s：%s（详细日志：%s）\n' \
        "$NODE_NAME" "$NODE_ADDRESS" "$label" "${snippet:-无详细输出，请检查网络、SSH 认证与 sudo 权限}" "$log_file" >&2
}
access_run() {
    local row failed=0 bootstrap name pub
    if [[ "$SSH_AUTH_MODE" = bootstrap || "$SSH_AUTH_MODE" = key ]] && access_has_ssh_nodes; then
        ssh_key_preflight || die '部署 SSH 密钥检查失败；尚未访问节点'
    fi
    _access_probe_one() {
        local b=0
        if [ "$SSH_AUTH_MODE" = password ] && [ "$NODE_CONNECTION" = ssh ]; then
            [ -n "$NODE_PASS_ENV" ] || { printf '[ERROR] 节点 %s(%s) 密码模式需要第13列的密码变量名\n' "$NODE_NAME" "$NODE_ADDRESS" >&2; return 1; }
            [ -n "${!NODE_PASS_ENV:-}" ] || { printf '[ERROR] 节点 %s(%s) 密码认证模式缺少环境变量 %s\n' "$NODE_NAME" "$NODE_ADDRESS" "$NODE_PASS_ENV" >&2; return 1; }
        fi
        if ! node_run "$ROOT/node_scripts/access-probe.sh" > "$RUN_DIR/$NODE_NAME.probe" 2> "$RUN_DIR/$NODE_NAME.access.log"; then
            if [ "$SSH_AUTH_MODE" != bootstrap ] || [ "$NODE_CONNECTION" != ssh ]; then
                _access_emit_node_error 'SSH/sudo 接入失败' "$RUN_DIR/$NODE_NAME.access.log"
                return 1
            fi
            if [ -z "$NODE_PASS_ENV" ]; then NODE_PASS_ENV=RISE_SSH_PASSWORD; fi
            if [ -z "${!NODE_PASS_ENV:-}" ]; then
                printf 'bootstrap 模式密钥免密未就绪且未提供密码环境变量 %s\n' "$NODE_PASS_ENV" >> "$RUN_DIR/$NODE_NAME.access.log"
                _access_emit_node_error '免密未就绪且未提供初始密码' "$RUN_DIR/$NODE_NAME.access.log"
                return 1
            fi
            if ! BOOTSTRAP=1 node_run "$ROOT/node_scripts/access-probe.sh" > "$RUN_DIR/$NODE_NAME.probe" 2>> "$RUN_DIR/$NODE_NAME.access.log"; then
                _access_emit_node_error 'SSH/sudo 密码接入失败' "$RUN_DIR/$NODE_NAME.access.log"
                return 1
            fi
            b=1
        fi
        printf '%s\n' "$b" > "$RUN_DIR/$NODE_NAME.bootstrap" || return 1
        jq -Rn --arg name "$NODE_NAME" --arg ip "$NODE_INTERNAL" --arg arch "$NODE_ARCH" \
            '[inputs]|{name:$name,ip:$ip,arch:$arch,machine_id:.[0],uuid:.[1],hostname:.[2]}' \
            < "$RUN_DIR/$NODE_NAME.probe" > "$RUN_DIR/$NODE_NAME.access.jsonl" || return 1
    }
    node_run_parallel _access_probe_one "$(node_lines)" || failed=1
    [ "$failed" = 0 ] || die '部分节点 SSH/sudo 接入失败；未分发公钥，查看上方节点报错或对应 access.log'
    : > "$RUN_DIR/access.jsonl" || die '无法创建接入记录'
    while IFS= read -r row; do
        parse_node "$row"
        cat "$RUN_DIR/$NODE_NAME.access.jsonl" >> "$RUN_DIR/access.jsonl" || die '无法保存节点身份记录'
    done < <(node_lines)
    jq -s . "$RUN_DIR/access.jsonl" > "$RUN_DIR/access.json" || die '无法汇总节点身份记录'
    access_validate_identity "$RUN_DIR/access.json"
    if [ -f "${WF_DIR:-$RUN_DIR}/access-identity.json" ]; then
        [ "$(sha256_file "$WF_DIR/access-identity.json")" = "$(cat "$WF_DIR/access-identity.sha256")" ] || die '原接入身份记录已改变'
        component_compare_prepared_identity "$WF_DIR/access-identity.json" "$RUN_DIR/access.json" || die '节点接入身份与原基线不符'
    fi
    if [ "$SSH_AUTH_MODE" = bootstrap ] && access_has_ssh_nodes; then
        pub="$SSH_PUBLIC_KEY"
        _access_key_check_one() {
            [ "$NODE_CONNECTION" = ssh ] || return 0
            local b
            b=$(cat "$RUN_DIR/$NODE_NAME.bootstrap")
            [ -n "$NODE_PASS_ENV" ] || NODE_PASS_ENV=RISE_SSH_PASSWORD
            BOOTSTRAP="$b" RUN_AS_USER=1 node_run "$ROOT/node_scripts/keys.sh" --check "$pub" > "$RUN_DIR/$NODE_NAME.key-policy.log" 2>&1 || {
                _access_emit_node_error '公钥策略预检失败（尚未分发公钥）' "$RUN_DIR/$NODE_NAME.key-policy.log"
                return 1
            }
        }
        node_run_parallel _access_key_check_one "$(node_lines)" || die '公钥策略预检失败；尚未分发公钥，查看上方节点报错或对应 key-policy.log'
        _access_key_push_one() {
            [ "$NODE_CONNECTION" = ssh ] || return 0
            local b
            b=$(cat "$RUN_DIR/$NODE_NAME.bootstrap")
            [ -n "$NODE_PASS_ENV" ] || NODE_PASS_ENV=RISE_SSH_PASSWORD
            BOOTSTRAP="$b" RUN_AS_USER=1 node_run "$ROOT/node_scripts/keys.sh" "$pub" >> "$RUN_DIR/$NODE_NAME.key-policy.log" 2>&1 || {
                _access_emit_node_error '公钥追加失败（已保留原授权）' "$RUN_DIR/$NODE_NAME.key-policy.log"
                return 1
            }
            node_run "$ROOT/node_scripts/access-probe.sh" > "$RUN_DIR/$NODE_NAME.after" 2>> "$RUN_DIR/$NODE_NAME.key-policy.log" || {
                _access_emit_node_error '公钥免密复验失败（已保留原授权）' "$RUN_DIR/$NODE_NAME.key-policy.log"
                return 1
            }
            cmp -s "$RUN_DIR/$NODE_NAME.probe" "$RUN_DIR/$NODE_NAME.after" || {
                printf '[ERROR] 节点 %s(%s) 密钥接入后的身份发生变化（详细日志：%s）\n' "$NODE_NAME" "$NODE_ADDRESS" "$RUN_DIR/$NODE_NAME.key-policy.log" >&2
                return 1
            }
        }
        node_run_parallel _access_key_push_one "$(node_lines)" || die '节点公钥分发或复验失败；查看上方节点报错或对应 key-policy.log'
    fi
    if [[ "$SSH_AUTH_MODE" = bootstrap || "$SSH_AUTH_MODE" = key ]] && [ -n "${SSH_KEY:-}" ] && [ -f "$SSH_KEY" ] && access_has_ssh_nodes; then
        _access_sync_ssh_config
    fi
}
_access_sync_ssh_config() {
    local ssh_dir="${HOME:-/root}/.ssh" cfg_file tmp_cfg marker_begin marker_end row
    marker_begin="# BEGIN rise-managed:${CLUSTER_NAME}"
    marker_end="# END rise-managed:${CLUSTER_NAME}"
    mkdir -p "$ssh_dir" && chmod 700 "$ssh_dir"
    cfg_file="$ssh_dir/config"
    tmp_cfg="$(mktemp "$ssh_dir/.config.rise.XXXXXX")"
    if [ -f "$cfg_file" ]; then
        awk -v b="$marker_begin" -v e="$marker_end" '
            $0 == b { skip=1; next }
            $0 == e { skip=0; next }
            !skip { print }
        ' "$cfg_file" > "$tmp_cfg"
    fi
    {
        [ ! -s "$tmp_cfg" ] || printf '\n'
        printf '%s\n' "$marker_begin"
        while IFS= read -r row; do
            [ -n "$row" ] || continue
            parse_node "$row"
            [ "$NODE_CONNECTION" = ssh ] || continue
            printf 'Host %s\n' "$NODE_ADDRESS"
            printf '    User %s\n' "$NODE_USER"
            [ "${NODE_PORT:-22}" = 22 ] || printf '    Port %s\n' "$NODE_PORT"
            printf '    IdentityFile %s\n' "$SSH_KEY"
            printf '    IdentitiesOnly yes\n'
        done < <(node_lines)
        printf '%s\n' "$marker_end"
    } >> "$tmp_cfg"
    chmod 600 "$tmp_cfg"
    mv -f "$tmp_cfg" "$cfg_file"
}
