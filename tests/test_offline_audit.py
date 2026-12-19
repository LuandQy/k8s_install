"""Offline audit version/architecture discovery tests (pure helpers)."""
import importlib.util
import tempfile
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('offline_audit', ROOT / 'lib' / 'offline-audit.py')
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


class OfflineAuditTests(unittest.TestCase):
    def test_arch_normalization(self):
        self.assertEqual(audit.normalize_arch('x86_64'), 'amd64')
        self.assertEqual(audit.normalize_arch('aarch64'), 'arm64')
        with self.assertRaises(ValueError):
            audit.normalize_arch('mips')

    def test_detect_host_os_key_matches_supported_ubuntu_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            os_rel = Path(tmp) / 'os-release'
            os_rel.write_text('ID=ubuntu\nVERSION_ID="22.04"\nVERSION="22.04.5 LTS"\n', encoding='utf-8')
            self.assertEqual(audit.detect_host_os_key(ROOT, str(os_rel)), 'ubuntu2204')
            os_rel.write_text('ID=ubuntu\nVERSION_ID="24.04"\nVERSION="24.04 LTS"\n', encoding='utf-8')
            self.assertEqual(audit.detect_host_os_key(ROOT, str(os_rel)), 'ubuntu2404')

    def test_iso_helpers_removed_and_deps_mode_rejects_iso(self):
        self.assertFalse(hasattr(audit, 'iso_members'))
        import sys
        sys.path.insert(0, str(ROOT / 'web'))
        import config_model
        cfg = config_model.default_config()
        cfg['settings']['DEPS_MODE'] = 'iso'
        with self.assertRaises(config_model.ModelError):
            config_model.normalize_config(cfg)

    def test_kubernetes_versions_reads_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'configs').mkdir()
            (root / 'configs' / 'v1.40.1.yaml').write_text(
                'spec:\n  kubernetes:\n    kube_version: v1.40.1\n', encoding='utf-8')
            self.assertEqual(audit.kubernetes_versions(root), ['v1.40.1'])

    def test_apt_simulate_uses_target_arch_for_arm64(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'out'
            out.mkdir()
            instance = audit.Audit(ROOT, out, 'v1.31.4', arch='arm64')
            (instance.cache / 'host-dpkg-status').write_text('', encoding='utf-8')
            orig_run = audit.run
            try:
                def fake_run(args, logfile, env=None, timeout=90, stdout=None):
                    Path(logfile).write_text('', encoding='utf-8')
                    return 0
                audit.run = fake_run
                result = instance.apt_simulate('node-base', [out], ['socat'])
            finally:
                audit.run = orig_run
            self.assertEqual(result['status'], 'passed')
            apt_conf = (out / 'apt-node-base' / 'apt.conf').read_text(encoding='utf-8')
            self.assertIn('APT::Architecture "arm64";', apt_conf)
            self.assertIn('APT::Architectures { "arm64"; };', apt_conf)
            self.assertNotIn('APT::Architecture "amd64";', apt_conf)


if __name__ == '__main__':
    unittest.main()
