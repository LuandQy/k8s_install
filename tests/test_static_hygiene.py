"""Static hygiene, syntax, permission, CLI/Web parity, and native-reset contract guards.

Upstream kk-project/ minimal patch registry (re-apply when upgrading KubeKey v4.x):
  1. roles/native/root/tasks/main.yaml: chmod 1777 /tmp/kubekey "$TMP_DIR" (sudo SFTP fetch).
  2. roles/uninstall/kubernetes/tasks/kubernetes.yaml: exact pkill -9 -x instead of pgrep -f.
  3. roles/image-registry/{harbor,push}, roles/precheck/image-registry/network,
     roles/kubernetes/{sync-etcd-config,upgrade-kubernetes}: internal curl adds --noproxy '*'.
  4. roles/uninstall/image-registry/{meta/main.yaml,harbor/tasks/main.yaml}: HA keepalived
     uninstall condition gt 1 (not lt 1); symlink data_dir cleans contents without unlinking mount.
  5. playbooks/{delete_cluster,delete_registry}.yaml & roles/uninstall/cri/meta/main.yaml:
     delete.cri=true + delete.image_registry=true also uninstalls Docker/CRI on Harbor nodes.

Run from delivery-v4.0.10:
  bash tools/verify-dev.sh
"""
import ast
import os
from pathlib import Path
import py_compile
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {'assets', 'runtime', '.git', '.test-tmp', '__pycache__', 'licenses'}
BASH_BIN = '/opt/homebrew/bin/bash' if Path('/opt/homebrew/bin/bash').exists() else 'bash'


def iter_repo_files(suffixes):
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in sorted(filenames):
            p = Path(dirpath) / fname
            if p.suffix in suffixes:
                yield p


class StaticHygieneTests(unittest.TestCase):
    def test_all_non_template_shell_scripts_syntax_and_executable(self):
        checked = 0
        for sh in iter_repo_files({'.sh'}):
            body = sh.read_text(encoding='utf-8', errors='replace')
            # Skip Go-template scripts under templates/ that contain {{ ... }}
            if '{{' in body and '/templates/' in sh.as_posix():
                continue
            res = subprocess.run([BASH_BIN, '-n', str(sh)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=f'bash -n failed for {sh.relative_to(ROOT)}: {res.stderr}')
            mode = stat.S_IMODE(sh.stat().st_mode)
            self.assertTrue(mode & stat.S_IXUSR, msg=f'missing +x on {sh.relative_to(ROOT)} (mode {oct(mode)})')
            checked += 1
        self.assertGreaterEqual(checked, 60)

    def test_all_python_files_compile_cleanly(self):
        checked = 0
        for py in iter_repo_files({'.py'}):
            py_compile.compile(str(py), doraise=True)
            checked += 1
        self.assertGreaterEqual(checked, 15)

    def test_no_unsafe_pgrep_or_pkill_f(self):
        pattern = re.compile(r'\b(?:pgrep|pkill)\s+[^\n]*-[a-zA-Z]*f\b')
        for p in iter_repo_files({'.sh', '.yaml', '.yml'}):
            if 'tests/' in p.relative_to(ROOT).as_posix():
                continue
            body = p.read_text(encoding='utf-8', errors='replace')
            for lineno, line in enumerate(body.splitlines(), 1):
                if line.lstrip().startswith('#'):
                    continue
                self.assertIsNone(
                    pattern.search(line),
                    msg=f'unsafe pgrep/pkill -f in {p.relative_to(ROOT)}:{lineno}: {line}',
                )

    def test_no_kubekey_tmp_chmod_700(self):
        pattern = re.compile(r'chmod\s+0?700\b[^\n]*/tmp/kubekey')
        for p in iter_repo_files({'.sh', '.yaml', '.yml'}):
            if 'tests/' in p.relative_to(ROOT).as_posix():
                continue
            body = p.read_text(encoding='utf-8', errors='replace')
            self.assertIsNone(pattern.search(body), msg=f'chmod 700 /tmp/kubekey found in {p.relative_to(ROOT)}')

    def test_internal_curl_calls_in_kk_roles_bypass_proxy(self):
        roles_dir = ROOT / 'kk-project' / 'roles'
        for p in roles_dir.rglob('*'):
            if not p.is_file() or p.suffix not in {'.yaml', '.yml', '.sh'}:
                continue
            body = p.read_text(encoding='utf-8', errors='replace')
            for lineno, line in enumerate(body.splitlines(), 1):
                stripped = line.lstrip()
                if stripped.startswith('#'):
                    continue
                if re.search(r'\bcurl\s+', stripped):
                    # Allow external downloads (if any) that explicitly mention http:// or https:// external URLs?
                    # In this offline kk-project, all role curls target localhost/Harbor/API server/registry.
                    if any(tok in stripped for tok in ('localhost', 'harbor', 'API_SERVER', 'registry_host', 'curl_cmd=')):
                        self.assertIn(
                            '--noproxy',
                            stripped,
                            msg=f'curl missing --noproxy in {p.relative_to(ROOT)}:{lineno}: {stripped}',
                        )

    def test_native_reset_delegation_and_upstream_uninstall_fixes(self):
        reset_sh = (ROOT / 'reset.sh').read_text(encoding='utf-8')
        rise_reset = (ROOT / 'kk-project' / 'playbooks' / 'rise_reset.yaml').read_text(encoding='utf-8')
        del_cluster = (ROOT / 'kk-project' / 'playbooks' / 'delete_cluster.yaml').read_text(encoding='utf-8')
        del_registry = (ROOT / 'kk-project' / 'playbooks' / 'delete_registry.yaml').read_text(encoding='utf-8')
        reg_meta = (ROOT / 'kk-project' / 'roles' / 'uninstall' / 'image-registry' / 'meta' / 'main.yaml').read_text(encoding='utf-8')
        harbor_un = (ROOT / 'kk-project' / 'roles' / 'uninstall' / 'image-registry' / 'harbor' / 'tasks' / 'main.yaml').read_text(encoding='utf-8')
        cri_meta = (ROOT / 'kk-project' / 'roles' / 'uninstall' / 'cri' / 'meta' / 'main.yaml').read_text(encoding='utf-8')

        # reset.sh delegates uninstall to native playbooks and supports --all archiving
        self.assertIn('playbooks/delete_cluster.yaml', reset_sh)
        self.assertIn('playbooks/delete_registry.yaml', reset_sh)
        self.assertIn('RESET-ALL:$CLUSTER_NAME', reset_sh)
        self.assertIn('${STATE_DIR}.reset-all-${reset_id}', reset_sh)

        # rise_reset.yaml is slimmed to hooks only (does not duplicate uninstall/kubernetes or etcd/scaling_down)
        self.assertNotIn('uninstall/kubernetes', rise_reset)
        self.assertNotIn('etcd/scaling_down', rise_reset)
        self.assertIn('cleanup_all', rise_reset)
        self.assertIn('verify_all', rise_reset)

        # Upstream uninstall fixes
        self.assertIn('.groups.image_registry | len | gt 1', reg_meta)
        self.assertNotIn('.groups.image_registry | len | lt 1', reg_meta)
        self.assertIn('if [ -L "$DATA_DIR" ]; then', harbor_un)
        self.assertIn('uninstall/cri', del_cluster.split('uninstall/image-registry', 1)[1])
        self.assertIn('uninstall/cri', del_registry)
        self.assertIn('.delete.image_registry', cri_meta)

    def test_runtime_permission_normalizer_restores_exec_bits_safely(self):
        tmp = Path(tempfile.mkdtemp(prefix='rise-perm-test-'))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / 'lib').mkdir()
        (tmp / 'assets' / 'tools' / 'amd64').mkdir(parents=True)
        sh_file = tmp / 'lib' / 'sample.sh'
        sh_file.write_text('#!/usr/bin/env bash\necho ok\n', encoding='utf-8')
        sh_file.chmod(0o644)
        bin_file = tmp / 'assets' / 'tools' / 'amd64' / 'kk'
        bin_file.write_bytes(b'#!/bin/sh\necho fake-kk\n')
        bin_file.chmod(0o644)
        sha_file = tmp / 'assets' / 'tools' / 'amd64' / 'SHA256SUMS'
        sha_file.write_text('abc  kk\n', encoding='utf-8')
        sha_file.chmod(0o644)
        env_file = tmp / 'cluster-vars.env'
        env_file.write_text('CLUSTER_NAME=demo\n', encoding='utf-8')
        env_file.chmod(0o600)

        script = (
            f'set -euo pipefail\n'
            f'. "{ROOT}/lib/common.sh"\n'
            f'unset _RISE_PERMS_NORMALIZED\n'
            f'ROOT="{tmp}"\n'
            f'RISE_ASSETS_DIR="{tmp}/assets"\n'
            f'normalize_delivery_permissions\n'
        )
        res = subprocess.run([BASH_BIN, '-c', script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertTrue(stat.S_IMODE(sh_file.stat().st_mode) & stat.S_IXUSR)
        self.assertTrue(stat.S_IMODE(bin_file.stat().st_mode) & stat.S_IXUSR)
        self.assertFalse(stat.S_IMODE(sha_file.stat().st_mode) & stat.S_IXUSR)
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

    def test_cli_and_web_subcommand_parity_and_packaging_excludes(self):
        deploy_sh = (ROOT / 'deploy.sh').read_text(encoding='utf-8')
        exec_py = (ROOT / 'web' / 'execution.py').read_text(encoding='utf-8')
        pack_sh = (ROOT / 'tools' / 'pack-release.sh').read_text(encoding='utf-8')

        # Top-level subcommands dispatched in deploy.sh must either be explicitly CLI-only
        # or have a corresponding ExecutionService handler in web/execution.py.
        subcmds = set(re.findall(r'^if \[ "\$\{1:-\}" = ([a-z0-9-]+) \]; then', deploy_sh, re.MULTILINE))
        cli_only_allowlist = {'cli', 'web', 'preflight'}
        web_handler_map = {
            'artifact-sha256': 'def artifact_sha256(',
            'reset': 'def reset_cluster(',
            'redeploy': 'def redeploy_cluster(',
            'add-workers': 'def expand_workers(',
        }
        for cmd in sorted(subcmds - cli_only_allowlist):
            self.assertIn(
                cmd,
                web_handler_map,
                msg=f'deploy.sh subcommand {cmd!r} is missing from Web parity map (add Web support or document in cli_only_allowlist)',
            )
            self.assertIn(web_handler_map[cmd], exec_py, msg=f'web/execution.py missing {web_handler_map[cmd]} for {cmd}')

        # Release packages should include AGENTS.md so downstream maintainers keep engineering guardrails
        self.assertNotIn('--exclude="${BASE_NAME}/AGENTS.md"', pack_sh)
        self.assertTrue((ROOT / 'AGENTS.md').is_file())

    def test_runtime_python_compatible_with_python37(self):
        """Guard lib/*.py and web/*.py against Python 3.8+ syntax/API regressions (e.g. Kylin V10 SP3 Python 3.7)."""
        py38_apis = (
            (re.compile(r'\bshlex\.join\s*\('), 'shlex.join (Python 3.8+)'),
            (re.compile(r'\.removeprefix\s*\('), 'str.removeprefix (Python 3.9+)'),
            (re.compile(r'\.removesuffix\s*\('), 'str.removesuffix (Python 3.9+)'),
            (re.compile(r'\bdirs_exist_ok\s*='), 'shutil.copytree dirs_exist_ok (Python 3.8+)'),
        )
        builtin_generics = {'list', 'dict', 'tuple', 'set', 'frozenset', 'type'}
        checked = 0
        for subdir in ('lib', 'web'):
            for py in sorted((ROOT / subdir).glob('*.py')):
                body = py.read_text(encoding='utf-8')
                rel = py.relative_to(ROOT).as_posix()
                tree = ast.parse(body, filename=rel)
                checked += 1
                has_future_annotations = any(
                    isinstance(node, ast.ImportFrom)
                    and node.module == '__future__'
                    and any(alias.name == 'annotations' for alias in node.names)
                    for node in tree.body
                )
                for node in ast.walk(tree):
                    self.assertFalse(
                        isinstance(node, ast.NamedExpr),
                        msg=f'{rel}:{getattr(node, "lineno", 0)} uses walrus operator (:=), incompatible with Python 3.7',
                    )
                    if not has_future_annotations and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.AnnAssign)):
                        ann_nodes = []
                        if isinstance(node, ast.AnnAssign):
                            ann_nodes.append(node.annotation)
                        else:
                            if node.returns:
                                ann_nodes.append(node.returns)
                            for arg in (*node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg):
                                if arg and arg.annotation:
                                    ann_nodes.append(arg.annotation)
                        for ann in ann_nodes:
                            for sub in ast.walk(ann):
                                if isinstance(sub, ast.Subscript) and isinstance(sub.value, ast.Name) and sub.value.id in builtin_generics:
                                    self.fail(f'{rel}:{sub.lineno} uses PEP 585 {sub.value.id}[...] without from __future__ import annotations')
                                if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                                    self.fail(f'{rel}:{sub.lineno} uses PEP 604 X | Y annotation without from __future__ import annotations')
                for pattern, label in py38_apis:
                    self.assertIsNone(pattern.search(body), msg=f'{rel} uses {label} without Python 3.7 fallback')
                if 'os.memfd_create' in body:
                    self.assertIn(
                        "hasattr(os, 'memfd_create')",
                        body.replace('"', "'"),
                        msg=f'{rel} uses os.memfd_create without Python 3.7 hasattr fallback',
                    )
        self.assertGreaterEqual(checked, 10)


if __name__ == '__main__':
    unittest.main()
