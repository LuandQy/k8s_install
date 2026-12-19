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
access_run() {
    local row failed=0 bootstrap name pub
    if [[ "$SSH_AUTH_MODE" = bootstrap || "$SSH_AUTH_MODE" = key ]] && access_has_ssh_nodes; then
        ssh_key_preflight || die '部署 SSH 密钥检查失败；尚未访问节点'
    fi
    _access_probe_one() {
        local b=0
        if [ "$SSH_AUTH_MODE" = password ] && [ "$NODE_CONNECTION" = ssh ]; then
            [ -n "$NODE_PASS_ENV" ] || { printf '%s\n' "$NODE_NAME 密码模式需要第13列的密码变量名" >&2; return 1; }
            [ -n "${!NODE_PASS_ENV:-}" ] || { printf '%s\n' "$NODE_NAME 密码认证模式缺少环境变量 $NODE_PASS_ENV" >&2; return 1; }
        fi
        if ! node_run "$ROOT/node_scripts/access-probe.sh" > "$RUN_DIR/$NODE_NAME.probe" 2> "$RUN_DIR/$NODE_NAME.access.log"; then
            if [ "$SSH_AUTH_MODE" != bootstrap ] || [ "$NODE_CONNECTION" != ssh ]; then return 1; fi
            if [ -z "$NODE_PASS_ENV" ]; then NODE_PASS_ENV=RISE_SSH_PASSWORD; fi
            if [ -z "${!NODE_PASS_ENV:-}" ]; then
                printf 'bootstrap 模式密钥免密未就绪且未提供密码环境变量 %s\n' "$NODE_PASS_ENV" >> "$RUN_DIR/$NODE_NAME.access.log"
                return 1
            fi
            if ! BOOTSTRAP=1 node_run "$ROOT/node_scripts/access-probe.sh" > "$RUN_DIR/$NODE_NAME.probe" 2>> "$RUN_DIR/$NODE_NAME.access.log"; then return 1; fi
            b=1
        fi
        printf '%s\n' "$b" > "$RUN_DIR/$NODE_NAME.bootstrap" || return 1
        jq -Rn --arg name "$NODE_NAME" --arg ip "$NODE_INTERNAL" --arg arch "$NODE_ARCH" \
            '[inputs]|{name:$name,ip:$ip,arch:$arch,machine_id:.[0],uuid:.[1],hostname:.[2]}' \
            < "$RUN_DIR/$NODE_NAME.probe" > "$RUN_DIR/$NODE_NAME.access.jsonl" || return 1
    }
    node_run_parallel _access_probe_one "$(node_lines)" || failed=1
    [ "$failed" = 0 ] || die '部分节点 SSH/sudo 接入失败；未分发公钥，查看各节点 access.log'
    : > "$RUN_DIR/access.jsonl" || die '无法创建接入记录'
    while IFS= read -r row; do
        parse_node "$row"
        cat "$RUN_DIR/$NODE_NAME.access.jsonl" >> "$RUN_DIR/access.jsonl" || die '无法保存节点身份记录'
    done < <(node_lines)
    jq -s . "$RUN_DIR/access.jsonl" > "$RUN_DIR/access.json" || die '无法汇总节点身份记录'
    jq -e 'length>0 and all(.[]; (.machine_id|length)>0 and (.hostname|length)>0) and
        (group_by(.machine_id)|all(.[];length==1)) and
        (map(select(.uuid!=""))|group_by(.uuid)|all(.[];length==1))' "$RUN_DIR/access.json" >/dev/null || die '节点身份为空或重复'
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
                printf '%s 公钥策略预检失败；尚未分发公钥，查看节点 key-policy.log\n' "$NODE_NAME" >&2
                return 1
            }
        }
        node_run_parallel _access_key_check_one "$(node_lines)" || die '公钥策略预检失败；尚未分发公钥，查看节点 key-policy.log'
        _access_key_push_one() {
            [ "$NODE_CONNECTION" = ssh ] || return 0
            local b
            b=$(cat "$RUN_DIR/$NODE_NAME.bootstrap")
            [ -n "$NODE_PASS_ENV" ] || NODE_PASS_ENV=RISE_SSH_PASSWORD
            BOOTSTRAP="$b" RUN_AS_USER=1 node_run "$ROOT/node_scripts/keys.sh" "$pub" >> "$RUN_DIR/$NODE_NAME.key-policy.log" 2>&1 || {
                printf '%s 公钥追加失败；保留已完成节点与 key-policy.log，不删除原授权\n' "$NODE_NAME" >&2
                return 1
            }
            node_run "$ROOT/node_scripts/access-probe.sh" > "$RUN_DIR/$NODE_NAME.after" 2>> "$RUN_DIR/$NODE_NAME.key-policy.log" || {
                printf '%s 公钥接入复验失败；保留原授权和 key-policy.log\n' "$NODE_NAME" >&2
                return 1
            }
            cmp -s "$RUN_DIR/$NODE_NAME.probe" "$RUN_DIR/$NODE_NAME.after" || {
                printf '%s 密钥接入后的身份发生变化\n' "$NODE_NAME" >&2
                return 1
            }
        }
        node_run_parallel _access_key_push_one "$(node_lines)" || die '节点公钥分发或复验失败；查看节点 key-policy.log'
    fi
}
