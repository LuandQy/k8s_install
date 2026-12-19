#!/usr/bin/env python3
"""Standard OCI Distribution (/v2/) URL parser and registry verification client.

Uses Python standard library only (no third-party packages) and works offline
across anonymous, HTTP Basic, and Bearer-challenge registries.
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import datetime
import hashlib
import http.client
import ipaddress
import json
from pathlib import Path
import re
import shlex
import socket
import ssl
import sys
import threading
from urllib.parse import urlencode, urlsplit, urlunsplit

DIGEST_RE = re.compile(r'^sha256:[0-9a-f]{64}$')
HOST_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*$')
PREFIX_SEG_RE = re.compile(r'^[a-z0-9][a-z0-9._-]*$')

MANIFEST_ACCEPT = ', '.join([
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.oci.image.manifest.v1+json',
    'application/vnd.docker.distribution.manifest.v2+json',
])


class RegistryError(RuntimeError):
    """Actionable failure during URL parsing, TLS handshake, auth, or manifest verification."""


def parse_registry_url(raw_url: str) -> dict:
    """Parse external OCI registry URL into scheme, host, port, omitted-default authority, and prefix."""
    if not isinstance(raw_url, str):
        raise RegistryError('外部仓库地址必须是文本')
    raw = raw_url.strip()
    if not raw:
        raise RegistryError('请填写外部镜像仓库地址（EXTERNAL_REGISTRY_URL）')
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise RegistryError('外部仓库地址不能包含空格或控制字符')
    if '?' in raw or '#' in raw:
        raise RegistryError('外部仓库地址不能包含查询参数 (?) 或片段 (#)')
    if '@' in raw:
        raise RegistryError('外部仓库地址中不要嵌入账号密码，请填写在独立账号/密码字段中')

    if raw.startswith('http://'):
        plain_http = True
        scheme = 'http'
        rest = raw[7:]
    elif raw.startswith('https://'):
        plain_http = False
        scheme = 'https'
        rest = raw[8:]
    elif '://' in raw:
        raise RegistryError('外部仓库地址仅支持 https:// 或 http://（或省略协议默认 https）')
    else:
        plain_http = False
        scheme = 'https'
        rest = raw

    rest = rest.rstrip('/')
    if not rest or rest.startswith('/'):
        raise RegistryError('外部仓库地址缺少主机名或 IP')

    host_port, sep, path_part = rest.partition('/')
    if ':' in host_port:
        host, _, port_str = host_port.partition(':')
        if ':' in port_str or not host or not port_str.isdigit():
            raise RegistryError(f'外部仓库端口格式无效: {host_port}')
        port = int(port_str)
        if port < 1 or port > 65535:
            raise RegistryError(f'外部仓库端口越界（须为 1-65535）: {port}')
    else:
        host = host_port
        port = 80 if plain_http else 443

    is_ip = False
    try:
        ip_obj = ipaddress.IPv4Address(host)
        is_ip = True
        if ip_obj.is_loopback or ip_obj.is_unspecified or ip_obj.is_link_local or ip_obj.is_multicast:
            raise RegistryError(f'外部仓库 IP 不能为回环、未指定、链路本地或组播地址: {host}')
    except ValueError:
        if not HOST_RE.fullmatch(host) or len(host) > 253:
            raise RegistryError(f'外部仓库主机名或 IPv4 格式无效: {host}')

    project_prefix = ''
    if sep:
        if '//' in path_part:
            raise RegistryError('外部仓库项目路径不能包含连续斜杠 //')
        segments = path_part.split('/')
        for seg in segments:
            if not seg or seg in ('.', '..') or not PREFIX_SEG_RE.fullmatch(seg):
                raise RegistryError(f'外部仓库项目路径片段非法（仅支持小写字母、数字及 ._-）: {seg or path_part}')
        project_prefix = '/'.join(segments)

    if (not plain_http and port == 443) or (plain_http and port == 80):
        authority = host
    else:
        authority = f'{host}:{port}'

    registry_ref = f'{authority}/{project_prefix}' if project_prefix else authority
    return {
        'scheme': scheme,
        'plain_http': plain_http,
        'host': host,
        'port': port,
        'authority': authority,
        'project_prefix': project_prefix,
        'registry_ref': registry_ref,
        'is_ip': is_ip,
    }


def parse_image_list(selected_file: str, project_prefix: str) -> list[tuple[str, str, str]]:
    """Map selected source image list to (base_repo, full_repo, tag)."""
    rows = json.loads(Path(selected_file).read_text(encoding='utf-8'))
    if not isinstance(rows, list) or not rows:
        raise RegistryError('没有目标镜像清单')
    prefix = project_prefix.strip('/')
    mapped = []
    seen = set()
    for raw in rows:
        ref = str(raw)
        if ref.startswith('oci://'):
            ref = ref[6:]
        reg_and_repo, sep, tag = ref.rpartition(':')
        src_reg, slash, repo = reg_and_repo.partition('/')
        if not sep or not slash or not src_reg or not repo or not tag:
            raise RegistryError(f'镜像格式无效: {raw}')
        base_repo = f'kubernetes/{repo}' if (src_reg == 'registry.k8s.io' and '/' not in repo) else repo
        full_repo = f'{prefix}/{base_repo}' if prefix else base_repo
        key = (base_repo, full_repo, tag)
        if key not in seen:
            seen.add(key)
            mapped.append(key)
    return mapped


def _parse_bearer_params(header_value: str) -> dict[str, str]:
    params = {}
    for k, v in re.findall(r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"', header_value):
        params[k.lower()] = v
    return params


class OCIRegistryClient:
    """Thread-safe OCI Distribution /v2/ client supporting anonymous, Basic, and Bearer auth."""

    def __init__(self, settings: dict):
        self.domain = str(settings['domain'])
        self.port = int(settings['port'])
        self.plain_http = bool(settings.get('plain_http', False))
        self.skip_tls_verify = (not self.plain_http) and bool(settings.get('skip_tls_verify', False))
        self.ca_file = '' if (self.plain_http or self.skip_tls_verify) else str(settings.get('ca_file') or '')
        self.authority = str(settings.get('authority') or (
            self.domain if ((not self.plain_http and self.port == 443) or (self.plain_http and self.port == 80))
            else f'{self.domain}:{self.port}'
        ))
        self.project_prefix = str(settings.get('project_prefix') or '').strip('/')
        self.registry_ref = f'{self.authority}/{self.project_prefix}' if self.project_prefix else self.authority
        targets = [t for t in (settings.get('targets') or []) if t]
        self.resolve_ip = str(settings.get('resolve_ip') or (targets[0] if targets else ''))
        self.username = str(settings.get('username') or '')
        pw = str(settings.get('password') or '')
        self.password = '' if pw == 'RENDER_ONLY_NO_SECRET' else pw
        try:
            self.timeout = max(1, int(settings.get('timeout') or 30))
        except (TypeError, ValueError):
            self.timeout = 30
        if self.plain_http:
            self.tls_mode = 'plain-http'
        elif self.skip_tls_verify:
            self.tls_mode = 'skip-verify'
        elif self.ca_file:
            self.tls_mode = 'custom-ca'
        else:
            self.tls_mode = 'system-ca'

        self.ssl_ctx = None
        if not self.plain_http:
            if self.skip_tls_verify:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                self.ssl_ctx = ctx
            elif self.ca_file:
                self.ssl_ctx = ssl.create_default_context(cafile=self.ca_file)
            else:
                self.ssl_ctx = ssl.create_default_context()

        self.basic_header = None
        if self.username or self.password:
            token = base64.b64encode(f'{self.username}:{self.password}'.encode('utf-8')).decode('ascii')
            self.basic_header = 'Basic ' + token

        self._token_lock = threading.Lock()
        self._tokens: dict[str, str] = {}

    def _connect(self, host: str, port: int, plain: bool, connect_ip: str = '', timeout: int = 30):
        target_host = connect_ip or host
        if plain:
            class _HTTP(http.client.HTTPConnection):
                def connect(self_conn):
                    self_conn.sock = socket.create_connection((target_host, self_conn.port), self_conn.timeout)
            return _HTTP(host, port=port, timeout=timeout)

        ssl_ctx = self.ssl_ctx if (host == self.domain or self.skip_tls_verify) else (
            ssl.create_default_context(cafile=self.ca_file) if self.ca_file else ssl.create_default_context()
        )

        class _HTTPS(http.client.HTTPSConnection):
            def connect(self_conn):
                raw = socket.create_connection((target_host, self_conn.port), self_conn.timeout)
                self_conn.sock = self_conn._context.wrap_socket(raw, server_hostname=host)

        return _HTTPS(host, port=port, timeout=timeout, context=ssl_ctx)

    def _raw_request(self, host: str, port: int, plain: bool, method: str, path: str,
                     headers: dict[str, str], connect_ip: str = ''):
        conn = self._connect(host, port, plain, connect_ip=connect_ip, timeout=self.timeout)
        try:
            conn.request(method, path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, body
        except ssl.SSLError as exc:
            raise RegistryError(f'外部仓库 TLS 证书校验失败（{self.authority}，{self.tls_mode}）: {exc}') from exc
        except OSError as exc:
            raise RegistryError(f'外部仓库网络连接失败（{self.authority}）: {exc}') from exc
        finally:
            conn.close()

    def _fetch_bearer_token(self, www_auth: str) -> str:
        params = _parse_bearer_params(www_auth)
        realm = params.get('realm', '')
        if not realm:
            raise RegistryError(f'仓库 Bearer 认证头缺少 realm: {www_auth}')
        parts = urlsplit(realm)
        plain = parts.scheme == 'http'
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            raise RegistryError(f'无效的 Bearer token realm: {realm}')
        r_host = parts.hostname
        r_port = parts.port or (80 if plain else 443)
        q_items = []
        if parts.query:
            q_items.append(parts.query)
        extra = {}
        if params.get('service'):
            extra['service'] = params['service']
        if params.get('scope'):
            extra['scope'] = params['scope']
        if extra:
            q_items.append(urlencode(extra))
        req_path = parts.path or '/'
        if q_items:
            req_path = req_path + '?' + '&'.join(q_items)
        req_headers = {'Accept': 'application/json'}
        if self.basic_header:
            req_headers['Authorization'] = self.basic_header
        connect_ip = self.resolve_ip if (self.resolve_ip and r_host == self.domain) else ''
        status, _, body = self._raw_request(r_host, r_port, plain, 'GET', req_path, req_headers, connect_ip=connect_ip)
        if status in (401, 403):
            raise RegistryError(f'仓库认证失败 HTTP {status}（请核对账号密码及仓库权限）')
        if status != 200:
            raise RegistryError(f'获取仓库 Token 失败 HTTP {status}: {urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))}')
        try:
            payload = json.loads(body.decode('utf-8'))
        except Exception as exc:
            raise RegistryError(f'解析仓库 Token 响应失败: {exc}') from exc
        tok = payload.get('token') or payload.get('access_token') or ''
        if not tok:
            raise RegistryError('仓库 Token 响应缺少 token/access_token 字段')
        return tok

    def request(self, method: str, path: str, accept: str = '', scope_key: str = '') -> tuple[int, dict[str, str], bytes]:
        headers = {'Host': self.authority}
        if accept:
            headers['Accept'] = accept
        with self._token_lock:
            cached = self._tokens.get(scope_key) if scope_key else None
        if cached:
            headers['Authorization'] = 'Bearer ' + cached
        elif self.basic_header:
            headers['Authorization'] = self.basic_header

        status, resp_headers, body = self._raw_request(
            self.domain, self.port, self.plain_http, method, path, headers, connect_ip=self.resolve_ip
        )
        if status == 401:
            www = resp_headers.get('www-authenticate', '')
            if www.lower().startswith('bearer '):
                tok = self._fetch_bearer_token(www)
                if scope_key:
                    with self._token_lock:
                        self._tokens[scope_key] = tok
                retry_headers = {'Host': self.authority, 'Authorization': 'Bearer ' + tok}
                if accept:
                    retry_headers['Accept'] = accept
                status, resp_headers, body = self._raw_request(
                    self.domain, self.port, self.plain_http, method, path, retry_headers, connect_ip=self.resolve_ip
                )
            elif www.lower().startswith('basic ') and not self.basic_header:
                raise RegistryError(f'外部仓库需要 Basic 认证（401 Unauthorized）：请填写仓库账号与密码')
            else:
                raise RegistryError(f'外部仓库认证失败 HTTP 401：{www or "Unauthorized"}')
        return status, resp_headers, body

    def check_health(self) -> None:
        if not self.username and not self.password:
            headers = {'Host': self.authority}
            status, resp_headers, _ = self._raw_request(
                self.domain, self.port, self.plain_http, 'GET', '/v2/', headers, connect_ip=self.resolve_ip
            )
            if status == 200:
                return
            www = resp_headers.get('www-authenticate', '')
            www_lower = www.lower()
            has_v2_header = 'docker-distribution-api-version' in resp_headers
            # Harbor 2.x returns 401 + Bearer challenge without scope on /v2/ even for public repos;
            # actual public repository pull tokens are issued when scoped per repo during verify_one().
            if status == 401 and www_lower.startswith('bearer ') and 'scope=' not in www_lower and (has_v2_header or 'realm=' in www_lower):
                return
            if status in (401, 403):
                raise RegistryError(f'外部仓库需要认证（HTTP {status}）：请填写仓库账号与密码')
            raise RegistryError(f'外部仓库 OCI /v2/ 不可用（{self.authority}）：HTTP {status}')
        status, _, _ = self.request('GET', '/v2/', scope_key='root')
        if status == 200:
            return
        if status in (401, 403):
            raise RegistryError(f'外部仓库认证失败 HTTP {status}（请核对账号、密码与项目权限）')
        raise RegistryError(f'外部仓库 OCI /v2/ 不可用（{self.authority}）：HTTP {status}')

    def _blob_arch(self, full_repo: str, cfg_digest: str) -> tuple[str, str]:
        if not DIGEST_RE.fullmatch(cfg_digest):
            raise RegistryError(f'镜像 config digest 无效: {cfg_digest}')
        status, _, body = self.request(
            'GET', f'/v2/{full_repo}/blobs/{cfg_digest}', scope_key=f'pull:{full_repo}'
        )
        if status != 200:
            raise RegistryError(f'读取镜像 config blob 失败（{full_repo} {cfg_digest}）：HTTP {status}')
        cfg = json.loads(body.decode('utf-8'))
        return str(cfg.get('os') or 'linux'), str(cfg.get('architecture') or '')

    def verify_one(self, item: tuple[str, str, str], arches: list[str]) -> dict:
        base_repo, full_repo, tag = item
        status, resp_headers, body = self.request(
            'GET', f'/v2/{full_repo}/manifests/{tag}', accept=MANIFEST_ACCEPT, scope_key=f'pull:{full_repo}'
        )
        if status == 404:
            raise RegistryError(f'外部仓库缺少镜像 {self.authority}/{full_repo}:{tag}（404）')
        if status != 200:
            raise RegistryError(f'拉取镜像清单失败 {self.authority}/{full_repo}:{tag}：HTTP {status}')
        try:
            doc = json.loads(body.decode('utf-8'))
        except Exception as exc:
            raise RegistryError(f'镜像清单不是有效 JSON（{full_repo}:{tag}）: {exc}') from exc

        top_digest = resp_headers.get('docker-content-digest', '')
        if not DIGEST_RE.fullmatch(top_digest):
            top_digest = 'sha256:' + hashlib.sha256(body).hexdigest()

        references = []
        if isinstance(doc.get('manifests'), list):
            available = {}
            for entry in doc['manifests']:
                plat = entry.get('platform') or {}
                if plat.get('os', 'linux') != 'linux':
                    continue
                arch = plat.get('architecture')
                cdig = entry.get('digest', '')
                if arch in arches and DIGEST_RE.fullmatch(cdig):
                    available[arch] = cdig
            missing = [a for a in arches if a not in available]
            if missing:
                raise RegistryError(
                    f'镜像缺少目标架构清单 {self.authority}/{full_repo}:{tag} -> 缺少 {",".join(missing)}'
                )
            for arch in sorted(available):
                references.append({
                    'child_digest': available[arch],
                    'platform': {'os': 'linux', 'architecture': arch},
                })
        else:
            cfg_digest = (doc.get('config') or {}).get('digest', '')
            if not cfg_digest:
                raise RegistryError(f'单架构镜像缺少 config digest: {full_repo}:{tag}')
            os_name, arch_name = self._blob_arch(full_repo, cfg_digest)
            if os_name != 'linux':
                raise RegistryError(f'镜像操作系统不是 linux（{full_repo}:{tag}: {os_name}）')
            missing = [a for a in arches if a != arch_name]
            if missing:
                raise RegistryError(
                    f'单架构镜像不支持所需架构 {self.authority}/{full_repo}:{tag}（仅 {arch_name}，需要 {",".join(arches)}）'
                )

        return {
            'repository': base_repo,
            'full_repository': full_repo,
            'tag': tag,
            'digest': top_digest,
            'references': references,
        }


def run_check(settings_path: str, action: str) -> None:
    norm_action = action if action.startswith('--') else f'--{action}'
    if norm_action in ('--projects', '--projects-check'):
        raise RegistryError('external-registry 模式只读或经由 KubeKey 推送已有项目，不调用 Harbor 项目创建接口')
    settings = json.loads(Path(settings_path).read_text(encoding='utf-8'))
    client = OCIRegistryClient(settings)
    client.check_health()
    if norm_action == '--health':
        print(f'外部 OCI 仓库连通性、TLS（{client.tls_mode}）与认证检查通过：{client.registry_ref}')
        return
    if norm_action not in ('--preflight', '--verify'):
        raise RegistryError(f'不支持的操作: {action}')
    arches = settings.get('arches') or []
    if not isinstance(arches, list) or not arches or any(a not in ('amd64', 'arm64') for a in arches):
        raise RegistryError('镜像验收必须指定有效目标架构（amd64/arm64）')
    items = parse_image_list(settings['selected_file'], client.project_prefix)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda it: client.verify_one(it, arches), items))
    evidence_file = settings.get('evidence_file') or ''
    if evidence_file:
        payload = {
            'schema': 1,
            'checked_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'registry_mode': 'external-registry',
            'domain': client.domain,
            'port': client.port,
            'authority': client.authority,
            'project_prefix': client.project_prefix,
            'registry_ref': client.registry_ref,
            'tls_mode': client.tls_mode,
            'plain_http': client.plain_http,
            'skip_tls_verify': client.skip_tls_verify,
            'targets': settings.get('targets') or [],
            'arches': sorted(set(arches)),
            'images': results,
        }
        Path(evidence_file).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    print(f'外部 OCI 仓库镜像验收通过：{len(results)} 个镜像（{client.registry_ref}，TLS={client.tls_mode}）')


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description='OCI /v2/ URL parser and registry check')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_url = sub.add_parser('parse-url')
    p_url.add_argument('url')
    p_url.add_argument('--shell', action='store_true')

    p_chk = sub.add_parser('check')
    p_chk.add_argument('--settings', required=True)
    p_chk.add_argument('--action', required=True)

    args = parser.parse_args(argv)
    try:
        if args.cmd == 'parse-url':
            parsed = parse_registry_url(args.url)
            if args.shell:
                lines = [
                    f"PARSED_SCHEME={shlex.quote(parsed['scheme'])}",
                    f"PARSED_PLAIN_HTTP={'true' if parsed['plain_http'] else 'false'}",
                    f"PARSED_HOST={shlex.quote(parsed['host'])}",
                    f"PARSED_PORT={shlex.quote(str(parsed['port']))}",
                    f"PARSED_AUTHORITY={shlex.quote(parsed['authority'])}",
                    f"PARSED_PROJECT_PREFIX={shlex.quote(parsed['project_prefix'])}",
                    f"PARSED_REGISTRY_REF={shlex.quote(parsed['registry_ref'])}",
                    f"PARSED_HOST_IS_IP={'true' if parsed['is_ip'] else 'false'}",
                ]
                print('\n'.join(lines))
            else:
                print(json.dumps(parsed, ensure_ascii=False))
            return 0
        if args.cmd == 'check':
            run_check(args.settings, args.action)
            return 0
    except RegistryError as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 1
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
