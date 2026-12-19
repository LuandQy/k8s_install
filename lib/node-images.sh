#!/usr/bin/env bash
# Verify through the same CRI used by kubelet, after KubeKey installs it.
node_images_verify() {
    local row count=0 authority="${REGISTRY_REF:-$HARBOR_DOMAIN:$HARBOR_PORT}"
    jq -er '.images | length>0' "$RUN_DIR/images-evidence.json" >/dev/null || die '仓库镜像验收证据为空'
    jq -r '.images|unique_by(.repository,.tag)|.[]|[.repository,.tag,.digest]|@tsv' "$RUN_DIR/images-evidence.json" > "$RUN_DIR/pull-list.tsv"
    local -a k8s_rows=()
    while IFS= read -r row; do
        parse_node "$row"
        has_role control_plane || has_role worker || continue
        count=$((count+1))
        k8s_rows+=("$row")
    done < <(node_lines)
    [ "$count" -gt 0 ] || die '没有可验收的 K8s 节点'

    cat > "$RUN_DIR/node-batch-pull.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
test "$(id -u)" = 0
command -v crictl >/dev/null
command -v timeout >/dev/null
test -r /etc/crictl.yaml
authority="$1"
jobs="${2:-6}"
shift 2
tmp=$(mktemp -d /tmp/rise-imgpull.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
idx=0
pids=()
for item in "$@"; do
    idx=$((idx + 1))
    repo="${item%%|*}"
    rest="${item#*|}"
    tag="${rest%%|*}"
    ref="${authority}/${repo}:${tag}"
    (
        set -euo pipefail
        timeout 180 crictl --config /etc/crictl.yaml pull "$ref" >&2
        timeout 30 crictl --config /etc/crictl.yaml inspecti "$ref" > "$tmp/$idx.json"
    ) &
    pids+=("$!")
    if [ "${#pids[@]}" -ge "$jobs" ]; then
        wait "${pids[0]}" || exit 1
        pids=("${pids[@]:1}")
    fi
done
for pid in "${pids[@]}"; do
    wait "$pid" || exit 1
done
python3 - "$idx" "$tmp" <<'PY'
import json, sys
from pathlib import Path
n = int(sys.argv[1])
d = Path(sys.argv[2])
for i in range(1, n + 1):
    obj = json.loads((d / f'{i}.json').read_text())
    obj['_idx'] = i
    print(json.dumps(obj, separators=(',', ':'), ensure_ascii=False))
PY
EOF

    local -a items=()
    local repo tag digest
    while IFS=$'\t' read -r repo tag digest; do
        items+=("${repo}|${tag}|${digest}")
    done < "$RUN_DIR/pull-list.tsv"

    _verify_node_images_one() {
        node_run "$RUN_DIR/node-batch-pull.sh" "$authority" "${RISE_IMAGE_PULL_PARALLEL:-6}" "${items[@]}" \
            > "$RUN_DIR/$NODE_NAME.batch-images.jsonl" 2> "$RUN_DIR/$NODE_NAME.batch-images.log" || {
            cat "$RUN_DIR/$NODE_NAME.batch-images.log" >&2
            return 1
        }
        python3 - "$NODE_NAME" "$NODE_ARCH" "$authority" "$RUN_DIR/images-evidence.json" "$RUN_DIR/pull-list.tsv" "$RUN_DIR/$NODE_NAME.batch-images.jsonl" "$RUN_DIR/$NODE_NAME.node-images.jsonl" <<'PY'
import json
from pathlib import Path
import sys

node_name, node_arch, authority, ev_path, list_path, batch_path, out_path = sys.argv[1:8]
ev = json.loads(Path(ev_path).read_text())
pull_list = [line.split('\t') for line in Path(list_path).read_text().splitlines() if line.strip()]
inspected = {}
for line in Path(batch_path).read_text().splitlines():
    if not line.strip():
        continue
    obj = json.loads(line)
    inspected[int(obj['_idx'])] = obj

out_lines = []
for idx, (repo, tag, digest) in enumerate(pull_list, 1):
    ref = f'{authority}/{repo}:{tag}'
    if idx not in inspected:
        raise SystemExit(f'{node_name} 缺少镜像检查输出: {ref}')
    data = inspected[idx]
    status = data.get('status') or {}
    img_id = status.get('id')
    if not isinstance(img_id, str) or not img_id:
        raise SystemExit(f'{node_name} 镜像检查缺少 status.id: {ref}')
    expected = set()
    for im in ev.get('images', []):
        if im.get('repository') == repo and im.get('tag') == tag:
            if im.get('digest'):
                expected.add(im['digest'])
            for r in (im.get('references') or []):
                p = r.get('platform') or {}
                if p.get('os') == 'linux' and p.get('architecture') == node_arch and r.get('child_digest'):
                    expected.add(r['child_digest'])
    repo_digests = status.get('repoDigests') or []
    matched = False
    for rd in repo_digests:
        if '@' in rd:
            r_part, d_part = rd.split('@', 1)
            if r_part == f'{authority}/{repo}' and d_part in expected:
                matched = True
                break
    if not matched:
        raise SystemExit(f'{node_name} 镜像摘要与 Harbor 验收不符: {ref}')
    out_lines.append(json.dumps({
        'node': node_name,
        'arch': node_arch,
        'image': ref,
        'registry_digest': digest,
        'image_id': img_id,
        'repo_digests': repo_digests,
        'result': 'passed',
    }, separators=(',', ':'), ensure_ascii=False))

Path(out_path).write_text('\n'.join(out_lines) + '\n', encoding='utf-8')
PY
    }

    node_run_parallel _verify_node_images_one "$(printf '%s\n' "${k8s_rows[@]}")" || die '节点镜像 CRI 验收失败'

    : > "$RUN_DIR/node-images.jsonl"
    while IFS= read -r row; do
        parse_node "$row"
        has_role control_plane || has_role worker || continue
        cat "$RUN_DIR/$NODE_NAME.node-images.jsonl" >> "$RUN_DIR/node-images.jsonl"
    done < <(node_lines)
    jq -s '{schema:1,method:"crictl pull + inspecti (existing cache retained)",images:.}' "$RUN_DIR/node-images.jsonl" > "$RUN_DIR/node-images-evidence.json"
}
