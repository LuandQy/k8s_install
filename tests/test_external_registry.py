"""Tests for external-registry generic OCI registry support across CLI, OCI /v2/, and Web."""
import base64
import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'web'))
sys.path.insert(0, str(ROOT / 'lib'))
import assets_path  # noqa: E402
import config_model  # noqa: E402
import execution  # noqa: E402


def _load_oci_registry():
    spec = importlib.util.spec_from_file_location('rise_oci_registry', str(ROOT / 'lib' / 'oci-registry.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


OCI = _load_oci_registry()


def _bash_major():
    bash = shutil.which('bash')
    if not bash:
        return 0
    proc = subprocess.run([bash, '-c', 'echo "${BASH_VERSINFO[0]:-0}"'], capture_output=True, text=True)
    try:
        return int((proc.stdout or '0').strip())
    except ValueError:
        return 0


BASH_MAJOR = _bash_major()


def _make_manifest_and_config(digest_cfg, arch='amd64'):
    cfg_bytes = json.dumps({'architecture': arch, 'os': 'linux'}).encode('utf-8')
    manifest = {
        'schemaVersion': 2,
        'mediaType': 'application/vnd.oci.image.manifest.v1+json',
        'config': {
            'mediaType': 'application/vnd.oci.image.config.v1+json',
            'size': len(cfg_bytes),
            'digest': digest_cfg,
        },
        'layers': [],
    }
    manifest_bytes = json.dumps(manifest).encode('utf-8')
    return cfg_bytes, manifest_bytes


class ParseRegistryUrlTests(unittest.TestCase):
    def test_scheme_port_omission_and_prefix_parsing(self):
        p1 = OCI.parse_registry_url('harbor.123.com/rise')
        self.assertEqual(p1['scheme'], 'https')
        self.assertFalse(p1['plain_http'])
        self.assertEqual(p1['host'], 'harbor.123.com')
        self.assertEqual(p1['port'], 443)
        self.assertEqual(p1['authority'], 'harbor.123.com')
        self.assertEqual(p1['project_prefix'], 'rise')
        self.assertEqual(p1['registry_ref'], 'harbor.123.com/rise')

        p2 = OCI.parse_registry_url('https://harbor.123.com:443/rise/')
        self.assertEqual(p2['authority'], 'harbor.123.com')
        self.assertEqual(p2['registry_ref'], 'harbor.123.com/rise')

        p3 = OCI.parse_registry_url('http://192.168.10.200:80/k8s')
        self.assertTrue(p3['plain_http'])
        self.assertTrue(p3['is_ip'])
        self.assertEqual(p3['authority'], '192.168.10.200')
        self.assertEqual(p3['registry_ref'], '192.168.10.200/k8s')

        p4 = OCI.parse_registry_url('https://reg.corp.local:8443/team/sub')
        self.assertEqual(p4['authority'], 'reg.corp.local:8443')
        self.assertEqual(p4['project_prefix'], 'team/sub')
        self.assertEqual(p4['registry_ref'], 'reg.corp.local:8443/team/sub')

    def test_invalid_urls_rejected(self):
        for bad in (
            '',
            'ftp://reg.example.com/rise',
            'https://user:pass@reg.example.com/rise',
            'https://reg.example.com/rise?tag=1',
            'https://reg.example.com/rise#frag',
            'reg.example.com:99999/rise',
            'reg.example.com/../escape',
            'reg.example.com/a//b',
        ):
            with self.assertRaises(OCI.RegistryError, msg=bad):
                OCI.parse_registry_url(bad)


class MockOCIServerTests(unittest.TestCase):
    def _start_server(self, auth_mode='none', tls=False, cert_pair=None):
        cfg_digest = 'sha256:' + ('a' * 64)
        cfg_bytes, manifest_bytes = _make_manifest_and_config(cfg_digest, arch='amd64')
        import hashlib
        real_cfg_digest = 'sha256:' + hashlib.sha256(cfg_bytes).hexdigest()
        cfg_bytes, manifest_bytes = _make_manifest_and_config(real_cfg_digest, arch='amd64')
        manifest_digest = 'sha256:' + hashlib.sha256(manifest_bytes).hexdigest()
        index_bytes = json.dumps({
            'schemaVersion': 2,
            'mediaType': 'application/vnd.oci.image.index.v1+json',
            'manifests': [{
                'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                'size': len(manifest_bytes),
                'digest': manifest_digest,
                'platform': {'architecture': 'amd64', 'os': 'linux'},
            }],
        }).encode('utf-8')
        index_digest = 'sha256:' + hashlib.sha256(index_bytes).hexdigest()

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _check_auth(self):
                if auth_mode == 'none':
                    return True
                hdr = self.headers.get('Authorization', '')
                if auth_mode == 'basic':
                    expected = 'Basic ' + base64.b64encode(b'oci:pw!').decode('ascii')
                    if hdr == expected:
                        return True
                    self.send_response(401)
                    self.send_header('WWW-Authenticate', 'Basic realm="mock"')
                    self.end_headers()
                    return False
                if auth_mode == 'bearer_public':
                    if self.path.startswith('/token'):
                        if 'scope=' not in self.path:
                            self.send_response(401)
                            self.end_headers()
                            return False
                        body = json.dumps({'token': 'pub-tok'}).encode('utf-8')
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/json')
                        self.send_header('Content-Length', str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return False
                    if hdr == 'Bearer pub-tok':
                        return True
                    scheme = 'https' if tls else 'http'
                    port = self.server.server_address[1]
                    self.send_response(401)
                    scope_part = ',scope="repository:rise/kubesphere/pause:pull"' if self.path.startswith('/v2/rise/') else ''
                    self.send_header('Docker-Distribution-Api-Version', 'registry/2.0')
                    self.send_header(
                        'WWW-Authenticate',
                        f'Bearer realm="{scheme}://127.0.0.1:{port}/token",service="harbor-registry"{scope_part}',
                    )
                    self.end_headers()
                    return False
                if auth_mode == 'bearer':
                    if self.path.startswith('/token'):
                        expected = 'Basic ' + base64.b64encode(b'oci:pw!').decode('ascii')
                        if hdr != expected:
                            self.send_response(401)
                            self.end_headers()
                            return False
                        body = json.dumps({'token': 'tok-123'}).encode('utf-8')
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/json')
                        self.send_header('Content-Length', str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return False
                    if hdr == 'Bearer tok-123':
                        return True
                    scheme = 'https' if tls else 'http'
                    port = self.server.server_address[1]
                    self.send_response(401)
                    self.send_header(
                        'WWW-Authenticate',
                        f'Bearer realm="{scheme}://127.0.0.1:{port}/token",service="mock"',
                    )
                    self.end_headers()
                    return False
                return False

            def _serve(self, head_only=False):
                if not self._check_auth():
                    return
                if self.path == '/v2/':
                    self.send_response(200)
                    self.send_header('Docker-Distribution-Api-Version', 'registry/2.0')
                    self.end_headers()
                elif self.path == '/v2/rise/kubesphere/pause/manifests/3.10':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.oci.image.index.v1+json')
                    self.send_header('Docker-Content-Digest', index_digest)
                    self.send_header('Content-Length', str(len(index_bytes)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(index_bytes)
                elif self.path == f'/v2/rise/kubesphere/pause/manifests/{manifest_digest}':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.oci.image.manifest.v1+json')
                    self.send_header('Docker-Content-Digest', manifest_digest)
                    self.send_header('Content-Length', str(len(manifest_bytes)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(manifest_bytes)
                elif self.path == f'/v2/rise/kubesphere/pause/blobs/{real_cfg_digest}':
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(cfg_bytes)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(cfg_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_GET(self):
                self._serve(head_only=False)

            def do_HEAD(self):
                self._serve(head_only=True)

        class ReusableServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        srv = ReusableServer(('127.0.0.1', 0), Handler)
        if tls and cert_pair:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=cert_pair[0], keyfile=cert_pair[1])
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        return srv, srv.server_address[1]

    def test_anonymous_and_basic_and_bearer_manifest_check(self):
        for mode, user, pw in (('none', '', ''), ('basic', 'oci', 'pw!'), ('bearer', 'oci', 'pw!')):
            srv, port = self._start_server(auth_mode=mode)
            try:
                client = OCI.OCIRegistryClient({
                    'domain': 'reg.example.test',
                    'port': port,
                    'plain_http': True,
                    'authority': f'reg.example.test:{port}',
                    'project_prefix': 'rise',
                    'resolve_ip': '127.0.0.1',
                    'username': user,
                    'password': pw,
                })
                client.check_health()
                m_res = client.verify_one(('kubesphere/pause', 'rise/kubesphere/pause', '3.10'), ['amd64'])
                self.assertEqual(m_res['repository'], 'kubesphere/pause', m_res)
                self.assertEqual(m_res['full_repository'], 'rise/kubesphere/pause', m_res)
                self.assertEqual(m_res['references'][0]['platform']['architecture'], 'amd64')
                with self.assertRaises(OCI.RegistryError):
                    client.verify_one(('kubesphere/missing', 'rise/kubesphere/missing', 'latest'), ['amd64'])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_anonymous_harbor_public_repo_bearer_and_harbor_sh_action_flag(self):
        srv, port = self._start_server(auth_mode='bearer_public')
        try:
            cfg = {
                'domain': 'reg.example.test',
                'port': port,
                'plain_http': True,
                'authority': f'reg.example.test:{port}',
                'project_prefix': 'rise',
                'resolve_ip': '127.0.0.1',
                'username': '',
                'password': '',
            }
            client = OCI.OCIRegistryClient(cfg)
            client.check_health()
            m_res = client.verify_one(('kubesphere/pause', 'rise/kubesphere/pause', '3.10'), ['amd64'])
            self.assertEqual(m_res['repository'], 'kubesphere/pause')

            if shutil.which('jq'):
                with tempfile.TemporaryDirectory() as tmp:
                    tdir = Path(tmp)
                    sel = tdir / 'selected.json'
                    sel.write_text(json.dumps(['docker.io/kubesphere/pause:3.10']), encoding='utf-8')
                    settings = tdir / 'settings.json'
                    ev = tdir / 'evidence.json'
                    settings.write_text(json.dumps({
                        **cfg,
                        'mode': 'external-registry',
                        'targets': [],
                        'arches': ['amd64'],
                        'selected_file': str(sel),
                        'evidence_file': str(ev),
                    }), encoding='utf-8')
                    for act in ('--health', '--preflight'):
                        proc = subprocess.run(
                            ['bash', str(ROOT / 'lib' / 'harbor.sh'), str(settings), act],
                            capture_output=True, text=True, check=True,
                        )
                        self.assertIn('reg.example.test', proc.stdout)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_tls_custom_ca_and_skip_verify(self):
        openssl = shutil.which('openssl')
        if not openssl:
            self.skipTest('openssl unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / 'srv.crt'
            key = Path(tmp) / 'srv.key'
            subprocess.run([
                openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                '-keyout', str(key), '-out', str(cert), '-days', '2',
                '-subj', '/CN=reg.example.test', '-addext', 'subjectAltName=DNS:reg.example.test,IP:127.0.0.1',
            ], check=True, capture_output=True)
            srv, port = self._start_server(auth_mode='none', tls=True, cert_pair=(str(cert), str(key)))
            try:
                base_cfg = {
                    'domain': 'reg.example.test',
                    'port': port,
                    'plain_http': False,
                    'authority': f'reg.example.test:{port}',
                    'project_prefix': 'rise',
                    'resolve_ip': '127.0.0.1',
                }
                # Default system CA rejects self-signed cert
                with self.assertRaises(OCI.RegistryError):
                    OCI.OCIRegistryClient(base_cfg).check_health()
                # Custom CA passes
                OCI.OCIRegistryClient({**base_cfg, 'ca_file': str(cert)}).check_health()
                # skip_tls_verify passes
                OCI.OCIRegistryClient({**base_cfg, 'skip_tls_verify': True}).check_health()
            finally:
                srv.shutdown()
                srv.server_close()


class ExternalRegistryWebModelTests(unittest.TestCase):
    def _base_ext_config(self, **overrides):
        cfg = config_model.default_config()
        cfg['settings']['COMPONENTS'] = 'k8s'
        cfg['settings']['REGISTRY_MODE'] = 'external-registry'
        cfg['settings']['EXTERNAL_REGISTRY_URL'] = 'https://harbor.123.com/rise'
        cfg['settings']['REGISTRY_USERNAME'] = ''
        cfg['settings']['REGISTRY_UPLOAD'] = True
        cfg['settings']['REGISTRY_SKIP_TLS_VERIFY'] = False
        cfg['settings']['HARBOR_CA'] = ''
        cfg['settings']['HARBOR_ADDRESS'] = ''
        cfg['settings']['ENDPOINT_TYPE'] = 'local'
        cfg['settings']['ENDPOINT_ADDRESS'] = ''
        cfg['settings']['NFS_MODE'] = 'none'
        cfg['settings']['NTP_MODE'] = 'external'
        cfg['settings']['NTP_SERVERS'] = 'pool.ntp.org'
        cfg['settings']['ARTIFACT_FILE'] = str(ROOT / 'artifact' / 'kubekey')
        cfg['nodes'] = [{
            'name': 'master1',
            'address': '192.0.2.21',
            'internal_address': '192.0.2.21',
            'user': 'root',
            'port': 22,
            'arch': 'amd64',
            'os': 'ubuntu-24.04-debs',
            'roles': ['control_plane', 'worker', 'etcd'],
            'connection': 'ssh',
            'data_path': '/data',
            'data_mode': 'existing',
            'device': '',
            'password_env': '',
        }]
        cfg['settings'].update(overrides)
        return cfg

    def test_topology_and_mutual_exclusions(self):
        cfg = self._base_ext_config()
        validated = config_model.validate_topology(cfg)
        self.assertEqual(validated['settings']['REGISTRY_MODE'], 'external-registry')

        with self.assertRaises(config_model.ModelError):
            config_model.validate_topology(self._base_ext_config(COMPONENTS='all'))
        with self.assertRaises(config_model.ModelError):
            config_model.validate_topology(self._base_ext_config(EXTERNAL_REGISTRY_URL='http://192.0.2.50:5000/k8s', HARBOR_CA='/tmp/ca.pem'))
        with self.assertRaises(config_model.ModelError):
            config_model.validate_topology(self._base_ext_config(REGISTRY_SKIP_TLS_VERIFY=True, HARBOR_CA='/tmp/ca.pem'))
        with self.assertRaises(config_model.ModelError):
            config_model.validate_topology(self._base_ext_config(EXTERNAL_REGISTRY_URL='192.0.2.50:5000/k8s', HARBOR_ADDRESS='192.0.2.60'))
        plain_http_cfg = self._base_ext_config(
            EXTERNAL_REGISTRY_URL='http://192.0.2.50:5000/k8s',
            REGISTRY_SKIP_TLS_VERIFY=False,
            HARBOR_CA='',
        )
        validated_http = config_model.validate_topology(plain_http_cfg)
        self.assertEqual(validated_http['settings']['EXTERNAL_REGISTRY_URL'], 'http://192.0.2.50:5000/k8s')

    def test_example_env_roundtrip_excludes_secrets(self):
        text = (ROOT / 'examples' / 'external-registry.env').read_text(encoding='utf-8')
        parsed = config_model.import_env(text)
        self.assertEqual(parsed['settings']['REGISTRY_MODE'], 'external-registry')
        self.assertEqual(parsed['settings']['EXTERNAL_REGISTRY_URL'], 'https://registry.example.local:5000/rise')
        self.assertEqual(parsed['settings']['REGISTRY_USERNAME'], 'oci-robot')
        self.assertTrue(parsed['settings']['REGISTRY_UPLOAD'])
        self.assertTrue(parsed['settings']['REGISTRY_SKIP_TLS_VERIFY'])
        exported = config_model.export_env(parsed)
        self.assertNotIn('HARBOR_PASSWORD', exported)
        exported_with_pw = config_model.export_env(parsed, credentials={'harbor': 'p@1'}, include_credentials=True)
        self.assertIn("HARBOR_PASSWORD='p@1'", exported_with_pw)

    def test_execution_credentials_anonymous_and_short_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            exe = execution.ExecutionService(
                project_root=ROOT,
                data_dir=root_tmp / 'exec',
                work_root=root_tmp / 'work',
                allowed_uid=os.getuid(),
                trusted_uid=os.getuid(),
            )
            # Anonymous: no harbor credential required, non-empty harbor password rejected
            anon_cfg = self._base_ext_config(REGISTRY_USERNAME='', SSH_AUTH_MODE='password')
            creds_anon = exe._credentials(anon_cfg, stage='all')
            self.assertNotIn('harbor', [c['key'] for c in creds_anon])
            plan_stub_anon = {'effective_config': anon_cfg, 'required_credentials': creds_anon}
            env_anon = exe._environment(plan_stub_anon, {'node:master1': 'sshpass'})
            self.assertNotIn('HARBOR_PASSWORD', env_anon)
            with self.assertRaises(execution.ExecutionError):
                exe._environment(plan_stub_anon, {'node:master1': 'sshpass', 'harbor': 'should-fail'})

            # Authenticated with short/symbol password: no 12-char Harbor restriction, no Harbor@123456 default
            auth_cfg = self._base_ext_config(REGISTRY_USERNAME='robot', SSH_AUTH_MODE='password')
            creds_auth = exe._credentials(auth_cfg, stage='all')
            harbor_spec = [c for c in creds_auth if c['key'] == 'harbor']
            self.assertEqual(len(harbor_spec), 1)
            self.assertTrue(harbor_spec[0]['required'])
            self.assertNotIn('default', harbor_spec[0])
            plan_stub_auth = {'effective_config': auth_cfg, 'required_credentials': creds_auth}
            env_auth = exe._environment(plan_stub_auth, {'node:master1': 'sshpass', 'harbor': 'a!1'})
            self.assertEqual(env_auth['HARBOR_PASSWORD'], 'a!1')
            with self.assertRaises(execution.ExecutionError):
                exe._environment(plan_stub_auth, {'node:master1': 'sshpass', 'harbor': ''})


class ExternalRegistryCLITests(unittest.TestCase):
    @unittest.skipIf(BASH_MAJOR < 4, 'requires Bash >= 4.4 (run on Linux)')
    def test_cli_config_check_plan_and_render_for_external_registry(self):
        env = os.environ.copy()
        env['HARBOR_PASSWORD'] = 'x!9'
        env['NONINTERACTIVE'] = 'true'
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / 'external-registry.env'
            orig = (ROOT / 'examples' / 'external-registry.env').read_text(encoding='utf-8')
            env_path.write_text(
                orig.replace('/root/delivery-v4.0.10/assets/artifact/kubekey', str(assets_path.artifact_dir(ROOT) / 'kubekey')),
                encoding='utf-8',
            )
            chk = subprocess.run(
                ['bash', str(ROOT / 'deploy.sh'), 'config-check', '--env', str(env_path), '--json'],
                env=env, capture_output=True, text=True, check=True,
            )
            data = json.loads(chk.stdout)
            self.assertTrue(data['valid'], data)
            self.assertEqual(data['config']['registry']['mode'], 'external-registry')
            self.assertEqual(data['config']['registry']['domain'], 'registry.example.local')
            self.assertEqual(data['config']['registry']['port'], 5000)

            plan = subprocess.run(
                ['bash', str(ROOT / 'deploy.sh'), 'plan', '--env', str(env_path), '--json'],
                env=env, capture_output=True, text=True, check=True,
            )
            pdata = json.loads(plan.stdout)
            self.assertNotIn('harbor-install', pdata['steps'])
            self.assertNotIn('harbor-projects', pdata['steps'])
            self.assertIn('images-import', pdata['steps'])
            self.assertIn('images-verify', pdata['steps'])
            self.assertIn('k8s-install', pdata['steps'])

            render_cmd = (
                f'set -euo pipefail; '
                f'source {str(ROOT / "lib/common.sh")}; '
                f'source {str(ROOT / "lib/images.sh")}; '
                f'source {str(ROOT / "lib/render.sh")}; '
                f'load_env {str(env_path)}; WORK_DIR={tmp}; RUN_DIR={tmp}; LIVE_RENDER=true; '
                f'render_configs; cat {tmp}/config.yaml'
            )
            r = subprocess.run(['bash', '-c', render_cmd], env=env, capture_output=True, text=True, check=True)
            self.assertIn('registry: "registry.example.local:5000/rise"', r.stdout)
            self.assertIn('username: "oci-robot"', r.stdout)
            self.assertIn('skip_tls_verify: true', r.stdout)
            self.assertNotIn('type: harbor', r.stdout)
            hs = json.loads((Path(tmp) / 'harbor-settings.json').read_text(encoding='utf-8'))
            self.assertEqual(hs['mode'], 'external-registry')
            self.assertEqual(hs['registry_ref'], 'registry.example.local:5000/rise')
            self.assertEqual(hs['username'], 'oci-robot')
            self.assertEqual(hs['password'], 'x!9')
            self.assertTrue(hs['skip_tls_verify'])

            # Legacy external-harbor must be rejected by both schema/model and CLI
            bad_env = Path(tmp) / 'legacy-external-harbor.env'
            bad_env.write_text(
                env_path.read_text(encoding='utf-8').replace('REGISTRY_MODE=external-registry', 'REGISTRY_MODE=external-harbor'),
                encoding='utf-8',
            )
            bad_chk = subprocess.run(
                ['bash', str(ROOT / 'deploy.sh'), 'config-check', '--env', str(bad_env), '--json'],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(bad_chk.returncode, 0)

    def test_external_harbor_removed_from_schema_and_model(self):
        schema_fields = {f['key']: f for f in config_model.schema()['settings']}
        self.assertEqual(schema_fields['REGISTRY_MODE']['enum'], ['harbor', 'ha-harbor', 'external-registry'])
        bad_cfg = config_model.default_config()
        bad_cfg['settings']['REGISTRY_MODE'] = 'external-harbor'
        with self.assertRaises(config_model.ModelError):
            config_model.normalize_config(bad_cfg)

    @unittest.skipIf(BASH_MAJOR < 4, 'requires Bash >= 4.4 (run on Linux)')
    def test_cli_plain_http_external_registry_allowed_while_managed_http_k8s_rejected(self):
        env = os.environ.copy()
        env.pop('HARBOR_PASSWORD', None)
        env['NONINTERACTIVE'] = 'true'
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / 'http-external-registry.env'
            orig = (ROOT / 'examples' / 'external-registry.env').read_text(encoding='utf-8')
            updated_lines = []
            for line in orig.splitlines():
                if line.startswith('ARTIFACT_DIR='):
                    updated_lines.append(f"ARTIFACT_DIR={ROOT / 'artifact' / 'kubekey'}")
                elif line.startswith('EXTERNAL_REGISTRY_URL='):
                    updated_lines.append('EXTERNAL_REGISTRY_URL=http://192.0.2.50:5000/rise')
                elif line.startswith('REGISTRY_USERNAME='):
                    updated_lines.append('REGISTRY_USERNAME=')
                elif line.startswith('REGISTRY_SKIP_TLS_VERIFY='):
                    updated_lines.append('REGISTRY_SKIP_TLS_VERIFY=false')
                elif line.startswith('HARBOR_CA='):
                    updated_lines.append('HARBOR_CA=')
                elif line.startswith('HARBOR_ADDRESS='):
                    updated_lines.append('HARBOR_ADDRESS=')
                else:
                    updated_lines.append(line)
            env_path.write_text('\n'.join(updated_lines) + '\n', encoding='utf-8')

            chk = subprocess.run(
                ['bash', str(ROOT / 'deploy.sh'), 'config-check', '--env', str(env_path), '--json'],
                env=env, capture_output=True, text=True, check=True,
            )
            data = json.loads(chk.stdout)
            self.assertTrue(data['valid'], data)
            self.assertEqual(data['config']['registry']['mode'], 'external-registry')
            self.assertEqual(data['config']['registry']['domain'], '192.0.2.50')
            self.assertEqual(data['config']['registry']['port'], 5000)

            plan = subprocess.run(
                ['bash', str(ROOT / 'deploy.sh'), 'plan', '--env', str(env_path), '--json'],
                env=env, capture_output=True, text=True, check=True,
            )
            pdata = json.loads(plan.stdout)
            self.assertNotIn('harbor-install', pdata['steps'])
            self.assertIn('k8s-install', pdata['steps'])

            render_cmd = (
                f'set -euo pipefail; '
                f'source {str(ROOT / "lib/common.sh")}; '
                f'source {str(ROOT / "lib/images.sh")}; '
                f'source {str(ROOT / "lib/render.sh")}; '
                f'load_env {str(env_path)}; WORK_DIR={tmp}; RUN_DIR={tmp}; LIVE_RENDER=true; '
                f'render_configs; cat {tmp}/config.yaml'
            )
            r = subprocess.run(['bash', '-c', render_cmd], env=env, capture_output=True, text=True, check=True)
            self.assertIn('registry: "192.0.2.50:5000/rise"', r.stdout)
            self.assertIn('plain_http: true', r.stdout)
            self.assertIn('skip_tls_verify: false', r.stdout)
            self.assertIn('ca_file: ""', r.stdout)
            hs = json.loads((Path(tmp) / 'harbor-settings.json').read_text(encoding='utf-8'))
            self.assertEqual(hs['mode'], 'external-registry')
            self.assertTrue(hs['plain_http'])
            self.assertFalse(hs['skip_tls_verify'])
            self.assertEqual(hs['registry_ref'], '192.0.2.50:5000/rise')

            managed_http_env = Path(tmp) / 'managed-http-k8s.env'
            sm_orig = (ROOT / 'examples' / 'single-master.env').read_text(encoding='utf-8')
            sm_text = sm_orig.replace('/root/delivery-v4.0.10/assets/artifact/kubekey', str(assets_path.artifact_dir(ROOT) / 'kubekey'))
            sm_text = sm_text.replace('HARBOR_HTTP=false', 'HARBOR_HTTP=true')
            managed_http_env.write_text(sm_text, encoding='utf-8')
            bad_chk = subprocess.run(
                ['bash', str(ROOT / 'deploy.sh'), 'config-check', '--env', str(managed_http_env), '--json'],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(bad_chk.returncode, 0)


if __name__ == '__main__':
    unittest.main()
