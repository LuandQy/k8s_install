"""Regression tests for the Web configuration and execution changes.

Run from the project root:  python3 -m unittest discover -s tests -v
These tests never start the HTTP server, connect to nodes, or run deploy.sh.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'web'))

import artifact_digest  # noqa: E402
import config_model  # noqa: E402
import execution  # noqa: E402
import server  # noqa: E402


class ConfigModelTests(unittest.TestCase):
    def test_vrrp_range_is_enforced(self):
        config = config_model.default_config()
        for value in (1, 31, 255):
            config['settings']['HARBOR_VRRP_ID'] = value
            self.assertEqual(config_model.normalize_config(config)['settings']['HARBOR_VRRP_ID'], value)
        for value in (0, 256, -1):
            config['settings']['HARBOR_VRRP_ID'] = value
            with self.assertRaises(config_model.ModelError):
                config_model.normalize_config(config)

    def test_export_has_no_passwords_by_default(self):
        config = config_model.default_config()
        text = config_model.export_env(config)
        self.assertNotIn('HARBOR_PASSWORD=', text)

    def test_export_credentials_only_when_requested(self):
        config = config_model.default_config()
        config['nodes'][0]['password_env'] = 'NODE1_PASSWORD'
        credentials = {'harbor': 'Abcdef123456', 'node:' + config['nodes'][0]['name']: 'node secret'}
        text = config_model.export_env(config, credentials, True)
        self.assertIn("HARBOR_PASSWORD='Abcdef123456'", text)
        self.assertIn("NODE1_PASSWORD='node secret'", text)
        self.assertNotIn('HARBOR_PASSWORD=', config_model.export_env(config, credentials, False))

    def test_removed_region_pki_and_known_hosts_fields_are_absent(self):
        config = config_model.default_config()
        text = config_model.export_env(config_model.normalize_config(config))
        for key in ('ZONE', 'PKI_ROOT_CERT', 'PKI_ROOT_KEY', 'SSH_KNOWN_HOSTS', 'SSH_KNOWN_HOSTS_SHA256'):
            self.assertNotIn(key, config['settings'])
            self.assertNotIn(key + '=', text)
            self.assertNotIn(key, {field['key'] for field in config_model.schema()['settings']})

    def test_export_rejects_unknown_credential_keys(self):
        config = config_model.default_config()
        with self.assertRaises(config_model.ModelError):
            config_model.export_env(config, {'node:unknown': 'x'}, True)

    def test_import_still_rejects_password_values(self):
        with self.assertRaises(config_model.ModelError):
            config_model.import_env("HARBOR_PASSWORD='secret'\nNODES=''\n")


class JobLogTests(unittest.TestCase):
    def test_logs_are_not_redacted(self):
        log = execution.JobLog()
        output = log.feed(b'password=supersecret token: abc\n')
        self.assertEqual(output, b'password=supersecret token: abc\n')

    def test_control_and_escape_bytes_are_removed(self):
        log = execution.JobLog()
        output = log.feed(b'\x1b[31mred\x1b[0m\x00\r\n')
        self.assertEqual(output, b'red\n')

    def test_c1_and_bidi_controls_are_removed(self):
        log = execution.JobLog()
        output = log.feed('a\u009b b\u202e c\u2066\tend\n'.encode('utf-8'))
        self.assertEqual(output.decode('utf-8'), 'a b c\tend\n')

    def test_overlong_line_is_dropped_in_one_piece(self):
        log = execution.JobLog()
        log.max_line = 16
        output = log.feed(b'x' * 40 + b'\n')
        self.assertEqual(output.decode('utf-8'), '[超长日志行已丢弃]\n')

    def test_submitted_secrets_are_exact_masked_in_job_log(self):
        log = execution.JobLog(secrets=['Harbor@Secret123', 'NodePass#99'])
        output = log.feed(b'login -p Harbor@Secret123 sshpass NodePass#99 keep=plain\n')
        text = output.decode('utf-8')
        self.assertNotIn('Harbor@Secret123', text)
        self.assertNotIn('NodePass#99', text)
        self.assertIn('login -p [REDACTED] sshpass [REDACTED] keep=plain', text)


def plan_result():
    return {'valid': True, 'schema_version': 1, 'kind': 'plan',
            'execution_authorized': False, 'live_checks_performed': False,
            'steps': ['access', 'prepare', 'deps', 'services-init', 'services-verify',
                      'harbor-install', 'harbor-projects', 'images-import', 'images-verify',
                      'k8s-install', 'node-images-verify', 'cluster-verify', 'ledger'],
            'blockers': [], 'checks_not_performed': []}


class FakeCLI:
    def run(self, operation, config):
        return plan_result()


def make_service(tmp):
    project = Path(tmp) / 'project'
    (project / 'artifact').mkdir(parents=True)
    (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
    (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'not a real archive')
    service = execution.ExecutionService(
        project_root=str(project), data_dir=str(Path(tmp) / 'executor-data'),
        work_root=str(Path(tmp) / 'executor-work'),
        allowed_uid=os.getuid(), preview_cli=FakeCLI(), runner=lambda *a: 0, trusted_uid=os.getuid())
    return service, project


class ArtifactDigestTests(unittest.TestCase):
    def test_sidecar_manifest_and_explicit_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            artifact = project / 'artifact' / 'kubekey-artifact.tgz'
            artifact.parent.mkdir()
            artifact.write_bytes(b'x')
            sidecar = Path(str(artifact) + '.sha256')
            sidecar.write_text('b' * 64 + '  kubekey-artifact.tgz\n', encoding='utf-8')
            self.assertEqual(artifact_digest.resolve(project, str(artifact)), 'b' * 64)
            sidecar.unlink()
            (project / 'artifact' / 'SHA256SUMS').write_text('c' * 64 + '  kubekey-artifact.tgz\n', encoding='utf-8')
            self.assertEqual(artifact_digest.resolve(project, str(artifact)), 'c' * 64)
            self.assertEqual(artifact_digest.resolve(project, str(artifact), 'd' * 64), 'd' * 64)
            self.assertEqual(artifact_digest.resolve(project, str(project / '..' / 'outside')), '')


class ExecutionPreviewTests(unittest.TestCase):
    def setUp(self):
        # The workspace is private to this user, so the execution service can
        # treat it as a protected root without touching the real project.
        base = ROOT / '.test-tmp'
        base.mkdir(mode=0o700, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix='rise-web-test-', dir=str(base))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def config(self, project):
        config = config_model.default_config()
        settings = config['settings']
        settings['CLUSTER_NAME'] = 'test-cluster'
        settings['ARTIFACT_FILE'] = str(project / 'artifact' / 'kubekey-artifact.tgz')
        settings['ARTIFACT_SHA256'] = 'a' * 64
        settings['DEPS_MODE'] = 'bundle'
        settings['STATE_DIR'] = ''
        node = config['nodes'][0]
        node['name'] = 'node1'
        node['address'] = '192.0.2.10'
        node['internal_address'] = '192.0.2.10'
        node['connection'] = 'local'
        node['data_mode'] = 'native'
        node['password_env'] = ''
        return config

    def test_stage_preview_credentials_are_scoped(self):
        service, project = make_service(self.tmp)
        try:
            config = self.config(project)
            prepare = service.preview(config, 'prepare')
            self.assertEqual(prepare['stage'], 'prepare')
            self.assertNotIn('harbor', [item['key'] for item in prepare['required_credentials']])
            harbor = service.preview(config, 'harbor')
            self.assertEqual(harbor['stage'], 'harbor')
            self.assertIn('harbor', [item['key'] for item in harbor['required_credentials']])
            with self.assertRaises(execution.ExecutionError):
                service.preview(config, 'unknown')
        finally:
            service.close()

    def test_prepare_submit_keeps_requested_stage_and_skips_harbor_requirement(self):
        service, project = make_service(self.tmp)
        try:
            config = self.config(project)
            plan = service.preview(config, 'prepare')
            body = {'request_id': str(uuid.uuid4()), 'plan_id': plan['plan_id'],
                    'config_sha256': plan['config_sha256'], 'acknowledged': True,
                    'credentials': {}, 'debug': False, 'stage': 'prepare'}
            job = service.submit(body)
            self.assertEqual(job['stage'], 'prepare')
            self.assertEqual(job['operation'], 'prepare')
        finally:
            service.close()

    def test_effective_auto_fills_artifact_sha_from_sidecar_or_manifest(self):
        service, project = make_service(self.tmp)
        try:
            artifact = project / 'artifact' / 'kubekey-artifact.tgz'
            config = self.config(project)
            config['settings']['ARTIFACT_SHA256'] = ''
            (project / 'artifact' / 'SHA256SUMS').write_text(
                'c' * 64 + '  ./kubekey-artifact.tgz\n', encoding='utf-8')
            effective = service._effective(config)
            self.assertEqual(effective['settings']['ARTIFACT_SHA256'], 'c' * 64)
            sidecar = Path(str(artifact) + '.sha256')
            sidecar.write_text('d' * 64 + '\n', encoding='utf-8')
            effective = service._effective(config)
            self.assertEqual(effective['settings']['ARTIFACT_SHA256'], 'd' * 64)
        finally:
            service.close()

    def test_preview_returns_actions_changes_and_checkbox_acknowledgement(self):
        service, project = make_service(self.tmp)
        try:
            preview = service.preview(self.config(project))
            # Verify real ReadOnlyCLI nested envelope {'valid': True, 'result': {'steps': [...]}}
            service.preview_cli = type('NestedCLI', (), {
                'run': lambda _self, _op, _cfg: {'valid': True, 'result': plan_result(), 'errors': []},
            })()
            nested_preview = service.preview(self.config(project))
        finally:
            service.close()
        self.assertNotIn('confirmation', preview)
        self.assertEqual(preview['acknowledgement']['required'], True)
        self.assertTrue(preview['acknowledgement']['label'])
        self.assertTrue(any('deploy.sh all' in item for item in preview['actions']))
        self.assertTrue(any('access' in item and 'k8s-install' in item for item in nested_preview['actions']))
        self.assertTrue(any(item['key'] == 'CLUSTER_NAME' for item in preview['changes']))
        self.assertTrue(any('STATE_DIR' in item for item in preview['actions']))

        detail, cleanable = execution._classify_node_conflicts(
            ['运行中的服务:docker', '缺少默认路由:K8s节点无default路由'],
        )
        self.assertEqual(cleanable, [])
        self.assertTrue(any('缺少默认路由' in item['text'] and item['category'] == 'hard' for item in detail))

    def test_submit_requires_acknowledgement(self):
        service, project = make_service(self.tmp)
        try:
            with self.assertRaises(execution.ExecutionError) as caught:
                service.submit({'request_id': str(uuid.uuid4()), 'plan_id': 'missing',
                                'config_sha256': 'b' * 64, 'acknowledged': False,
                                'credentials': {}, 'debug': False})
            self.assertEqual(caught.exception.code, 'acknowledgement_required')
        finally:
            service.close()

    def test_submit_with_acknowledgement_runs_fake_cli_and_keeps_debug(self):
        service, project = make_service(self.tmp)
        try:
            preview = service.preview(self.config(project))
            job = service.submit({
                'request_id': str(uuid.uuid4()),
                'plan_id': preview['plan_id'],
                'config_sha256': preview['config_sha256'],
                'acknowledged': True,
                'credentials': {'harbor': 'Abcdef123456'},
                'debug': True,
            })
            for thread in service.threads.values():
                thread.join(timeout=10)
            self.assertEqual(job['debug'], True)
            self.assertEqual(service.jobs[job['id']]['state'], 'succeeded')
            self.assertTrue(Path(job['config_path']).is_file())
            self.assertNotIn('HARBOR_PASSWORD', Path(job['config_path']).read_text(encoding='utf-8'))
        finally:
            service.close()

    def test_ssh_password_mode_requires_node_credentials(self):
        service, project = make_service(self.tmp)
        try:
            config = self.config(project)
            node = config['nodes'][0]
            node['connection'] = 'ssh'
            node['user'] = 'root'
            node['port'] = 22
            node['password_env'] = 'NODE1_PASSWORD'
            config['settings']['SSH_AUTH_MODE'] = 'password'
            preview = service.preview(config)
            specs = {item['key']: item for item in preview['required_credentials']}
            self.assertTrue(specs['node:node1']['required'])
            with self.assertRaises(execution.ExecutionError) as caught:
                service.submit({
                    'request_id': str(uuid.uuid4()),
                    'plan_id': preview['plan_id'],
                    'config_sha256': preview['config_sha256'],
                    'acknowledged': True,
                    'credentials': {'harbor': 'Abcdef123456'},
                    'debug': False,
                })
            self.assertEqual(caught.exception.code, 'missing_credentials')
        finally:
            service.close()

    def test_local_node_environment_has_sbin_tools(self):
        service, _project = make_service(self.tmp)
        try:
            plan = {'required_credentials': [{'key': 'harbor', 'required': True}],
                    'effective_config': {'nodes': [{'name': 'node1', 'connection': 'local', 'password_env': ''}]}}
            env = service._environment(plan, {'harbor': 'Abcdef123456'})
        finally:
            service.close()
        parts = env['PATH'].split(':')
        self.assertIn('/usr/sbin', parts)
        self.assertIn('/sbin', parts)

    def test_harbor_password_defaults_and_custom_override_in_executor(self):
        self.assertEqual(config_model.schema()['credentials']['harbor']['default'], 'Harbor@123456')
        service, project = make_service(self.tmp)
        try:
            plan = {'required_credentials': [{'key': 'harbor', 'required': True}],
                    'effective_config': {'nodes': [{'name': 'node1', 'connection': 'local', 'password_env': ''}]}}
            env_omitted = service._environment(plan, {})
            self.assertEqual(env_omitted['HARBOR_PASSWORD'], 'Harbor@123456')
            env_empty = service._environment(plan, {'harbor': ''})
            self.assertEqual(env_empty['HARBOR_PASSWORD'], 'Harbor@123456')
            env_custom = service._environment(plan, {'harbor': 'CustomPass@2026'})
            self.assertEqual(env_custom['HARBOR_PASSWORD'], 'CustomPass@2026')
            with self.assertRaises(execution.ExecutionError) as bad_err:
                service._environment(plan, {'harbor': 'short'})
            self.assertEqual(bad_err.exception.code, 'invalid_credentials')

            # Default export never leaks HARBOR_PASSWORD
            cfg = self.config(project)
            self.assertNotIn('HARBOR_PASSWORD=', config_model.export_env(cfg))

            # expand_workers with empty harbor credential falls back to Harbor@123456
            state_dir = service.cluster_dir / 'default-pw-cluster' / 'state'
            receipt_dir = service.cluster_dir / 'default-pw-cluster' / 'state.deployment'
            state_dir.mkdir(parents=True)
            receipt_dir.mkdir(parents=True)
            cfg['settings']['CLUSTER_NAME'] = 'default-pw-cluster'
            (state_dir / 'cluster.env').write_text(config_model.export_env(cfg), encoding='utf-8')
            (receipt_dir / 'status').write_text('complete\n', encoding='utf-8')

            ok_worker = dict(cfg['nodes'][0], name='worker2', address='192.0.2.31',
                             internal_address='192.0.2.31', roles=['worker'], connection='ssh')
            job = service.expand_workers({
                'request_id': str(uuid.uuid4()), 'cluster_name': 'default-pw-cluster',
                'state_dir': str(state_dir), 'new_nodes': [ok_worker],
                'credentials': {'node:worker2': 'WorkerPass123!'}, 'debug': False,
            })
            service.threads[job['id']].join(timeout=10)
            self.assertEqual(service.jobs[job['id']]['state'], 'succeeded')
        finally:
            service.close()

    def test_ha_harbor_preview_and_submit_succeeds(self):
        service, project = make_service(self.tmp)
        try:
            config = self.config(project)
            config['settings']['REGISTRY_MODE'] = 'ha-harbor'
            config['settings']['HARBOR_VIP'] = '192.0.2.200'
            config['settings']['HARBOR_VRRP_ID'] = 42
            preview = service.preview(config)
            self.assertTrue(any('HA Harbor' in item for item in preview['warnings']))
            job = service.submit({'request_id': str(uuid.uuid4()), 'plan_id': preview['plan_id'],
                                  'config_sha256': preview['config_sha256'], 'acknowledged': True,
                                  'credentials': {'harbor': 'Abcdef123456'}, 'debug': False})
            service.threads[job['id']].join(timeout=10)
            self.assertEqual(service.jobs[job['id']]['state'], 'succeeded')
        finally:
            service.close()

    def test_artifact_sha256_supports_arbitrary_file_and_symlinks(self):
        service, project = make_service(self.tmp)
        try:
            artifact = project / 'artifact' / 'kubekey-artifact.tgz'
            artifact.write_bytes(b'artifact-bytes')
            outside = Path(self.tmp) / 'outside.tgz'
            outside.write_bytes(b'outside-bytes')
            symlink = Path(self.tmp) / 'outside-link.tgz'
            symlink.symlink_to(outside)

            result = service.artifact_sha256(str(artifact))
            self.assertEqual(result['sha256'], hashlib.sha256(b'artifact-bytes').hexdigest())
            self.assertEqual(result['bytes'], len(b'artifact-bytes'))

            outside_res = service.artifact_sha256(str(outside))
            self.assertEqual(outside_res['sha256'], hashlib.sha256(b'outside-bytes').hexdigest())
            link_res = service.artifact_sha256(str(symlink))
            self.assertEqual(link_res['sha256'], hashlib.sha256(b'outside-bytes').hexdigest())

            cfg = self.config(project)
            cfg['settings']['ARTIFACT_FILE'] = str(symlink)
            cfg['settings']['ARTIFACT_SHA256'] = ''
            preview = service.preview(cfg)
            self.assertEqual(preview['effective_config']['settings']['ARTIFACT_SHA256'],
                             hashlib.sha256(b'outside-bytes').hexdigest())

            for bad_path, expected_code in (
                (str(project / '..' / 'outside.tgz'), 'invalid_path'),
                (str(Path(self.tmp) / 'missing.tgz'), 'artifact_unavailable'),
                (str(Path(self.tmp)), 'artifact_not_regular'),
            ):
                with self.assertRaises(execution.ExecutionError) as caught:
                    service.artifact_sha256(bad_path)
                self.assertEqual(caught.exception.code, expected_code)
        finally:
            service.close()

    def test_capabilities_advertise_acknowledgement_and_log_levels(self):
        service, _project = make_service(self.tmp)
        try:
            capabilities = service.capabilities()
        finally:
            service.close()
        self.assertEqual(capabilities['confirmation'], 'acknowledgement')
        self.assertEqual(capabilities['log_levels'], ['info', 'debug'])
        self.assertFalse(capabilities['fresh_install_only'])
        self.assertFalse(capabilities['recovery_required'])

    def test_staged_continuation_guards_config_drift_and_completed_cluster(self):
        service, project = make_service(self.tmp)
        try:
            config = self.config(project)
            prep = service.preview(config, 'prepare')
            j1 = service.submit({
                'request_id': str(uuid.uuid4()), 'plan_id': prep['plan_id'],
                'config_sha256': prep['config_sha256'], 'acknowledged': True,
                'credentials': {}, 'debug': False, 'stage': 'prepare',
            })
            service.threads[j1['id']].join(timeout=10)
            self.assertEqual(service.jobs[j1['id']]['state'], 'succeeded')

            # Mutated config for the same cluster_name must be rejected
            mutated = self.config(project)
            mutated['settings']['K8S_DOMAIN'] = 'drifted.rise.io'
            harbor_drifted = service.preview(mutated, 'harbor')
            with self.assertRaises(execution.ExecutionError) as drift_err:
                service.submit({
                    'request_id': str(uuid.uuid4()), 'plan_id': harbor_drifted['plan_id'],
                    'config_sha256': harbor_drifted['config_sha256'], 'acknowledged': True,
                    'credentials': {'harbor': 'Abcdef123456'}, 'debug': False, 'stage': 'harbor',
                })
            self.assertIn(drift_err.exception.code, ('config_changed_between_stages', 'cluster_claimed'))

            # Unchanged config progresses cleanly through harbor -> k8s
            harbor_ok = service.preview(config, 'harbor')
            j2 = service.submit({
                'request_id': str(uuid.uuid4()), 'plan_id': harbor_ok['plan_id'],
                'config_sha256': harbor_ok['config_sha256'], 'acknowledged': True,
                'credentials': {'harbor': 'Abcdef123456'}, 'debug': False, 'stage': 'harbor',
            })
            service.threads[j2['id']].join(timeout=10)
            self.assertEqual(service.jobs[j2['id']]['state'], 'succeeded')

            k8s_ok = service.preview(config, 'k8s')
            j3 = service.submit({
                'request_id': str(uuid.uuid4()), 'plan_id': k8s_ok['plan_id'],
                'config_sha256': k8s_ok['config_sha256'], 'acknowledged': True,
                'credentials': {'harbor': 'Abcdef123456'}, 'debug': False, 'stage': 'k8s',
            })
            service.threads[j3['id']].join(timeout=10)
            self.assertEqual(service.jobs[j3['id']]['state'], 'succeeded')

            # Once k8s stage succeeded, re-running fresh-install stages on the same cluster is rejected
            replay = service.preview(config, 'prepare')
            with self.assertRaises(execution.ExecutionError) as replay_err:
                service.submit({
                    'request_id': str(uuid.uuid4()), 'plan_id': replay['plan_id'],
                    'config_sha256': replay['config_sha256'], 'acknowledged': True,
                    'credentials': {}, 'debug': False, 'stage': 'prepare',
                })
            self.assertEqual(replay_err.exception.code, 'cluster_claimed')
        finally:
            service.close()

    def test_execution_masks_submitted_credentials_and_retains_head_and_tail_over_max_log(self):
        def noisy_runner(job, env, emit):
            emit(('HEAD-START secret=%s\n' % env.get('HARBOR_PASSWORD', '')).encode('utf-8'))
            chunk = ('middle-padding-' + ('m' * 1000) + '\n').encode('utf-8')
            for _ in range(5200):
                emit(chunk)
            emit(b'TAIL-FINAL-ERROR: kubeadm join timeout\n')
            return 1

        project = Path(self.tmp) / 'project'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'executor-data'),
            work_root=str(Path(self.tmp) / 'executor-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=noisy_runner, trusted_uid=os.getuid())
        try:
            config = self.config(project)
            preview = service.preview(config)
            job = service.submit({
                'request_id': str(uuid.uuid4()), 'plan_id': preview['plan_id'],
                'config_sha256': preview['config_sha256'], 'acknowledged': True,
                'credentials': {'harbor': 'SuperSecretHarbor123'}, 'debug': True,
            })
            service.threads[job['id']].join(timeout=15)
            log_file = service.jobs_dir / job['id'] / 'output.log'
            self.assertLessEqual(log_file.stat().st_size, execution.MAX_LOG)
            full_text = []
            offset = 0
            while True:
                page = service.logs(job['id'], offset)
                full_text.append(page['text'])
                if page['next_offset'] == offset:
                    break
                offset = page['next_offset']
            joined = ''.join(full_text)
            self.assertIn('HEAD-START secret=[REDACTED]', joined)
            self.assertNotIn('SuperSecretHarbor123', joined)
            self.assertIn('TAIL-FINAL-ERROR: kubeadm join timeout', joined)
            self.assertIn('省略', joined)
        finally:
            service.close()

    def test_private_keys_auto_chmod_600_and_allow_symlinks(self):
        service, project = make_service(self.tmp)
        try:
            config = self.config(project)
            ca = Path(self.tmp) / 'ca.pem'
            cert = Path(self.tmp) / 'cert.pem'
            raw_harbor_key = Path(self.tmp) / 'harbor-key-real.pem'
            harbor_key_link = Path(self.tmp) / 'harbor-key.pem'
            raw_ssh_key = Path(self.tmp) / 'ssh-key-real'
            ssh_key_link = Path(self.tmp) / 'id_ed25519'
            for path in (ca, cert, raw_harbor_key, raw_ssh_key):
                path.write_text('PEM\n', encoding='utf-8')
                path.chmod(0o644)
            harbor_key_link.symlink_to(raw_harbor_key)
            ssh_key_link.symlink_to(raw_ssh_key)

            config['settings']['COMPONENTS'] = 'k8s'
            config['settings']['HARBOR_CA'] = str(ca)
            config['settings']['HARBOR_CERT'] = str(cert)
            config['settings']['HARBOR_KEY'] = str(harbor_key_link)
            config['settings']['SSH_AUTH_MODE'] = 'key'
            config['settings']['SSH_KEY'] = str(ssh_key_link)
            config['nodes'][0]['connection'] = 'ssh'
            config['nodes'][0]['password_env'] = ''

            service._inputs(config)
            self.assertEqual(raw_harbor_key.stat().st_mode & 0o777, 0o600)
            self.assertEqual(raw_ssh_key.stat().st_mode & 0o777, 0o600)

            raw_harbor_key.chmod(0o644)
            with mock.patch.object(execution.os, 'chmod', side_effect=PermissionError('read-only')):
                with self.assertRaises(execution.ExecutionError) as caught:
                    service._inputs(config)
                self.assertEqual(caught.exception.code, 'untrusted_key')
        finally:
            service.close()

    def test_binding_fallback_when_binding_file_corrupted(self):
        service, project = make_service(self.tmp)
        try:
            config = self.config(project)
            preview = service.preview(config)
            req_id = str(uuid.uuid4())
            body = {
                'request_id': req_id, 'plan_id': preview['plan_id'],
                'config_sha256': preview['config_sha256'], 'acknowledged': True,
                'credentials': {'harbor': 'Abcdef123456'}, 'debug': False,
            }
            job = service.submit(body)
            service.threads[job['id']].join(timeout=10)
            (service.jobs_dir / req_id / 'binding.json').write_text('{corrupt-json', encoding='utf-8')
            replayed = service.submit(body)
            self.assertEqual(replayed['id'], req_id)
            bad_body = dict(body, debug=True)
            with self.assertRaises(execution.ExecutionError) as conflict:
                service.submit(bad_body)
            self.assertEqual(conflict.exception.code, 'idempotency_conflict')
        finally:
            service.close()

    def test_zero_mutation_access_failure_allows_in_place_retry_with_corrected_config(self):
        attempts = []

        def flaky_access_runner(job, env, emit):
            attempts.append(job['config_path'])
            if len(attempts) == 1:
                wf = Path(job['state_dir'] + '.workflow')
                wf.mkdir(parents=True, exist_ok=True)
                (wf / 'access.json').write_text('{"stage":"access","status":"failed"}', encoding='utf-8')
                return 1
            return 0

        project = Path(self.tmp) / 'project'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'executor-data'),
            work_root=str(Path(self.tmp) / 'executor-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=flaky_access_runner, trusted_uid=os.getuid())
        try:
            config = self.config(project)
            p1 = service.preview(config, 'prepare')
            j1 = service.submit({
                'request_id': str(uuid.uuid4()), 'plan_id': p1['plan_id'],
                'config_sha256': p1['config_sha256'], 'acknowledged': True,
                'credentials': {}, 'debug': False, 'stage': 'prepare',
            })
            service.threads[j1['id']].join(timeout=10)
            self.assertEqual(service.jobs[j1['id']]['state'], 'failed')

            # Fix node IP after zero-mutation access failure and retry prepare directly
            corrected = self.config(project)
            corrected['nodes'][0]['address'] = '192.0.2.99'
            p2 = service.preview(corrected, 'prepare')
            j2 = service.submit({
                'request_id': str(uuid.uuid4()), 'plan_id': p2['plan_id'],
                'config_sha256': p2['config_sha256'], 'acknowledged': True,
                'credentials': {}, 'debug': False, 'stage': 'prepare',
            })
            service.threads[j2['id']].join(timeout=10)
            self.assertEqual(service.jobs[j2['id']]['state'], 'succeeded')

            # Once prepare-started exists, mutating config must be blocked on prepare/all
            wf_dir = Path(j2['state_dir'] + '.workflow')
            wf_dir.mkdir(parents=True, exist_ok=True)
            (wf_dir / 'prepare-started').write_text('started\n', encoding='utf-8')
            mutated = self.config(project)
            mutated['nodes'][0]['address'] = '192.0.2.88'
            p3 = service.preview(mutated, 'prepare')
            with self.assertRaises(execution.ExecutionError) as err:
                service.submit({
                    'request_id': str(uuid.uuid4()), 'plan_id': p3['plan_id'],
                    'config_sha256': p3['config_sha256'], 'acknowledged': True,
                    'credentials': {}, 'debug': False, 'stage': 'prepare',
                })
            self.assertIn(err.exception.code, ('config_changed_between_stages', 'cluster_claimed'))
        finally:
            service.close()

    def test_probe_nodes_collects_arch_os_and_leaves_no_claim(self):
        captured = {}

        def fake_probe_runner(env_path, run_dir, env):
            captured['env_text'] = env_path.read_text(encoding='utf-8')
            captured['bootstrap'] = env.get('BOOTSTRAP', '')
            (run_dir / 'reports' / 'node1').mkdir(parents=True)
            (run_dir / 'reports' / 'node1' / 'identity.log').write_text(
                'RISE_OS=ubuntu\nRISE_OS_VERSION=22.04\nRISE_ARCH=aarch64\n', encoding='utf-8')
            (run_dir / 'checks.json').write_text(json.dumps({
                'schema': 1, 'exit_code': 0, 'global_errors': [],
                'nodes': [{'node': 'node1', 'status': 'passed', 'error_summary': ''}],
            }), encoding='utf-8')
            (run_dir / 'summary.json').write_text(json.dumps([
                {'name': 'node1', 'ip': '192.0.2.10', 'arch': 'arm64',
                 'hostname': 'node1-box', 'conflicts': []},
            ]), encoding='utf-8')
            return 0, ''

        project = Path(self.tmp) / 'project'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'executor-data'),
            work_root=str(Path(self.tmp) / 'executor-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=lambda *a: 0, probe_runner=fake_probe_runner, trusted_uid=os.getuid())
        try:
            config = self.config(project)
            config['settings']['ARTIFACT_FILE'] = ''
            result = service.probe_nodes(config)
            self.assertTrue(result['ok'])
            self.assertEqual(result['nodes'][0]['arch'], 'arm64')
            self.assertEqual(result['nodes'][0]['os_package'], 'ubuntu-22.04-debs')
            self.assertEqual(result['nodes'][0]['hostname'], 'node1-box')
            self.assertFalse(hasattr(service, 'claims_dir'))
            self.assertEqual(list(service.cluster_dir.glob('*/state.state.json')), [])
        finally:
            service.close()

    def test_probe_nodes_capacity_classification_and_controlled_cleanup(self):
        probe_state = {'conflicts': ['运行中的服务:docker', '实际OS(ubuntu 22.04)与配置依赖包(ubuntu-24.04-debs)不匹配']}
        cleanup_calls = []

        def fake_probe_runner(env_path, run_dir, env):
            (run_dir / 'reports' / 'node1').mkdir(parents=True)
            (run_dir / 'reports' / 'node1' / 'identity.log').write_text(
                'RISE_OS=ubuntu\nRISE_OS_VERSION=22.04\nRISE_ARCH=x86_64\n', encoding='utf-8')
            (run_dir / 'reports' / 'node1' / 'BLOCKS.json').write_text(
                json.dumps({'blockdevices': []}), encoding='utf-8')
            (run_dir / 'reports' / 'node1' / 'MOUNTS.json').write_text(json.dumps({
                'filesystems': [
                    {'target': '/', 'source': '/dev/sda2', 'fstype': 'ext4', 'options': 'rw', 'size': '40G', 'avail': '12.5G'},
                    {'target': '/data', 'source': '/dev/sdb', 'fstype': 'ext4', 'options': 'rw', 'size': '30G', 'avail': '22.0G'},
                ],
            }), encoding='utf-8')
            status = 'collected_with_conflicts' if probe_state['conflicts'] else 'passed'
            (run_dir / 'checks.json').write_text(json.dumps({
                'schema': 1, 'exit_code': 1 if probe_state['conflicts'] else 0, 'global_errors': [],
                'nodes': [{'node': 'node1', 'status': status, 'error_summary': ''}],
            }), encoding='utf-8')
            (run_dir / 'summary.json').write_text(json.dumps([
                {'name': 'node1', 'ip': '192.0.2.10', 'arch': 'amd64',
                 'hostname': 'node1-box', 'conflicts': list(probe_state['conflicts'])},
            ]), encoding='utf-8')
            return (1 if probe_state['conflicts'] else 0), ''

        def fake_cleanup_runner(env_path, node_name, services, env):
            cleanup_calls.append((node_name, list(services)))
            probe_state['conflicts'] = []
            return 0, 'RISE_CLEANED=docker\n', ''

        project = Path(self.tmp) / 'project-cleanup'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'exec-data-2'),
            work_root=str(Path(self.tmp) / 'exec-work-2'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=lambda *a: 0, probe_runner=fake_probe_runner,
            cleanup_runner=fake_cleanup_runner, trusted_uid=os.getuid(),
        )
        try:
            config = self.config(project)
            config['settings']['CLUSTER_NAME'] = 'demo-clean'
            config['settings']['MIN_ROOT_FREE_GIB'] = 20
            config['nodes'][0]['roles'] = ['control_plane', 'etcd', 'worker', 'registry']
            config['nodes'][0]['data_mode'] = 'existing'
            config['nodes'][0]['data_path'] = '/data'
            probed = service.probe_nodes(config)
            item = probed['nodes'][0]
            self.assertEqual(item['root_mount']['avail'], '12.5G')
            self.assertTrue(any('12.5G' in w for w in item['capacity_warnings']))
            self.assertTrue(any('/data' in w for w in item['capacity_warnings']))
            self.assertEqual(item['cleanable_services'], ['docker'])

            with self.assertRaises(execution.ExecutionError) as bad_confirm:
                service.cleanup_node_conflicts({
                    'config': config, 'node_name': 'node1', 'services': ['docker'], 'confirm_cluster': 'wrong',
                })
            self.assertEqual(bad_confirm.exception.code, 'confirmation_required')

            with self.assertRaises(execution.ExecutionError) as bad_svc:
                service.cleanup_node_conflicts({
                    'config': config, 'node_name': 'node1', 'services': ['etcd'], 'confirm_cluster': 'demo-clean',
                })
            self.assertEqual(bad_svc.exception.code, 'invalid_services')

            cleaned = service.cleanup_node_conflicts({
                'config': config, 'node_name': 'node1', 'services': ['docker'], 'confirm_cluster': 'demo-clean',
            })
            self.assertTrue(cleaned['ok'])
            self.assertEqual(cleanup_calls, [('node1', ['docker'])])

            probe_state['conflicts'] = ['运行中的服务:docker', '已有配置或数据:/etc/kubernetes']
            blocked = service.probe_nodes(config)['nodes'][0]
            self.assertEqual(blocked['cleanable_services'], [])
            with self.assertRaises(execution.ExecutionError) as hard_err:
                service.cleanup_node_conflicts({
                    'config': config, 'node_name': 'node1', 'services': ['docker'], 'confirm_cluster': 'demo-clean',
                })
            self.assertEqual(hard_err.exception.code, 'hard_blocker_present')
        finally:
            service.close()

    def test_clusters_and_expand_workers_submission(self):
        captured_jobs = []

        def expand_runner(job, env, emit):
            captured_jobs.append((job, dict(env)))
            emit(b'[web] stage add-workers\n')
            return 0

        project = Path(self.tmp) / 'project'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'executor-data'),
            work_root=str(Path(self.tmp) / 'executor-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=expand_runner, trusted_uid=os.getuid())
        try:
            cfg = self.config(project)
            state_dir = service.cluster_dir / 'prod-cluster' / 'state'
            receipt_dir = service.cluster_dir / 'prod-cluster' / 'state.deployment'
            wf_dir = service.cluster_dir / 'prod-cluster' / 'state.workflow'
            state_dir.mkdir(parents=True)
            receipt_dir.mkdir(parents=True)
            wf_dir.mkdir(parents=True)
            cfg['settings']['CLUSTER_NAME'] = 'prod-cluster'
            (state_dir / 'cluster.env').write_text(config_model.export_env(cfg), encoding='utf-8')
            (receipt_dir / 'status').write_text('complete\n', encoding='utf-8')
            (wf_dir / 'k8s-install.json').write_text('{"stage":"k8s-install","status":"succeeded"}', encoding='utf-8')

            listing = service.clusters()
            self.assertEqual(len(listing['clusters']), 1)
            item = listing['clusters'][0]
            self.assertEqual(item['cluster_name'], 'prod-cluster')
            self.assertTrue(item['expandable'])
            self.assertEqual(item['workflow_stages'].get('k8s-install'), 'succeeded')

            bad_worker = dict(cfg['nodes'][0], name='worker2', address='192.0.2.30', internal_address='192.0.2.30', roles=['control_plane', 'worker'])
            with self.assertRaises(execution.ExecutionError) as role_err:
                service.expand_workers({
                    'request_id': str(uuid.uuid4()), 'cluster_name': 'prod-cluster',
                    'state_dir': str(state_dir), 'new_nodes': [bad_worker],
                    'credentials': {'harbor': 'Abcdef123456'}, 'debug': False,
                })
            self.assertEqual(role_err.exception.code, 'invalid_worker_roles')

            dup_worker = dict(cfg['nodes'][0], roles=['worker'])
            with self.assertRaises(execution.ExecutionError) as dup_err:
                service.expand_workers({
                    'request_id': str(uuid.uuid4()), 'cluster_name': 'prod-cluster',
                    'state_dir': str(state_dir), 'new_nodes': [dup_worker],
                    'credentials': {'harbor': 'Abcdef123456'}, 'debug': False,
                })
            self.assertEqual(dup_err.exception.code, 'duplicate_node')

            ok_worker = dict(cfg['nodes'][0], name='worker2', address='192.0.2.31',
                             internal_address='192.0.2.31', roles=['worker'], connection='ssh')
            job = service.expand_workers({
                'request_id': str(uuid.uuid4()), 'cluster_name': 'prod-cluster',
                'state_dir': str(state_dir), 'new_nodes': [ok_worker],
                'credentials': {'harbor': 'Abcdef123456', 'node:worker2': 'WorkerPass123!'}, 'debug': True,
            })
            service.threads[job['id']].join(timeout=10)
            self.assertEqual(service.jobs[job['id']]['state'], 'succeeded')
            self.assertEqual(job['stage'], 'add-workers')
            self.assertTrue(Path(job['workers_path']).is_file())
            self.assertIn('NEW_NODES=', Path(job['workers_path']).read_text(encoding='utf-8'))
            self.assertEqual(len(captured_jobs), 1)
            self.assertEqual(captured_jobs[0][1]['HARBOR_PASSWORD'], 'Abcdef123456')
        finally:
            service.close()

    def test_ssh_tunnel_hint_formats_command_when_ssh_connection_present(self):
        self.assertEqual(server.ssh_tunnel_hint(8765, env={}), '')
        hint = server.ssh_tunnel_hint(8765, env={'SSH_CONNECTION': '10.0.0.5 52122 192.168.10.20 22'}, user='ops')
        self.assertIn('ssh -N -L 8765:127.0.0.1:8765 ops@192.168.10.20', hint)
        custom_port = server.ssh_tunnel_hint(8765, env={'SSH_CONNECTION': '10.0.0.5 52122 192.168.10.20 2222'}, user='ops')
        self.assertIn('ssh -N -p 2222 -L 8765:127.0.0.1:8765 ops@192.168.10.20', custom_port)

    def test_symlinks_nonempty_roots_and_no_draft_store_are_supported(self):
        self.assertFalse(hasattr(server, 'DraftStore'))
        real_root = Path(self.tmp) / 'real-mnt'
        real_root.mkdir(mode=0o755)
        data_link = Path(self.tmp) / 'data'
        data_link.symlink_to(real_root)
        project = data_link / 'delivery-v4.0.10'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        artifact = project / 'artifact' / 'kubekey-artifact.tgz'
        artifact.write_bytes(b'not a real archive')

        self.assertEqual(server.artifact_suggestion(project)['value'], str(artifact))

        pre_data = data_link / 'exec-data'
        pre_work = data_link / 'exec-work'
        pre_data.mkdir(parents=True, mode=0o755)
        pre_work.mkdir(parents=True, mode=0o755)
        (pre_data / 'preexisting.txt').write_text('keep\n', encoding='utf-8')
        (pre_work / 'existing-work.txt').write_text('keep\n', encoding='utf-8')

        with self.assertRaises(execution.ExecutionError) as overlap_err:
            execution.ExecutionService(
                project_root=str(project),
                data_dir=str(real_root / 'delivery-v4.0.10' / 'exec-data'),
                work_root=str(data_link / 'exec-work'),
                allowed_uid=0, preview_cli=FakeCLI(), runner=lambda *a: 0, trusted_uid=os.getuid(),
            )
        self.assertEqual(overlap_err.exception.code, 'invalid_roots')

        service = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(pre_data),
            work_root=str(pre_work),
            allowed_uid=0, preview_cli=FakeCLI(), runner=lambda *a: 0, trusted_uid=os.getuid(),
        )
        self.addCleanup(service.close)
        cfg = self.config(project)
        cfg['settings']['ARTIFACT_FILE'] = str(artifact.resolve())
        (project / 'runtime-note.txt').write_text('edited during session\n', encoding='utf-8')
        preview = service.preview(cfg)
        job = service.submit({
            'request_id': str(uuid.uuid4()),
            'plan_id': preview['plan_id'],
            'config_sha256': preview['config_sha256'],
            'acknowledged': True,
            'credentials': {'harbor': 'Harbor@123456'},
            'debug': False,
        })
        service.threads[job['id']].join(timeout=10)
        self.assertEqual(service.jobs[job['id']]['state'], 'succeeded')

    def test_recover_clear_claim_resume_config_and_bootstrap_optional_passwords(self):
        captured = []

        def tracked_runner(job, env, emit):
            captured.append((dict(job), dict(env)))
            if job.get('stage') == 'all' and len(captured) == 1:
                emit(b'initial fail\n')
                return 1
            emit(b'ok\n')
            return 0

        probe_envs = []

        def fake_probe_runner(env_path, run_dir, env):
            probe_envs.append(dict(env))
            (run_dir / 'reports' / 'node1').mkdir(parents=True)
            (run_dir / 'reports' / 'node1' / 'identity.log').write_text(
                'RISE_OS=ubuntu\nRISE_OS_VERSION=24.04\nRISE_ARCH=x86_64\n', encoding='utf-8')
            (run_dir / 'checks.json').write_text(
                json.dumps({'nodes': [{'node': 'node1', 'status': 'passed'}]}), encoding='utf-8')
            (run_dir / 'summary.json').write_text(
                json.dumps([{'name': 'node1', 'ip': '192.0.2.10', 'arch': 'amd64', 'hostname': 'n1', 'conflicts': []}]),
                encoding='utf-8')
            return 0, ''

        project = Path(self.tmp) / 'project'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        exec_data = Path(self.tmp) / 'executor-data'
        exec_work = Path(self.tmp) / 'executor-work'
        service = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(exec_data),
            work_root=str(exec_work),
            allowed_uid=0, preview_cli=FakeCLI(), runner=tracked_runner,
            probe_runner=fake_probe_runner, trusted_uid=os.getuid(),
        )
        try:
            cfg = self.config(project)
            http_cfg = json.loads(json.dumps(cfg))
            http_cfg['settings']['HARBOR_HTTP'] = True
            with self.assertRaises(execution.ExecutionError) as http_err:
                service.preview(http_cfg)
            self.assertEqual(http_err.exception.code, 'invalid_config')

            ssh_key = Path(self.tmp) / 'bootstrap-key'
            ssh_key.write_text('PRIVATE-KEY\n', encoding='utf-8')
            ssh_key.chmod(0o600)
            boot_cfg = self.config(project)
            boot_cfg['settings']['SSH_AUTH_MODE'] = 'bootstrap'
            boot_cfg['settings']['SSH_KEY'] = str(ssh_key)
            boot_cfg['nodes'][0]['connection'] = 'ssh'

            boot_preview = service.preview(boot_cfg)
            node_spec = [r for r in boot_preview['required_credentials'] if r['key'] == 'node:node1'][0]
            self.assertFalse(node_spec['required'])

            probe_no_pw = service.probe_nodes(boot_cfg, {})
            self.assertTrue(probe_no_pw['ok'])
            self.assertNotIn('BOOTSTRAP', probe_envs[-1])

            probe_with_pw = service.probe_nodes(boot_cfg, {'node:node1': 'InitNode#Pass1'})
            self.assertTrue(probe_with_pw['ok'])
            self.assertEqual(probe_envs[-1].get('BOOTSTRAP'), '1')
            self.assertEqual(probe_envs[-1].get('RISE_WEB_NODE_1_PASSWORD'), 'InitNode#Pass1')

            preview = service.preview(cfg)
            first_job = service.submit({
                'request_id': str(uuid.uuid4()),
                'plan_id': preview['plan_id'],
                'config_sha256': preview['config_sha256'],
                'acknowledged': True,
                'credentials': {'harbor': 'Harbor@123456'},
                'debug': False,
            })
            service.threads[first_job['id']].join(timeout=10)
            self.assertEqual(service.jobs[first_job['id']]['state'], 'failed')
            snap = service.request('get', {'id': first_job['id']})
            self.assertIn('cli --step resume --env', snap['cli_resume_command'])

            html_dir = service.cluster_dir / cfg['settings']['CLUSTER_NAME'] / 'ledger'
            (html_dir / 'k8s_harbor_deployment_inventory.html').write_text('<h1>Report</h1>', encoding='utf-8')
            html_res = service.request('ledger_html', {})
            self.assertEqual(html_res['filename'], 'k8s_harbor_deployment_inventory.html')

            updated_cfg = json.loads(json.dumps(cfg))
            updated_cfg['settings']['HARBOR_DOMAIN'] = 'harbor2.example.local'
            mismatch_cfg = json.loads(json.dumps(cfg))
            mismatch_cfg['settings']['CLUSTER_NAME'] = 'other-cluster'
            with self.assertRaises(execution.ExecutionError) as mismatch_err:
                service.resume_job({
                    'id': first_job['id'], 'request_id': str(uuid.uuid4()),
                    'credentials': {}, 'debug': True, 'config': mismatch_cfg,
                })
            self.assertEqual(mismatch_err.exception.code, 'cluster_mismatch')

            resumed = service.resume_job({
                'id': first_job['id'], 'request_id': str(uuid.uuid4()),
                'credentials': {}, 'debug': True, 'config': updated_cfg,
            })
            service.threads[resumed['id']].join(timeout=10)
            self.assertEqual(service.jobs[resumed['id']]['state'], 'succeeded')
            self.assertTrue(resumed['force_resume'])
            self.assertEqual(captured[-1][0]['stage'], 'resume')
            self.assertIn('harbor2.example.local', Path(resumed['config_path']).read_text(encoding='utf-8'))

            prepare_marker = service.cluster_dir / cfg['settings']['CLUSTER_NAME'] / 'state.workflow' / 'prepare-started'
            prepare_marker.parent.mkdir(parents=True, exist_ok=True)
            prepare_marker.write_text('1\n', encoding='utf-8')
            cleared = service.clear_claim(cfg['settings']['CLUSTER_NAME'])
            self.assertTrue(cleared['cleared_claim'])
            self.assertTrue(cleared['cleared_prepare_started'])
            self.assertFalse(prepare_marker.exists())

            reinstall_preview = service.preview(cfg)
            reinstall_job = service.submit({
                'request_id': str(uuid.uuid4()),
                'plan_id': reinstall_preview['plan_id'],
                'config_sha256': reinstall_preview['config_sha256'],
                'acknowledged': True,
                'credentials': {'harbor': 'Harbor@123456'},
                'debug': False,
            })
            service.threads[reinstall_job['id']].join(timeout=10)
            self.assertEqual(service.jobs[reinstall_job['id']]['state'], 'succeeded')

            sym_target = Path(self.tmp) / 'external-state'
            sym_target.mkdir()
            sym_cfg = self.config(project)
            sym_cfg['settings']['CLUSTER_NAME'] = 'sym-cluster'
            (sym_target / 'cluster.env').write_text(config_model.export_env(sym_cfg), encoding='utf-8')
            (service.cluster_dir / 'sym-cluster').mkdir(parents=True, exist_ok=True)
            (service.cluster_dir / 'sym-cluster' / 'state').symlink_to(sym_target)
            found_names = {item['cluster_name'] for item in service.clusters()['clusters']}
            self.assertIn('sym-cluster', found_names)
        finally:
            service.close()

        # Simulate interrupted active job persisted across restart: _recover marks
        # it interrupted without locking out capabilities or blocking resume.
        stale_job_id = str(uuid.uuid4())
        stale_dir = exec_data / 'jobs' / stale_job_id
        stale_dir.mkdir(mode=0o700, parents=True)
        stale_job = {
            'id': stale_job_id, 'state': 'running', 'cluster_name': 'test-cluster',
            'created_at': '2026-01-01T00:00:00Z', 'updated_at': '2026-01-01T00:00:00Z',
            'exit_code': None, 'stop_requested': False, 'message': 'running',
            'config_sha256': 'a' * 64,
            'config_path': service.jobs[reinstall_job['id']]['config_path'],
            'state_dir': service.jobs[reinstall_job['id']]['state_dir'],
            'work_dir': service.jobs[reinstall_job['id']]['work_dir'],
            'operation': 'all', 'stage': 'all', 'debug': False,
        }
        (stale_dir / 'job.json').write_text(json.dumps(stale_job), encoding='utf-8')
        (stale_dir / 'job.json').chmod(0o600)
        restarted = execution.ExecutionService(
            project_root=str(project), data_dir=str(exec_data), work_root=str(exec_work),
            allowed_uid=0, preview_cli=FakeCLI(), runner=tracked_runner, trusted_uid=os.getuid(),
        )
        try:
            self.assertFalse(restarted.capabilities()['recovery_required'])
            self.assertEqual(restarted.jobs[stale_job_id]['state'], 'interrupted')
            resumed_stale = restarted.resume_job({
                'id': stale_job_id, 'request_id': str(uuid.uuid4()),
                'credentials': {}, 'debug': False,
            })
            restarted.threads[resumed_stale['id']].join(timeout=10)
            self.assertEqual(restarted.jobs[resumed_stale['id']]['state'], 'succeeded')
        finally:
            restarted.close()

    def test_probe_nodes_parses_disks_and_format_confirm_cluster_gates(self):
        project = Path(self.tmp) / 'project-format'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        captured_jobs = []

        def fake_probe_runner(env_path, run_dir, env):
            rep = run_dir / 'reports' / 'node1'
            rep.mkdir(parents=True)
            (rep / 'identity.log').write_text('RISE_OS=ubuntu\nRISE_OS_VERSION=24.04\nRISE_ARCH=x86_64\n', encoding='utf-8')
            (rep / 'BLOCKS.json').write_text(json.dumps({
                'blockdevices': [
                    {'name': '/dev/sda', 'type': 'disk', 'size': 107374182400, 'ro': False,
                     'children': [{'name': '/dev/sda1', 'mountpoint': '/', 'fstype': 'ext4'}]},
                    {'name': '/dev/sdb', 'type': 'disk', 'size': 214748364800, 'ro': False,
                     'model': 'NVMe-Disk', 'serial': 'SN123', 'children': []},
                ]
            }), encoding='utf-8')
            (rep / 'MOUNTS.json').write_text(json.dumps({
                'filesystems': [{'source': '/dev/sda1', 'target': '/', 'fstype': 'ext4', 'options': 'rw'}]
            }), encoding='utf-8')
            (run_dir / 'checks.json').write_text(json.dumps({'nodes': [{'node': 'node1', 'status': 'passed'}]}), encoding='utf-8')
            (run_dir / 'summary.json').write_text(json.dumps([{'name': 'node1', 'ip': '192.0.2.10', 'arch': 'amd64', 'hostname': 'n1', 'conflicts': []}]), encoding='utf-8')
            return 0, ''

        def record_runner(job, env, emit):
            captured_jobs.append((dict(job), dict(env)))
            return 0

        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'exec-format-data'),
            work_root=str(Path(self.tmp) / 'exec-format-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=record_runner, probe_runner=fake_probe_runner, trusted_uid=os.getuid())
        try:
            cfg = self.config(project)
            probe = service.probe_nodes(cfg)
            self.assertEqual(probe['nodes'][0]['recommended_data_mode'], 'format')
            self.assertEqual(probe['nodes'][0]['disks'][0]['device'], '/dev/sdb')
            self.assertEqual(probe['nodes'][0]['disks'][0]['size'], '200 GiB')

            cfg['nodes'][0]['data_mode'] = 'format'
            cfg['nodes'][0]['device'] = ''
            with self.assertRaises(execution.ExecutionError) as dev_err:
                service.preview(cfg)
            self.assertEqual(dev_err.exception.code, 'device_required')

            cfg['nodes'][0]['device'] = '/dev/sdb'
            prev = service.preview(cfg, stage='prepare')
            self.assertTrue(prev['storage_confirmation']['required'])
            self.assertEqual(prev['storage_confirmation']['nodes'][0]['device'], '/dev/sdb')

            with self.assertRaises(execution.ExecutionError) as miss_confirm:
                service.submit({
                    'request_id': str(uuid.uuid4()), 'plan_id': prev['plan_id'],
                    'config_sha256': prev['config_sha256'], 'acknowledged': True,
                    'credentials': {}, 'debug': False, 'stage': 'prepare',
                })
            self.assertEqual(miss_confirm.exception.code, 'confirmation_required')

            with self.assertRaises(execution.ExecutionError) as bad_confirm:
                service.submit({
                    'request_id': str(uuid.uuid4()), 'plan_id': prev['plan_id'],
                    'config_sha256': prev['config_sha256'], 'acknowledged': True,
                    'credentials': {}, 'debug': False, 'stage': 'prepare', 'confirm_cluster': 'wrong',
                })
            self.assertEqual(bad_confirm.exception.code, 'confirmation_mismatch')

            job = service.submit({
                'request_id': str(uuid.uuid4()), 'plan_id': prev['plan_id'],
                'config_sha256': prev['config_sha256'], 'acknowledged': True,
                'credentials': {}, 'debug': False, 'stage': 'prepare', 'confirm_cluster': 'test-cluster',
            })
            service.threads[job['id']].join(timeout=10)
            self.assertEqual(service.jobs[job['id']]['state'], 'succeeded')
            self.assertTrue(captured_jobs[0][0]['allow_format'])
            self.assertEqual(captured_jobs[0][1]['RISE_ALLOW_FORMAT'], 'true')
            self.assertEqual(captured_jobs[0][1]['RISE_CONFIRM_CLUSTER'], 'test-cluster')

            # HA Harbor submission is now unlocked for Web execution
            ha_cfg = self.config(project)
            ha_cfg['settings']['CLUSTER_NAME'] = 'ha-harbor-test'
            ha_cfg['settings']['REGISTRY_MODE'] = 'ha-harbor'
            ha_cfg['settings']['HARBOR_VIP'] = '192.0.2.200'
            node2 = dict(ha_cfg['nodes'][0], name='node2', address='192.0.2.11', internal_address='192.0.2.11', roles=['registry'])
            ha_cfg['nodes'].append(node2)
            ha_prev = service.preview(ha_cfg)
            ha_job = service.submit({
                'request_id': str(uuid.uuid4()), 'plan_id': ha_prev['plan_id'],
                'config_sha256': ha_prev['config_sha256'], 'acknowledged': True,
                'credentials': {'harbor': 'Harbor@123456'}, 'debug': False,
            })
            service.threads[ha_job['id']].join(timeout=10)
            self.assertEqual(service.jobs[ha_job['id']]['state'], 'succeeded')
        finally:
            service.close()

    def test_reset_and_redeploy_lifecycle_and_gates(self):
        project = Path(self.tmp) / 'project-reset'
        (project / 'artifact').mkdir(parents=True)
        (project / 'configs').mkdir(parents=True)
        (project / 'configs' / 'v1.34.11.yaml').write_text('kubernetes:\n  version: v1.34.11\n', encoding='utf-8')
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')

        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'exec-reset-data'),
            work_root=str(Path(self.tmp) / 'exec-reset-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=lambda *a: 0, trusted_uid=os.getuid())
        try:
            cfg = self.config(project)
            cfg['settings']['CLUSTER_NAME'] = 'reset-demo'
            state_dir = service.cluster_dir / 'reset-demo' / 'state'
            receipt_dir = service.cluster_dir / 'reset-demo' / 'state.deployment'
            state_dir.mkdir(parents=True)
            receipt_dir.mkdir(parents=True)
            (state_dir / 'cluster.env').write_text(config_model.export_env(cfg), encoding='utf-8')
            (receipt_dir / 'cluster.env').write_text(config_model.export_env(cfg), encoding='utf-8')
            (receipt_dir / 'status').write_text('complete\n', encoding='utf-8')
            (receipt_dir / 'id').write_text('rise-1\n', encoding='utf-8')
            (receipt_dir / 'last-run').write_text('/tmp/run1\n', encoding='utf-8')
            (receipt_dir / 'identity.json').write_text('[]\n', encoding='utf-8')

            clusters = service.clusters()['clusters']
            self.assertEqual(len(clusters), 1)
            self.assertTrue(clusters[0]['resettable'])
            self.assertFalse(clusters[0]['redeployable'])

            with self.assertRaises(execution.ExecutionError) as bad_confirm:
                service.reset_cluster({
                    'request_id': str(uuid.uuid4()), 'cluster_name': 'reset-demo',
                    'confirm_cluster': 'other', 'credentials': {}, 'debug': False,
                })
            self.assertEqual(bad_confirm.exception.code, 'confirmation_mismatch')

            reset_job = service.reset_cluster({
                'request_id': str(uuid.uuid4()), 'cluster_name': 'reset-demo',
                'confirm_cluster': 'reset-demo', 'credentials': {}, 'debug': False,
            })
            service.threads[reset_job['id']].join(timeout=10)
            self.assertEqual(service.jobs[reset_job['id']]['state'], 'succeeded')
            self.assertEqual(reset_job['confirm_token'], 'RESET-AND-PURGE-ETCD:reset-demo')

            # Simulate reset.sh moving state dir away and marking receipt as reset + etcd-data-cleared=true
            shutil.rmtree(state_dir)
            (receipt_dir / 'status').write_text('reset\n', encoding='utf-8')
            (receipt_dir / 'etcd-data-cleared').write_text('true\n', encoding='utf-8')

            clusters_after_reset = service.clusters()['clusters']
            self.assertEqual(len(clusters_after_reset), 1)
            self.assertFalse(clusters_after_reset[0]['resettable'])
            self.assertTrue(clusters_after_reset[0]['redeployable'])

            redeploy_job = service.redeploy_cluster({
                'request_id': str(uuid.uuid4()), 'cluster_name': 'reset-demo',
                'confirm_cluster': 'reset-demo', 'kube_version': 'v1.34.11',
                'credentials': {'harbor': 'Harbor@123456'}, 'debug': True,
            })
            service.threads[redeploy_job['id']].join(timeout=10)
            self.assertEqual(service.jobs[redeploy_job['id']]['state'], 'succeeded')
            self.assertEqual(redeploy_job['stage'], 'redeploy')
            self.assertEqual(redeploy_job['kube_version'], 'v1.34.11')
        finally:
            service.close()


    def test_probe_external_registry_and_vips_preflight(self):
        project = Path(self.tmp) / 'project-ext-vip'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')

        def fake_probe_runner(env_path, run_dir, env):
            for name in ('node1', 'worker1'):
                rep = run_dir / 'reports' / name
                rep.mkdir(parents=True, exist_ok=True)
                (rep / 'identity.log').write_text('RISE_OS=ubuntu\nRISE_OS_VERSION=24.04\nRISE_ARCH=x86_64\n', encoding='utf-8')
            (run_dir / 'checks.json').write_text(json.dumps({
                'nodes': [{'node': 'node1', 'status': 'passed', 'error_summary': ''}],
            }), encoding='utf-8')
            (run_dir / 'summary.json').write_text(json.dumps([
                {'name': 'node1', 'ip': '192.0.2.10', 'arch': 'amd64', 'hostname': 'n1', 'conflicts': []},
            ]), encoding='utf-8')
            return 0, ''

        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'exec-ext-vip-data'),
            work_root=str(Path(self.tmp) / 'exec-ext-vip-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=lambda *a: 0, probe_runner=fake_probe_runner, trusted_uid=os.getuid())
        try:
            oci_reg = config_model._load_oci_registry()

            # 1) External registry + kube-vip passed
            cfg = self.config(project)
            cfg['settings']['COMPONENTS'] = 'k8s'
            cfg['settings']['REGISTRY_MODE'] = 'external-registry'
            cfg['settings']['EXTERNAL_REGISTRY_URL'] = 'https://harbor.example.local/rise'
            cfg['settings']['REGISTRY_USERNAME'] = 'robot'
            cfg['settings']['ENDPOINT_TYPE'] = 'kube-vip'
            cfg['settings']['ENDPOINT_ADDRESS'] = '192.0.2.110'
            with mock.patch.object(oci_reg.OCIRegistryClient, 'check_health', return_value=None) as mock_health, \
                 mock.patch.object(execution, '_probe_vip_occupancy', return_value=('available', '当前空闲')) as mock_vip:
                res = service.probe_nodes(cfg, {'harbor': 'SecretPass!'})
                self.assertTrue(res['ok'])
                self.assertEqual(res['external_registry']['status'], 'passed')
                self.assertEqual(res['external_registry']['registry_ref'], 'harbor.example.local/rise')
                self.assertEqual(len(res['vips']), 1)
                self.assertEqual(res['vips'][0]['status'], 'passed')
                self.assertEqual(res['vips'][0]['ip'], '192.0.2.110')
                mock_health.assert_called_once()
                mock_vip.assert_called_once()

            # 2) Missing password when REGISTRY_USERNAME is set fails external registry probe
            with mock.patch.object(execution, '_probe_vip_occupancy', return_value=('available', '当前空闲')):
                res_missing_pw = service.probe_nodes(cfg, {})
                self.assertFalse(res_missing_pw['ok'])
                self.assertEqual(res_missing_pw['external_registry']['status'], 'failed')
                self.assertIn('仓库密码', res_missing_pw['external_registry']['message'])

            # 3) External registry TLS/auth failure surfaces clearly
            with mock.patch.object(oci_reg.OCIRegistryClient, 'check_health',
                                   side_effect=oci_reg.RegistryError('外部仓库认证失败 HTTP 401')), \
                 mock.patch.object(execution, '_probe_vip_occupancy', return_value=('available', '当前空闲')):
                res_auth_fail = service.probe_nodes(cfg, {'harbor': 'WrongPass'})
                self.assertFalse(res_auth_fail['ok'])
                self.assertEqual(res_auth_fail['external_registry']['status'], 'failed')
                self.assertIn('401', res_auth_fail['external_registry']['message'])

            # 4) VIP occupancy, node IP collision, and duplicate VIP checks
            with mock.patch.object(oci_reg.OCIRegistryClient, 'check_health', return_value=None), \
                 mock.patch.object(execution, '_probe_vip_occupancy', return_value=('occupied', 'ICMP ping 有响应')):
                res_occ = service.probe_nodes(cfg, {'harbor': 'SecretPass!'})
                self.assertFalse(res_occ['ok'])
                self.assertEqual(res_occ['vips'][0]['status'], 'failed')
                self.assertIn('ICMP', res_occ['vips'][0]['message'])

            dup_cfg = self.config(project)
            dup_cfg['settings']['COMPONENTS'] = 'all'
            dup_cfg['settings']['ENDPOINT_TYPE'] = 'kube-vip'
            dup_cfg['settings']['ENDPOINT_ADDRESS'] = '192.0.2.10'  # collides with node1
            dup_cfg['settings']['REGISTRY_MODE'] = 'ha-harbor'
            dup_cfg['settings']['HARBOR_VIP'] = '192.0.2.111'
            with mock.patch.object(execution, '_probe_vip_occupancy', return_value=('available', '当前空闲')):
                res_col = service.probe_nodes(dup_cfg)
                self.assertFalse(res_col['ok'])
                self.assertEqual(res_col['vips'][0]['status'], 'failed')
                self.assertIn('node1', res_col['vips'][0]['message'])
                self.assertEqual(res_col['vips'][1]['status'], 'passed')

            same_vip_cfg = self.config(project)
            same_vip_cfg['settings']['COMPONENTS'] = 'all'
            same_vip_cfg['settings']['ENDPOINT_TYPE'] = 'kube-vip'
            same_vip_cfg['settings']['ENDPOINT_ADDRESS'] = '192.0.2.110'
            same_vip_cfg['settings']['REGISTRY_MODE'] = 'ha-harbor'
            same_vip_cfg['settings']['HARBOR_VIP'] = '192.0.2.110'
            with mock.patch.object(execution, '_probe_vip_occupancy', return_value=('available', '当前空闲')):
                res_same = service.probe_nodes(same_vip_cfg)
                self.assertFalse(res_same['ok'])
                self.assertEqual(res_same['vips'][0]['status'], 'passed')
                self.assertEqual(res_same['vips'][1]['status'], 'failed')
                self.assertIn('重复', res_same['vips'][1]['message'])

            # 5) Worker-only expand probe skips external registry and VIP checks
            worker_cfg = self.config(project)
            worker_cfg['settings']['COMPONENTS'] = 'k8s'
            worker_cfg['settings']['REGISTRY_MODE'] = 'external-registry'
            worker_cfg['settings']['EXTERNAL_REGISTRY_URL'] = 'https://harbor.example.local/rise'
            worker_cfg['settings']['ENDPOINT_TYPE'] = 'kube-vip'
            worker_cfg['settings']['ENDPOINT_ADDRESS'] = '192.0.2.110'
            worker_cfg['nodes'] = [dict(worker_cfg['nodes'][0], roles=['worker'])]
            res_worker = service.probe_nodes(worker_cfg)
            self.assertTrue(res_worker['ok'])
            self.assertIsNone(res_worker['external_registry'])
            self.assertEqual(res_worker['vips'], [])
        finally:
            service.close()

    def test_probe_nodes_surfaces_duplicate_identity_conflicts_and_global_errors(self):
        project = Path(self.tmp) / 'project-dup-id'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')

        def fake_dup_probe_runner(env_path, run_dir, env):
            for name in ('node1', 'node2'):
                rep = run_dir / 'reports' / name
                rep.mkdir(parents=True, exist_ok=True)
                (rep / 'identity.log').write_text(
                    'RISE_OS=ubuntu\nRISE_OS_VERSION=24.04\nRISE_ARCH=x86_64\n', encoding='utf-8')
            (run_dir / 'checks.json').write_text(json.dumps({
                'schema': 1, 'exit_code': 1,
                'global_errors': [{
                    'code': 'duplicate_node_identity',
                    'field': 'machine_id',
                    'nodes': ['node1', 'node2'],
                    'message': '节点标识重复（machine_id）：node1(192.0.2.10)、node2(192.0.2.11)',
                }],
                'nodes': [
                    {'node': 'node1', 'status': 'passed', 'error_summary': ''},
                    {'node': 'node2', 'status': 'passed', 'error_summary': ''},
                ],
            }), encoding='utf-8')
            (run_dir / 'summary.json').write_text(json.dumps([
                {'name': 'node1', 'ip': '192.0.2.10', 'arch': 'amd64',
                 'machine_id': 'same-mid-001', 'uuid': 'same-uuid-001', 'hostname': 'node1', 'conflicts': []},
                {'name': 'node2', 'ip': '192.0.2.11', 'arch': 'amd64',
                 'machine_id': 'same-mid-001', 'uuid': 'same-uuid-001', 'hostname': 'node2', 'conflicts': []},
            ]), encoding='utf-8')
            return 1, ''

        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'exec-dup-data'),
            work_root=str(Path(self.tmp) / 'exec-dup-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=lambda *a: 0, probe_runner=fake_dup_probe_runner,
            trusted_uid=os.getuid())
        try:
            cfg = self.config(project)
            node2 = dict(cfg['nodes'][0], name='node2', address='192.0.2.11',
                         internal_address='192.0.2.11', roles=['worker'])
            cfg['nodes'].append(node2)
            res = service.probe_nodes(cfg)
            self.assertFalse(res['ok'])
            fields = {err.get('field') for err in res['global_errors']}
            self.assertIn('machine_id', fields)
            self.assertIn('uuid', fields)
            for node_res in res['nodes']:
                self.assertEqual(node_res['status'], 'collected_with_conflicts')
                self.assertTrue(any('节点标识重复:machine_id' in c for c in node_res['conflicts']))
                self.assertTrue(any('节点标识重复:product_uuid' in c for c in node_res['conflicts']))
                self.assertTrue(all(d['category'] == 'hard' for d in node_res['conflicts_detail']))
        finally:
            service.close()

        app_js = (ROOT / 'web' / 'static' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('probe-global-errors', app_js)
        self.assertIn('response.global_errors', app_js)
        self.assertIn('troubleshoot-direct', app_js)
        self.assertIn('复制查看命令', app_js)
        logic_js = (ROOT / 'web' / 'static' / 'workbench-logic.js').read_text(encoding='utf-8')
        self.assertIn('节点身份为空或重复', logic_js)
        self.assertIn('directErrors', logic_js)
        self.assertIn('inspectCommand', logic_js)

    def test_probe_nodes_allows_duplicate_hostname_when_machine_id_and_uuid_unique(self):
        project = Path(self.tmp) / 'project-dup-host'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')

        def fake_same_host_probe_runner(env_path, run_dir, env):
            for name in ('node1', 'node2'):
                rep = run_dir / 'reports' / name
                rep.mkdir(parents=True, exist_ok=True)
                (rep / 'identity.log').write_text(
                    'RISE_OS=ubuntu\nRISE_OS_VERSION=24.04\nRISE_ARCH=x86_64\n', encoding='utf-8')
            (run_dir / 'checks.json').write_text(json.dumps({
                'schema': 1, 'exit_code': 0, 'global_errors': [],
                'nodes': [
                    {'node': 'node1', 'status': 'passed', 'error_summary': ''},
                    {'node': 'node2', 'status': 'passed', 'error_summary': ''},
                ],
            }), encoding='utf-8')
            (run_dir / 'summary.json').write_text(json.dumps([
                {'name': 'node1', 'ip': '192.0.2.10', 'arch': 'amd64',
                 'machine_id': 'mid-001', 'uuid': 'uuid-001', 'hostname': 'ubuntu', 'conflicts': []},
                {'name': 'node2', 'ip': '192.0.2.11', 'arch': 'amd64',
                 'machine_id': 'mid-002', 'uuid': 'uuid-002', 'hostname': 'ubuntu', 'conflicts': []},
            ]), encoding='utf-8')
            return 0, ''

        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'exec-host-data'),
            work_root=str(Path(self.tmp) / 'exec-host-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=lambda *a: 0, probe_runner=fake_same_host_probe_runner,
            trusted_uid=os.getuid())
        try:
            cfg = self.config(project)
            node2 = dict(cfg['nodes'][0], name='node2', address='192.0.2.11',
                         internal_address='192.0.2.11', roles=['worker'])
            cfg['nodes'].append(node2)
            res = service.probe_nodes(cfg)
            self.assertTrue(res['ok'])
            self.assertEqual(res['global_errors'], [])
            for node_res in res['nodes']:
                self.assertEqual(node_res['status'], 'passed')
                self.assertEqual(node_res['conflicts'], [])
        finally:
            service.close()

    def test_key_mode_non_root_ssh_node_offers_optional_sudo_password_credential(self):
        project = Path(self.tmp) / 'project-key-sudo'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        ssh_key = Path(self.tmp) / 'key-sudo-id'
        ssh_key.write_text('PRIVATE-KEY\n', encoding='utf-8')
        ssh_key.chmod(0o600)
        probe_envs = []

        def fake_probe_runner(env_path, run_dir, env):
            probe_envs.append(dict(env))
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / 'checks.json').write_text(json.dumps({
                'schema': 1, 'exit_code': 0, 'global_errors': [],
                'nodes': [{'node': 'node1', 'status': 'passed', 'error_summary': ''}],
            }), encoding='utf-8')
            (run_dir / 'summary.json').write_text('[]', encoding='utf-8')
            return 0, ''

        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'exec-key-sudo-data'),
            work_root=str(Path(self.tmp) / 'exec-key-sudo-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=lambda *a: 0, probe_runner=fake_probe_runner,
            trusted_uid=os.getuid())
        try:
            cfg = self.config(project)
            cfg['settings']['SSH_AUTH_MODE'] = 'key'
            cfg['settings']['SSH_KEY'] = str(ssh_key)
            cfg['nodes'][0]['connection'] = 'ssh'
            cfg['nodes'][0]['user'] = 'ubuntu'
            node2 = dict(cfg['nodes'][0], name='node2', address='192.0.2.11',
                         internal_address='192.0.2.11', user='root', roles=['worker'])
            cfg['nodes'].append(node2)

            prev = service.preview(cfg)
            creds = {c['key']: c for c in prev['required_credentials']}
            self.assertIn('node:node1', creds)
            self.assertFalse(creds['node:node1']['required'])
            self.assertIn('sudo', creds['node:node1']['label'])
            self.assertNotIn('node:node2', creds)

            probe_res = service.probe_nodes(cfg, {'node:node1': 'UbuntuSudo!1'})
            self.assertTrue(probe_res['ok'])
            self.assertEqual(probe_envs[-1].get('RISE_WEB_NODE_1_PASSWORD'), 'UbuntuSudo!1')
        finally:
            service.close()

    def test_podman_cni_cleanup_and_duplicate_machine_id_reset(self):
        probe_state = {
            'nodes': {
                'node1': {
                    'machine_id': 'dup-mid-001',
                    'uuid': 'uuid-001',
                    'conflicts': ['预装Podman默认CNI:/etc/cni/net.d'],
                    'binaries': ['podman'],
                },
                'node2': {
                    'machine_id': 'dup-mid-001',
                    'uuid': 'uuid-002',
                    'conflicts': ['预装Podman默认CNI:/etc/cni/net.d'],
                    'binaries': ['podman'],
                },
                'node3': {
                    'machine_id': 'unique-mid-003',
                    'uuid': 'uuid-003',
                    'conflicts': [],
                    'binaries': [],
                },
            }
        }
        cleanup_calls = []
        reset_mid_calls = []

        def fake_probe_runner(env_path, run_dir, env):
            run_dir.mkdir(parents=True, exist_ok=True)
            env_text = env_path.read_text(encoding='utf-8')
            active_names = [n for n in ('node1', 'node2', 'node3') if f'{n}|' in env_text]
            check_nodes = []
            summaries = []
            for name in active_names:
                st = probe_state['nodes'][name]
                ndir = run_dir / 'reports' / name
                ndir.mkdir(parents=True, exist_ok=True)
                lines = [
                    'RISE_OS=kylin',
                    'RISE_OS_VERSION=V10',
                    'RISE_OS_DETAIL=V10 (Lance)',
                    'RISE_ARCH=x86_64',
                ]
                for b in st.get('binaries', []):
                    lines.append(f'RISE_BINARY={b}')
                (ndir / 'identity.log').write_text('\n'.join(lines) + '\n', encoding='utf-8')
                (ndir / 'BLOCKS.json').write_text('{"blockdevices": []}', encoding='utf-8')
                (ndir / 'MOUNTS.json').write_text('{"filesystems": []}', encoding='utf-8')
                status = 'collected_with_conflicts' if st['conflicts'] else 'passed'
                check_nodes.append({'node': name, 'status': status, 'error_summary': ''})
                summaries.append({
                    'name': name, 'ip': f'192.0.2.{active_names.index(name) + 10}',
                    'arch': 'amd64', 'machine_id': st['machine_id'], 'uuid': st['uuid'],
                    'hostname': name, 'conflicts': list(st['conflicts']),
                })
            (run_dir / 'checks.json').write_text(json.dumps({
                'schema': 1, 'exit_code': 1, 'global_errors': [], 'nodes': check_nodes,
            }), encoding='utf-8')
            (run_dir / 'summary.json').write_text(json.dumps(summaries), encoding='utf-8')
            return 1, ''

        def fake_cleanup_runner(env_path, node_name, services, env):
            cleanup_calls.append((node_name, list(services)))
            return 0, 'RISE_CLEANED=podman\n', ''

        def fake_reset_mid_runner(env_path, node_names, env):
            reset_mid_calls.append(list(node_names))
            return 0, 'RISE_NODE=node2\nRISE_NEW_MACHINE_ID=new-mid-002\n', ''

        project = Path(self.tmp) / 'project-podman-mid'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'archive')
        service = execution.ExecutionService(
            project_root=str(project), data_dir=str(Path(self.tmp) / 'exec-pm-data'),
            work_root=str(Path(self.tmp) / 'exec-pm-work'), allowed_uid=os.getuid(),
            preview_cli=FakeCLI(), runner=lambda *a: 0, probe_runner=fake_probe_runner,
            cleanup_runner=fake_cleanup_runner, machine_id_reset_runner=fake_reset_mid_runner,
            trusted_uid=os.getuid(),
        )
        try:
            cfg = self.config(project)
            cfg['settings']['CLUSTER_NAME'] = 'kylin-demo'
            node2 = dict(cfg['nodes'][0], name='node2', address='192.0.2.11',
                         internal_address='192.0.2.11', roles=['worker'])
            node3 = dict(cfg['nodes'][0], name='node3', address='192.0.2.12',
                         internal_address='192.0.2.12', roles=['worker'])
            cfg['nodes'].extend([node2, node3])

            probed = service.probe_nodes(cfg)
            by_name = {n['name']: n for n in probed['nodes']}
            self.assertEqual(by_name['node1']['cleanable_services'], ['podman'])
            self.assertTrue(by_name['node1']['podman_installed'])
            self.assertEqual(by_name['node2']['cleanable_services'], ['podman'])
            self.assertTrue(any(e.get('field') == 'machine_id' for e in probed['global_errors']))

            cleaned = service.cleanup_node_conflicts({
                'config': cfg, 'node_name': 'node1', 'services': ['podman'], 'confirm_cluster': 'kylin-demo',
            })
            self.assertTrue(cleaned['ok'])
            self.assertEqual(cleanup_calls, [('node1', ['podman'])])

            with self.assertRaises(execution.ExecutionError) as bad_confirm:
                service.reset_nodes_machine_id({
                    'config': cfg, 'nodes': ['node2'], 'confirm_cluster': 'wrong',
                })
            self.assertEqual(bad_confirm.exception.code, 'confirmation_required')

            with self.assertRaises(execution.ExecutionError) as not_dup:
                service.reset_nodes_machine_id({
                    'config': cfg, 'nodes': ['node3'], 'confirm_cluster': 'kylin-demo',
                })
            self.assertEqual(not_dup.exception.code, 'not_duplicate_machine_id')

            reset_res = service.reset_nodes_machine_id({
                'config': cfg, 'nodes': ['node2'], 'confirm_cluster': 'kylin-demo',
            })
            self.assertTrue(reset_res['ok'])
            self.assertEqual(reset_mid_calls, [['node2']])

            probe_state['nodes']['node2']['conflicts'] = ['已有配置或数据:/etc/kubernetes']
            with self.assertRaises(execution.ExecutionError) as hard_mid:
                service.reset_nodes_machine_id({
                    'config': cfg, 'nodes': ['node2'], 'confirm_cluster': 'kylin-demo',
                })
            self.assertEqual(hard_mid.exception.code, 'hard_blocker_present')
        finally:
            service.close()


if __name__ == '__main__':
    unittest.main()
