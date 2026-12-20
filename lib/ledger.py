"""Portable ledger exporter: Python stdlib only, no network or node operations."""
import csv
from datetime import datetime, timezone
import hashlib
import html
import json
from pathlib import Path
import sys
import unicodedata
from xml.etree import ElementTree as ET
import zipfile

STAGE_ORDER = (
    'access',
    'prepare',
    'deps',
    'services-init',
    'services-verify',
    'harbor-install',
    'harbor-projects',
    'images-import',
    'images-verify',
    'k8s-install',
    'node-images-verify',
    'cluster-verify',
    'ledger',
)

STAGE_DESCRIPTIONS = {
    'access': '节点 SSH 连通性、sudo 权限与主机身份接入校验',
    'prepare': '主机前置检查、内核参数与数据盘存储布局准备',
    'deps': '操作系统离线依赖包与 nerdctl 工具预装',
    'services-init': 'NTP 时间同步与 NFS 服务端导出及默认子目录初始化',
    'services-verify': 'NTP 时钟同步状态与 NFS 挂载读写实时验收',
    'harbor-install': '受管 Harbor 容器镜像仓库安装与初始化',
    'harbor-projects': 'Harbor 离线项目空间创建与公开访问属性核验',
    'images-import': 'KubeKey 离线镜像推送与制品平台清单对齐',
    'images-verify': 'Harbor 仓库镜像清单、摘要及多架构完整性核验',
    'k8s-install': 'Kubernetes 集群控制面/工作节点安装与 master 命令补全',
    'node-images-verify': 'K8s 节点容器运行时（CRI）镜像拉取与摘要验收',
    'cluster-verify': '集群功能端到端验收（DNS、API、TLS、Service、存储与清理）',
    'ledger': '汇总各阶段受签验收证据，生成交付台账（本步骤完成写入后转为 succeeded）',
}

CHECK_DESCRIPTIONS = {
    '验收范围': '功能验收覆盖模式、目标节点及测试范围声明',
    'dns': 'CoreDNS 与 NodeLocalDNS 对集群服务、API 及 Harbor 域名的解析校验',
    'api_alias': 'Kubernetes API 域名解析一致性检查（拒绝回环欺骗）',
    'api_tls': 'Kubernetes API Server 证书链与 SAN 域名 TLS 校验',
    'harbor_tls': 'Harbor 仓库证书信任校验及错误 CA 拒绝能力测试',
    'service': '临时 Service ClusterIP / DNS 连通性及 Pod 重建后内容一致性',
    'storage': '动态 PVC 创建、数据持久化及 Pod 重建无重写校验',
    'cleanup': '验收临时命名空间、测试 PV/PVC 与目录回收完整性检查',
    'io_guard': '验收期间执行节点内核与存储 I/O 错误增量监测',
    'cross_node': '多节点同架构 Pod 跨节点有向网络矩阵连通性验收',
}

PLAN_LABELS = {
    'network': {
        'type': 'API 入口类型',
        'endpoint': 'API VIP / 外部入口地址',
        'pod_cidr': 'Pod 网络 CIDR',
        'service_cidr': 'Service 网络 CIDR',
    },
    'registry': {
        'mode': '仓库部署模式',
        'address': '仓库实际接入 IP',
        'domain': '仓库访问域名/主机',
        'port': '仓库端口',
        'vip': 'Harbor 高可用 VIP',
        'external_url': '外部通用仓库地址',
        'registry_ref': '镜像引用前缀',
        'username': '仓库访问账号（不含密码）',
        'upload': '自动上传离线制品镜像',
        'tls_mode': 'TLS 校验模式',
    },
    'storage': {
        'local_enabled': '启用本地 PV（openebs-hostpath）',
        'local_path': '本地 PV 根目录',
    },
    'ntp': {
        'mode': 'NTP 时间同步模式',
        'node': '集群内 NTP 服务端节点',
        'sources': '上游 NTP 时间源',
    },
    'nfs': {
        'mode': 'NFS 服务模式',
        'node': 'NFS 服务端节点名',
        'server': 'NFS 服务端接入地址',
        'path': 'NFS 导出根目录',
        'subdirs': '默认自动创建子目录',
        'csi_enabled': '安装 K8s NFS CSI（nfs-client）',
    },
}

VIRTUAL_FSTYPES = frozenset({
    'autofs', 'binfmt_misc', 'bpf', 'cgroup', 'cgroup2', 'configfs',
    'debugfs', 'devpts', 'devtmpfs', 'efivarfs', 'fusectl', 'hugetlbfs',
    'mqueue', 'nfsd', 'nsfs', 'overlay', 'proc', 'pstore', 'ramfs',
    'rpc_pipefs', 'securityfs', 'squashfs', 'sysfs', 'tmpfs', 'tracefs',
})

PASS_TOKENS = frozenset({'passed', 'succeeded', 'recorded_checks_passed'})
FAIL_TOKENS = frozenset({'failed', 'invalid', 'error', 'mismatch'})
WARN_TOKENS = frozenset({'pending', 'running', 'stale', 'skipped', 'draft_or_incomplete', '未采集'})


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def _stage_sort_key(stage_item):
    name = stage_item.get('stage', '')
    if name in STAGE_ORDER:
        return (0, STAGE_ORDER.index(name), name)
    return (1, 0, name)


def _fmt_bytes(value):
    if value is None or value == '':
        return '-'
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return '-'
        if not text.isdigit():
            return text
        num = int(text)
    elif isinstance(value, (int, float)):
        num = int(value)
    else:
        return str(value)
    units = ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB')
    size = float(num)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            if unit == 'B':
                return f'{int(size)} B'
            return f'{size:.1f} {unit}'
        size /= 1024.0
    return f'{num} B'


def _fmt_mem_kb(kb_val):
    if kb_val is None or str(kb_val).strip() == '':
        return '-'
    try:
        kb = int(str(kb_val).strip())
    except ValueError:
        return str(kb_val)
    return _fmt_bytes(kb * 1024)


def _fmt_time(iso_str):
    if not iso_str:
        return '-'
    text = str(iso_str).strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
        return dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    except ValueError:
        return str(iso_str)


def _fmt_subdirs(raw):
    if not raw:
        return '-'
    items = [seg.strip().lstrip('/') for seg in str(raw).split(',') if seg.strip()]
    if not items:
        return '-'
    return ', '.join('/' + seg for seg in items)


def _fmt_ntp_evidence(raw):
    text = (raw or '').strip()
    if not text:
        return '-'
    lines = []
    basis = ''
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('tracking='):
            parts = line[len('tracking='):].split(',')
            ref_id = parts[0] if len(parts) > 0 else ''
            ref_ip = parts[1] if len(parts) > 1 else ''
            stratum = parts[2] if len(parts) > 2 else ''
            offset = parts[4] if len(parts) > 4 else ''
            leap = parts[13] if len(parts) > 13 else ''
            src_desc = ref_ip or (f'本地参考({ref_id})' if ref_id else '-')
            summary = f'参考源: {src_desc}'
            if stratum:
                summary += f' | Stratum: {stratum}'
            if offset:
                summary += f' | 偏差: {offset}s'
            if leap:
                summary += f' | 闰秒: {leap}'
            lines.append(summary)
        elif line.startswith('time_basis='):
            raw_basis = line[len('time_basis='):].strip()
            basis_map = {
                'local_unreferenced': '本地时钟基准（离线模式，未连接外部 NTP）',
                'external_synchronized': '已同步外部 NTP 上游时钟',
                'node_synchronized': '已同步集群内置 NTP 服务端',
            }
            basis = basis_map.get(raw_basis, raw_basis)
    if basis:
        lines.append(f'时间基准: {basis}')
    if not lines:
        return text
    return '\n'.join(lines)


def _fmt_nfs_evidence(raw, subdirs=''):
    text = (raw or '').strip()
    parts = []
    if not text or text == 'not_selected':
        parts.append('未启用或当前节点非 K8s 挂载节点')
    else:
        kv = {}
        extra_lines = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if '=' in line:
                k, v = line.split('=', 1)
                kv[k.strip()] = v.strip()
            else:
                extra_lines.append(line)
        if kv.get('mount_read_write') == 'passed':
            parts.append('挂载与读写测试: passed')
        elif text:
            parts.append('\n'.join(extra_lines) if extra_lines else text)
        if kv.get('subdir_modes'):
            parts.append(f"子目录权限: {kv['subdir_modes']}")
        if kv.get('permission_warning'):
            parts.append(f"权限提醒: 请服务端 chmod 0777 ({kv['permission_warning']})")
    formatted_subdirs = _fmt_subdirs(subdirs)
    if formatted_subdirs != '-':
        parts.append(f'默认子目录: {formatted_subdirs}')
    return '\n'.join(parts)


def _fmt_system_summary(sys_info):
    if not isinstance(sys_info, dict) or not sys_info:
        return '-'
    os_name = f"{sys_info.get('OS', '')} {sys_info.get('OS_VERSION', '')}".strip()
    kernel = sys_info.get('KERNEL', '')
    cores = sys_info.get('CPU_CORES', '')
    mem = _fmt_mem_kb(sys_info.get('MEM_KB'))
    chunks = []
    if cores:
        chunks.append(f'{cores} vCPU')
    if mem != '-':
        chunks.append(f'{mem} 内存')
    if os_name:
        chunks.append(os_name)
    if kernel:
        chunks.append(f'内核 {kernel}')
    return ' / '.join(chunks) if chunks else '-'


def _fmt_functional_summary(name, proof):
    if not isinstance(proof, dict):
        return str(proof)
    if name == '验收范围':
        mode_map = {'selected-node': '单控制节点验收', 'cross-node': '跨节点网络矩阵验收'}
        mode = mode_map.get(proof.get('mode', ''), proof.get('mode', '-'))
        node = proof.get('node', '-')
        nodes = ', '.join(proof.get('configured_nodes') or []) or '-'
        storage_req = '是' if proof.get('storage_requested') else '否'
        return (f'模式: {mode} | 执行节点: {node}\n'
                f'声明节点: {nodes} | 包含存储测试: {storage_req}')
    if name == 'dns':
        queries = proof.get('queries') or []
        resolvers = []
        domains = []
        for q in queries:
            r = q.get('resolver', '')
            dom = q.get('domain', '')
            if r and r not in resolvers:
                resolvers.append(r)
            if dom and dom not in domains:
                domains.append(dom)
        return (f'完成 {len(queries)} 次解析探测\n'
                f'解析器: {", ".join(resolvers) or "-"}\n'
                f'域名: {", ".join(domains) or "-"}')
    if name == 'api_alias':
        rej = '已拒绝回环地址' if proof.get('loopback_rejected') else '未验证回环拒绝'
        return f"API 域名: {proof.get('domain', '-')} -> {proof.get('expected_ip', '-')}（{rej}）"
    if name == 'api_tls':
        cert_ok = '证书链校验通过' if proof.get('certificate_verification') else '未通过'
        return (f"标准服务: {proof.get('standard_service', '-')}\n"
                f"自定义入口: {proof.get('configured_alias', '-')}（{cert_ok}）")
    if name == 'harbor_tls':
        tls_mode = proof.get('tls_mode')
        if tls_mode in ('plain-http', 'skip-verify'):
            return f"TLS 模式: {tls_mode}（HTTPS={tls_mode != 'plain-http'}，/v2/ HTTP {proof.get('http_status', '-')}，未校验服务端证书）"
        cert_ok = '通过' if proof.get('certificate_verification') else '失败'
        exit_code = proof.get('wrong_ca_exit', '-')
        mode_note = f' ({tls_mode})' if tls_mode else ''
        return f'有效 CA 验证{mode_note}: {cert_ok} | 错误 CA 拒绝退出码: {exit_code}'
    if name == 'service':
        init_list = proof.get('initial') or []
        rec_list = proof.get('after_recreation') or []
        digest = ''
        if init_list:
            digest = str(init_list[0].get('sha256', ''))[:12]
        return (f'初始路径探测 {len(init_list)}/重建后探测 {len(rec_list)} 均匹配\n'
                f'载荷摘要前缀: {digest or "-"}')
    if name == 'storage':
        if proof.get('status') == 'skipped':
            return f"已跳过: {proof.get('reason', '未启用存储测试')}"
        vol = proof.get('volume') or {}
        mnt = vol.get('mount') or {}
        before = str(proof.get('sha256_before', ''))[:12]
        after = str(proof.get('sha256_after', ''))[:12]
        rewritten = '否（重建 Pod 直接读取原卷）' if proof.get('file_rewritten') is False else '是'
        return (f"PV: {vol.get('pv_name', '-')} -> {vol.get('path', '-')}\n"
                f"底层挂载: {mnt.get('target', '-')} ({mnt.get('fstype', '-')})\n"
                f"重建前/后摘要: {before or '-'} / {after or '-'} | 重写文件: {rewritten}")
    if name == 'cleanup':
        checks = [
            ('命名空间已清理', proof.get('namespace_absent')),
            ('测试 PV 已回收', proof.get('test_pv_absent')),
            ('测试目录已清除', proof.get('test_directory_absent')),
            ('既有 PV 未受影响', proof.get('existing_pvs_preserved')),
        ]
        summary = ' | '.join(f'{k}: {"是" if v else "否"}' for k, v in checks if v is not None)
        return summary or '已按 UID 完成清理校验'
    if name == 'io_guard':
        unmon = proof.get('unmonitored_nodes') or []
        unmon_text = ', '.join(unmon) if unmon else '无'
        return (f"监测范围: {proof.get('scope', '-')} | 新增 I/O 错误: {proof.get('new_errors', 0)}\n"
                f"未监控节点: {unmon_text}")
    if name == 'cross_node':
        nodes = proof.get('nodes') or []
        pairs = proof.get('pairs') or []
        return f'覆盖节点 {len(nodes)} 个（{", ".join(nodes)}），完成 {len(pairs)} 组有向网络路径探测'
    return json.dumps(proof, ensure_ascii=False)


def valid_cluster_evidence(evidence, config):
    """Require completed checks and cleanup; a success label alone is insufficient."""
    try:
        requested = config.get('storage', {}).get('local_enabled', True)
        if type(requested) is not bool:
            return False
        scope, checks, cleanup = evidence['scope'], evidence['checks'], evidence['cleanup']
        if evidence['schema'] != 1 or evidence['status'] != 'passed':
            return False
        mode = config.get('verification', {}).get('mode', 'selected-node')
        if mode not in ('selected-node', 'cross-node') or scope['mode'] != mode or scope['storage_requested'] is not requested:
            return False
        if scope['node'] not in {n['name'] for n in config['nodes']}:
            return False
        if any(checks[key]['status'] != 'passed' for key in ('dns', 'api_tls', 'api_alias', 'harbor_tls', 'service')):
            return False
        if cleanup['status'] != 'passed' or cleanup['namespace_absent'] is not True:
            return False
        if evidence['io_guard']['status'] != 'passed' or evidence['io_guard']['new_errors'] != 0:
            return False
        if mode == 'cross-node' and not valid_cross_node_evidence(evidence, config):
            return False
        if requested:
            return (checks['storage']['status'] == 'passed' and
                    cleanup['test_pv_absent'] is True and cleanup['test_directory_absent'] is True)
        return checks['storage']['status'] == 'skipped' and bool(checks['storage'].get('reason'))
    except (KeyError, TypeError, AttributeError):
        return False


def valid_cross_node_evidence(evidence, config):
    """Cross-node success must cover every declared Kubernetes node and direction."""
    try:
        roles = lambda n: n.get('roles', '').split(',') if isinstance(n.get('roles', ''), str) else n['roles']
        nodes = {n['name'] for n in config['nodes'] if set(roles(n)) & {'control_plane', 'worker'}}
        scope, proof = evidence['scope'], evidence['checks']['cross_node']
        if len(nodes) < 2 or proof['status'] != 'passed' or set(proof['nodes']) != nodes or len(proof['nodes']) != len(nodes):
            return False
        if (scope['network_all_nodes_verified'] is not True or scope['cross_node_tested'] is not True or
                scope['all_nodes_verified'] is not False or scope['ha_tested'] is not False or set(scope['network_nodes_requested']) != nodes):
            return False
        if scope['storage_nodes'] != ([scope['node']] if scope['storage_requested'] else []):
            return False
        if set(proof['node_uids']) != nodes or not all(isinstance(x, str) and x for x in proof['node_uids'].values()):
            return False
        if set(proof['network_checks']) != nodes:
            return False
        for result in proof['network_checks'].values():
            if any(result[k]['status'] != 'passed' for k in ('dns', 'api_alias', 'api_tls', 'harbor_tls')):
                return False
        expected = {(a, b) for a in nodes for b in nodes if a != b}
        actual = []
        for pair in proof['pairs']:
            if pair['status'] != 'passed' or not pair['client_uid'] or not pair['server_uid']:
                return False
            paths = pair['paths']
            if len(paths) != 3 or len({p['address'] for p in paths}) != 3 or not all(p['matched'] is True for p in paths):
                return False
            if len({p['sha256'] for p in paths}) != 1 or not all(isinstance(p['sha256'], str) and len(p['sha256']) == 64 for p in paths):
                return False
            actual.append((pair['source_node'], pair['target_node']))
        if len(actual) != len(expected) or set(actual) != expected:
            return False
        io = evidence['io_guard']
        return io['scope'] == 'selected_execution_node' and set(io['unmonitored_nodes']) == nodes - {scope['node']}
    except (KeyError, TypeError, AttributeError):
        return False


def collect(config, state, fingerprint):
    wf = Path(str(state) + '.workflow')
    stages, evidence, issues = [], {}, []
    if wf.exists():
        for p in sorted(wf.glob('*.json')):
            if p.name in ('identity.json', 'access-identity.json'):
                continue
            try:
                record = read(p)
                if not isinstance(record, dict) or 'stage' not in record:
                    continue
                status = record.get('status', 'unknown')
                if record.get('fingerprint') != fingerprint:
                    status = 'stale'
                ev = record.get('evidence')
                if status == 'succeeded' and ev:
                    if sha(ev['path']) != ev['sha256']:
                        raise ValueError('evidence checksum mismatch')
                    evidence[record['stage']] = read(ev['path'])
                stages.append(dict({k: record.get(k, '') for k in ('stage', 'run', 'updated_at')}, status=status))
            except (ValueError, OSError, KeyError, TypeError):
                issues.append(f'{p.name}: invalid or missing evidence')
                stages.append({'stage': p.stem, 'status': 'invalid', 'run': '', 'updated_at': ''})
    stages.sort(key=_stage_sort_key)
    statuses = {s['stage']: s['status'] for s in stages}
    validators = {
        'access': lambda e: isinstance(e, list) and bool(e) and all(n.get('machine_id') for n in e),
        'prepare': lambda e: bool(e.get('identity')) and bool(e.get('storage')),
        'services-init': lambda e: bool(e.get('nodes')),
        'services-verify': lambda e: bool(e.get('nodes')),
        'images-verify': lambda e: bool(e.get('images')),
        'node-images-verify': lambda e: bool(e.get('images')),
        'cluster-verify': lambda e: valid_cluster_evidence(e, config),
    }
    for stage, validate in validators.items():
        if statuses.get(stage) == 'succeeded':
            try:
                valid = stage in evidence and validate(evidence[stage])
            except (AttributeError, TypeError):
                valid = False
            if not valid:
                issues.append(f'{stage}: missing or empty acceptance evidence')
                evidence.pop(stage, None)
    try:
        if Path(str(state)+'.deployment/status').read_text().strip() == 'reset':
            issues.append('cluster has been reset')
    except OSError:
        pass
    if Path(str(state)+'.expansion').exists():
        issues.append('worker expansion pending')
    required = ['access', 'prepare', 'deps', 'services-init', 'services-verify']
    if config['scope'] != 'k8s':
        required += ['harbor-install']
    if config['scope'] == 'harbor' and config.get('import_images', False):
        required += ['images-verify']
    if config['scope'] != 'harbor':
        required += ['images-verify', 'k8s-install', 'node-images-verify', 'cluster-verify']
    for stage in required:
        if statuses.get(stage) != 'succeeded':
            issues.append(f'{stage}: required stage has not succeeded')
    # A ledger is an observation of recorded checks, never a new live-health claim.
    accepted = all(statuses.get(s) == 'succeeded' for s in required) and not issues
    for s in ['access', 'prepare', 'services-verify']:
        if statuses.get(s) == 'succeeded' and s not in evidence:
            issues.append(f'{s}: missing acceptance evidence')
    if config['scope'] != 'harbor' and statuses.get('node-images-verify') == 'succeeded' and 'node-images-verify' not in evidence:
        issues.append('node-images-verify: missing acceptance evidence')
    observed_cluster = None
    try:
        checksums = dict((line.split()[1], line.split()[0]) for line in (state / 'SHA256SUMS').read_text().splitlines())
        if checksums['identity.json'] == sha(state / 'identity.json'):
            raw = read(state / 'identity.json')
            observed_cluster = {k: raw.get(k) for k in ('uid', 'version', 'nodes')}
    except (OSError, KeyError, ValueError, IndexError, TypeError):
        pass
    if config['scope'] != 'harbor' and statuses.get('k8s-install') == 'succeeded' and observed_cluster is None:
        issues.append('cluster: missing or invalid identity receipt')
    disks = {}
    # Include only non-secret hardware/mount fields from signed prepare evidence.
    def clean_device(device):
        allowed = ('name', 'type', 'size', 'model', 'serial', 'fstype', 'mountpoint', 'ro', 'target', 'avail')
        result = {k: device[k] for k in allowed if k in device}
        if str(device.get('source', '')).startswith(('/dev/', 'UUID=')):
            result['source'] = device['source']
        if device.get('children'):
            result['children'] = [clean_device(c) for c in device['children']]
        return result
    for n, info in evidence.get('prepare', {}).get('snapshots', {}).items():
        disks[n] = {'blocks': [clean_device(v) for v in info.get('blocks', {}).get('blockdevices', [])],
                    'mounts': [clean_device(v) for v in info.get('mounts', {}).get('filesystems', [])],
                    'system': info.get('system', {})}
    # Do not export the unsanitized copies (mount options may contain site secrets).
    if 'prepare' in evidence:
        evidence['prepare'].pop('snapshots', None)
    return {'schema': 1, 'generated_at': datetime.now(timezone.utc).isoformat(),
            'status': 'recorded_checks_passed' if accepted and not issues else 'draft_or_incomplete',
            'live_health_checked': False, 'planned': config, 'observed_cluster': observed_cluster,
            'stages': stages, 'evidence': evidence, 'preparation_disk_observations': disks, 'issues': issues}


def _disk_rows(observations):
    rows = [['节点', '类别', '设备 / 挂载源', '挂载点', '文件系统', '总容量', '可用空间', '型号 / 备注']]
    if not observations:
        rows.append(['-', '未采集', '-', '-', '-', '-', '-', '缺少 prepare 阶段磁盘与挂载快照'])
        return rows

    def walk_blocks(node_name, devices, prefix=''):
        visible = [d for d in devices if d.get('type') not in ('loop', 'rom') and d.get('fstype') != 'squashfs']
        for idx, dev in enumerate(visible):
            is_last = idx == len(visible) - 1
            branch = f'{prefix}{"└─ " if is_last else "├─ "}' if prefix or dev.get('type') != 'disk' else ''
            child_prefix = f'{prefix}{"   " if is_last else "│  "}' if (prefix or dev.get('type') != 'disk') else '  '
            name = f'{branch}{dev.get("name", "-")}'
            notes = []
            if dev.get('model'):
                notes.append(str(dev['model']).strip())
            if dev.get('serial'):
                notes.append(f'SN:{dev["serial"]}')
            if dev.get('ro') is True:
                notes.append('只读')
            kind = {'disk': '物理磁盘', 'part': '磁盘分区', 'lvm': 'LVM 逻辑卷', 'raid': 'RAID 卷'}.get(dev.get('type', ''), dev.get('type', '块设备'))
            rows.append([
                node_name,
                kind,
                name,
                dev.get('mountpoint') or '-',
                dev.get('fstype') or '-',
                _fmt_bytes(dev.get('size')),
                '-',
                ' | '.join(notes) if notes else '-',
            ])
            if dev.get('children'):
                walk_blocks(node_name, dev['children'], child_prefix)

    def walk_mounts(node_name, mounts):
        for m in mounts:
            target = str(m.get('target') or '')
            source = str(m.get('source') or '')
            fstype = str(m.get('fstype') or '')
            skip = (fstype in VIRTUAL_FSTYPES or target.startswith('/snap/') or source.startswith('/dev/loop'))
            if not skip and (source or target):
                rows.append([
                    node_name,
                    '已挂载文件系统',
                    source or '-',
                    target or '-',
                    fstype or '-',
                    _fmt_bytes(m.get('size')),
                    _fmt_bytes(m.get('avail')),
                    '系统启动挂载点',
                ])
            if m.get('children'):
                walk_mounts(node_name, m['children'])

    for node_name, info in observations.items():
        sys_text = _fmt_system_summary(info.get('system'))
        if sys_text != '-':
            rows.append([node_name, '主机硬件与系统', '-', '-', '-', '-', '-', sys_text])
        walk_blocks(node_name, info.get('blocks') or [])
        walk_mounts(node_name, info.get('mounts') or [])
    return rows


def tables(data):
    cfg = data['planned']
    obs = data.get('observed_cluster') or {}
    planned_nodes = cfg.get('nodes') or []
    ready_count = sum(1 for n in (obs.get('nodes') or []) if n.get('ready') in (True, 'True', 'true', 'passed'))
    nfs_cfg = cfg.get('nfs') or {}
    reg_cfg = cfg.get('registry') or {}
    net_cfg = cfg.get('network') or {}
    sto_cfg = cfg.get('storage') or {}
    ver_cfg = cfg.get('verification') or {}
    scope_desc = {'all': '整套 Kubernetes 与 Harbor', 'harbor': '仅受管 Harbor 仓库', 'k8s': '复用已有仓库安装 Kubernetes'}.get(cfg.get('scope', ''), cfg.get('scope', '-'))

    overview = [
        ['项目', '值', '说明'],
        ['集群名称', cfg.get('cluster', '-'), '本次交付集群标识及 state/<集群名称> 状态目录'],
        ['台账状态', data['status'], '基于已签验收证据的核验结果；recorded_checks_passed 表示必需阶段均已留痕通过'],
        ['部署范围', cfg.get('scope', '-'), scope_desc],
        ['采集时间 UTC', _fmt_time(data.get('generated_at')), '台账导出生成的 UTC 时间戳'],
        ['实时健康检查', '否，汇总阶段验收记录', '只读导出工具，不连接目标节点执行实时探测'],
        ['计划 K8s', cfg.get('kubernetes', '-'), '配置声明的目标 Kubernetes 版本'],
        ['实际 K8s', obs.get('version', '未采集'), '从集群受签 identity.json 采集的运行版本'],
        ['KubeKey', cfg.get('kubekey', '-'), '离线资产二进制版本'],
        ['实际集群 UID', obs.get('uid', '未采集'), 'kube-system 命名空间真实 UID'],
        ['节点与就绪数', f'{ready_count}/{len(planned_nodes)} Ready', f'计划清单共 {len(planned_nodes)} 个节点'],
        ['API 入口', f"{net_cfg.get('type', '-')} / {net_cfg.get('endpoint') or '单控制平面节点直连'}", 'Kubernetes 控制平面入口方式与地址'],
        ['Harbor / 镜像仓库', f"{reg_cfg.get('registry_ref') or (str(reg_cfg.get('domain', '-')) + ':' + str(reg_cfg.get('port', '-')))} ({reg_cfg.get('mode', '-')})", f"TLS={reg_cfg.get('tls_mode') or '-'} | 账号={reg_cfg.get('username') or '匿名/默认'} | IP={reg_cfg.get('address') or '-'}"],
        ['本地 PV', f"{'启用' if sto_cfg.get('local_enabled', True) else '关闭'} ({sto_cfg.get('local_path') or '-'})", 'openebs-hostpath 本地存储路径规划'],
        ['NFS 导出与子目录', f"{nfs_cfg.get('mode', 'none')} | {nfs_cfg.get('path') or '-'}", f"默认子目录: {_fmt_subdirs(nfs_cfg.get('subdirs'))}"],
        ['K8s NFS CSI', '启用 (nfs-client)' if nfs_cfg.get('csi_enabled') else '关闭（仅服务端导出与目录）', '是否部署 nfs-subdir-external-provisioner'],
        ['功能验收模式', ver_cfg.get('mode', 'selected-node'), 'cluster-verify 覆盖范围（selected-node 或 cross-node）'],
        ['待核对事项数', str(len(data.get('issues') or [])), '需管理员复核的异常项数量（0 表示全部通过）'],
    ]

    prepared = {n['node']: n for n in data['evidence'].get('prepare', {}).get('storage', [])}
    observed = {n['name']: n for n in obs.get('nodes', []) or []}
    snapshots = data.get('preparation_disk_observations') or {}
    nodes = [['名称', 'SSH IP', '内部 IP', '账号', '端口', '角色', '计划架构', '依赖包', '数据策略', '数据目录', '设备', '已执行存储策略', '已执行数据目录', '实际 K8s', '实际架构', 'Ready（记录值）', '系统配置']]
    for n in planned_nodes:
        actual = observed.get(n['name'], {})
        storage = prepared.get(n['name'], {})
        sys_info = (snapshots.get(n['name']) or {}).get('system', {})
        nodes.append([
            n.get('name', '-'),
            n.get('address', '-'),
            n.get('internal_ip', '-'),
            n.get('user', '-'),
            n.get('port', '-'),
            n.get('roles', '-'),
            n.get('arch', '-'),
            n.get('os_package', '-'),
            n.get('storage_mode', '-'),
            n.get('data_path', '-'),
            n.get('device') or '-',
            storage.get('mode', '未采集'),
            storage.get('path', '未采集'),
            actual.get('version', '未采集'),
            actual.get('arch', '未采集'),
            actual.get('ready', '未采集'),
            _fmt_system_summary(sys_info),
        ])

    svc_evidence = data['evidence'].get('services-verify', data['evidence'].get('services-init', {})).get('nodes', [])
    services = [['节点', 'NTP 角色', '配置时间源', 'NTP 验收摘要', 'NFS 服务端', '共享路径', 'NFS 验收摘要']]
    if svc_evidence:
        for n in svc_evidence:
            nfs_obj = n.get('nfs') or {}
            ntp_obj = n.get('ntp') or {}
            subdirs_val = nfs_obj.get('subdirs', nfs_cfg.get('subdirs', ''))
            services.append([
                n.get('node', '-'),
                ntp_obj.get('mode', '-'),
                ntp_obj.get('sources') or '本地参考时钟',
                _fmt_ntp_evidence(ntp_obj.get('evidence')),
                nfs_obj.get('server') or '-',
                nfs_obj.get('path') or '-',
                _fmt_nfs_evidence(nfs_obj.get('evidence'), subdirs_val),
            ])
    else:
        services.append(['-', '-', '-', '尚未采集 services 阶段验收证据', '-', '-', '-'])

    img_items = sorted(
        data['evidence'].get('node-images-verify', {}).get('images', []),
        key=lambda item: (item.get('node', ''), item.get('image', '')),
    )
    images = [['节点', '架构', '镜像', 'Harbor 摘要', '运行时摘要', '验收']]
    if img_items:
        for n in img_items:
            images.append([
                n.get('node', '-'),
                n.get('arch', '-'),
                n.get('image', '-'),
                n.get('registry_digest', '-'),
                ', '.join(n.get('repo_digests') or []) or '-',
                n.get('result', '-'),
            ])
    else:
        images.append(['-', '-', '-', '-', '-', '未采集'])

    sorted_stages = sorted(data.get('stages') or [], key=_stage_sort_key)
    stages = [['序号', '阶段', '阶段说明', '状态', '记录时间 UTC', '运行目录']]
    for idx, s in enumerate(sorted_stages, 1):
        stages.append([
            str(idx),
            s.get('stage', '-'),
            STAGE_DESCRIPTIONS.get(s.get('stage', ''), '工作流执行阶段'),
            s.get('status', '-'),
            _fmt_time(s.get('updated_at')),
            s.get('run') or '-',
        ])

    plan = [['类别', '配置项', '配置值', '说明']]
    for section in ('network', 'registry', 'storage', 'ntp', 'nfs'):
        section_cfg = cfg.get(section) or {}
        labels = PLAN_LABELS.get(section, {})
        for k, v in section_cfg.items():
            if k == 'subdirs':
                display_val = _fmt_subdirs(v)
            elif v == '' or v is None:
                display_val = '-'
            elif isinstance(v, bool):
                display_val = 'true' if v else 'false'
            else:
                display_val = str(v)
            plan.append([section, k, display_val, labels.get(k, section)])

    disks = _disk_rows(snapshots)

    functional = [['验收项', '记录状态', '验收说明', '关键证据摘要']]
    acceptance = data['evidence'].get('cluster-verify', {})
    if acceptance:
        scope_obj = acceptance.get('scope', {})
        functional.append([
            '验收范围',
            acceptance.get('status', 'unknown'),
            CHECK_DESCRIPTIONS['验收范围'],
            _fmt_functional_summary('验收范围', scope_obj),
        ])
        for name, proof in acceptance.get('checks', {}).items():
            functional.append([
                name,
                proof.get('status', 'unknown'),
                CHECK_DESCRIPTIONS.get(name, name),
                _fmt_functional_summary(name, proof),
            ])
        for name in ('cleanup', 'io_guard'):
            proof = acceptance.get(name, {})
            functional.append([
                name,
                proof.get('status', 'unknown'),
                CHECK_DESCRIPTIONS.get(name, name),
                _fmt_functional_summary(name, proof),
            ])
    else:
        functional.append([
            'cluster-verify',
            '未采集',
            'Kubernetes 集群端到端功能验收',
            '未取得有效验收记录；此表仅汇总阶段记录，不会执行现场测试',
        ])

    issues = [['待核对事项']] + [[s] for s in data['issues']]
    return {
        '环境概览': overview,
        '主机清单': nodes,
        '网络与服务规划': plan,
        'NTP与NFS验收': services,
        '磁盘与挂载': disks,
        '节点镜像验收': images,
        '集群功能验收': functional,
        '执行记录': stages,
        '待核对事项': issues,
    }


def _display_width(text):
    best = 0
    for line in str(text).splitlines() or ['']:
        w = sum(2 if unicodedata.east_asian_width(c) in ('W', 'F', 'A') else 1 for c in line)
        if w > best:
            best = w
    return best


def _col_letter(index_1based):
    letters = ''
    n = index_1based
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _cell_style(sheet_name, ri, ci, val):
    if ri == 0:
        return '1'
    text = str(val).strip()
    lower = text.lower()
    if lower in PASS_TOKENS:
        return '5'
    if lower in FAIL_TOKENS:
        return '6'
    if lower in WARN_TOKENS:
        return '7'
    if sheet_name == '主机清单' and ci == 15:
        if lower == 'true':
            return '5'
        if lower == 'false':
            return '6'
    if sheet_name == '环境概览' and ci == 0:
        return '4'
    if sheet_name == '网络与服务规划' and ci in (0, 1):
        return '4'
    if sheet_name == '集群功能验收' and ci == 0:
        return '4'
    if sheet_name == '执行记录' and ci == 1:
        return '4'
    if sheet_name in ('主机清单', 'NTP与NFS验收') and ci == 0:
        return '4'
    if sheet_name == '磁盘与挂载' and ci in (0, 1):
        return '4'
    return '2' if (ri % 2 == 1) else '3'


def _build_styles_xml():
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    ss = ET.Element('styleSheet', xmlns=ns)

    fonts = ET.SubElement(ss, 'fonts', count='6')
    for sz, color, bold in (
        ('10', 'FF1F2937', False),  # 0: body
        ('10', 'FFFFFFFF', True),   # 1: header white
        ('10', 'FF1E3A5F', True),   # 2: key navy
        ('10', 'FF166534', True),   # 3: pass green
        ('10', 'FF991B1B', True),   # 4: fail red
        ('10', 'FF92400E', True),   # 5: warn amber
    ):
        font = ET.SubElement(fonts, 'font')
        if bold:
            ET.SubElement(font, 'b')
        ET.SubElement(font, 'sz', val=sz)
        ET.SubElement(font, 'color', rgb=color)
        ET.SubElement(font, 'name', val='Microsoft YaHei')

    fills = ET.SubElement(ss, 'fills', count='8')
    # Index 0 & 1 are reserved by OOXML spec (none & gray125).
    ET.SubElement(ET.SubElement(fills, 'fill'), 'patternFill', patternType='none')
    ET.SubElement(ET.SubElement(fills, 'fill'), 'patternFill', patternType='gray125')
    for rgb in (
        'FF1E3A5F',  # 2: header navy
        'FFF8FAFC',  # 3: zebra light
        'FFEFF6FF',  # 4: key tint
        'FFDCFCE7',  # 5: pass green
        'FFFEE2E2',  # 6: fail red
        'FFFEF3C7',  # 7: warn amber
    ):
        fill = ET.SubElement(fills, 'fill')
        pf = ET.SubElement(fill, 'patternFill', patternType='solid')
        ET.SubElement(pf, 'fgColor', rgb=rgb)
        ET.SubElement(pf, 'bgColor', indexed='64')

    borders = ET.SubElement(ss, 'borders', count='2')
    b0 = ET.SubElement(borders, 'border')
    for side in ('left', 'right', 'top', 'bottom', 'diagonal'):
        ET.SubElement(b0, side)
    b1 = ET.SubElement(borders, 'border')
    for side in ('left', 'right', 'top', 'bottom'):
        s = ET.SubElement(b1, side, style='thin')
        ET.SubElement(s, 'color', rgb='FFD1D5DB')
    ET.SubElement(b1, 'diagonal')

    csx = ET.SubElement(ss, 'cellStyleXfs', count='1')
    ET.SubElement(csx, 'xf', numFmtId='0', fontId='0', fillId='0', borderId='0')

    xfs = ET.SubElement(ss, 'cellXfs', count='8')
    # 0: default
    ET.SubElement(xfs, 'xf', numFmtId='0', fontId='0', fillId='0', borderId='0', xfId='0')
    xf_specs = (
        ('1', '2', '1', 'left', 'center'),    # 1: header
        ('0', '0', '1', 'left', 'top'),       # 2: even data
        ('0', '3', '1', 'left', 'top'),       # 3: odd zebra
        ('2', '4', '1', 'left', 'top'),       # 4: key/label col
        ('3', '5', '1', 'center', 'center'),  # 5: pass badge
        ('4', '6', '1', 'center', 'center'),  # 6: fail badge
        ('5', '7', '1', 'center', 'center'),  # 7: warn badge
    )
    for font_id, fill_id, border_id, horiz, vert in xf_specs:
        xf = ET.SubElement(
            xfs,
            'xf',
            numFmtId='0',
            fontId=font_id,
            fillId=fill_id,
            borderId=border_id,
            xfId='0',
            applyFont='1',
            applyFill='1' if fill_id != '0' else '0',
            applyBorder='1',
            applyAlignment='1',
        )
        ET.SubElement(xf, 'alignment', horizontal=horiz, vertical=vert, wrapText='1')

    cs = ET.SubElement(ss, 'cellStyles', count='1')
    ET.SubElement(cs, 'cellStyle', name='Normal', xfId='0', builtinId='0')
    return ET.tostring(ss, encoding='utf-8', xml_declaration=True)


def xlsx(path, sheets):
    # Inline strings deliberately prevent formulas, external links and credentials.
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    package = 'http://schemas.openxmlformats.org/package/2006/relationships'
    types = 'http://schemas.openxmlformats.org/package/2006/content-types'

    wb = ET.Element('workbook', xmlns=ns)
    ws = ET.SubElement(wb, 'sheets')
    links = ET.Element('Relationships', xmlns=package)
    ct = ET.Element('Types', xmlns=types)
    ET.SubElement(ct, 'Default', Extension='rels', ContentType='application/vnd.openxmlformats-package.relationships+xml')
    ET.SubElement(ct, 'Default', Extension='xml', ContentType='application/xml')
    ET.SubElement(ct, 'Override', PartName='/xl/workbook.xml', ContentType='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml')
    ET.SubElement(ct, 'Override', PartName='/xl/styles.xml', ContentType='application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml')
    rootrels = ET.Element('Relationships', xmlns=package)
    ET.SubElement(rootrels, 'Relationship', Id='rId1', Type=rel + '/officeDocument', Target='xl/workbook.xml')

    def xml(e):
        return ET.tostring(e, encoding='utf-8', xml_declaration=True)

    sheet_count = len(sheets)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        for i, (name, rows) in enumerate(sheets.items(), 1):
            ET.SubElement(ws, 'sheet', name=name, sheetId=str(i), attrib={f'{{{rel}}}id': f'rId{i}'})
            ET.SubElement(links, 'Relationship', Id=f'rId{i}', Type=rel + '/worksheet', Target=f'worksheets/sheet{i}.xml')
            ET.SubElement(ct, 'Override', PartName=f'/xl/worksheets/sheet{i}.xml', ContentType='application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml')

            num_cols = max((len(r) for r in rows), default=1)
            col_widths = []
            for ci in range(num_cols):
                max_w = max((_display_width(r[ci]) for r in rows if ci < len(r)), default=10)
                col_widths.append(float(max(12, min(72, max_w + 4))))

            # ECMA-376 strict child element sequence inside <worksheet>.
            sheet = ET.Element('worksheet', xmlns=ns)
            spr = ET.SubElement(sheet, 'sheetPr')
            ET.SubElement(spr, 'pageSetUpPr', fitToPage='1')
            ET.SubElement(sheet, 'dimension', ref=f'A1:{_col_letter(num_cols)}{max(len(rows), 1)}')
            views = ET.SubElement(sheet, 'sheetViews')
            view = ET.SubElement(views, 'sheetView', workbookViewId='0')
            ET.SubElement(view, 'pane', ySplit='1', topLeftCell='A2', activePane='bottomLeft', state='frozen')
            ET.SubElement(sheet, 'sheetFormatPr', defaultRowHeight='22')

            cols_el = ET.SubElement(sheet, 'cols')
            for ci, width in enumerate(col_widths, 1):
                ET.SubElement(cols_el, 'col', min=str(ci), max=str(ci), width=f'{width:.1f}', customWidth='1')

            sd = ET.SubElement(sheet, 'sheetData')
            for ri, row in enumerate(rows):
                rnum = ri + 1
                if ri == 0:
                    ht = '28'
                else:
                    max_lines = 1
                    for ci, val in enumerate(row):
                        usable_w = max(8, int(col_widths[ci]) - 3)
                        line_count = 0
                        for ln in str(val).splitlines() or ['']:
                            lw = _display_width(ln)
                            line_count += max(1, (lw + usable_w - 1) // usable_w)
                        if line_count > max_lines:
                            max_lines = line_count
                    ht = str(max(22, min(220, max_lines * 15 + 10)))
                er = ET.SubElement(sd, 'row', r=str(rnum), ht=ht, customHeight='1')
                for ci, val in enumerate(row):
                    c_ref = f'{_col_letter(ci + 1)}{rnum}'
                    style_id = _cell_style(name, ri, ci, val)
                    cell = ET.SubElement(er, 'c', r=c_ref, t='inlineStr', s=style_id)
                    text = ''.join(c for c in str(val) if c in '\n\r\t' or ord(c) >= 32)[:32767]
                    ET.SubElement(ET.SubElement(cell, 'is'), 't', {'{http://www.w3.org/XML/1998/namespace}space': 'preserve'}).text = text

            if len(rows) > 1:
                ET.SubElement(sheet, 'autoFilter', ref=f'A1:{_col_letter(num_cols)}{len(rows)}')
            ET.SubElement(sheet, 'pageMargins', left='0.5', right='0.5', top='0.6', bottom='0.6', header='0.3', footer='0.3')
            ET.SubElement(sheet, 'pageSetup', orientation='landscape', fitToWidth='1', fitToHeight='0')
            z.writestr(f'xl/worksheets/sheet{i}.xml', xml(sheet))

        ET.SubElement(links, 'Relationship', Id=f'rId{sheet_count + 1}', Type=rel + '/styles', Target='styles.xml')
        z.writestr('xl/styles.xml', _build_styles_xml())
        z.writestr('xl/workbook.xml', xml(wb))
        z.writestr('xl/_rels/workbook.xml.rels', xml(links))
        z.writestr('_rels/.rels', xml(rootrels))
        z.writestr('[Content_Types].xml', xml(ct))


def _html_badge_class(val):
    lower = str(val).strip().lower()
    if lower in PASS_TOKENS:
        return 'pill pass'
    if lower in FAIL_TOKENS:
        return 'pill fail'
    if lower in WARN_TOKENS:
        return 'pill warn'
    return None


def _render_html(data, sheets):
    cfg = data.get('planned') or {}
    obs = data.get('observed_cluster') or {}
    planned_nodes = cfg.get('nodes') or []
    ready_count = sum(1 for n in (obs.get('nodes') or []) if n.get('ready') in (True, 'True', 'true', 'passed'))
    img_items = data.get('evidence', {}).get('node-images-verify', {}).get('images', [])
    img_pass = sum(1 for i in img_items if i.get('result') == 'passed')
    acc = data.get('evidence', {}).get('cluster-verify', {})
    func_checks = list((acc.get('checks') or {}).values()) + [acc.get('cleanup', {}), acc.get('io_guard', {})]
    func_total = sum(1 for c in func_checks if isinstance(c, dict) and c)
    func_pass = sum(1 for c in func_checks if isinstance(c, dict) and c.get('status') in ('passed', 'skipped'))
    issues = data.get('issues') or []
    overall_ok = data.get('status') == 'recorded_checks_passed' and not issues

    css = """
:root { --bg:#f1f5f9; --card:#ffffff; --navy:#1e3a5f; --navy2:#2b5486; --border:#dbe3ee;
  --text:#0f172a; --muted:#475569; --pass-bg:#dcfce7; --pass-fg:#166534;
  --fail-bg:#fee2e2; --fail-fg:#991b1b; --warn-bg:#fef3c7; --warn-fg:#92400e; }
* { box-sizing:border-box; }
body { margin:0; font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); }
.wrap { max-width:1440px; margin:0 auto; padding:20px 24px 48px; }
.hero { background:linear-gradient(135deg,var(--navy),var(--navy2)); color:#fff; border-radius:14px; padding:22px 26px; box-shadow:0 8px 24px rgba(15,23,42,.12); }
.hero-top { display:flex; flex-wrap:wrap; justify-content:space-between; gap:12px; align-items:center; }
.hero h1 { margin:0; font-size:22px; font-weight:700; letter-spacing:.2px; }
.hero-meta { margin-top:8px; font-size:13px; color:#cbd5e1; display:flex; flex-wrap:wrap; gap:16px; }
.kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:14px; margin:18px 0; }
.kpi { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px 18px; }
.kpi-label { font-size:12px; color:var(--muted); margin-bottom:4px; }
.kpi-value { font-size:22px; font-weight:700; color:var(--navy); }
.kpi-sub { font-size:12px; color:var(--muted); margin-top:2px; }
.nav { position:sticky; top:0; z-index:10; background:rgba(241,245,249,.94); backdrop-filter:blur(6px);
  padding:10px 0; margin-bottom:14px; border-bottom:1px solid var(--border); display:flex; flex-wrap:wrap; gap:8px; }
.nav a { text-decoration:none; color:var(--navy); background:var(--card); border:1px solid var(--border);
  padding:5px 12px; border-radius:999px; font-size:13px; font-weight:500; }
.nav a:hover { background:var(--navy); color:#fff; border-color:var(--navy); }
.section { background:var(--card); border:1px solid var(--border); border-radius:12px; margin-bottom:18px; overflow:hidden; }
.sec-head { padding:13px 18px; background:#f8fafc; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center; }
.sec-head h2 { margin:0; font-size:16px; color:var(--navy); }
.sec-count { font-size:12px; color:var(--muted); }
.table-wrap { overflow-x:auto; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th,td { border-bottom:1px solid #e2e8f0; border-right:1px solid #eef2f7; padding:9px 12px; text-align:left; vertical-align:top; white-space:pre-wrap; overflow-wrap:anywhere; max-width:520px; }
th:last-child,td:last-child { border-right:none; }
th { background:var(--navy); color:#fff; font-weight:600; white-space:nowrap; }
tbody tr:nth-child(even) { background:#f8fafc; }
tbody tr:hover { background:#eff6ff; }
.mono { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:12px; }
.pill { display:inline-block; padding:2px 9px; border-radius:999px; font-size:12px; font-weight:600; white-space:nowrap; }
.pill.pass { background:var(--pass-bg); color:var(--pass-fg); }
.pill.fail { background:var(--fail-bg); color:var(--fail-fg); }
.pill.warn { background:var(--warn-bg); color:var(--warn-fg); }
.empty-ok { padding:16px 18px; color:var(--pass-fg); background:#f0fdf4; font-weight:500; }
@media print { .nav { display:none; } .section { break-inside:avoid; } body { background:#fff; } }
"""

    status_pill = '<span class="pill pass">recorded_checks_passed</span>' if overall_ok else f'<span class="pill warn">{html.escape(str(data.get("status", "-")))}</span>'
    nav_links = ''.join(f'<a href="#sec-{i}">{html.escape(name)}</a>' for i, name in enumerate(sheets))

    sections_html = []
    for idx, (name, rows) in enumerate(sheets.items()):
        row_count = max(0, len(rows) - 1)
        head_cells = ''.join(f'<th>{html.escape(str(h))}</th>' for h in (rows[0] if rows else []))
        if name == '待核对事项' and not issues:
            body_html = '<div class="empty-ok">✔ 所有必需阶段与受签验收证据均已核验通过，当前无待核对事项。</div>'
        else:
            tr_list = []
            for row in rows[1:]:
                tds = []
                for ci, val in enumerate(row):
                    sval = str(val)
                    badge = _html_badge_class(sval)
                    if badge is None and name == '主机清单' and ci == 15 and sval.strip().lower() in ('true', 'false'):
                        badge = 'pill pass' if sval.strip().lower() == 'true' else 'pill fail'
                    if badge:
                        cell_html = f'<span class="{badge}">{html.escape(sval)}</span>'
                    else:
                        is_mono = (sval.startswith(('sha256:', '/', '10.', '192.', '172.')) or
                                   (name == '节点镜像验收' and ci in (2, 3, 4)))
                        cls = ' class="mono"' if is_mono else ''
                        cell_html = f'<span{cls}>{html.escape(sval)}</span>' if cls else html.escape(sval)
                    tds.append(f'<td>{cell_html}</td>')
                tr_list.append('<tr>' + ''.join(tds) + '</tr>')
            body_html = (
                '<div class="table-wrap"><table>'
                f'<thead><tr>{head_cells}</tr></thead>'
                f'<tbody>{"".join(tr_list)}</tbody>'
                '</table></div>'
            )
        sections_html.append(
            f'<section class="section" id="sec-{idx}">'
            f'<div class="sec-head"><h2>{html.escape(name)}</h2><span class="sec-count">{row_count} 条记录</span></div>'
            f'{body_html}</section>'
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(str(cfg.get('cluster', 'rise')))} - 环境交付台账</title>
<style>{css}</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div class="hero-top">
      <h1>Kubernetes &amp; Harbor 交付环境台账 — {html.escape(str(cfg.get('cluster', '-')))}</h1>
      {status_pill}
    </div>
    <div class="hero-meta">
      <span>部署范围：{html.escape(str(cfg.get('scope', '-')))}</span>
      <span>计划 K8s：{html.escape(str(cfg.get('kubernetes', '-')))}</span>
      <span>实际 K8s：{html.escape(str(obs.get('version', '未采集')))}</span>
      <span>生成时间：{html.escape(_fmt_time(data.get('generated_at')))}</span>
      <span>说明：仅汇总受签阶段验收证据，不代表当前实时健康探测</span>
    </div>
  </header>
  <section class="kpis">
    <div class="kpi"><div class="kpi-label">受管节点就绪</div><div class="kpi-value">{ready_count} / {len(planned_nodes)}</div><div class="kpi-sub">API 入口：{html.escape(str(cfg.get('network', {}).get('type', '-')))}</div></div>
    <div class="kpi"><div class="kpi-label">节点镜像验收</div><div class="kpi-value">{img_pass} / {len(img_items)}</div><div class="kpi-sub">CRI 拉取与 Harbor 摘要一致</div></div>
    <div class="kpi"><div class="kpi-label">集群功能验收</div><div class="kpi-value">{func_pass} / {func_total}</div><div class="kpi-sub">验收模式：{html.escape(str(cfg.get('verification', {}).get('mode', '-')))}</div></div>
    <div class="kpi"><div class="kpi-label">待核对事项</div><div class="kpi-value">{len(issues)}</div><div class="kpi-sub">{"全部必选阶段已留痕" if not issues else "存在异常或未完成阶段"}</div></div>
  </section>
  <nav class="nav">{nav_links}</nav>
  {''.join(sections_html)}
</div>
</body>
</html>
"""


def export(data, out):
    out = Path(out)
    sheets = tables(data)
    (out / 'environment-ledger.json').write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    xlsx(out / 'environment-ledger.xlsx', sheets)
    for name, rows in sheets.items():
        with (out / (name + '.csv')).open('w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerows([[("'" + str(v)) if str(v).lstrip().startswith(('=', '+', '-', '@')) else v for v in row] for row in rows])
    (out / 'environment-ledger.html').write_text(_render_html(data, sheets), encoding='utf-8')


if __name__ == '__main__':
    cfg, state, fingerprint, output = sys.argv[1:]
    export(collect(read(cfg), Path(state), fingerprint), Path(output))
