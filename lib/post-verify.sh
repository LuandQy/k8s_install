#!/usr/bin/env bash
# Synchronize .workflow snapshot and execute unified post-verification + ledger after redeploy or scale-worker.

workflow_sync_and_post_verify() {
    local summary_json="$1" saved_env="$ENV_FILE" saved_run="$RUN_DIR" step
    [ -s "$summary_json" ] || die "维护后置同步缺少节点检查摘要: $summary_json"
    [ -f "$STATE_DIR/cluster.env" ] || die "维护后置同步缺少最新集群参数: $STATE_DIR/cluster.env"

    WF_DIR="${STATE_DIR}.workflow"
    umask 077
    mkdir -p "$WF_DIR"
    cp "$STATE_DIR/cluster.env" "$WF_DIR/effective.env"
    sha256_file "$WF_DIR/effective.env" > "$WF_DIR/effective.sha256"
    resume_identity "$summary_json" > "$WF_DIR/identity.json"
    sha256_file "$WF_DIR/identity.json" > "$WF_DIR/identity.sha256"
    printf '%s\n' "${COMPONENTS:-all}" > "$WF_DIR/prepare-scope"

    ENV_FILE="$STATE_DIR/cluster.env"
    WF_SOURCE="$ENV_FILE"
    WF_FINGERPRINT="$(workflow_fingerprint)"
    printf '%s\n' "$WF_FINGERPRINT" > "$WF_DIR/fingerprint"

    # Stamp completed installation stages under the refreshed topology fingerprint
    _post_stamp_stage() {
        local st="$1" existing="$WF_DIR/$1.json" tmp_rec
        if [ -f "$existing" ] && jq -e '.status=="succeeded"' "$existing" >/dev/null 2>&1; then
            local ev_path ev_sha
            ev_path=$(jq -r '.evidence.path // empty' "$existing")
            ev_sha=$(jq -r '.evidence.sha256 // empty' "$existing")
            if [ -z "$ev_path" ] || { [ -f "$ev_path" ] && [ "$(sha256_file "$ev_path")" = "$ev_sha" ]; }; then
                tmp_rec=$(mktemp "$WF_DIR/.stage.XXXXXX")
                jq --arg fp "$WF_FINGERPRINT" --arg time "$(date -u +%FT%TZ)" '.fingerprint=$fp | .updated_at=$time' "$existing" > "$tmp_rec"
                mv "$tmp_rec" "$existing"
                return 0
            fi
        fi
        RUN_DIR='' workflow_write "$st" succeeded
    }
    local reports_dir
    reports_dir="$(dirname "$summary_json")/reports"
    if [ -d "$reports_dir" ] && declare -F workflow_refresh_preparation_evidence >/dev/null 2>&1; then
        RUN_DIR="$saved_run" workflow_refresh_preparation_evidence "$reports_dir" "$saved_run"
        if [ -s "$saved_run/preparation-evidence.json" ]; then
            RUN_DIR="$saved_run" workflow_write prepare succeeded
        fi
    fi

    if [ ! -f "$WF_DIR/access.json" ] || ! jq -e '.status=="succeeded" and (.evidence.path // "" | length > 0)' "$WF_DIR/access.json" >/dev/null 2>&1; then
        if [ -s "$WF_DIR/identity.json" ]; then
            cp "$WF_DIR/identity.json" "$saved_run/access.json"
            RUN_DIR="$saved_run" workflow_write access succeeded
        fi
    fi

    for step in access prepare deps services-init k8s-install; do
        _post_stamp_stage "$step"
    done
    if [ "${COMPONENTS:-all}" != k8s ] && [ "${REGISTRY_MODE:-harbor}" != external-registry ]; then
        _post_stamp_stage harbor-install
        [ "${IMPORT_IMAGES:-true}" != true ] || {
            _post_stamp_stage harbor-projects
            _post_stamp_stage images-import
        }
    fi

    if [ "${SKIP_POST_VERIFY:-false}" = true ]; then
        ENV_FILE="$saved_env"
        RUN_DIR="$saved_run"
        log "已同步 ${WF_DIR} 拓扑快照，并按 --skip-post-verify 跳过深度验收"
        return 0
    fi

    local post_steps=(ledger)
    if { [ "${HARBOR_HTTP:-false}" = false ] || [ "${REGISTRY_MODE:-harbor}" = external-registry ]; } && [ "${COMPONENTS:-all}" != harbor ]; then
        post_steps=(services-verify images-verify node-images-verify cluster-verify ledger)
    fi

    for step in "${post_steps[@]}"; do
        RUN_DIR="$saved_run/post-$step"
        mkdir -p "$RUN_DIR"
        export RUN_DIR
        workflow_write "$step" running
        if workflow_run_step "$step"; then
            workflow_write "$step" succeeded
            if [ "$step" = services-verify ] && [ -s "$RUN_DIR/services-evidence.json" ]; then
                if [ ! -f "$WF_DIR/services-init.json" ] || ! jq -e '.status=="succeeded" and (.evidence.path // "" | length > 0)' "$WF_DIR/services-init.json" >/dev/null 2>&1; then
                    workflow_write services-init succeeded
                fi
            fi
        else
            workflow_write "$step" failed
            ENV_FILE="$saved_env"
            RUN_DIR="$saved_run"
            die "维护后置验收阶段 $step 失败，详情见 $saved_run/post-$step"
        fi
    done

    ENV_FILE="$saved_env"
    RUN_DIR="$saved_run"
    export RUN_DIR
    log "维护后置深度验收与台账已同步刷新: $saved_run"
}
