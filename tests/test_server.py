"""HTTP contract tests for the local workbench (no CLI execution)."""
import base64
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'web'))

import config_model  # noqa: E402
import execution  # noqa: E402
import server  # noqa: E402


class HTTPCase(unittest.TestCase):
    def call(self, path, method='GET', body=None):
        data = None if body is None else json.dumps(body).encode('utf-8')
        request = urllib.request.Request('http://127.0.0.1:%d%s' % (self.port, path), data=data, method=method)
        if body is not None:
            request.add_header('Content-Type', 'application/json')
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode('utf-8'))


class ServerContractTests(HTTPCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.make_server(ROOT, 0)
        cls.port = cls.httpd.server_port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def test_schema_exposes_credential_metadata_and_vrrp(self):
        status, payload = self.call('/api/schema')
        self.assertEqual(status, 200)
        keys = {field['key'] for field in payload['schema']['settings']}
        self.assertIn('HARBOR_VRRP_ID', keys)
        self.assertEqual(payload['schema']['credentials']['harbor']['required'], True)
        self.assertIn('node', payload['schema']['credentials'])

    def test_export_without_passwords_and_with_explicit_opt_in(self):
        config = config_model.default_config()
        config['nodes'][0]['password_env'] = 'NODE1_PASSWORD'
        name = config['nodes'][0]['name']
        status, payload = self.call('/api/export', 'POST', {'config': config})
        self.assertEqual(status, 200)
        self.assertNotIn('HARBOR_PASSWORD=', payload['text'])
        status, payload = self.call('/api/export', 'POST', {
            'config': config,
            'credentials': {'harbor': 'Abcdef123456', 'node:' + name: 'pw'},
            'include_credentials': True})
        self.assertEqual(status, 200)
        self.assertIn("HARBOR_PASSWORD='Abcdef123456'", payload['text'])
        self.assertIn("NODE1_PASSWORD='pw'", payload['text'])

    def test_export_rejects_unknown_request_fields(self):
        config = config_model.default_config()
        status, payload = self.call('/api/export', 'POST', {'config': config, 'unexpected': 1})
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], 'invalid_request')

    def test_import_rejects_password_values(self):
        status, payload = self.call('/api/import', 'POST', {'text': "HARBOR_PASSWORD='secret'\nNODES=''\n"})
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], 'invalid_config')

    def test_requests_without_token_or_origin_succeed(self):
        request = urllib.request.Request('http://127.0.0.1:%d/api/schema' % self.port)
        request.add_header('Host', '192.168.10.150:%d' % self.port)
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read().decode('utf-8'))
            self.assertIn('schema', payload)
        status, exported = self.call('/api/export', 'POST', {'config': config_model.default_config()})
        self.assertEqual(status, 200)
        self.assertIn('NODES=', exported['text'])
        self.assertFalse(hasattr(server, 'DraftStore'))


class FakeExecution:
    def __init__(self):
        self.calls = []

    def request(self, operation, body=None):
        self.calls.append((operation, body))
        if operation == 'capabilities':
            return {'enabled': True, 'operation': 'all', 'fresh_install_only': False,
                    'recovery_required': False,
                    'stop_mode': 'stage-boundary', 'confirmation': 'acknowledgement'}
        if operation == 'submit':
            return {'id': body['request_id'], 'state': 'queued'}
        if operation == 'ledger':
            return {'filename': 'environment-ledger.xlsx',
                    'data': base64.b64encode(b'PK-ledger-test').decode('ascii')}
        if operation == 'ledger_html':
            return {'filename': 'k8s_harbor_deployment_inventory.html',
                    'data': base64.b64encode(b'<html><body>ledger</body></html>').decode('ascii')}
        if operation == 'clear_recovery':
            return {'enabled': True, 'recovery_required': False}
        if operation == 'clear_claim':
            return {'ok': True, 'cluster_name': body['cluster_name'], 'cleared_claim': True, 'cleared_prepare_started': False}
        if operation == 'resume':
            return {'id': body['request_id'], 'state': 'queued', 'stage': 'resume', 'resumed_from': body['id']}
        if operation == 'artifact_sha256':
            return {'sha256': 'a' * 64, 'bytes': 12, 'path': body['path']}
        if operation == 'probe_nodes':
            return {'ok': True, 'exit_code': 0, 'nodes': [{'name': 'node1', 'status': 'passed', 'arch': 'amd64', 'os_package': 'ubuntu-24.04-debs', 'conflicts': []}], 'global_errors': []}
        if operation == 'clusters':
            return {'clusters': [{'cluster_name': 'prod', 'expandable': True}]}
        if operation == 'expand_workers':
            return {'id': body['request_id'], 'state': 'queued', 'stage': 'add-workers'}
        return {'enabled': True}


class ExecutionSubmitContractTests(HTTPCase):
    """The HTTP submit body must match the page payload and ExecutionService."""

    @classmethod
    def setUpClass(cls):
        cls.execution = FakeExecution()
        cls.httpd = server.make_server(ROOT, 0, execution=cls.execution)
        cls.port = cls.httpd.server_port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def payload(self, **overrides):
        body = {'request_id': str(uuid.uuid4()), 'plan_id': 'plan-1',
                'config_sha256': 'a' * 64, 'acknowledged': True,
                'credentials': {'harbor': 'Abcdef123456'}, 'debug': True}
        body.update(overrides)
        return body

    def test_submit_passes_acknowledged_and_debug_to_executor(self):
        body = self.payload()
        status, payload = self.call('/api/jobs', 'POST', body)
        self.assertEqual(status, 200)
        self.assertEqual(payload['id'], body['request_id'])
        operation, forwarded = self.execution.calls[-1]
        self.assertEqual(operation, 'submit')
        self.assertIs(forwarded['acknowledged'], True)
        self.assertIs(forwarded['debug'], True)
        self.assertNotIn('confirmation', forwarded)

    def test_submit_rejects_legacy_confirmation_body(self):
        body = self.payload()
        body.pop('acknowledged')
        body.pop('debug')
        body['confirmation'] = '我确认部署'
        status, payload = self.call('/api/jobs', 'POST', body)
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], 'invalid_request')

    def test_execution_reports_enabled(self):
        status, payload = self.call('/api/execution')
        self.assertEqual(status, 200)
        self.assertTrue(payload['enabled'])

    def test_preview_forwards_requested_stage(self):
        config = config_model.default_config()
        status, payload = self.call('/api/jobs/preview', 'POST', {'config': config, 'stage': 'prepare'})
        self.assertEqual(status, 200)
        operation, forwarded = self.execution.calls[-1]
        self.assertEqual(operation, 'preview')
        self.assertEqual(forwarded['stage'], 'prepare')

    def test_submit_forwards_requested_stage(self):
        body = self.payload(stage='harbor')
        status, payload = self.call('/api/jobs', 'POST', body)
        self.assertEqual(status, 200)
        operation, forwarded = self.execution.calls[-1]
        self.assertEqual(operation, 'submit')
        self.assertEqual(forwarded['stage'], 'harbor')

    def test_artifact_sha256_endpoint_requires_executor_and_valid_body(self):
        status, payload = self.call('/api/execution/artifact-sha256', 'POST', {'path': '/tmp/artifact.tgz'})
        self.assertEqual(status, 200)
        self.assertEqual(payload['sha256'], 'a' * 64)
        status, payload = self.call('/api/execution/artifact-sha256', 'POST', {'path': 1})
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], 'invalid_path')

    def test_artifact_sha256_endpoint_without_executor_is_not_silently_successful(self):
        httpd = server.make_server(ROOT, 0)
        port = httpd.server_port
        thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request('http://127.0.0.1:%d/api/execution/artifact-sha256' % port,
                                             data=b'{"path":"/tmp/a.tgz"}', method='POST')
            request.add_header('Content-Type', 'application/json')
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=10)
            self.assertEqual(caught.exception.code, 404)
        finally:
            httpd.shutdown(); httpd.server_close(); thread.join(timeout=5)

    def test_ledger_download_is_binary_and_named(self):
        request = urllib.request.Request('http://127.0.0.1:%d/api/ledger' % self.port)
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(),
                             'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            self.assertIn('environment-ledger.xlsx', response.headers.get('Content-Disposition', ''))
            self.assertEqual(response.read(), b'PK-ledger-test')

    def test_probe_clusters_and_expand_workers_routes(self):
        config = config_model.default_config()
        status, payload = self.call('/api/execution/probe-nodes', 'POST', {'config': config, 'credentials': {}})
        self.assertEqual(status, 200)
        self.assertTrue(payload['ok'])
        status, payload = self.call('/api/execution/clusters')
        self.assertEqual(status, 200)
        self.assertEqual(payload['clusters'][0]['cluster_name'], 'prod')
        status, payload = self.call('/api/execution/expand-workers', 'POST', {
            'request_id': str(uuid.uuid4()), 'cluster_name': 'prod',
            'new_nodes': [config['nodes'][0]], 'credentials': {}, 'debug': False,
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload['stage'], 'add-workers')

    def test_ledger_html_clear_recovery_clear_claim_and_resume_routes(self):
        status, schema_payload = self.call('/api/schema')
        self.assertEqual(status, 200)
        self.assertIn('host_ip', schema_payload['suggestions'])
        self.assertIsInstance(schema_payload['suggestions']['work_root_on_root_fs'], bool)

        request = urllib.request.Request('http://127.0.0.1:%d/api/ledger/html' % self.port)
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), 'text/html')
            csp = response.headers.get('Content-Security-Policy', '')
            self.assertIn("style-src 'unsafe-inline'", csp)
            self.assertNotIn('script-src', csp)
            self.assertIn('<html><body>ledger</body></html>', response.read().decode('utf-8'))

        status, payload = self.call('/api/execution/clear-recovery', 'POST', {'acknowledged': True})
        self.assertEqual(status, 200)
        self.assertFalse(payload['recovery_required'])

        status, _bad = self.call('/api/execution/clear-recovery', 'POST', {'acknowledged': 'yes'})
        self.assertEqual(status, 400)

        status, payload = self.call('/api/execution/clear-claim', 'POST', {'cluster_name': 'prod'})
        self.assertEqual(status, 200)
        self.assertTrue(payload['cleared_claim'])
        status, payload = self.call('/api/execution/clear-claim', 'POST', {'cluster_name': 123})
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], 'invalid_cluster')

        orig_id = str(uuid.uuid4())
        req_id = str(uuid.uuid4())
        status, payload = self.call('/api/jobs/%s/resume' % orig_id, 'POST', {
            'request_id': req_id, 'credentials': {'harbor': 'Harbor@123456'}, 'debug': True,
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload['stage'], 'resume')
        self.assertEqual(payload['resumed_from'], orig_id)
        operation, forwarded = self.execution.calls[-1]
        self.assertEqual(operation, 'resume')
        self.assertEqual(forwarded['id'], orig_id)
        self.assertTrue(forwarded['debug'])
        self.assertFalse(forwarded['force_resume'])

        cfg = config_model.default_config()
        status, payload = self.call('/api/jobs/%s/resume' % orig_id, 'POST', {
            'request_id': str(uuid.uuid4()), 'credentials': {}, 'debug': False,
            'config': cfg,
        })
        self.assertEqual(status, 200)
        _, forwarded_cfg = self.execution.calls[-1]
        self.assertIn('config', forwarded_cfg)
        self.assertTrue(forwarded_cfg['force_resume'])

        status, bad_resume = self.call('/api/jobs/%s/resume' % orig_id, 'POST', {
            'request_id': str(uuid.uuid4()), 'credentials': {}, 'debug': False,
            'force_resume': 'yes',
        })
        self.assertEqual(status, 400)
        self.assertEqual(bad_resume['error']['code'], 'invalid_request')

    def test_reset_and_redeploy_routes_validate_body_and_forward(self):
        bad_reset = {'request_id': str(uuid.uuid4()), 'cluster_name': 'prod', 'credentials': {}, 'debug': False}
        status, payload = self.call('/api/execution/reset-cluster', 'POST', bad_reset)
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], 'invalid_request')

        ok_reset = {
            'request_id': str(uuid.uuid4()), 'cluster_name': 'prod',
            'confirm_cluster': 'prod', 'purge_etcd': True, 'credentials': {}, 'debug': False,
        }
        status, payload = self.call('/api/execution/reset-cluster', 'POST', ok_reset)
        self.assertEqual(status, 200)
        self.assertEqual(self.execution.calls[-1][0], 'reset_cluster')

        ok_redeploy = {
            'request_id': str(uuid.uuid4()), 'cluster_name': 'prod',
            'confirm_cluster': 'prod', 'kube_version': 'v1.34.11', 'credentials': {}, 'debug': False,
        }
        status, payload = self.call('/api/execution/redeploy-cluster', 'POST', ok_redeploy)
        self.assertEqual(status, 200)
        self.assertEqual(self.execution.calls[-1][0], 'redeploy_cluster')


class WebUserIdentityTests(unittest.TestCase):
    def test_server_main_requires_root_for_execution_and_supports_config_only(self):
        fake_server = mock.MagicMock()
        fake_server.server_port = 8765
        service_inst = mock.MagicMock()
        stdout = io.StringIO()
        with mock.patch.object(server.os, 'getuid', return_value=0), \
             mock.patch.object(execution, 'ExecutionService', return_value=service_inst) as svc_cls, \
             mock.patch.object(server, 'make_server', return_value=fake_server) as make_srv, \
             mock.patch.object(server, 'detect_host_ip', return_value='192.168.10.150'), \
             mock.patch.object(server.signal, 'signal'), \
             mock.patch.object(sys, 'argv', ['server.py']), \
             mock.patch('sys.stdout', stdout):
            server.main()
        svc_cls.assert_called_once_with(
            str(ROOT), str(ROOT / 'runtime' / 'web-executor'), str(ROOT / 'runtime' / 'work'),
            allowed_uid=0, trusted_uid=0,
        )
        make_srv.assert_called_once_with(ROOT, 8765, execution=service_inst, host='0.0.0.0')
        service_inst.close.assert_called_once()
        fake_server.server_close.assert_called_once()
        self.assertIn('http://192.168.10.150:8765/', stdout.getvalue())
        self.assertIn('http://127.0.0.1:8765/', stdout.getvalue())
        self.assertNotIn('#token=', stdout.getvalue())

        stdout = io.StringIO()
        with mock.patch.object(server.os, 'getuid', return_value=0), \
             mock.patch.object(execution, 'ExecutionService') as svc_cls, \
             mock.patch.object(server, 'make_server', return_value=fake_server) as make_srv, \
             mock.patch.object(server, 'detect_host_ip', return_value=''), \
             mock.patch.object(server.signal, 'signal'), \
             mock.patch.object(sys, 'argv', ['server.py', '--config-only', '--host', '127.0.0.1']), \
             mock.patch('sys.stdout', stdout):
            server.main()
        svc_cls.assert_not_called()
        make_srv.assert_called_once_with(ROOT, 8765, execution=None, host='127.0.0.1')

        stderr = io.StringIO()
        with mock.patch.object(server.os, 'getuid', return_value=1000), \
             mock.patch.object(execution, 'ExecutionService') as svc_cls, \
             mock.patch.object(sys, 'argv', ['server.py']), \
             mock.patch('sys.stderr', stderr):
            with self.assertRaises(SystemExit) as caught:
                server.main()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn('需要 root 权限', stderr.getvalue())
        svc_cls.assert_not_called()

        stdout = io.StringIO()
        with mock.patch.object(server.os, 'getuid', return_value=1000), \
             mock.patch.object(execution, 'ExecutionService') as svc_cls, \
             mock.patch.object(server, 'make_server', return_value=fake_server) as make_srv, \
             mock.patch.object(server, 'detect_host_ip', return_value='192.168.10.150'), \
             mock.patch.object(server.signal, 'signal'), \
             mock.patch.object(sys, 'argv', ['server.py', '--config-only']), \
             mock.patch('sys.stdout', stdout):
            server.main()
        svc_cls.assert_not_called()
        make_srv.assert_called_once_with(ROOT, 8765, execution=None, host='0.0.0.0')


class LanBindingAndInProcessExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='rise-web-lan-', dir='/tmp')
        project = Path(cls.tmp) / 'project'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'fake-artifact')
        cls.external_artifact = Path(cls.tmp) / 'outside.tgz'
        cls.external_artifact.write_bytes(b'outside-bytes')
        cls.service = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(Path(cls.tmp) / 'exec-data'),
            work_root=str(Path(cls.tmp) / 'exec-work'),
            allowed_uid=0,
            runner=lambda *a: 0,
            trusted_uid=os.getuid(),
        )
        cls.httpd = server.make_server(project, 0, execution=cls.service, host='0.0.0.0')
        cls.port = cls.httpd.server_port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.service.close()
        shutil.rmtree(cls.tmp, True)

    def _request(self, path, method='GET', body=None, host_header=None, origin=None, sec_fetch_site=None):
        data = None if body is None else json.dumps(body).encode('utf-8')
        req = urllib.request.Request('http://127.0.0.1:%d%s' % (self.port, path), data=data, method=method)
        req.add_header('Host', host_header or ('192.168.10.150:%d' % self.port))
        if body is not None:
            req.add_header('Content-Type', 'application/json')
        if origin:
            req.add_header('Origin', origin)
        if sec_fetch_site:
            req.add_header('Sec-Fetch-Site', sec_fetch_site)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode('utf-8'))
            finally:
                err.close()

    def test_lan_host_and_zero_token_cross_origin_succeed(self):
        status, payload = self._request('/api/schema')
        self.assertEqual(status, 200)
        self.assertIn('schema', payload)
        status, payload = self._request(
            '/api/export', 'POST', {'config': config_model.default_config()},
            origin='http://other.example:%d' % self.port, sec_fetch_site='cross-site',
        )
        self.assertEqual(status, 200)
        self.assertIn('NODES=', payload['text'])

    def test_in_process_execution_capabilities_and_arbitrary_artifact(self):
        import hashlib
        status, payload = self._request('/api/execution')
        self.assertEqual(status, 200)
        self.assertTrue(payload['enabled'])
        self.assertFalse(payload['fresh_install_only'])
        self.assertFalse(payload['recovery_required'])
        status, payload = self._request('/api/execution/artifact-sha256', 'POST', {'path': str(self.external_artifact)})
        self.assertEqual(status, 200)
        self.assertEqual(payload['sha256'], hashlib.sha256(b'outside-bytes').hexdigest())
        status, payload = self._request('/api/execution/artifact-sha256', 'POST', {'path': str(Path(self.tmp) / 'missing.tgz')})
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], 'artifact_unavailable')


if __name__ == '__main__':
    unittest.main()
