#!/usr/bin/env bash
# Public staged installation. Never source this file to perform actions.
. "$ROOT/lib/access.sh"
. "$ROOT/lib/services.sh"
. "$ROOT/lib/node-images.sh"
. "$ROOT/lib/cluster-verify.sh"
. "$ROOT/lib/ledger.sh"
. "$ROOT/lib/images.sh"
workflow_fingerprint() {
    { sha256_file "$ENV_FILE"
      if [ -n "${SSH_KNOWN_HOSTS:-}" ]; then printf 'SSH_KNOWN_HOSTS=%s\n' "$SSH_KNOWN_HOSTS"; fi
    } | resume_stdin_digest
}
workflow_steps() {
    case "$1" in
        all|install|resume)
            [ "$1" = install ] || printf '%s\n' access prepare deps services-init
            printf '%s\n' services-verify
            if [ "$COMPONENTS" != k8s ]; then
                printf '%s\n' harbor-install
                if [ "$IMPORT_IMAGES" = true ]; then printf '%s\n' harbor-projects images-import images-verify; fi
            elif [ "${REGISTRY_MODE:-harbor}" = external-registry ] && [ "${REGISTRY_UPLOAD:-true}" = true ]; then
                printf '%s\n' images-import images-verify
            else printf '%s\n' images-verify; fi
            [ "$COMPONENTS" = harbor ] || printf '%s\n' k8s-install node-images-verify cluster-verify
            printf '%s\n' ledger
            return 0;;
        init) printf 'prepare\n';;
        prepare)
            if [ "${DELIVERY_GRANULAR_STEP:-false}" = true ]; then
                printf 'prepare\n'
            elif [ ! -f "$WF_DIR/access.json" ] || [ "$(workflow_status access)" != succeeded ]; then
                printf '%s\n' access prepare deps services-init services-verify
            else
                printf '%s\n' prepare deps services-init services-verify
            fi;;
        harbor)
            printf '%s\n' harbor-install
            if [ "$IMPORT_IMAGES" = true ]; then printf '%s\n' harbor-projects images-import images-verify; fi
            ;;
        k8s)
            printf '%s\n' k8s-install node-images-verify cluster-verify ledger;;
        *) printf '%s\n' "$1";;
    esac
}
workflow_status() {
    [ -f "$WF_DIR/$1.json" ] || { printf pending; return; }
    local status file expected
    if [ "${FORCE_RESUME:-false}" = true ]; then
        status=$(jq -er '.status' "$WF_DIR/$1.json") || die '阶段记录无效'
    else
        status=$(jq -er --arg fp "$WF_FINGERPRINT" 'select(.fingerprint==$fp) | .status' "$WF_DIR/$1.json") || die '阶段记录无效'
    fi
    if [ "$status" = succeeded ]; then
        file=$(jq -r '.evidence.path // empty' "$WF_DIR/$1.json")
        expected=$(jq -r '.evidence.sha256 // empty' "$WF_DIR/$1.json")
        [ -z "$file" ] || { [ -f "$file" ] && [ "$(sha256_file "$file")" = "$expected" ]; } || die "阶段 $1 验收证据已变化"
    fi
    printf '%s' "$status"
}
workflow_require() {
    local step
    for step in "$@"; do
        [ "$(workflow_status "$step")" = succeeded ] || die "请先完成阶段 ${step}；不会隐式执行前置步骤"
    done
}
workflow_write() {
    local tmp evidence=null file='' run_dir="${RUN_DIR:-}" fp="${WF_FINGERPRINT:-}"
    if [ -n "$run_dir" ]; then
        case "$1" in
            access) file="$run_dir/access.json";;
            prepare) file="$run_dir/preparation-evidence.json";;
            services-init|services-verify) file="$run_dir/services-evidence.json";;
            images-verify) file="$run_dir/images-evidence.json";;
            node-images-verify) file="$run_dir/node-images-evidence.json";;
            cluster-verify) file="$run_dir/cluster-verify-evidence.json";;
        esac
    fi
    if [ "$2" = succeeded ] && [ -n "$file" ]; then
        [ -s "$file" ] || die "阶段 $1 缺少验收证据"
        evidence=$(jq -n --arg path "$file" --arg sha "$(sha256_file "$file")" '{path:$path,sha256:$sha}')
    fi
    tmp=$(mktemp "$WF_DIR/.stage.XXXXXX")
    jq -n --arg stage "$1" --arg status "$2" --arg run "$run_dir" --arg fingerprint "$fp" \
        --arg time "$(date -u +%FT%TZ)" --argjson evidence "$evidence" \
        '{schema:2,stage:$stage,status:$status,run:$run,fingerprint:$fingerprint,updated_at:$time,evidence:$evidence}' > "$tmp"
    mv "$tmp" "$WF_DIR/$1.json"
    state_store_sync stage-set --state-dir "$STATE_DIR" --stage "$1" --status "$2" --run-dir "$run_dir" --fingerprint "$fp"
}
workflow_cleanup_session() {
    if [ -n "${SSH_MUX_DIR:-}" ] && [ -d "${SSH_MUX_DIR}" ]; then
        rm -rf "${SSH_MUX_DIR}" 2>/dev/null || true
    fi
    if [ -n "${RISE_LEASE_DIR:-}" ] && [ -d "${RISE_LEASE_DIR}" ]; then
        rm -rf "${RISE_LEASE_DIR}" 2>/dev/null || true
    fi
    if [ -n "${RISE_PRELOAD_CLEANUP_DIR:-}" ] && [ -d "${RISE_PRELOAD_CLEANUP_DIR}" ]; then
        rm -f "${RISE_PRELOAD_CLEANUP_DIR}"/oci-preload-*.tar 2>/dev/null || true
    fi
}
workflow_exit() {
    local rc=$? fin_state=failed
    trap - EXIT
    if [ -n "${WF_ACTIVE:-}" ]; then workflow_write "$WF_ACTIVE" failed; fi
    if [ "$rc" -eq 130 ]; then fin_state=stopped; fi
    if [ "${RISE_CLI_STATE_OWNER_PID:-}" = "$$" ]; then
        state_store_sync op-finish --state-dir "$STATE_DIR" --state "$fin_state" --stage "${WF_REQUESTED:-all}" --cluster "${CLUSTER_NAME:-}" --job-id "cli-$$" --config-sha "${WF_FINGERPRINT:-}"
    fi
    workflow_cleanup_session
    exit "$rc"
}
workflow_stop_checkpoint() {
    # The local Web executor supplies its own private marker. Check only at
    # stage boundaries: stopping never kills a node command or rolls it back.
    if [ -n "${DELIVERY_STOP_FILE:-}" ] && { [ -e "$DELIVERY_STOP_FILE" ] || [ -L "$DELIVERY_STOP_FILE" ]; }; then
        log '已按请求在阶段边界停止；已完成阶段和现场保留。核对后由管理员通过原 CLI 处理。' >&2
        exit 130
    fi
}
workflow_load_effective() {
    local file="$WF_DIR/effective.env"
    [ -f "$file" ] && [ "$(sha256_file "$file")" = "$(cat "$WF_DIR/effective.sha256")" ] || die '准备快照丢失或已修改'
    # Scope belongs to the current action, not the preparation snapshot.
    local scope="$COMPONENTS" import="$IMPORT_IMAGES"
    load_env "$file"
    COMPONENTS="$scope"; IMPORT_IMAGES="$import"; validate_env
}
workflow_verify_identity() {
    local id_sha
    id_sha="$(sha256_file "$WF_DIR/identity.json")"
    [ "$id_sha" = "$(cat "$WF_DIR/identity.sha256")" ] || die '准备阶段身份摘要不符'
    if [ -n "${RISE_LEASE_DIR:-}" ] && [ -f "$RISE_LEASE_DIR/identity.ok" ] && [ "$(cat "$RISE_LEASE_DIR/identity.ok" 2>/dev/null || true)" = "$id_sha" ]; then
        return 0
    fi
    CLI_COMPONENTS="$COMPONENTS" RUN_DIR="$RUN_DIR/identity-check" bash "$ROOT/check.sh" --env "$WF_DIR/effective.env" --collect-only
    component_compare_prepared_identity "$WF_DIR/identity.json" "$RUN_DIR/identity-check/summary.json"
    if [ -n "${RISE_LEASE_DIR:-}" ] && [ -d "$RISE_LEASE_DIR" ]; then
        printf '%s\n' "$id_sha" > "$RISE_LEASE_DIR/identity.ok"
    fi
}
workflow_registry_settings() {
    # Render all future workload platforms, even during Harbor-only phases.
    local saved_arches=("${ARCHES[@]}") row
    ARCHES=()
    while IFS= read -r row; do parse_node "$row"; ARCHES+=("$NODE_ARCH"); done < <(node_lines)
    IMAGE_IMPORT_ONLY=true LIVE_RENDER=true render_configs
    selected_target_images > "$RUN_DIR/selected-images.json"
    local verify_timeout=0
    [ "${REGISTRY_MODE:-harbor}" != ha-harbor ] || verify_timeout=600
    jq --argjson arches "$(json_array "${ARCHES[@]}" | jq -c unique)" \
       --argjson verify_timeout "$verify_timeout" \
       --arg report "$RUN_DIR/images-evidence.json" \
       '. + {arches:$arches,verify_timeout:$verify_timeout,evidence_file:$report}' \
       "$RUN_DIR/harbor-settings.json" > "$RUN_DIR/settings.tmp"
    mv "$RUN_DIR/settings.tmp" "$RUN_DIR/harbor-settings.json"
    ARCHES=("${saved_arches[@]}")
}
workflow_registry_check() {
    local label="仓库检查 ($1)"
    case "$1" in
        projects) label='创建 Harbor 镜像项目' ;;
        --projects-check) label='校验 Harbor 项目就绪' ;;
        --health) label='校验镜像仓库连通与健康状态' ;;
        --preflight) label='校验仓库镜像清单与架构' ;;
    esac
    progress_run "$label" "$RUN_DIR/harbor-${1#--}.log" bash "$ROOT/lib/harbor.sh" "$RUN_DIR/harbor-settings.json" "$1"
}
workflow_install() {
    local scope="$1" declared_scope="${2:-}" receipt action=install
    [ -n "$declared_scope" ] || declared_scope="$scope"
    receipt="$STATE_DIR.deployment"; [ "$scope" != harbor ] || receipt="$STATE_DIR.harbor.deployment"
    if [ -e "$receipt/status" ]; then
        [ "$(cat "$receipt/status")" != complete ] || die '已有完成的安装回执；请核对阶段状态，不重装已完成组件'
        action=resume
    fi
    # The private installer retains identity/PKI/receipt checks. No deps/init here.
    [ -f "$WF_DIR/identity.json" ] && [ "$(sha256_file "$WF_DIR/identity.json")" = "$(cat "$WF_DIR/identity.sha256")" ] || die '准备阶段节点身份记录丢失或已修改'
    PREPARED_IDENTITY_FILE="$WF_DIR/identity.json" DELIVERY_STEP=true STATE_DIR="$STATE_DIR" DECLARED_COMPONENTS="$declared_scope" CLI_COMPONENTS="$scope" CLI_IMPORT_IMAGES=false RUN_DIR="$RUN_DIR/install" \
        bash "$ROOT/deploy.sh" "$action" --env "$WF_DIR/effective.env" -y
}
workflow_invalidate_images() {
    workflow_write images-verify pending
    workflow_write node-images-verify pending
    workflow_write cluster-verify pending
    local directory="$STATE_DIR.harbor" tmp
    [ -d "$directory" ] || return 0
    component_verify_harbor_state
    tmp=$(mktemp "$directory/.images.XXXXXX")
    jq '.images_ready=false' "$directory/identity.json" > "$tmp"
    mv "$tmp" "$directory/identity.json"; state_checksums "$directory"
}
workflow_record_images() {
    local directory="$STATE_DIR.harbor" tmp
    [ -d "$directory" ] || return 0
    component_verify_harbor_state
    [ -s "$RUN_DIR/images-evidence.json" ] || die '镜像验收证据缺失'
    tmp=$(mktemp "$directory/.images.XXXXXX")
    jq --arg file "$RUN_DIR/images-evidence.json" --arg sha "$(sha256_file "$RUN_DIR/images-evidence.json")" \
        --arg version "$KUBE_VERSION" '. + {images_ready:true,images_evidence:$file,images_evidence_sha256:$sha,images_version:$version}' \
        "$directory/identity.json" > "$tmp"
    mv "$tmp" "$directory/identity.json"; state_checksums "$directory"
}
workflow_refresh_preparation_evidence() {
    local reports_dir="$1" out_dir="$2" row dir
    [ -d "$reports_dir" ] || return 0
    : > "$out_dir/snapshots.jsonl"
    while IFS= read -r row; do
        parse_node "$row"; dir="$reports_dir/$NODE_NAME"
        [ -f "$dir/BLOCKS.json" ] && [ -f "$dir/MOUNTS.json" ] || continue
        sed -n -E 's/^RISE_(OS|OS_VERSION|KERNEL|CPU_CORES|MEM_KB)=(.*)$/\1=\2/p' "$dir/identity.log" | \
            jq -Rn '[inputs|split("=")|{key:.[0],value:.[1]}]|from_entries' > "$out_dir/system.json"
        jq -n --arg name "$NODE_NAME" --slurpfile blocks "$dir/BLOCKS.json" --slurpfile mounts "$dir/MOUNTS.json" \
            --slurpfile system "$out_dir/system.json" '{key:$name,value:{blocks:$blocks[0],mounts:$mounts[0],system:$system[0]}}' >> "$out_dir/snapshots.jsonl"
    done < <(node_lines)
    [ -s "$out_dir/snapshots.jsonl" ] || return 0
    jq -s from_entries "$out_dir/snapshots.jsonl" > "$out_dir/snapshots.json"
    node_lines | jq -Rn --slurpfile identity "$WF_DIR/identity.json" --slurpfile snapshots "$out_dir/snapshots.json" \
        '{identity:$identity[0],snapshots:$snapshots[0],storage:[inputs|split("|")|{node:.[0],mode:.[10],path:.[9],device:.[11]}]}' > "$out_dir/preparation-evidence.json"
}
workflow_preparation_evidence() {
    workflow_refresh_preparation_evidence "$RUN_DIR/init/precheck/reports" "$RUN_DIR"
}
workflow_write_hosts() {
    local row block='' harbor=''
    while IFS= read -r row; do
        parse_node "$row"
        block+="$NODE_INTERNAL $NODE_NAME"$'\n'
    done < <(node_lines)
    if [ "$COMPONENTS" != k8s ] && [ "${REGISTRY_MODE:-harbor}" != external-registry ]; then
        harbor=$(component_registry_address) || die '无法确定 Harbor 地址，不能写入 /etc/hosts'
        block+="$harbor $HARBOR_DOMAIN"$'\n'
    elif [ "${REGISTRY_MODE:-harbor}" = external-registry ] && [ -n "${HARBOR_ADDRESS:-}" ] && [ "${REGISTRY_HOST_IS_IP:-false}" != true ]; then
        block+="$HARBOR_ADDRESS $HARBOR_DOMAIN"$'\n'
    fi
    [ -n "$block" ] || die '集群 hosts 内容为空'
    printf '%s' "$block" > "$RUN_DIR/hosts-block.txt"
    chmod 600 "$RUN_DIR/hosts-block.txt"
    kk_ops_write_inventory "$RUN_DIR/hosts-inventory.yaml" "$(node_lines)"
    kk_ops_run '写入集群 /etc/hosts' rise_prepare.yaml "$RUN_DIR/hosts.log" \
        "$RUN_DIR/hosts-inventory.yaml" "$RUN_DIR/config.yaml" \
        --set rise.run_hosts=true \
        --set "rise.hosts_block_file=$RUN_DIR/hosts-block.txt" ||
        die '节点 /etc/hosts 并发写入失败；请核对已有冲突映射'
}
workflow_can_parallel_dag() {
    local requested="$1"
    [ "${RISE_PARALLEL_DAG:-true}" = true ] || return 1
    case "$requested" in all|install|resume) ;; *) return 1;; esac
    [ "${COMPONENTS:-all}" = all ] && [ "${IMPORT_IMAGES:-true}" = true ] || return 1
    [ "${REGISTRY_MODE:-harbor}" != external-registry ] || return 1
    [ "${SSH_AUTH_MODE:-bootstrap}" != password ] || return 1
    [ "$(workflow_status harbor-install)" != succeeded ] &&
    [ "$(workflow_status harbor-projects)" != succeeded ] &&
    [ "$(workflow_status images-import)" != succeeded ] &&
    [ "$(workflow_status k8s-install)" != succeeded ] || return 1
    local row
    while IFS= read -r row; do
        parse_node "$row"
        if has_role registry && { has_role control_plane || has_role worker || has_role etcd; }; then
            return 1
        fi
    done < <(node_lines)
}
workflow_run_parallel_dag() {
    local base="$1" pdir="$1/parallel" preload_dir="$1/parallel/preload"
    local orig_work orig_run orig_scope orig_import orig_reuse orig_receipt
    local -a saved_arches=()
    workflow_require prepare deps services-init services-verify
    workflow_load_effective
    COMPONENTS=$(cat "$WF_DIR/prepare-scope"); validate_env
    workflow_verify_identity
    if [ -z "${RISE_LEASE_DIR:-}" ] || [ ! -f "$RISE_LEASE_DIR/services.ok" ]; then
        RUN_DIR="$base/services-verify"; mkdir -p "$RUN_DIR"; export RUN_DIR
        workflow_write services-verify pending
        services_run verify
        workflow_write services-verify succeeded
        [ -z "${RISE_LEASE_DIR:-}" ] || [ ! -d "$RISE_LEASE_DIR" ] || printf 'ok\n' > "$RISE_LEASE_DIR/services.ok"
    fi

    orig_work="$WORK_DIR"; orig_run="$RUN_DIR"; orig_scope="$COMPONENTS"
    orig_import="$IMPORT_IMAGES"; orig_reuse="${REUSE_HARBOR:-false}"
    orig_receipt="${RECEIPT:-}"
    saved_arches=("${ARCHES[@]}")

    mkdir -p "$pdir"/{pki,harbor/check,import,k8s/check} "$preload_dir"
    RISE_PRELOAD_CLEANUP_DIR="$preload_dir"; export RISE_PRELOAD_CLEANUP_DIR

    COMPONENTS=all; IMPORT_IMAGES=true
    choose_kk; check_work_disk "$orig_work"
    RUN_DIR="$pdir/pki"; export RUN_DIR
    preflight_artifact
    ensure_artifact_extracted

    # Render isolated configs for PKI, Harbor install, image import, and K8s track
    NONINTERACTIVE=true LIVE_RENDER=true DELIVERY_STEP=true OPS_LIVE_SSH=true
    export NONINTERACTIVE LIVE_RENDER DELIVERY_STEP OPS_LIVE_SSH
    validate_password

    local harbor_work="${orig_work}-harbor"
    mkdir -p "$harbor_work" "$orig_work/pki"
    [ -e "$orig_work/kubekey" ] || mkdir -p "$orig_work/kubekey"
    ln -sfn "$(cd "$orig_work/kubekey" && pwd -P)" "$harbor_work/kubekey"
    ln -sfn "$orig_work/pki" "$harbor_work/pki"

    # 1. PKI bundle
    COMPONENTS=all; IMPORT_IMAGES=true; WORK_DIR="$orig_work"; RUN_DIR="$pdir/pki"; IMAGE_IMPORT_ONLY=false
    validate_env; selected_target_images > "$RUN_DIR/selected-images.json"; render_configs; stage_tools

    # 2. Harbor install bundle (isolated workdir via symlinks)
    COMPONENTS=harbor; IMPORT_IMAGES=false; WORK_DIR="$harbor_work"; RUN_DIR="$pdir/harbor"; IMAGE_IMPORT_ONLY=false
    validate_env; selected_target_images > "$RUN_DIR/selected-images.json"; render_configs

    # 3. Image import bundle
    COMPONENTS=all; IMPORT_IMAGES=true; WORK_DIR="$harbor_work"; RUN_DIR="$pdir/import"; IMAGE_IMPORT_ONLY=true
    validate_env
    ARCHES=()
    local row
    while IFS= read -r row; do parse_node "$row"; ARCHES+=("$NODE_ARCH"); done < <(node_lines)
    render_configs
    selected_target_images > "$RUN_DIR/selected-images.json"
    local verify_timeout=0
    [ "${REGISTRY_MODE:-harbor}" != ha-harbor ] || verify_timeout=600
    jq --argjson arches "$(json_array "${ARCHES[@]}" | jq -c unique)" \
       --argjson verify_timeout "$verify_timeout" \
       --arg report "$RUN_DIR/images-evidence.json" \
       '. + {arches:$arches,verify_timeout:$verify_timeout,evidence_file:$report}' \
       "$RUN_DIR/harbor-settings.json" > "$RUN_DIR/settings.tmp"
    mv "$RUN_DIR/settings.tmp" "$RUN_DIR/harbor-settings.json"
    ARCHES=("${saved_arches[@]}")

    # 4. K8s install bundle
    COMPONENTS=k8s; IMPORT_IMAGES=false; WORK_DIR="$orig_work"; RUN_DIR="$pdir/k8s"; IMAGE_IMPORT_ONLY=false
    validate_env; selected_target_images > "$RUN_DIR/selected-images.json"; render_configs; stage_tools

    # Pre-create shared PKI once with IfNotPresent semantics before splitting DAG
    WORK_DIR="$orig_work"; RUN_DIR="$pdir/pki"; COMPONENTS=all; IMPORT_IMAGES=true; validate_env
    component_update_controller_hosts
    pki_stage_root
    progress_run '预生成共享 PKI 证书链' "$pdir/pki.log" \
        "$KK" run --workdir "$orig_work" playbooks/rise_pki.yaml --project-addr "$ROOT/kk-project" \
        -i "$pdir/pki/inventory.yaml" -c "$pdir/pki/config.yaml" || die '共享 PKI 预生成失败'

    # Prepare preload target manifest & per-arch list (always run verify/preload for K8s nodes)
    local -a k8s_arches=()
    : > "$preload_dir/targets.tsv"
    while IFS= read -r row; do
        parse_node "$row"
        if has_role control_plane || has_role worker; then
            printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
                "$NODE_NAME" "$NODE_CONNECTION" "$NODE_ADDRESS" "$NODE_PORT" "$NODE_USER" "$NODE_ARCH" \
                >> "$preload_dir/targets.tsv"
            k8s_arches+=("$NODE_ARCH")
        fi
    done < <(node_lines)
    local expected_count
    expected_count=$(jq 'length' "$pdir/k8s/selected-images.json")

    local deploy_id=''
    if [ -s "$STATE_DIR.deployment/id" ]; then
        deploy_id=$(cat "$STATE_DIR.deployment/id" 2>/dev/null || true)
    elif [ -s "$STATE_DIR.harbor.deployment/id" ]; then
        deploy_id=$(cat "$STATE_DIR.harbor.deployment/id" 2>/dev/null || true)
    fi
    [[ "$deploy_id" =~ ^[a-zA-Z0-9-]+$ ]] || deploy_id="rise-$(date +%Y%m%dT%H%M%S)-$$"
    DEPLOYMENT_ID="$deploy_id"; export DEPLOYMENT_ID
    local -a _harbor_names=()
    while IFS= read -r row; do parse_node "$row"; has_role registry && _harbor_names+=("$NODE_NAME"); done < <(node_lines)
    jq --argjson names "$(json_array "${_harbor_names[@]}")" '[.[] | select(.name as $n | $names | index($n))]' "$WF_DIR/identity.json" > "$pdir/harbor/check/summary.json"
    cp "$WF_DIR/identity.json" "$pdir/k8s/check/summary.json"
    # Pre-record active deployment markers before mutations for safe recovery
    COMPONENTS=harbor; IMPORT_IMAGES=false; REUSE_HARBOR=false; WORK_DIR="$orig_work"; RUN_DIR="$pdir/harbor"; RECEIPT="$STATE_DIR.harbor.deployment"
    resume_save_receipt "$pdir/harbor/check/summary.json"
    resume_pki > "$RECEIPT/pki.sha256"
    resume_marker create
    COMPONENTS=k8s; IMPORT_IMAGES=false; REUSE_HARBOR=true; WORK_DIR="$orig_work"; RUN_DIR="$pdir/k8s"; RECEIPT="$STATE_DIR.deployment"
    DECLARED_COMPONENTS="$orig_scope" resume_save_receipt "$pdir/k8s/check/summary.json"
    resume_pki > "$RECEIPT/pki.sha256"
    resume_marker create

    progress_step 4/5 '并行部署 Harbor（导入镜像）与 Kubernetes（本地 OCI 预加载）'
    local pid_harbor=0 pid_k8s=0 rc1=0 rc2=0
    (
        set -euo pipefail
        "$KK" run --workdir "$harbor_work" playbooks/create_harbor.yaml --project-addr "$ROOT/kk-project" \
            -i "$pdir/harbor/inventory.yaml" -c "$pdir/harbor/config.yaml" \
            --set tmp_dir=/tmp/kubekey-harbor > "$pdir/harbor-install.log" 2>&1
        bash "$ROOT/lib/harbor.sh" "$pdir/import/harbor-settings.json" projects > "$pdir/harbor-projects.log" 2>&1
        "$KK" run --workdir "$harbor_work" playbooks/import_images.yaml --project-addr "$ROOT/kk-project" \
            -i "$pdir/import/inventory.yaml" -c "$pdir/import/config.yaml" \
            --set tmp_dir=/tmp/kubekey-harbor > "$pdir/images-import.log" 2>&1
        bash "$ROOT/lib/harbor.sh" "$pdir/import/harbor-settings.json" --preflight > "$pdir/harbor-preflight.log" 2>&1
    ) &
    pid_harbor=$!

    (
        set -euo pipefail
        local arch
        while IFS= read -r arch; do
            [ -n "$arch" ] || continue
            python3 "$ROOT/lib/oci_preload.py" \
                --images-dir "$orig_work/kubekey/images" \
                --selected-json "$pdir/k8s/selected-images.json" \
                --authority "${REGISTRY_REF:-$HARBOR_DOMAIN:$HARBOR_PORT}" \
                --arch "$arch" \
                --out "$preload_dir/oci-preload-${arch}.tar" > "$pdir/oci-preload-${arch}.log" 2>&1
        done < <(printf '%s\n' "${k8s_arches[@]}" | sort -u)
        "$KK" run --workdir "$orig_work" playbooks/create_k8s.yaml --project-addr "$ROOT/kk-project" \
            -i "$pdir/k8s/inventory.yaml" -c "$pdir/k8s/config.yaml" \
            --set tmp_dir=/tmp/kubekey-k8s \
            --set rise.skip_preflight_in_run=true \
            --set rise.defer_verify=true \
            --set "rise.preload_dir=$preload_dir" \
            --set "rise.expected_image_count=$expected_count" \
            --set "rise.ssh_key=${SSH_KEY:-}" \
            --set "rise.ssh_known_hosts=${SSH_KNOWN_HOSTS:-}" \
            --set "rise.ssh_parallel=${SSH_PARALLEL:-5}" \
            > "$pdir/k8s-install.log" 2>&1
    ) &
    pid_k8s=$!

    wait "$pid_harbor" || rc1=$?
    wait "$pid_k8s" || rc2=$?
    rm -f "$preload_dir"/oci-preload-*.tar 2>/dev/null || true

    if [ "$rc1" -ne 0 ] || [ "$rc2" -ne 0 ]; then
        WF_ACTIVE=
        local _old_run="${RUN_DIR:-}"
        RUN_DIR="$base/harbor-install"; mkdir -p "$RUN_DIR"; export RUN_DIR
        workflow_write harbor-install "$([ "$rc1" -eq 0 ] && printf pending || printf failed)"
        RUN_DIR="$base/k8s-install"; mkdir -p "$RUN_DIR"; export RUN_DIR
        workflow_write k8s-install "$([ "$rc2" -eq 0 ] && printf pending || printf failed)"
        RUN_DIR="$_old_run"; export RUN_DIR
        if [ "$rc1" -ne 0 ]; then
            RUN_DIR="$pdir"; export RUN_DIR
            tail -n 40 "$pdir/harbor-install.log" "$pdir/harbor-projects.log" "$pdir/images-import.log" "$pdir/harbor-preflight.log" 2>/dev/null >&2 || true
            local _hlog="$pdir/harbor-install.log"
            for _cand in "$pdir/harbor-preflight.log" "$pdir/images-import.log" "$pdir/harbor-projects.log" "$pdir/harbor-install.log"; do
                if [ -s "$_cand" ]; then _hlog="$_cand"; break; fi
            done
            die "并行 DAG Harbor 轨道失败 (rc=$rc1)，详细日志：$_hlog（全部日志见 $pdir）"
        fi
        RUN_DIR="$pdir"; export RUN_DIR
        tail -n 40 "$pdir/oci-preload-"*.log "$pdir/k8s-install.log" 2>/dev/null >&2 || true
        local _klog="$pdir/k8s-install.log"
        if [ ! -s "$_klog" ]; then
            for _cand in "$pdir/oci-preload-"*.log; do
                if [ -s "$_cand" ]; then _klog="$_cand"; break; fi
            done
        fi
        die "并行 DAG K8s 轨道失败 (rc=$rc2)，详细日志：$_klog（全部日志见 $pdir）"
    fi

    # Barrier verification against live HTTPS Harbor
    mkdir -p "$pdir/ca"
    WORK_DIR="$orig_work"; RUN_DIR="$pdir/ca"; COMPONENTS=all; IMPORT_IMAGES=true; validate_env
    component_sync_registry_ca

    COMPONENTS=k8s; IMPORT_IMAGES=false; RUN_DIR="$pdir/k8s"; validate_env
    progress_run '实时校验节点 CRI/nerdctl 拉取 Harbor' "$pdir/rise-verify.log" \
        "$KK" run --workdir "$orig_work" playbooks/rise_verify.yaml --project-addr "$ROOT/kk-project" \
        -i "$pdir/k8s/inventory.yaml" -c "$pdir/k8s/config.yaml" || die '节点容器运行时 Harbor 拉取验收失败'

    verify_cluster
    configure_master_completions
    DECLARED_COMPONENTS="$orig_scope" record_cluster_state

    # Persist receipts and Harbor state for maintenance workflows (reset / add-workers / redeploy)
    COMPONENTS=harbor; IMPORT_IMAGES=false; REUSE_HARBOR=false; RUN_DIR="$pdir/harbor"; validate_env
    HARBOR_IMAGES_VERIFIED=true component_record_harbor
    RECEIPT="$STATE_DIR.harbor.deployment"
    resume_pki > "$RECEIPT/pki.sha256"
    printf 'complete\n' > "$RECEIPT/status"

    COMPONENTS=k8s; IMPORT_IMAGES=false; REUSE_HARBOR=true; RUN_DIR="$pdir/k8s"; validate_env
    RECEIPT="$STATE_DIR.deployment"
    resume_pki > "$RECEIPT/pki.sha256"
    printf 'complete\n' > "$RECEIPT/status"

    if [ -n "${RISE_LEASE_DIR:-}" ] && [ -d "$RISE_LEASE_DIR" ] && [ -s "$pdir/import/images-evidence.json" ]; then
        cp "$pdir/import/images-evidence.json" "$RISE_LEASE_DIR/images-evidence.json"
        sha256_file "$pdir/import/images-evidence.json" > "$RISE_LEASE_DIR/images.ok"
    fi

    local st
    for st in harbor-install harbor-projects images-import k8s-install; do
        RUN_DIR="$base/$st"; mkdir -p "$RUN_DIR"; export RUN_DIR
        workflow_write "$st" succeeded
    done

    COMPONENTS="$orig_scope"; IMPORT_IMAGES="$orig_import"; REUSE_HARBOR="$orig_reuse"
    WORK_DIR="$orig_work"; RUN_DIR="$orig_run"; RECEIPT="$orig_receipt"
    ARCHES=("${saved_arches[@]}")
}
workflow_run_step() {
    local step="$1" scope="$COMPONENTS" import="$IMPORT_IMAGES" prep_scope
    component_assert_registry_action "$step"
    case "$step" in
        access)
            access_run
            cp "$RUN_DIR/access.json" "$WF_DIR/access-identity.json"
            sha256_file "$WF_DIR/access-identity.json" > "$WF_DIR/access-identity.sha256";;
        prepare)
            workflow_require access
            # Prepare the entire declared future topology before Harbor starts its
            # shared Docker/containerd runtime. Never prepare these paths again.
            prep_scope=all
            [ "${#CONTROL_PLANES[@]}" -gt 0 ] || prep_scope=harbor
            [ "$scope" != k8s ] || prep_scope=k8s
            if [ "$NONINTERACTIVE" = true ]; then
                while IFS= read -r row; do
                    parse_node "$row"
                    if [ "$NODE_DATA_MODE" != native ] && [ "$NODE_DATA_MODE" != existing ] && [ "$NODE_DATA_MODE" != reuse ]; then
                        if [ "${RISE_ALLOW_FORMAT:-false}" = true ] && [ "${RISE_CONFIRM_CLUSTER:-}" = "$CLUSTER_NAME" ]; then
                            :
                        else
                            die '未授权磁盘格式化：provision/format/auto 策略必须显式传入 --allow-format --confirm-cluster <集群名>'
                        fi
                    fi
                done < <(node_lines)
            fi
            [ "$(sha256_file "$WF_DIR/access-identity.json")" = "$(cat "$WF_DIR/access-identity.sha256")" ] || die '接入身份记录已修改'
            CLI_COMPONENTS="$prep_scope" RUN_DIR="$RUN_DIR/access-check" bash "$ROOT/check.sh" --env "$WF_SOURCE"
            component_compare_prepared_identity "$WF_DIR/access-identity.json" "$RUN_DIR/access-check/summary.json"
            OPS_LIVE_SSH=true render_configs
            workflow_write_hosts
            RISE_ALLOW_FORMAT="${RISE_ALLOW_FORMAT:-false}" RISE_CONFIRM_CLUSTER="${RISE_CONFIRM_CLUSTER:-}" \
                DELIVERY_ACCESS_READY=true DELIVERY_PREPARE=true CLI_COMPONENTS="$prep_scope" RUN_DIR="$RUN_DIR/init" \
                bash "$ROOT/init.sh" all --env "$WF_SOURCE"
            resume_identity "$RUN_DIR/init/precheck/summary.json" > "$WF_DIR/identity.json"
            sha256_file "$WF_DIR/identity.json" > "$WF_DIR/identity.sha256"
            cp "$RUN_DIR/init/effective.env" "$WF_DIR/effective.env"
            sha256_file "$WF_DIR/effective.env" > "$WF_DIR/effective.sha256"
            printf '%s\n' "$prep_scope" > "$WF_DIR/prepare-scope"
            workflow_load_effective
            workflow_preparation_evidence;;
        deps)
            workflow_require prepare; workflow_load_effective
            COMPONENTS=$(cat "$WF_DIR/prepare-scope"); validate_env
            workflow_verify_identity
            [ "$DEPS_MODE" = bundle ] || [ "$DEPS_MODE" = online ] || [ "$DEPS_MODE" = preinstalled ] || die '分步交付仅支持 bundle、online 或 preinstalled 依赖模式'
            preflight_artifact; prepare_dependencies
            if declare -F extensions_run_phase >/dev/null 2>&1; then
                extensions_run_phase pre-deploy
            fi;;
        services-init|services-verify)
            workflow_require prepare deps; workflow_load_effective
            [ "$step" != services-verify ] || workflow_require services-init
            COMPONENTS=$(cat "$WF_DIR/prepare-scope"); validate_env
            workflow_verify_identity
            if [ "$step" = services-init ]; then
                workflow_write services-verify pending
                workflow_write cluster-verify pending
                [ -z "${RISE_LEASE_DIR:-}" ] || rm -f "$RISE_LEASE_DIR/services.ok"
                services_run apply || return 1
            else
                services_run verify || return 1
                [ -z "${RISE_LEASE_DIR:-}" ] || [ ! -d "$RISE_LEASE_DIR" ] || printf 'ok\n' > "$RISE_LEASE_DIR/services.ok"
            fi;;
        node-images-verify)
            workflow_require k8s-install services-verify; workflow_load_effective
            COMPONENTS=k8s; validate_env
            workflow_write cluster-verify pending
            workflow_verify_identity
            workflow_registry_settings
            if [ -n "${RISE_LEASE_DIR:-}" ] && [ -f "$RISE_LEASE_DIR/images.ok" ] && [ -s "$RISE_LEASE_DIR/images-evidence.json" ]; then
                cp "$RISE_LEASE_DIR/images-evidence.json" "$RUN_DIR/images-evidence.json"
            else
                workflow_registry_check --preflight || { workflow_invalidate_images; die '节点拉取前仓库验收失败'; }
            fi
            node_images_verify;;
        cluster-verify)
            workflow_require k8s-install services-verify images-verify node-images-verify
            workflow_load_effective
            COMPONENTS=k8s; validate_env
            workflow_verify_identity
            progress_run '集群功能验收（DNS/TLS/Service/PVC）' "$RUN_DIR/cluster-verify.log" cluster_verify;;
        ledger) ledger_build;;
        harbor-install|k8s-install)
            workflow_require prepare deps services-init services-verify; workflow_load_effective
            COMPONENTS=$(cat "$WF_DIR/prepare-scope"); validate_env
            workflow_verify_identity
            if [ -n "${RISE_LEASE_DIR:-}" ] && [ -f "$RISE_LEASE_DIR/services.ok" ]; then
                :
            else
                workflow_write services-verify pending
                services_run verify
                workflow_write services-verify succeeded
                [ -z "${RISE_LEASE_DIR:-}" ] || [ ! -d "$RISE_LEASE_DIR" ] || printf 'ok\n' > "$RISE_LEASE_DIR/services.ok"
            fi
            if [ "$step" = k8s-install ]; then
                workflow_require images-verify
                COMPONENTS=k8s; IMPORT_IMAGES=false; validate_env
                workflow_registry_settings
                if [ -n "${RISE_LEASE_DIR:-}" ] && [ -f "$RISE_LEASE_DIR/images.ok" ] && [ -s "$RISE_LEASE_DIR/images-evidence.json" ]; then
                    cp "$RISE_LEASE_DIR/images-evidence.json" "$RUN_DIR/images-evidence.json"
                    RISE_SKIP_PREFLIGHT_IN_RUN=true workflow_install k8s "$scope"
                else
                    workflow_registry_check --preflight || { workflow_invalidate_images; die '镜像实时核验失败，未安装 K8s'; }
                    workflow_install k8s "$scope"
                fi
            else
                COMPONENTS=harbor; IMPORT_IMAGES=false; validate_env
                workflow_install harbor
                component_sync_registry_ca
            fi;;
        harbor-projects|images-import|images-verify)
            workflow_require prepare; workflow_load_effective
            workflow_registry_settings
            case "$step" in
                harbor-projects) workflow_registry_check projects;;
                images-import)
                    if [ "${REGISTRY_MODE:-harbor}" != external-registry ]; then
                        workflow_require harbor-projects
                    fi
                    # Invalidate verification BEFORE a write, including failed imports.
                    [ -z "${RISE_LEASE_DIR:-}" ] || rm -f "$RISE_LEASE_DIR/images.ok" "$RISE_LEASE_DIR/images-evidence.json"
                    workflow_invalidate_images
                    preflight_artifact; choose_kk; check_work_disk "$WORK_DIR"
                    ensure_artifact_extracted
                    if [ "${REGISTRY_MODE:-harbor}" = external-registry ]; then
                        component_update_controller_hosts
                        workflow_registry_check --health
                    else
                        workflow_registry_check --projects-check
                    fi
                    args=(run --workdir "$WORK_DIR" playbooks/import_images.yaml --project-addr "$ROOT/kk-project" -i "$RUN_DIR/inventory.yaml" -c "$RUN_DIR/config.yaml")
                    [ -z "$ARTIFACT_FILE" ] || [ -d "$ARTIFACT_FILE" ] || args+=(-a "$ARTIFACT_FILE")
                    if ! progress_run 'KubeKey 镜像导入' "$RUN_DIR/kubekey-images.log" "$KK" "${args[@]}"; then
                        if [ "${REGISTRY_MODE:-harbor}" = external-registry ]; then
                            log_warn '外部仓库镜像推送失败：若外部仓库为 Harbor 且报错含 401/403/404，请先在外部 Harbor 预建目标项目（如 calico/coredns/dns/openebs/tigera/kubernetes/library）后执行 resume --from-step images-import --force-resume'
                        fi
                        return 1
                    fi
                    workflow_registry_check --preflight;;
                images-verify)
                    workflow_invalidate_images
                    [ "${REGISTRY_MODE:-harbor}" != external-registry ] || component_update_controller_hosts
                    workflow_registry_check --preflight; workflow_record_images
                    if [ -n "${RISE_LEASE_DIR:-}" ] && [ -d "$RISE_LEASE_DIR" ] && [ -s "$RUN_DIR/images-evidence.json" ]; then
                        cp "$RUN_DIR/images-evidence.json" "$RISE_LEASE_DIR/images-evidence.json"
                        sha256_file "$RUN_DIR/images-evidence.json" > "$RISE_LEASE_DIR/images.ok"
                    fi;;
            esac;;
        *) die "未知分步操作: $step";;
    esac
    COMPONENTS="$scope"; IMPORT_IMAGES="$import"
}
workflow_valid_from_steps() {
    printf '%s\n' access prepare deps services-init services-verify harbor-install harbor-projects images-import images-verify k8s-install node-images-verify cluster-verify ledger
}
workflow_sync_effective_on_resume() {
    [ "${FORCE_RESUME:-false}" = true ] || return 0
    [ -f "$WF_DIR/effective.env" ] || return 0
    case "${WF_FROM_STEP:-}" in access|prepare) return 0;; esac
    local merged_nodes=''
    local old_work old_nodes old_nfs old_ntp old_deps old_kube
    eval "$(
        unset WORK_DIR NODES KUBE_VERSION NFS_MODE NFS_NODE NFS_SERVER NFS_PATH NFS_SUBDIRS NFS_CSI_ENABLED NFS_VERSION NFS_ANON_UID NFS_ANON_GID NTP_MODE NTP_NODE NTP_SERVERS NTP_ALLOW_LOCAL DEPS_MODE DEPS_DIR PRE_DEPLOY_EXTENSIONS
        . "$WF_DIR/effective.env"
        printf 'old_work=%q\n' "${WORK_DIR:-}"
        printf 'old_nodes=%q\n' "${NODES:-}"
        printf 'old_kube=%q\n' "${KUBE_VERSION:-}"
        printf 'old_nfs=%q\n' "${NFS_MODE:-}|${NFS_NODE:-}|${NFS_SERVER:-}|${NFS_PATH:-}|${NFS_SUBDIRS:-}|${NFS_CSI_ENABLED:-}|${NFS_VERSION:-}|${NFS_ANON_UID:-}|${NFS_ANON_GID:-}"
        printf 'old_ntp=%q\n' "${NTP_MODE:-}|${NTP_NODE:-}|${NTP_SERVERS:-}|${NTP_ALLOW_LOCAL:-}"
        printf 'old_deps=%q\n' "${DEPS_MODE:-}|${DEPS_DIR:-}|${PRE_DEPLOY_EXTENSIONS:-}"
    )"
    [ "$WORK_DIR" = "$old_work" ] ||
        die 'WORK_DIR 已变化，不能直接沿用 prepare 快照；请从 --from-step prepare 重新执行'
    # Verify node names/IPs/connections/arches match the prepared snapshot while preserving resolved storage fields.
    merged_nodes="$(PYTHONDONTWRITEBYTECODE=1 python3 - "$old_nodes" "$NODES" <<'PY'
import sys

def parse_rows(raw):
    rows = []
    for line in (raw or '').splitlines():
        line = line.strip()
        if not line:
            continue
        cols = line.split('|')
        if len(cols) != 13:
            raise SystemExit(f'节点行格式无效: {line}')
        rows.append(cols)
    return rows

old_rows = parse_rows(sys.argv[1])
new_rows = parse_rows(sys.argv[2])
if len(old_rows) != len(new_rows):
    raise SystemExit('节点数量已变化，请从 --from-step prepare 重新执行')
merged = []
for o, n in zip(old_rows, new_rows):
    if (o[0], o[1], o[2], o[4], o[5], o[8]) != (n[0], n[1], n[2], n[4], n[5], n[8]):
        raise SystemExit(f'节点 {n[0]} 核心拓扑/IP/架构/连接方式已变化，请从 --from-step prepare 重新执行')
    row = list(n)
    row[9], row[10], row[11] = o[9], o[10], o[11]
    merged.append('|'.join(row))
print('\n'.join(merged))
PY
)" || die '拓扑或节点地址已变更；请使用 --from-step prepare 重新初始化'
    local cur_nfs cur_ntp cur_deps
    cur_nfs="${NFS_MODE:-}|${NFS_NODE:-}|${NFS_SERVER:-}|${NFS_PATH:-}|${NFS_SUBDIRS:-}|${NFS_CSI_ENABLED:-}|${NFS_VERSION:-}|${NFS_ANON_UID:-}|${NFS_ANON_GID:-}"
    cur_ntp="${NTP_MODE:-}|${NTP_NODE:-}|${NTP_SERVERS:-}|${NTP_ALLOW_LOCAL:-}"
    cur_deps="${DEPS_MODE:-}|${DEPS_DIR:-}|${PRE_DEPLOY_EXTENSIONS:-}"
    NODES="$merged_nodes"
    validate_env
    local saved_scope="$COMPONENTS"
    COMPONENTS=$(cat "$WF_DIR/prepare-scope" 2>/dev/null || printf '%s' "$saved_scope")
    write_cluster_env "$WF_DIR/effective.env"
    sha256_file "$WF_DIR/effective.env" > "$WF_DIR/effective.sha256"
    COMPONENTS="$saved_scope"
    log '已将最新配置参数同步至准备快照 effective.env'
    local s
    if [ "$cur_deps" != "$old_deps" ]; then
        for s in deps services-init services-verify; do
            [ ! -f "$WF_DIR/$s.json" ] || workflow_write "$s" pending
        done
        log '检测到依赖或扩展参数变更，已自动将 deps 与后续服务阶段标记为待重跑'
    elif [ "$cur_nfs" != "$old_nfs" ] || [ "$cur_ntp" != "$old_ntp" ]; then
        if [ "$cur_nfs" != "$old_nfs" ] && [ "${NFS_MODE:-none}" != none ]; then
            [ ! -f "$WF_DIR/deps.json" ] || workflow_write deps pending
            log '检测到 NFS 模式变更，已自动将 deps 阶段标记为待重跑以补齐 NFS 依赖包'
        fi
        for s in services-init services-verify cluster-verify ledger; do
            [ ! -f "$WF_DIR/$s.json" ] || workflow_write "$s" pending
        done
        log '检测到 NTP/NFS 参数变更，已自动将 services-init 与服务验收阶段标记为待重跑'
    fi
    if [ -n "${old_kube:-}" ] && [ "${KUBE_VERSION:-}" != "$old_kube" ]; then
        for s in images-import images-verify k8s-install node-images-verify cluster-verify ledger; do
            [ ! -f "$WF_DIR/$s.json" ] || workflow_write "$s" pending
        done
        log "检测到 KUBE_VERSION 变更（${old_kube} -> ${KUBE_VERSION}），已自动将镜像导入与 K8s 安装阶段标记为待重跑"
    fi
}
workflow_reset_from_step() {
    local requested="$1" from_step="${WF_FROM_STEP:-}" s reset_started=false matched=false
    [ -n "$from_step" ] || return 0
    workflow_valid_from_steps | grep -Fxq -- "$from_step" || die "无效的起始阶段 --from-step: $from_step"
    while IFS= read -r s; do
        [ -n "$s" ] || continue
        if [ "$s" = "$from_step" ]; then
            matched=true
            reset_started=true
        fi
        if [ "$reset_started" = true ]; then
            [ ! -f "$WF_DIR/$s.json" ] || workflow_write "$s" pending
        fi
    done < <(workflow_steps "$requested")
    [ "$matched" = true ] || die "当前操作范围（${requested} / COMPONENTS=${COMPONENTS}）不包含起始阶段: $from_step"
    if [ "$from_step" = access ] || [ "$from_step" = prepare ]; then
        rm -f "$WF_DIR/effective.env" "$WF_DIR/effective.sha256"
    fi
    log "已重置阶段记录：本次将从 ${from_step} 起重新执行"
}
workflow_main() {
    local requested="$1" step previous base
    workflow_stop_checkpoint
    component_assert_registry_action "$requested"
    [ "$requested:$COMPONENTS" != cluster-verify:harbor ] || die 'cluster-verify 需要 K8s 范围，不能用于仅 Harbor 配置'
    case "$requested" in all|install|resume|cluster-verify)
        [ "$COMPONENTS" = harbor ] || [ "${REGISTRY_MODE:-harbor}" = external-registry ] || [ "$HARBOR_HTTP" = false ] || die '当前 cluster-verify 要求 HTTPS Harbor；组合 K8s 流程已在任何安装前停止，不能将 HTTP 检查冒充 TLS 验收';;
    esac
    [ -z "${RUN_DIR:-}" ] || die '分步执行使用自动运行目录；--output 仅用于 render'
    [ "$COMPONENTS" != all ] || [ "$IMPORT_IMAGES" = true ] || die '整套安装不能跳过镜像导入'
    case "$requested" in all|install|resume) ledger_require_runtime;; esac
    [ "$requested" = access ] || [ "$DEPS_MODE" = bundle ] || [ "$DEPS_MODE" = online ] || [ "$DEPS_MODE" = preinstalled ] || die '分步交付仅支持 bundle、online 或 preinstalled 依赖模式'
    linux_root; controller_lock; cluster_lock; assert_no_pending_expansion
    WF_REQUESTED="$requested"
    if [ "$requested" != access ] && [ "$requested" != ledger ]; then
        check_work_disk "$WORK_DIR"
    fi
    [ "$requested" = access ] || [ -n "$ARTIFACT_FILE" ] || die '分步交付要求完整离线包，不允许隐式联网'
    [ "$requested" = access ] || [[ "${ARTIFACT_SHA256:-}" =~ ^[a-fA-F0-9]{64}$ ]] || die '离线部署必须填写 ARTIFACT_SHA256（目录制品或含 SHA256SUMS 的归档可留空自动推导）'
    [ "$(cat "$STATE_DIR.deployment/status" 2>/dev/null || true)" != reset ] || die '集群已 reset，请使用 redeploy；不能复用旧分步成功记录'
    WF_SOURCE="$ENV_FILE"; WF_DIR="$STATE_DIR.workflow"
    if [ ! -d "$WF_DIR" ] && { [ -e "$STATE_DIR.deployment" ] || [ -e "$STATE_DIR.harbor.deployment" ]; }; then
        die '检测到旧版安装回执，不能直接接管为新分步流程；请使用原维护入口'
    fi
    NONINTERACTIVE=true
    export NONINTERACTIVE
    # Bind to original input configuration; script hotfixes no longer break resume.
    WF_FINGERPRINT=$(workflow_fingerprint)
    if [ -f "$WF_DIR/fingerprint" ] && [ "$WF_FINGERPRINT" != "$(cat "$WF_DIR/fingerprint")" ]; then
        if [ "${FORCE_RESUME:-false}" = true ]; then
            log_warn '已启用 --force-resume：更新阶段指纹与有效配置快照并沿用前置成功阶段'
            printf '%s\n' "$WF_FINGERPRINT" > "$WF_DIR/fingerprint"
        else
            die '配置已变化，拒绝复用阶段记录；请核对变更，或确认后加 --force-resume 强制续跑'
        fi
    fi
    if [ "$requested" = resume ] && [ -d "$WF_DIR" ]; then
        workflow_sync_effective_on_resume
        workflow_reset_from_step "$requested"
    elif [ -n "${WF_FROM_STEP:-}" ]; then
        die '--from-step 仅用于 resume 阶段续跑'
    fi
    # prepare/deps do not need registry credentials.
    case "$requested" in access|prepare|init|deps|services-init|services-verify|cluster-verify) ;;
        *)
            if [ "$COMPONENTS" != k8s ] || [ "${REGISTRY_MODE:-harbor}" = external-registry ]; then
                validate_password
            fi;;
    esac
    if [ "$SSH_AUTH_MODE" = password ]; then
        while IFS= read -r row; do
            parse_node "$row"
            [ "$NODE_CONNECTION" = ssh ] || continue
            [ -n "$NODE_PASS_ENV" ] || die "$NODE_NAME 密码模式缺少密码变量名"
            [ -n "${!NODE_PASS_ENV:-}" ] || die "$NODE_NAME 密码认证模式缺少环境变量 $NODE_PASS_ENV"
        done < <(node_lines)
    fi
    # Commit local workflow binding only after confirmation and credential checks.
    # A cancelled all/install action leaves neither state nor runs behind.
    umask 077; mkdir -p "$WF_DIR"
    [ -f "$WF_DIR/fingerprint" ] || printf '%s\n' "$WF_FINGERPRINT" > "$WF_DIR/fingerprint"
    if [ "${RISE_CLI_STATE_OWNER_PID:-}" = "$$" ]; then
        state_store_sync op-start --state-dir "$STATE_DIR" --cluster "${CLUSTER_NAME:-}" --op "$requested" --stage "$requested" --job-id "cli-$$" --config-sha "$WF_FINGERPRINT"
    fi
    new_run
    base="$RUN_DIR"
    if [ "$requested" = all ] || [ "$requested" = install ] || [ "$requested" = resume ]; then
        RISE_LEASE_DIR="$base/.lease"; mkdir -p "$RISE_LEASE_DIR"; chmod 700 "$RISE_LEASE_DIR"; export RISE_LEASE_DIR
    fi
    SSH_MUX_DIR=$(mktemp -d /tmp/rise-mux.XXXXXX); chmod 700 "$SSH_MUX_DIR"; export SSH_MUX_DIR
    trap workflow_exit EXIT
    while IFS= read -r step; do
        workflow_stop_checkpoint
        previous=$(workflow_status "$step") || die "阶段 $step 状态无法复用"
        # Installed components and preparation are never implicitly replayed.
        # Explicit project/import commands may repair deleted registry content.
        # Verification is always live and produces new evidence.
        if [ "$previous" = succeeded ] && [ "$step" != images-verify ] && [ "$step" != services-verify ] && [ "$step" != node-images-verify ] && [ "$step" != cluster-verify ] && [ "$step" != ledger ] &&
           ! { [ "$requested" = "$step" ] && { [ "$step" = images-import ] || [ "$step" = harbor-projects ] || [ "$step" = services-init ] || [ "$step" = access ]; }; }; then
            log "阶段已完成，跳过 ${step}（安装前仍核验准备结果、仓库和节点身份）"; continue
        fi
        if [ "$step" = harbor-install ] && workflow_can_parallel_dag "$requested"; then
            WF_ACTIVE="harbor-install"
            RUN_DIR="$base/harbor-install"; mkdir -p "$RUN_DIR"
            workflow_write harbor-install running
            RUN_DIR="$base/k8s-install"; mkdir -p "$RUN_DIR"
            workflow_write k8s-install running
            workflow_run_parallel_dag "$base"
            WF_ACTIVE=
            continue
        fi
        RUN_DIR="$base/$step"; mkdir "$RUN_DIR"; export RUN_DIR
        WF_ACTIVE="$step"; workflow_write "$step" running
        workflow_run_step "$step"
        workflow_write "$step" succeeded; WF_ACTIVE=
    done < <(workflow_steps "$requested")
    workflow_stop_checkpoint
    trap - EXIT
    if [ "${RISE_CLI_STATE_OWNER_PID:-}" = "$$" ]; then
        state_store_sync op-finish --state-dir "$STATE_DIR" --state succeeded --stage "$requested" --cluster "${CLUSTER_NAME:-}" --job-id "cli-$$" --config-sha "$WF_FINGERPRINT"
    fi
    workflow_cleanup_session
    log "分步流程完成；记录: ${WF_DIR}；日志: $base"
}
