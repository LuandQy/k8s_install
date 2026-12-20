#!/usr/bin/env python3
"""Unattended 4-node E2E regression runner driving the live Web API (Scenarios A-E).

Zero third-party dependencies (Python 3 stdlib only). Executes the exact Web
operator workflow (probe -> preview -> submit -> stream logs -> ledger ->
add-workers -> reset -> redeploy -> reset --all -> standalone Harbor), runs
optional host-level assertions, archives all evidence, and emits a GO/NO-GO
Markdown report.
"""
import argparse
import copy
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'lib'))
import managed_resources  # noqa: E402

DEFAULT_TOPOLOGY = {
    'cluster_name': 'rise-e2e-ha',
    'harbor_domain': 'harbor.qa.local',
    'api_vip': '192.168.10.110',
    'harbor_vip': '192.168.10.111',
    'ssh_auth_mode': 'key',
    'ssh_key': '/root/.ssh/rise_deploy',
    'ssh_user': 'root',
    'ssh_port': 22,
    'data_mode': 'existing',
    'data_path': '/data',
    'min_root_free_gib': 15,
    'nodes': {
        'node1': {'name': 'node1', 'address': '192.168.10.100', 'internal_address': '192.168.10.100', 'connection': 'local'},
        'node2': {'name': 'node2', 'address': '192.168.10.101', 'internal_address': '192.168.10.101', 'connection': 'ssh'},
        'node3': {'name': 'node3', 'address': '192.168.10.102', 'internal_address': '192.168.10.102', 'connection': 'ssh'},
        'node4': {'name': 'node4', 'address': '192.168.10.103', 'internal_address': '192.168.10.103', 'connection': 'ssh'},
    },
}

VALID_SCENARIOS = ('A', 'B', 'C', 'D', 'E')


class RegressionError(RuntimeError):
    """Raised when an API call, job state, or assertion fails."""


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


def fmt_duration(seconds):
    total = int(round(max(0.0, seconds)))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f'{hours}h{mins:02d}m{secs:02d}s'
    if mins:
        return f'{mins}m{secs:02d}s'
    return f'{secs}s'


class WebAPIClient:
    def __init__(self, base_url, timeout=120):
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout

    def request_bytes(self, method, path, payload=None):
        url = self.base_url + path
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                body = json.loads(raw.decode('utf-8', errors='replace'))
            except ValueError:
                body = {'raw': raw.decode('utf-8', errors='replace')[:500]}
            raise RegressionError(f'HTTP {err.code} {method} {path}: {json.dumps(body, ensure_ascii=False)}') from None
        except urllib.error.URLError as err:
            raise RegressionError(f'无法连接 Web 服务 {url}: {err.reason}') from None

    def get_json(self, path):
        _, _, raw = self.request_bytes('GET', path)
        return json.loads(raw.decode('utf-8'))

    def post_json(self, path, payload):
        _, _, raw = self.request_bytes('POST', path, payload)
        return json.loads(raw.decode('utf-8'))


def load_topology(config_path):
    topo = copy.deepcopy(DEFAULT_TOPOLOGY)
    if config_path:
        raw = json.loads(Path(config_path).read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            raise RegressionError('拓扑配置文件必须为 JSON 对象')
        nodes_override = raw.pop('nodes', None)
        topo.update(raw)
        if isinstance(nodes_override, dict):
            for key, val in nodes_override.items():
                base = copy.deepcopy(topo['nodes'].get(key, {'name': key, 'connection': 'ssh'}))
                base.update(val)
                topo['nodes'][key] = base
    return topo


def build_node_entry(topo, node_key, roles, default_node, connection_override=None):
    info = topo['nodes'][node_key]
    entry = copy.deepcopy(default_node)
    entry.update({
        'name': info['name'],
        'address': info['address'],
        'internal_address': info.get('internal_address') or info['address'],
        'user': info.get('user', topo['ssh_user']),
        'port': int(info.get('port', topo['ssh_port'])),
        'arch': info.get('arch', entry.get('arch', 'amd64')),
        'os': info.get('os', entry.get('os', 'ubuntu-22.04-debs')),
        'roles': list(roles),
        'connection': connection_override or info.get('connection', 'ssh'),
        'data_path': info.get('data_path', topo['data_path']),
        'data_mode': info.get('data_mode', topo['data_mode']),
        'device': info.get('device', ''),
        'password_env': '',
    })
    return entry


def build_scenario_a_config(schema_resp, topo):
    cfg = copy.deepcopy(schema_resp['default_config'])
    default_node = cfg['nodes'][0]
    artifact = (schema_resp.get('suggestions') or {}).get('artifact_file', {}).get('value') or cfg['settings'].get('ARTIFACT_FILE', '')
    cfg['settings'].update({
        'CLUSTER_NAME': topo['cluster_name'],
        'COMPONENTS': 'all',
        'ENDPOINT_TYPE': 'kube-vip',
        'ENDPOINT_ADDRESS': topo['api_vip'],
        'REGISTRY_MODE': 'ha-harbor',
        'HARBOR_DOMAIN': topo['harbor_domain'],
        'HARBOR_VIP': topo['harbor_vip'],
        'HARBOR_HTTP': False,
        'SSH_AUTH_MODE': topo['ssh_auth_mode'],
        'SSH_KEY': topo['ssh_key'],
        'MIN_ROOT_FREE_GIB': int(topo['min_root_free_gib']),
        'ARTIFACT_FILE': artifact,
    })
    cfg['nodes'] = [
        build_node_entry(topo, 'node1', ['control_plane', 'etcd', 'worker', 'registry'], default_node),
        build_node_entry(topo, 'node2', ['control_plane', 'etcd', 'worker', 'registry'], default_node),
        build_node_entry(topo, 'node3', ['control_plane', 'etcd', 'worker'], default_node),
    ]
    return cfg


def build_scenario_d_single_config(schema_resp, topo):
    cfg = copy.deepcopy(schema_resp['default_config'])
    default_node = cfg['nodes'][0]
    artifact = (schema_resp.get('suggestions') or {}).get('artifact_file', {}).get('value') or cfg['settings'].get('ARTIFACT_FILE', '')
    cfg['settings'].update({
        'CLUSTER_NAME': topo['cluster_name'],
        'COMPONENTS': 'all',
        'ENDPOINT_TYPE': 'local',
        'ENDPOINT_ADDRESS': '',
        'REGISTRY_MODE': 'harbor',
        'HARBOR_DOMAIN': 'harbor.single.local',
        'HARBOR_VIP': '',
        'HARBOR_HTTP': False,
        'SSH_AUTH_MODE': topo['ssh_auth_mode'],
        'SSH_KEY': topo['ssh_key'],
        'MIN_ROOT_FREE_GIB': int(topo['min_root_free_gib']),
        'ARTIFACT_FILE': artifact,
    })
    cfg['nodes'] = [
        build_node_entry(topo, 'node1', ['control_plane', 'etcd', 'worker', 'registry'], default_node, connection_override='local'),
    ]
    return cfg


def build_scenario_e_harbor_config(schema_resp, topo):
    cfg = copy.deepcopy(schema_resp['default_config'])
    default_node = cfg['nodes'][0]
    artifact = (schema_resp.get('suggestions') or {}).get('artifact_file', {}).get('value') or cfg['settings'].get('ARTIFACT_FILE', '')
    node2_name = topo['nodes']['node2']['name']
    cfg['settings'].update({
        'CLUSTER_NAME': topo['cluster_name'] + '-harbor',
        'COMPONENTS': 'harbor',
        'ENDPOINT_TYPE': 'local',
        'ENDPOINT_ADDRESS': '',
        'REGISTRY_MODE': 'harbor',
        'HARBOR_DOMAIN': 'harbor-standalone.qa.local',
        'HARBOR_VIP': '',
        'HARBOR_HTTP': False,
        'NTP_NODE': node2_name,
        'NFS_MODE': 'none',
        'NFS_NODE': '',
        'LOCAL_STORAGE': False,
        'SSH_AUTH_MODE': topo['ssh_auth_mode'],
        'SSH_KEY': topo['ssh_key'],
        'MIN_ROOT_FREE_GIB': int(topo['min_root_free_gib']),
        'ARTIFACT_FILE': artifact,
    })
    cfg['nodes'] = [
        build_node_entry(topo, 'node2', ['registry'], default_node),
    ]
    return cfg


def build_credentials(nodes, harbor_password='', ssh_password='', include_harbor=True):
    creds = {}
    if include_harbor and harbor_password:
        creds['harbor'] = harbor_password
    if ssh_password:
        for n in nodes:
            if n.get('connection') == 'ssh':
                creds['node:' + n['name']] = ssh_password
    return creds


def apply_probe_calibration(cfg, probe_resp):
    probed_map = {n.get('name'): n for n in (probe_resp.get('nodes') or [])}
    for node in cfg['nodes']:
        info = probed_map.get(node['name'])
        if not info:
            continue
        if info.get('arch'):
            node['arch'] = info['arch']
        if info.get('os_package'):
            node['os'] = info['os_package']


def run_host_cmd(cmd, timeout=30):
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


class E2ERunner:
    def __init__(self, args, topo, base_url):
        self.args = args
        self.topo = topo
        self.base_url = base_url
        self.client = WebAPIClient(base_url)
        self.evidence_dir = Path(args.evidence_dir).resolve()
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.harbor_pw = os.environ.get(args.harbor_password_env, 'Harbor@123456')
        self.ssh_pw = os.environ.get(args.ssh_password_env, '') if args.ssh_password_env else ''
        self.schema_resp = None
        self.results = []
        self.timeline = []

    def record_event(self, scenario, event, detail=''):
        entry = {'ts': utc_now(), 'scenario': scenario, 'event': event, 'detail': detail}
        self.timeline.append(entry)
        with (self.evidence_dir / 'timeline.jsonl').open('a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        print(f'[{entry["ts"]}] [{scenario}] {event}{(": " + detail) if detail else ""}', flush=True)

    def poll_job(self, scenario_dir, scenario, job_id):
        offset = 0
        log_path = scenario_dir / f'job-{job_id[:8]}.log'
        deadline = time.monotonic() + self.args.job_timeout
        last_stage = None
        while True:
            job = self.client.get_json(f'/api/jobs/{job_id}')
            try:
                logs = self.client.get_json(f'/api/jobs/{job_id}/logs?offset={offset}')
                chunk = logs.get('text') or ''
                if chunk:
                    with log_path.open('a', encoding='utf-8') as f:
                        f.write(chunk)
                offset = int(logs.get('next_offset', offset))
            except RegressionError:
                pass
            wf_stage = job.get('workflow_stage')
            if wf_stage and wf_stage != last_stage:
                last_stage = wf_stage
                self.record_event(scenario, 'stage', f'job={job_id[:8]} stage={wf_stage} state={job.get("state")}')
            state = job.get('state')
            if state in ('succeeded', 'failed', 'stopped', 'interrupted'):
                (scenario_dir / f'job-{job_id[:8]}.json').write_text(
                    json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
                return job
            if time.monotonic() > deadline:
                raise RegressionError(f'任务 {job_id} 超时（>{self.args.job_timeout}s），当前状态 {state}')
            time.sleep(self.args.poll_interval)

    def fetch_and_assert_ledger(self, scenario_dir, scenario, require_passed=True):
        _, _, xlsx_bytes = self.client.request_bytes('GET', '/api/ledger')
        _, _, html_bytes = self.client.request_bytes('GET', '/api/ledger/html')
        if len(xlsx_bytes) < 100 or not xlsx_bytes.startswith(b'PK'):
            raise RegressionError('XLSX 台账不是有效的 ZIP/OOXML 文件')
        html_text = html_bytes.decode('utf-8', errors='replace')
        (scenario_dir / 'ledger.xlsx').write_bytes(xlsx_bytes)
        (scenario_dir / 'ledger.html').write_text(html_text, encoding='utf-8')
        if require_passed and 'recorded_checks_passed' not in html_text:
            raise RegressionError('HTML 台账未达到 recorded_checks_passed')
        self.record_event(scenario, 'ledger_ok', f'xlsx={len(xlsx_bytes)}B html={len(html_bytes)}B')

    def assert_host_k8s_ready(self, scenario, expected_nodes):
        if self.args.skip_host_checks:
            return
        rc, out, err = run_host_cmd(['kubectl', 'get', 'nodes', '-o', 'json'])
        if rc != 0:
            raise RegressionError(f'kubectl get nodes 失败: {err}')
        data = json.loads(out)
        items = data.get('items') or []
        ready_names = []
        for item in items:
            name = (item.get('metadata') or {}).get('name', '')
            conds = (item.get('status') or {}).get('conditions') or []
            is_ready = any(c.get('type') == 'Ready' and c.get('status') == 'True' for c in conds)
            if is_ready:
                ready_names.append(name)
        if set(ready_names) != set(expected_nodes):
            raise RegressionError(f'就绪节点不符: 期望 {sorted(expected_nodes)}, 实际 Ready={sorted(ready_names)}')
        rc_m, mode_out, _ = run_host_cmd(['stat', '-c', '%a', '/tmp/kubekey'])
        if rc_m != 0 or mode_out != '1777':
            raise RegressionError(f'/tmp/kubekey 权限应为 1777，实际为 {mode_out or "missing"}')
        if not Path('/usr/local/bin/busybox').is_file():
            raise RegressionError('缺少 /usr/local/bin/busybox')
        self.record_event(scenario, 'host_k8s_ok', f'nodes={sorted(ready_names)} /tmp/kubekey=1777')

    def assert_host_reset_all_clean(self, scenario):
        if self.args.skip_host_checks:
            return
        manifest = managed_resources.load_manifest()
        hosts_prefix = manifest['hosts_marker_prefix']
        dropin_name = manifest['dropin_name']
        harbor_source = self.topo.get('harbor_source', '/var/lib/harbor/data')
        hosts_text = Path('/etc/hosts').read_text(encoding='utf-8', errors='replace')
        if hosts_prefix in hosts_text:
            raise RegressionError(f'/etc/hosts 仍残留 {hosts_prefix} 条目')
        data_root = Path(self.topo['data_path'])
        for item in manifest['runtime_resources']:
            p = data_root / item['data_subdir']
            if p.exists() or p.is_symlink():
                raise RegressionError(f'reset --all 后仍残留运行时目录: {p}')
            src = harbor_source if item['source'] == '__HARBOR_SOURCE__' else item['source']
            lp = Path(src)
            if lp.is_symlink():
                raise RegressionError(f'reset --all 后仍残留软链: {lp}')
            dropin = Path(f'/etc/systemd/system/{item["unit"]}.service.d/{dropin_name}')
            if dropin.exists():
                raise RegressionError(f'reset --all 后仍残留 drop-in: {dropin}')
        rc_m, _, _ = run_host_cmd(['mountpoint', '-q', str(data_root)])
        if rc_m != 0:
            raise RegressionError(f'{data_root} 挂载丢失')
        self.record_event(scenario, 'host_clean_ok', f'hosts/data/symlinks/dropins clean (manifest-driven), {data_root} mounted')

    def submit_deploy_flow(self, scenario_dir, scenario, cfg, stage='all'):
        include_harbor = cfg['settings'].get('COMPONENTS') != 'k8s'
        creds = build_credentials(cfg['nodes'], self.harbor_pw, self.ssh_pw, include_harbor=include_harbor)
        probe = self.client.post_json('/api/execution/probe-nodes', {'config': cfg, 'credentials': creds})
        (scenario_dir / 'probe.json').write_text(json.dumps(probe, ensure_ascii=False, indent=2), encoding='utf-8')
        if not probe.get('ok'):
            raise RegressionError(f'节点探测未通过: {json.dumps(probe, ensure_ascii=False)[:600]}')
        apply_probe_calibration(cfg, probe)

        preview = self.client.post_json('/api/jobs/preview', {'config': cfg, 'stage': stage})
        (scenario_dir / 'preview.json').write_text(json.dumps(preview, ensure_ascii=False, indent=2), encoding='utf-8')
        submit_body = {
            'request_id': str(uuid.uuid4()),
            'plan_id': preview['plan_id'],
            'config_sha256': preview['config_sha256'],
            'acknowledged': True,
            'credentials': creds,
            'debug': self.args.debug,
            'stage': stage,
        }
        if (preview.get('storage_confirmation') or {}).get('required'):
            submit_body['confirm_cluster'] = cfg['settings']['CLUSTER_NAME']
        job = self.client.post_json('/api/jobs', submit_body)
        self.record_event(scenario, 'submitted', f'job={job["id"]} stage={stage}')
        final_job = self.poll_job(scenario_dir, scenario, job['id'])
        if final_job.get('state') != 'succeeded':
            raise RegressionError(f'部署任务失败: state={final_job.get("state")} msg={final_job.get("message")}')
        return final_job

    def find_cluster(self, cluster_name):
        clusters = self.client.get_json('/api/execution/clusters').get('clusters') or []
        for item in clusters:
            if item.get('cluster_name') == cluster_name:
                return item
        return None

    def run_scenario_a(self, sdir):
        cfg = build_scenario_a_config(self.schema_resp, self.topo)
        job = self.submit_deploy_flow(sdir, 'A', cfg, stage='all')
        self.fetch_and_assert_ledger(sdir, 'A', require_passed=True)
        self.assert_host_k8s_ready('A', ['node1', 'node2', 'node3'])
        return f'job={job["id"][:8]}, 3 节点 HA + HA Harbor 就绪, 台账 recorded_checks_passed'

    def run_scenario_b(self, sdir):
        cname = self.topo['cluster_name']
        rec = self.find_cluster(cname)
        if not rec:
            raise RegressionError(f'未找到集群 {cname}，无法执行场景 B')
        if rec.get('pending_expansion'):
            raise RegressionError(
                f'集群 {cname} 存在未清理的扩容占位 (pending_expansion=true)；'
                f'请先在 Web 点击「清理扩容占位」或调用 POST /api/execution/clear-expansion '
                f'{{"cluster_name":"{cname}","confirm_cluster":"{cname}"}} 后再续跑'
            )
        existing_names = [n['name'] for n in rec.get('nodes', [])]
        w4_name = self.topo['nodes']['node4']['name']
        if w4_name in existing_names:
            self.assert_host_k8s_ready('B', [self.topo['nodes'][k]['name'] for k in ('node1', 'node2', 'node3', 'node4')])
            return f'{w4_name} 已在受管集群中且 4 节点 Ready（幂等跳过重复扩容，受管节点={len(existing_names)}）'
        if not rec.get('expandable'):
            raise RegressionError(f'集群 {cname} 当前不可扩容: {rec}')
        default_node = self.schema_resp['default_config']['nodes'][0]
        w4 = build_node_entry(self.topo, 'node4', ['worker'], default_node)
        probe_cfg = copy.deepcopy(self.schema_resp['default_config'])
        probe_cfg['settings'].update({
            'CLUSTER_NAME': cname,
            'SSH_AUTH_MODE': self.topo['ssh_auth_mode'],
            'SSH_KEY': self.topo['ssh_key'],
        })
        probe_cfg['nodes'] = [w4]
        creds = build_credentials([w4], self.harbor_pw, self.ssh_pw, include_harbor=True)
        probe = self.client.post_json('/api/execution/probe-nodes', {'config': probe_cfg, 'credentials': creds})
        if not probe.get('ok'):
            raise RegressionError(f'{w4_name} 探测失败: {json.dumps(probe, ensure_ascii=False)[:500]}')
        apply_probe_calibration(probe_cfg, probe)
        body = {
            'request_id': str(uuid.uuid4()),
            'cluster_name': cname,
            'state_dir': rec['state_dir'],
            'new_nodes': probe_cfg['nodes'],
            'credentials': creds,
            'debug': self.args.debug,
        }
        job = self.client.post_json('/api/execution/expand-workers', body)
        final_job = self.poll_job(sdir, 'B', job['id'])
        if final_job.get('state') != 'succeeded':
            raise RegressionError(
                f'扩容任务失败: {final_job.get("message")}（如需清理扩容占位后继续，请调用 '
                f'POST /api/execution/clear-expansion {{"cluster_name":"{cname}","confirm_cluster":"{cname}"}}）'
            )
        updated = self.find_cluster(cname)
        node_names = [n['name'] for n in (updated or {}).get('nodes', [])]
        if w4_name not in node_names:
            raise RegressionError(f'受管集群节点列表未同步 {w4_name}: {node_names}')
        self.assert_host_k8s_ready('B', [self.topo['nodes'][k]['name'] for k in ('node1', 'node2', 'node3', 'node4')])
        return f'job={job["id"][:8]}, {w4_name} 扩容 Ready, 受管节点={len(node_names)}'

    def run_scenario_c(self, sdir):
        cname = self.topo['cluster_name']
        rec = self.find_cluster(cname)
        if not rec or not rec.get('resettable'):
            raise RegressionError(f'集群 {cname} 当前不可默认 reset: {rec}')
        creds = build_credentials(rec['nodes'], '', self.ssh_pw, include_harbor=False)
        j_reset = self.client.post_json('/api/execution/reset-cluster', {
            'request_id': str(uuid.uuid4()),
            'cluster_name': cname,
            'state_dir': rec['state_dir'],
            'confirm_cluster': cname,
            'purge_etcd': True,
            'reset_all': False,
            'credentials': creds,
            'debug': self.args.debug,
        })
        fin_reset = self.poll_job(sdir, 'C', j_reset['id'])
        if fin_reset.get('state') != 'succeeded':
            raise RegressionError(f'默认 reset 失败: {fin_reset.get("message")}')
        after_reset = self.find_cluster(cname)
        if not after_reset or not after_reset.get('redeployable'):
            raise RegressionError(f'reset 后集群状态非 redeployable: {after_reset}')
        redeploy_creds = build_credentials(after_reset['nodes'], self.harbor_pw, self.ssh_pw, include_harbor=True)
        j_red = self.client.post_json('/api/execution/redeploy-cluster', {
            'request_id': str(uuid.uuid4()),
            'cluster_name': cname,
            'state_dir': after_reset['state_dir'],
            'confirm_cluster': cname,
            'credentials': redeploy_creds,
            'debug': self.args.debug,
        })
        fin_red = self.poll_job(sdir, 'C', j_red['id'])
        if fin_red.get('state') != 'succeeded':
            raise RegressionError(f'redeploy 失败: {fin_red.get("message")}')
        self.fetch_and_assert_ledger(sdir, 'C', require_passed=True)
        return f'reset={j_reset["id"][:8]} -> redeploy={j_red["id"][:8]}, 台账 recorded_checks_passed'

    def run_scenario_d(self, sdir):
        cname = self.topo['cluster_name']
        rec = self.find_cluster(cname)
        if not rec or not rec.get('resettable_all'):
            raise RegressionError(f'集群 {cname} 当前不可 reset --all: {rec}')
        creds = build_credentials(rec['nodes'], '', self.ssh_pw, include_harbor=False)
        j_all = self.client.post_json('/api/execution/reset-cluster', {
            'request_id': str(uuid.uuid4()),
            'cluster_name': cname,
            'state_dir': rec['state_dir'],
            'confirm_cluster': cname,
            'purge_etcd': True,
            'reset_all': True,
            'credentials': creds,
            'debug': self.args.debug,
        })
        fin_all = self.poll_job(sdir, 'D', j_all['id'])
        if fin_all.get('state') != 'succeeded':
            raise RegressionError(f'reset --all 失败: {fin_all.get("message")}')
        self.assert_host_reset_all_clean('D')
        cfg_single = build_scenario_d_single_config(self.schema_resp, self.topo)
        j_fresh = self.submit_deploy_flow(sdir, 'D', cfg_single, stage='all')
        self.fetch_and_assert_ledger(sdir, 'D', require_passed=True)
        self.assert_host_k8s_ready('D', ['node1'])
        if 'E' in self.args.scenarios:
            rec_single = self.find_cluster(cname)
            if rec_single and rec_single.get('resettable_all'):
                j_clean = self.client.post_json('/api/execution/reset-cluster', {
                    'request_id': str(uuid.uuid4()),
                    'cluster_name': cname,
                    'state_dir': rec_single['state_dir'],
                    'confirm_cluster': cname,
                    'purge_etcd': True,
                    'reset_all': True,
                    'credentials': {},
                    'debug': self.args.debug,
                })
                fin_clean = self.poll_job(sdir, 'D', j_clean['id'])
                if fin_clean.get('state') != 'succeeded':
                    raise RegressionError(f'场景 D 收尾清理失败: {fin_clean.get("message")}')
        return f'reset_all={j_all["id"][:8]} -> 同名 fresh={j_fresh["id"][:8]} 无 409, /tmp/kubekey=1777'

    def run_scenario_e(self, sdir):
        cfg_h = build_scenario_e_harbor_config(self.schema_resp, self.topo)
        h_name = cfg_h['settings']['CLUSTER_NAME']
        j_h = self.submit_deploy_flow(sdir, 'E', cfg_h, stage='all')
        rec = self.find_cluster(h_name)
        if not rec or rec.get('components') != 'harbor' or rec.get('resettable') or not rec.get('resettable_all'):
            raise RegressionError(f'独立 Harbor 状态契约异常: {rec}')
        creds = build_credentials(rec['nodes'], '', self.ssh_pw, include_harbor=False)
        j_clean = self.client.post_json('/api/execution/reset-cluster', {
            'request_id': str(uuid.uuid4()),
            'cluster_name': h_name,
            'state_dir': rec['state_dir'],
            'confirm_cluster': h_name,
            'purge_etcd': True,
            'reset_all': True,
            'credentials': creds,
            'debug': self.args.debug,
        })
        fin_clean = self.poll_job(sdir, 'E', j_clean['id'])
        if fin_clean.get('state') != 'succeeded':
            raise RegressionError(f'独立 Harbor reset --all 失败: {fin_clean.get("message")}')
        return f'harbor={j_h["id"][:8]} -> reset_all={j_clean["id"][:8]} 清理与占位释放 PASS'

    def write_report(self, total_elapsed):
        all_pass = bool(self.results) and all(r['status'] == 'PASS' for r in self.results)
        verdict = 'GO' if all_pass else 'NO-GO'
        lines = [
            f'# 自动化 4 节点端到端回归报告 ({verdict})',
            '',
            f'- 生成时间 (UTC): {utc_now()}',
            f'- Web 地址: `{self.base_url}`',
            f'- 集群名: `{self.topo["cluster_name"]}`',
            f'- 总耗时: {fmt_duration(total_elapsed)}',
            f'- 最终结论: **{verdict}**',
            '',
            '| 场景 | 结果 | 耗时 | 摘要 |',
            '| :--- | :--- | :--- | :--- |',
        ]
        for r in self.results:
            lines.append(f'| {r["scenario"]} | **{r["status"]}** | {fmt_duration(r["elapsed"])} | {r["detail"]} |')
        report_path = self.evidence_dir / 'REGRESSION-REPORT.md'
        report_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        print(f'\n[REPORT] {report_path} => {verdict}', flush=True)
        return all_pass

    def run(self):
        start_all = time.monotonic()
        try:
            exec_cap = self.client.get_json('/api/execution')
            if not exec_cap.get('enabled'):
                raise RegressionError('目标 Web 服务未启用内置执行器（请以 root 运行 bash deploy.sh web）')
            self.schema_resp = self.client.get_json('/api/schema')
            self.record_event('INIT', 'ready', f'executor={exec_cap.get("executor")}')
            dispatch = {
                'A': self.run_scenario_a,
                'B': self.run_scenario_b,
                'C': self.run_scenario_c,
                'D': self.run_scenario_d,
                'E': self.run_scenario_e,
            }
            for sc in self.args.scenarios:
                sdir = self.evidence_dir / f'scenario-{sc}'
                sdir.mkdir(parents=True, exist_ok=True)
                t0 = time.monotonic()
                self.record_event(sc, 'start')
                try:
                    detail = dispatch[sc](sdir)
                    elapsed = time.monotonic() - t0
                    self.results.append({'scenario': sc, 'status': 'PASS', 'elapsed': elapsed, 'detail': detail})
                    self.record_event(sc, 'PASS', f'{fmt_duration(elapsed)} | {detail}')
                except Exception as exc:
                    elapsed = time.monotonic() - t0
                    self.results.append({'scenario': sc, 'status': 'FAIL', 'elapsed': elapsed, 'detail': str(exc)})
                    self.record_event(sc, 'FAIL', f'{fmt_duration(elapsed)} | {exc}')
                    break
        finally:
            ok = self.write_report(time.monotonic() - start_all)
        return 0 if ok else 1


def parse_scenarios(raw):
    items = [s.strip().upper() for s in raw.split(',') if s.strip()]
    if not items or any(s not in VALID_SCENARIOS for s in items):
        raise argparse.ArgumentTypeError(f'场景必须为 {",".join(VALID_SCENARIOS)} 的逗号分隔列表')
    return items


def main(argv=None):
    parser = argparse.ArgumentParser(description='无人值守 4 节点 Web API 全流程回归验证工具（场景 A-E）')
    parser.add_argument('--host', default='127.0.0.1', help='已启动的 deploy.sh web 监听主机，默认 127.0.0.1')
    parser.add_argument('--port', type=int, default=8765, help='已启动的 deploy.sh web 监听端口，默认 8765')
    parser.add_argument('--base-url', default='', help='可选完整服务地址（填写时覆盖 --host/--port）')
    parser.add_argument('--config', default='', help='可选 JSON 拓扑覆盖文件（节点 IP/VIP/数据策略等）')
    parser.add_argument('--scenarios', type=parse_scenarios, default=list(VALID_SCENARIOS), help='执行场景子集，默认 A,B,C,D,E')
    parser.add_argument('--evidence-dir', default='', help='归档目录，默认 ./qa-evidence/<日期时间>-auto')
    parser.add_argument('--harbor-password-env', default='HARBOR_PASSWORD', help='Harbor 密码环境变量名（默认 HARBOR_PASSWORD）')
    parser.add_argument('--ssh-password-env', default='', help='可选 SSH 密码环境变量名（password/bootstrap 模式使用）')
    parser.add_argument('--poll-interval', type=int, default=5, help='任务轮询间隔秒数，默认 5')
    parser.add_argument('--job-timeout', type=int, default=2400, help='单任务超时秒数，默认 2400')
    parser.add_argument('--skip-host-checks', action='store_true', help='跳过控制端本地 kubectl/stat/hosts 宿主机断言')
    parser.add_argument('--debug', action='store_true', help='向执行器开启 debug 日志')
    parser.add_argument('--dry-run', action='store_true', help='仅打印将执行的场景与拓扑规划，不发起任何 API 调用')
    args = parser.parse_args(argv)

    base_url = args.base_url.strip() or f'http://{args.host}:{args.port}'
    topo = load_topology(args.config)
    if not args.evidence_dir:
        stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
        args.evidence_dir = str(Path.cwd() / 'qa-evidence' / f'{stamp}-auto')

    if args.dry_run:
        summary = {
            'mode': 'dry-run',
            'base_url': base_url,
            'scenarios': args.scenarios,
            'evidence_dir': args.evidence_dir,
            'cluster_name': topo['cluster_name'],
            'api_vip': topo['api_vip'],
            'harbor_vip': topo['harbor_vip'],
            'nodes': sorted(topo['nodes'].keys()),
            'skip_host_checks': args.skip_host_checks,
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    runner = E2ERunner(args, topo, base_url)
    return runner.run()


if __name__ == '__main__':
    raise SystemExit(main())
