"""Static UI contract checks for the three-step wizard without a browser."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / 'web' / 'static' / 'index.html').read_text(encoding='utf-8')
APP = (ROOT / 'web' / 'static' / 'app.js').read_text(encoding='utf-8')
CSS = (ROOT / 'web' / 'static' / 'style.css').read_text(encoding='utf-8')
LOGIC = (ROOT / 'web' / 'static' / 'workbench-logic.js').read_text(encoding='utf-8')


class WorkbenchUIContractTests(unittest.TestCase):
    def test_three_step_navigation_and_help_dialog(self):
        for label in ('填写配置', '校验与计划', '执行与台账'):
            self.assertIn(label, HTML)
        self.assertIn('data-step-target="1"', HTML)
        self.assertIn('data-step-target="2"', HTML)
        self.assertIn('data-step-target="3"', HTML)
        self.assertIn('id="help-dialog"', HTML)
        self.assertIn('id="open-help"', HTML)
        self.assertIn('.wizard-shell', CSS)

    def test_matrix_preview_and_stage_controls(self):
        self.assertIn('node-matrix', APP)
        self.assertIn('data-node-primary-field', APP)
        self.assertIn('storageLinks', APP)
        self.assertIn('derived-links', CSS)
        self.assertIn('id="view-env"', HTML)
        self.assertIn('id="env-preview"', HTML)
        self.assertIn('setConfigView', APP)
        self.assertIn('id="stage-prepare"', HTML)
        self.assertIn('id="stage-harbor"', HTML)
        self.assertIn('id="stage-k8s"', HTML)
        self.assertIn('id="stop-current-job"', HTML)
        self.assertIn('id="stage-progress"', HTML)
        self.assertIn('renderStageProgress', APP)
        self.assertIn('repeat(3', CSS)

    def test_global_section_and_inline_harbor_credentials(self):
        self.assertIn('全局配置与集群参数', HTML)
        self.assertIn('id="basic-settings"', HTML)
        self.assertNotIn('credentials-fields', HTML)
        self.assertNotIn('credentials-fields', APP)
        self.assertIn('harbor-password-header', APP)
        self.assertIn('harborPasswordControl', APP)
        self.assertIn('matrix-harbor-password', APP)
        self.assertIn('node-expand', APP)
        self.assertIn('节点矩阵', HTML)

    def test_master_harbor_and_ssh_boundaries(self):
        self.assertIn('id="master-count-status"', HTML)
        self.assertIn('id="master-count-error"', HTML)
        self.assertIn('id="harbor-count-error"', HTML)
        self.assertIn('id="master-count-status"', HTML)
        self.assertIn('ENDPOINT_ADDRESS', APP)
        self.assertIn('setting-SSH_AUTO_KEY', APP)
        self.assertIn('自动在控制端生成默认 SSH 密钥对', APP)
        self.assertIn('masterValid', APP)
        self.assertIn('harborRoleValid', APP)
        self.assertIn('APISERVER_VIP', APP)
        self.assertIn('masterValid', APP)
        self.assertIn('normalizeHarborRoles', APP)
        self.assertIn('harborRoleValid', APP)
        self.assertIn('setting-SSH_AUTO_KEY', APP)
        self.assertIn('自动在控制端生成默认 SSH 密钥对', APP)
        self.assertIn('SSH_AUTH_MODE', APP)
        self.assertIn('SSH_KEY', APP)

    def test_presets_and_direct_install(self):
        self.assertIn('id="preset-single"', HTML)
        self.assertIn('id="preset-ha"', HTML)
        self.assertIn('id="start-deploy-direct"', HTML)
        self.assertIn('applyPreset', APP)
        self.assertIn('startDeployDirect', APP)
        self.assertIn('/api/jobs', APP)
        self.assertIn('downloadLedger', APP)

    def test_inline_node_password_clone_and_dynamic_rules(self):
        self.assertIn('node-credential', APP)
        self.assertIn('克隆行', APP)
        self.assertIn('node-clone', CSS)
        self.assertIn('data-show-when', APP)
        self.assertIn('setHidden', APP)
        self.assertIn('pruneConfig', APP)
        self.assertIn('ruleVisible', LOGIC)
        self.assertIn('nextNodeName', LOGIC)
        self.assertIn('nextIPv4', LOGIC)

    def test_manual_sha_control_is_removed_and_automatic_note_exists(self):
        self.assertNotIn('compute-artifact-sha', HTML)
        self.assertNotIn('computeArtifactSha', APP)
        self.assertIn('ARTIFACT_SHA256', APP)
        self.assertIn('离线归档 SHA256', HTML)
        self.assertNotIn('artifact-auto-note', HTML)
        self.assertIn('artifact_digest', APP + (ROOT / 'web' / 'server.py').read_text(encoding='utf-8'))

    def test_draft_ui_and_token_are_removed_and_env_io_is_present(self):
        for token in ('draft-name', 'draft-list', 'save-draft', 'refresh-drafts',
                      'X-Web-Token', 'TOKEN_KEY', '#token=', 'history.replaceState',
                      '缺少访问令牌', 'web-executor', '--executor-socket', '--data-dir'):
            self.assertNotIn(token, HTML)
            self.assertNotIn(token, APP)
        self.assertIn('function randomUuid', APP)
        self.assertIn('crypto.getRandomValues', APP)
        self.assertNotIn('crypto.randomUUID()', APP.replace('crypto.randomUUID', '', 2))
        self.assertIn('id="export-env"', HTML)
        self.assertIn('id="import-env"', HTML)
        self.assertIn('/api/export', APP)
        self.assertIn('/api/import', APP)
        self.assertIn('beforeunload', APP)

    def test_node_probe_bootstrap_passwords_and_recovery_ui_exist(self):
        self.assertIn('id="probe-nodes"', HTML)
        self.assertIn('id="probe-results"', HTML)
        self.assertIn('id="managed-clusters-panel"', HTML)
        self.assertIn('id="refresh-clusters"', HTML)
        self.assertIn('id="submit-expand-workers"', HTML)
        self.assertIn('/api/execution/probe-nodes', APP)
        self.assertIn('/api/execution/clusters', APP)
        self.assertIn('/api/execution/expand-workers', APP)
        self.assertIn('probeNodes', APP)
        self.assertIn('refreshClusters', APP)
        self.assertIn('submitExpandWorkers', APP)
        self.assertIn('id="execution-debug"', HTML)
        self.assertIn('id="view-ledger-html"', HTML)
        self.assertIn('id="clear-recovery"', HTML)
        self.assertIn('id="resume-job"', HTML)
        self.assertIn('id="resume-use-current-config"', HTML)
        self.assertIn('id="clear-claim"', HTML)
        self.assertIn('clearClaim', APP)
        self.assertIn('/api/ledger/html', APP)
        self.assertIn('/api/execution/clear-recovery', APP)
        self.assertIn('/api/execution/clear-claim', APP)
        self.assertIn("'/resume'", APP)
        self.assertIn('force_resume', APP)
        self.assertIn("authMode() === 'bootstrap'", APP)
        self.assertIn('新机免密分发可填，已免密留空', APP)
        self.assertIn('新机免密分发可填，已免密留空', HTML)
        self.assertIn('Harbor@123456', HTML)
        self.assertIn('0.0.0.0:8765', HTML)
        self.assertIn('任意绝对路径', HTML)

    def test_destructive_confirm_dialog_reset_redeploy_and_format_ui(self):
        self.assertIn('id="step1-precheck-stage"', HTML)
        self.assertIn('id="step1-kubekey-stage"', HTML)
        self.assertNotIn('id="data-strategy-diagram"', HTML)
        self.assertNotIn('查看落盘示意图', APP)
        self.assertIn('id="preset-custom"', HTML)
        self.assertIn('detectScenarioPreset', APP)
        self.assertIn('detectScenarioPreset', LOGIC)
        self.assertIn('自动填入离线资产目录', HTML)
        self.assertNotIn('使用随包离线目录', HTML)
        self.assertNotIn('使用包内离线归档', HTML)
        self.assertIn('help-tip-options', APP)
        self.assertIn('help-tip-options', CSS)
        self.assertIn('id="job-troubleshoot-box"', HTML)
        self.assertIn('renderTroubleshootingGuide', APP)
        self.assertIn('buildTroubleshootingGuide', LOGIC)
        self.assertIn('id="extensions-panel"', HTML)
        self.assertIn('id="resume-from-step"', HTML)
        self.assertIn('extensionsPanel', APP)
        self.assertIn('expandedNodes', APP)
        self.assertIn('id="destructive-confirm-dialog"', HTML)
        self.assertIn('id="destructive-reset-all-box"', HTML)
        self.assertIn('id="reset-all-checkbox"', HTML)
        self.assertIn('id="destructive-confirm-input"', HTML)
        self.assertIn('id="destructive-confirm-submit"', HTML)
        self.assertIn('id="expand-node-device"', HTML)
        self.assertIn('value="provision"', HTML)
        self.assertIn('value="existing"', HTML)
        self.assertIn('value="native"', HTML)
        for token in ('openDestructiveDialog', 'triggerResetCluster', 'triggerRedeployCluster',
                      'reset_all', '彻底清理 Harbor (reset --all)',
                      '/api/execution/reset-cluster', '/api/execution/redeploy-cluster',
                      '/api/execution/cleanup-node-conflicts', 'triggerCleanupIdleRuntime',
                      'native_path_note', 'baseline-chips', 'applyRecommendedStorage',
                      'probeExpandWorker', 'storage_confirmation', 'confirm_cluster', 'disk-suggestions'):
            self.assertIn(token, APP)
        self.assertIn('id="probe-expand-worker"', HTML)
        self.assertIn('id="expand-node-native-note"', HTML)

    def test_external_registry_ui_contract(self):
        self.assertIn('external-registry', APP)
        self.assertIn('EXTERNAL_REGISTRY_URL', APP)
        self.assertIn('REGISTRY_USERNAME', APP)
        self.assertIn('REGISTRY_SKIP_TLS_VERIFY', APP)
        self.assertIn('externalRegistryPanel', APP)
        self.assertIn('renderExternalRegistryPreview', APP)
        self.assertIn('传输后镜像路径示例', APP)
        self.assertIn('setting-EXT_REGISTRY_PASSWORD', APP)
        self.assertIn('parseExternalRegistryUrl', LOGIC)
        self.assertIn('buildExternalRegistryPreview', LOGIC)
        self.assertIn('.ext-registry-panel', CSS)
        self.assertIn('.ext-registry-core-grid', CSS)
        self.assertIn('id="expand-harbor-pw-label"', HTML)
        self.assertIn('id="redeploy-harbor-pw-label"', HTML)

    def test_vercel_geist_theme_guard(self):
        for token in (
            '--ink: #171717;',
            '--canvas: #fafafa;',
            '--paper: #ffffff;',
            '--blue: #0070f3;',
            '--shadow-border: 0 0 0 1px rgba(0, 0, 0, 0.08);',
            '--console-bg: #0a0a0a;',
            '--font-sans: "Geist"',
            '--font-mono: "Geist Mono"',
        ):
            self.assertIn(token, CSS)
        self.assertNotIn('font-weight: 700', CSS)
        self.assertNotIn('style="', HTML)
        self.assertNotIn('style="', APP)


if __name__ == '__main__':
    unittest.main()
