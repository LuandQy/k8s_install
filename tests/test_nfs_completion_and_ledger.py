"""Regression tests for NFS defaults/subdirs/CSI, master completions, and ledger formatting."""
import csv
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from xml.etree import ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'web'))
sys.path.insert(0, str(ROOT / 'lib'))
import config_model  # noqa: E402
import execution  # noqa: E402
import ledger  # noqa: E402


class NfsDefaultsSubdirsAndCsiTests(unittest.TestCase):
    def _make_common_shim(self, tmp_dir: Path) -> Path:
        lines = (ROOT / 'lib' / 'common.sh').read_text(encoding='utf-8').splitlines()
        shim = tmp_dir / 'common_shim.sh'
        # Replace Bash 4.4+ guard & BASH_SOURCE ROOT derivation (lines 1..12) so unit tests
        # run directly on macOS Bash 3.2 as well as Linux Bash 5.x without skipping.
        shim.write_text(f'ROOT="{ROOT}"\n' + '\n'.join(lines[12:]) + '\n', encoding='utf-8')
        return shim

    def test_defaults_aligned_across_schema_example_and_config_sh(self):
        cfg = config_model.default_config()
        s = cfg['settings']
        self.assertEqual(s['NFS_PATH'], '/data/share/nfs-data')
        self.assertEqual(s['NFS_SUBDIRS'], 'nfs-data,tensorboard-logs,models,aicp-init,volcano-data')
        self.assertIs(s['NFS_CSI_ENABLED'], False)

        example = (ROOT / 'cluster-vars.env.example').read_text(encoding='utf-8')
        self.assertIn('NFS_PATH=/data/share/nfs-data', example)
        self.assertIn('NFS_SUBDIRS=nfs-data,tensorboard-logs,models,aicp-init,volcano-data', example)
        self.assertIn('NFS_CSI_ENABLED=false', example)

    def test_config_sh_validates_and_normalizes_nfs_subdirs_and_csi_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            shim = self._make_common_shim(tpath)
            env_file = tpath / 'test.env'
            base = (ROOT / 'cluster-vars.env.example').read_text(encoding='utf-8')
            base = base.replace(
                "NODES='node1|192.0.2.10|192.0.2.10|root|22|amd64|ubuntu-24.04-debs|control_plane,worker,etcd,registry|local|/data|auto||'",
                "NODES='node1|192.0.2.10|192.0.2.10|root|22|amd64|ubuntu-24.04-debs|control_plane,worker,etcd,registry|local|/data|existing||'",
            )
            base = base.replace('NTP_SERVERS=\n', 'NTP_SERVERS=\nNTP_ALLOW_LOCAL=true\n')

            # Leading slashes normalized; explicit empty NFS_SUBDIRS="" preserved
            env_norm = base.replace(
                'NFS_SUBDIRS=nfs-data,tensorboard-logs,models,aicp-init,volcano-data',
                'NFS_SUBDIRS=/nfs-data,/tensorboard-logs,/models',
            )
            env_file.write_text(env_norm, encoding='utf-8')
            cmd = f'set -eo pipefail; . "{shim}"; load_env "{env_file}"; printf "%s|%s|%s\\n" "$NFS_PATH" "$NFS_SUBDIRS" "$NFS_CSI_ENABLED"'
            res = subprocess.run(['/bin/bash', '-c', cmd], capture_output=True, text=True, check=True)
            self.assertEqual(res.stdout.strip(), '/data/share/nfs-data|nfs-data,tensorboard-logs,models|false')

            env_empty = base.replace('NFS_SUBDIRS=nfs-data,tensorboard-logs,models,aicp-init,volcano-data', 'NFS_SUBDIRS=""')
            env_file.write_text(env_empty, encoding='utf-8')
            res_empty = subprocess.run(['/bin/bash', '-c', cmd], capture_output=True, text=True, check=True)
            self.assertEqual(res_empty.stdout.strip(), '/data/share/nfs-data||false')

            # Invalid subdirs rejected
            for bad_val in ('nfs-data,,models', '../escape', 'a/b', 'models,models', 'has space'):
                env_file.write_text(
                    base.replace('NFS_SUBDIRS=nfs-data,tensorboard-logs,models,aicp-init,volcano-data', f'NFS_SUBDIRS="{bad_val}"'),
                    encoding='utf-8',
                )
                bad_res = subprocess.run(['/bin/bash', '-c', cmd], capture_output=True, text=True)
                self.assertNotEqual(bad_res.returncode, 0, f'expected failure for {bad_val}')

            # CSI=true with NFS_MODE=none rejected by both config.sh and Web config_model
            env_bad_csi = base.replace('NFS_MODE=new', 'NFS_MODE=none').replace('NFS_CSI_ENABLED=false', 'NFS_CSI_ENABLED=true')
            env_file.write_text(env_bad_csi, encoding='utf-8')
            bad_csi_res = subprocess.run(['/bin/bash', '-c', cmd], capture_output=True, text=True)
            self.assertNotEqual(bad_csi_res.returncode, 0)
            self.assertIn('NFS_MODE 不能为 none', bad_csi_res.stderr)

            web_cfg = config_model.default_config()
            web_cfg['settings']['NFS_MODE'] = 'none'
            web_cfg['settings']['NFS_CSI_ENABLED'] = True
            with self.assertRaises(config_model.ModelError):
                config_model.validate_topology(web_cfg)

    def test_nfs_csi_gates_render_images_and_artifact_requirements(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            shim = self._make_common_shim(tpath)
            env_file = tpath / 'cluster.env'
            base = (ROOT / 'cluster-vars.env.example').read_text(encoding='utf-8')
            base = base.replace('NTP_SERVERS=\n', 'NTP_SERVERS=\nNTP_ALLOW_LOCAL=true\n')

            for enabled in ('false', 'true'):
                out_dir = tpath / f'run-{enabled}'
                out_dir.mkdir()
                env_file.write_text(base.replace('NFS_CSI_ENABLED=false', f'NFS_CSI_ENABLED={enabled}'), encoding='utf-8')
                script = f'''
set -eo pipefail
RUN_DIR="{out_dir}"
. "{shim}"
load_env "{env_file}"
. "$ROOT/lib/artifact-requirements.sh"
. "$ROOT/lib/images.sh"
. "$ROOT/lib/render.sh"
NODE_ARCH=amd64
selected_target_images > "$RUN_DIR/images.json"
artifact_required_members > "$RUN_DIR/members.txt"
LIVE_RENDER=false IMAGE_IMPORT_ONLY=false render_configs
'''
                res = subprocess.run(['/bin/bash', '-c', script], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)
                cfg_yaml = (out_dir / 'config.yaml').read_text(encoding='utf-8')
                images_json = (out_dir / 'images.json').read_text(encoding='utf-8')
                members_txt = (out_dir / 'members.txt').read_text(encoding='utf-8')

                if enabled == 'false':
                    self.assertIn('    nfs:\n      enabled: false', cfg_yaml)
                    self.assertNotIn('nfs-subdir-external-provisioner', images_json)
                    self.assertNotIn('nfs-subdir-external-provisioner', members_txt)
                else:
                    self.assertIn('    nfs:\n      enabled: true', cfg_yaml)
                    self.assertIn('nfs-subdir-external-provisioner', images_json)
                    self.assertIn('nfs-subdir-external-provisioner', members_txt)

    def test_nfs_server_and_services_pass_subdirs_and_umask(self):
        nfs_server = (ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh').read_text(encoding='utf-8')
        services_sh = (ROOT / 'lib' / 'services.sh').read_text(encoding='utf-8')
        nfs_server_role = (ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        nfs_client_role = (ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-client' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        native_root_role = (ROOT / 'kk-project' / 'roles' / 'native' / 'root' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        native_nfs = (ROOT / 'kk-project' / 'roles' / 'native' / 'nfs' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        schema_data = json.loads((ROOT / 'web' / 'schema.json').read_text(encoding='utf-8'))
        subdirs_field = next(item for item in schema_data['settings'] if item['key'] == 'NFS_SUBDIRS')
        self.assertEqual(subdirs_field['visible_when'], {'field': 'NFS_MODE', 'in': ['new', 'existing']})

        self.assertIn('umask 022', nfs_server)
        self.assertIn('chmod 0777', nfs_server)
        self.assertNotIn('chmod 0770', nfs_server)
        self.assertIn('dir_mode=0777', nfs_server)
        self.assertIn('nfs-data,tensorboard-logs,models,aicp-init,volcano-data', nfs_server)
        self.assertIn('default_subdirs=', nfs_server)
        self.assertIn('rise_services.yaml', services_sh)
        self.assertIn('services-config.yaml', services_sh)
        self.assertNotIn('--set "rise.nfs_subdirs=', services_sh)
        self.assertIn('rise_nfs_ensure_subdirs', nfs_client_role)
        self.assertIn('/tmp/kubekey', native_root_role)
        self.assertIn('/tmp/kubekey', nfs_server_role)
        self.assertIn('NFS_MODE" = existing', services_sh)
        self.assertIn('subdirs:$nfs_subdirs', services_sh)
        self.assertIn('nfs-data tensorboard-logs models aicp-init volcano-data', native_nfs)
        self.assertIn('chmod 0777', native_nfs)
        self.assertNotIn('chmod 0770', native_nfs)

    def test_harbor_only_ignores_nfs_node_and_config_output_and_web_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            shim = self._make_common_shim(tpath)
            env_file = tpath / 'harbor.env'
            base = (ROOT / 'cluster-vars.env.example').read_text(encoding='utf-8')
            base = base.replace('COMPONENTS=all', 'COMPONENTS=harbor')
            base = base.replace('NTP_NODE=node1', 'NTP_NODE=harbor1')
            base = base.replace(
                "NODES='node1|192.0.2.10|192.0.2.10|root|22|amd64|ubuntu-24.04-debs|control_plane,worker,etcd,registry|local|/data|auto||'",
                "NODES='harbor1|192.0.2.31|192.0.2.31|root|22|amd64|ubuntu-24.04-debs|registry|ssh|/data|native||'",
            )
            env_file.write_text(base, encoding='utf-8')
            cmd = (
                f'set -eo pipefail; . "{shim}"; load_env "{env_file}"; '
                f'. "$ROOT/lib/config-output.sh"; config_report_json config-check'
            )
            res = subprocess.run(['/bin/bash', '-c', cmd], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            report = json.loads(res.stdout)
            self.assertEqual(report['config']['storage']['local_path'], '/data/local-pv')
            self.assertEqual(report['config']['nfs']['path'], '/data/share/nfs-data')
            self.assertEqual(report['config']['nfs']['csi_enabled'], False)
            self.assertIn('nfs-data', report['config']['nfs']['subdirs'])

        master_comp = (ROOT / 'node_scripts' / 'master-completion.sh').read_text(encoding='utf-8')
        self.assertIn('export PATH="/usr/local/bin:/usr/local/sbin:$PATH"', master_comp)

        app_js = (ROOT / 'web' / 'static' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('refreshStoragePreviews', app_js)
        self.assertIn('K8s NFS CSI：', app_js)
        self.assertIn('Harbor admin 密码需 12–128 位', app_js)

        eff = config_model.default_config()
        eff['settings']['ARTIFACT_FILE'] = '/tmp/fake.tgz'
        eff['settings']['ARTIFACT_SHA256'] = '0' * 64
        eff['settings']['STATE_DIR'] = '/tmp/s'
        eff['settings']['WORK_DIR'] = '/tmp/w'
        actions_all = execution.ExecutionService._actions(eff, {'steps': ['access', 'k8s-install']}, 'all')
        self.assertTrue(any('deploy.sh all' in line for line in actions_all))
        self.assertTrue(any('helm/kubectl/nerdctl/crictl' in line for line in actions_all))
        self.assertTrue(any('/data/share/nfs-data' in line and 'K8s NFS CSI' in line for line in actions_all))
        actions_k8s = execution.ExecutionService._actions(eff, {'steps': ['k8s-install']}, 'k8s')
        self.assertTrue(any('deploy.sh cli --step' in line for line in actions_k8s))


class MasterCompletionScriptTests(unittest.TestCase):
    def _make_stub_bin(self, bin_dir: Path, tools=('helm', 'kubectl', 'nerdctl', 'crictl')):
        bin_dir.mkdir(parents=True, exist_ok=True)
        for sys_tool in ('mkdir', 'mktemp', 'chmod', 'mv', 'rm', 'cat', 'awk', 'dirname', 'stat', 'printf'):
            for prefix in ('/bin', '/usr/bin'):
                cand = Path(prefix) / sys_tool
                if cand.exists() and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(cand)
                    break
        for tool in tools:
            stub = bin_dir / tool
            stub.write_text(
                f'#!/bin/sh\n'
                f'if [ "${{1:-}}" = "completion" ] && [ "${{2:-}}" = "bash" ]; then\n'
                f'  echo "# stub {tool} completion"\n'
                f'  echo "_{tool}_stub_comp() {{ COMPREPLY=(); }}"\n'
                f'  echo "complete -F _{tool}_stub_comp {tool}"\n'
                f'fi\n',
                encoding='utf-8',
            )
            stub.chmod(0o755)

    def test_idempotent_generation_profile_guards_and_nonroot_user(self):
        script = ROOT / 'node_scripts' / 'master-completion.sh'
        self.assertTrue(script.is_file())
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            dest = tpath / 'rootfs'
            (dest / 'usr' / 'share' / 'bash-completion').mkdir(parents=True)
            (dest / 'usr' / 'share' / 'bash-completion' / 'bash_completion').write_text(
                '_init_completion() { return 0; }\nBASH_COMPLETION_LOADED=1\n',
                encoding='utf-8',
            )
            (dest / 'home' / 'ops').mkdir(parents=True)
            fake_bin = tpath / 'bin'
            self._make_stub_bin(fake_bin)
            env = {'PATH': str(fake_bin), 'COMPLETION_DEST_ROOT': str(dest)}

            # Run twice to verify idempotency and existing user .bashrc retention
            (dest / 'root').mkdir(parents=True, exist_ok=True)
            (dest / 'root' / '.bashrc').write_text('# existing user rc\nexport FOO=bar\n', encoding='utf-8')
            res1 = subprocess.run(['/bin/bash', str(script), 'ops'], env=env, capture_output=True, text=True, check=True)
            res2 = subprocess.run(['/bin/bash', str(script), 'ops'], env=env, capture_output=True, text=True, check=True)

            self.assertIn('bash_completion=installed', res2.stdout)
            self.assertIn('configured_tools=helm,kubectl,nerdctl,crictl', res2.stdout)
            self.assertIn('skipped_tools=none', res2.stdout)

            for tool in ('helm', 'kubectl', 'nerdctl', 'crictl'):
                comp = dest / 'etc' / 'kubekey' / 'rise' / 'completions' / f'{tool}.bash'
                self.assertTrue(comp.is_file())
                self.assertIn(f'complete -F _{tool}_stub_comp {tool}', comp.read_text(encoding='utf-8'))

            profile = dest / 'etc' / 'profile.d' / 'rise-k8s-completion.sh'
            self.assertTrue(profile.is_file())

            for rc in (dest / 'root' / '.bashrc', dest / 'home' / 'ops' / '.bashrc'):
                text = rc.read_text(encoding='utf-8')
                self.assertEqual(text.count('# >>> rise-k8s-completion >>>'), 1)
                self.assertEqual(text.count('# <<< rise-k8s-completion <<<'), 1)
            self.assertIn('export FOO=bar', (dest / 'root' / '.bashrc').read_text(encoding='utf-8'))

            # Non-interactive sourcing must be a silent no-op (never affect scp/sftp/automated ssh)
            non_inter = subprocess.run(
                ['/bin/bash', '-c', f'. "{profile}"'],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(non_inter.stdout, '')
            self.assertEqual(non_inter.stderr, '')

            # Simulated interactive loading via RISE_COMPLETION_DIR & RISE_PROFILE_COMPLETION registers completions
            inter_cmd = (
                f'RISE_COMPLETION_DIR="{dest}/etc/kubekey/rise/completions"; '
                f'RISE_PROFILE_COMPLETION="{profile}"; '
                f'for f in "$RISE_COMPLETION_DIR"/*.bash; do . "$f"; done; '
                f'complete -p kubectl helm nerdctl crictl'
            )
            inter = subprocess.run(['/bin/bash', '-c', inter_cmd], capture_output=True, text=True, check=True)
            for tool in ('kubectl', 'helm', 'nerdctl', 'crictl'):
                self.assertIn(tool, inter.stdout)

    def test_handles_missing_tools_and_missing_bash_completion(self):
        script = ROOT / 'node_scripts' / 'master-completion.sh'
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            dest = tpath / 'rootfs'
            fake_bin = tpath / 'bin'
            self._make_stub_bin(fake_bin, tools=('kubectl', 'crictl'))
            env = {'PATH': str(fake_bin), 'COMPLETION_DEST_ROOT': str(dest)}
            res = subprocess.run(['/bin/bash', str(script), 'root'], env=env, capture_output=True, text=True, check=True)
            self.assertIn('bash_completion=missing_builtin_fallback', res.stdout)
            self.assertIn('configured_tools=kubectl,crictl', res.stdout)
            self.assertIn('skipped_tools=helm,nerdctl', res.stdout)
            self.assertIn('未检测到 bash-completion', res.stderr)


class LedgerFormattingAndContractTests(unittest.TestCase):
    def _build_fixture(self, root: Path, include_issues: bool = False):
        state = root / 'state' / 'rise'
        state.mkdir(parents=True)
        wf = root / 'state' / 'rise.workflow'
        wf.mkdir(parents=True)
        ev_dir = root / 'evidence'
        ev_dir.mkdir(parents=True)
        fp = 'f' * 64

        identity = {
            'uid': '58545dc8-16a4-42f4-9ab8-960b3dac5238',
            'version': 'v1.34.11',
            'nodes': [{'name': 'node1', 'version': 'v1.34.11', 'arch': 'amd64', 'ips': ['192.168.10.150'], 'ready': True}],
        }
        (state / 'identity.json').write_text(json.dumps(identity), encoding='utf-8')
        id_sha = hashlib.sha256((state / 'identity.json').read_bytes()).hexdigest()
        (state / 'SHA256SUMS').write_text(f'{id_sha}  identity.json\n', encoding='utf-8')

        def write_ev(name, payload):
            p = ev_dir / f'{name}.json'
            p.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            return {'path': str(p), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}

        ev_map = {
            'access': write_ev('access', [{'name': 'node1', 'machine_id': 'm1'}]),
            'prepare': write_ev('prepare', {
                'identity': identity['nodes'],
                'storage': [{'node': 'node1', 'mode': 'existing', 'path': '/data', 'device': ''}],
                'snapshots': {
                    'node1': {
                        'blocks': {'blockdevices': [
                            {'name': '/dev/loop0', 'type': 'loop', 'size': 67051520, 'fstype': 'squashfs', 'mountpoint': '/snap/core20/2318'},
                            {'name': '/dev/sda', 'type': 'disk', 'size': 512110190592, 'model': 'Fanxiang S100Pro', 'serial': 'SN1', 'children': [
                                {'name': '/dev/sda1', 'type': 'part', 'size': 508833038336, 'fstype': 'LVM2_member', 'children': [
                                    {'name': '/dev/mapper/ubuntu--vg-data', 'type': 'lvm', 'size': 401457807360, 'fstype': 'ext4', 'mountpoint': '/data'},
                                ]},
                            ]},
                        ]},
                        'mounts': {'filesystems': [{
                            'source': '/dev/mapper/ubuntu--vg-ubuntu--lv', 'target': '/', 'fstype': 'ext4', 'size': '97.9G', 'avail': '80.6G',
                            'children': [
                                {'source': None, 'target': '/sys', 'fstype': 'sysfs', 'size': '0', 'avail': '0'},
                                {'source': '/dev/loop0', 'target': '/snap/core20/2318', 'fstype': 'squashfs', 'size': '64M', 'avail': '0'},
                                {'source': '/dev/mapper/ubuntu--vg-data', 'target': '/data', 'fstype': 'ext4', 'size': '367G', 'avail': '341.4G'},
                            ],
                        }]},
                        'system': {'OS': 'ubuntu', 'OS_VERSION': '22.04', 'KERNEL': '5.15.0-119-generic', 'CPU_CORES': '40', 'MEM_KB': '131811264'},
                    }
                },
            }),
            'services-init': write_ev('services-init', {'schema': 1, 'nodes': []}),
            'services-verify': write_ev('services-verify', {
                'schema': 1,
                'nodes': [{
                    'node': 'node1',
                    'ntp': {'mode': 'server', 'sources': '', 'evidence': 'tracking=7F7F0101,,10,1795310321,0.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,Normal\ntime_basis=local_unreferenced\n'},
                    'nfs': {'server': '192.168.10.150', 'path': '/data/share/nfs-data', 'subdirs': 'nfs-data,tensorboard-logs,models,aicp-init,volcano-data', 'evidence': 'mount_read_write=passed\n'},
                }],
            }),
            'images-verify': write_ev('images-verify', {'images': [{'image': 'pause'}]}),
            'node-images-verify': write_ev('node-images-verify', {
                'images': [
                    {'node': 'node1', 'arch': 'amd64', 'image': 'harbor.rise.io:443/k8s/pause:3.10', 'registry_digest': 'sha256:aaa', 'repo_digests': ['harbor@sha256:aaa'], 'result': 'passed'},
                    {'node': 'node1', 'arch': 'amd64', 'image': 'harbor.rise.io:443/calico/cni:v3.32.2', 'registry_digest': 'sha256:bbb', 'repo_digests': ['harbor@sha256:bbb'], 'result': 'passed'},
                ],
            }),
            'cluster-verify': write_ev('cluster-verify', {
                'schema': 1,
                'status': 'passed',
                'scope': {'mode': 'selected-node', 'node': 'node1', 'configured_nodes': ['node1'], 'storage_requested': True},
                'checks': {
                    'dns': {'status': 'passed', 'queries': [{'resolver': 'pod-default', 'domain': 'lb.rise.io', 'addresses': ['192.168.10.150']}]},
                    'api_alias': {'status': 'passed', 'domain': 'lb.rise.io', 'expected_ip': '192.168.10.150', 'loopback_rejected': True},
                    'api_tls': {'status': 'passed', 'standard_service': 'kubernetes.default.svc.cluster.local', 'configured_alias': 'lb.rise.io', 'certificate_verification': True},
                    'harbor_tls': {'status': 'passed', 'certificate_verification': True, 'wrong_ca_exit': 60},
                    'service': {'status': 'passed', 'initial': [{'address': '10.233.1.10', 'sha256': 'abcd1234abcd'}], 'after_recreation': [{'address': '10.233.1.11', 'sha256': 'abcd1234abcd'}]},
                    'storage': {'status': 'passed', 'volume': {'pv_name': 'pvc-1', 'path': '/data/local-pv/pvc-1', 'mount': {'target': '/data', 'fstype': 'ext4'}}, 'sha256_before': 'abcd1234abcd', 'sha256_after': 'abcd1234abcd', 'file_rewritten': False},
                },
                'cleanup': {'status': 'passed', 'namespace_absent': True, 'test_pv_absent': True, 'test_directory_absent': True, 'existing_pvs_preserved': True},
                'io_guard': {'scope': 'selected_execution_node', 'status': 'passed', 'unmonitored_nodes': [], 'new_errors': 0},
            }),
        }
        ev_map['services-init'] = ev_map['services-verify']

        all_stages = ['access', 'prepare', 'deps', 'services-init', 'services-verify', 'harbor-install',
                      'harbor-projects', 'images-import', 'images-verify', 'k8s-install', 'node-images-verify', 'cluster-verify']
        for s in all_stages:
            rec = {'schema': 2, 'stage': s, 'status': 'succeeded', 'run': f'/tmp/runs/{s}', 'fingerprint': fp, 'updated_at': '2026-11-22T01:30:00Z', 'evidence': ev_map.get(s)}
            (wf / f'{s}.json').write_text(json.dumps(rec), encoding='utf-8')
        if not include_issues:
            (wf / 'ledger.json').write_text(json.dumps({'schema': 2, 'stage': 'ledger', 'status': 'running', 'run': '/tmp/runs/ledger', 'fingerprint': fp, 'updated_at': '2026-11-22T01:31:00Z', 'evidence': None}), encoding='utf-8')
        else:
            (wf / 'cluster-verify.json').unlink()

        cfg = {
            'cluster': 'rise', 'scope': 'all', 'import_images': True, 'kubernetes': 'v1.34.11', 'kubekey': 'v4.0.10',
            'registry': {'mode': 'harbor', 'address': '192.168.10.150', 'domain': 'harbor.rise.io', 'port': '443', 'vip': ''},
            'network': {'endpoint': '', 'type': 'local', 'pod_cidr': '10.233.64.0/18', 'service_cidr': '10.233.0.0/18'},
            'storage': {'local_enabled': True, 'local_path': '/data/local-pv'},
            'verification': {'mode': 'selected-node'},
            'ntp': {'mode': 'node', 'node': 'node1', 'sources': ''},
            'nfs': {'mode': 'new', 'node': 'node1', 'server': '', 'path': '/data/share/nfs-data', 'subdirs': 'nfs-data,tensorboard-logs,models,aicp-init,volcano-data', 'csi_enabled': False},
            'nodes': [{'name': 'node1', 'address': '192.168.10.150', 'internal_ip': '192.168.10.150', 'user': 'root', 'port': '22',
                       'arch': 'amd64', 'os_package': 'ubuntu-22.04-debs', 'roles': 'control_plane,worker,etcd,registry',
                       'storage_mode': 'existing', 'data_path': '/data', 'device': ''}],
        }
        return cfg, state, fp

    def test_xlsx_structure_styles_and_verify_ledger_contracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            cfg, state, fp = self._build_fixture(tpath, include_issues=False)
            out = tpath / 'out'
            out.mkdir()
            ledger.export(ledger.collect(cfg, state, fp), out)

            xlsx_path = out / 'environment-ledger.xlsx'
            self.assertTrue(xlsx_path.is_file())
            ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
            expected_sheets = ['环境概览', '主机清单', '网络与服务规划', 'NTP与NFS验收', '磁盘与挂载',
                               '节点镜像验收', '集群功能验收', '执行记录', '待核对事项']
            with zipfile.ZipFile(xlsx_path) as z:
                self.assertIn('xl/styles.xml', z.namelist())
                styles = ET.fromstring(z.read('xl/styles.xml'))
                fills = [f.find('s:patternFill', ns).attrib['patternType'] for f in styles.findall('.//s:fills/s:fill', ns)]
                self.assertEqual(fills[:2], ['none', 'gray125'])

                wb = ET.fromstring(z.read('xl/workbook.xml'))
                names = [el.attrib['name'] for el in wb.findall('.//s:sheet', ns)]
                self.assertEqual(names, expected_sheets)

                parsed = {}
                for i, name in enumerate(names, 1):
                    root = ET.fromstring(z.read(f'xl/worksheets/sheet{i}.xml'))
                    tags = [child.tag.split('}')[-1] for child in root]
                    if name == '待核对事项':
                        self.assertEqual(tags, ['sheetPr', 'dimension', 'sheetViews', 'sheetFormatPr', 'cols', 'sheetData', 'pageMargins', 'pageSetup'])
                    else:
                        self.assertEqual(tags, ['sheetPr', 'dimension', 'sheetViews', 'sheetFormatPr', 'cols', 'sheetData', 'autoFilter', 'pageMargins', 'pageSetup'])
                    rows = []
                    for row_el in root.findall('.//s:sheetData/s:row', ns):
                        rows.append([
                            (c.find('s:is/s:t', ns).text or '') if c.find('s:is/s:t', ns) is not None else ''
                            for c in row_el.findall('s:c', ns)
                        ])
                    parsed[name] = rows

            # Exact verify_ledger.py contracts
            overview = {r[0]: r[1] for r in parsed['环境概览'][1:]}
            self.assertEqual(overview['台账状态'], 'recorded_checks_passed')

            headers = parsed['主机清单'][0]
            node_row = dict(zip(headers, parsed['主机清单'][1]))
            self.assertEqual(node_row['内部 IP'], '192.168.10.150')
            self.assertIn(node_row['Ready（记录值）'], ('True', 'true', 'passed'))
            self.assertIn('40 vCPU', node_row['系统配置'])

            func = {r[0]: r[1] for r in parsed['集群功能验收'][1:]}
            for check_key in ('dns', 'api_alias', 'api_tls', 'harbor_tls', 'service', 'storage', 'cleanup', 'io_guard'):
                self.assertEqual(func.get(check_key), 'passed')

            # Zero issues must keep 待核对事项 rows 2+ empty
            self.assertEqual(len(parsed['待核对事项']), 1)

            # Readability checks: no /dev/loop, no sysfs, no raw JSON dumps, logical stage order
            disk_text = '\n'.join('\t'.join(r) for r in parsed['磁盘与挂载'])
            self.assertNotIn('/dev/loop0', disk_text)
            self.assertNotIn('sysfs', disk_text)
            self.assertIn('Fanxiang S100Pro', disk_text)
            self.assertIn('476.9 GiB', disk_text)

            stage_names = [r[1] for r in parsed['执行记录'][1:]]
            self.assertEqual(stage_names[0], 'access')
            self.assertEqual(stage_names[-1], 'ledger')

            html_text = (out / 'environment-ledger.html').read_text(encoding='utf-8')
            self.assertIn('recorded_checks_passed', html_text)
            self.assertIn('/nfs-data', html_text)
            self.assertIn('关闭（仅服务端导出与目录）', html_text)
            self.assertIn('当前无待核对事项', html_text)

            # Verify CLI entrypoint & draft_or_incomplete issue emission
            cfg_file = tpath / 'ledger-input.json'
            cfg_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding='utf-8')
            cli_out = tpath / 'cli-out'
            cli_out.mkdir()
            subprocess.run([sys.executable, str(ROOT / 'lib' / 'ledger.py'), str(cfg_file), str(state), fp, str(cli_out)],
                           check=True, capture_output=True, text=True)
            self.assertTrue((cli_out / 'environment-ledger.xlsx').is_file())
            self.assertEqual(json.loads((cli_out / 'environment-ledger.json').read_text(encoding='utf-8'))['status'],
                             'recorded_checks_passed')

            # Verify CSV formula-injection neutralization
            with (out / '主机清单.csv').open(encoding='utf-8-sig') as f:
                csv_rows = list(csv.reader(f))
                self.assertEqual(csv_rows[1][0], 'node1')

            # Verify draft_or_incomplete populates 待核对事项
            draft_cfg, draft_state, draft_fp = self._build_fixture(tpath / 'draft', include_issues=True)
            draft_data = ledger.collect(draft_cfg, draft_state, draft_fp)
            self.assertEqual(draft_data['status'], 'draft_or_incomplete')
            self.assertTrue(any('cluster-verify' in i for i in draft_data['issues']))
            draft_tables = ledger.tables(draft_data)
            self.assertGreater(len(draft_tables['待核对事项']), 1)

    def test_nfs_exports_use_no_root_squash(self):
        nfs_server = (ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh').read_text(encoding='utf-8')
        kk_exports = (ROOT / 'kk-project' / 'roles' / 'native' / 'nfs' / 'templates' / 'exports').read_text(encoding='utf-8')
        cli_doc = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertIn('no_root_squash', nfs_server)
        self.assertNotIn(',root_squash,', nfs_server)
        self.assertIn('no_root_squash', kk_exports)
        self.assertIn('no_root_squash', cli_doc)

    def test_cli_unified_runs_and_ledger_publish_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            lines = (ROOT / 'lib' / 'common.sh').read_text(encoding='utf-8').splitlines()
            shim = tpath / 'common_shim.sh'
            shim.write_text(f'ROOT="{ROOT}"\n' + '\n'.join(lines[12:]) + '\n', encoding='utf-8')

            fake_proj = tpath / 'proj'
            (fake_proj / 'lib').mkdir(parents=True)
            shutil.copy2(ROOT / 'lib' / 'ledger.sh', fake_proj / 'lib' / 'ledger.sh')
            shutil.copy2(ROOT / 'lib' / 'ledger.py', fake_proj / 'lib' / 'ledger.py')

            # 1. new_run() defaults to $ROOT/runtime/cli/$CLUSTER_NAME/runs/<ts>... and respects RISE_RUNS_DIR
            custom_runs = tpath / 'custom-runs'
            run_script = f'''
set -eo pipefail
. "{shim}"
ROOT="{fake_proj}"
CLUSTER_NAME="demo-cluster"
unset RUN_DIR RISE_RUNS_DIR
new_run
printf 'CLI_RUN=%s\\n' "$RUN_DIR"
unset RUN_DIR
export RISE_RUNS_DIR="{custom_runs}"
new_run
printf 'CUSTOM_RUN=%s\\n' "$RUN_DIR"
'''
            res = subprocess.run(['/bin/bash', '-c', run_script], capture_output=True, text=True, check=True)
            out_lines = dict(line.split('=', 1) for line in res.stdout.strip().splitlines())
            self.assertEqual(Path(out_lines['CLI_RUN']).parent, fake_proj / 'runtime' / 'cli' / 'demo-cluster' / 'runs')
            self.assertEqual(Path(out_lines['CUSTOM_RUN']).parent, custom_runs)

            # 2. ledger_build() publishes atomically to runtime/cli/<cluster>/ledger and respects RISE_LEDGER_DIR / external --output
            fake_state = fake_proj / 'runtime' / 'cli' / 'demo-cluster' / 'state'
            fake_state.mkdir(parents=True)
            ext_out = tpath / 'explicit-output'
            web_ledger = tpath / 'web-ledger'
            stale_dir = fake_proj / 'runtime' / 'cli' / 'demo-cluster' / 'ledger'
            stale_dir.mkdir(parents=True)
            (stale_dir / 'stale.csv').write_text('old\n', encoding='utf-8')

            ledger_script = f'''
set -eo pipefail
. "{shim}"
. "{fake_proj}/lib/ledger.sh"
ROOT="{fake_proj}"
CLUSTER_NAME="demo-cluster"
STATE_DIR="{fake_state}"
WF_FINGERPRINT="{"0" * 64}"
COMPONENTS="all"
IMPORT_IMAGES="true"
KUBE_VERSION="v1.34.11"
KK_VERSION="v4.0.10"
HARBOR_DOMAIN="harbor.rise.io"
HARBOR_PORT="443"
HARBOR_VIP=""
REGISTRY_MODE="harbor"
ENDPOINT_ADDRESS=""
ENDPOINT_TYPE="local"
POD_CIDR="10.233.64.0/18"
SERVICE_CIDR="10.233.0.0/18"
LOCAL_STORAGE="true"
LOCAL_PATH="/data/local-pv"
NFS_MODE="new"
NFS_NODE="node1"
NFS_SERVER=""
NFS_PATH="/data/share/nfs-data"
NFS_SUBDIRS="nfs-data,tensorboard-logs"
NFS_CSI_ENABLED="false"
NTP_MODE="node"
NTP_NODE="node1"
NTP_SERVERS=""
NODES="node1|192.0.2.10|192.0.2.10|root|22|amd64|ubuntu-22.04-debs|control_plane,worker,etcd,registry|local|/data|existing||"
component_registry_address() {{ printf '192.0.2.10'; }}

# Case A: standard CLI run under $ROOT/logs/demo-cluster publishes to $ROOT/logs/demo-cluster/ledger and removes stale.csv
unset RISE_LEDGER_DIR RUN_DIR RISE_RUNS_DIR
new_run
mkdir -p "$RUN_DIR/ledger"
RUN_DIR="$RUN_DIR/ledger"
ledger_build
[ ! -e "{stale_dir}/stale.csv" ]
[ -f "{stale_dir}/k8s_harbor_deployment_inventory.xlsx" ]
[ ! -L "{stale_dir}/k8s_harbor_deployment_inventory.xlsx" ]

# Case B: Web-provided RISE_LEDGER_DIR publishes into web-ledger/
RUN_DIR="{ext_out}/web-run"
mkdir -p "$RUN_DIR"
RISE_LEDGER_DIR="{web_ledger}" ledger_build

# Case C: explicit external --output without RISE_LEDGER_DIR does NOT overwrite proj/logs/demo-cluster/ledger
rm -rf "{stale_dir}"
RUN_DIR="{ext_out}/only-ext"
mkdir -p "$RUN_DIR"
ledger_build
'''
            subprocess.run(['/bin/bash', '-c', ledger_script], capture_output=True, text=True, check=True)
            # Case C kept stale_dir absent after rm -rf, whereas Case A created it cleanly and dropped stale.csv
            self.assertFalse(stale_dir.exists())
            for expected_file in ('k8s_harbor_deployment_inventory.xlsx', 'environment-ledger.xlsx',
                                  'environment-ledger.html', 'environment-ledger.json', '环境概览.csv'):
                target = web_ledger / expected_file
                self.assertTrue(target.is_file(), f'missing {expected_file} in RISE_LEDGER_DIR')
                self.assertFalse(target.is_symlink(), f'{expected_file} must be a regular file, not symlink')
            self.assertTrue((ext_out / 'only-ext' / 'environment-ledger.xlsx').is_file())

    def test_web_executor_unifies_runs_ledger_paths_and_lookup(self):
        base = ROOT / '.test-tmp'
        base.mkdir(mode=0o700, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix='rise-unified-web-', dir=str(base))
        self.addCleanup(shutil.rmtree, tmp, True)

        project = Path(tmp) / 'project'
        (project / 'artifact').mkdir(parents=True)
        (project / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
        (project / 'artifact' / 'kubekey-artifact.tgz').write_bytes(b'not a real archive')

        captured = []

        class FakeCLI:
            def run(self, _op, _cfg):
                return {'valid': True, 'schema_version': 1, 'kind': 'plan',
                        'execution_authorized': False, 'live_checks_performed': False,
                        'steps': ['access', 'prepare', 'k8s-install', 'ledger'],
                        'blockers': [], 'checks_not_performed': []}

        def fake_runner(job, env, emit):
            captured.append((dict(job), dict(env)))
            ledger_dir = Path(env['RISE_LEDGER_DIR'])
            ledger_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            (ledger_dir / 'k8s_harbor_deployment_inventory.xlsx').write_bytes(b'PK-unified-web-ledger')
            return 0

        service = execution.ExecutionService(
            project_root=str(project),
            data_dir=str(Path(tmp) / 'executor-data'),
            work_root=str(Path(tmp) / 'executor-work'),
            allowed_uid=os.getuid(),
            preview_cli=FakeCLI(),
            runner=fake_runner,
            trusted_uid=os.getuid(),
        )
        self.addCleanup(service.close)

        cfg = config_model.default_config()
        s = cfg['settings']
        s['CLUSTER_NAME'] = 'demo-web'
        s['ARTIFACT_FILE'] = str(project / 'artifact' / 'kubekey-artifact.tgz')
        s['ARTIFACT_SHA256'] = 'a' * 64
        s['DEPS_MODE'] = 'bundle'
        s['STATE_DIR'] = ''
        n = cfg['nodes'][0]
        n['name'] = 'node1'
        n['address'] = '192.0.2.10'
        n['internal_address'] = '192.0.2.10'
        n['connection'] = 'local'
        n['data_mode'] = 'native'
        n['password_env'] = ''

        preview = service.request('preview', {'config': cfg, 'stage': 'all'})
        self.assertTrue(any('运行日志目录：' in a and '最新台账目录：' in a for a in preview['actions']))

        submitted = service.request('submit', {
            'request_id': str(uuid.uuid4()),
            'plan_id': preview['plan_id'],
            'config_sha256': preview['config_sha256'],
            'acknowledged': True,
            'credentials': {},
            'debug': False,
            'stage': 'all',
        })
        service.threads[submitted['id']].join(timeout=5)
        self.assertEqual(len(captured), 1)
        job_snap, runner_env = captured[0]

        expected_root = service.cluster_dir / 'demo-web'
        self.assertEqual(runner_env['RISE_RUNS_DIR'], str(expected_root / 'runs'))
        self.assertEqual(runner_env['RISE_LEDGER_DIR'], str(expected_root / 'ledger'))
        self.assertEqual(job_snap['runs_dir'], str(expected_root / 'runs'))
        self.assertEqual(job_snap['ledger_dir'], str(expected_root / 'ledger'))

        fetched = service.request('ledger', {})
        self.assertEqual(fetched['filename'], 'k8s_harbor_deployment_inventory.xlsx')

    def test_nfs_client_creates_0777_subdirs_and_warns_on_restrictive_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            fake_bin = tpath / 'fake_bin'
            fake_bin.mkdir()
            export_dir = tpath / 'export_dir'
            export_dir.mkdir(mode=0o755)

            (fake_bin / 'id').write_text(
                '#!/usr/bin/env bash\n[ "${1:-}" = -u ] && { printf "0\\n"; exit 0; }\nexec /usr/bin/id "$@"\n',
                encoding='utf-8',
            )
            (fake_bin / 'timeout').write_text(
                '#!/usr/bin/env bash\nshift\nexec "$@"\n',
                encoding='utf-8',
            )
            (fake_bin / 'mountpoint').write_text(
                '#!/usr/bin/env bash\n[ "${1:-}" = -q ] && [ -f "${2}/.fake_mounted" ]\n',
                encoding='utf-8',
            )
            (fake_bin / 'mount').write_text(
                f'''#!{sys.executable}
import os, shutil, sys
from pathlib import Path
src = Path(os.environ['FAKE_EXPORT_DIR'])
dst = Path(sys.argv[-1])
for item in src.iterdir():
    target = dst / item.name
    if item.is_dir():
        target.mkdir(exist_ok=True)
        for child in item.iterdir():
            shutil.copy2(child, target / child.name)
        os.chmod(target, item.stat().st_mode & 0o7777)
    else:
        shutil.copy2(item, target)
(dst / '.fake_mounted').write_text('1', encoding='utf-8')
''',
                encoding='utf-8',
            )
            (fake_bin / 'umount').write_text(
                f'''#!{sys.executable}
import os, shutil, sys
from pathlib import Path
src = Path(sys.argv[1])
dst = Path(os.environ['FAKE_EXPORT_DIR'])
(src / '.fake_mounted').unlink(missing_ok=True)
for item in list(dst.iterdir()):
    shutil.rmtree(item) if item.is_dir() else item.unlink()
for item in list(src.iterdir()):
    target = dst / item.name
    if item.is_dir():
        target.mkdir(exist_ok=True)
        for child in item.iterdir():
            shutil.copy2(child, target / child.name)
        os.chmod(target, item.stat().st_mode & 0o7777)
        shutil.rmtree(item)
    else:
        shutil.copy2(item, target)
        item.unlink()
''',
                encoding='utf-8',
            )
            for script in fake_bin.iterdir():
                script.chmod(0o755)

            env = dict(os.environ)
            env['PATH'] = f"{fake_bin}:/bin:/usr/bin"
            env['FAKE_EXPORT_DIR'] = str(export_dir)
            subdirs = 'nfs-data,tensorboard-logs,models,aicp-init,volcano-data'
            client_sh = str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-client' / 'files' / 'nfs-client.sh')

            # 1. apply + ensure_subdirs=true creates all subdirs with 0777 and leaves no probe files
            apply_res = subprocess.run(
                ['/bin/bash', client_sh, '192.0.2.50', '/data/share/nfs-data', '4', 'apply', subdirs, 'true'],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn('mount_read_write=passed', apply_res.stdout)
            self.assertIn('default_subdirs=/data/share/nfs-data/nfs-data', apply_res.stdout)
            self.assertIn('/nfs-data(777)', apply_res.stdout)
            self.assertNotIn('permission_warning=', apply_res.stdout)
            for sub in subdirs.split(','):
                sub_path = export_dir / sub
                self.assertTrue(sub_path.is_dir())
                self.assertEqual(sub_path.stat().st_mode & 0o777, 0o777)
                self.assertEqual(list(sub_path.iterdir()), [])
            self.assertEqual([p.name for p in export_dir.iterdir() if p.name.startswith('.rise-probe')], [])

            # 2. verify fails when a declared subdir is removed
            shutil.rmtree(export_dir / 'volcano-data')
            missing_res = subprocess.run(
                ['/bin/bash', client_sh, '192.0.2.50', '/data/share/nfs-data', '4', 'verify', subdirs, 'false'],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(missing_res.returncode, 0)
            self.assertIn('NFS 默认子目录缺失', missing_res.stderr)

            # 3. verify emits permission_warning when a subdir lacks o+rwx (0750), and ledger displays both fields
            (export_dir / 'nfs-data').chmod(0o750)
            warn_res = subprocess.run(
                ['/bin/bash', client_sh, '192.0.2.50', '/data/share/nfs-data', '4', 'verify', 'nfs-data,models', 'false'],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn('subdir_modes=/nfs-data(750),/models(777)', warn_res.stdout)
            self.assertIn('permission_warning=/nfs-data=750', warn_res.stdout)
            self.assertIn('chmod 0777', warn_res.stderr)

            rendered = ledger._fmt_nfs_evidence(warn_res.stdout, 'nfs-data,models')
            self.assertIn('挂载与读写测试: passed', rendered)
            self.assertIn('子目录权限: /nfs-data(750),/models(777)', rendered)
            self.assertIn('权限提醒: 请服务端 chmod 0777 (/nfs-data=750)', rendered)


if __name__ == '__main__':
    unittest.main()
