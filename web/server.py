#!/usr/bin/env python3
"""Zero-token LAN/loopback configuration and deployment workbench."""
import argparse
import base64
import json
import os
from pathlib import Path
import pwd
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from artifact_digest import resolve as resolve_artifact_sha
from config_model import ModelError, default_config, export_env, import_env, normalize_config, schema

_LIB_DIR = Path(__file__).resolve().parents[1] / 'lib'
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))
import assets_path  # noqa: E402

MAX_BODY = 256 * 1024
UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
          '/workbench-logic.js': ('workbench-logic.js', 'text/javascript; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8')}


class APIError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message
        super().__init__(message)


def strict_json(text):
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ValueError('duplicate JSON key')
            out[key] = value
        return out
    def nonfinite(value):
        raise ValueError('non-finite JSON number')
    return json.loads(text, object_pairs_hook=pairs, parse_constant=nonfinite)


def shape(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise APIError(400, 'invalid_request', '请求字段不完整或包含不支持的字段。')


def normalize_credentials(value, config):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise APIError(400, 'invalid_credentials', 'credentials 必须是对象。')
    allowed = {'harbor'} | {'node:' + node['name'] for node in config['nodes'] if node.get('name')}
    if set(value) - allowed:
        raise APIError(400, 'invalid_credentials', '凭据键必须是 harbor 或当前节点名称。')
    result = {}
    for key, item in value.items():
        if not isinstance(item, str) or len(item) > 4096:
            raise APIError(400, 'invalid_credentials', '凭据必须是不超过 4096 字节的文本。')
        if any(ord(ch) < 32 or 0x7f <= ord(ch) <= 0x9f for ch in item):
            raise APIError(400, 'invalid_credentials', '凭据不能包含控制字符。')
        result[key] = item
    return result


def with_artifact_sha(project, config):
    config = normalize_config(config)
    settings = config['settings']
    digest = resolve_artifact_sha(project, settings.get('ARTIFACT_FILE', ''), settings.get('ARTIFACT_SHA256', ''))
    if digest:
        settings['ARTIFACT_SHA256'] = digest
    return config


def artifact_suggestion(project):
    """Suggest the bundled or external RISE_ASSETS_DIR artifact directory (or legacy archive)."""
    art_root = assets_path.artifact_dir(project)
    dir_candidate = art_root / 'kubekey'
    tgz_candidate = art_root / 'kubekey-artifact.tgz'
    use_dir = (
        dir_candidate.is_dir()
        and (dir_candidate / 'manifests.yaml').is_file()
        and (dir_candidate / 'SHA256SUMS').is_file()
    )
    chosen = dir_candidate if use_dir else tgz_candidate
    config = default_config()
    config['settings']['ARTIFACT_FILE'] = str(chosen)
    try:
        normalize_config(config)
    except ModelError:
        return {'value': None, 'reason': '解包或资产目录含中文、空格或不支持的路径字符。请调整到无此类字符的独立目录，再填写内层制品绝对路径。'}
    if use_dir:
        return {'value': str(dir_candidate), 'reason': '来自当前资产目录的离线制品目录（零解压直读）；填入后仍须按 SHA256SUMS 与成员摘要核验。'}
    try:
        if not tgz_candidate.is_file():
            raise ValueError('not a regular bundled archive')
    except (OSError, ValueError):
        return {'value': None, 'reason': '未找到离线资产目录（已检查 ./assets、同级 ../assets 与 RISE_ASSETS_DIR 下的 artifact/kubekey）；请将离线资产包解压为同级 ../assets 或通过 --assets-dir 指定。'}
    return {'value': str(tgz_candidate), 'reason': '来自当前资产目录的离线归档路径；填入后仍须按交付清单核验 SHA256。'}


class ReadOnlyCLI:
    def __init__(self, project):
        self.project = project
        self.gate = threading.BoundedSemaphore(2)

    def run(self, operation, config):
        if operation not in ('config-check', 'plan'):
            raise APIError(404, 'not_found', '不支持该操作。')
        config = normalize_config(config)
        digest = resolve_artifact_sha(self.project, config['settings'].get('ARTIFACT_FILE', ''),
                                      config['settings'].get('ARTIFACT_SHA256', ''))
        if digest:
            config['settings']['ARTIFACT_SHA256'] = digest
        # SSH_KEY/HARBOR_KEY are never opened by the read-only Web validator.
        settings = config['settings']
        if not self.gate.acquire(blocking=False):
            raise APIError(429, 'busy', '已有配置校验正在运行，请稍后重试。')
        try:
            with tempfile.TemporaryDirectory(prefix='rise-web-config-', dir='/tmp') as directory:
                envfile = Path(directory) / 'validated.env'
                envfile.write_text(export_env(config), encoding='utf-8'); envfile.chmod(0o600)
                argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'deploy.sh'), operation,
                        '--env', str(envfile), '--json']
                env = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                       'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1'}
                if os.environ.get('RISE_ASSETS_DIR'):
                    env['RISE_ASSETS_DIR'] = os.environ['RISE_ASSETS_DIR']
                process = subprocess.Popen(argv, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
                try:
                    stdout, stderr = process.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL); process.communicate()
                    raise APIError(504, 'validation_timeout', '只读校验超时，已停止校验子进程。')
                if len(stdout) + len(stderr) > 512 * 1024:
                    raise APIError(502, 'invalid_cli_response', '校验输出超过限制。')
                diagnostic = stderr.decode('utf-8', errors='replace').replace(directory, '[temporary-config]')
                if process.returncode:
                    # CLI's generic recovery hint mentions node mutations. This
                    # adapter never runs those paths; display only parameter
                    # errors, not inapplicable deployment recovery suggestions.
                    errors = [line[len('[ERROR] '):] for line in diagnostic.splitlines()
                              if line.startswith('[ERROR] ')]
                    return {'valid': False, 'result': None,
                            'errors': errors or ['只读配置校验失败，请检查本机 Bash/jq 等工具依赖。']}
                try:
                    result = strict_json(stdout.decode('utf-8'))
                    if (not isinstance(result, dict) or result.get('schema_version') != 1 or result.get('kind') != operation
                            or result.get('valid') is not True or result.get('execution_authorized') is not False
                            or result.get('live_checks_performed') is not False):
                        raise ValueError('wrong contract')
                except (ValueError, UnicodeError):
                    raise APIError(502, 'invalid_cli_response', '只读接口返回了不兼容的结果。')
                return {'valid': True, 'result': result, 'errors': []}
        finally:
            self.gate.release()


class WebServer(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True):
        if server_address and isinstance(server_address[0], str) and ':' in server_address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)


class Handler(BaseHTTPRequestHandler):
    server_version = 'ConfigWorkbench/1'
    sys_version = ''
    protocol_version = 'HTTP/1.0'

    def setup(self):
        super().setup()
        # Artifact SHA256 can stream a multi-GiB file on the privileged
        # executor; keep the loopback request timeout bounded but large enough.
        self.connection.settimeout(120)

    def log_message(self, format, *args):
        # Never log tokens, imported configuration, request bodies or paths.
        return

    def _send(self, code, content, content_type='application/json; charset=utf-8', filename=None, csp=None):
        if not isinstance(content, bytes):
            content = json.dumps(content, ensure_ascii=False, allow_nan=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        if filename:
            if not re.fullmatch(r'[A-Za-z0-9._-]{1,128}', filename):
                raise APIError(500, 'invalid_ledger_name', '台账文件名不安全。')
            self.send_header('Content-Disposition', 'attachment; filename="' + filename + '"')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy', csp or "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(content)

    def _body(self):
        if self.headers.get_all('Transfer-Encoding'):
            raise APIError(400, 'invalid_request', '不支持传输编码。')
        lengths = self.headers.get_all('Content-Length', [])
        if len(lengths) != 1 or not re.fullmatch(r'[0-9]+', lengths[0]):
            raise APIError(400, 'invalid_request', '需要明确的请求长度。')
        length = int(lengths[0])
        if length > MAX_BODY:
            raise APIError(413, 'request_too_large', '配置或导入文本超过 256 KiB 限制。')
        if self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json':
            raise APIError(415, 'unsupported_media_type', '仅接受 JSON 请求。')
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise APIError(400, 'invalid_json', 'JSON 请求不完整。')
        try:
            return strict_json(raw.decode('utf-8'))
        except (ValueError, UnicodeError, RecursionError):
            raise APIError(400, 'invalid_json', 'JSON 格式、字段重复或数值不符合要求。')

    def _dispatch(self):
        route = self.path
        if self.command in ('GET', 'HEAD') and route in STATIC:
            name, kind = STATIC[route]
            self._send(200, (Path(__file__).parent / 'static' / name).read_bytes(), kind); return
        if self.command == 'GET' and route == '/api/schema':
            work_root = getattr(self.server, 'work_root', '')
            self._send(200, {'schema': schema(), 'default_config': default_config(),
                             'suggestions': {'artifact_file': artifact_suggestion(self.server.cli.project),
                                             'host_ip': detect_host_ip(),
                                             'work_root_on_root_fs': _work_root_on_root_fs(work_root)}}); return
        if self.command == 'GET' and route == '/api/execution':
            result = {'enabled': False} if self.server.execution is None else self._execute('capabilities', {})
            self._send(200, result); return
        if route == '/api/execution/clear-recovery':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '解除恢复锁接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，不能解除恢复锁。')
            body = self._body(); shape(body, ['acknowledged'])
            if type(body['acknowledged']) is not bool:
                raise APIError(400, 'invalid_request', 'acknowledged 必须是布尔值。')
            self._send(200, self._execute('clear_recovery', body)); return
        if route == '/api/execution/clear-claim':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '清理集群占位接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，不能清理集群占位。')
            body = self._body(); shape(body, ['cluster_name'])
            if not isinstance(body['cluster_name'], str):
                raise APIError(400, 'invalid_cluster', 'cluster_name 必须为文本。')
            self._send(200, self._execute('clear_claim', {'cluster_name': body['cluster_name']})); return
        if route == '/api/execution/clear-expansion':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '清理扩容占位接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，不能清理扩容占位。')
            body = self._body()
            if not isinstance(body.get('cluster_name'), str) or not isinstance(body.get('confirm_cluster'), str):
                raise APIError(400, 'invalid_request', '清理扩容占位必须提供 cluster_name 与 confirm_cluster。')
            self._send(200, self._execute('clear_expansion', body)); return
        if route == '/api/execution/artifact-sha256':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '归档摘要接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，不能读取归档文件。')
            body = self._body(); shape(body, ['path'])
            if not isinstance(body['path'], str):
                raise APIError(400, 'invalid_path', '归档路径必须为文本。')
            self._send(200, self._execute('artifact_sha256', {'path': body['path']})); return
        if route == '/api/execution/probe-nodes':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '节点探测接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，不能探测远端节点。')
            body = self._body()
            if set(body) not in ({'config'}, {'config', 'credentials'}):
                raise APIError(400, 'invalid_request', '节点探测请求字段不完整或包含不支持的字段。')
            config = normalize_config(body['config'])
            creds = normalize_credentials(body.get('credentials'), config)
            self._send(200, self._execute('probe_nodes', {'config': config, 'credentials': creds})); return
        if route == '/api/execution/cleanup-node-conflicts':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '受控清理接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，不能清理远端运行时。')
            body = self._body()
            required = {'config', 'node_name', 'services', 'confirm_cluster'}
            if not isinstance(body, dict) or not required <= set(body) or set(body) - required - {'credentials'}:
                raise APIError(400, 'invalid_request', '受控清理请求字段不完整或包含不支持的字段。')
            config = normalize_config(body['config'])
            creds = normalize_credentials(body.get('credentials'), config)
            self._send(200, self._execute('cleanup_node_conflicts', {
                'config': config,
                'credentials': creds,
                'node_name': body['node_name'],
                'services': body['services'],
                'confirm_cluster': body['confirm_cluster'],
            })); return
        if route == '/api/execution/reset-machine-id':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '重建 machine-id 接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，不能重建远端 machine-id。')
            body = self._body()
            required = {'config', 'nodes', 'confirm_cluster'}
            if not isinstance(body, dict) or not required <= set(body) or set(body) - required - {'credentials'}:
                raise APIError(400, 'invalid_request', '重建 machine-id 请求字段不完整或包含不支持的字段。')
            config = normalize_config(body['config'])
            creds = normalize_credentials(body.get('credentials'), config)
            self._send(200, self._execute('reset_nodes_machine_id', {
                'config': config,
                'credentials': creds,
                'nodes': body['nodes'],
                'confirm_cluster': body['confirm_cluster'],
            })); return
        if route == '/api/execution/inspect-log':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '日志查看接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，无法在线查看日志。')
            body = self._body()
            if not isinstance(body, dict) or 'path' not in body or set(body) - {'path', 'lines'}:
                raise APIError(400, 'invalid_request', '日志查看请求字段无效。')
            self._send(200, self._execute('inspect_log', body)); return
        if route == '/api/execution/clusters':
            if self.command != 'GET':
                raise APIError(405, 'method_not_allowed', '集群状态接口只支持 GET。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，无法读取受管集群状态。')
            self._send(200, self._execute('clusters', {})); return
        if route == '/api/execution/expand-workers':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', 'Worker 扩容接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，无法提交扩容任务。')
            body = self._body()
            required = {'request_id', 'cluster_name', 'new_nodes', 'credentials', 'debug'}
            if not isinstance(body, dict) or not required <= set(body) or set(body) - required - {'state_dir', 'confirm_cluster'}:
                raise APIError(400, 'invalid_request', '扩容请求字段不完整或包含不支持的字段。')
            self._send(200, self._execute('expand_workers', body)); return
        if route == '/api/execution/reset-cluster':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '集群重置接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，无法提交集群重置任务。')
            body = self._body()
            required = {'request_id', 'cluster_name', 'confirm_cluster', 'credentials', 'debug'}
            if not isinstance(body, dict) or not required <= set(body) or set(body) - required - {'state_dir', 'purge_etcd', 'reset_all'}:
                raise APIError(400, 'invalid_request', '集群重置请求字段不完整或包含不支持的字段。')
            self._send(200, self._execute('reset_cluster', body)); return
        if route == '/api/execution/reset-nodes':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '无状态全量清场接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，无法提交清场任务。')
            body = self._body()
            required = {'request_id', 'config', 'confirm_cluster'}
            if not isinstance(body, dict) or not required <= set(body) or set(body) - required - {'credentials', 'debug'}:
                raise APIError(400, 'invalid_request', '无状态清场请求字段不完整或包含不支持的字段。')
            config = normalize_config(body['config'])
            creds = normalize_credentials(body.get('credentials'), config)
            self._send(200, self._execute('reset_nodes_stateless', {
                'request_id': body['request_id'],
                'config': config,
                'credentials': creds,
                'confirm_cluster': body['confirm_cluster'],
                'debug': bool(body.get('debug', False)),
            })); return
        if route == '/api/execution/redeploy-cluster':
            if self.command != 'POST':
                raise APIError(405, 'method_not_allowed', '重新部署接口只支持 POST。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接本机执行器，无法提交重新部署任务。')
            body = self._body()
            required = {'request_id', 'cluster_name', 'confirm_cluster', 'credentials', 'debug'}
            if not isinstance(body, dict) or not required <= set(body) or set(body) - required - {'state_dir', 'kube_version', 'artifact_file'}:
                raise APIError(400, 'invalid_request', '重新部署请求字段不完整或包含不支持的字段。')
            self._send(200, self._execute('redeploy_cluster', body)); return
        if route == '/api/ledger/html':
            if self.command != 'GET':
                raise APIError(405, 'method_not_allowed', 'HTML 台账只支持 GET。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接执行器，无法读取执行器管理的台账。')
            result = self._execute('ledger_html', {})
            try:
                payload = base64.b64decode(result['data'], validate=True)
            except (KeyError, TypeError, ValueError):
                raise APIError(502, 'invalid_ledger', '执行器返回的台账内容无效。') from None
            self._send(200, payload, 'text/html; charset=utf-8',
                       csp="default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; frame-ancestors 'none'")
            return
        if route == '/api/ledger':
            if self.command != 'GET':
                raise APIError(405, 'method_not_allowed', '台账只支持 GET。')
            if self.server.execution is None:
                raise APIError(404, 'execution_disabled', '当前服务未连接执行器，无法读取执行器管理的台账。')
            result = self._execute('ledger', {})
            try:
                payload = base64.b64decode(result['data'], validate=True)
            except (KeyError, TypeError, ValueError):
                raise APIError(502, 'invalid_ledger', '执行器返回的台账内容无效。') from None
            self._send(200, payload, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                       filename=result.get('filename', 'environment-ledger.xlsx'))
            return
        if self.server.execution is not None and (route == '/api/jobs' or route.startswith('/api/jobs/')):
            self._jobs(route); return
        if self.command == 'POST' and route in ('/api/import', '/api/export', '/api/validate', '/api/plan'):
            body = self._body()
            if route == '/api/import':
                shape(body, ['text'])
                self._send(200, {'config': import_env(body['text'])})
            elif route == '/api/export':
                # Passwords are optional and only included when explicitly asked
                # for; the form keeps them in memory and never in a draft.
                if set(body) not in ({'config'}, {'config', 'credentials'},
                                     {'config', 'credentials', 'include_credentials'}):
                    raise APIError(400, 'invalid_request', '导出请求字段不完整或包含不支持的字段。')
                include = body.get('include_credentials', False)
                if type(include) is not bool:
                    raise APIError(400, 'invalid_request', 'include_credentials 必须是布尔值。')
                config = with_artifact_sha(self.server.cli.project, body['config'])
                credentials = body.get('credentials') if include else None
                self._send(200, {'filename': 'cluster-vars.env',
                                 'text': export_env(config, credentials, include)})
            else:
                shape(body, ['config']); config = normalize_config(body['config'])
                self._send(200, self.server.cli.run('plan' if route == '/api/plan' else 'config-check', config))
            return
        raise APIError(404, 'not_found', '没有此接口，或当前服务未启用此功能。')

    def _execute(self, operation, body):
        from execution import ExecutionError
        try:
            return self.server.execution.request(operation, body)
        except ExecutionError as error:
            raise APIError(error.status, error.code, error.message) from None

    def _jobs(self, route):
        if self.command == 'POST' and route == '/api/jobs/preview':
            body = self._body()
            if set(body) not in ({'config'}, {'config', 'stage'}):
                raise APIError(400, 'invalid_request', '预览字段不完整或包含不支持的字段。')
            stage = body.get('stage', 'all')
            self._send(200, self._execute('preview', {'config': normalize_config(body['config']), 'stage': stage})); return
        if route == '/api/jobs':
            if self.command == 'GET':
                self._send(200, self._execute('list', {})); return
            if self.command == 'POST':
                body = self._body()
                # Must match ExecutionService.submit and the page payload: the
                # checkbox acknowledgement is the boolean 'acknowledged'; there is
                # no free-text confirmation field, and 'debug' selects the log level.
                required = {'request_id', 'plan_id', 'config_sha256', 'acknowledged', 'credentials', 'debug'}
                if not required <= set(body) or set(body) - required - {'stage', 'confirm_cluster'}:
                    raise APIError(400, 'invalid_request', '请求字段不完整或包含不支持的字段。')
                body.setdefault('stage', 'all')
                # The executor owns acknowledgement, credentials and concurrency
                # decisions. No credential is saved in the local draft store.
                self._send(200, self._execute('submit', body)); return
        matched = re.fullmatch(r'/api/jobs/(' + UUID.pattern[1:-1] + r')(?:(/stop)|(/resume)|(/logs)(?:\?offset=([0-9]{1,16}))?)?', route)
        if matched:
            identifier, stop, resume, logs, offset = matched.groups()
            if self.command == 'GET' and not stop and not resume:
                if logs:
                    self._send(200, self._execute('logs', {'id': identifier, 'offset': int(offset or '0')}))
                else:
                    self._send(200, self._execute('get', {'id': identifier}))
                return
            if self.command == 'POST' and stop:
                body = self._body(); shape(body, [])
                self._send(200, self._execute('stop', {'id': identifier})); return
            if self.command == 'POST' and resume:
                body = self._body()
                required = {'request_id', 'credentials', 'debug'}
                if not isinstance(body, dict) or not required <= set(body) or set(body) - required - {'config', 'force_resume', 'confirm_cluster', 'from_step'}:
                    raise APIError(400, 'invalid_request', '续跑请求字段不完整或包含不支持的字段。')
                if 'config' in body:
                    if body['config'] is None:
                        raise APIError(400, 'invalid_config', '续跑配置不能为空。')
                    body['config'] = normalize_config(body['config'])
                if 'force_resume' in body:
                    if type(body['force_resume']) is not bool:
                        raise APIError(400, 'invalid_request', 'force_resume 必须是布尔值。')
                else:
                    body['force_resume'] = 'config' in body
                if 'from_step' in body and body['from_step'] is not None:
                    if not isinstance(body['from_step'], str):
                        raise APIError(400, 'invalid_request', 'from_step 必须是文本。')
                body['id'] = identifier
                self._send(200, self._execute('resume', body)); return
        raise APIError(404, 'not_found', '没有此任务接口。')

    def _handle(self):
        try:
            self._dispatch()
        except APIError as error:
            self._send(error.status, {'error': {'code': error.code, 'message': error.message}})
        except ModelError as error:
            self._send(400, {'error': {'code': 'invalid_config', 'message': str(error)}})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self._send(500, {'error': {'code': 'internal_error', 'message': '本地服务发生错误，任务结果未确认；若已提交部署，请按原任务 ID 核对，勿重复创建任务。'}})

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_DELETE = _handle
    do_OPTIONS = _handle
    do_HEAD = _handle


def make_server(project_root, port=0, execution=None, host='0.0.0.0'):
    project = Path(project_root).resolve()
    if not (project / 'deploy.sh').is_file():
        raise ValueError('项目缺少 deploy.sh。')
    if not isinstance(host, str) or not host.strip():
        raise ValueError('监听地址无效。')
    host = host.strip()
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError('端口无效。')
    server = WebServer((host, port), Handler, bind_and_activate=False)
    try:
        server.bind_host = host
        server.cli = ReadOnlyCLI(project)
        server.execution = execution
        server.server_bind(); server.server_activate()
        return server
    except BaseException:
        server.server_close()
        raise


def _work_root_on_root_fs(work_root=''):
    target = work_root or str(Path(__file__).resolve().parents[1] / 'runtime' / 'work')
    try:
        current = Path(os.path.abspath(str(target)))
        while not current.exists() and current != current.parent:
            current = current.parent
        return os.stat(str(current)).st_dev == os.stat('/').st_dev
    except OSError:
        return False


def _non_loopback_ip(value):
    candidate = (value or '').strip()
    if not candidate or candidate in ('::1', '::', '0.0.0.0') or candidate.startswith('127.'):
        return ''
    return candidate


def detect_host_ip(env=None):
    source = os.environ if env is None else env
    conn = (source.get('SSH_CONNECTION') or '').strip()
    if conn:
        parts = conn.split()
        if len(parts) >= 3:
            ip = _non_loopback_ip(parts[2])
            if ip:
                return ip
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(('192.0.2.1', 80))
            ip = _non_loopback_ip(sock.getsockname()[0])
            if ip:
                return ip
    except OSError:
        pass
    try:
        ip = _non_loopback_ip(socket.gethostbyname(socket.gethostname()))
        if ip:
            return ip
    except OSError:
        pass
    return ''


def ssh_tunnel_hint(port, env=None, user=None):
    source = os.environ if env is None else env
    conn = (source.get('SSH_CONNECTION') or '').strip()
    client = (source.get('SSH_CLIENT') or '').strip()
    tty = (source.get('SSH_TTY') or '').strip()
    if not (conn or client or tty):
        return ''
    host_ip = '<控制端IP>'
    port_opt = ''
    if conn:
        parts = conn.split()
        if len(parts) >= 3 and parts[2]:
            host_ip = parts[2]
        if len(parts) >= 4 and parts[3].isdigit() and parts[3] != '22':
            port_opt = '-p %s ' % parts[3]
    if not user:
        try:
            user = pwd.getpwuid(os.getuid()).pw_name
        except KeyError:
            user = source.get('USER') or '<用户名>'
    return (
        '检测到远程 SSH 会话；因工作台仅监听 127.0.0.1，请在本机终端执行以下端口转发命令后再打开上述链接：\n'
        '  ssh -N %s-L %s:127.0.0.1:%s %s@%s' % (port_opt, port, port, user, host_ip)
    )


def _stop_existing_web_servers(project_root, port):
    """Safely terminate only existing web/server.py instances for this project/port."""
    import signal
    import subprocess
    import time

    me = os.getpid()
    pid_file = project_root / 'runtime' / 'web.pid'
    server_script = str((project_root / 'web' / 'server.py').resolve())
    candidates = set()
    if pid_file.is_file():
        try:
            raw_pid = int(pid_file.read_text(encoding='utf-8').strip())
            if raw_pid > 1 and raw_pid != me:
                candidates.add(raw_pid)
        except (ValueError, OSError):
            pass
    try:
        proc = subprocess.run(['ps', '-eo', 'pid=,args='], capture_output=True, text=True, timeout=5)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if len(parts) < 2 or not parts[0].isdigit():
                    continue
                pid = int(parts[0])
                cmd = parts[1]
                if pid == me or 'web/server.py' not in cmd:
                    continue
                if server_script in cmd or str(project_root) in cmd:
                    candidates.add(pid)
                elif port and (f'--port {port}' in cmd or f'--port={port}' in cmd or (port == 8765 and '--port' not in cmd)):
                    candidates.add(pid)
    except Exception:
        pass

    # Verify recorded PID is still a web/server.py process before signaling.
    verified = []
    for pid in sorted(candidates):
        try:
            os.kill(pid, 0)
        except OSError:
            continue
        try:
            chk = subprocess.run(['ps', '-p', str(pid), '-o', 'args='], capture_output=True, text=True, timeout=3)
            if chk.returncode == 0 and 'web/server.py' in (chk.stdout or ''):
                verified.append(pid)
        except Exception:
            continue

    if not verified:
        try:
            pid_file.unlink()
        except OSError:
            pass
        return []

    for pid in verified:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 5.0
    alive = list(verified)
    while alive and time.time() < deadline:
        still = []
        for pid in alive:
            try:
                os.kill(pid, 0)
                still.append(pid)
            except OSError:
                pass
        alive = still
        if alive:
            time.sleep(0.15)
    for pid in alive:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    if alive:
        time.sleep(0.3)
    try:
        pid_file.unlink()
    except OSError:
        pass
    return verified


def main():
    project_root = Path(__file__).resolve().parents[1]
    default_executor_dir = os.environ.get('RISE_WEB_EXECUTOR_DATA_DIR') or str(project_root / 'runtime' / 'web-executor')
    default_work_root = os.environ.get('RISE_WEB_WORK_ROOT') or str(project_root / 'runtime' / 'work')
    parser = argparse.ArgumentParser(description='本机 Web 配置与部署工作台；默认监听 0.0.0.0:8765，以 root 启动时自动启用内置执行器。')
    parser.add_argument('--host', default='0.0.0.0', help='监听地址，默认 0.0.0.0（支持内网直接访问）；仅本机回环可传 127.0.0.1')
    parser.add_argument('--port', type=int, default=8765, help='监听端口，默认 8765；0 自动分配')
    parser.add_argument('-f', '--force', action='store_true', help='启动前安全清理并重启已运行的旧 Web 工作台进程（仅清理 web/server.py）')
    parser.add_argument('-d', '--daemon', action='store_true', help='后台常驻运行（断开 SSH 不退出，日志写入 runtime/web.log）')
    parser.add_argument('--config-only', action='store_true', help='仅启动配置工作台，不启用内置部署执行器')
    parser.add_argument('--executor-data-dir', default=default_executor_dir, help='内置执行器任务、日志与集群状态目录（默认当前发布目录下 runtime/web-executor）')
    parser.add_argument('--work-root', default=default_work_root, help='内置执行器工作目录（默认当前发布目录下 runtime/work）')
    parser.add_argument('--assets-dir', default=os.environ.get('RISE_ASSETS_DIR', ''), help='外部冷资产目录（含 artifact/、deps/、tools/；默认自动发现 ./assets 或同级 ../assets）')
    args = parser.parse_args()
    if args.assets_dir:
        os.environ['RISE_ASSETS_DIR'] = args.assets_dir
    uid = os.getuid()
    if uid != 0 and not args.config_only:
        print('启动 Web 部署工作台需要 root 权限以运行内置执行器；请通过 bash deploy.sh web 或 sudo 启动（仅编辑配置可传 --config-only）。', file=sys.stderr)
        raise SystemExit(1)
    if args.force and os.environ.get('RISE_WEB_DAEMONIZED') != '1':
        stopped = _stop_existing_web_servers(project_root, args.port)
        if stopped:
            print('已清理旧 Web 工作台进程 (PID: %s)，正在重启…' % ', '.join(str(p) for p in stopped), flush=True)
    if args.daemon and os.environ.get('RISE_WEB_DAEMONIZED') != '1':
        import subprocess
        import time
        runtime_dir = project_root / 'runtime'
        runtime_dir.mkdir(parents=True, exist_ok=True)
        log_file = runtime_dir / 'web.log'
        child_argv = [sys.executable, str(Path(__file__).resolve())]
        for a in sys.argv[1:]:
            if a in ('-d', '--daemon', '-f', '--force'):
                continue
            child_argv.append(a)
        child_env = dict(os.environ)
        child_env['RISE_WEB_DAEMONIZED'] = '1'
        with open(log_file, 'ab') as lf:
            proc = subprocess.Popen(
                child_argv, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT,
                env=child_env, start_new_session=True,
            )
        time.sleep(0.8)
        rc = proc.poll()
        if rc is not None:
            print('后台启动 Web 工作台失败（退出码 %s），请查看日志: %s' % (rc, log_file), file=sys.stderr)
            raise SystemExit(rc or 1)
        print('Web 工作台已在后台常驻运行 (PID: %s)' % proc.pid, flush=True)
        print('  日志文件: %s' % log_file, flush=True)
        lan_ip = detect_host_ip()
        if args.host in ('0.0.0.0', '::'):
            print('  内网访问: http://%s:%s/' % (lan_ip or '<本机IP>', args.port), flush=True)
            print('  本机回环: http://127.0.0.1:%s/' % args.port, flush=True)
        else:
            print('  访问地址: http://%s:%s/' % (args.host, args.port), flush=True)
        return
    execution = None
    owned_execution = None
    server = None
    try:
        if not args.config_only:
            from execution import ExecutionService
            owned_execution = ExecutionService(
                str(project_root), args.executor_data_dir, args.work_root,
                allowed_uid=0, trusted_uid=0,
            )
            execution = owned_execution
        server = make_server(project_root, args.port, execution=execution, host=args.host)
        server.work_root = args.work_root
    except Exception as error:
        if owned_execution is not None:
            owned_execution.close()
        from execution import ExecutionError
        if isinstance(error, (ValueError, OSError, APIError, ExecutionError)):
            parser.error(str(error))
        raise
    if owned_execution is not None:
        label = '已启用内置执行器，支持配置与一键部署。'
    else:
        label = '仅配置工作台（无部署执行能力）。'
    print(label + '使用以下链接直接访问：', flush=True)
    port = server.server_port
    if args.host in ('0.0.0.0', '::'):
        lan_ip = detect_host_ip()
        print('  内网访问: http://%s:%s/' % (lan_ip or '<本机IP>', port), flush=True)
        print('  本机回环: http://127.0.0.1:%s/' % port, flush=True)
    elif args.host in ('127.0.0.1', 'localhost', '::1'):
        print('http://127.0.0.1:%s/' % port, flush=True)
        hint = ssh_tunnel_hint(port)
        if hint:
            print(hint, flush=True)
    else:
        host_fmt = '[%s]' % args.host if ':' in args.host and not args.host.startswith('[') else args.host
        print('http://%s:%s/' % (host_fmt, port), flush=True)
    pid_file = project_root / 'runtime' / 'web.pid'
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(f'{os.getpid()}\n', encoding='utf-8')
    except OSError:
        pass
    def _shutdown(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()
    try:
        signal.signal(signal.SIGTERM, _shutdown)
    except ValueError:
        pass
    try:
        server.serve_forever(poll_interval=.25)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if pid_file.is_file() and pid_file.read_text(encoding='utf-8').strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass
        server.server_close()
        if owned_execution is not None:
            owned_execution.close()


if __name__ == '__main__':
    main()
