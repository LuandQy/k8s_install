"""Real execution and contract regression tests for node scripts, CLI helpers, and kk-project fixes.

Run from delivery-v4.0.10: python3 -m unittest tests.test_node_scripts_and_fixes -v
"""
import hashlib
import io
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def write_exec(path, body):
    path = Path(path)
    path.write_text('#!/usr/bin/env bash\n' + body, encoding='utf-8')
    path.chmod(0o755)
    return path


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def bash_supports_common_sh():
    probe = subprocess.run(
        ['/bin/bash', '-c', 'printf "%s.%s" "${BASH_VERSINFO[0]:-0}" "${BASH_VERSINFO[1]:-0}"'],
        capture_output=True, text=True, check=False,
    )
    if probe.returncode != 0:
        return False
    parts = probe.stdout.strip().split('.')
    major, minor = int(parts[0] or 0), int(parts[1] or 0)
    return (major, minor) >= (4, 4)


class TempMixin:
    def make_workdir(self, prefix='rise-fix-'):
        tmp = Path(tempfile.mkdtemp(prefix=prefix, dir='/tmp'))
        self.addCleanup(shutil.rmtree, tmp, True)
        return tmp


class KylinPackageAndBootstrapTests(TempMixin, unittest.TestCase):
    def _build_bootstrap_tar(self, out_path, with_checksum=True):
        stage = out_path.parent / ('.stage-' + out_path.stem)
        (stage / 'repodata').mkdir(parents=True)
        (stage / 'pkg.rpm').write_bytes(b'dummy-rpm')
        (stage / 'repodata' / 'repomd.xml').write_text('<repomd/>', encoding='utf-8')
        sums = sha256_bytes(b'dummy-rpm') + '  pkg.rpm\n'
        (stage / 'SHA256SUMS').write_text(sums, encoding='utf-8')
        with tarfile.open(out_path, 'w:gz') as tf:
            for item in ('repodata', 'pkg.rpm', 'SHA256SUMS'):
                tf.add(stage / item, arcname=item)
        if with_checksum:
            digest = sha256_bytes(out_path.read_bytes())
            Path(str(out_path) + '.sha256').write_text(digest + '  ' + out_path.name + '\n', encoding='utf-8')
        shutil.rmtree(stage)

    def _make_fake_bin(self, bin_dir, pkg_mgr, log_file):
        bin_dir.mkdir(parents=True, exist_ok=True)
        for cmd in ('conntrack', 'ipset', 'ebtables', 'ipvsadm', 'iptables', 'mount.nfs', 'chronyd', 'chronyc', 'busybox', 'exportfs'):
            write_exec(bin_dir / cmd, 'exit 0\n')
        write_exec(bin_dir / 'id', 'if [ "${1:-}" = "-u" ]; then echo 0; else /usr/bin/id "$@"; fi\n')
        write_exec(bin_dir / 'uname', 'case "${1:-}" in -m) echo x86_64;; -s) echo Linux;; *) /usr/bin/uname "$@";; esac\n')
        write_exec(
            bin_dir / 'sha256sum',
            'python3 - "$1" "$2" <<\'PY\'\n'
            'import hashlib, sys\n'
            'assert sys.argv[1] == "-c"\n'
            'for line in open(sys.argv[2], encoding="utf-8"):\n'
            '    line = line.strip()\n'
            '    if not line: continue\n'
            '    want, fname = line.split(None, 1)\n'
            '    fname = fname.lstrip("*")\n'
            '    got = hashlib.sha256(open(fname, "rb").read()).hexdigest()\n'
            '    assert got == want, f"{fname}: {got} != {want}"\n'
            'PY\n',
        )
        # Mock dnf or yum installs missing socat on first run so deps.sh proceeds past precheck and validates final command check.
        write_exec(
            bin_dir / pkg_mgr,
            f'printf "%s %s\\n" "{pkg_mgr}" "$*" >> "{log_file}"\n'
            f'cat <<\'EOSOCAT\' > "{bin_dir}/socat"\n'
            '#!/usr/bin/env bash\n'
            'exit 0\n'
            'EOSOCAT\n'
            f'chmod 755 "{bin_dir}/socat"\n'
            'exit 0\n',
        )
        for util in (
            'bash', 'sh', 'tar', 'gzip', 'gunzip', 'mkdir', 'rm', 'cp', 'mv', 'ln',
            'cat', 'chmod', 'chown', 'stat', 'date', 'grep', 'awk', 'sed', 'find',
            'sort', 'head', 'tail', 'wc', 'cut', 'tr', 'mktemp', 'touch',
            'dirname', 'basename', 'env', 'python3', 'ls', 'readlink', 'tee',
            'sleep', 'printf', 'test', 'expr', 'xargs', 'cd',
        ):
            target = bin_dir / util
            if target.exists():
                continue
            resolved = shutil.which(util)
            if resolved:
                os.symlink(resolved, target)

    def _minimal_env(self, bin_dir, os_release_file):
        return {
            'PATH': str(bin_dir),
            'OS_RELEASE_FILE': str(os_release_file),
            'TMPDIR': str(bin_dir.parent),
        }

    def test_deps_sh_kylin_v10_and_neokylin_online_without_version_codename(self):
        for distro, mgr in (('kylin', 'dnf'), ('neokylin', 'yum')):
            with self.subTest(distro=distro, mgr=mgr):
                tmp = self.make_workdir(f'rise-deps-{distro}-')
                os_release = tmp / 'os-release'
                os_release.write_text(f'ID={distro}\nVERSION_ID="V10"\n', encoding='utf-8')
                pkg_log = tmp / 'pkg.log'
                bin_dir = tmp / 'bin'
                self._make_fake_bin(bin_dir, mgr, pkg_log)

                res_online = subprocess.run(
                    ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'deps' / 'files' / 'deps.sh'), 'online', '-', '1'],
                    env=self._minimal_env(bin_dir, os_release),
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_online.returncode, 0, msg=res_online.stderr + res_online.stdout)
                recorded_online = pkg_log.read_text(encoding='utf-8')
                self.assertTrue(recorded_online.startswith(mgr + ' install -y '), msg=recorded_online)
                self.assertEqual(recorded_online.split().count('nfs-utils'), 1, msg=recorded_online)

    def test_preflight_storage_ref_offline_nerdctl_guard_and_parallel_dag_failure_cleanup(self):
        lp = (ROOT / 'lib' / 'local-preflight.py').read_text(encoding='utf-8')
        self.assertNotIn('node_scripts/storage.sh', lp)
        self.assertTrue((ROOT / 'kk-project' / 'roles' / 'rise' / 'storage' / 'files' / 'storage.sh').is_file())

        art = (ROOT / 'lib' / 'artifact.sh').read_text(encoding='utf-8')
        self.assertIn('离线交付缺少随包 nerdctl 归档', art)

        wf = (ROOT / 'lib' / 'workflow.sh').read_text(encoding='utf-8')
        self.assertIn('if [ "$rc1" -ne 0 ] || [ "$rc2" -ne 0 ]; then', wf)
        self.assertIn('workflow_write k8s-install', wf)
        self.assertIn('has_role registry && { has_role control_plane || has_role worker || has_role etcd; }', wf)
        self.assertIn('STATE_DIR="$STATE_DIR"', wf)

        res_sh = (ROOT / 'lib' / 'resume.sh').read_text(encoding='utf-8')
        self.assertIn("'端口占用:6443('*", res_sh)
        self.assertIn('"仓库端口占用:$harbor_port("*)', res_sh)
        self.assertIn('declared_roles=$(node_lines', res_sh)
        self.assertIn('route_ns=cluster', res_sh)
        self.assertIn('$STATE_DIR.deployment/id', res_sh)
        syntax = subprocess.run(['bash', '-n', str(ROOT / 'lib' / 'resume.sh')], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, msg=syntax.stderr)

        tmp = self.make_workdir('rise-routes-')
        rfile = tmp / 'ROUTES.json'
        rfile.write_text(
            '[{"dst":"10.233.72.0/26","dev":"vxlan.calico","flags":["onlink"]},'
            '{"type":"blackhole","dst":"10.233.104.64/26","protocol":"80"},'
            '{"dst":"10.233.80.0/24","dev":"ens33","protocol":"static"}]',
            encoding='utf-8',
        )
        route_res = subprocess.run(
            ['/bin/bash', '-c', f'. "{ROOT}/lib/common.sh"; . "{ROOT}/lib/routes.sh"; POD_CIDR=10.233.64.0/18; SERVICE_CIDR=10.233.0.0/18; route_conflicts "{rfile}"'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(route_res.returncode, 0, msg=route_res.stderr)
        self.assertIn('RISE_CONFLICT=Calico路由:10.233.72.0/26', route_res.stdout)
        self.assertIn('RISE_CONFLICT=Calico路由:10.233.104.64/26', route_res.stdout)
        self.assertIn('RISE_CONFLICT=路由与集群CIDR重叠:10.233.80.0/24', route_res.stdout)

        sys.path.insert(0, str(ROOT / 'web'))
        import execution as web_exec
        detail, cleanable = web_exec._classify_node_conflicts(['运行中的服务:containerd', '路由与集群CIDR重叠:10.233.104.64/26'])
        self.assertEqual(cleanable, [])
        self.assertTrue(any(d['category'] == 'hard' for d in detail))

        uid = os.getuid()
        probe_art = tmp / 'probe.tar.gz'
        probe_art.write_text('x', encoding='utf-8')
        captured_probe_env = []
        def fake_probe(env_path, run_dir, env):
            captured_probe_env.append(Path(env_path).read_text(encoding='utf-8'))
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / 'checks.json').write_text('{"nodes":[]}', encoding='utf-8')
            (run_dir / 'summary.json').write_text('[]', encoding='utf-8')
            return 0, ''
        svc = web_exec.ExecutionService(
            ROOT, tmp / 'probe-data', tmp / 'probe-work', uid,
            probe_runner=fake_probe, trusted_uid=uid,
        )
        svc.probe_nodes({
            'schema_version': 1,
            'settings': {
                'CLUSTER_NAME': 'rise-probe',
                'ARTIFACT_FILE': str(probe_art),
                'SSH_AUTH_MODE': 'key',
                'SSH_KEY': str(probe_art),
                'ENDPOINT_TYPE': 'local',
                'REGISTRY_MODE': 'harbor',
                'COMPONENTS': 'k8s',
                'NFS_MODE': 'none',
                'NTP_MODE': 'external',
                'NTP_SERVERS': 'pool.ntp.org',
            },
            'nodes': [{
                'name': 'worker1', 'address': '192.168.10.103', 'internal_address': '192.168.10.103',
                'user': 'root', 'port': 22, 'arch': 'amd64', 'os': 'ubuntu-22.04-debs',
                'roles': ['worker'], 'connection': 'ssh', 'data_path': '/data',
                'data_mode': 'provision', 'device': '/dev/nvme0n2', 'password_env': '',
            }],
        })
        self.assertTrue(captured_probe_env)
        self.assertIn("VALIDATION_SCOPE='workers'", captured_probe_env[0])

        scale_sh = (ROOT / 'scale-worker.sh').read_text(encoding='utf-8')
        self.assertIn('lib/images.sh', scale_sh)
        self.assertIn('lib/images.sh', wf)
        for script_path in (ROOT / 'scale-worker.sh', ROOT / 'lib' / 'workflow.sh'):
            syn = subprocess.run(['bash', '-n', str(script_path)], capture_output=True, text=True, check=False)
            self.assertEqual(syn.returncode, 0, msg=syn.stderr)


class NerdctlHostsInspectNfsTests(TempMixin, unittest.TestCase):
    def test_nerdctl_overwrites_stale_cgroupfs_toml_with_systemd(self):
        tmp = self.make_workdir('rise-nerdctl-')
        dest_root = tmp / 'rootfs'
        toml = dest_root / 'etc' / 'nerdctl' / 'nerdctl.toml'
        toml.parent.mkdir(parents=True)
        toml.write_text('cgroup_manager = "cgroupfs"\n# stale line\n', encoding='utf-8')

        tar_path = tmp / 'nerdctl.tar.gz'
        bin_stage = tmp / 'stage'
        bin_stage.mkdir()
        (bin_stage / 'nerdctl').write_text('#!/usr/bin/env bash\necho ok\n', encoding='utf-8')
        with tarfile.open(tar_path, 'w:gz') as tf:
            tf.add(bin_stage / 'nerdctl', arcname='nerdctl')

        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        write_exec(bin_dir / 'id', 'if [ "${1:-}" = "-u" ]; then echo 0; else /usr/bin/id "$@"; fi\n')
        res = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nerdctl' / 'files' / 'nerdctl.sh'), str(tar_path), 'amd64'],
            env={
                'PATH': f'{bin_dir}:/usr/bin:/bin',
                'NERDCTL_DEST_ROOT': str(dest_root),
                'NERDCTL_TEST_UNAME_M': 'x86_64',
            },
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        content = toml.read_text(encoding='utf-8')
        self.assertIn('cgroup_manager = "systemd"', content)
        self.assertNotIn('cgroupfs', content)
        self.assertNotIn('# stale line', content)

    def test_hosts_sh_ignores_comments_handles_multi_alias_and_detects_real_conflict(self):
        tmp = self.make_workdir('rise-hosts-')
        hosts = tmp / 'hosts'
        hosts.write_text(
            '127.0.0.1 localhost\n'
            '# 10.0.0.99 k8s-1 k8s-1.cluster\n'
            '10.0.0.20 other # comment k8s-1 k8s-2\n'
            '10.0.0.1 stale-old # rise-deploy cluster\n',
            encoding='utf-8',
        )
        block = (
            '# cluster block comment\n'
            '10.0.0.11 k8s-1 k8s-1.cluster # inline comment\n'
            '10.0.0.12 k8s-2\n'
        )
        res = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'hosts' / 'files' / 'hosts.sh'), block],
            env={'PATH': '/usr/bin:/bin', 'HOSTS_FILE': str(hosts)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        updated = hosts.read_text(encoding='utf-8')
        self.assertIn('127.0.0.1 localhost', updated)
        self.assertIn('# 10.0.0.99 k8s-1 k8s-1.cluster', updated)
        self.assertIn('10.0.0.20 other # comment k8s-1 k8s-2', updated)
        self.assertNotIn('stale-old', updated)
        self.assertIn('10.0.0.11 k8s-1 k8s-1.cluster # rise-deploy cluster', updated)
        self.assertIn('10.0.0.12 k8s-2 # rise-deploy cluster', updated)

        # Conflict on second alias of multi-alias entry must still be rejected.
        conflict = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'hosts' / 'files' / 'hosts.sh'), '10.0.0.99 extra other'],
            env={'PATH': '/usr/bin:/bin', 'HOSTS_FILE': str(hosts)},
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn('冲突映射: other -> 10.0.0.99', conflict.stderr)

    def test_inspect_sh_without_ss_reports_missing_ss_cleanly(self):
        script_text = (ROOT / 'node_scripts' / 'inspect.sh').read_text(encoding='utf-8')
        self.assertIn('if command -v ss >/dev/null; then', script_text)
        self.assertIn("echo 'RISE_CONFLICT=无法检查端口:缺少ss'", script_text)
        ss_block = script_text.split('if command -v ss >/dev/null; then', 1)[1].split('\nfi\n', 1)[0]
        self.assertIn('${1:-0}', ss_block)

        tmp = self.make_workdir('rise-inspect-')
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        write_exec(bin_dir / 'id', 'if [ "${1:-}" = "-u" ]; then echo 0; else /usr/bin/id "$@"; fi\n')
        write_exec(bin_dir / 'uname', 'case "${1:-}" in -m) echo x86_64;; -s) echo Linux;; -r) echo 5.15.0;; esac\n')
        write_exec(bin_dir / 'hostname', 'echo node1\n')
        write_exec(bin_dir / 'nproc', 'echo 4\n')
        write_exec(bin_dir / 'systemctl', 'if [ "${1:-}" = "is-active" ]; then exit 3; fi; exit 0\n')
        write_exec(bin_dir / 'blkid', 'exit 0\n')
        write_exec(bin_dir / 'wipefs', 'exit 0\n')
        write_exec(bin_dir / 'ip', 'if [ "${1:-}" = "-o" ]; then echo "2: eth0 inet 10.0.0.11/24"; else echo "[]"; fi\n')
        write_exec(bin_dir / 'findmnt', 'echo \'{"filesystems":[]}\'\n')
        write_exec(bin_dir / 'lsblk', 'echo \'{"blockdevices":[]}\'\n')
        for tool in ('bash', 'awk', 'cut', 'grep', 'cat', 'ls', 'xargs'):
            target = '/bin/bash' if tool == 'bash' else shutil.which(tool)
            self.assertIsNotNone(target, tool)
            os.symlink(target, bin_dir / tool)

        if Path('/etc/os-release').exists() and Path('/proc/meminfo').exists() and Path('/etc/machine-id').exists():
            run_script = ROOT / 'node_scripts' / 'inspect.sh'
        else:
            os_rel = tmp / 'os-release'
            os_rel.write_text('ID=ubuntu\nVERSION_ID="24.04"\nVERSION="24.04 LTS"\n', encoding='utf-8')
            meminfo = tmp / 'meminfo'
            meminfo.write_text('MemTotal: 8192000 kB\n', encoding='utf-8')
            machine_id = tmp / 'machine-id'
            machine_id.write_text('0123456789abcdef0123456789abcdef\n', encoding='utf-8')
            patched = (
                script_text
                .replace('. /etc/os-release', f'. "{os_rel}"')
                .replace('/proc/meminfo', str(meminfo))
                .replace('/etc/machine-id', str(machine_id))
            )
            run_script = tmp / 'inspect-copy.sh'
            run_script.write_text(patched, encoding='utf-8')

        # Explicitly isolate PATH to bin_dir so host `ss` (if any) cannot leak in.
        res = subprocess.run(
            ['/bin/bash', str(run_script), '8443', '0', '8443'],
            env={'PATH': str(bin_dir)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertIn('RISE_CONFLICT=无法检查端口:缺少ss', res.stdout)

    def test_os_deps_mismatch_details_and_inspect_role_port_process(self):
        res_os = subprocess.run(
            [shutil.which('python3') or 'python3', str(ROOT / 'lib' / 'os-deps.py'), 'match', 'ubuntu-24.04-debs',
             '--id', 'ubuntu', '--version-id', '22.04'],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(res_os.returncode, 0)
        self.assertIn('ubuntu 22.04', res_os.stdout + res_os.stderr)
        self.assertIn('ubuntu-24.04-debs', res_os.stdout + res_os.stderr)

        tmp = self.make_workdir('rise-inspect-ss-')
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        write_exec(bin_dir / 'id', 'if [ "${1:-}" = "-u" ]; then echo 0; else /usr/bin/id "$@"; fi\n')
        write_exec(bin_dir / 'uname', 'case "${1:-}" in -m) echo x86_64;; -s) echo Linux;; -r) echo 5.15.0;; esac\n')
        write_exec(bin_dir / 'hostname', 'echo harbor1\n')
        write_exec(bin_dir / 'nproc', 'echo 4\n')
        write_exec(bin_dir / 'systemctl', 'if [ "${1:-}" = "is-active" ] && [ "${3:-}" = "docker" ]; then exit 0; fi; exit 3\n')
        write_exec(bin_dir / 'blkid', 'exit 0\n')
        write_exec(bin_dir / 'wipefs', 'exit 0\n')
        write_exec(bin_dir / 'ip', 'if [ "${1:-}" = "-o" ]; then echo "2: eth0 inet 10.0.0.10/24"; else echo "[]"; fi\n')
        write_exec(bin_dir / 'findmnt', 'echo \'{"filesystems":[]}\'\n')
        write_exec(bin_dir / 'lsblk', 'echo \'{"blockdevices":[]}\'\n')
        write_exec(
            bin_dir / 'ss',
            'cat <<EOF\n'
            'LISTEN 0 128 0.0.0.0:443 0.0.0.0:* users:(("nginx",pid=12,fd=3))\n'
            'LISTEN 0 128 0.0.0.0:6443 0.0.0.0:* users:(("kube-apiserver",pid=22,fd=4))\n'
            'EOF\n',
        )
        for tool in ('bash', 'awk', 'cut', 'grep', 'cat', 'ls', 'xargs'):
            target = '/bin/bash' if tool == 'bash' else shutil.which(tool)
            self.assertIsNotNone(target, tool)
            os.symlink(target, bin_dir / tool)

        script_text = (ROOT / 'node_scripts' / 'inspect.sh').read_text(encoding='utf-8')
        if Path('/etc/os-release').exists() and Path('/proc/meminfo').exists() and Path('/etc/machine-id').exists():
            run_script = ROOT / 'node_scripts' / 'inspect.sh'
        else:
            os_rel = tmp / 'os-release'
            os_rel.write_text('ID=ubuntu\nVERSION_ID="22.04"\nVERSION="22.04 LTS"\n', encoding='utf-8')
            meminfo = tmp / 'meminfo'
            meminfo.write_text('MemTotal: 8192000 kB\n', encoding='utf-8')
            machine_id = tmp / 'machine-id'
            machine_id.write_text('0123456789abcdef0123456789abcdef\n', encoding='utf-8')
            patched = (
                script_text
                .replace('. /etc/os-release', f'. "{os_rel}"')
                .replace('/proc/meminfo', str(meminfo))
                .replace('/etc/machine-id', str(machine_id))
            )
            run_script = tmp / 'inspect-copy.sh'
            run_script.write_text(patched, encoding='utf-8')

        res_harbor = subprocess.run(
            ['/bin/bash', str(run_script), '443', '0', '8443', '/data/share/nfs-data', 'c1', 'harbor', 'registry'],
            env={'PATH': str(bin_dir)}, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_harbor.returncode, 0, msg=res_harbor.stderr + res_harbor.stdout)
        self.assertIn('RISE_CONFLICT=仓库端口占用:443(nginx)', res_harbor.stdout)
        self.assertNotIn('端口占用:6443', res_harbor.stdout)

        res_k8s = subprocess.run(
            ['/bin/bash', str(run_script), '443', '0', '8443', '/data/share/nfs-data', 'c1', 'k8s', 'control_plane,worker,etcd'],
            env={'PATH': str(bin_dir)}, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_k8s.returncode, 0, msg=res_k8s.stderr + res_k8s.stdout)
        self.assertIn('RISE_CONFLICT=端口占用:6443(kube-apiserver)', res_k8s.stdout)
        self.assertNotIn('仓库端口占用:443', res_k8s.stdout)
        self.assertNotIn('运行中的服务:docker', res_k8s.stdout)

    def test_nfs_server_sh_strips_trailing_slash_and_cleans_trap_files(self):
        tmp = self.make_workdir('rise-nfs-')
        dest_root = tmp / 'rootfs'
        etc_dir = dest_root / 'etc'
        exports_d = etc_dir / 'exports.d'
        exports_d.mkdir(parents=True)
        (etc_dir / 'os-release').write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding='utf-8')
        (etc_dir / 'exports').write_text('/data/share/nfs-data/ 10.0.0.0/24(rw,sync)\n', encoding='utf-8')

        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        write_exec(bin_dir / 'exportfs', 'echo "/data/share/nfs-data"\n')
        write_exec(bin_dir / 'systemctl', 'exit 0\n')
        write_exec(bin_dir / 'chown', 'exit 0\n')

        nfs_path = tmp / 'srv' / 'nfs-data'
        nfs_path.mkdir(parents=True)
        nfs_path.chmod(0o777)
        tmpdir = tmp / 'nfs-tmp'
        tmpdir.mkdir()
        uid, gid = str(os.getuid()), str(os.getgid())

        # Trailing slashes in CLI arg must still match trailing-slash entry in /etc/exports.
        conflict = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
             '/data/share/nfs-data///', '10.0.0.0/24', 'prod', uid, gid, 'apply', ''],
            env={'PATH': f'{bin_dir}:/usr/bin:/bin', 'NFS_DEST_ROOT': str(dest_root), 'TMPDIR': str(tmpdir)},
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn('NFS 路径已有现场导出配置', conflict.stderr)

        # Real apply with trailing slashes on nfs_path strips slashes cleanly and leaves zero temp files in TMPDIR or exports.d.
        (etc_dir / 'exports').write_text('', encoding='utf-8')
        apply_res = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
             str(nfs_path) + '///', '10.0.0.11', 'prod', uid, gid, 'apply', 'models'],
            env={'PATH': f'{bin_dir}:/usr/bin:/bin', 'NFS_DEST_ROOT': str(dest_root), 'TMPDIR': str(tmpdir)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(apply_res.returncode, 0, msg=apply_res.stderr + apply_res.stdout)
        exported_cfg = (exports_d / 'rise-prod.exports').read_text(encoding='utf-8')
        self.assertIn(f'{nfs_path} 10.0.0.11(rw,sync,no_root_squash', exported_cfg)
        self.assertNotIn(f'{nfs_path}/', exported_cfg)
        self.assertEqual(list(tmpdir.iterdir()), [])
        self.assertEqual([p.name for p in exports_d.iterdir()], ['rise-prod.exports'])

        # Trap must also clean TMPDIR when verify fails before completion.
        (exports_d / 'rise-prod.exports').write_text('unmanaged\n', encoding='utf-8')
        fail_res = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
             str(nfs_path), '10.0.0.11', 'prod', uid, gid, 'apply', 'models'],
            env={'PATH': f'{bin_dir}:/usr/bin:/bin', 'NFS_DEST_ROOT': str(dest_root), 'TMPDIR': str(tmpdir)},
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(fail_res.returncode, 0)
        self.assertEqual(list(tmpdir.iterdir()), [])

    def test_nfs_adopts_old_managed_skips_compat_site_and_nerdctl_backs_up_unmanaged(self):
        tmp = self.make_workdir('rise-nfs-adopt-')
        dest_root = tmp / 'rootfs'
        etc_dir = dest_root / 'etc'
        exports_d = etc_dir / 'exports.d'
        exports_d.mkdir(parents=True)
        (etc_dir / 'os-release').write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding='utf-8')
        (etc_dir / 'exports').write_text('', encoding='utf-8')

        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        write_exec(bin_dir / 'exportfs', 'echo "ok"\n')
        write_exec(bin_dir / 'systemctl', 'exit 0\n')
        write_exec(bin_dir / 'chown', 'exit 0\n')

        nfs_path = tmp / 'srv' / 'nfs-data'
        nfs_path.mkdir(parents=True)
        nfs_path.chmod(0o777)
        uid, gid = str(os.getuid()), str(os.getgid())
        env = {'PATH': f'{bin_dir}:/usr/bin:/bin', 'NFS_DEST_ROOT': str(dest_root), 'TMPDIR': str(tmp)}

        # 1) Old # rise-managed:<old-cluster> export for same path is adopted and superseded file removed.
        old_cfg = exports_d / 'rise-oldcluster.exports'
        old_cfg.write_text(f'# rise-managed:oldcluster\n{nfs_path} 10.0.0.10(rw,sync,no_root_squash)\n', encoding='utf-8')
        adopt_res = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
             str(nfs_path), '10.0.0.11 10.0.0.12', 'newcluster', uid, gid, 'apply', 'models'],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(adopt_res.returncode, 0, msg=adopt_res.stderr + adopt_res.stdout)
        self.assertIn('检测到旧集群的 NFS 受管导出配置', adopt_res.stderr)
        self.assertFalse(old_cfg.exists(), 'superseded old rise-managed exports must be removed')
        new_cfg = exports_d / 'rise-newcluster.exports'
        self.assertTrue(new_cfg.is_file())
        self.assertIn('# rise-managed:newcluster', new_cfg.read_text(encoding='utf-8'))

        # Verify passes immediately after adoption.
        verify_adopt = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
             str(nfs_path), '10.0.0.11 10.0.0.12', 'newcluster', uid, gid, 'verify', 'models'],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(verify_adopt.returncode, 0, msg=verify_adopt.stderr + verify_adopt.stdout)

        # 2) Compatible non-managed /etc/exports (rw + no_root_squash covering all clients) skips overwrite on apply & verify.
        new_cfg.unlink()
        site_line = f'{nfs_path} 10.0.0.11(rw,sync,no_root_squash) 10.0.0.12(rw,sync,no_root_squash)\n'
        (etc_dir / 'exports').write_text(site_line, encoding='utf-8')
        compat_apply = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
             str(nfs_path), '10.0.0.11 10.0.0.12', 'newcluster', uid, gid, 'apply', 'models,nfs-data'],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(compat_apply.returncode, 0, msg=compat_apply.stderr + compat_apply.stdout)
        self.assertIn('已有兼容现场导出配置', compat_apply.stderr)
        self.assertFalse(new_cfg.exists(), 'must not write duplicate managed exports when reusing compatible site export')
        self.assertEqual((etc_dir / 'exports').read_text(encoding='utf-8'), site_line)
        self.assertTrue((nfs_path / 'nfs-data').is_dir())

        compat_verify = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
             str(nfs_path), '10.0.0.11 10.0.0.12', 'newcluster', uid, gid, 'verify', 'models,nfs-data'],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(compat_verify.returncode, 0, msg=compat_verify.stderr + compat_verify.stdout)

        # Missing one required client IP in site export must still hard-block.
        missing_client = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
             str(nfs_path), '10.0.0.11 10.0.0.12 10.0.0.13', 'newcluster', uid, gid, 'apply', 'models'],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(missing_client.returncode, 0)
        self.assertIn('NFS 路径已有现场导出配置', missing_client.stderr)

        # 3) nerdctl.sh backs up unmanaged nerdctl.toml once and skips rewrite when identical.
        nerd_root = tmp / 'nerd-rootfs'
        toml = nerd_root / 'etc' / 'nerdctl' / 'nerdctl.toml'
        toml.parent.mkdir(parents=True)
        toml.write_text('cgroup_manager = "cgroupfs"\n', encoding='utf-8')
        nerd_bin = nerd_root / 'usr' / 'local' / 'bin' / 'nerdctl'
        nerd_bin.parent.mkdir(parents=True)
        nerd_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        nerd_bin.chmod(0o755)
        n_res = subprocess.run(
            ['/bin/sh', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nerdctl' / 'files' / 'nerdctl.sh'), '/unused', 'amd64'],
            env={'PATH': '/usr/bin:/bin', 'NERDCTL_DEST_ROOT': str(nerd_root), 'NERDCTL_TEST_UNAME_M': 'x86_64'},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(n_res.returncode, 0, msg=n_res.stderr + n_res.stdout)
        backup = nerd_root / 'etc' / 'nerdctl' / 'nerdctl.toml.before-rise'
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding='utf-8'), 'cgroup_manager = "cgroupfs"\n')
        self.assertIn('# rise-managed:nerdctl', toml.read_text(encoding='utf-8'))

        # 4) ntp.sh warns before backing up & overwriting a synced unmanaged chrony.conf.
        ntp_text = (ROOT / 'kk-project' / 'roles' / 'rise' / 'ntp' / 'files' / 'ntp.sh').read_text(encoding='utf-8')
        self.assertIn('检测到节点已有非受管 chrony 配置且当前已同步至时间源', ntp_text)


class SshKeySymlinkChmodTests(TempMixin, unittest.TestCase):
    def _gen_ed25519(self, key_path):
        subprocess.run(
            ['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key_path)],
            check=True,
        )

    def test_ssh_key_policy_supports_symlinks_and_auto_chmods_to_600(self):
        tmp = self.make_workdir('rise-keypolicy-')
        real_dir = tmp / 'real'
        link_dir = tmp / 'links'
        real_dir.mkdir(mode=0o755)
        link_dir.mkdir(mode=0o755)
        real_key = real_dir / 'id_ed25519'
        self._gen_ed25519(real_key)
        real_key.chmod(0o644)
        real_pub = Path(str(real_key) + '.pub')
        real_pub.chmod(0o644)

        key_link = link_dir / 'deploy_key'
        pub_link = link_dir / 'deploy_key.pub'
        key_link.symlink_to(real_key)
        pub_link.symlink_to(real_pub)

        res = subprocess.run(
            ['python3', str(ROOT / 'lib' / 'ssh-key-policy.py'), 'key', str(key_link)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertIn('fixing to 0600', res.stderr)
        self.assertEqual(stat.S_IMODE(real_key.stat().st_mode), 0o600)
        self.assertTrue(res.stdout.strip().startswith('ssh-ed25519 '))

    def test_node_scripts_keys_sh_check_read_only_and_apply_auto_chmod_and_restriction(self):
        tmp = self.make_workdir('rise-keys-sh-')
        pair = tmp / 'id_ed25519'
        self._gen_ed25519(pair)
        pubkey = Path(str(pair) + '.pub').read_text(encoding='utf-8').strip()

        other_pair = tmp / 'other_ed25519'
        self._gen_ed25519(other_pair)
        other_pub = Path(str(other_pair) + '.pub').read_text(encoding='utf-8').strip()

        home = tmp / 'home'
        real_ssh = tmp / 'real-ssh'
        home.mkdir(mode=0o755)
        real_ssh.mkdir(mode=0o755)
        real_auth = real_ssh / 'authorized_keys'
        real_auth.write_text(other_pub + '\n', encoding='utf-8')
        real_auth.chmod(0o644)
        (home / '.ssh').symlink_to(real_ssh)

        env = {'PATH': '/usr/bin:/bin', 'HOME': str(home)}
        chk = subprocess.run(
            ['/bin/bash', str(ROOT / 'node_scripts' / 'keys.sh'), '--check', pubkey],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(chk.returncode, 0, msg=chk.stderr + chk.stdout)
        self.assertIn('safe to append', chk.stdout)
        # --check must remain strictly read-only on directory/file modes.
        self.assertEqual(stat.S_IMODE(real_ssh.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(real_auth.stat().st_mode), 0o644)

        apply_res = subprocess.run(
            ['/bin/bash', str(ROOT / 'node_scripts' / 'keys.sh'), pubkey],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(apply_res.returncode, 0, msg=apply_res.stderr + apply_res.stdout)
        self.assertIn('public key appended', apply_res.stdout)
        self.assertEqual(stat.S_IMODE(real_ssh.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(real_auth.stat().st_mode), 0o600)
        lines = real_auth.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 2)

        # Re-applying is idempotent.
        again = subprocess.run(
            ['/bin/bash', str(ROOT / 'node_scripts' / 'keys.sh'), pubkey],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(again.returncode, 0, msg=again.stderr + again.stdout)
        self.assertIn('already authorized', again.stdout)
        self.assertEqual(len(real_auth.read_text(encoding='utf-8').splitlines()), 2)

        # Restricted entry must refuse broadening.
        real_auth.write_text('command="/bin/true" ' + pubkey + '\n', encoding='utf-8')
        restricted = subprocess.run(
            ['/bin/bash', str(ROOT / 'node_scripts' / 'keys.sh'), pubkey],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(restricted.returncode, 0)
        self.assertIn('refusing to broaden', restricted.stderr)


class StorageAndKkYamlTests(TempMixin, unittest.TestCase):
    def test_disks_sh_recommends_existing_for_rw_xfs_and_init_preserves_existing(self):
        tmp = self.make_workdir('rise-disks-')
        blocks = tmp / 'blocks.json'
        mounts_rw = tmp / 'mounts-rw.json'
        mounts_ro = tmp / 'mounts-ro.json'
        blocks.write_text(
            '{"blockdevices":[{"name":"/dev/sda","type":"disk","size":1000000,"children":[{"mountpoint":"/"}]}]}',
            encoding='utf-8',
        )
        mounts_rw.write_text(
            '{"filesystems":[{"target":"/","source":"/dev/sda1","fstype":"ext4","options":"rw"},'
            '{"target":"/data","source":"/dev/sdb1","fstype":"xfs","options":"rw,relatime"}]}',
            encoding='utf-8',
        )
        mounts_ro.write_text(
            '{"filesystems":[{"target":"/","source":"/dev/sda1","fstype":"ext4","options":"rw"},'
            '{"target":"/data","source":"/dev/sdb1","fstype":"xfs","options":"ro"}]}',
            encoding='utf-8',
        )
        rw_res = subprocess.run(
            ['/bin/bash', '-c', f'source "{ROOT}/lib/disks.sh"; recommended_storage_mode "{blocks}" "{mounts_rw}"'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(rw_res.returncode, 0, msg=rw_res.stderr)
        self.assertEqual(rw_res.stdout.strip(), 'existing')

        ro_res = subprocess.run(
            ['/bin/bash', '-c', f'source "{ROOT}/lib/disks.sh"; recommended_storage_mode "{blocks}" "{mounts_ro}"'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(ro_res.returncode, 0, msg=ro_res.stderr)
        self.assertEqual(ro_res.stdout.strip(), 'native')

        init_text = (ROOT / 'init.sh').read_text(encoding='utf-8')
        self.assertNotIn('if [ "$NODE_DATA_MODE" = existing ] && [ "$recommendation" = native ]', init_text)
        self.assertIn('if [ "$NODE_DATA_MODE" = auto ]; then', init_text)
        self.assertIn('if [ "$recommendation" = existing ]; then', init_text)
        self.assertIn('NODE_DATA_MODE=existing', init_text)

    def test_kk_project_sudoers_dropin_and_sudo_user_guards_and_uninstall_behavior(self):
        sudoers_yaml = (ROOT / 'kk-project' / 'roles' / 'native' / 'root' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        self.assertIn('/etc/sudoers.d/90-rise-secure-path', sudoers_yaml)
        self.assertIn('"$VISUDO_BIN" -cf "$TMP_FILE"', sudoers_yaml)
        self.assertIn('chmod 0440 "$TARGET"', sudoers_yaml)
        self.assertNotIn('/etc/sudoers\n', sudoers_yaml)
        self.assertNotIn('>> /etc/sudoers', sudoers_yaml)
        self.assertIn('/tmp/kubekey', sudoers_yaml)
        self.assertIn('chmod 1777 /tmp/kubekey "$TMP_DIR"', sudoers_yaml)

        # Execute the sudoers.d drop-in snippet in a sandboxed root using fake visudo.
        tmp = self.make_workdir('rise-kk-')
        sudo_root = tmp / 'etc'
        sudo_d = sudo_root / 'sudoers.d'
        sudo_d.mkdir(parents=True)
        (sudo_root / 'sudoers').write_text('root ALL=(ALL) ALL\n', encoding='utf-8')
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        write_exec(bin_dir / 'visudo', 'if [ "${1:-}" != "-cf" ] || [ ! -s "${2:-}" ]; then exit 1; fi; exit 0\n')
        first_task_lines = []
        for line in sudoers_yaml.splitlines()[5:]:
            if line.startswith('- name:'):
                break
            first_task_lines.append(line[4:])
        cmd_block = '\n'.join(first_task_lines)
        patched_sudo = cmd_block.replace('/etc/sudoers.d', str(sudo_d))
        res_sudo = subprocess.run(
            ['/bin/bash', '-euo', 'pipefail', '-c', patched_sudo],
            env={'PATH': f'{bin_dir}:/usr/bin:/bin'},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_sudo.returncode, 0, msg=res_sudo.stderr + res_sudo.stdout)
        dropin = sudo_d / '90-rise-secure-path'
        self.assertEqual(stat.S_IMODE(dropin.stat().st_mode), 0o440)
        self.assertIn('Defaults secure_path=', dropin.read_text(encoding='utf-8'))
        self.assertEqual((sudo_root / 'sudoers').read_text(encoding='utf-8'), 'root ALL=(ALL) ALL\n')

        for rel in (
            'kk-project/roles/kubernetes/init-kubernetes/tasks/init_kubernetes.yaml',
            'kk-project/roles/kubernetes/join-kubernetes/tasks/main.yaml',
            'kk-project/roles/certs/renew/kubernetes/tasks/kube.yaml',
            'kk-project/roles/uninstall/kubernetes/tasks/kubernetes.yaml',
        ):
            text = (ROOT / rel).read_text(encoding='utf-8')
            self.assertIn('if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then', text, msg=rel)
            self.assertNotIn('/home/"$SUDO_USER"', text.replace('SUDO_USER:-}', ''), msg=rel)

        for rel in (
            'kk-project/roles/certs/init/tasks/main.yaml',
            'kk-project/roles/download/tasks/main.yaml',
        ):
            text = (ROOT / rel).read_text(encoding='utf-8')
            self.assertIn('if [ -n "${SUDO_UID:-}" ] && [ -n "${SUDO_GID:-}" ]; then', text, msg=rel)

        # Execute uninstall drop-in preservation + symlinked /var/lib/kubelet cleanup with SUDO_USER unset.
        uninstall_yaml = (ROOT / 'kk-project' / 'roles' / 'uninstall' / 'kubernetes' / 'tasks' / 'kubernetes.yaml').read_text(encoding='utf-8')
        self.assertIn("! -name 'rise-data.conf'", uninstall_yaml)
        self.assertIn('if [ -L /var/lib/kubelet ]; then', uninstall_yaml)

        kubelet_target = tmp / 'data' / 'kubelet'
        kubelet_target.mkdir(parents=True)
        (kubelet_target / 'pods').mkdir()
        (kubelet_target / 'pods' / 'p1').write_text('x', encoding='utf-8')
        kubelet_link = tmp / 'var-lib-kubelet'
        kubelet_link.symlink_to(kubelet_target)
        dropin_dir = tmp / 'kubelet.service.d'
        dropin_dir.mkdir()
        (dropin_dir / 'rise-data.conf').write_text('[Service]\n', encoding='utf-8')
        (dropin_dir / '10-kubeadm.conf').write_text('[Service]\n', encoding='utf-8')
        root_kube = tmp / 'root-kube-config'
        root_kube.write_text('kubeconfig', encoding='utf-8')

        uninstall_script = (
            f'if [ -d "{dropin_dir}" ]; then\n'
            f'  find "{dropin_dir}" -mindepth 1 -maxdepth 1 ! -name \'rise-data.conf\' -exec rm -rf -- {{}} +\n'
            f'  rmdir "{dropin_dir}" 2>/dev/null || true\n'
            'fi\n'
            f'if [ -L "{kubelet_link}" ]; then\n'
            f'  if [ -d "{kubelet_link}" ]; then\n'
            f'    find "{kubelet_link}/" -mindepth 1 -maxdepth 1 -exec rm -rf -- {{}} +\n'
            '  fi\n'
            'else\n'
            f'  rm -rf "{kubelet_link}/"\n'
            'fi\n'
            f'rm -rf "{root_kube}"\n'
            'if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then\n'
            f'  rm -rf "{tmp}/home/$SUDO_USER/.kube/config"\n'
            'fi\n'
        )
        res_un = subprocess.run(
            ['/bin/bash', '-euo', 'pipefail', '-c', uninstall_script],
            env={'PATH': '/usr/bin:/bin'},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_un.returncode, 0, msg=res_un.stderr + res_un.stdout)
        self.assertTrue((dropin_dir / 'rise-data.conf').is_file())
        self.assertFalse((dropin_dir / '10-kubeadm.conf').exists())
        self.assertTrue(kubelet_link.is_symlink())
        self.assertEqual(list(kubelet_target.iterdir()), [])
        self.assertFalse(root_kube.exists())

    def test_common_sh_node_run_bootstrap_fallback_to_ssh_key_for_blank_passwords(self):
        common_text = (ROOT / 'lib' / 'common.sh').read_text(encoding='utf-8')
        self.assertIn(
            'elif [ "${SSH_AUTH_MODE:-bootstrap}" = password ] || { [ "${BOOTSTRAP:-0}" = 1 ] && [ -n "${NODE_PASS_ENV:-}" ] && [ -n "${!NODE_PASS_ENV:-}" ]; }; then',
            common_text,
        )

        # Extract the branching structure under Bash 3.2 or full common.sh under Bash 4.4+.
        tmp = self.make_workdir('rise-noderun-')
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        call_log = tmp / 'calls.log'
        write_exec(bin_dir / 'ssh', f'printf "ssh %s\\n" "$*" >> "{call_log}"; exit 0\n')
        write_exec(bin_dir / 'sshpass', f'printf "sshpass=%s %s\\n" "${{SSHPASS:-}}" "$*" >> "{call_log}"; exit 0\n')
        for tool in ('mktemp', 'cat', 'rm', 'printf'):
            target = shutil.which(tool)
            if target:
                os.symlink(target, bin_dir / tool)
        script_file = tmp / 'noop.sh'
        script_file.write_text('echo hi\n', encoding='utf-8')
        ssh_key = tmp / 'id_ed25519'
        ssh_key.write_text('KEY\n', encoding='utf-8')
        ssh_key.chmod(0o600)
        known_hosts = tmp / 'known_hosts'
        known_hosts.write_text('', encoding='utf-8')

        if bash_supports_common_sh():
            runner = (
                f'source "{ROOT}/lib/common.sh"\n'
                f'RUN_DIR="{tmp}"; SSH_KEY="{ssh_key}"; SSH_KNOWN_HOSTS="{known_hosts}"\n'
                'SSH_AUTH_MODE=bootstrap; BOOTSTRAP=1; NODE_CONNECTION=ssh; NODE_PORT=22; NODE_USER=root\n'
                'NODE_NAME=node1; NODE_ADDRESS=10.0.0.1; NODE_PASS_ENV=P1; P1=Secret1\n'
                f'node_run "{script_file}"\n'
                'NODE_NAME=node2; NODE_ADDRESS=10.0.0.2; NODE_PASS_ENV=P2; unset P2\n'
                f'node_run "{script_file}"\n'
            )
            res = subprocess.run(
                ['/bin/bash', '-c', runner],
                env={'PATH': f'{bin_dir}:/usr/bin:/bin'},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            lines = call_log.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].startswith('sshpass=Secret1 '), msg=lines)
            self.assertTrue(lines[1].startswith('ssh ') and str(ssh_key) in lines[1], msg=lines)


class IptablesBackendInspectionTests(TempMixin, unittest.TestCase):
    def _run_inspect(self, ipt_v, ip6t_v, legacy_save='', nft_save='', comp='k8s', roles='control_plane'):
        tmp = self.make_workdir('rise-ipt-')
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        os_rel = tmp / 'os-release'
        os_rel.write_text('ID=ubuntu\nVERSION_ID="22.04"\nVERSION="22.04 LTS"\n', encoding='utf-8')
        meminfo = tmp / 'meminfo'
        meminfo.write_text('MemTotal:       16384000 kB\n', encoding='utf-8')
        mid = tmp / 'machine-id'
        mid.write_text('11112222333344445555666677778888\n', encoding='utf-8')

        write_exec(bin_dir / 'uname', 'case "${1:-}" in -s) echo Linux;; -m) echo x86_64;; -r) echo 5.15.0-generic;; *) echo Linux;; esac\n')
        write_exec(bin_dir / 'id', 'echo 0\n')
        write_exec(bin_dir / 'hostname', 'echo node1\n')
        write_exec(bin_dir / 'nproc', 'echo 8\n')
        write_exec(bin_dir / 'lsblk', 'echo \'{"blockdevices":[]}\'\n')
        write_exec(bin_dir / 'findmnt', 'echo \'{"filesystems":[]}\'\n')
        write_exec(bin_dir / 'blkid', 'exit 0\n')
        write_exec(bin_dir / 'wipefs', 'exit 0\n')
        write_exec(bin_dir / 'systemctl', 'exit 1\n')
        write_exec(bin_dir / 'ss', 'exit 0\n')
        write_exec(
            bin_dir / 'ip',
            'case "$*" in *addr*) echo "2: eth0    inet 192.168.10.100/24 brd 192.168.10.255 scope global eth0";; *) echo "[]";; esac\n',
        )
        write_exec(bin_dir / 'iptables', f'if [ "${{1:-}}" = "-V" ]; then echo "{ipt_v}"; fi; exit 0\n')
        write_exec(bin_dir / 'ip6tables', f'if [ "${{1:-}}" = "-V" ]; then echo "{ip6t_v}"; fi; exit 0\n')
        write_exec(bin_dir / 'iptables-legacy-save', f"cat <<'EOF'\n{legacy_save}\nEOF\n")
        write_exec(bin_dir / 'ip6tables-legacy-save', 'exit 0\n')
        write_exec(bin_dir / 'iptables-nft-save', f"cat <<'EOF'\n{nft_save}\nEOF\n")
        write_exec(bin_dir / 'ip6tables-nft-save', 'exit 0\n')

        for tool in ('cat', 'awk', 'xargs', 'cut', 'grep', 'ls', 'bash', 'sh'):
            target = bin_dir / tool
            if not target.exists():
                resolved = shutil.which(tool)
                if resolved:
                    os.symlink(resolved, target)

        env = {
            'PATH': str(bin_dir),
            'OS_RELEASE_FILE': str(os_rel),
            'RISE_MEMINFO_FILE': str(meminfo),
            'RISE_MACHINE_ID_FILE': str(mid),
        }
        res = subprocess.run(
            ['bash', str(ROOT / 'node_scripts' / 'inspect.sh'), '0', '0', '8443', '/data/nfs', 'testc', comp, roles],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        return res.stdout

    def test_inspect_detects_iptables_backend_mismatch_and_dual_table_residue(self):
        clean = self._run_inspect('iptables v1.8.7 (nf_tables)', 'ip6tables v1.8.7 (nf_tables)', legacy_save='*filter\n:INPUT ACCEPT [0:0]\nCOMMIT')
        self.assertIn('RISE_IPTABLES_BACKEND=nf_tables\n', clean)
        self.assertIn('RISE_IP6TABLES_BACKEND=nf_tables\n', clean)
        self.assertNotIn('RISE_CONFLICT=iptables', clean)

        mismatch = self._run_inspect('iptables v1.8.7 (legacy)', 'ip6tables v1.8.7 (nf_tables)')
        self.assertIn('RISE_CONFLICT=iptables后端不一致:iptables=legacy,ip6tables=nf_tables', mismatch)

        residue_nft = self._run_inspect(
            'iptables v1.8.7 (nf_tables)', 'ip6tables v1.8.7 (nf_tables)',
            legacy_save='*nat\n:KUBE-SERVICES - [0:0]\nCOMMIT',
        )
        self.assertIn('RISE_CONFLICT=iptables双表残留:当前使用nf_tables但iptables-legacy存在历史K8s/Calico/Docker链', residue_nft)

        residue_legacy = self._run_inspect(
            'iptables v1.8.7 (legacy)', 'ip6tables v1.8.7 (legacy)',
            nft_save='*filter\n:cali-INPUT - [0:0]\nCOMMIT',
        )
        self.assertIn('RISE_CONFLICT=iptables双表残留:当前使用legacy但iptables-nft存在历史K8s/Calico/Docker链', residue_legacy)

        harbor_only = self._run_inspect(
            'iptables v1.8.7 (legacy)', 'ip6tables v1.8.7 (nf_tables)',
            comp='harbor', roles='registry',
        )
        self.assertNotIn('RISE_CONFLICT=iptables', harbor_only)

    def test_web_conflict_classification_and_uninstall_network_cleanup(self):
        if str(ROOT / 'web') not in sys.path:
            sys.path.insert(0, str(ROOT / 'web'))
        import execution
        for prefix in ('iptables后端不一致:iptables=legacy,ip6tables=nf_tables', 'iptables双表残留:当前使用nf_tables'):
            detail, cleanable = execution._classify_node_conflicts([prefix, '运行中的服务:containerd'])
            self.assertEqual(cleanable, [])
            self.assertEqual(detail[0]['category'], 'hard')
            self.assertEqual(detail[1]['category'], 'hard')

        network_yaml = (ROOT / 'kk-project' / 'roles' / 'uninstall' / 'kubernetes' / 'tasks' / 'network.yaml').read_text(encoding='utf-8')
        self.assertIn('iptables -F -t mangle', network_yaml)
        self.assertIn('ip6tables -F -t nat', network_yaml)

    def test_components_reuse_harbor_allows_port_with_process_and_log_hygiene(self):
        comp_text = (ROOT / 'lib' / 'components.sh').read_text(encoding='utf-8')
        wf_text = (ROOT / 'lib' / 'workflow.sh').read_text(encoding='utf-8')
        common_text = (ROOT / 'lib' / 'common.sh').read_text(encoding='utf-8')
        self.assertIn('"仓库端口占用:$HARBOR_PORT("*)', comp_text)
        self.assertIn("--preflight) label='校验仓库镜像清单与架构'", wf_text)
        self.assertIn('_RISE_NFS_NOTICED=true', common_text)

        if not bash_supports_common_sh():
            return
        tmp = self.make_workdir('rise-reuse-port-')
        state_dir = tmp / 'state'
        harbor_state = tmp / 'state.harbor'
        harbor_state.mkdir(parents=True)
        run_dir = tmp / 'run'
        (run_dir / 'check').mkdir(parents=True)
        node_identity = [{'name': 'node1', 'ip': '192.168.10.100', 'arch': 'amd64', 'machine_id': 'mid1', 'uuid': 'u1'}]
        import json as _json
        (harbor_state / 'identity.json').write_text(_json.dumps({'nodes': node_identity}), encoding='utf-8')
        summary_ok = [{
            'name': 'node1', 'ip': '192.168.10.100', 'arch': 'amd64', 'machine_id': 'mid1', 'uuid': 'u1',
            'conflicts': ['运行中的服务:docker', '运行中的服务:containerd', '仓库端口占用:443(docker-proxy)'],
        }]
        (run_dir / 'check' / 'summary.json').write_text(_json.dumps(summary_ok), encoding='utf-8')

        base_script = (
            f'set -euo pipefail\n'
            f'source "{ROOT}/lib/common.sh"\n'
            f'source "{ROOT}/lib/components.sh"\n'
            f'STATE_DIR="{state_dir}"\nRUN_DIR="{run_dir}"\n'
            'HARBOR_PORT=443\nREUSE_HARBOR=true\nCOMPONENTS=k8s\nNFS_MODE=new\nNFS_NODE=node1\n'
        )
        ok_script = (
            base_script +
            'NODES="node1|192.168.10.100|192.168.10.100|root|22|amd64|ubuntu2204|control_plane,worker,etcd,registry|ssh|/data|existing||"\n'
            'component_check_existing_report\n'
            'WF_ACTIVE=images-verify; nfs_notice\n'
            'WF_ACTIVE=services-init; nfs_notice; nfs_notice\n'
        )
        res_ok = subprocess.run(['/bin/bash', '-c', ok_script], capture_output=True, text=True, check=False)
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr + res_ok.stdout)
        self.assertEqual((res_ok.stdout + res_ok.stderr).count('已选择 NFS：'), 1, msg=res_ok.stdout + res_ok.stderr)

        bad_script = (
            base_script +
            'NODES="node1|192.168.10.100|192.168.10.100|root|22|amd64|ubuntu2204|control_plane,worker,etcd|ssh|/data|existing||"\n'
            'component_check_existing_report\n'
        )
        res_bad = subprocess.run(['/bin/bash', '-c', bad_script], capture_output=True, text=True, check=False)
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn('未授权的仓库组件', res_bad.stderr + res_bad.stdout)


if __name__ == '__main__':
    unittest.main()
