"""Unit tests for unified OS deps bundles, static busybox binaries, SSH askpass fallback, and OS generalization."""
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'web'))
import config_model  # noqa: E402


def _load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def bash_supported():
    res = subprocess.run(['/bin/bash', '-c', 'echo "${BASH_VERSINFO[0]:-0}.${BASH_VERSINFO[1]:-0}"'], capture_output=True, text=True)
    if res.returncode != 0:
        return False
    major, minor = (int(x) for x in res.stdout.strip().split('.'))
    return (major, minor) >= (4, 4)


def make_exec(path, body):
    path.write_text('#!/usr/bin/env bash\nset -euo pipefail\n' + body, encoding='utf-8')
    path.chmod(0o755)


class TempMixin:
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='rise-deps-bundle-'))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))


class OsDepsCatalogTests(TempMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.os_deps = _load_mod('rise_os_deps_test', ROOT / 'lib' / 'os-deps.py')

    def test_legacy_aliases_and_all_canonical_keys(self):
        self.assertEqual(self.os_deps.canonical_key('ubuntu-22.04-debs'), 'ubuntu2204')
        self.assertEqual(self.os_deps.canonical_key('ubuntu-24.04-debs'), 'ubuntu2404')
        self.assertEqual(self.os_deps.canonical_key('kylin-v10SP3-2403-rpms'), 'kylinv10sp3-2403')
        self.assertEqual(self.os_deps.canonical_key('rocky9'), 'rocky9')
        self.assertEqual(len(self.os_deps.CANONICAL_LABELS), 42)
        self.assertEqual(self.os_deps.detect_os('ubuntu', '24.04', legacy=True), 'ubuntu-24.04-debs')
        self.assertEqual(self.os_deps.detect_os('ubuntu', '22.04', legacy=True), 'ubuntu-22.04-debs')
        self.assertEqual(self.os_deps.detect_os('kylin', 'V10', detail='V10 (Halberd)', legacy=True), 'kylin-v10SP3-2403-rpms')
        self.assertEqual(self.os_deps.detect_os('rocky', '9.4'), 'rocky9')
        self.assertEqual(self.os_deps.detect_os('debian', '12'), 'debian12')
        self.assertEqual(self.os_deps.detect_os('openeuler', '24.03', detail='24.03 (LTS-SP1)'), 'openeuler24.03sp1')
        self.assertEqual(self.os_deps.detect_os('anolis', '23.2'), 'anolis23.2')

    def test_match_preserves_legacy_and_supports_new_distros(self):
        ok, _ = self.os_deps.match_declared('kylin-v10SP3-2403-rpms', 'kylin', 'V10', 'V10 (Halberd)')
        self.assertTrue(ok)
        ok, msg = self.os_deps.match_declared('kylin-v10SP3-2403-rpms', 'kylin', 'V10', 'V10 (Sword)')
        self.assertFalse(ok)
        self.assertIn('麒麟', msg)
        self.assertTrue(self.os_deps.match_declared('rocky9', 'rocky', '9.5')[0])
        self.assertFalse(self.os_deps.match_declared('rocky9', 'rocky', '8.9')[0])
        self.assertTrue(self.os_deps.match_declared('openeuler24.03sp1', 'openeuler', '24.03', '24.03 (LTS-SP1)')[0])

    def test_resolve_bundle_verifies_sha256_and_catches_tamper(self):
        dd = self.tmp / 'deps'
        dd.mkdir()
        blob = b'test-bundle-content'
        name = 'k8s-depends_rocky9_amd64.tgz'
        (dd / name).write_bytes(blob)
        sha = hashlib.sha256(blob).hexdigest()
        (dd / 'sha256sums.txt').write_text(f'{sha}  {name}\n', encoding='utf-8')
        resolved = self.os_deps.resolve_bundle('rocky9', 'amd64', dd, verify_sha256=True)
        self.assertEqual(resolved, dd / name)
        (dd / name).write_bytes(b'corrupted')
        with self.assertRaises(ValueError):
            self.os_deps.resolve_bundle('rocky9', 'amd64', dd, verify_sha256=True)


class StaticToolsTests(unittest.TestCase):
    def test_static_busybox_present_for_both_arches(self):
        for arch, expected_em in (('amd64', 62), ('arm64', 183)):
            path = ROOT / 'assets' / 'tools' / arch / 'busybox'
            self.assertTrue(path.is_file(), f'missing static busybox: {path}')
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR)
            data = path.read_bytes()
            self.assertEqual(data[:4], b'\x7fELF')
            self.assertEqual(data[4], 2)
            em = struct.unpack('<H', data[18:20])[0]
            self.assertEqual(em, expected_em)
            e_phoff = struct.unpack('<Q', data[32:40])[0]
            e_phentsize, e_phnum = struct.unpack('<HH', data[54:58])
            has_interp = any(
                struct.unpack('<I', data[e_phoff + i * e_phentsize : e_phoff + i * e_phentsize + 4])[0] == 3
                for i in range(e_phnum)
            )
            self.assertFalse(has_interp, f'busybox must be statically linked: {path}')
            for applet in (b'httpd', b'nslookup', b'wget'):
                self.assertIn(applet, data, f'busybox missing applet {applet.decode()}: {path}')
            pz = ROOT / 'assets' / 'tools' / arch / 'pigz'
            if pz.is_file():
                pdata = pz.read_bytes()
                pem = struct.unpack('<H', pdata[18:20])[0]
                self.assertEqual(pem, expected_em)
                pe_phoff = struct.unpack('<Q', pdata[32:40])[0]
                pe_size, pe_num = struct.unpack('<HH', pdata[54:58])
                p_interp = any(
                    struct.unpack('<I', pdata[pe_phoff + i * pe_size : pe_phoff + i * pe_size + 4])[0] == 3
                    for i in range(pe_num)
                )
                self.assertFalse(p_interp, f'pigz must be statically linked: {pz}')


class SshPassFallbackTests(TempMixin, unittest.TestCase):
    def test_ssh_pass_wrapper_uses_askpass_and_preserves_binary_stdin(self):
        fake_ssh = self.tmp / 'fake-ssh'
        captured_pw = self.tmp / 'pw.txt'
        captured_stdin = self.tmp / 'stdin.bin'
        fake_ssh.write_text(
            f'#!/usr/bin/env python3\n'
            f'import os, subprocess, sys\n'
            f'pw = subprocess.check_output([os.environ["SSH_ASKPASS"]], env=os.environ, text=True).rstrip("\\n")\n'
            f'open({str(captured_pw)!r}, "w").write(pw)\n'
            f'open({str(captured_stdin)!r}, "wb").write(sys.stdin.buffer.read())\n'
            f'sys.stdout.write("ssh-ok\\n")\n',
            encoding='utf-8',
        )
        fake_ssh.chmod(0o755)
        payload = bytes(range(256))
        env = os.environ.copy()
        env['SSHPASS'] = 'P@ss#123'
        res = subprocess.run(
            [sys.executable, str(ROOT / 'lib' / 'ssh-pass.py'), str(fake_ssh), 'root@127.0.0.1', 'cat'],
            input=payload,
            env=env,
            capture_output=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout, b'ssh-ok\n')
        self.assertEqual(captured_pw.read_text(encoding='utf-8'), 'P@ss#123')
        self.assertEqual(captured_stdin.read_bytes(), payload)

    @unittest.skipUnless(bash_supported(), 'Requires Bash >= 4.4')
    def test_common_sh_ssh_with_password_falls_back_when_sshpass_missing(self):
        bin_dir = self.tmp / 'bin'
        bin_dir.mkdir()
        for tool in ('bash', 'cat', 'chmod', 'cp', 'dirname', 'env', 'install', 'jq', 'mkdir', 'mktemp', 'python3', 'rm', 'uname'):
            src = shutil.which(tool)
            if src:
                os.symlink(src, bin_dir / tool)
        log = self.tmp / 'ssh.log'
        make_exec(
            bin_dir / 'ssh',
            f'pw=$("$SSH_ASKPASS")\nprintf "asked=%s args=%s\\n" "$pw" "$*" >> "{log}"\n',
        )
        script = f'''
set -euo pipefail
ROOT="{ROOT}"
RUN_DIR="{self.tmp}"
. "$ROOT/lib/common.sh"
NODE_NAME=n1; NODE_ADDRESS=192.0.2.9; NODE_PORT=22; NODE_USER=root; NODE_CONNECTION=ssh
NODE_PASS_ENV=TEST_PW; TEST_PW="S3cr3t!"
SSH_AUTH_MODE=password
node_run "{ROOT / 'node_scripts' / 'endpoint.sh'}" 127.0.0.1 6443
'''
        res = subprocess.run(['/bin/bash', '-c', script], env={'PATH': str(bin_dir)}, capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertIn('asked=S3cr3t!', log.read_text(encoding='utf-8'))


class DepsAndScriptsTests(TempMixin, unittest.TestCase):
    def _setup_bin(self, pkg_mgr, with_nft=False, with_ebtables=True):
        bin_dir = self.tmp / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        pkg_log = self.tmp / 'pkg.log'
        cmds = ['conntrack', 'ipset', 'ipvsadm', 'mount.nfs', 'chronyd', 'chronyc', 'busybox', 'exportfs']
        if with_ebtables:
            cmds.append('ebtables')
        if with_nft:
            cmds.append('nft')
        else:
            cmds.append('iptables')
        for cmd in cmds:
            make_exec(bin_dir / cmd, 'exit 0\n')
        make_exec(bin_dir / 'id', 'if [ "${1:-}" = "-u" ]; then echo 0; else /usr/bin/id "$@"; fi\n')
        make_exec(bin_dir / 'uname', 'case "${1:-}" in -m) echo x86_64;; -s) echo Linux;; -r) echo 5.14.0-el9.x86_64;; *) /usr/bin/uname "$@";; esac\n')
        make_exec(
            bin_dir / pkg_mgr,
            f'printf "%s %s\\n" "{pkg_mgr}" "$*" >> "{pkg_log}"\n'
            f'cat <<\'EOF\' > "{bin_dir}/socat"\n#!/usr/bin/env bash\nexit 0\nEOF\nchmod 755 "{bin_dir}/socat"\n',
        )
        for util in (
            'bash', 'sh', 'tar', 'gzip', 'gunzip', 'mkdir', 'rm', 'cp', 'mv', 'ln',
            'cat', 'chmod', 'chown', 'stat', 'date', 'grep', 'awk', 'sed', 'find',
            'sort', 'head', 'tail', 'wc', 'cut', 'tr', 'mktemp', 'dirname',
            'basename', 'env', 'python3', 'ls', 'readlink', 'printf', 'test', 'cd', 'sha256sum', 'shasum',
        ):
            tgt = bin_dir / util
            if not tgt.exists():
                src = shutil.which(util)
                if src:
                    os.symlink(src, tgt)
        return bin_dir, pkg_log

    def _build_bundle_tgz(self, out_path, subdir, files):
        with tarfile.open(out_path, 'w:gz') as tf:
            for name, content in files.items():
                info = tarfile.TarInfo(f'{subdir}/{name}')
                info.size = len(content)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(content))

    def test_deps_sh_bundle_rpm_with_nft_and_manifest_check(self):
        bin_dir, pkg_log = self._setup_bin('dnf', with_nft=True, with_ebtables=False)
        rpm_bytes = b'fake-rpm-payload'
        manifest = f'# rocky9 amd64\nsocat\t1.7.4\tx86_64\t{hashlib.sha256(rpm_bytes).hexdigest()}\n'.encode('utf-8')
        tgz = self.tmp / 'k8s-depends_rocky9_amd64.tgz'
        self._build_bundle_tgz(tgz, 'k8s-depends_rocky9_amd64', {
            'socat-1.7.4-1.el9.x86_64.rpm': rpm_bytes,
            'manifest.txt': manifest,
        })
        os_rel = self.tmp / 'os-release'
        os_rel.write_text('ID=rocky\nVERSION_ID="9.4"\n', encoding='utf-8')
        res = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'deps' / 'files' / 'deps.sh'), 'bundle', str(tgz), '1'],
            env={'PATH': str(bin_dir), 'OS_RELEASE_FILE': str(os_rel), 'TMPDIR': str(self.tmp)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertIn('[OK] bundle 离线依赖安装完成', res.stdout)
        log = pkg_log.read_text(encoding='utf-8')
        self.assertIn('dnf --disablerepo=* install -y --nogpgcheck', log)
        self.assertIn('socat-1.7.4-1.el9.x86_64.rpm', log)

    def test_deps_sh_bundle_rpm_skips_installed_and_falls_back_skip_broken_on_kylin_conflicts(self):
        bin_dir, pkg_log = self._setup_bin('dnf', with_nft=True, with_ebtables=False)
        # Mock rpm: rpm & selinux-policy already installed on Kylin; socat & python3-audit not installed.
        make_exec(
            bin_dir / 'rpm',
            'if [ "$1" = "-qp" ]; then\n'
            '  b="$(basename "$4")"\n'
            '  case "$b" in\n'
            '    rpm-*) echo rpm ;;\n'
            '    selinux-policy-*) echo selinux-policy ;;\n'
            '    python3-audit-*) echo python3-audit ;;\n'
            '    socat-*) echo socat ;;\n'
            '  esac\n'
            '  exit 0\n'
            'fi\n'
            'if [ "$1" = "-q" ]; then\n'
            '  case "$2" in rpm|selinux-policy) exit 0 ;; *) exit 1 ;; esac\n'
            'fi\n'
            'exit 1\n',
        )
        # Override dnf: fail without --skip-broken when python3-audit is passed; succeed with --skip-broken.
        make_exec(
            bin_dir / 'dnf',
            f'printf "dnf %s\\n" "$*" >> "{pkg_log}"\n'
            'has_skip=0\n'
            'for a in "$@"; do [ "$a" = "--skip-broken" ] && has_skip=1; done\n'
            'if [ "$has_skip" = 0 ] && printf "%s" "$*" | grep -q "python3-audit"; then\n'
            '  echo "Error: conflicting requests (python3-audit)" >&2\n'
            '  exit 1\n'
            'fi\n'
            f'cat > "{bin_dir}/socat" <<\'EOF\'\n#!/bin/sh\nexit 0\nEOF\n'
            f'chmod +x "{bin_dir}/socat"\n'
            'exit 0\n',
        )
        tgz = self.tmp / 'k8s-depends_kylinv10sp3-2403_amd64.tgz'
        self._build_bundle_tgz(tgz, 'k8s-depends_kylinv10sp3-2403_amd64', {
            'socat-1.7.3.2-9.ky10.x86_64.rpm': b'socat-rpm',
            'rpm-4.15.1-54.p02.se.05.ky10.x86_64.rpm': b'rpm-rpm',
            'selinux-policy-3.14.2-81.se.29.12.ky10.noarch.rpm': b'selinux-rpm',
            'python3-audit-3.0-10.se.07.ky10.x86_64.rpm': b'audit-rpm',
        })
        os_rel = self.tmp / 'os-release'
        os_rel.write_text('ID="kylin"\nVERSION_ID="V10"\nVERSION="V10 (Halberd)"\n', encoding='utf-8')
        res = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'deps' / 'files' / 'deps.sh'), 'bundle', str(tgz), '1'],
            env={'PATH': str(bin_dir), 'OS_RELEASE_FILE': str(os_rel), 'TMPDIR': str(self.tmp)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        log = pkg_log.read_text(encoding='utf-8')
        self.assertNotIn('rpm-4.15.1-54.p02', log)
        self.assertNotIn('selinux-policy-3.14.2-81', log)
        self.assertIn('--nobest --skip-broken', log)
        self.assertIn('socat-1.7.3.2-9.ky10.x86_64.rpm', log)

    def test_deps_sh_bundle_deb_skips_nfs_kernel_server_when_not_needed(self):
        bin_dir, pkg_log = self._setup_bin('apt-get', with_nft=False, with_ebtables=True)
        make_exec(bin_dir / 'dpkg', 'exit 0\n')
        make_exec(bin_dir / 'dpkg-deb', 'b="$(basename "$2")"; echo "Package: ${b%%_*}"\necho "Version: 1.0"\n')
        deb_socat = b'fake-socat-deb'
        deb_nfs_srv = b'fake-nfs-kernel-server-deb'
        manifest = (
            f'# ubuntu2204 amd64\n'
            f'socat\t1.7.4\tamd64\t{hashlib.sha256(deb_socat).hexdigest()}\n'
            f'nfs-kernel-server\t2.6.1\tamd64\t{hashlib.sha256(deb_nfs_srv).hexdigest()}\n'
        ).encode('utf-8')
        tgz = self.tmp / 'k8s-depends_ubuntu2204_amd64.tgz'
        self._build_bundle_tgz(tgz, 'k8s-depends_ubuntu2204_amd64', {
            'socat_1.7.4_amd64.deb': deb_socat,
            'nfs-kernel-server_2.6.1_amd64.deb': deb_nfs_srv,
            'manifest.txt': manifest,
        })
        os_rel = self.tmp / 'os-release'
        os_rel.write_text('ID=ubuntu\nVERSION_ID="22.04"\n', encoding='utf-8')
        res = subprocess.run(
            ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'deps' / 'files' / 'deps.sh'), 'bundle', str(tgz), '0'],
            env={'PATH': str(bin_dir), 'OS_RELEASE_FILE': str(os_rel), 'TMPDIR': str(self.tmp)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        log = pkg_log.read_text(encoding='utf-8')
        self.assertIn('install -y socat', log)
        self.assertNotIn('nfs-kernel-server', log)

    @unittest.skipUnless(bash_supported(), 'Requires Bash >= 4.4')
    def test_nfs_server_sh_selects_unit_by_os_family(self):
        for os_id, expected_unit in (('ubuntu', 'nfs-kernel-server'), ('debian', 'nfs-kernel-server'), ('rocky', 'nfs-server')):
            with self.subTest(os_id=os_id):
                case_dir = self.tmp / f'nfs-{os_id}'
                bin_dir = case_dir / 'bin'
                dest = case_dir / 'root'
                bin_dir.mkdir(parents=True)
                (dest / 'etc').mkdir(parents=True)
                (dest / 'etc' / 'os-release').write_text(f'ID={os_id}\nVERSION_ID="12"\n', encoding='utf-8')
                sc_log = case_dir / 'sc.log'
                make_exec(bin_dir / 'exportfs', 'exit 0\n')
                make_exec(bin_dir / 'systemctl', f'printf "%s\\n" "$*" >> "{sc_log}"\nexit 0\n')
                for util in ('bash', 'sh', 'mkdir', 'chmod', 'chown', 'stat', 'mktemp', 'cat', 'mv', 'rm', 'cmp', 'grep', 'awk', 'test', 'ln', 'printf', 'env'):
                    src = shutil.which(util)
                    if src and not (bin_dir / util).exists():
                        os.symlink(src, bin_dir / util)
                share = case_dir / 'nfs-data'
                env = {'PATH': str(bin_dir), 'NFS_DEST_ROOT': str(dest), 'TMPDIR': str(case_dir)}
                res = subprocess.run(
                    ['/bin/bash', str(ROOT / 'kk-project' / 'roles' / 'rise' / 'nfs-server' / 'files' / 'nfs-server.sh'),
                     str(share), '192.0.2.10', 'c1', '65534', '65534', 'apply', ''],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
                self.assertIn(f'enable --now {expected_unit}', sc_log.read_text(encoding='utf-8'))


class ConfigModelBundleTests(unittest.TestCase):
    def test_schema_exposes_bundle_mode_and_discovered_os_options(self):
        spec = config_model.schema()
        deps_mode = next(f for f in spec['settings'] if f['key'] == 'DEPS_MODE')
        self.assertEqual(deps_mode['default'], 'bundle')
        self.assertIn('bundle', deps_mode['enum'])
        self.assertIn('online', deps_mode['enum'])
        self.assertIn('preinstalled', deps_mode['enum'])
        deps_dir = next(f for f in spec['settings'] if f['key'] == 'DEPS_DIR')
        self.assertEqual(deps_dir['visible_when'], {'field': 'DEPS_MODE', 'in': ['bundle']})
        os_field = next(f for f in spec['node_fields'] if f['key'] == 'os')
        self.assertEqual(os_field['default'], 'ubuntu-24.04-debs')
        self.assertIn('rocky9', os_field['enum'])
        self.assertIn('openeuler24.03sp1', os_field['enum'])
        self.assertIn('debian12', os_field['enum'])
