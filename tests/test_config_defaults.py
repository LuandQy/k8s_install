"""Single-source defaults and dynamic version contract tests."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'web'))
import config_model  # noqa: E402


class ConfigDefaultsTests(unittest.TestCase):
    def test_schema_versions_are_discovered_not_hardcoded(self):
        spec = config_model.schema()
        version = next(field for field in spec['settings'] if field['key'] == 'KUBE_VERSION')
        discovered = config_model.discover_kubernetes_versions()
        self.assertEqual(version['enum'], discovered)
        self.assertEqual(version['default'], discovered[0])
        self.assertEqual(version['version_source'], 'configs/v*.yaml')
        raw = json.loads((ROOT / 'web' / 'schema.json').read_text(encoding='utf-8'))
        raw_version = next(field for field in raw['settings'] if field['key'] == 'KUBE_VERSION')
        self.assertEqual(raw_version['enum'], [])
        self.assertEqual(raw_version['default'], '')

    def test_default_topology_is_ha_and_self_hosted_services(self):
        config = config_model.default_config()
        settings, nodes = config['settings'], config['nodes']
        self.assertEqual(settings['ENDPOINT_TYPE'], 'kube-vip')
        self.assertEqual(settings['CLUSTER_VERIFY_MODE'], 'cross-node')
        self.assertEqual(settings['NTP_MODE'], 'node')
        self.assertEqual(settings['NTP_ALLOW_LOCAL'], True)
        self.assertEqual(settings['NFS_MODE'], 'new')
        self.assertEqual(settings['LOCAL_STORAGE'], True)
        self.assertEqual(settings['REGISTRY_MODE'], 'harbor')
        self.assertEqual(settings['DEPS_MODE'], 'bundle')
        self.assertNotIn('BOOTSTRAP_ARCHIVE', settings)
        spec = config_model.schema()
        deps_mode = next(field for field in spec['settings'] if field['key'] == 'DEPS_MODE')
        self.assertNotIn('bootstrap', deps_mode['enum'])
        legacy_env = config_model.export_env(config) + "\nBOOTSTRAP_ARCHIVE=''\n"
        imported_legacy = config_model.import_env(legacy_env)
        self.assertNotIn('BOOTSTRAP_ARCHIVE', imported_legacy['settings'])
        self.assertEqual(len(nodes), 3)
        self.assertEqual(sum('control_plane' in node['roles'] for node in nodes), 3)
        self.assertEqual(sum('registry' in node['roles'] for node in nodes), 1)

    def test_cli_template_uses_same_defaults(self):
        sample = (ROOT / 'cluster-vars.env.example').read_text(encoding='utf-8')
        self.assertIn('NTP_MODE=node', sample)
        self.assertIn('NFS_MODE=new', sample)
        self.assertIn('LOCAL_STORAGE=true', sample)
        self.assertTrue((ROOT / 'lib' / 'status.sh').is_file())
        common = (ROOT / 'lib' / 'common.sh').read_text(encoding='utf-8')
        self.assertIn('kubernetes-versions.py', common)
        deploy = (ROOT / 'deploy.sh').read_text(encoding='utf-8')
        self.assertIn('--step', deploy)
        self.assertIn('cli', deploy)
        for path in ('lib/config.sh', 'lib/status.sh', 'web/server.py', 'web/schema.json'):
            text = (ROOT / path).read_text(encoding='utf-8')
            self.assertNotIn('v1.36.4', text, path)

    def test_endpoint_address_not_defaulted_for_local_or_haproxy(self):
        config_sh = (ROOT / 'lib' / 'config.sh').read_text(encoding='utf-8')
        self.assertIn('if [ "$ENDPOINT_TYPE" = kube-vip ] || [ "$ENDPOINT_TYPE" = external ]; then', config_sh)
        for endpoint_type, expected in (('local', ''), ('haproxy', ''), ('kube-vip', '192.0.2.100'), ('external', '192.0.2.100')):
            script = f'''
set -euo pipefail
ROOT="{ROOT}"
schema_default() {{ python3 "$ROOT/lib/schema-defaults.py" --root "$ROOT" --get "$1"; }}
ENDPOINT_TYPE="{endpoint_type}"
ENDPOINT_ADDRESS=""
: "${{ENDPOINT_TYPE:=$(schema_default ENDPOINT_TYPE)}}"
if [ "$ENDPOINT_TYPE" = kube-vip ] || [ "$ENDPOINT_TYPE" = external ]; then
    : "${{ENDPOINT_ADDRESS:=$(schema_default ENDPOINT_ADDRESS)}}"
else
    : "${{ENDPOINT_ADDRESS:=}}"
fi
printf '%s\\n' "$ENDPOINT_ADDRESS"
'''
            res = subprocess.run(['/bin/bash', '-c', script], capture_output=True, text=True, check=True)
            self.assertEqual(res.stdout.strip(), expected, f'unexpected ENDPOINT_ADDRESS for {endpoint_type}')

    def test_harbor_sh_resolves_bundled_jq_and_reports_missing_command(self):
        harbor_sh_src = (ROOT / 'lib' / 'harbor.sh').read_text(encoding='utf-8')
        self.assertIn('HARBOR_ROOT/tools/amd64', harbor_sh_src)
        self.assertIn('缺少命令:', harbor_sh_src)
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            (tpath / 'lib').mkdir()
            (tpath / 'lib' / 'harbor.sh').write_text(harbor_sh_src, encoding='utf-8')
            fake_bin = tpath / 'bin'
            fake_bin.mkdir()
            # Stub uname=Linux x86_64 and curl so behavior is deterministic without host jq
            uname = fake_bin / 'uname'
            uname.write_text('#!/bin/sh\nif [ "${1:-}" = "-s" ]; then echo Linux; else echo x86_64; fi\n', encoding='utf-8')
            uname.chmod(0o755)
            curl = fake_bin / 'curl'
            curl.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            curl.chmod(0o755)
            settings = tpath / 'settings.json'
            settings.write_text('{}\n', encoding='utf-8')
            clean_env = {'PATH': f'{fake_bin}:/usr/bin:/bin'}

            # Without bundled jq (and assuming host has no jq in /usr/bin:/bin or test via restricted PATH):
            # isolate PATH to fake_bin + symlinked system essentials only
            for tool in ('bash', 'dirname', 'basename', 'mkdir', 'rm', 'mktemp', 'cat', 'printf', 'cut', 'sort', 'grep', 'sleep'):
                for search in ('/bin', '/usr/bin'):
                    cand = Path(search) / tool
                    if cand.exists() and not (fake_bin / tool).exists():
                        (fake_bin / tool).symlink_to(cand)
                        break
            strict_env = {'PATH': str(fake_bin)}

            missing_res = subprocess.run(
                ['/bin/bash', str(tpath / 'lib' / 'harbor.sh'), str(settings), '--health'],
                env=strict_env, capture_output=True, text=True,
            )
            self.assertNotEqual(missing_res.returncode, 0)
            self.assertIn('缺少命令: jq', missing_res.stderr)

            # With bundled tools/amd64/jq present, harbor.sh adds it to PATH and executes jq
            tools_dir = tpath / 'tools' / 'amd64'
            tools_dir.mkdir(parents=True)
            fake_jq = tools_dir / 'jq'
            fake_jq.write_text('#!/bin/sh\necho "FAKE_JQ_CALLED" >&2\nexit 42\n', encoding='utf-8')
            fake_jq.chmod(0o755)

            bundled_res = subprocess.run(
                ['/bin/bash', str(tpath / 'lib' / 'harbor.sh'), str(settings), '--health'],
                env=strict_env, capture_output=True, text=True,
            )
            self.assertEqual(bundled_res.returncode, 1)
            self.assertIn('FAKE_JQ_CALLED', bundled_res.stderr)
            self.assertIn('Harbor targets 为空或无效', bundled_res.stderr)

    def test_harbor_password_defaults_to_configured_value_and_allows_custom(self):
        render_sh = (ROOT / 'lib' / 'render.sh').read_text(encoding='utf-8')
        start = render_sh.index('validate_password() {')
        end = render_sh.index('\n}', start) + 2
        fn_body = render_sh[start:end]

        default_script = f'''
set -euo pipefail
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
DEFAULT_HARBOR_PASSWORD='Harbor@123456'
HARBOR_PASSWORD=''
{fn_body}
validate_password
printf '%s\\n' "$HARBOR_PASSWORD"
'''
        res_default = subprocess.run(['/bin/bash', '-c', default_script], capture_output=True, text=True, check=True)
        self.assertEqual(res_default.stdout.strip(), 'Harbor@123456')

        custom_script = f'''
set -euo pipefail
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
DEFAULT_HARBOR_PASSWORD='Harbor@123456'
HARBOR_PASSWORD='CustomPass@2026'
{fn_body}
validate_password
printf '%s\\n' "$HARBOR_PASSWORD"
'''
        res_custom = subprocess.run(['/bin/bash', '-c', custom_script], capture_output=True, text=True, check=True)
        self.assertEqual(res_custom.stdout.strip(), 'CustomPass@2026')

        bad_script = f'''
set -euo pipefail
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
DEFAULT_HARBOR_PASSWORD='Harbor@123456'
HARBOR_PASSWORD='short'
{fn_body}
validate_password
'''
        res_bad = subprocess.run(['/bin/bash', '-c', bad_script], capture_output=True, text=True)
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn('HARBOR_PASSWORD 需12-128位', res_bad.stderr)

    def test_cli_non_interactive_convergence_and_explicit_gates(self):
        for obsolete in ('lib/wizard.sh', 'lib/wizard-edit.sh', 'lib/wizard-nodes.sh',
                         'lib/wizard-workers.sh', 'lib/menu.sh', 'lib/storage-ui.sh'):
            self.assertFalse((ROOT / obsolete).exists(), f'{obsolete} should be removed')
        deploy_sh = (ROOT / 'deploy.sh').read_text(encoding='utf-8')
        reset_sh = (ROOT / 'reset.sh').read_text(encoding='utf-8')
        redeploy_sh = (ROOT / 'redeploy.sh').read_text(encoding='utf-8')
        init_sh = (ROOT / 'init.sh').read_text(encoding='utf-8')
        self.assertIn('stage=help', deploy_sh)
        self.assertIn('--allow-format', deploy_sh)
        self.assertIn('--confirm-cluster', deploy_sh)
        self.assertIn('--confirm-reset', reset_sh)
        self.assertIn('--confirm-redeploy', redeploy_sh)
        self.assertIn('assert_format_authorized', init_sh)
        config_sh = (ROOT / 'lib' / 'config.sh').read_text(encoding='utf-8')
        self.assertIn('silent_preflight()', config_sh)
        self.assertIn('RISE_ALLOW_FORMAT', config_sh)
        bash_ver = subprocess.run(['/bin/bash', '-c', 'printf "%d" "${BASH_VERSINFO[0]}"'],
                                  capture_output=True, text=True, check=True)
        if int(bash_ver.stdout.strip()) >= 4:
            deploy_help = subprocess.run(['/bin/bash', str(ROOT / 'deploy.sh')], capture_output=True, text=True)
            self.assertEqual(deploy_help.returncode, 0, deploy_help.stderr)
            self.assertIn('--allow-format', deploy_help.stdout)
            reset_deny = subprocess.run(['/bin/bash', str(ROOT / 'reset.sh'), '-y'], capture_output=True, text=True)
            self.assertNotEqual(reset_deny.returncode, 0)
            self.assertIn('--confirm-reset', reset_deny.stderr)

    def test_single_node_cluster_verify_mode_converges_and_explanations_present(self):
        cfg = config_model.default_config()
        cfg['nodes'] = [dict(cfg['nodes'][0], roles=['control_plane', 'worker', 'etcd', 'registry'])]
        cfg['settings']['ENDPOINT_TYPE'] = 'local'
        cfg['settings']['ENDPOINT_ADDRESS'] = ''
        cfg['settings']['CLUSTER_VERIFY_MODE'] = 'cross-node'
        cfg['settings']['NTP_NODE'] = cfg['nodes'][0]['name']
        cfg['settings']['NFS_NODE'] = cfg['nodes'][0]['name']
        normalized = config_model.normalize_config(cfg)
        self.assertEqual(normalized['settings']['CLUSTER_VERIFY_MODE'], 'selected-node')

        spec = config_model.schema()
        cv_field = next(f for f in spec['settings'] if f['key'] == 'CLUSTER_VERIFY_MODE')
        self.assertIn('CoreDNS', cv_field['help'])
        self.assertIn('LocalPV PVC', cv_field['help'])
        self.assertIn('自动回收', cv_field['help'])

        app_js = (ROOT / 'web' / 'static' / 'app.js').read_text(encoding='utf-8')
        self.assertIn("base.settings.CLUSTER_VERIFY_MODE = 'selected-node';", app_js)
        logic_js = (ROOT / 'web' / 'static' / 'workbench-logic.js').read_text(encoding='utf-8')
        self.assertIn("if (k8sCount < 2) copy.settings.CLUSTER_VERIFY_MODE = 'selected-node';", logic_js)
        cv_sh = (ROOT / 'lib' / 'cluster-verify.sh').read_text(encoding='utf-8')
        self.assertIn('功能验收内容：', cv_sh)
        self.assertIn('集群功能验收逐项通过：', cv_sh)
        self.assertNotIn('cluster-verify 前置证据不完整；诊断镜像须已离线导入并通过该节点架构的 CRI 验收', cv_sh)

        bash_ver = subprocess.run(['/bin/bash', '-c', 'printf "%d" "${BASH_VERSINFO[0]}"'],
                                  capture_output=True, text=True, check=True)
        if int(bash_ver.stdout.strip()) >= 4:
            with tempfile.TemporaryDirectory() as tmp:
                env_path = Path(tmp) / 'single.env'
                orig = (ROOT / 'examples' / 'all-in-one-native.env').read_text(encoding='utf-8')
                updated = []
                for line in orig.splitlines():
                    if line.startswith('ARTIFACT_FILE='):
                        updated.append(f"ARTIFACT_FILE={ROOT / 'artifact' / 'kubekey'}")
                    elif line.startswith('CLUSTER_VERIFY_MODE='):
                        updated.append('CLUSTER_VERIFY_MODE=cross-node')
                    else:
                        updated.append(line)
                env_path.write_text('\n'.join(updated) + '\n', encoding='utf-8')
                cmd = (
                    f'set -euo pipefail; '
                    f'source "{ROOT / "lib/common.sh"}"; '
                    f'load_env "{env_path}"; '
                    f'printf "MODE=%s\\n" "$CLUSTER_VERIFY_MODE"'
                )
                res = subprocess.run(['/bin/bash', '-c', cmd], capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
                self.assertIn('MODE=selected-node', res.stdout)
                self.assertIn('已自动切换为单控制节点验收（selected-node）', res.stderr)

    def test_assets_directory_layout_external_override_and_pruned_sha256(self):
        if str(ROOT / 'lib') not in sys.path:
            sys.path.insert(0, str(ROOT / 'lib'))
        import assets_path
        import artifact_digest
        import server

        # Non-artifact SHA256 files must be removed; KubeKey artifact SHA256 manifests stay intact.
        detected_assets = assets_path.assets_dir(ROOT)
        for removed in ('SHA256SUMS', 'SOURCE_SHA256SUMS', 'lib/kk-binaries.sha256', 'tools/refresh-checksums.sh'):
            self.assertFalse((ROOT / removed).exists(), f'{removed} should be removed')
        self.assertFalse((detected_assets / 'deps' / 'sha256sums.txt').exists(), 'deps/sha256sums.txt should be removed')
        self.assertTrue((detected_assets / 'artifact' / 'SHA256SUMS').is_file())
        self.assertTrue((detected_assets / 'artifact' / 'kubekey' / 'SHA256SUMS').is_file())
        self.assertTrue((detected_assets / 'deps').is_dir())
        self.assertTrue((detected_assets / 'tools' / 'amd64' / 'kk').is_file())
        self.assertTrue((detected_assets / 'tools' / 'arm64' / 'kk').is_file())

        # Default resolver uses ./assets or sibling ../assets; RISE_ASSETS_DIR points cleanly to external assets.
        self.assertEqual(assets_path.artifact_dir(ROOT), detected_assets / 'artifact')
        self.assertEqual(assets_path.deps_dir(ROOT), detected_assets / 'deps')

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp).resolve()
            proj = tpath / 'app-only'
            ext_assets = tpath / 'shared-assets'
            proj.mkdir()
            (proj / 'deploy.sh').write_text('#!/usr/bin/env bash\n', encoding='utf-8')
            art_kk = ext_assets / 'artifact' / 'kubekey'
            art_kk.mkdir(parents=True)
            (art_kk / 'manifests.yaml').write_text('apiVersion: v1\n', encoding='utf-8')
            (art_kk / 'SHA256SUMS').write_text('deadbeef  ./manifests.yaml\n', encoding='utf-8')
            (ext_assets / 'artifact' / 'SHA256SUMS').write_text('a' * 64 + '  ./kubekey/SHA256SUMS\n', encoding='utf-8')

            # Sibling ../assets auto-discovery (no RISE_ASSETS_DIR, no ./assets)
            sibling_assets = tpath / 'assets'
            sib_kk = sibling_assets / 'artifact' / 'kubekey'
            sib_kk.mkdir(parents=True)
            (sib_kk / 'manifests.yaml').write_text('apiVersion: v1\n', encoding='utf-8')
            (sib_kk / 'SHA256SUMS').write_text('deadbeef  ./manifests.yaml\n', encoding='utf-8')
            (sibling_assets / 'artifact' / 'SHA256SUMS').write_text('b' * 64 + '  ./kubekey/SHA256SUMS\n', encoding='utf-8')
            (sibling_assets / 'deps').mkdir(parents=True)

            prev = os.environ.get('RISE_ASSETS_DIR')
            try:
                os.environ.pop('RISE_ASSETS_DIR', None)
                self.assertEqual(assets_path.assets_dir(proj), sibling_assets)
                self.assertEqual(assets_path.artifact_dir(proj), sibling_assets / 'artifact')
                self.assertEqual(assets_path.deps_dir(proj), sibling_assets / 'deps')
                self.assertTrue(assets_path.is_within_allowed_roots(proj, sib_kk))
                sugg_sib = server.artifact_suggestion(proj)
                self.assertEqual(sugg_sib['value'], str(sib_kk))
                self.assertEqual(artifact_digest.resolve(proj, str(sib_kk)), 'b' * 64)

                # Shell resolve_assets_dir also discovers sibling ../assets
                common_src = (ROOT / 'lib' / 'common.sh').read_text(encoding='utf-8')
                fn_start = common_src.index('resolve_assets_dir() {')
                fn_end = common_src.index('\n}', fn_start) + 2
                fn_body = common_src[fn_start:fn_end]
                sh_res = subprocess.run(
                    ['/bin/bash', '-c', f'set -euo pipefail; unset RISE_ASSETS_DIR; ROOT="{proj}"; {fn_body}; resolve_assets_dir'],
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(Path(sh_res.stdout.strip()).resolve(), sibling_assets.resolve())

                # Explicit RISE_ASSETS_DIR overrides sibling ../assets
                os.environ['RISE_ASSETS_DIR'] = str(ext_assets)
                sugg = server.artifact_suggestion(proj)
                self.assertEqual(sugg['value'], str(art_kk))
                self.assertEqual(artifact_digest.resolve(proj, str(art_kk)), 'a' * 64)
            finally:
                if prev is None:
                    os.environ.pop('RISE_ASSETS_DIR', None)
                else:
                    os.environ['RISE_ASSETS_DIR'] = prev

        # Verify pack-release.sh --mode app --name renames top-level directory and excludes assets/
        with tempfile.TemporaryDirectory() as pack_out:
            pack_res = subprocess.run(
                ['/bin/bash', str(ROOT / 'tools' / 'pack-release.sh'), '--mode', 'app',
                 '--name', 'delivery-v4.0.12', '--output', pack_out],
                capture_output=True, text=True, check=True,
            )
            tarball = Path(pack_out) / 'delivery-v4.0.12-app.tar.gz'
            self.assertTrue(tarball.is_file(), pack_res.stdout + pack_res.stderr)
            self.assertTrue((Path(pack_out) / 'SHA256SUMS').is_file())
            list_res = subprocess.run(['tar', '-tzf', str(tarball)], capture_output=True, text=True, check=True)
            entries = [line for line in list_res.stdout.splitlines() if line]
            self.assertTrue(any(e == 'delivery-v4.0.12/deploy.sh' for e in entries), entries[:20])
            self.assertFalse(any(e.startswith('delivery-v4.0.10/') for e in entries))
            self.assertFalse(any('/assets/' in e or e.endswith('/assets') for e in entries))

        dry = subprocess.run(
            ['/bin/bash', str(ROOT / 'tools' / 'pack-release.sh'), '--mode', 'app', '--dry-run'],
            capture_output=True, text=True, check=True,
        )
        self.assertIn('--exclude=delivery-v4.0.10/assets', dry.stdout)
        self.assertIn('--exclude=delivery-v4.0.10/runtime', dry.stdout)


if __name__ == '__main__':
    unittest.main()
