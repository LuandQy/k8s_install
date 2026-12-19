"""Documentation consistency and anti-drift tests for single-README delivery layout."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
LINK_RE = re.compile(r'\[[^\]]+\]\(([^)]+)\)')
FORBIDDEN_PATTERNS = (
    re.compile(r'--wizard\b'),
    re.compile(r'\blib/(?:menu|wizard|wizard-edit|wizard-nodes|wizard-workers|storage-ui)\.sh\b'),
    re.compile(r'\blib/reset-playbook\.yaml\b'),
    re.compile(r'\bnode_scripts/(?:hosts|storage|kernel|nerdctl|deps|ntp|nfs-server|nfs-client|registry-ca|reset-support|reset-network|mkdir-state)\.sh\b'),
    re.compile(r'\bdocs/[a-zA-Z0-9._-]+\.(?:md|json)\b'),
    re.compile(r'\binventory\.yaml\.example\b'),
    re.compile(r'[—–]'),
    re.compile(r' -- '),
)


class DocsConsistencyTests(unittest.TestCase):
    def test_single_readme_and_no_legacy_docs_dir(self):
        self.assertTrue((ROOT / 'README.md').is_file())
        self.assertFalse((ROOT / 'docs').exists(), 'fragmented docs/ directory should stay removed')

    def test_all_relative_markdown_links_in_readme_resolve(self):
        readme = ROOT / 'README.md'
        text = readme.read_text(encoding='utf-8')
        for target in LINK_RE.findall(text):
            if target.startswith(('http://', 'https://', '#')):
                continue
            rel = target.split('#', 1)[0]
            if not rel:
                continue
            resolved = (readme.parent / rel).resolve()
            self.assertTrue(resolved.exists(), msg=f'broken link in README.md: {target}')

    def test_no_stale_references_or_disallowed_dashes(self):
        text = (ROOT / 'README.md').read_text(encoding='utf-8')
        for pattern in FORBIDDEN_PATTERNS:
            self.assertIsNone(
                pattern.search(text),
                msg=f'forbidden pattern {pattern.pattern!r} found in README.md',
            )

    def test_core_contracts_documented_in_readme(self):
        text = (ROOT / 'README.md').read_text(encoding='utf-8')
        required_tokens = (
            'rise_prepare.yaml', 'rise_deps.yaml', 'rise_services.yaml',
            'rise_registry_ca.yaml', 'rise_pki.yaml', 'rise_verify.yaml', 'rise_reset.yaml',
            'lib/kk-ops.sh', 'lib/os-deps.py', 'lib/ssh-pass.py',
            '--allow-format', '--confirm-cluster', '--confirm-reset', '--confirm-redeploy',
            'DEPS_MODE', 'bundle', 'DEPS_DIR',
            'assets/artifact/kubekey', 'lib/assets_path.py', 'lib/artifact-store.py', 'tools/artifact-refresh.sh', 'tools/pack-release.sh',
            'PRE_DEPLOY_EXTENSIONS', 'lib/extensions.sh', '--from-step', 'provision',
            'env_check.sh', 'deploy-native.sh',
            '/api/execution/probe-nodes', '/api/execution/reset-cluster', '/api/execution/redeploy-cluster',
            'ha-harbor', 'RISE_ASSETS_DIR',
            'kk-project/roles/rise/deps/files/deps.sh',
            'kk-project/roles/rise/storage/files/storage.sh',
        )
        for token in required_tokens:
            self.assertIn(token, text, msg=f'README.md missing documented token: {token}')
