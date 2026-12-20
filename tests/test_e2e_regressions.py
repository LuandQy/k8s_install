"""Regression tests for E2E findings, smart resume confirmation, and unified runtime roots."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'web'))

import config_model  # noqa: E402
import execution  # noqa: E402


class FakePreviewCLI:
    def run(self, operation, config):
        return {
            'valid': True,
            'schema_version': 1,
            'kind': 'plan',
            'execution_authorized': False,
            'live_checks_performed': False,
            'steps': ['access', 'prepare', 'deps', 'services-init', 'services-verify', 'k8s-install', 'ledger'],
            'blockers': [],
            'checks_not_performed': [],
        }


class E2ERegressionTests(unittest.TestCase):
    def setUp(self):
        base = ROOT / '.test-tmp'
        base.mkdir(mode=0o700, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix='rise-e2e-reg-', dir=str(base))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _make_project(self, name='proj'):
        project = Path(self.tmp) / name
        (project / 'artifact' / 'kubekey').mkdir(parents=True)
        (project / 'configs').mkdir(parents=True)
        (project / 'configs' / 'v1.34.11.yaml').write_text('kubernetes:\n  version: v1.34.11\n', encoding='utf-8')
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey' / 'manifests.yaml').write_text('apiVersion: v1\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey' / 'SHA256SUMS').write_text('a' * 64 + '  ./manifests.yaml\n', encoding='utf-8')
        return project

    def _base_config(self, project, cluster_name='demo', data_mode='provision'):
        cfg = config_model.default_config()
        settings = cfg['settings']
        settings['CLUSTER_NAME'] = cluster_name
        settings['ARTIFACT_FILE'] = str(project / 'artifact' / 'kubekey')
        settings['ARTIFACT_SHA256'] = ''
        settings['DEPS_MODE'] = 'bundle'
        settings['STATE_DIR'] = ''
        settings['REGISTRY_MODE'] = 'harbor'
        settings['HARBOR_ADDRESS'] = ''
        settings['HARBOR_CA'] = str(project / 'configs' / 'v1.34.11.yaml')
        node = cfg['nodes'][0]
        node['name'] = 'master1'
        node['address'] = '192.0.2.10'
        node['internal_address'] = '192.0.2.10'
        node['connection'] = 'local'
        node['data_path'] = '/data'
        node['data_mode'] = data_mode
        node['device'] = '/dev/sdb' if data_mode == 'format' else ''
        node['password_env'] = ''
        return cfg

    def test_unified_runtime_roots_and_overlap_guard(self):
        project = self._make_project('proj-roots')
        svc = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(project / 'runtime' / 'web-executor'),
            work_root=str(project / 'runtime' / 'work'),
            allowed_uid=os.getuid(),
            preview_cli=FakePreviewCLI(),
            runner=lambda *a: 0,
            trusted_uid=os.getuid(),
        )
        svc.close()

        # Overlapping data and work under project still must be rejected
        with self.assertRaises(execution.ExecutionError) as err:
            execution.ExecutionService(
                project_root=str(project),
                data_dir=str(project / 'runtime' / 'work'),
                work_root=str(project / 'runtime' / 'work'),
                allowed_uid=os.getuid(),
                preview_cli=FakePreviewCLI(),
                runner=lambda *a: 0,
                trusted_uid=os.getuid(),
            )
        self.assertEqual(err.exception.code, 'invalid_roots')

        # Arbitrary directory inside project root still rejected
        with self.assertRaises(execution.ExecutionError) as err2:
            execution.ExecutionService(
                project_root=str(project),
                data_dir=str(project / 'custom-dir'),
                work_root=str(project / 'runtime' / 'work'),
                allowed_uid=os.getuid(),
                preview_cli=FakePreviewCLI(),
                runner=lambda *a: 0,
                trusted_uid=os.getuid(),
            )
        self.assertEqual(err2.exception.code, 'invalid_roots')

    def test_smart_resume_skips_format_confirm_after_prepare_unless_changed(self):
        project = self._make_project('proj-resume')
        captured = []

        def fake_runner(job, env, emit):
            captured.append((dict(job), dict(env)))
            return 1 if len(captured) == 1 else 0

        svc = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(project / 'runtime' / 'web-executor'),
            work_root=str(project / 'runtime' / 'work'),
            allowed_uid=os.getuid(),
            preview_cli=FakePreviewCLI(),
            runner=fake_runner,
            trusted_uid=os.getuid(),
        )
        try:
            cfg = self._base_config(project, 'smart-cluster', data_mode='provision')
            prev = svc.preview(cfg)
            orig_job = svc.submit({
                'request_id': str(uuid.uuid4()),
                'plan_id': prev['plan_id'],
                'config_sha256': prev['config_sha256'],
                'acknowledged': True,
                'credentials': {},
                'debug': False,
                'confirm_cluster': 'smart-cluster',
            })
            svc.threads[orig_job['id']].join(timeout=10)
            self.assertEqual(svc.jobs[orig_job['id']]['state'], 'failed')

            # Before prepare succeeds, resume still requires confirm_cluster
            with self.assertRaises(execution.ExecutionError) as miss1:
                svc.resume_job({
                    'request_id': str(uuid.uuid4()),
                    'id': orig_job['id'],
                    'from_step': 'services-init',
                    'credentials': {},
                    'debug': False,
                })
            self.assertEqual(miss1.exception.code, 'confirmation_required')

            # Simulate prepare succeeded in workflow directory
            wf_dir = Path(orig_job['state_dir'] + '.workflow')
            wf_dir.mkdir(parents=True, exist_ok=True)
            (wf_dir / 'prepare.json').write_text(
                json.dumps({'stage': 'prepare', 'status': 'succeeded', 'run': '/tmp/r1'}),
                encoding='utf-8',
            )
            snap = svc.request('get', {'id': orig_job['id']})
            self.assertTrue(snap['prepare_succeeded'])
            self.assertEqual(snap['storage_nodes'][0]['data_path'], '/data')

            # Resuming from services-init without confirm_cluster succeeds when prepare succeeded
            resumed = svc.resume_job({
                'request_id': str(uuid.uuid4()),
                'id': orig_job['id'],
                'from_step': 'services-init',
                'credentials': {},
                'debug': False,
            })
            svc.threads[resumed['id']].join(timeout=10)
            self.assertEqual(svc.jobs[resumed['id']]['state'], 'succeeded')
            self.assertFalse(resumed['allow_format'])
            self.assertNotIn('RISE_ALLOW_FORMAT', captured[-1][1])

            # Resuming with current unchanged config from services-init also succeeds without confirm_cluster
            resumed_cfg = svc.resume_job({
                'request_id': str(uuid.uuid4()),
                'id': orig_job['id'],
                'from_step': 'services-init',
                'force_resume': True,
                'config': cfg,
                'credentials': {},
                'debug': False,
            })
            svc.threads[resumed_cfg['id']].join(timeout=10)
            self.assertEqual(svc.jobs[resumed_cfg['id']]['state'], 'succeeded')
            self.assertFalse(resumed_cfg['allow_format'])

            # Explicitly targeting prepare still requires confirmation
            with self.assertRaises(execution.ExecutionError) as miss2:
                svc.resume_job({
                    'request_id': str(uuid.uuid4()),
                    'id': orig_job['id'],
                    'from_step': 'prepare',
                    'credentials': {},
                    'debug': False,
                })
            self.assertEqual(miss2.exception.code, 'confirmation_required')

            # Changing data_path requires confirmation even after prepare
            changed_cfg = self._base_config(project, 'smart-cluster', data_mode='provision')
            changed_cfg['nodes'][0]['data_path'] = '/data2'
            with self.assertRaises(execution.ExecutionError) as miss3:
                svc.resume_job({
                    'request_id': str(uuid.uuid4()),
                    'id': orig_job['id'],
                    'from_step': 'services-init',
                    'force_resume': True,
                    'config': changed_cfg,
                    'credentials': {},
                    'debug': False,
                })
            self.assertEqual(miss3.exception.code, 'confirmation_required')
        finally:
            svc.close()

    def test_defect_regressions_env_home_clusters_provision_redeploy_dir(self):
        project = self._make_project('proj-misc')
        svc = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(project / 'runtime' / 'web-executor'),
            work_root=str(project / 'runtime' / 'work'),
            allowed_uid=os.getuid(),
            preview_cli=FakePreviewCLI(),
            runner=lambda *a: 0,
            trusted_uid=os.getuid(),
        )
        try:
            cfg = self._base_config(project, 'misc-cluster', data_mode='native')
            prev = svc.preview(cfg)
            env = svc._environment(prev, {})
            self.assertTrue(env.get('HOME'))

            state_dir = svc.cluster_dir / 'misc-cluster' / 'state'
            receipt_dir = svc.cluster_dir / 'misc-cluster' / 'state.deployment'
            wf_dir = svc.cluster_dir / 'misc-cluster' / 'state.workflow'
            state_dir.mkdir(parents=True)
            receipt_dir.mkdir(parents=True)
            wf_dir.mkdir(parents=True)
            (state_dir / 'cluster.env').write_text(config_model.export_env(cfg), encoding='utf-8')
            (receipt_dir / 'cluster.env').write_text(config_model.export_env(cfg), encoding='utf-8')
            (receipt_dir / 'status').write_text('complete\n', encoding='utf-8')
            (receipt_dir / 'id').write_text('rise-2\n', encoding='utf-8')
            (receipt_dir / 'last-run').write_text('/tmp/run2\n', encoding='utf-8')
            (receipt_dir / 'identity.json').write_text('[]\n', encoding='utf-8')
            # Array JSON inside .workflow must not break _read_cluster_record
            (wf_dir / 'identity.json').write_text('[{"name":"master1"}]\n', encoding='utf-8')
            clusters = svc.clusters()['clusters']
            self.assertEqual(len(clusters), 1)
            self.assertEqual(clusters[0]['cluster_name'], 'misc-cluster')

            # expand_workers accepts provision mode with confirm_cluster
            worker_node = dict(
                cfg['nodes'][0],
                name='worker9',
                address='192.0.2.99',
                internal_address='192.0.2.99',
                connection='ssh',
                roles=['worker'],
                data_mode='provision',
                data_path='/data',
                password_env='NODE9_PASSWORD',
            )
            expand_job = svc.expand_workers({
                'request_id': str(uuid.uuid4()),
                'cluster_name': 'misc-cluster',
                'new_nodes': [worker_node],
                'confirm_cluster': 'misc-cluster',
                'credentials': {'node:worker9': 'NodeSecret123'},
                'debug': False,
            })
            svc.threads[expand_job['id']].join(timeout=10)
            self.assertTrue(expand_job['allow_format'])
            self.assertEqual(svc.jobs[expand_job['id']]['state'], 'succeeded')

            # redeploy accepts directory artifact with manifests.yaml & SHA256SUMS
            shutil.rmtree(state_dir)
            (receipt_dir / 'status').write_text('reset\n', encoding='utf-8')
            (receipt_dir / 'etcd-data-cleared').write_text('true\n', encoding='utf-8')
            redeploy_job = svc.redeploy_cluster({
                'request_id': str(uuid.uuid4()),
                'cluster_name': 'misc-cluster',
                'confirm_cluster': 'misc-cluster',
                'artifact_file': str(project / 'artifact' / 'kubekey'),
                'credentials': {},
                'debug': False,
            })
            svc.threads[redeploy_job['id']].join(timeout=10)
            self.assertEqual(svc.jobs[redeploy_job['id']]['state'], 'succeeded')
        finally:
            svc.close()

    def test_shell_and_playbook_regression_contracts(self):
        scale_sh = (ROOT / 'scale-worker.sh').read_text(encoding='utf-8')
        workflow_sh = (ROOT / 'lib' / 'workflow.sh').read_text(encoding='utf-8')
        reset_net = (ROOT / 'kk-project' / 'roles' / 'rise' / 'reset-network' / 'files' / 'reset-network.sh').read_text(encoding='utf-8')
        harbor_main = (ROOT / 'kk-project' / 'roles' / 'image-registry' / 'harbor' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        kernel_sh = (ROOT / 'kk-project' / 'roles' / 'rise' / 'kernel' / 'files' / 'kernel.sh').read_text(encoding='utf-8')
        pack_sh = (ROOT / 'tools' / 'pack-release.sh').read_text(encoding='utf-8')
        self.assertIn('services_run apply', scale_sh)
        self.assertIn('DELIVERY_STEP=true LIVE_RENDER=true render_configs', scale_sh)
        self.assertIn('services_run verify || return 1', workflow_sh)
        self.assertIn('tmp_dir=/tmp/kubekey-harbor', workflow_sh)
        self.assertIn('tmp_dir=/tmp/kubekey-k8s', workflow_sh)
        self.assertIn('verify_timeout=600', workflow_sh)
        self.assertIn("proto 80", reset_net)
        self.assertIn('/harbor/prepare', harbor_main)
        self.assertNotIn('apt-mark showhold | grep -qxF', kernel_sh)
        self.assertIn('${BASE_NAME}/runtime', pack_sh)
        self.assertIn('${BASE_NAME}/assets', pack_sh)
        harbor_sh = (ROOT / 'lib' / 'harbor.sh').read_text(encoding='utf-8')
        self.assertIn('RENDER_ONLY_NO_SECRET', harbor_sh)
        deploy_sh = (ROOT / 'deploy.sh').read_text(encoding='utf-8')
        self.assertNotIn('密码为本次输入值', deploy_sh)
        self.assertNotIn('保留 state/ 与 logs/', deploy_sh)
        start = deploy_sh.index('print_delivery_summary() {')
        end = deploy_sh.index('\n}\n', start) + 3
        fn_body = deploy_sh[start:end]
        redeploy_script = f'''
set -euo pipefail
log() {{ printf '[INFO] %s\\n' "$*"; }}
parse_node() {{ NODE_NAME=master1; NODE_ADDRESS=192.168.10.100; NODE_ROLES=control_plane,worker,etcd,registry; }}
active_node_lines() {{ printf 'master1\\n'; }}
{fn_body}
stage=redeploy-run COMPONENTS=k8s REGISTRY_MODE=harbor KUBE_VERSION=v1.36.4
HARBOR_DOMAIN=harbor.ha.local HARBOR_PORT=443
CLUSTER_DIR="{self.tmp}/cluster/demo"
mkdir -p "$CLUSTER_DIR/state" "$CLUSTER_DIR/runs" "$CLUSTER_DIR/ledger"
STATE_DIR="$CLUSTER_DIR/state" RISE_RUNS_DIR="$CLUSTER_DIR/runs" RUN_DIR="$CLUSTER_DIR/runs/r1" ROOT="{ROOT}"
print_delivery_summary
'''
        import subprocess
        out = subprocess.run(['bash', '-c', redeploy_script], capture_output=True, text=True, check=True).stdout
        self.assertIn('重新部署流程完成', out)
        self.assertIn('重新部署 K8s（复用原受管 Harbor） / Kubernetes v1.36.4', out)
        self.assertIn('复用已有受管 Harbor；用户 admin，原管理员密码保持不变', out)
        self.assertIn(f'请保留目录 {self.tmp}/cluster/demo（含 state、runs 与 ledger）', out)
        self.assertIn('按实际业务负载复核业务网络与业务 PVC 读写', out)

    def test_standalone_harbor_discovery_and_web_three_mode_contracts(self):
        project = self._make_project('proj-harbor-only')
        svc = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(project / 'runtime' / 'web-executor'),
            work_root=str(project / 'runtime' / 'work'),
            allowed_uid=os.getuid(),
            preview_cli=FakePreviewCLI(),
            runner=lambda *a: 0,
            trusted_uid=os.getuid(),
        )
        try:
            # 1) Standalone HA Harbor submission via Web
            h_cfg = self._base_config(project, 'harbor-only-demo', data_mode='existing')
            h_cfg['settings']['COMPONENTS'] = 'harbor'
            h_cfg['settings']['REGISTRY_MODE'] = 'ha-harbor'
            h_cfg['settings']['HARBOR_VIP'] = '192.0.2.111'
            h_cfg['settings']['HARBOR_ADDRESS'] = ''
            h_cfg['settings']['HARBOR_CA'] = ''
            h_cfg['nodes'][0]['name'] = 'harbor1'
            h_cfg['nodes'][0]['roles'] = ['registry']
            node2 = dict(
                h_cfg['nodes'][0], name='harbor2', address='192.0.2.11', internal_address='192.0.2.11',
                connection='ssh', roles=['registry'], password_env='N2_PW',
            )
            h_cfg['nodes'].append(node2)
            prev_h = svc.preview(h_cfg)
            job_h = svc.submit({
                'request_id': str(uuid.uuid4()),
                'plan_id': prev_h['plan_id'],
                'config_sha256': prev_h['config_sha256'],
                'acknowledged': True,
                'credentials': {'harbor': 'Harbor@123456', 'node:harbor2': 'NodeSecret123'},
                'debug': False,
            })
            svc.threads[job_h['id']].join(timeout=10)
            self.assertEqual(svc.jobs[job_h['id']]['state'], 'succeeded')

            # 2) Discover standalone Harbor receipt (state.harbor / state.harbor.deployment)
            h_state = svc.cluster_dir / 'harbor-only-demo' / 'state.harbor'
            h_receipt = svc.cluster_dir / 'harbor-only-demo' / 'state.harbor.deployment'
            h_state.mkdir(parents=True)
            h_receipt.mkdir(parents=True)
            (h_state / 'cluster.env').write_text(config_model.export_env(h_cfg), encoding='utf-8')
            (h_receipt / 'cluster.env').write_text(config_model.export_env(h_cfg), encoding='utf-8')
            (h_receipt / 'status').write_text('complete\n', encoding='utf-8')
            (h_state / 'harbor-ca.pem').write_text('-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----\n', encoding='utf-8')
            clusters = svc.clusters()['clusters']
            self.assertEqual(len(clusters), 1)
            c = clusters[0]
            self.assertEqual(c['components'], 'harbor')
            self.assertEqual(c['harbor_vip'], '192.0.2.111')
            self.assertEqual(c['harbor_ca_path'], str(h_state / 'harbor-ca.pem'))
            self.assertFalse(c['expandable'])
            self.assertFalse(c['resettable'])
            self.assertFalse(c['redeployable'])

            # 3) Standalone K8s targeting unified external-registry works without Harbor password
            k_cfg = self._base_config(project, 'k8s-only-demo', data_mode='existing')
            k_cfg['settings']['COMPONENTS'] = 'k8s'
            k_cfg['settings']['REGISTRY_MODE'] = 'external-registry'
            k_cfg['settings']['EXTERNAL_REGISTRY_URL'] = 'https://harbor.rise.io'
            k_cfg['settings']['REGISTRY_USERNAME'] = ''
            k_cfg['settings']['REGISTRY_UPLOAD'] = False
            k_cfg['settings']['HARBOR_ADDRESS'] = '192.0.2.111'
            k_cfg['settings']['HARBOR_CA'] = c['harbor_ca_path']
            prev_k = svc.preview(k_cfg)
            job_k = svc.submit({
                'request_id': str(uuid.uuid4()),
                'plan_id': prev_k['plan_id'],
                'config_sha256': prev_k['config_sha256'],
                'acknowledged': True,
                'credentials': {},
                'debug': False,
            })
            svc.threads[job_k['id']].join(timeout=10)
            self.assertEqual(svc.jobs[job_k['id']]['state'], 'succeeded')
        finally:
            svc.close()

        html = (ROOT / 'web' / 'static' / 'index.html').read_text(encoding='utf-8')
        app = (ROOT / 'web' / 'static' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('id="preset-harbor"', html)
        self.assertNotIn('id="preset-harbor-single"', html)
        self.assertNotIn('id="preset-harbor-ha"', html)
        self.assertIn("n2.name = 'harbor2'", app)
        self.assertIn('id="preset-k8s-only"', html)
        self.assertIn('对接此 Harbor 部署 K8s', app)
        for k in ('REGISTRY_MODE', 'HARBOR_VIP', 'HARBOR_ADDRESS', 'HARBOR_CA'):
            self.assertIn(k, app[:app.index('PRECHECK_SERVICE_KEYS')])

    def test_p1_and_p2_defect_fixes_contracts_and_behavior(self):
        import importlib.util
        import subprocess

        # P1-3: Harbor-only normalize_config converges NFS_MODE=none and LOCAL_STORAGE=False
        norm_harbor = config_model.normalize_config({
            'schema_version': 1,
            'settings': {'COMPONENTS': 'harbor', 'REGISTRY_MODE': 'ha-harbor', 'NFS_MODE': 'new', 'LOCAL_STORAGE': True},
            'nodes': [],
        })
        self.assertEqual(norm_harbor['settings']['NFS_MODE'], 'none')
        self.assertEqual(norm_harbor['settings']['NFS_NODE'], '')
        self.assertFalse(norm_harbor['settings']['NFS_CSI_ENABLED'])
        self.assertFalse(norm_harbor['settings']['LOCAL_STORAGE'])

        # P1-1: registry role links/verifies /var/lib/containerd via declarative manifest
        storage_sh = (ROOT / 'kk-project' / 'roles' / 'rise' / 'storage' / 'files' / 'storage.sh').read_text(encoding='utf-8')
        verify_init = (ROOT / 'node_scripts' / 'verify-init.sh').read_text(encoding='utf-8')
        manifest = json.loads((ROOT / 'configs' / 'managed-resources.json').read_text(encoding='utf-8'))
        containerd_item = next(r for r in manifest['runtime_resources'] if r['id'] == 'containerd')
        self.assertEqual(set(containerd_item['roles']), {'registry', 'control_plane', 'worker'})
        self.assertIn('for_each_managed_resource', storage_sh)
        self.assertIn('for_each_managed_resource', verify_init)

        # P1-2: HA replication extracted outside install.yaml into main.yaml and idempotent on 409
        harbor_main = (ROOT / 'kk-project' / 'roles' / 'image-registry' / 'harbor' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        harbor_install = (ROOT / 'kk-project' / 'roles' / 'image-registry' / 'harbor' / 'tasks' / 'install.yaml').read_text(encoding='utf-8')
        harbor_ha = (ROOT / 'kk-project' / 'roles' / 'image-registry' / 'harbor' / 'tasks' / 'ha-replication.yaml').read_text(encoding='utf-8')
        harbor_rep_sh = (ROOT / 'kk-project' / 'roles' / 'image-registry' / 'harbor' / 'templates' / 'harbor-replications.sh').read_text(encoding='utf-8')
        self.assertIn('include_tasks: ha-replication.yaml', harbor_main)
        self.assertNotIn('harbor-replications.sh', harbor_install)
        self.assertIn('harbor-replications.sh', harbor_ha)
        self.assertIn('"409"', harbor_rep_sh)

        # P1-7: hosts.sh tolerates/cleans standard 127.0.1.1 <hostname> while rejecting real IP conflicts
        hosts_file = Path(self.tmp) / 'hosts.p1_7'
        hosts_file.write_text('127.0.0.1 localhost\n127.0.1.1 node1 alias-other\n192.168.10.99 real-conflict\n', encoding='utf-8')
        res_hosts = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'hosts' / 'files' / 'hosts.sh'), '192.168.10.100 node1'],
            env={'PATH': '/usr/bin:/bin', 'HOSTS_FILE': str(hosts_file)},
            capture_output=True, text=True,
        )
        self.assertEqual(res_hosts.returncode, 0, msg=res_hosts.stderr + res_hosts.stdout)
        txt_hosts = hosts_file.read_text(encoding='utf-8')
        self.assertIn('127.0.1.1 alias-other', txt_hosts)
        self.assertIn('192.168.10.100 node1 # rise-deploy cluster', txt_hosts)
        res_real_conflict = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'hosts' / 'files' / 'hosts.sh'), '192.168.10.101 real-conflict'],
            env={'PATH': '/usr/bin:/bin', 'HOSTS_FILE': str(hosts_file)},
            capture_output=True, text=True,
        )
        self.assertNotEqual(res_real_conflict.returncode, 0)

        # P1-5: cluster_verify.http retries transient Command timed out errors inside 40s window
        spec = importlib.util.spec_from_file_location('rise_cluster_verify', str(ROOT / 'lib' / 'cluster_verify.py'))
        cv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cv)

        class StubVerifier(cv.Acceptance):
            def __init__(self):
                self.calls = 0
                self.argvs = []
                self.loader = 'ld-linux-x86-64.so.2'

            def owned(self, kind, name):
                if kind == 'Pod':
                    return {'status': {'podIP': '10.0.0.5'}}
                return {'spec': {'clusterIP': '10.96.0.5'}}

            def execute(self, pod_key, argv, input=None, check=True, timeout=35):
                self.calls += 1
                self.argvs.append(list(argv))
                if self.calls == 1:
                    raise RuntimeError('Command timed out in phase pod-service-pvc')
                return {'returncode': 0, 'stdout': 'ok-payload', 'stderr': ''}

        sv = StubVerifier()
        sv.namespace = 'rise-verify-test'
        sv.dns_domain = 'cluster.local'
        out_http = sv.http('server-a', 'ok-payload')
        self.assertEqual(len(out_http), 3)
        self.assertGreaterEqual(sv.calls, 4)
        self.assertTrue(all('/tmp/rise-tools/curl' in a for a in sv.argvs))
        self.assertTrue(all('wget' not in a for a in sv.argvs))

        # BusyBox staging uses resolve_asset_subpath (not legacy $ROOT/tools),
        # cluster_verify bundles NSS siblings for glibc <= 2.33, and mixed-arch downgrades cross-node.
        artifact_sh = (ROOT / 'lib' / 'artifact.sh').read_text(encoding='utf-8')
        self.assertIn('resolve_asset_subpath "tools/$NODE_ARCH/busybox"', artifact_sh)
        self.assertNotIn('[ -f "$ROOT/tools/$NODE_ARCH/busybox" ]', artifact_sh)
        cv_py = (ROOT / 'lib' / 'cluster_verify.py').read_text(encoding='utf-8')
        self.assertIn('libnss_files.so.2', cv_py)
        self.assertIn('libnss_dns.so.2', cv_py)
        cv_sh = (ROOT / 'lib' / 'cluster-verify.sh').read_text(encoding='utf-8')
        self.assertIn('k8s_arch_count', cv_sh)
        self.assertIn('verify_mode=selected-node', cv_sh)

        # P1-6 & P2-3: component_choose_playbook on redeploy-run, DECLARED_COMPONENTS preservation, post-verify refresh
        comp_sh = (ROOT / 'lib' / 'components.sh').read_text(encoding='utf-8')
        self.assertIn('stage:-', comp_sh)
        self.assertIn('playbooks/create_k8s.yaml', comp_sh)
        cstate_sh = (ROOT / 'lib' / 'cluster-state.sh').read_text(encoding='utf-8')
        self.assertIn('DECLARED_COMPONENTS', cstate_sh)
        post_verify_sh = (ROOT / 'lib' / 'post-verify.sh').read_text(encoding='utf-8')
        self.assertIn('workflow_refresh_preparation_evidence', post_verify_sh)

        # P2-2 & P2-4: clear_expansion archives .expansion and clears pending_expansion; UI blocks conflicted probe & next-step-3
        project = self._make_project('proj-clear-exp')
        svc = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(project / 'runtime' / 'web-executor'),
            work_root=str(project / 'runtime' / 'work'),
            allowed_uid=os.getuid(),
            preview_cli=FakePreviewCLI(),
            runner=lambda *a: 0,
            trusted_uid=os.getuid(),
        )
        try:
            cdir = svc.cluster_dir / 'exp-demo'
            st = cdir / 'state'
            rcpt = cdir / 'state.deployment'
            exp = cdir / 'state.expansion'
            st.mkdir(parents=True)
            rcpt.mkdir(parents=True)
            exp.mkdir(parents=True)
            cfg = self._base_config(project, 'exp-demo', data_mode='native')
            (st / 'cluster.env').write_text(config_model.export_env(cfg), encoding='utf-8')
            (rcpt / 'status').write_text('complete\n', encoding='utf-8')
            (rcpt / 'id').write_text('id-1\n', encoding='utf-8')
            (rcpt / 'last-run').write_text('/tmp/r\n', encoding='utf-8')
            (rcpt / 'identity.json').write_text('[]\n', encoding='utf-8')
            self.assertTrue(svc.clusters()['clusters'][0]['pending_expansion'])
            with self.assertRaises(execution.ExecutionError):
                svc.clear_expansion({'cluster_name': 'exp-demo', 'confirm_cluster': 'wrong'})
            res_clr = svc.clear_expansion({'cluster_name': 'exp-demo', 'confirm_cluster': 'exp-demo', 'state_dir': str(st)})
            self.assertTrue(res_clr['cleared_expansion'])
            self.assertFalse(exp.exists())
            self.assertFalse(svc.clusters()['clusters'][0]['pending_expansion'])
        finally:
            svc.close()

        app = (ROOT / 'web' / 'static' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('/api/execution/clear-expansion', app)
        self.assertIn('expandProbeBlocked', app)
        self.assertIn('state.validatedGeneration !== state.generation', app)

    def test_uninstall_pkill_exact_and_harbor_curl_noproxy(self):
        uninstall_root = ROOT / 'kk-project' / 'roles' / 'uninstall'
        for yaml_file in uninstall_root.rglob('*.yaml'):
            body = yaml_file.read_text(encoding='utf-8')
            self.assertNotIn('pgrep -f', body, msg=f'unsafe pgrep -f in {yaml_file}')
        k8s_uninstall = (uninstall_root / 'kubernetes' / 'tasks' / 'kubernetes.yaml').read_text(encoding='utf-8')
        self.assertIn('pkill -9 -x', k8s_uninstall)
        self.assertIn('kube-controller', k8s_uninstall)

        harbor_root = ROOT / 'kk-project' / 'roles' / 'image-registry' / 'harbor'
        for rel in (
            'tasks/main.yaml',
            'tasks/ha-replication.yaml',
            'templates/harbor-registries.sh',
            'templates/harbor-replications.sh',
        ):
            text = (harbor_root / rel).read_text(encoding='utf-8')
            self.assertIn("--noproxy '*'", text, msg=f'missing --noproxy in {rel}')
            self.assertNotIn('did not became health', text, msg=f'typo in {rel}')

    def test_kubekey_staging_perms_conflict_gate_and_cli_auto_sha(self):
        import hashlib
        import subprocess

        native_root = (ROOT / 'kk-project' / 'roles' / 'native' / 'root' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        self.assertIn('chmod 1777 /tmp/kubekey "$TMP_DIR"', native_root)
        self.assertNotIn('chmod 0700 /tmp/kubekey', native_root)

        for role in ('ntp', 'nfs-server', 'nfs-client'):
            role_yaml = (ROOT / 'kk-project' / 'roles' / 'rise' / role / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
            self.assertIn('chmod 1777 /tmp/kubekey', role_yaml, msg=f'rise/{role} must keep /tmp/kubekey 1777')
            self.assertNotIn('chmod 700 /etc/kubekey/rise /etc/kubekey/rise/evidence /tmp/kubekey', role_yaml)

        for rel in (
            'kk-project/roles/image-registry/push/tasks/main.yaml',
            'kk-project/roles/precheck/image-registry/network/templates/check.sh',
            'kk-project/roles/kubernetes/sync-etcd-config/tasks/main.yaml',
            'kk-project/roles/kubernetes/upgrade-kubernetes/tasks/main.yaml',
        ):
            body = (ROOT / rel).read_text(encoding='utf-8')
            self.assertIn("--noproxy '*'", body, msg=f'missing --noproxy in {rel}')

        local_preflight = (ROOT / 'lib' / 'local-preflight.py').read_text(encoding='utf-8')
        self.assertIn("('x86_64','amd64','aarch64','arm64')", local_preflight)
        self.assertIn("node_arch=host.get('normalized_arch','amd64')", local_preflight)

        workflow_sh = (ROOT / 'lib' / 'workflow.sh').read_text(encoding='utf-8')
        self.assertIn('RUN_DIR="$RUN_DIR/access-check" bash "$ROOT/check.sh" --env "$WF_SOURCE"\n', workflow_sh)
        self.assertNotIn('access-check" bash "$ROOT/check.sh" --env "$WF_SOURCE" --collect-only', workflow_sh)
        self.assertIn('离线部署必须填写 ARTIFACT_SHA256', workflow_sh)

        # CLI load_env auto-resolves blank ARTIFACT_SHA256 for directory artifacts
        project = self._make_project('proj-auto-sha')
        art_dir = project / 'artifact' / 'kubekey'
        expected_sha = hashlib.sha256((art_dir / 'SHA256SUMS').read_bytes()).hexdigest()
        env_file = Path(self.tmp) / 'auto-sha.env'
        cfg = self._base_config(project, 'autoshademo', data_mode='native')
        cfg['settings']['HARBOR_CA'] = ''
        cfg['settings']['NTP_NODE'] = 'master1'
        cfg['settings']['NFS_NODE'] = 'master1'
        cfg['settings']['ARTIFACT_FILE'] = str(art_dir)
        cfg['settings']['ARTIFACT_SHA256'] = ''
        env_file.write_text(config_model.export_env(cfg), encoding='utf-8')
        bash_bin = '/opt/homebrew/bin/bash' if Path('/opt/homebrew/bin/bash').exists() else 'bash'
        res = subprocess.run(
            [bash_bin, '-c', f'. "{ROOT}/lib/common.sh"; load_env "{env_file}"; printf "%s" "$ARTIFACT_SHA256"'],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertEqual(res.stdout.strip(), expected_sha)

    def test_web_reset_all_supports_harbor_and_releases_claim(self):
        project = self._make_project('proj-reset-all')
        captured_jobs = []

        def fake_runner(job, env, emit):
            captured_jobs.append(dict(job))
            return 0

        svc = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(project / 'runtime' / 'web-executor'),
            work_root=str(project / 'runtime' / 'work'),
            allowed_uid=os.getuid(),
            preview_cli=FakePreviewCLI(),
            runner=fake_runner,
            trusted_uid=os.getuid(),
        )
        try:
            # 1) K8s cluster: submit -> complete -> reset --all -> claim released -> fresh submit succeeds
            cfg = self._base_config(project, 'reset-all-k8s', data_mode='native')
            prev = svc.preview(cfg)
            j1 = svc.submit({
                'request_id': str(uuid.uuid4()),
                'plan_id': prev['plan_id'],
                'config_sha256': prev['config_sha256'],
                'acknowledged': True,
                'credentials': {},
                'debug': False,
            })
            svc.threads[j1['id']].join(timeout=10)
            state_file = svc.cluster_dir / 'reset-all-k8s' / 'state.state.json'
            self.assertTrue(state_file.is_file())

            st = svc.cluster_dir / 'reset-all-k8s' / 'state'
            rcpt = svc.cluster_dir / 'reset-all-k8s' / 'state.deployment'
            st.mkdir(parents=True, exist_ok=True)
            rcpt.mkdir(parents=True, exist_ok=True)
            (st / 'cluster.env').write_text(config_model.export_env(cfg), encoding='utf-8')
            (rcpt / 'status').write_text('complete\n', encoding='utf-8')
            (rcpt / 'id').write_text('id-ra-1\n', encoding='utf-8')
            (rcpt / 'last-run').write_text('/tmp/ra1\n', encoding='utf-8')
            (rcpt / 'identity.json').write_text('[]\n', encoding='utf-8')

            listed = {c['cluster_name']: c for c in svc.clusters()['clusters']}
            self.assertTrue(listed['reset-all-k8s']['resettable'])
            self.assertTrue(listed['reset-all-k8s']['resettable_all'])

            j_reset = svc.reset_cluster({
                'request_id': str(uuid.uuid4()),
                'cluster_name': 'reset-all-k8s',
                'confirm_cluster': 'reset-all-k8s',
                'reset_all': True,
                'credentials': {},
                'debug': False,
            })
            svc.threads[j_reset['id']].join(timeout=10)
            self.assertEqual(svc.jobs[j_reset['id']]['state'], 'succeeded')
            self.assertTrue(captured_jobs[-1]['reset_all'])
            self.assertEqual(captured_jobs[-1]['confirm_token'], 'RESET-ALL:reset-all-k8s')
            self.assertFalse(state_file.exists(), 'reset --all success must release cluster state')

            # Fresh deploy with the same cluster name must now succeed without 409 cluster_claimed
            prev2 = svc.preview(cfg)
            j2 = svc.submit({
                'request_id': str(uuid.uuid4()),
                'plan_id': prev2['plan_id'],
                'config_sha256': prev2['config_sha256'],
                'acknowledged': True,
                'credentials': {},
                'debug': False,
            })
            svc.threads[j2['id']].join(timeout=10)
            self.assertEqual(svc.jobs[j2['id']]['state'], 'succeeded')

            # 2) Standalone Harbor: resettable=False, resettable_all=True; default reset rejected, reset --all succeeds
            h_cfg = self._base_config(project, 'harbor-ra', data_mode='existing')
            h_cfg['settings']['COMPONENTS'] = 'harbor'
            h_cfg['settings']['REGISTRY_MODE'] = 'harbor'
            h_cfg['settings']['HARBOR_CA'] = ''
            h_cfg['nodes'][0]['name'] = 'harbor1'
            h_cfg['nodes'][0]['roles'] = ['registry']
            h_st = svc.cluster_dir / 'harbor-ra' / 'state.harbor'
            h_rcpt = svc.cluster_dir / 'harbor-ra' / 'state.harbor.deployment'
            h_st.mkdir(parents=True, exist_ok=True)
            h_rcpt.mkdir(parents=True, exist_ok=True)
            (h_st / 'cluster.env').write_text(config_model.export_env(h_cfg), encoding='utf-8')
            (h_rcpt / 'status').write_text('complete\n', encoding='utf-8')
            (h_rcpt / 'id').write_text('id-h-1\n', encoding='utf-8')
            (h_rcpt / 'last-run').write_text('/tmp/rh1\n', encoding='utf-8')
            (h_rcpt / 'identity.json').write_text('[]\n', encoding='utf-8')
            h_state_file = svc.cluster_dir / 'harbor-ra' / 'state.state.json'
            h_state_file.write_text('{"schema":1,"cluster_name":"harbor-ra","state_dir":"' + str(svc.cluster_dir / 'harbor-ra' / 'state') + '"}', encoding='utf-8')

            listed_h = {c['cluster_name']: c for c in svc.clusters()['clusters']}['harbor-ra']
            self.assertFalse(listed_h['resettable'])
            self.assertTrue(listed_h['resettable_all'])

            with self.assertRaises(execution.ExecutionError) as err_h:
                svc.reset_cluster({
                    'request_id': str(uuid.uuid4()),
                    'cluster_name': 'harbor-ra',
                    'confirm_cluster': 'harbor-ra',
                    'reset_all': False,
                    'credentials': {},
                    'debug': False,
                })
            self.assertEqual(err_h.exception.code, 'unsupported_operation')

            j_hr = svc.reset_cluster({
                'request_id': str(uuid.uuid4()),
                'cluster_name': 'harbor-ra',
                'confirm_cluster': 'harbor-ra',
                'reset_all': True,
                'credentials': {},
                'debug': False,
            })
            svc.threads[j_hr['id']].join(timeout=10)
            self.assertEqual(svc.jobs[j_hr['id']]['state'], 'succeeded')
            self.assertEqual(captured_jobs[-1]['confirm_token'], 'RESET-ALL:harbor-ra')
            self.assertFalse(h_state_file.exists())
        finally:
            svc.close()

    def test_20261220_qa_closure_regressions(self):
        # F1 + F7 + F10: reset --all symmetrically cleans runtime subdirs, symlinks, drop-ins, and registry hosts via manifest
        reset_support = (ROOT / 'kk-project' / 'roles' / 'rise' / 'reset-support' / 'files' / 'reset-support.sh').read_text(encoding='utf-8')
        self.assertIn('rise-deploy (cluster|registry)', reset_support)
        self.assertIn('for_each_managed_resource _cleanup_resource', reset_support)
        self.assertIn('/usr/local/bin/docker-compose', reset_support)

        reset_sh = (ROOT / 'reset.sh').read_text(encoding='utf-8')
        self.assertIn('rise_data_path:', reset_sh)
        self.assertIn('rise_harbor_source:', reset_sh)
        self.assertIn('MANAGED_REGISTRY_HOSTS_REGEX', reset_sh)

        # F5: pack-release.sh auto-updates SHA256SUMS in output dir
        pack_sh = (ROOT / 'tools' / 'pack-release.sh').read_text(encoding='utf-8')
        self.assertIn('SUMS_FILE="${OUT_DIR}/SHA256SUMS"', pack_sh)
        self.assertIn('mv -f "$TMP_SUMS" "$SUMS_FILE"', pack_sh)

        # F6: workflow_main checks controller WORK_DIR disk space before mutating nodes
        wf_sh = (ROOT / 'lib' / 'workflow.sh').read_text(encoding='utf-8')
        self.assertIn('if [ "$requested" != access ] && [ "$requested" != ledger ]; then\n        check_work_disk "$WORK_DIR"', wf_sh)
        exec_py = (ROOT / 'web' / 'execution.py').read_text(encoding='utf-8')
        self.assertIn('根盘空间不足预警', exec_py)

        # F8: defaults role preserves 1777 sticky bit when recreating tmp_dir
        defaults_tasks = (ROOT / 'kk-project' / 'roles' / 'defaults' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        self.assertIn('mkdir -m 1777 -p {{ .tmp_dir }}', defaults_tasks)
        self.assertNotIn('mkdir -m 777 -p {{ .tmp_dir }}', defaults_tasks)

        # F9: post-verify.sh backfills access/services-init evidence on redeploy
        post_verify = (ROOT / 'lib' / 'post-verify.sh').read_text(encoding='utf-8')
        self.assertIn('cp "$WF_DIR/identity.json" "$saved_run/access.json"', post_verify)
        self.assertIn('workflow_write services-init succeeded', post_verify)

    def test_e2e_regression_script_dry_run_and_builders(self):
        import importlib.util
        import subprocess

        script = ROOT / 'tools' / 'e2e-regression.py'
        self.assertTrue(script.is_file())
        res = subprocess.run(
            [sys.executable, str(script), '--dry-run'],
            capture_output=True, text=True, check=True,
        )
        dry = json.loads(res.stdout)
        self.assertEqual(dry['mode'], 'dry-run')
        self.assertEqual(dry['scenarios'], ['A', 'B', 'C', 'D', 'E'])
        self.assertEqual(dry['nodes'], ['node1', 'node2', 'node3', 'node4'])

        spec = importlib.util.spec_from_file_location('rise_e2e_regression', str(script))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        schema_resp = {
            'default_config': config_model.default_config(),
            'suggestions': {'artifact_file': {'value': '/data/assets/kubekey'}},
        }
        topo = mod.load_topology('')

        cfg_a = config_model.normalize_config(mod.build_scenario_a_config(schema_resp, topo))
        self.assertEqual(cfg_a['settings']['COMPONENTS'], 'all')
        self.assertEqual(cfg_a['settings']['ENDPOINT_TYPE'], 'kube-vip')
        self.assertEqual(cfg_a['settings']['REGISTRY_MODE'], 'ha-harbor')
        self.assertEqual(len(cfg_a['nodes']), 3)

        cfg_d = config_model.normalize_config(mod.build_scenario_d_single_config(schema_resp, topo))
        self.assertEqual(cfg_d['settings']['COMPONENTS'], 'all')
        self.assertEqual(cfg_d['settings']['ENDPOINT_TYPE'], 'local')
        self.assertEqual(cfg_d['settings']['REGISTRY_MODE'], 'harbor')
        self.assertEqual(len(cfg_d['nodes']), 1)

        raw_e = mod.build_scenario_e_harbor_config(schema_resp, topo)
        self.assertEqual(raw_e['settings']['NTP_NODE'], 'node2')
        self.assertEqual(raw_e['settings']['NFS_MODE'], 'none')
        self.assertEqual(raw_e['settings']['NFS_NODE'], '')
        self.assertFalse(raw_e['settings']['LOCAL_STORAGE'])
        cfg_e = config_model.normalize_config(raw_e)
        self.assertEqual(cfg_e['settings']['COMPONENTS'], 'harbor')
        self.assertEqual(cfg_e['settings']['REGISTRY_MODE'], 'harbor')
        self.assertEqual(cfg_e['settings']['NFS_MODE'], 'none')
        self.assertEqual(len(cfg_e['nodes']), 1)

    def test_v4_0_11_managed_resources_manifest_and_race_fixes(self):
        import importlib.util
        import subprocess

        spec_mod = importlib.util.spec_from_file_location('rise_managed_resources', str(ROOT / 'lib' / 'managed_resources.py'))
        mr = importlib.util.module_from_spec(spec_mod)
        spec_mod.loader.exec_module(mr)
        manifest = mr.load_manifest()
        expected_spec = mr.shell_spec(manifest)
        self.assertEqual([r['id'] for r in manifest['runtime_resources']], ['containerd', 'docker', 'harbor', 'kubelet'])
        self.assertEqual(manifest['dropin_name'], 'rise-data.conf')
        res_cli = subprocess.run(
            [sys.executable, str(ROOT / 'lib' / 'managed_resources.py'), '--shell-spec'],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(res_cli.stdout.strip(), expected_spec)

        for rel in (
            'kk-project/roles/rise/storage/files/storage.sh',
            'node_scripts/verify-init.sh',
            'kk-project/roles/rise/reset-support/files/reset-support.sh',
        ):
            body = (ROOT / rel).read_text(encoding='utf-8')
            self.assertIn(f"DEFAULT_MANAGED_SPEC='{expected_spec}'", body, msg=f'fallback spec drift in {rel}')

        e2e_py = (ROOT / 'tools' / 'e2e-regression.py').read_text(encoding='utf-8')
        self.assertIn('managed_resources.load_manifest()', e2e_py)
        self.assertIn('幂等跳过重复扩容', e2e_py)

        ntp_sh = (ROOT / 'kk-project' / 'roles' / 'rise' / 'ntp' / 'files' / 'ntp.sh').read_text(encoding='utf-8')
        self.assertIn('iburst minpoll 4 maxpoll 6', ntp_sh)
        self.assertIn('tracking_ready()', ntp_sh)
        self.assertIn('chronyc -n -c tracking', ntp_sh)
        self.assertIn('chronyc burst 4/4', ntp_sh)
        self.assertIn('重启以清除退避并触发 iburst', ntp_sh)

        defaults_tasks = (ROOT / 'kk-project' / 'roles' / 'defaults' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        self.assertIn('flock -w 30 9', defaults_tasks)
        self.assertIn('/tmp/.kubekey-tmp-dir.lock', defaults_tasks)

        # 4) Never pass comma-containing managed_* specs through KubeKey --set; inject via YAML instead
        reset_sh = (ROOT / 'reset.sh').read_text(encoding='utf-8')
        self.assertIn('--inject-yaml "$RUN_DIR/reset-config.yaml"', reset_sh)
        self.assertNotIn('--set "rise.managed_', reset_sh)
        cfg_plain = Path(self.tmp) / 'reset-plain.yaml'
        cfg_plain.write_text('apiVersion: kubekey.kubesphere.io/v1\nkind: Config\nspec:\n  zone: "cn"\n', encoding='utf-8')
        mr.inject_yaml(cfg_plain, manifest)
        txt_plain = cfg_plain.read_text(encoding='utf-8')
        self.assertIn('  rise:\n', txt_plain)
        self.assertIn(f'    managed_resources_spec: {json.dumps(expected_spec)}', txt_plain)
        # Re-injecting is idempotent (no duplicate keys)
        mr.inject_yaml(cfg_plain, manifest)
        self.assertEqual(txt_plain, cfg_plain.read_text(encoding='utf-8'))

        # 5) cluster_verify.py must stage + atomically rename and publish .ready after verification (prevents ETXTBSY)
        cv_py = (ROOT / 'lib' / 'cluster_verify.py').read_text(encoding='utf-8')
        self.assertIn('/tmp/rise-tools.staging', cv_py)
        self.assertIn('mv /tmp/rise-tools.staging /tmp/rise-tools', cv_py)
        self.assertIn('until test -f /tmp/rise-tools/.ready', cv_py)
        self.assertIn(': > /tmp/rise-tools/.ready', cv_py)
        self.assertNotIn('until test -x /tmp/rise-tools/busybox', cv_py)


if __name__ == '__main__':
    unittest.main()
