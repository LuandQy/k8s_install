const assert = require('assert');
const logic = require('../web/static/workbench-logic.js');

assert.strictEqual(logic.nextNodeName('k8s-node1', ['k8s-node1']), 'k8s-node2');
assert.strictEqual(logic.nextNodeName('k8s-node9', ['k8s-node9']), 'k8s-node10');
assert.strictEqual(logic.nextNodeName('k8s-node', ['k8s-node']), 'k8s-node2');
assert.strictEqual(logic.nextNodeName('node2', ['node2', 'node3']), 'node4');
assert.strictEqual(logic.nextIPv4('192.168.10.11'), '192.168.10.12');
assert.strictEqual(logic.nextIPv4('192.168.10.254'), '192.168.11.1');
assert.strictEqual(logic.nextIPv4('not-an-ip'), '');
assert.strictEqual(logic.ruleVisible({field: 'DEPS_MODE', in: ['bundle', 'preinstalled']}, {DEPS_MODE: 'bundle'}), true);
assert.strictEqual(logic.ruleVisible({field: 'DEPS_MODE', notIn: ['online']}, {DEPS_MODE: 'online'}), false);
assert.strictEqual(logic.ruleVisible({field: 'NTP_MODE', equals: 'node'}, {NTP_MODE: 'external'}), false);
assert.strictEqual(logic.ruleVisible({all: [{field: 'COMPONENTS', in: ['all']}, {field: 'REGISTRY_MODE', equals: 'ha-harbor'}]}, {COMPONENTS: 'all', REGISTRY_MODE: 'ha-harbor'}), true);
const links = logic.storageLinks('/data');
assert.strictEqual(links.filter((row) => row.name === 'containerd')[0].target, '/data/containerd');
assert.strictEqual(links.filter((row) => row.name === 'kubelet')[0].target, '/data/kubelet');
assert.strictEqual(links.filter((row) => row.name === 'etcd').length, 0);
assert.strictEqual(links.filter((row) => row.name === 'registry (Harbor)')[0].target, '/data/harbor');
assert.strictEqual(logic.storageLinks('/data/')[0].target, '/data/containerd');
assert.deepStrictEqual(logic.storageLinks('/data', 'native'), []);
assert.strictEqual(logic.storageLinks('/data', 'existing')[0].target, '/data/containerd');
assert.strictEqual(logic.storageLinks('/data', 'existing', {localStorage: true, localPath: '/data/local-pv', nfsMode: 'none'}).filter((row) => row.name === 'local-pv').length, 1);
const regLinks = logic.storageLinks('/data', 'existing', {roles: ['registry'], harborSourceDir: '/srv/harbor'});
assert.deepStrictEqual(regLinks.map((r) => r.name), ['containerd', 'docker', 'registry (Harbor)']);
assert.strictEqual(regLinks[2].source, '/srv/harbor');
const k8sLinks = logic.storageLinks('/data', 'existing', {roles: ['control_plane', 'worker'], localStorage: true, localPath: '/data/local-pv'});
assert.deepStrictEqual(k8sLinks.map((r) => r.name), ['containerd', 'kubelet', 'local-pv']);
const config = {
  settings: {DEPS_MODE: 'online', ARTIFACT_FILE: '/x', NTP_MODE: 'external', NTP_NODE: 'node1', SSH_AUTH_MODE: 'key'},
  nodes: [
    {name: 'n1', connection: 'local', user: 'root', port: 22, password_env: 'N1', data_mode: 'native', device: '/dev/x'},
    {name: 'n2', connection: 'ssh', user: 'root', port: 22, password_env: 'N2', data_mode: 'format', device: '/dev/y'}
  ]
};
const rules = {
  ARTIFACT_FILE: {field: 'DEPS_MODE', notIn: ['online']},
  NTP_NODE: {field: 'NTP_MODE', equals: 'node'}
};
const pruned = logic.pruneConfig(config, rules, 'key');
assert.strictEqual('ARTIFACT_FILE' in pruned.settings, false);
assert.strictEqual('NTP_NODE' in pruned.settings, false);
assert.strictEqual('user' in pruned.nodes[0], false);
assert.strictEqual('port' in pruned.nodes[0], false);
assert.strictEqual('password_env' in pruned.nodes[0], false);
assert.strictEqual('device' in pruned.nodes[0], false);
assert.strictEqual('password_env' in pruned.nodes[1], false);
assert.strictEqual(pruned.nodes[1].device, '/dev/y');
assert.strictEqual('password' in pruned.nodes[1], false);
const localOnly = logic.pruneConfig({settings: {SSH_AUTH_MODE: 'bootstrap', SSH_KEY: '/root/key'}, nodes: [{name: 'n1', connection: 'local'}]}, {}, 'bootstrap');
assert.strictEqual('SSH_AUTH_MODE' in localOnly.settings, false);
assert.strictEqual('SSH_KEY' in localOnly.settings, false);

// any combinator & declarative schemaRules
assert.strictEqual(logic.ruleVisible({any: [{field: 'COMPONENTS', equals: 'k8s'}, {field: 'REGISTRY_MODE', equals: 'external-registry'}]}, {COMPONENTS: 'k8s', REGISTRY_MODE: 'harbor'}), true);
assert.strictEqual(logic.ruleVisible({any: [{field: 'COMPONENTS', equals: 'k8s'}, {field: 'REGISTRY_MODE', equals: 'external-registry'}]}, {COMPONENTS: 'all', REGISTRY_MODE: 'harbor'}), false);

const fs = require('fs');
const path = require('path');
const rawSchema = JSON.parse(fs.readFileSync(path.join(__dirname, '../web/schema.json'), 'utf8'));
const derivedRules = logic.schemaRules(rawSchema);
const extRegistry = logic.pruneConfig({
  settings: {
    COMPONENTS: 'k8s',
    REGISTRY_MODE: 'external-registry',
    EXTERNAL_REGISTRY_URL: 'https://harbor.corp.example/rise',
    REGISTRY_USERNAME: '',
    REGISTRY_UPLOAD: false,
    REGISTRY_SKIP_TLS_VERIFY: false,
    HARBOR_ADDRESS: '192.0.2.50',
    HARBOR_DOMAIN: 'harbor.corp.example',
    HARBOR_PORT: 443,
    HARBOR_HTTP: false,
    HARBOR_CA: '/etc/ssl/certs/harbor-ca.pem',
    INSTALL_NERDCTL: true
  },
  nodes: [{name: 'm1', connection: 'ssh', user: 'root', port: 22, roles: ['control_plane', 'worker', 'etcd'], data_mode: 'native'}]
}, derivedRules, 'key');
assert.strictEqual(extRegistry.settings.REGISTRY_MODE, 'external-registry');
assert.strictEqual(extRegistry.settings.EXTERNAL_REGISTRY_URL, 'https://harbor.corp.example/rise');
assert.strictEqual(extRegistry.settings.HARBOR_ADDRESS, '192.0.2.50');
assert.strictEqual('HARBOR_DOMAIN' in extRegistry.settings, false);
assert.strictEqual(extRegistry.settings.HARBOR_CA, '/etc/ssl/certs/harbor-ca.pem');
assert.strictEqual(extRegistry.settings.INSTALL_NERDCTL, true);

const harborOnlyPruned = logic.pruneConfig({
  settings: {COMPONENTS: 'harbor', REGISTRY_MODE: 'ha-harbor', NFS_MODE: 'new', LOCAL_STORAGE: true},
  nodes: [{name: 'r1', roles: ['registry'], connection: 'local', data_mode: 'existing', data_path: '/data'}]
}, derivedRules, 'bootstrap');
assert.strictEqual(harborOnlyPruned.settings.NFS_MODE, 'none');
assert.strictEqual(harborOnlyPruned.settings.LOCAL_STORAGE, false);
assert.strictEqual(logic.ruleVisible(derivedRules.HARBOR_HTTP, {COMPONENTS: 'all'}), false);
assert.strictEqual(logic.ruleVisible(derivedRules.HARBOR_HTTP, {COMPONENTS: 'k8s'}), false);
assert.strictEqual(logic.ruleVisible(derivedRules.HARBOR_HTTP, {COMPONENTS: 'harbor'}), true);
assert.strictEqual(logic.ruleVisible(derivedRules.HARBOR_CA, {COMPONENTS: 'all', REGISTRY_MODE: 'harbor'}), true);

// Master/Etcd co-located odd-quorum validation (1, 3, 5, 7...)
function makeMasters(n, withEtcd = true) {
  const arr = [];
  for (let i = 1; i <= n; i += 1) {
    arr.push({name: 'm' + i, roles: withEtcd ? ['control_plane', 'etcd', 'worker'] : ['control_plane', 'worker']});
  }
  return arr;
}
assert.strictEqual(logic.validateMasterEtcdTopology(makeMasters(1), 'all').valid, true);
assert.strictEqual(logic.validateMasterEtcdTopology(makeMasters(3), 'all').valid, true);
assert.strictEqual(logic.validateMasterEtcdTopology(makeMasters(5), 'all').valid, true);
assert.strictEqual(logic.validateMasterEtcdTopology(makeMasters(7), 'k8s').valid, true);
assert.strictEqual(logic.validateMasterEtcdTopology([], 'all').valid, false);
assert.strictEqual(logic.validateMasterEtcdTopology(makeMasters(2), 'all').valid, false);
assert.strictEqual(logic.validateMasterEtcdTopology(makeMasters(4), 'all').valid, false);
assert.strictEqual(logic.validateMasterEtcdTopology([{name: 'm1', roles: ['control_plane', 'etcd']}, {name: 'm2', roles: ['control_plane']}, {name: 'm3', roles: ['control_plane', 'etcd']}], 'all').valid, false);
assert.strictEqual(logic.validateMasterEtcdTopology([{name: 'w1', roles: ['worker', 'etcd']}, {name: 'm1', roles: ['control_plane', 'etcd']}], 'all').valid, false);
assert.strictEqual(logic.validateMasterEtcdTopology([{name: 'r1', roles: ['registry']}], 'harbor').valid, true);

// Role sync helper
assert.deepStrictEqual(logic.syncMasterEtcdRoles(['worker'], 'control_plane', true), ['worker', 'control_plane', 'etcd']);
assert.deepStrictEqual(logic.syncMasterEtcdRoles(['control_plane', 'etcd', 'worker'], 'control_plane', false), ['worker']);
assert.deepStrictEqual(logic.syncMasterEtcdRoles(['worker'], 'etcd', true), ['worker', 'control_plane', 'etcd']);
assert.deepStrictEqual(logic.syncMasterEtcdRoles(['control_plane', 'etcd', 'registry'], 'etcd', false), ['registry']);

assert.deepStrictEqual(logic.uiStorageStrategy('native'), {strategy: 'reuse', symlink: false});
assert.deepStrictEqual(logic.uiStorageStrategy('existing'), {strategy: 'reuse', symlink: true});
assert.deepStrictEqual(logic.uiStorageStrategy('provision'), {strategy: 'provision', symlink: true});
assert.strictEqual(logic.modelDataMode('reuse', false), 'native');
assert.strictEqual(logic.modelDataMode('reuse', true), 'existing');
assert.strictEqual(logic.modelDataMode('provision', false), 'provision');

// Strict scenario preset detection + custom fallback
assert.strictEqual(logic.detectScenarioPreset({
  settings: {COMPONENTS: 'all', REGISTRY_MODE: 'harbor', ENDPOINT_TYPE: 'kube-vip'},
  nodes: [
    {roles: ['control_plane', 'etcd', 'worker', 'registry'], connection: 'ssh'},
    {roles: ['control_plane', 'etcd', 'worker'], connection: 'ssh'},
    {roles: ['control_plane', 'etcd', 'worker'], connection: 'ssh'}
  ]
}), 'ha');
assert.strictEqual(logic.detectScenarioPreset({
  settings: {COMPONENTS: 'all', REGISTRY_MODE: 'harbor', ENDPOINT_TYPE: 'haproxy'},
  nodes: [
    {roles: ['control_plane', 'etcd', 'worker', 'registry'], connection: 'ssh'},
    {roles: ['control_plane', 'etcd', 'worker'], connection: 'ssh'},
    {roles: ['control_plane', 'etcd', 'worker'], connection: 'ssh'}
  ]
}), 'custom');
assert.strictEqual(logic.detectScenarioPreset({
  settings: {COMPONENTS: 'all', REGISTRY_MODE: 'harbor', ENDPOINT_TYPE: 'local'},
  nodes: [{roles: ['control_plane', 'etcd', 'worker', 'registry'], connection: 'local'}]
}), 'single');
assert.strictEqual(logic.detectScenarioPreset({
  settings: {COMPONENTS: 'all', REGISTRY_MODE: 'harbor', ENDPOINT_TYPE: 'local'},
  nodes: [{roles: ['control_plane', 'etcd', 'worker', 'registry'], connection: 'ssh'}]
}), 'custom');
assert.strictEqual(logic.detectScenarioPreset({
  settings: {COMPONENTS: 'harbor', REGISTRY_MODE: 'harbor'},
  nodes: [{roles: ['registry'], connection: 'local'}]
}), 'harbor');
assert.strictEqual(logic.detectScenarioPreset({
  settings: {COMPONENTS: 'harbor', REGISTRY_MODE: 'ha-harbor'},
  nodes: [{roles: ['registry']}, {roles: ['registry']}]
}), 'harbor');
assert.strictEqual(logic.detectScenarioPreset({
  settings: {COMPONENTS: 'k8s', REGISTRY_MODE: 'external-registry', ENDPOINT_TYPE: 'local'},
  nodes: [{roles: ['control_plane', 'etcd', 'worker']}, {roles: ['worker']}]
}), 'k8s-only');
assert.strictEqual(logic.detectScenarioPreset({
  settings: {COMPONENTS: 'k8s', REGISTRY_MODE: 'external-registry', ENDPOINT_TYPE: 'kube-vip'},
  nodes: [{roles: ['control_plane', 'etcd']}, {roles: ['control_plane', 'etcd']}, {roles: ['control_plane', 'etcd']}]
}), 'custom');

// Troubleshooting guide for failed/stopped jobs
assert.strictEqual(logic.buildTroubleshootingGuide({state: 'succeeded'}, ''), null);
const sshFailGuide = logic.buildTroubleshootingGuide(
  {state: 'failed', stage: 'all', failed_stage: 'access'},
  '[ERROR] Permission denied (publickey,password)\n[ERROR] 端口占用:443(docker-proxy)'
);
assert.ok(sshFailGuide && sshFailGuide.resumable);
assert.strictEqual(sshFailGuide.stage, 'access');
assert.ok(sshFailGuide.matchedSignals.includes('SSH/免密/sudo'));
assert.ok(sshFailGuide.matchedSignals.includes('端口/运行中组件'));
assert.ok(sshFailGuide.suggestions.length >= 2 && sshFailGuide.suggestions.length <= 4);
assert.ok(sshFailGuide.recoverySteps.some((s) => s.includes('清理失败占位并重来')));

const expandFailGuide = logic.buildTroubleshootingGuide(
  {state: 'failed', stage: 'add-workers', failed_stage: 'add-workers'},
  '[ERROR] /var/lib/containerd 已有数据，请人工处理'
);
assert.ok(expandFailGuide && !expandFailGuide.resumable);
assert.ok(expandFailGuide.matchedSignals.includes('磁盘/fstab/空间'));

// External OCI registry URL parsing & live preview
const extParsedDefault = logic.parseExternalRegistryUrl('harbor.123.com/rise');
assert.strictEqual(extParsedDefault.valid, true);
assert.strictEqual(extParsedDefault.scheme, 'https');
assert.strictEqual(extParsedDefault.host, 'harbor.123.com');
assert.strictEqual(extParsedDefault.port, 443);
assert.strictEqual(extParsedDefault.authority, 'harbor.123.com');
assert.strictEqual(extParsedDefault.project_prefix, 'rise');
assert.strictEqual(extParsedDefault.ref, 'harbor.123.com/rise');

const extParsedHttp80 = logic.parseExternalRegistryUrl('http://192.168.10.200:80/k8s/');
assert.strictEqual(extParsedHttp80.valid, true);
assert.strictEqual(extParsedHttp80.plain_http, true);
assert.strictEqual(extParsedHttp80.authority, '192.168.10.200');
assert.strictEqual(extParsedHttp80.ref, '192.168.10.200/k8s');

const extParsedCustomPort = logic.parseExternalRegistryUrl('https://reg.corp.local:8443/team/sub');
assert.strictEqual(extParsedCustomPort.valid, true);
assert.strictEqual(extParsedCustomPort.authority, 'reg.corp.local:8443');
assert.strictEqual(extParsedCustomPort.ref, 'reg.corp.local:8443/team/sub');

assert.strictEqual(logic.parseExternalRegistryUrl('https://u:p@reg.local/a').valid, false);
assert.strictEqual(logic.parseExternalRegistryUrl('reg.local/a?x=1').valid, false);

const extPreview = logic.buildExternalRegistryPreview({
  EXTERNAL_REGISTRY_URL: 'harbor.123.com/rise',
  REGISTRY_USERNAME: 'oci-bot',
  REGISTRY_UPLOAD: true,
  REGISTRY_SKIP_TLS_VERIFY: true,
  HARBOR_CA: '',
  KUBE_VERSION: 'v1.36.4'
});
assert.strictEqual(extPreview.valid, true);
assert.strictEqual(extPreview.tlsMode, 'skip-verify');
assert.ok(extPreview.examples.includes('harbor.123.com/rise/kubesphere/kube-apiserver:v1.36.4'));
assert.ok(extPreview.warnings.some((w) => w.includes('跳过 TLS 证书校验')));

// findResumableJob state-machine regression guards
const wfFailed = {access: 'succeeded', prepare: 'failed'};
const wfEmpty = {access: 'pending', prepare: 'pending'};
assert.strictEqual(
  logic.findResumableJob([
    {id: 'j2', cluster_name: 'c1', stage: 'reset', state: 'succeeded'},
    {id: 'j1', cluster_name: 'c1', stage: 'k8s', state: 'failed', workflow_stages: wfFailed},
  ], null, 'c1'),
  null
);
assert.strictEqual(
  logic.findResumableJob([
    {id: 'j3', cluster_name: 'c1', stage: 'resume', state: 'failed', workflow_stages: wfEmpty},
    {id: 'j2', cluster_name: 'c1', stage: 'reset', state: 'succeeded'},
    {id: 'j1', cluster_name: 'c1', stage: 'k8s', state: 'failed', workflow_stages: wfFailed},
  ], null, 'c1'),
  null
);
assert.strictEqual(
  logic.findResumableJob([
    {id: 'j2', cluster_name: 'c1', stage: 'reset', state: 'failed'},
    {id: 'j1', cluster_name: 'c1', stage: 'k8s', state: 'failed', workflow_stages: wfFailed},
  ], null, 'c1').id,
  'j1'
);
assert.strictEqual(
  logic.findResumableJob([
    {id: 'j1', cluster_name: 'c1', stage: 'prepare', state: 'failed', workflow_stages: wfEmpty},
  ], null, 'c1'),
  null
);
assert.strictEqual(
  logic.findResumableJob([
    {id: 'j1', cluster_name: 'c1', stage: 'all', state: 'succeeded', workflow_stages: {access: 'succeeded'}},
    {id: 'j0', cluster_name: 'c1', stage: 'k8s', state: 'failed', workflow_stages: wfFailed},
  ], null, 'c1'),
  null
);

console.log('WORKBENCH_LOGIC_OK');
