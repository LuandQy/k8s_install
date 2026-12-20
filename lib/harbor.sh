#!/usr/bin/env bash
# Called on the controller by KubeKey before/after image upload.
set -euo pipefail
umask 077
HARBOR_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
HARBOR_SIBLING_ASSETS="$(dirname -- "$HARBOR_ROOT")/assets"
case "$(uname -s):$(uname -m)" in
    Linux:x86_64|Linux:amd64)
        if [ -n "${RISE_ASSETS_DIR:-}" ] && [ -x "${RISE_ASSETS_DIR%/}/tools/amd64/jq" ]; then export PATH="${RISE_ASSETS_DIR%/}/tools/amd64:$PATH"
        elif [ -x "$HARBOR_ROOT/assets/tools/amd64/jq" ]; then export PATH="$HARBOR_ROOT/assets/tools/amd64:$PATH"
        elif [ -x "$HARBOR_SIBLING_ASSETS/tools/amd64/jq" ]; then export PATH="$HARBOR_SIBLING_ASSETS/tools/amd64:$PATH"
        elif [ -x "$HARBOR_ROOT/tools/amd64/jq" ]; then export PATH="$HARBOR_ROOT/tools/amd64:$PATH"; fi;;
    Linux:aarch64|Linux:arm64)
        if [ -n "${RISE_ASSETS_DIR:-}" ] && [ -x "${RISE_ASSETS_DIR%/}/tools/arm64/jq" ]; then export PATH="${RISE_ASSETS_DIR%/}/tools/arm64:$PATH"
        elif [ -x "$HARBOR_ROOT/assets/tools/arm64/jq" ]; then export PATH="$HARBOR_ROOT/assets/tools/arm64:$PATH"
        elif [ -x "$HARBOR_SIBLING_ASSETS/tools/arm64/jq" ]; then export PATH="$HARBOR_SIBLING_ASSETS/tools/arm64:$PATH"
        elif [ -x "$HARBOR_ROOT/tools/arm64/jq" ]; then export PATH="$HARBOR_ROOT/tools/arm64:$PATH"; fi;;
esac
settings="$1"; action="${2:-projects}"
for cmd in jq curl; do command -v "$cmd" >/dev/null || { echo "缺少命令: $cmd" >&2; exit 1; }; done
reg_mode="$(jq -r '.mode // "harbor"' "$settings" || true)"
if [ "$reg_mode" = external-registry ]; then
    command -v python3 >/dev/null || { echo '缺少命令: python3' >&2; exit 1; }
    exec python3 "$HARBOR_ROOT/lib/oci-registry.py" check --settings "$settings" --action="$action"
fi
jq -e '.targets | type=="array" and length>0 and all(.[]; type=="string" and length>0)' "$settings" >/dev/null || { echo 'Harbor targets 为空或无效' >&2; exit 1; }
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
domain="$(jq -er .domain "$settings")"; port="$(jq -er .port "$settings")"
scheme=https; [ "$(jq -r .plain_http "$settings")" = false ] || scheme=http
ca="$(jq -r .ca_file "$settings")"
password="$(jq -r '.password // empty' "$settings")"
if [ "$action" = projects ]; then
    [ -n "$password" ] && [ "$password" != "RENDER_ONLY_NO_SECRET" ] || { echo '创建 Harbor 项目需要有效的仓库管理员密码' >&2; exit 1; }
fi
: > "$tmp/curl.conf"
if [ -n "$password" ] && [ "$password" != "RENDER_ONLY_NO_SECRET" ]; then
    [[ "$password" =~ ^[A-Za-z0-9.!_@%+=:-]{12,128}$ ]] || { echo '仓库密码格式不支持' >&2; exit 1; }
    printf 'user = "admin:%s"\n' "$password" > "$tmp/curl.conf"
fi
unset password
if [ "$action" != --health ]; then
selected="$(jq -er .selected_file "$settings")"
jq -e 'type == "array" and length > 0 and all(.[]; type == "string")' "$selected" >/dev/null
jq -r '.[] | sub("^oci://"; "") | capture("^(?<registry>[^/]+)/(?<repo>.+):(?<tag>[^:]+)$") |
  (if .registry == "registry.k8s.io" and (.repo|contains("/")|not) then .repo="kubernetes/"+.repo else . end) |
  [.repo,.tag] | @tsv' "$selected" | sort -u > "$tmp/images.tsv"
[ -s "$tmp/images.tsv" ] || { echo '没有目标镜像' >&2; exit 1; }
fi
api() {
    local address="$1" method="$2" path="$3" payload="${4:-}"; local -a opts=(--globoff)
    if [ "$scheme" = https ]; then opts+=(--cacert "$ca"); fi
    if [ -n "$payload" ]; then opts+=(--data-binary "@$payload" --header 'Content-Type: application/json'); fi
    STATUS="$(curl --config "$tmp/curl.conf" --silent --show-error --connect-timeout 10 --max-time 60 \
        --noproxy "$domain" --resolve "$domain:$port:$address" "${opts[@]}" --request "$method" \
        --output "$tmp/response.json" --write-out '%{http_code}' "$scheme://$domain:$port$path")" || { echo 'Harbor API 网络或证书错误' >&2; exit 1; }
}
wait_health() {
    local address="$1" deadline=$((SECONDS+300))
    while :; do
        api "$address" GET /api/v2.0/health
        if [ "$STATUS" = 200 ] && jq -e '.status=="healthy"' "$tmp/response.json" >/dev/null; then return; fi
        [ "$STATUS" != 401 ] && [ "$STATUS" != 403 ] || { echo 'Harbor 认证失败' >&2; exit 1; }
        [ "$SECONDS" -lt "$deadline" ] || { echo 'Harbor 健康检查超时' >&2; exit 1; }
        sleep 2
    done
}
while IFS= read -r address; do wait_health "$address"; done < <(jq -r '.targets[]' "$settings")
if [ "$action" = --health ]; then
    while IFS= read -r address; do
        api "$address" GET '/api/v2.0/projects?page_size=1'
        [ "$STATUS" = 200 ] || { echo "Harbor 认证失败 HTTP $STATUS" >&2; exit 1; }
    done < <(jq -r '.targets[]' "$settings")
    echo 'Harbor 健康、TLS 与认证检查通过'
    exit 0
fi
if [ "$action" = projects ] || [ "$action" = --projects-check ] || [ "$action" = --verify ] || [ "$action" = --preflight ]; then
    cut -f1 "$tmp/images.tsv" | cut -d/ -f1 | sort -u > "$tmp/projects"
    while IFS= read -r address; do
        while IFS= read -r project; do
            [[ "$project" =~ ^[a-z0-9][a-z0-9._-]*$ ]] || { echo '项目名不合法' >&2; exit 1; }
            api "$address" GET "/api/v2.0/projects/$project"
            if [ "$STATUS" = 404 ] && [ "$action" = projects ]; then
                jq -n --arg name "$project" '{project_name:$name,metadata:{public:"true"}}' > "$tmp/create.json"
                api "$address" POST /api/v2.0/projects "$tmp/create.json"
                [ "$STATUS" = 201 ] || [ "$STATUS" = 409 ] || { echo "创建项目失败: $project HTTP $STATUS" >&2; exit 1; }
                api "$address" GET "/api/v2.0/projects/$project"
            fi
            [ "$STATUS" = 200 ] || { echo "项目查询失败: $project HTTP $STATUS" >&2; exit 1; }
            jq -e '.metadata.public=="true" or .metadata.public==true' "$tmp/response.json" >/dev/null || {
                echo "项目 $project 为私有或属性未知，保持原属性并停止上传，请人工处理" >&2; exit 1;
            }
            printf '项目已就绪: %s %s\n' "$address" "$project"
        done < "$tmp/projects"
    done < <(jq -r '.targets[]' "$settings")
fi
if [ "$action" = --verify ] || [ "$action" = --preflight ]; then
    arches=$(jq -c '.arches // []' "$settings")
    jq -e '.arches | type=="array" and length>0 and all(.[]; .=="amd64" or .=="arm64")' "$settings" >/dev/null || { echo '镜像验收必须指定平台' >&2; exit 1; }
    verify_timeout="$(jq -r '.verify_timeout // 600' "$settings")"
    [[ "$verify_timeout" =~ ^[0-9]+$ ]] && [ "$verify_timeout" -le 3600 ] || exit 1
    python3 - "$settings" "$tmp/images.tsv" "$tmp/evidence.jsonl" "$tmp/curl.conf" <<'PY' || exit 1
import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import re
import socket
import ssl
import sys
import time
from urllib.parse import quote

settings = json.loads(Path(sys.argv[1]).read_text())
images = [line.split('\t') for line in Path(sys.argv[2]).read_text().splitlines() if line.strip()]
evidence_out = Path(sys.argv[3])
curl_conf = Path(sys.argv[4]).read_text()

pw_match = re.search(r'^user\s*=\s*"admin:(.*)"$', curl_conf, re.M)
auth_header = ('Basic ' + base64.b64encode(('admin:' + pw_match.group(1)).encode()).decode()) if pw_match else None

domain = settings['domain']
port = int(settings['port'])
plain_http = bool(settings.get('plain_http', False))
ca_file = settings.get('ca_file', '')
targets = settings['targets']
arches = settings.get('arches', [])
verify_timeout = int(settings.get('verify_timeout', 600) or 0)
DIGEST_RE = re.compile(r'^sha256:[0-9a-f]{64}$')

ssl_ctx = None
if not plain_http:
    ssl_ctx = ssl.create_default_context(cafile=ca_file)

def make_conn(target_ip):
    class DirectHTTPS(http.client.HTTPSConnection):
        def connect(self):
            raw = socket.create_connection((target_ip, self.port), self.timeout)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
    class DirectHTTP(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.create_connection((target_ip, self.port), self.timeout)
    if plain_http:
        return DirectHTTP(domain, port=port, timeout=30)
    return DirectHTTPS(domain, port=port, timeout=30, context=ssl_ctx)

def fetch_artifact(target_ip, repository, tag):
    if '/' not in repository:
        raise RuntimeError('镜像路径缺少项目')
    project, repo = repository.split('/', 1)
    enc_repo = quote(quote(repo, safe=''), safe='')
    enc_tag = quote(tag, safe='')
    path = f'/api/v2.0/projects/{project}/repositories/{enc_repo}/artifacts/{enc_tag}'
    conn = make_conn(target_ip)
    try:
        headers = {'Host': f'{domain}:{port}'}
        if auth_header:
            headers['Authorization'] = auth_header
        conn.request('GET', path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body
    except Exception as exc:
        raise RuntimeError(f'Harbor API 网络或证书错误: {exc}')
    finally:
        conn.close()

def verify_one(item):
    repository, tag = item
    deadline = time.monotonic() + verify_timeout
    while True:
        digests = []
        records = []
        for address in targets:
            status, body = fetch_artifact(address, repository, tag)
            if status in (401, 403):
                raise RuntimeError('镜像验收认证失败')
            if status == 200:
                data = json.loads(body.decode())
                digest = data.get('digest')
                if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
                    raise RuntimeError(f'无效镜像摘要: {repository}')
                digests.append(digest)
                present = set()
                for ref in (data.get('references') or []):
                    plat = ref.get('platform') or {}
                    if plat.get('os') == 'linux' and plat.get('architecture'):
                        present.add(plat['architecture'])
                extra = data.get('extra_attrs') or {}
                if extra.get('os') == 'linux' and extra.get('architecture'):
                    present.add(extra['architecture'])
                if not all(a in present for a in arches):
                    raise RuntimeError(f'镜像架构缺失或元数据不可核验: {repository}（需要 {json.dumps(arches)}）')
                platforms = [ref.get('platform') for ref in (data.get('references') or [])]
                if extra.get('os') is not None:
                    platforms.append({'os': extra.get('os'), 'architecture': extra.get('architecture')})
                records.append({
                    'target': address,
                    'repository': repository,
                    'tag': tag,
                    'digest': digest,
                    'references': data.get('references') or [],
                    'platforms': platforms,
                })
            else:
                digests.append('MISSING')
        if 'MISSING' not in digests and len(set(digests)) == 1:
            return records
        if time.monotonic() >= deadline:
            raise RuntimeError(f'镜像尚未同步: {repository}')
        time.sleep(2)

try:
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(images)))) as pool:
        all_records = list(pool.map(verify_one, images))
except Exception as exc:
    sys.stderr.write(str(exc) + '\n')
    sys.exit(1)

with evidence_out.open('w', encoding='utf-8') as f:
    for recs in all_records:
        for rec in recs:
            f.write(json.dumps(rec, separators=(',', ':'), ensure_ascii=False) + '\n')
PY
    evidence=$(jq -r '.evidence_file // empty' "$settings")
    if [ -n "$evidence" ]; then
        jq -s --argjson arches "$arches" '{schema:1,required_arches:$arches,images:.}' "$tmp/evidence.jsonl" > "$evidence.tmp"
        chmod 600 "$evidence.tmp"; mv "$evidence.tmp" "$evidence"
    fi
    echo '各 Harbor 实例镜像标签、有效摘要和所需架构验收通过'
elif [ "$action" != projects ] && [ "$action" != --projects-check ]; then
    echo '未知 Harbor 操作' >&2; exit 1
fi
