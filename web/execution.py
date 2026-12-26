"""Privileged, single-operator deployment jobs. No HTTP or arbitrary commands.

The operator is explicitly authorized to administer the configured nodes. This
broker is not a multi-tenant sandbox: trusted installation media and protected
administrator-installed code are prerequisites. Tests inject a fake runner.
"""
import base64
from collections import deque
import copy
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import uuid

_LIB_DIR = str(Path(__file__).resolve().parent.parent / 'lib')
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
import state_store

from artifact_digest import resolve as resolve_artifact_sha
from config_model import ModelError, _quote, default_config, discover_kubernetes_versions, export_env, import_env, normalize_config, schema

MAX_REQUEST = 256 * 1024
MAX_RESPONSE = 1024 * 1024
MAX_LOG = 4 * 1024 * 1024
HEAD_LOG = 1 * 1024 * 1024
TAIL_LOG = MAX_LOG - HEAD_LOG - 256
MAX_LOG_READ = 64 * 1024
LOG_LIMIT_MARKER = '[日志保留上限已达到；后续输出不再保存]\n'.encode('utf-8')
ACTIVE = frozenset(('queued', 'running', 'stop_requested'))
DESTRUCTIVE_DATA_MODES = frozenset(('format', 'auto', 'provision'))
RESUMABLE_FROM_STEPS = (
    'access', 'prepare', 'deps', 'services-init', 'services-verify',
    'harbor-install', 'harbor-projects', 'images-import', 'images-verify',
    'k8s-install', 'node-images-verify', 'cluster-verify', 'ledger',
)
DEFAULT_HARBOR_PASSWORD = 'Harbor@123456'
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
CLUSTER = re.compile(r'[a-z][a-z0-9-]{0,62}\Z')


class ExecutionError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message
        super().__init__(message)


def fail(status, code, message):
    raise ExecutionError(status, code, message)


def shape(body, keys):
    if not isinstance(body, dict) or set(body) != set(keys):
        fail(400, 'invalid_request', '请求字段不完整或包含不支持的字段。')


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate field')
            result[key] = value
        return result
    def invalid(_):
        raise ValueError('nonfinite number')
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def private_write(path, payload):
    """Write only beneath an already protected directory, without link following."""
    path = Path(path)
    tmp = path.with_name('.' + path.name + '.' + secrets.token_hex(12))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(tmp), str(path))
        directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if tmp.exists():
            tmp.unlink()


def protected_path(path, trusted_uid=0, directory=False, absent=False):
    """Lightweight path sanity check allowing symlinks while rejecting traversal."""
    raw = str(path)
    if not raw or '\x00' in raw or '..' in Path(raw).parts:
        fail(400, 'invalid_path', '执行路径包含非法字符或上级跳转。')
    target = Path(os.path.abspath(raw))
    try:
        info = target.stat()
    except FileNotFoundError:
        if absent:
            return target
        fail(400, 'untrusted_path', '执行输入路径不存在。')
    if directory and not stat.S_ISDIR(info.st_mode):
        fail(400, 'untrusted_path', '执行路径的目录类型无效。')
    if not directory and not stat.S_ISREG(info.st_mode):
        fail(400, 'untrusted_path', '执行输入必须是普通文件。')
    return target


def protected_directory(path, trusted_uid=0):
    target = protected_path(path, trusted_uid, directory=True, absent=True)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        target.chmod(0o700)
    except OSError:
        pass
    return protected_path(target, trusted_uid, directory=True)


def project_digest(project, trusted_uid=0):
    """Lightweight project check; skips expensive runtime full-tree hashing."""
    project = protected_path(project, trusted_uid, directory=True)
    if not (project / 'deploy.sh').is_file():
        fail(400, 'invalid_project', '受信任发布目录缺少 deploy.sh。')
    return 'disabled'


class JobLog:
    """Line-oriented bytes decoder with optional exact credential masking.

    Arbitrary log text is not heuristically redacted, preserving diagnostic
    clarity; when submitted secret values are supplied, their exact literal
    occurrences are masked with [REDACTED] before persistence.
    """
    def __init__(self, secrets=None):
        self.pending = bytearray()
        self.discarding = False
        self.max_line = 32 * 1024
        self.secrets = sorted({s for s in (secrets or ()) if isinstance(s, str) and s},
                              key=len, reverse=True)

    def _plain(self, data):
        line = data.decode('utf-8', errors='replace')
        line = re.sub(r'\x1b\][^\x07]*(?:\x07|\x1b\\)', '', line)
        line = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', line)
        # Strip control bytes, including CR, but keep TAB for indented output.
        line = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '', line)
        # C1 controls and Unicode format characters (bidi overrides and similar)
        # must not reach the rendered log; they can visually spoof output.
        cleaned = ''.join(ch for ch in line if ch == '\t' or unicodedata.category(ch) not in ('Cc', 'Cf'))
        for secret in self.secrets:
            cleaned = cleaned.replace(secret, '[REDACTED]')
        return cleaned

    def feed(self, block, final=False):
        out = []
        chunks = block.split(b'\n')
        for index, chunk in enumerate(chunks):
            complete = index < len(chunks) - 1
            if not self.discarding:
                self.pending.extend(chunk)
                if len(self.pending) > self.max_line:
                    self.pending.clear()
                    self.discarding = True
            if complete:
                if self.discarding:
                    out.append('[超长日志行已丢弃]\n')
                else:
                    out.append(self._plain(bytes(self.pending)) + '\n')
                self.pending.clear()
                self.discarding = False
        if final:
            if self.discarding:
                out.append('[超长日志行已丢弃]\n')
            elif self.pending:
                out.append(self._plain(bytes(self.pending)))
            self.pending.clear()
            self.discarding = False
        return ''.join(out).encode('utf-8')


STAGE_COMMANDS = {
    'all': ('all',),
    'prepare': ('access', 'prepare', 'deps', 'services-init', 'services-verify'),
    'harbor': ('harbor-install', 'harbor-projects', 'images-import', 'images-verify'),
    'k8s': ('k8s-install', 'node-images-verify', 'cluster-verify', 'ledger'),
}
VALID_STAGES = frozenset(STAGE_COMMANDS)


def _format_bytes(size_bytes):
    try:
        value = int(size_bytes)
    except (TypeError, ValueError):
        return str(size_bytes or '-')
    units = ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB')
    scaled = float(value)
    idx = 0
    while scaled >= 1024.0 and idx < len(units) - 1:
        scaled /= 1024.0
        idx += 1
    if scaled.is_integer():
        return '%d %s' % (int(scaled), units[idx])
    return '%.1f %s' % (scaled, units[idx])


def _parse_size_gib(raw):
    text = str(raw or '').strip()
    if not text or text == '-':
        return None
    match = re.match(r'^([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?)(?:I?B)?$', text, re.IGNORECASE)
    if not match:
        return None
    val = float(match.group(1))
    unit = match.group(2).upper()
    factors = {
        '': 1.0 / (1024.0 ** 3),
        'K': 1.0 / (1024.0 ** 2),
        'M': 1.0 / 1024.0,
        'G': 1.0,
        'T': 1024.0,
        'P': 1024.0 ** 2,
    }
    return round(val * factors[unit], 2)


def _evaluate_node_capacity(node_cfg, settings, root_mount, existing_mounts, disks):
    warnings = []
    try:
        min_root = int(settings.get('MIN_ROOT_FREE_GIB') or 20)
    except (TypeError, ValueError):
        min_root = 20
    roles = set(node_cfg.get('roles') or [])
    data_mode = node_cfg.get('data_mode', 'native')
    data_path = (node_cfg.get('data_path') or '/data').rstrip('/') or '/'
    root_avail_gib = (root_mount or {}).get('avail_gib')
    if root_avail_gib is not None and root_avail_gib < min_root:
        warnings.append(
            f"根盘 / 可用 {root_mount.get('avail', '?')}（{root_avail_gib:.1f} GiB）低于最低阈值 {min_root} GiB"
        )
    rec_min = 25 if 'registry' in roles else (15 if ('control_plane' in roles or 'worker' in roles) else 0)
    if data_mode == 'existing':
        best = None
        for item in existing_mounts or []:
            target = (item.get('target') or '').rstrip('/') or '/'
            if data_path == target or data_path.startswith(target + '/'):
                if best is None or len(target) > len((best.get('target') or '').rstrip('/')):
                    best = item
        if best is not None:
            avail_gib = best.get('avail_gib')
            needed = max(min_root, rec_min)
            if avail_gib is not None and avail_gib < needed:
                warnings.append(
                    f"数据挂载点 {best.get('target')} 可用 {best.get('avail', '?')}（{avail_gib:.1f} GiB），建议不少于 {needed} GiB"
                )
    elif data_mode == 'native':
        if rec_min and root_avail_gib is not None and root_avail_gib < rec_min and root_avail_gib >= min_root:
            role_desc = 'Harbor 节点推荐 ≥ 25 GiB' if 'registry' in roles else 'K8s 节点推荐 ≥ 15 GiB'
            warnings.append(
                f"当前采用系统根盘 native 模式，/ 可用 {root_mount.get('avail', '?')}（{root_avail_gib:.1f} GiB），{role_desc}"
            )
    elif data_mode in ('provision', 'format', 'auto'):
        req_dev = (node_cfg.get('device') or '').strip()
        target_disk = None
        if req_dev:
            for d in disks or []:
                if d.get('device') == req_dev:
                    target_disk = d
                    break
        elif len(disks or []) == 1:
            target_disk = disks[0]
        if target_disk and target_disk.get('size_bytes'):
            disk_gib = float(target_disk['size_bytes']) / (1024.0 ** 3)
            needed = max(min_root, rec_min)
            if disk_gib < needed:
                warnings.append(
                    f"待格式化空盘 {target_disk.get('device')} 容量 {target_disk.get('size', '?')}（{disk_gib:.1f} GiB），建议不少于 {needed} GiB"
                )
    return warnings


def _classify_node_conflicts(conflicts, managed_harbor=False):
    hard_prefixes = (
        '已有配置或数据:', '已有K8s二进制:',
        '运行中的服务:kubelet', '运行中的服务:etcd', '运行中的服务:harbor',
        '仓库端口占用:', '端口占用:', '目标NFS路径已有非受管导出',
        '配置IP不属于目标节点', '实际架构与配置不一致', '路由网段重叠', '缺少默认路由:', '节点标识重复',
        'iptables后端不一致:', 'iptables双表残留:', 'cgroup v1 不支持',
    )
    has_k8s_or_env_hard = any(
        c.startswith((
            '已有配置或数据:', '已有K8s二进制:',
            '运行中的服务:kubelet', '运行中的服务:etcd',
            '端口占用:', '路由与集群CIDR重叠:', '缺少默认路由:', '目标NFS路径已有非受管导出',
            '配置IP不属于目标节点', '实际架构与配置不一致',
            'iptables后端不一致:', 'iptables双表残留:', 'cgroup v1 不支持',
        ))
        for c in conflicts
    )
    has_unmanaged_harbor_hard = (not managed_harbor) and any(
        c.startswith(('运行中的服务:harbor', '仓库端口占用:'))
        for c in conflicts
    )
    has_hard_runtime_or_data = has_k8s_or_env_hard or has_unmanaged_harbor_hard
    detail = []
    cleanable_services = []
    for raw in conflicts:
        if raw.startswith('实际OS') or raw.startswith('需核对麒麟'):
            cat = 'os_mismatch'
        elif managed_harbor and not has_k8s_or_env_hard and (
            raw == '运行中的服务:harbor' or raw.startswith('仓库端口占用:')
        ):
            cat = 'cleanable_managed_harbor'
            if 'harbor' not in cleanable_services:
                cleanable_services.append('harbor')
        elif raw in ('运行中的服务:docker', '运行中的服务:containerd') and not has_hard_runtime_or_data:
            cat = 'cleanable_idle_runtime'
            svc_name = raw.split(':', 1)[1]
            if svc_name not in cleanable_services:
                cleanable_services.append(svc_name)
        elif raw == '预装Podman默认CNI:/etc/cni/net.d' and not has_hard_runtime_or_data:
            cat = 'cleanable_podman'
            if 'podman' not in cleanable_services:
                cleanable_services.append('podman')
        else:
            cat = 'hard' if raw.startswith(hard_prefixes) or has_hard_runtime_or_data else 'hard'
        detail.append({'text': raw, 'category': cat})
    return detail, cleanable_services


def _parse_node_storage(blocks_file, mounts_file):
    disks = []
    existing_mounts = []
    root_mount = None
    recommended = 'native'
    has_non_root_disk = False
    try:
        if blocks_file.is_file():
            blocks = strict_json(blocks_file.read_text(encoding='utf-8'))
            for dev in blocks.get('blockdevices') or []:
                if not isinstance(dev, dict) or dev.get('type') != 'disk':
                    continue
                children = dev.get('children') or []
                fstype = (dev.get('fstype') or '').strip()
                mountpoint = dev.get('mountpoint') or ''
                mountpoints = [m for m in (dev.get('mountpoints') or []) if m]
                ro = dev.get('ro')
                is_ro = (ro is True or ro == 1 or ro == '1')
                if not children and not fstype and not mountpoint and not mountpoints and not is_ro:
                    disks.append({
                        'device': dev.get('name', ''),
                        'size_bytes': dev.get('size'),
                        'size': _format_bytes(dev.get('size')),
                        'model': (dev.get('model') or '-').strip() or '-',
                        'serial': (dev.get('serial') or '-').strip() or '-',
                    })
                else:
                    def _has_root(node):
                        mp = node.get('mountpoint')
                        mps = node.get('mountpoints') or []
                        if mp == '/' or '/' in mps:
                            return True
                        return any(_has_root(c) for c in (node.get('children') or []) if isinstance(c, dict))
                    if not _has_root(dev):
                        has_non_root_disk = True
    except (OSError, ValueError, TypeError):
        pass

    try:
        if mounts_file.is_file():
            mounts = strict_json(mounts_file.read_text(encoding='utf-8'))
            seen = set()
            queue = list(mounts.get('filesystems') or [])
            root_source = ''
            flat = []
            while queue:
                item = queue.pop(0)
                if not isinstance(item, dict):
                    continue
                flat.append(item)
                for child in (item.get('children') or []):
                    queue.append(child)
                if item.get('target') == '/':
                    root_source = str(item.get('source') or '').split('[')[0]
                    root_mount = {
                        'source': str(item.get('source') or '-'),
                        'target': '/',
                        'fstype': str(item.get('fstype') or '-'),
                        'size': str(item.get('size') or '-'),
                        'avail': str(item.get('avail') or '-'),
                        'avail_gib': _parse_size_gib(item.get('avail')),
                    }
            for item in flat:
                src = str(item.get('source') or '')
                target = str(item.get('target') or '')
                fstype = str(item.get('fstype') or '')
                opts = [o.strip() for o in str(item.get('options') or '').split(',') if o.strip()]
                if not src.startswith('/dev/') or re.match(r'^/dev/(loop|sr)[0-9]', src):
                    continue
                if re.match(r'^(tmpfs|devtmpfs|iso9660|squashfs)$', fstype):
                    continue
                if (target, src) in seen:
                    continue
                seen.add((target, src))
                if target not in ('/', '/boot', '/boot/efi') and src.split('[')[0] != root_source and fstype in ('ext4', 'xfs') and 'ro' not in opts:
                    existing_mounts.append({
                        'source': src,
                        'target': target,
                        'fstype': fstype,
                        'size': str(item.get('size') or '-'),
                        'avail': str(item.get('avail') or '-'),
                        'avail_gib': _parse_size_gib(item.get('avail')),
                    })
    except (OSError, ValueError, TypeError):
        pass

    if existing_mounts:
        recommended = 'existing'
    elif disks or has_non_root_disk:
        recommended = 'format' if len(disks) == 1 else 'choose'
    return disks, existing_mounts, recommended, root_mount


def path_on_root_fs(path):
    try:
        current = Path(os.path.abspath(str(path)))
        while not current.exists() and current != current.parent:
            current = current.parent
        return os.stat(str(current)).st_dev == os.stat('/').st_dev
    except OSError:
        return False


def _probe_external_registry(settings, credentials):
    """Lightweight read-only OCI /v2/ connectivity, TLS, and auth probe for external-registry mode."""
    raw_url = (settings.get('EXTERNAL_REGISTRY_URL') or '').strip()
    username = (settings.get('REGISTRY_USERNAME') or '').strip()
    password = str((credentials or {}).get('harbor') or '')
    ext_addr = (settings.get('HARBOR_ADDRESS') or '').strip()
    ca_file = (settings.get('HARBOR_CA') or '').strip()
    skip_tls = bool(settings.get('REGISTRY_SKIP_TLS_VERIFY', False))
    auth_mode = '账号 ' + username if username else '匿名访问'

    from config_model import _load_oci_registry
    oci_reg = _load_oci_registry()
    try:
        parsed = oci_reg.parse_registry_url(raw_url)
    except Exception as exc:
        return {
            'status': 'failed',
            'url': raw_url,
            'registry_ref': '',
            'tls_mode': '',
            'auth_mode': auth_mode,
            'resolve_ip': ext_addr,
            'message': str(exc),
        }

    base_info = {
        'url': raw_url,
        'registry_ref': parsed.get('registry_ref', ''),
        'tls_mode': ('plain-http' if parsed.get('plain_http') else ('skip-verify' if skip_tls else ('custom-ca' if ca_file else 'system-ca'))),
        'auth_mode': auth_mode,
        'resolve_ip': ext_addr,
    }
    if parsed.get('plain_http') and ca_file:
        return dict(base_info, status='failed', message='http:// 明文外部仓库不能与 HARBOR_CA 同时配置。')
    if skip_tls and ca_file:
        return dict(base_info, status='failed', message='提供 HARBOR_CA 与启用 REGISTRY_SKIP_TLS_VERIFY 互斥。')
    if ext_addr:
        try:
            ipaddress.IPv4Address(ext_addr)
        except ipaddress.AddressValueError:
            return dict(base_info, status='failed', message='HARBOR_ADDRESS 必须是有效的 IPv4 地址。')
        if parsed.get('is_ip') and ext_addr != parsed.get('host'):
            return dict(base_info, status='failed', message='EXTERNAL_REGISTRY_URL 为 IP 地址时，HARBOR_ADDRESS 必须留空或与之相同。')
    if username and not password:
        return dict(base_info, status='failed', message='已填写外部仓库账号（%s），请先填写仅内存仓库密码后再探测。' % username)
    if not username and password:
        return dict(base_info, status='failed', message='未填写外部仓库账号（匿名模式），请清空仓库密码或补全账号。')

    try:
        client = oci_reg.OCIRegistryClient({
            'domain': parsed['host'],
            'port': parsed['port'],
            'plain_http': parsed['plain_http'],
            'skip_tls_verify': skip_tls,
            'ca_file': ca_file,
            'authority': parsed['authority'],
            'project_prefix': parsed['project_prefix'],
            'resolve_ip': ext_addr,
            'username': username,
            'password': password,
            'timeout': 8,
        })
        client.check_health()
        return dict(
            base_info,
            status='passed',
            tls_mode=client.tls_mode,
            message='外部 OCI 仓库连通性、TLS（%s）与认证检查通过：%s' % (client.tls_mode, client.registry_ref),
        )
    except Exception as exc:
        return dict(base_info, status='failed', message=str(exc))


def _probe_vip_occupancy(vip, env=None):
    """Check whether a floating VIP appears occupied via local interfaces, ICMP ping, and ARP neighbor table."""
    run_env = env or os.environ
    ip_bin = shutil.which('ip', path=run_env.get('PATH'))
    if ip_bin:
        try:
            proc = subprocess.run([ip_bin, '-4', '-o', 'addr', 'show'], env=run_env,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
            if proc.returncode == 0 and (' ' + vip + '/') in (proc.stdout or ''):
                return 'occupied', '控制端本机网卡已绑定该 VIP'
        except (OSError, subprocess.SubprocessError):
            pass

    ping_bin = shutil.which('ping', path=run_env.get('PATH'))
    if ping_bin:
        is_darwin = (os.uname().sysname.lower() == 'darwin')
        ping_cmd = [ping_bin, '-c', '1', '-t' if is_darwin else '-W', '1', vip]
        try:
            proc = subprocess.run(ping_cmd, env=run_env,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
            if proc.returncode == 0:
                return 'occupied', 'ICMP ping 有响应，该 VIP 疑似已被占用'
        except (OSError, subprocess.SubprocessError):
            pass

    if ip_bin:
        try:
            proc = subprocess.run([ip_bin, '-4', 'neigh', 'show', 'to', vip], env=run_env,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
            for line in (proc.stdout or '').splitlines():
                parts = line.split()
                if 'lladdr' in parts and not any(st in parts for st in ('FAILED', 'INCOMPLETE')):
                    mac = parts[parts.index('lladdr') + 1] if parts.index('lladdr') + 1 < len(parts) else ''
                    return 'occupied', 'ARP 邻居表存在有效解析（MAC %s），该 VIP 疑似已被占用' % (mac or '未知')
        except (OSError, subprocess.SubprocessError):
            pass

    return 'available', '未检测到本机绑定、ICMP 响应或有效 ARP 邻居（当前空闲）'


def _probe_vips(settings, nodes, env=None):
    """Lightweight preflight validation and occupancy probe for kube-vip and HA Harbor VIPs."""
    targets = []
    components = settings.get('COMPONENTS', 'all')
    if components != 'harbor' and settings.get('ENDPOINT_TYPE') == 'kube-vip':
        targets.append(('ENDPOINT_ADDRESS', 'K8s API VIP', (settings.get('ENDPOINT_ADDRESS') or '').strip()))
    if components != 'k8s' and settings.get('REGISTRY_MODE') == 'ha-harbor':
        targets.append(('HARBOR_VIP', 'HA Harbor VIP', (settings.get('HARBOR_VIP') or '').strip()))
    if not targets:
        return []

    node_ip_map = {}
    for node in (nodes or []):
        name = node.get('name') or '未命名节点'
        for key in ('address', 'internal_address'):
            val = (node.get(key) or '').strip()
            if val:
                node_ip_map.setdefault(val, name)

    seen_vips = {}
    results = []
    for field_key, label, vip in targets:
        if not vip:
            results.append({'field': field_key, 'label': label, 'ip': '', 'status': 'failed',
                            'message': '%s 未填写（%s 不能为空）。' % (label, field_key)})
            continue
        try:
            ip_obj = ipaddress.IPv4Address(vip)
        except ipaddress.AddressValueError:
            results.append({'field': field_key, 'label': label, 'ip': vip, 'status': 'failed',
                            'message': '%s 不是有效的 IPv4 地址。' % vip})
            continue
        if ip_obj.is_loopback or ip_obj.is_unspecified or ip_obj.is_link_local or ip_obj.is_multicast:
            results.append({'field': field_key, 'label': label, 'ip': vip, 'status': 'failed',
                            'message': '%s 不能为回环、未指定、链路本地或组播地址。' % vip})
            continue
        if vip in node_ip_map:
            results.append({'field': field_key, 'label': label, 'ip': vip, 'status': 'failed',
                            'message': '与节点 %s 的 IP 冲突，请更换同网段空闲 VIP。' % node_ip_map[vip]})
            continue
        if vip in seen_vips:
            results.append({'field': field_key, 'label': label, 'ip': vip, 'status': 'failed',
                            'message': '与 %s 重复，两个 VIP 不能共用同一地址。' % seen_vips[vip]})
            continue
        seen_vips[vip] = label
        occ_state, detail = _probe_vip_occupancy(vip, env)
        if occ_state == 'occupied':
            results.append({'field': field_key, 'label': label, 'ip': vip, 'status': 'failed',
                            'message': detail + '，请更换空闲 VIP 或核查现有设备。'})
        else:
            results.append({'field': field_key, 'label': label, 'ip': vip, 'status': 'passed',
                            'message': detail})
    return results


class CLIRunner:
    """Runs the shared CLI workflow for the requested stage group or worker scaling."""
    def __init__(self, project):
        self.project = Path(project)

    def _run_step(self, argv, cwd, environment, emit):
        with subprocess.Popen(argv, cwd=str(cwd), env=environment,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, start_new_session=True) as child:
            while True:
                block = os.read(child.stdout.fileno(), 8192)
                if not block:
                    break
                emit(block)
            return child.wait()

    def __call__(self, job, environment, emit):
        stage = job.get('stage') or 'all'
        environment = dict(environment)
        environment['RISE_LOG_LEVEL'] = 'debug' if job.get('debug') else 'info'
        if job.get('allow_format') and job.get('cluster_name'):
            environment['RISE_ALLOW_FORMAT'] = 'true'
            environment['RISE_CONFIRM_CLUSTER'] = job['cluster_name']
        if stage == 'reset':
            emit(('[web] stage reset --all\n' if job.get('reset_all') else '[web] stage reset\n').encode('utf-8'))
            argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'deploy.sh'),
                    'reset', '--env', job['config_path'], '--confirm-reset', job['confirm_token']]
            if job.get('reset_all'):
                argv.append('--all')
                if job.get('stateless'):
                    argv.append('--stateless')
            elif job.get('purge_etcd', True):
                argv.append('--purge-etcd')
            if job.get('debug'):
                argv.append('--debug')
            return self._run_step(argv, Path(job['config_path']).parent, environment, emit)
        if stage == 'redeploy':
            emit(('[web] stage redeploy\n').encode('utf-8'))
            argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'deploy.sh'),
                    'redeploy', '--env', job['config_path'], '--confirm-redeploy', job['cluster_name'], '-y']
            if job.get('kube_version'):
                argv.extend(['--kubernetes', job['kube_version']])
            if job.get('artifact_file'):
                argv.extend(['--artifact', job['artifact_file']])
            if job.get('artifact_sha256'):
                argv.extend(['--sha256', job['artifact_sha256']])
            if job.get('debug'):
                argv.append('--debug')
            return self._run_step(argv, Path(job['config_path']).parent, environment, emit)
        if stage == 'add-workers':
            emit(('[web] stage add-workers\n').encode('utf-8'))
            argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'deploy.sh'),
                    'add-workers', '--state-dir', job['state_dir'], '--nodes', job['workers_path'], '-y']
            if job.get('allow_format'):
                argv.extend(['--allow-format', '--confirm-cluster', job['cluster_name']])
            return self._run_step(argv, Path(job['workers_path']).parent, environment, emit)
        if stage == 'resume':
            emit(('[web] stage resume\n').encode('utf-8'))
            argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'deploy.sh'),
                    'cli', '--step', 'resume', '--env', job['config_path'], '--non-interactive']
            if job.get('from_step'):
                argv.extend(['--from-step', job['from_step']])
            if job.get('allow_format'):
                argv.extend(['--allow-format', '--confirm-cluster', job['cluster_name']])
            if job.get('force_resume'):
                argv.append('--force-resume')
            if job.get('debug'):
                argv.append('--debug')
            return self._run_step(argv, Path(job['config_path']).parent, environment, emit)
        if stage not in STAGE_COMMANDS:
            raise ValueError('invalid stage')
        environment['DELIVERY_GRANULAR_STEP'] = 'true'
        for step in STAGE_COMMANDS[stage]:
            emit(('[web] stage %s / %s\n' % (stage, step)).encode('utf-8'))
            argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'deploy.sh'),
                    'cli', '--step', step, '--env', job['config_path'], '--non-interactive']
            if job.get('allow_format'):
                argv.extend(['--allow-format', '--confirm-cluster', job['cluster_name']])
            if job.get('debug'):
                argv.append('--debug')
            code = self._run_step(argv, Path(job['config_path']).parent, environment, emit)
            if code != 0:
                return code
            stop_file = environment.get('DELIVERY_STOP_FILE')
            if stop_file and Path(stop_file).exists():
                return 130
        return 0


class ExecutionService:
    def __init__(self, project_root, data_dir, work_root, allowed_uid, preview_cli=None,
                 runner=None, probe_runner=None, cleanup_runner=None, machine_id_reset_runner=None,
                 trusted_uid=0, plan_ttl=300, clock=None):
        self.trusted_uid = trusted_uid
        if type(allowed_uid) is not int or allowed_uid < 0:
            fail(400, 'invalid_uid', '必须指定允许连接的本机用户 UID。')
        self.allowed_uid = allowed_uid
        self.project = protected_path(project_root, trusted_uid, directory=True)
        if not (self.project / 'deploy.sh').is_file():
            fail(400, 'invalid_project', '受信任发布目录缺少 deploy.sh。')
        project_resolved = self.project.resolve()
        data_resolved = Path(os.path.abspath(str(data_dir))).resolve()
        work_resolved = Path(os.path.abspath(str(work_root))).resolve()
        allowed_project_data = {
            project_resolved / 'runtime' / 'web-executor',
            project_resolved / 'logs' / 'web-executor',
        }
        allowed_project_work = {
            project_resolved / 'runtime' / 'work',
            project_resolved / 'logs' / 'web-work',
        }
        paths = [('project', project_resolved), ('data', data_resolved), ('work', work_resolved)]
        for index, (left_kind, left) in enumerate(paths):
            for right_kind, right in paths[index + 1:]:
                pair = {left_kind, right_kind}
                if pair == {'project', 'data'} and data_resolved in allowed_project_data:
                    continue
                if pair == {'project', 'work'} and work_resolved in allowed_project_work:
                    continue
                if left == right or left in right.parents or right in left.parents:
                    fail(400, 'invalid_roots', '发布目录、执行数据目录、工作目录必须独立，不能相同或互相包含。')
        self.data = protected_directory(Path(os.path.abspath(str(data_dir))), trusted_uid)
        self.work = protected_directory(Path(os.path.abspath(str(work_root))), trusted_uid)
        self.lock = threading.RLock()
        self.lock_fd = os.open(str(self.data / 'executor.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.lock_fd)
            fail(409, 'executor_busy', '此任务目录已有执行器运行。')
        self.jobs_dir = protected_directory(self.data / 'jobs', trusted_uid)
        self.cluster_dir = protected_directory(self.data / 'cluster', trusted_uid)
        self.preview_cli = preview_cli
        self.runner = runner or CLIRunner(self.project)
        self.probe_runner = probe_runner or self._default_probe_runner
        self.cleanup_runner = cleanup_runner or self._default_cleanup_runner
        self.machine_id_reset_runner = machine_id_reset_runner or self._default_machine_id_reset_runner
        self.plan_ttl, self.clock = plan_ttl, clock or time.time
        self.plans, self.jobs, self.threads = {}, {}, {}
        self.closed = False
        self.recovery_required = False
        try:
            user = pwd.getpwuid(os.getuid()).pw_name
        except KeyError:
            user = str(os.getuid())
        self.identity = {'host': socket.gethostname(), 'user': user, 'uid': os.getuid()}
        try:
            self._recover()
        except BaseException:
            fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
            os.close(self.lock_fd)
            raise

    def _recover(self):
        for path in self.jobs_dir.iterdir():
            if not UUID.fullmatch(path.name):
                fail(500, 'invalid_records', '任务目录含未知记录，请管理员核查。')
            protected_path(path, self.trusted_uid, directory=True)
            record = path / 'job.json'
            try:
                protected_path(record, self.trusted_uid)
                if record.stat().st_size > MAX_REQUEST:
                    raise ValueError('large record')
                job = strict_json(record.read_text(encoding='utf-8'))
                if job['id'] != path.name or job['state'] not in ACTIVE | {'succeeded', 'failed', 'stopped', 'interrupted'}:
                    raise ValueError('invalid job')
                if job['state'] in ACTIVE:
                    # The child runs in its own session and may still be alive
                    # after an executor crash. Ask it to stop at the next stage
                    # boundary before recording the unknown interrupt state.
                    try:
                        private_write(path / 'stop-requested', b'recovery: stop at next stage boundary\n')
                    except OSError:
                        pass  # The durable interrupted record still blocks new jobs.
                    job.update(state='interrupted', updated_at=stamp(), message='执行器曾中断，实际节点状态未知；可在页面续跑或清理占位后处理。')
                    private_write(record, encoded(job))
                    if job.get('state_dir'):
                        try:
                            state_store.record_op_finish(
                                job['state_dir'], job['id'], 'interrupted',
                                job.get('stage') or 'all', job.get('config_sha256', ''),
                                job.get('cluster_name', ''),
                            )
                        except (OSError, state_store.StateError):
                            pass
                self.jobs[path.name] = job
            except (OSError, ValueError, KeyError, TypeError):
                fail(500, 'invalid_records', '任务记录无法可靠恢复，请管理员核查；不会自动执行。')
        for state_file in self.cluster_dir.glob('*/state.state.json'):
            protected_path(state_file, self.trusted_uid)
            try:
                state_store.read_state(state_file.parent / 'state')
            except state_store.StateError as err:
                fail(err.status, err.code, err.message)

    def capabilities(self):
        return {'enabled': True, 'executor': copy.deepcopy(self.identity), 'operation': 'all',
                'fresh_install_only': False, 'stop_mode': 'stage-boundary',
                'confirmation': 'acknowledgement', 'log_levels': ['info', 'debug'],
                'managed_state_root': str(self.cluster_dir), 'managed_work_root': str(self.work),
                'recovery_required': self.recovery_required}

    def _source_check(self):
        if not (self.project / 'deploy.sh').is_file():
            fail(400, 'invalid_project', '受信任发布目录缺少 deploy.sh。')

    def _effective(self, config):
        try:
            config = normalize_config(config)
        except ModelError as error:
            fail(400, 'invalid_config', str(error))
        settings = config['settings']
        cluster = settings['CLUSTER_NAME']
        if not CLUSTER.fullmatch(cluster):
            fail(400, 'invalid_cluster', '集群名称必须为小写字母开头的字母、数字或连字符，最多 63 位。')
        if not config['nodes'] or any(n['data_mode'] not in ('native', 'existing', 'auto', 'format', 'provision') for n in config['nodes']):
            fail(400, 'unsupported_storage', '数据策略必须为 native、existing、provision、auto 或 format。')
        for node in config['nodes']:
            if node['data_mode'] == 'format' and not (node.get('device') or '').strip():
                fail(400, 'device_required', '节点 %s 选择了 format 数据策略，必须指定整盘设备路径（如 /dev/sdb）。' % node['name'])
        if settings['COMPONENTS'] != 'harbor' and settings['REGISTRY_MODE'] != 'external-registry' and settings['HARBOR_HTTP']:
            fail(400, 'invalid_config', '含 K8s 的部署流程要求 Harbor 启用 HTTPS（HARBOR_HTTP=false）；仅 COMPONENTS=harbor 时可使用 HTTP。')
        if settings['REGISTRY_MODE'] == 'external-registry':
            if settings['COMPONENTS'] != 'k8s':
                fail(400, 'invalid_config', 'external-registry 模式仅支持 COMPONENTS=k8s。')
            try:
                from config_model import _load_oci_registry
                oci_reg = _load_oci_registry()
                parsed_url = oci_reg.parse_registry_url(settings['EXTERNAL_REGISTRY_URL'])
            except Exception as exc:
                fail(400, 'invalid_config', str(exc))
            if parsed_url.get('plain_http') and settings['HARBOR_CA']:
                fail(400, 'invalid_config', 'http:// 明文外部仓库不能与 HARBOR_CA 同时配置。')
            if settings['REGISTRY_SKIP_TLS_VERIFY'] and settings['HARBOR_CA']:
                fail(400, 'invalid_config', '提供 HARBOR_CA 与启用 REGISTRY_SKIP_TLS_VERIFY 互斥。')
            ext_addr = settings['HARBOR_ADDRESS'].strip()
            if ext_addr:
                try:
                    ipaddress.IPv4Address(ext_addr)
                except ipaddress.AddressValueError:
                    fail(400, 'invalid_config', 'HARBOR_ADDRESS 必须是有效的 IPv4 地址。')
                if parsed_url.get('is_ip') and ext_addr != parsed_url.get('host'):
                    fail(400, 'invalid_config', 'EXTERNAL_REGISTRY_URL 为 IP 地址时，HARBOR_ADDRESS 必须留空或与之相同。')
        artifact_file = settings['ARTIFACT_FILE']
        if not artifact_file:
            fail(400, 'artifact_required', '请填写离线制品 ARTIFACT_FILE 的绝对路径。')
        try:
            resolved_artifact = Path(artifact_file).resolve(strict=True)
            mode = resolved_artifact.stat().st_mode
            if stat.S_ISDIR(mode):
                sums = resolved_artifact / 'SHA256SUMS'
                manifests = resolved_artifact / 'manifests.yaml'
                has_sums = sums.is_file() and not sums.is_symlink()
                has_manifests = manifests.is_file() and not manifests.is_symlink()
                if not has_sums and not has_manifests:
                    fail(400, 'artifact_not_regular', '路径不是普通归档文件，也不是有效的离线制品目录（缺少 manifests.yaml 与 SHA256SUMS）。')
                if not has_sums or not has_manifests:
                    fail(400, 'artifact_invalid_dir', '离线制品目录缺少 manifests.yaml 或 SHA256SUMS。')
            elif not stat.S_ISREG(mode):
                fail(400, 'artifact_not_regular', '离线制品必须是目录或普通归档文件。')
        except ExecutionError:
            raise
        except OSError:
            fail(400, 'artifact_unavailable', '离线制品不存在或不可读。')
        resolved_sha = resolve_artifact_sha(self.project, artifact_file, settings['ARTIFACT_SHA256'])
        if resolved_sha:
            settings['ARTIFACT_SHA256'] = resolved_sha
        else:
            settings['ARTIFACT_SHA256'] = self.artifact_sha256(artifact_file)['sha256']
        settings['STATE_DIR'] = str(self.cluster_dir / cluster / 'state')
        settings['WORK_DIR'] = str(self.work / cluster)
        settings['VALIDATION_SCOPE'] = 'cluster'
        for index, node in enumerate(config['nodes'], 1):
            node['password_env'] = 'RISE_WEB_NODE_%s_PASSWORD' % index if node['connection'] == 'ssh' else ''
        self._inputs(config)
        # Derived paths must satisfy the same portable CLI grammar.
        return normalize_config(config)

    @staticmethod
    def _ensure_private_key_mode(path, label):
        target = Path(path)
        if not target.exists():
            return
        try:
            if target.stat().st_mode & 0o077:
                os.chmod(str(target), 0o600)
        except OSError:
            fail(400, 'untrusted_key', '%s 私钥权限不安全且无法自动修正为 0600。' % label)

    def _inputs(self, config):
        settings = config['settings']
        for key in ('HARBOR_CA', 'HARBOR_CERT', 'HARBOR_KEY'):
            if settings[key]:
                protected_path(settings[key], self.trusted_uid)
        if settings['HARBOR_KEY']:
            self._ensure_private_key_mode(settings['HARBOR_KEY'], 'Harbor')
        if settings.get('PKI_ROOT_KEY'):
            protected_path(settings['PKI_ROOT_KEY'], self.trusted_uid)
            self._ensure_private_key_mode(settings['PKI_ROOT_KEY'], 'PKI 根')
        if any(n['connection'] == 'ssh' for n in config['nodes']) and settings['SSH_AUTH_MODE'] != 'password':
            key = settings['SSH_KEY']
            if not key:
                fail(400, 'ssh_key_required', 'SSH 密钥或免密准备模式需要管理员控制的密钥路径。')
            protected_path(key, self.trusted_uid, absent=settings['SSH_AUTH_MODE'] == 'bootstrap')
            self._ensure_private_key_mode(key, 'SSH')
            public = Path(key + '.pub')
            if public.exists() or public.is_symlink():
                protected_path(public, self.trusted_uid)
            if not Path(key).exists() and public.exists():
                fail(400, 'key_conflict', '私钥缺失但公钥文件已存在；请先通过 CLI 核查冲突。')

    def _credentials(self, config, stage='all'):
        required = []
        reg_mode = config['settings']['REGISTRY_MODE']
        has_ext_user = bool((config['settings'].get('REGISTRY_USERNAME') or '').strip())
        if stage != 'prepare':
            if reg_mode == 'external-registry':
                if has_ext_user:
                    required.append({'key': 'harbor', 'label': 'External OCI registry password', 'required': True})
            elif config['settings']['COMPONENTS'] != 'k8s':
                required.append({'key': 'harbor', 'label': 'Harbor admin password', 'required': True, 'default': DEFAULT_HARBOR_PASSWORD})
        ssh_mode = config['settings']['SSH_AUTH_MODE']
        if ssh_mode in ('password', 'bootstrap'):
            is_required = (ssh_mode == 'password')
            for node in config['nodes']:
                if node['connection'] == 'ssh':
                    required.append({'key': 'node:' + node['name'], 'label': node['name'] + ' SSH password',
                                     'required': is_required})
        elif ssh_mode == 'key':
            for node in config['nodes']:
                if node['connection'] == 'ssh' and (node.get('user') or 'root') != 'root':
                    required.append({'key': 'node:' + node['name'], 'label': node['name'] + ' sudo password',
                                     'required': False})
        return required

    @staticmethod
    def _changes(effective):
        """Settings that differ from the shipped defaults, for the confirmation UI."""
        default = default_config()
        changes = []
        # Executor-owned paths are already spelled out in the action list; do not
        # present them as operator changes.
        skip = {'STATE_DIR', 'WORK_DIR'}
        for key, value in effective['settings'].items():
            if key in skip:
                continue
            base = default['settings'].get(key)
            if value != base:
                changes.append({'key': key, 'from': base, 'to': value})
        if len(effective['nodes']) != len(default['nodes']):
            changes.append({'key': 'NODES', 'from': len(default['nodes']), 'to': len(effective['nodes'])})
        return changes

    @staticmethod
    def _actions(effective, result, stage='all'):
        """Concrete description of what the job will do, for the checkbox confirmation."""
        settings = effective['settings']
        plan_body = result.get('result') if isinstance(result.get('result'), dict) else result
        steps = [step for step in (plan_body.get('steps') or []) if isinstance(step, str)]
        entry_desc = (
            '以 root 在控制端运行 deploy.sh all --non-interactive；一次只执行一个任务，不排队。'
            if stage == 'all' else
            '以 root 在控制端按分阶段模式（%s）调用 deploy.sh cli --step ...；一次只执行一个任务，不排队。' % stage
        )
        state_parent = Path(settings['STATE_DIR']).parent
        runs_dir = state_parent / 'runs'
        ledger_dir = state_parent / 'ledger'
        actions = [
            entry_desc,
            '按顺序执行阶段：%s。' % ' → '.join(steps),
            '离线制品：%s（SHA256 %s）。' % (settings['ARTIFACT_FILE'], settings['ARTIFACT_SHA256']),
            '实际 STATE_DIR：%s；运行日志目录：%s；最新台账目录：%s；WORK_DIR：%s（均由执行器统一归档至当前 runtime/web-executor 或 --executor-data-dir 目录）。' % (
                settings['STATE_DIR'], runs_dir, ledger_dir, settings['WORK_DIR']),
        ]
        if settings['COMPONENTS'] != 'k8s' and settings['REGISTRY_MODE'] != 'external-registry':
            actions.append('KubeKey 安装 Harbor（%s），并在 WORK_DIR/pki 生成镜像仓库 CA 与服务证书；节点信任该 CA。' % settings['REGISTRY_MODE'])
        elif settings['REGISTRY_MODE'] == 'external-registry':
            ext_auth = ('账号 ' + settings['REGISTRY_USERNAME']) if (settings.get('REGISTRY_USERNAME') or '').strip() else '匿名访问'
            ext_upload = '写入离线镜像' if settings.get('REGISTRY_UPLOAD', True) else '跳过推送（预同步校验）'
            actions.append('对接外部通用 OCI 仓库（%s，%s，%s）。' % (settings.get('EXTERNAL_REGISTRY_URL') or '-', ext_auth, ext_upload))
        if settings['COMPONENTS'] != 'harbor':
            modes = sorted({node.get('data_mode', '') for node in effective['nodes']})
            format_nodes = ['%s(%s)' % (n['name'], n.get('device') or 'auto') for n in effective['nodes'] if n.get('data_mode') in DESTRUCTIVE_DATA_MODES]
            if format_nodes:
                actions.append('KubeKey 安装 Kubernetes %s，CNI 为 Calico；包含破坏性存储策略（%s），节点：%s；提交前须输入集群名二次确认；control_plane 节点自动配置 helm/kubectl/nerdctl/crictl 静态命令补全。' % (
                    settings['KUBE_VERSION'], '/'.join(modes), '、'.join(format_nodes)))
            else:
                actions.append('KubeKey 安装 Kubernetes %s，CNI 为 Calico；数据策略 %s，不分区、不格式化；control_plane 节点自动配置 helm/kubectl/nerdctl/crictl 静态命令补全。' % (settings['KUBE_VERSION'], '/'.join(modes)))
            nfs_mode = settings.get('NFS_MODE', 'none')
            if nfs_mode != 'none':
                csi_text = '启用 (nfs-client)' if settings.get('NFS_CSI_ENABLED') else '关闭（仅配置服务端导出与目录）'
                subdir_text = ('；默认子目录(0777)：' + ', '.join('/' + s.lstrip('/') for s in str(settings.get('NFS_SUBDIRS', '')).split(',') if s.strip())) if (nfs_mode in ('new', 'existing') and settings.get('NFS_SUBDIRS')) else ''
                actions.append('NFS（%s）：%s%s；K8s NFS CSI：%s。' % (nfs_mode, settings.get('NFS_PATH', '/data/share/nfs-data'), subdir_text, csi_text))
        if not settings.get('ALLOW_ROOT_WORKDIR') and path_on_root_fs(settings['WORK_DIR']):
            actions.append('提示：工作目录位于根分区，部署时将输出告警（不中断执行）；建议确认根盘可用空间充足或配置独立数据盘。')
        actions.append('停止请求只在阶段边界生效；已完成的节点操作不回滚，也不自动清理。')
        return actions

    def preview(self, config, stage='all'):
        if not isinstance(stage, str) or stage not in VALID_STAGES:
            fail(400, 'invalid_stage', 'stage 必须为 all/prepare/harbor/k8s。')
        self._source_check()
        effective = self._effective(config)
        if stage == 'harbor' and effective['settings']['COMPONENTS'] == 'k8s':
            fail(400, 'invalid_stage', 'Harbor 未启用，不能执行 Harbor 阶段。')
        if stage == 'harbor' and effective['settings']['REGISTRY_MODE'] == 'external-registry':
            fail(400, 'invalid_stage', '外部仓库模式不能执行受管 Harbor 安装阶段。')
        if stage == 'k8s' and effective['settings']['COMPONENTS'] == 'harbor':
            fail(400, 'invalid_stage', '仅 Harbour 范围不能执行 K8s 阶段。')
        if self.preview_cli is None:
            # Late import avoids a server/client/executor import cycle.
            from server import ReadOnlyCLI
            self.preview_cli = ReadOnlyCLI(self.project)
        try:
            result = self.preview_cli.run('plan', effective)
        except Exception:
            fail(502, 'plan_failed', '共享 CLI 只读计划生成失败，请检查执行器依赖和配置。')
        if not isinstance(result, dict) or result.get('valid') is not True:
            fail(400, 'invalid_config', '共享 CLI 校验未通过；请先修正表单并运行只读配置校验。')
        identifier = str(uuid.uuid4())
        digest = hashlib.sha256(encoded(effective)).hexdigest()
        expires = self.clock() + self.plan_ttl
        destructive = [
            {'name': n['name'], 'address': n['address'], 'data_mode': n['data_mode'],
             'device': n.get('device', ''), 'data_path': n.get('data_path', '/data')}
            for n in effective['nodes'] if n.get('data_mode') in DESTRUCTIVE_DATA_MODES
        ]
        entry = {'plan_id': identifier, 'config_sha256': digest,
                 'expires_at': datetime.datetime.fromtimestamp(expires, datetime.timezone.utc).isoformat(timespec='seconds'),
                 'acknowledgement': {'version': 1, 'required': True,
                                     'label': '我已核对上述执行内容、配置变更和目标节点，同意开始安装'},
                 'storage_confirmation': {
                     'required': bool(destructive),
                     'cluster_name': effective['settings']['CLUSTER_NAME'],
                     'nodes': destructive,
                 },
                 'actions': self._actions(effective, result, stage),
                 'changes': self._changes(effective),
                 'effective_config': effective, 'plan': result, 'executor': copy.deepcopy(self.identity),
                 'stage': stage,
                 'required_credentials': self._credentials(effective, stage),
                 'warnings': []}
        entry['warnings'] = ['STATE_DIR 和 WORK_DIR 使用执行器管理路径；导出配置保持表单原值。',
                             '停止请求仅在阶段边界生效；关闭浏览器不会停止任务，也不会回滚。',
                             '静态计划不代表节点、磁盘、网络或制品已通过实机检查。']
        if destructive:
            entry['warnings'].insert(0, '高风险警告：本次包含 format/auto 节点存储初始化，执行时将清除目标空盘数据；提交前须输入集群名二次确认。')
        if effective['settings']['REGISTRY_MODE'] == 'ha-harbor':
            entry['warnings'].insert(0, 'HA Harbor 提示：请确认 HARBOR_VIP 在当前二层网络未被占用，且同网段内 HARBOR_VRRP_ID 唯一；双节点通过独立存储 + 事件驱动双向复制实现高可用。')
        work_dir_path = effective['settings'].get('WORK_DIR') or ''
        if work_dir_path and path_on_root_fs(work_dir_path):
            try:
                probe_target = Path(work_dir_path)
                while not probe_target.exists() and probe_target != probe_target.parent:
                    probe_target = probe_target.parent
                free_gib = shutil.disk_usage(str(probe_target)).free / (1024.0 ** 3)
                min_root_gib = int(effective['settings'].get('MIN_ROOT_FREE_GIB') or 20)
                if free_gib < min_root_gib:
                    entry['warnings'].insert(
                        0,
                        '根盘空间不足预警：控制端工作目录 %s 位于根分区，当前可用 %.1f GiB 低于 MIN_ROOT_FREE_GIB=%d GiB，启动后将在入口预检阻断；建议启动 Web 时传入 --work-root /data/work 或在高级设置调低 MIN_ROOT_FREE_GIB。'
                        % (work_dir_path, free_gib, min_root_gib),
                    )
            except (OSError, ValueError):
                pass
        with self.lock:
            self.plans = {key: value for key, value in self.plans.items() if value['expiry'] > self.clock()}
            if len(self.plans) >= 64:
                fail(429, 'too_many_plans', '未过期计划过多，请稍后重试。')
            self.plans[identifier] = {'public': entry, 'expiry': expires}
        return copy.deepcopy(entry)

    @staticmethod
    def _validate_secret_text(value):
        if (not isinstance(value, str) or len(value) > 4096
                or any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs') for c in value)
                or len(value.encode('utf-8')) > 4096):
            fail(400, 'invalid_credentials', '密码必须为不含控制字符的单行文本，且不超过 4096 字节。')

    @staticmethod
    def _base_env():
        # Local-node steps (storage.sh, kernel/deps probes) need sbin tools such
        # as blkid/wipefs; /usr/bin:/bin alone breaks local connections. Keep a
        # fixed root PATH instead of inheriting the caller's environment.
        try:
            home = pwd.getpwuid(os.getuid()).pw_dir
        except KeyError:
            home = '/root' if os.getuid() == 0 else '/tmp'
        env = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                'HOME': home,
                'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1'}
        if os.environ.get('RISE_ASSETS_DIR'):
            env['RISE_ASSETS_DIR'] = os.environ['RISE_ASSETS_DIR']
        return env

    def _environment(self, plan, credentials):
        if not isinstance(credentials, dict) or set(credentials) - {r['key'] for r in plan['required_credentials']}:
            fail(400, 'invalid_credentials', '凭据仅接受计划声明的 Harbor 和节点名称。')
        need_harbor = any(spec['key'] == 'harbor' for spec in plan['required_credentials'])
        eff_settings = plan.get('effective_config', {}).get('settings') or {}
        reg_mode = eff_settings.get('REGISTRY_MODE', 'harbor')
        has_ext_user = bool((eff_settings.get('REGISTRY_USERNAME') or '').strip())
        if reg_mode == 'external-registry' and not has_ext_user and credentials.get('harbor', ''):
            fail(400, 'invalid_credentials', '未填写外部仓库账号（REGISTRY_USERNAME）即匿名模式，不允许单独提交密码。')
        for spec in plan['required_credentials']:
            value = credentials.get(spec['key'], '')
            self._validate_secret_text(value)
            if spec['key'] == 'harbor' and reg_mode != 'external-registry':
                continue
            if spec['required'] and not value:
                fail(400, 'missing_credentials', '缺少计划要求的密码；密码不会保存到草稿。')
        env = self._base_env()
        if need_harbor:
            if reg_mode == 'external-registry':
                env['HARBOR_PASSWORD'] = credentials['harbor']
            else:
                harbor_pw = credentials.get('harbor') or DEFAULT_HARBOR_PASSWORD
                if not re.fullmatch(r'[A-Za-z0-9.!_@%+=:-]{12,128}', harbor_pw):
                    fail(400, 'invalid_credentials', 'Harbor 密码需 12–128 位，字符范围与 CLI 一致。')
                env['HARBOR_PASSWORD'] = harbor_pw
        for node in plan['effective_config']['nodes']:
            key = 'node:' + node['name']
            if node['connection'] == 'ssh' and credentials.get(key):
                env[node['password_env']] = credentials[key]
        return env

    def _save(self, job):
        private_write(self.jobs_dir / job['id'] / 'job.json', encoded(job))

    def _verify_idempotency(self, identifier, binding):
        stored = self.jobs_dir / identifier / 'binding.json'
        expected = None
        if stored.exists() and not stored.is_symlink():
            try:
                expected = strict_json(stored.read_text(encoding='utf-8'))
            except (OSError, ValueError, TypeError):
                expected = None
        if expected is None:
            expected = self.jobs[identifier].get('binding')
        if expected is None:
            fail(409, 'idempotency_corrupted', '该 request_id 的绑定记录损坏；请按任务 ID 查询状态，勿重复提交。')
        if expected != binding:
            fail(409, 'idempotency_conflict', '该 request_id 已绑定其他提交，不能重复执行。')
        return self._snapshot(self.jobs[identifier])

    def submit(self, body):
        required = {'request_id', 'plan_id', 'config_sha256', 'acknowledged', 'credentials', 'debug'}
        if not isinstance(body, dict) or not required <= set(body) or set(body) - required - {'stage', 'confirm_cluster'}:
            fail(400, 'invalid_request', '提交字段不完整或包含不支持的字段。')
        stage = body.get('stage', 'all')
        if not isinstance(stage, str) or stage not in VALID_STAGES:
            fail(400, 'invalid_stage', 'stage 必须为 all/prepare/harbor/k8s。')
        identifier = body['request_id']
        if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
            fail(400, 'invalid_id', 'request_id 必须为 UUID v4。')
        if body['acknowledged'] is not True:
            fail(400, 'acknowledgement_required', '必须勾选确认执行内容后才能开始安装。')
        if type(body['debug']) is not bool:
            fail(400, 'invalid_request', 'debug 必须是布尔值。')
        # Credentials intentionally do not form an idempotency fingerprint:
        # retries never replace, persist or reuse newly submitted secrets.
        binding = {'request_id': identifier, 'plan_id': body['plan_id'],
                   'config_sha256': body['config_sha256'], 'acknowledged': True,
                   'debug': body['debug'], 'stage': stage}
        if 'confirm_cluster' in body:
            if not isinstance(body['confirm_cluster'], str):
                fail(400, 'invalid_request', 'confirm_cluster 必须为文本。')
            binding['confirm_cluster'] = body['confirm_cluster']
        if not isinstance(binding['plan_id'], str) or not isinstance(binding['config_sha256'], str):
            fail(400, 'invalid_request', '计划 ID 与配置摘要必须为文本。')
        with self.lock:
            if identifier in self.jobs:
                return self._verify_idempotency(identifier, binding)
            if self.closed:
                fail(503, 'executor_closing', '执行器正在关闭。')
            if any(job['state'] in ACTIVE for job in self.jobs.values()):
                fail(409, 'job_busy', '已有部署任务执行中；不自动排队。')
            slot = self.plans.get(body['plan_id'])
            if not slot or slot['expiry'] <= self.clock():
                fail(409, 'plan_expired', '计划已失效，请重新生成并确认。')
            plan = slot['public']
            if body['config_sha256'] != plan['config_sha256']:
                fail(409, 'confirmation_mismatch', '配置摘要与计划不一致；请重新准备部署。')
            if stage != plan.get('stage', 'all'):
                fail(409, 'stage_mismatch', '阶段与计划不一致；请重新准备。')
            cluster = plan['effective_config']['settings']['CLUSTER_NAME']
            allow_format = any(n.get('data_mode') in DESTRUCTIVE_DATA_MODES for n in plan['effective_config']['nodes'])
            if allow_format:
                confirm_cluster = body.get('confirm_cluster', '')
                if not confirm_cluster:
                    fail(400, 'confirmation_required', '包含新建挂载/格式化存储策略（provision/format/auto）时，必须输入集群名确认磁盘初始化风险。')
                if confirm_cluster != cluster:
                    fail(409, 'confirmation_mismatch', '确认集群名称与目标集群（%s）不一致。' % cluster)
            self._source_check()
            self._inputs(plan['effective_config'])
            env = self._environment(plan, body['credentials'])
            settings = plan['effective_config']['settings']
            state = Path(settings['STATE_DIR'])
            try:
                adm = state_store.check_submit_admission(state, stage, plan['config_sha256'], jobs_by_id=self.jobs)
            except state_store.StateError as err:
                fail(err.status, err.code, err.message)
            if adm['reset_access_wf']:
                wf_dir = Path(str(state) + '.workflow')
                for stale in ('access.json', 'access-identity.json', 'access-identity.sha256', 'fingerprint'):
                    candidate = wf_dir / stale
                    if candidate.exists() or candidate.is_symlink():
                        candidate.unlink()
            # Cluster state record is durable before any child or workflow state can be created.
            state_store.record_op_start(state, cluster, stage, identifier, plan['config_sha256'], stage)
            try:
                directory = protected_directory(self.jobs_dir / identifier, self.trusted_uid)
                cluster_root = protected_directory(state.parent, self.trusted_uid)
                runs_dir = protected_directory(cluster_root / 'runs', self.trusted_uid)
                ledger_dir = protected_directory(cluster_root / 'ledger', self.trusted_uid)
                protected_directory(settings['WORK_DIR'], self.trusted_uid)
                config_path = directory / 'config.env'
                private_write(config_path, export_env(plan['effective_config']).encode('utf-8'))
                private_write(directory / 'binding.json', encoded(binding))
                private_write(directory / 'output.log', b'')
                now = stamp()
                job = {'id': identifier, 'state': 'queued', 'cluster_name': cluster, 'created_at': now, 'updated_at': now,
                       'exit_code': None, 'stop_requested': False, 'message': '已确认，准备执行。',
                       'config_sha256': plan['config_sha256'], 'config_path': str(config_path),
                       'state_dir': str(state), 'work_dir': settings['WORK_DIR'],
                       'runs_dir': str(runs_dir), 'ledger_dir': str(ledger_dir),
                       'executor': copy.deepcopy(self.identity),
                       'operation': stage, 'stage': stage, 'debug': body['debug'],
                       'log_level': 'debug' if body['debug'] else 'info',
                       'allow_format': allow_format,
                       'binding': binding}
                if allow_format:
                    env['RISE_ALLOW_FORMAT'] = 'true'
                    env['RISE_CONFIRM_CLUSTER'] = cluster
                self.jobs[identifier] = job
                self._save(job)
                del self.plans[body['plan_id']]
                env['RISE_RUNS_DIR'] = str(runs_dir)
                env['RISE_LEDGER_DIR'] = str(ledger_dir)
                env['DELIVERY_STOP_FILE'] = str(directory / 'stop-requested')
                thread = threading.Thread(target=self._run, args=(identifier, env), name='deploy-' + identifier, daemon=False)
                self.threads[identifier] = thread
                thread.start()
            except Exception:
                fail(500, 'submission_unconfirmed', '任务提交结果未确认；占用记录已保留，请勿重复提交，先核查任务状态。')
            return self._snapshot(job)

    def _run(self, identifier, env):
        # Mask submitted memory credentials while retaining 1 MiB head + 3 MiB tail.
        secret_values = [
            val for key, val in env.items()
            if key == 'HARBOR_PASSWORD' or (key.startswith('RISE_WEB_') and key.endswith('_PASSWORD'))
        ]
        decoder = JobLog(secrets=secret_values)
        path = self.jobs_dir / identifier / 'output.log'
        retained = 0
        compacted = False
        head_buf = bytearray()
        tail_chunks = deque()
        tail_size = 0
        omitted_bytes = 0
        unflushed_overflow = 0
        stream_failed = False

        def flush_compacted():
            marker = ('[日志已超过 4 MiB 上限；中间已省略 %d 字节，以下保留最新尾部输出]\n' % omitted_bytes).encode('utf-8')
            payload = bytes(head_buf) + marker + b''.join(tail_chunks)
            private_write(path, payload)

        def emit(block, final=False):
            nonlocal retained, compacted, tail_size, omitted_bytes, unflushed_overflow, stream_failed
            if stream_failed:
                return  # Keep draining the child pipe without retaining output.
            safe = decoder.feed(block, final=final)
            if not safe:
                if final and compacted and unflushed_overflow > 0:
                    try:
                        with self.lock:
                            flush_compacted()
                            unflushed_overflow = 0
                    except OSError:
                        pass
                return
            try:
                with self.lock:
                    if not compacted and retained + len(safe) <= MAX_LOG:
                        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
                        with os.fdopen(fd, 'ab') as stream:
                            stream.write(safe)
                        retained += len(safe)
                        return
                    if not compacted:
                        existing = path.read_bytes() if path.exists() else b''
                        combined = existing + safe
                        split_at = min(HEAD_LOG, len(combined))
                        nl = combined.rfind(b'\n', max(0, split_at - 1024), split_at)
                        if nl > 0:
                            split_at = nl + 1
                        head_buf.extend(combined[:split_at])
                        remainder = combined[split_at:]
                        compacted = True
                        self.jobs[identifier]['log_compacted'] = True
                    else:
                        remainder = safe
                    for line in remainder.splitlines(keepends=True):
                        if len(line) > TAIL_LOG:
                            omitted_bytes += len(line) - TAIL_LOG
                            line = line[-TAIL_LOG:]
                        tail_chunks.append(line)
                        tail_size += len(line)
                        while tail_size > TAIL_LOG and tail_chunks:
                            dropped = tail_chunks.popleft()
                            tail_size -= len(dropped)
                            omitted_bytes += len(dropped)
                    unflushed_overflow += len(remainder)
                    if final or unflushed_overflow >= 65536:
                        flush_compacted()
                        unflushed_overflow = 0
            except OSError:
                stream_failed = True
                # A full disk may also prevent this marker, but never abandon
                # the stdout pipe and deadlock a still-running installation.
                marker_written = False
                try:
                    private_write(self.jobs_dir / identifier / 'stop-requested', b'log failure: stop at stage boundary\n')
                    marker_written = True
                except OSError:
                    pass
                with self.lock:
                    job = self.jobs[identifier]
                    job.update(stop_requested=True, state='stop_requested', updated_at=stamp(),
                               message=('日志保存失败，已请求阶段边界停止；现场需管理员核查。' if marker_written else
                                        '日志保存失败，停止标记写入未确认；任务可能继续，需管理员立即核查。'))
                    try:
                        self._save(job)
                    except OSError:
                        pass
        cluster_lock = None
        try:
            with self.lock:
                job = self.jobs[identifier]
                self._source_check()
                if job['stop_requested']:
                    job.update(state='stopped', exit_code=130, updated_at=stamp(), message='任务在开始前收到停止请求，未启动 CLI。')
                    self._save(job)
                    try:
                        state_store.record_op_finish(
                            job['state_dir'], identifier, 'stopped', job.get('stage') or 'all',
                            job.get('config_sha256', ''), job.get('cluster_name', ''),
                        )
                    except (OSError, state_store.StateError):
                        pass
                    return
                cluster_lock = state_store.ClusterLock(job['state_dir']).acquire()
                job.update(state='running', updated_at=stamp(), message='CLI 正在执行；进度以阶段回执为准。')
                self._save(job)
                runner_job = copy.deepcopy(job)
            env['RISE_CLUSTER_LOCK_HELD'] = os.path.realpath(str(runner_job['state_dir']))
            rc = self.runner(runner_job, env, emit)
            emit(b'', final=True)
            if stream_failed or type(rc) is not int:
                raise RuntimeError('execution observability lost')
            with self.lock:
                job = self.jobs[identifier]
                state = 'succeeded' if rc == 0 else ('stopped' if rc == 130 and job['stop_requested'] else 'failed')
                is_reset_all = bool(job.get('stage') == 'reset' and job.get('reset_all'))
                try:
                    state_store.record_op_finish(
                        job['state_dir'], identifier, state, job.get('stage') or 'all',
                        job.get('config_sha256', ''), job.get('cluster_name', ''),
                        reset_all=is_reset_all,
                    )
                except (OSError, state_store.StateError):
                    pass
                if state == 'succeeded' and is_reset_all:
                    success_msg = '全量清理 (reset --all) 已完成，已归档本地状态并释放集群占用；可直接发起全新部署。'
                else:
                    success_msg = 'CLI 全流程已完成；请核对最终验收回执。'
                job.update(state=state, exit_code=rc, updated_at=stamp(), message={
                    'succeeded': success_msg,
                    'stopped': 'CLI 已在阶段边界停止，已完成步骤和数据保留，不代表回滚。',
                    'failed': 'CLI 返回失败，保留原配置和回执；请先核查再通过 CLI 处理。'}[state])
                self._save(job)
        except BaseException:
            # Do not expose exception text: fake/real subprocess errors can
            # include arguments or credentials. Persist a conservative state.
            with self.lock:
                job = self.jobs[identifier]
                job.update(state='interrupted', updated_at=stamp(), message='执行结果未知，保留现场；请管理员核查进程、节点及回执。')
                try:
                    self._save(job)
                except OSError:
                    pass
                try:
                    state_store.record_op_finish(
                        job['state_dir'], identifier, 'interrupted', job.get('stage') or 'all',
                        job.get('config_sha256', ''), job.get('cluster_name', ''),
                    )
                except (OSError, state_store.StateError):
                    pass
        finally:
            if cluster_lock is not None:
                cluster_lock.release()
            env.clear()

    def _snapshot(self, job):
        result = copy.deepcopy(job)
        # Read only generated, bounded stage records via shared state_store.
        stages_map, newest_stage = state_store.read_workflow_stages(
            job['state_dir'],
            path_guard=lambda p, directory=False: protected_path(p, self.trusted_uid, directory=directory),
        )
        result['stage'] = result.get('stage') or 'all'
        result['prepare_succeeded'] = (stages_map.get('prepare') == 'succeeded')
        if result.get('config_path') and Path(str(result['config_path'])).is_file():
            try:
                orig_parsed = import_env(Path(str(result['config_path'])).read_text(encoding='utf-8'))
                orig_settings = orig_parsed.get('settings', {})
                result['components'] = orig_settings.get('COMPONENTS', 'all')
                result['registry_mode'] = orig_settings.get('REGISTRY_MODE', 'harbor')
                result['storage_nodes'] = [
                    {
                        'name': n.get('name', ''),
                        'data_path': n.get('data_path', ''),
                        'data_mode': n.get('data_mode', ''),
                        'device': n.get('device', ''),
                    }
                    for n in orig_parsed.get('nodes', [])
                ]
            except (OSError, ModelError):
                result['storage_nodes'] = []
                result.setdefault('components', 'all')
                result.setdefault('registry_mode', 'harbor')
        else:
            result['storage_nodes'] = []
            result.setdefault('components', 'all')
            result.setdefault('registry_mode', 'harbor')
        if stages_map:
            result['workflow_stages'] = stages_map
        if newest_stage:
            result['workflow_stage'] = newest_stage
        failed_stage = ''
        for cand in RESUMABLE_FROM_STEPS:
            if stages_map.get(cand) in ('failed', 'running'):
                failed_stage = cand
                break
        if not failed_stage and newest_stage and newest_stage in RESUMABLE_FROM_STEPS and stages_map.get(newest_stage) != 'succeeded':
            failed_stage = newest_stage
        if failed_stage:
            result['failed_stage'] = failed_stage
        if result.get('state') in ('failed', 'stopped', 'interrupted') and result.get('config_path') and result.get('stage') not in ('add-workers', 'reset', 'redeploy'):
            base_cmd = 'sudo bash %s cli --step resume --env %s' % (self.project / 'deploy.sh', result['config_path'])
            if failed_stage:
                base_cmd += ' --from-step %s' % failed_stage
            result['cli_resume_command'] = base_cmd
            result['cli_force_resume_command'] = base_cmd + ' --force-resume'
        return result

    def _job(self, identifier):
        if not isinstance(identifier, str) or not UUID.fullmatch(identifier) or identifier not in self.jobs:
            fail(404, 'not_found', '没有找到该任务。')
        return self.jobs[identifier]

    def logs(self, identifier, offset):
        if type(offset) is not int or offset < 0 or offset > MAX_LOG + 4096:
            fail(400, 'invalid_offset', '日志 offset 必须为范围内的非负整数。')
        with self.lock:
            job = self._job(identifier)
            path = self.jobs_dir / identifier / 'output.log'
            protected_path(path, self.trusted_uid)
            with path.open('rb') as stream:
                size = os.fstat(stream.fileno()).st_size
                compacted = bool(job.get('log_compacted'))
                if offset > size:
                    if compacted:
                        return {'text': '', 'next_offset': size, 'truncated': True}
                    fail(400, 'invalid_offset', '日志 offset 超出已保存内容。')
                stream.seek(offset)
                data = stream.read(MAX_LOG_READ)
                stream.seek(max(0, size - len(LOG_LIMIT_MARKER)))
                capped = compacted or (stream.read() == LOG_LIMIT_MARKER)
            # Byte offsets are stable. Decode replacement is safe for an offset
            # inside UTF-8, and callers normally use the returned next_offset.
            return {'text': data.decode('utf-8', errors='replace'), 'next_offset': offset + len(data),
                    'truncated': size > offset + len(data) or capped}

    def stop(self, identifier):
        with self.lock:
            job = self._job(identifier)
            if job['state'] in ACTIVE:
                try:
                    private_write(self.jobs_dir / identifier / 'stop-requested', b'stop at next stage boundary\n')
                except OSError:
                    job.update(message='停止标记写入失败，任务可能继续；请管理员核查，不代表已停止。', updated_at=stamp())
                    try:
                        self._save(job)
                    except OSError:
                        pass
                    fail(503, 'stop_unconfirmed', '停止请求未确认；任务可能继续，请管理员核查。')
                job.update(stop_requested=True, state='stop_requested', updated_at=stamp(),
                           message='已请求在阶段边界停止；当前阶段可能继续运行，不会强杀或回滚。')
                self._save(job)
            return self._snapshot(job)

    def _find_latest_ledger(self, filenames):
        candidates = []
        for name in filenames:
            candidates.extend(self.cluster_dir.glob('*/ledger/' + name))
        for name in filenames:
            candidates.extend(self.project.glob('runtime/cli/*/ledger/' + name))
            candidates.extend(self.project.glob('runtime/cli/*/runs/*/' + name))
            candidates.extend(self.project.glob('runtime/cli/*/runs/*/*/' + name))
            candidates.extend(self.project.glob('logs/*/ledger/' + name))
            candidates.extend(self.project.glob('logs/*/*/ledger/' + name))
            candidates.extend(self.project.glob('logs/*/' + name))
            candidates.extend(self.project.glob('runs/*/ledger/' + name))
            candidates.extend(self.project.glob('runs/*/*/ledger/' + name))
            candidates.extend(self.project.glob('runs/*/' + name))
        for name in filenames:
            candidates.extend(self.cluster_dir.rglob(name))
            candidates.extend(self.work.rglob(name))
        usable = []
        rank_map = {name: len(filenames) - idx for idx, name in enumerate(filenames)}
        for path in candidates:
            try:
                protected_path(path, self.trusted_uid)
                info = path.stat()
                if info.st_size <= 4 * 1024 * 1024:
                    prefer = rank_map.get(path.name, 0)
                    usable.append(((info.st_mtime_ns, prefer), path))
            except (OSError, ExecutionError):
                continue
        if not usable:
            fail(404, 'ledger_missing', '尚未生成可下载的台账；请先完成 ledger 阶段。')
        path = max(usable, key=lambda item: item[0])[1]
        payload = path.read_bytes()
        return {'filename': path.name, 'sha256': hashlib.sha256(payload).hexdigest(),
                'bytes': len(payload), 'data': base64.b64encode(payload).decode('ascii')}

    def ledger(self):
        """Return the newest generated XLSX ledger as bounded, read-only bytes."""
        return self._find_latest_ledger(('k8s_harbor_deployment_inventory.xlsx', 'environment-ledger.xlsx'))

    def ledger_html(self):
        """Return the newest generated HTML ledger report as bounded, read-only bytes."""
        return self._find_latest_ledger(('k8s_harbor_deployment_inventory.html', 'environment-ledger.html'))

    def artifact_sha256(self, path):
        """Stream an arbitrary existing absolute regular archive or directory SHA256SUMS digest."""
        if not isinstance(path, str) or not path or len(path) > 4096:
            fail(400, 'invalid_path', '归档路径必须为文本且不超过 4096 字符。')
        if '\x00' in path or '\n' in path or '\r' in path or '..' in Path(path).parts:
            fail(400, 'invalid_path', '归档路径不能包含控制字符或上级跳转。')
        candidate = Path(path)
        if not candidate.is_absolute():
            fail(400, 'invalid_path', '归档路径必须为绝对路径。')
        try:
            resolved = candidate.resolve(strict=True)
            pre_info = resolved.stat()
            if stat.S_ISDIR(pre_info.st_mode):
                sums = resolved / 'SHA256SUMS'
                manifests = resolved / 'manifests.yaml'
                has_sums = sums.is_file() and not sums.is_symlink()
                has_manifests = manifests.is_file() and not manifests.is_symlink()
                if not has_sums and not has_manifests:
                    fail(400, 'artifact_not_regular', '路径不是普通归档文件，也不是有效的离线制品目录（缺少 manifests.yaml 与 SHA256SUMS）。')
                if not has_sums or not has_manifests:
                    fail(400, 'artifact_invalid_dir', '离线制品目录缺少 manifests.yaml 或 SHA256SUMS。')
                target_file = sums
                kind = 'directory'
            elif stat.S_ISREG(pre_info.st_mode):
                target_file = resolved
                kind = 'file'
            else:
                fail(400, 'artifact_not_regular', '离线制品必须是目录或普通归档文件。')
            fd = os.open(str(target_file), os.O_RDONLY)
        except ExecutionError:
            raise
        except OSError:
            fail(400, 'artifact_unavailable', '离线制品不存在或不可读。')
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                fail(400, 'artifact_not_regular', '归档或清单必须是普通文件。')
            if info.st_size > 8 * 1024 * 1024 * 1024:
                fail(413, 'artifact_too_large', '归档超过 8 GiB 计算上限。')
            digest = hashlib.sha256()
            deadline = time.monotonic() + 90
            read = 0
            while True:
                block = os.read(fd, 4 * 1024 * 1024)
                if not block:
                    break
                digest.update(block)
                read += len(block)
                if time.monotonic() > deadline:
                    fail(504, 'artifact_hash_timeout', '归档摘要计算超过 90 秒，已停止；请缩短路径或使用 CLI 计算。')
            if read != info.st_size:
                fail(409, 'artifact_changed', '归档在计算期间发生变化，请重新核对文件后重试。')
            return {'sha256': digest.hexdigest(), 'bytes': info.st_size, 'path': str(resolved), 'kind': kind}
        finally:
            os.close(fd)

    @staticmethod
    def _map_os_package(os_id, os_version, os_detail=''):
        try:
            os_deps = sys.modules.get('rise_os_deps')
            if os_deps is None:
                import importlib.util
                mod_path = Path(__file__).resolve().parent.parent / 'lib' / 'os-deps.py'
                spec = importlib.util.spec_from_file_location('rise_os_deps', str(mod_path))
                os_deps = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(os_deps)
            detected = os_deps.detect_os(os_id, os_version, os_detail, legacy=True)
            if detected:
                return detected
        except Exception:
            pass
        ident = (os_id or '').strip().strip('"').strip("'").lower()
        ver = (os_version or '').strip().strip('"').strip("'").lower()
        if ident == 'ubuntu':
            if ver == '24.04':
                return 'ubuntu-24.04-debs'
            if ver == '22.04':
                return 'ubuntu-22.04-debs'
        if ident in ('kylin', 'neokylin') and ('10' in ver or ver.startswith('v10')):
            return 'kylin-v10SP3-2403-rpms'
        return ''

    @staticmethod
    def _norm_arch(raw_arch):
        value = (raw_arch or '').strip().lower()
        if value in ('x86_64', 'amd64'):
            return 'amd64'
        if value in ('aarch64', 'arm64'):
            return 'arm64'
        return value

    def _default_probe_runner(self, env_path, run_dir, environment):
        argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'check.sh'),
                '--env', str(env_path), '--output', str(run_dir), '--collect-only']
        proc = subprocess.run(argv, cwd=str(env_path.parent), env=environment,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        return proc.returncode, (proc.stderr or proc.stdout or '')[-2000:]

    def _default_cleanup_runner(self, env_path, node_name, services, environment):
        argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'tools' / 'cleanup-idle-runtime.sh'),
                '--env', str(env_path), '--node', str(node_name), '--services', ','.join(services)]
        proc = subprocess.run(argv, cwd=str(env_path.parent), env=environment,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        return proc.returncode, (proc.stdout or ''), (proc.stderr or '')

    def _default_machine_id_reset_runner(self, env_path, node_names, environment):
        argv = ['/bin/bash', '--noprofile', '--norc', str(self.project / 'tools' / 'reset-machine-id.sh'),
                '--env', str(env_path), '--nodes', ','.join(node_names)]
        proc = subprocess.run(argv, cwd=str(env_path.parent), env=environment,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        return proc.returncode, (proc.stdout or ''), (proc.stderr or '')

    def cleanup_node_conflicts(self, body):
        """Controlled cleanup of idle docker/containerd services or preinstalled podman on one probed node."""
        self._source_check()
        if not isinstance(body, dict):
            fail(400, 'invalid_request', '受控清理请求无效。')
        try:
            config = normalize_config(body.get('config'))
        except ModelError as error:
            fail(400, 'invalid_config', str(error))
        credentials = body.get('credentials') or {}
        if not isinstance(credentials, dict):
            fail(400, 'invalid_credentials', 'credentials 必须是对象。')
        node_name = body.get('node_name')
        services = body.get('services')
        confirm_cluster = body.get('confirm_cluster')
        if not isinstance(node_name, str) or not node_name.strip():
            fail(400, 'invalid_node', 'node_name 不能为空。')
        node_name = node_name.strip()
        if not isinstance(services, list) or not services:
            fail(400, 'invalid_services', 'services 必须是非空服务列表。')
        normalized_services = []
        for svc in services:
            if not isinstance(svc, str) or svc not in ('docker', 'containerd', 'podman', 'harbor'):
                fail(400, 'invalid_services', '仅支持受控清理空闲运行时 docker/containerd、预装 podman 或本工具受管 harbor；其余组件禁止自动清理。')
            if svc not in normalized_services:
                normalized_services.append(svc)
        expected_cluster = config['settings'].get('CLUSTER_NAME', '')
        if not isinstance(confirm_cluster, str) or confirm_cluster != expected_cluster:
            fail(400, 'confirmation_required', '受控清理需输入当前集群名称进行二次确认。')
        target_node = next((n for n in config['nodes'] if n.get('name') == node_name), None)
        if target_node is None:
            fail(400, 'invalid_node', f'配置中未找到节点 {node_name}。')
        node_creds = {}
        if 'node:' + node_name in credentials:
            node_creds['node:' + node_name] = credentials['node:' + node_name]
        single_cfg = {
            'schema_version': config.get('schema_version', 1),
            'settings': copy.deepcopy(config['settings']),
            'nodes': [copy.deepcopy(target_node)],
        }
        probe = self.probe_nodes(single_cfg, node_creds)
        probed_item = next((p for p in probe.get('nodes', []) if p.get('name') == node_name), None)
        if not probed_item or probed_item.get('status') == 'failed':
            fail(409, 'probe_failed', f'节点 {node_name} 探测未通，无法安全核查现网组件状态。')
        cleanable = set(probed_item.get('cleanable_services') or [])
        if probed_item.get('podman_installed'):
            cleanable.add('podman')
        if any(
            item.get('category') == 'hard' and not str(item.get('text') or '').startswith('节点标识重复')
            for item in (probed_item.get('conflicts_detail') or [])
        ):
            fail(409, 'hard_blocker_present', '目标节点存在 K8s/etcd/Harbor 数据或硬性阻断项，禁止自动清理；请使用受管集群 reset 或人工排查。')
        if not set(normalized_services) <= cleanable:
            fail(409, 'not_cleanable', f'请求清理的服务（{",".join(normalized_services)}）当前不在节点 {node_name} 的可清理列表内。')

        single_cfg = normalize_config(single_cfg)
        for idx, node in enumerate(single_cfg['nodes'], 1):
            node['password_env'] = 'RISE_WEB_NODE_%s_PASSWORD' % idx if node['connection'] == 'ssh' else ''
        single_cfg = normalize_config(single_cfg)
        for val in node_creds.values():
            self._validate_secret_text(val)
        env = self._base_env()
        try:
            if target_node.get('connection') == 'ssh':
                secret = node_creds.get('node:' + node_name, '')
                if single_cfg['settings']['SSH_AUTH_MODE'] == 'password' and not secret:
                    fail(400, 'missing_credentials', f'密码认证模式下清理节点 {node_name} 需填写 SSH 密码。')
                if secret:
                    env[single_cfg['nodes'][0]['password_env']] = secret
                    if single_cfg['settings']['SSH_AUTH_MODE'] == 'bootstrap':
                        env['BOOTSTRAP'] = '1'
            cleanup_dir = protected_directory(self.work / ('.cleanup-' + uuid.uuid4().hex), self.trusted_uid)
            try:
                env_path = cleanup_dir / 'cleanup.env'
                worker_only = all(set(n.get('roles') or []) == {'worker'} for n in single_cfg['nodes'])
                env_text = export_env(single_cfg) + ("VALIDATION_SCOPE='workers'\n" if worker_only else '')
                private_write(env_path, env_text.encode('utf-8'))
                rc, stdout, stderr = self.cleanup_runner(env_path, node_name, normalized_services, env)
                if rc != 0:
                    detail = (stderr or stdout or '').strip()[-800:]
                    fail(409, 'cleanup_failed', f'受控清理节点 {node_name} 空闲运行时失败：{detail or "请查看控制端权限与 SSH 连通性"}')
                return {
                    'ok': True,
                    'node': node_name,
                    'stopped': normalized_services,
                    'output': stdout.strip(),
                }
            finally:
                shutil.rmtree(str(cleanup_dir), ignore_errors=True)
        finally:
            env.clear()

    def reset_nodes_machine_id(self, body):
        """Controlled regeneration of /etc/machine-id on duplicate/empty cloned nodes after cluster-name confirmation."""
        self._source_check()
        if not isinstance(body, dict):
            fail(400, 'invalid_request', '重建 machine-id 请求无效。')
        try:
            config = normalize_config(body.get('config'))
        except ModelError as error:
            fail(400, 'invalid_config', str(error))
        credentials = body.get('credentials') or {}
        if not isinstance(credentials, dict):
            fail(400, 'invalid_credentials', 'credentials 必须是对象。')
        req_nodes = body.get('nodes')
        confirm_cluster = body.get('confirm_cluster')
        if not isinstance(req_nodes, list) or not req_nodes:
            fail(400, 'invalid_nodes', 'nodes 必须是非空节点列表。')
        configured_names = {n.get('name') for n in config['nodes'] if n.get('name')}
        normalized_nodes = []
        for raw_name in req_nodes:
            if not isinstance(raw_name, str) or not raw_name.strip():
                fail(400, 'invalid_nodes', 'nodes 中包含无效节点名。')
            name = raw_name.strip()
            if name not in configured_names:
                fail(400, 'invalid_nodes', f'配置中未找到节点 {name}。')
            if name not in normalized_nodes:
                normalized_nodes.append(name)
        expected_cluster = config['settings'].get('CLUSTER_NAME', '')
        if not isinstance(confirm_cluster, str) or confirm_cluster != expected_cluster:
            fail(400, 'confirmation_required', '重建 machine-id 需输入当前集群名称进行二次确认。')

        probe = self.probe_nodes(config, credentials)
        probed_by_name = {p.get('name'): p for p in (probe.get('nodes') or []) if p.get('name')}
        dup_mid_nodes = set()
        for err in (probe.get('global_errors') or []):
            if isinstance(err, dict) and err.get('code') == 'duplicate_node_identity' and err.get('field') == 'machine_id':
                dup_mid_nodes.update(err.get('nodes') or [])
        hard_state_prefixes = (
            '已有配置或数据:', '已有K8s二进制:',
            '运行中的服务:kubelet', '运行中的服务:etcd', '运行中的服务:harbor',
            '仓库端口占用:', '端口占用:',
        )
        for name in normalized_nodes:
            probed_item = probed_by_name.get(name)
            if not probed_item or probed_item.get('status') == 'failed':
                fail(409, 'probe_failed', f'节点 {name} 探测未通，无法安全核查现网组件状态。')
            if any(c.startswith(hard_state_prefixes) for c in (probed_item.get('conflicts') or [])):
                fail(409, 'hard_blocker_present', f'节点 {name} 存在 K8s/etcd/Harbor 数据或运行中组件，禁止自动重建 machine-id。')
            mid_val = str(probed_item.get('machine_id') or '').strip()
            if name not in dup_mid_nodes and mid_val:
                fail(409, 'not_duplicate_machine_id', f'节点 {name} 当前不存在 machine_id 重复或为空，拒绝重建。')

        run_cfg = normalize_config(copy.deepcopy(config))
        for idx, node in enumerate(run_cfg['nodes'], 1):
            node['password_env'] = 'RISE_WEB_NODE_%s_PASSWORD' % idx if node['connection'] == 'ssh' else ''
        run_cfg = normalize_config(run_cfg)
        for val in credentials.values():
            self._validate_secret_text(val)
        env = self._base_env()
        try:
            any_ssh_pw = False
            for node in run_cfg['nodes']:
                if node['name'] not in normalized_nodes or node['connection'] != 'ssh':
                    continue
                secret = credentials.get('node:' + node['name'], '')
                if run_cfg['settings']['SSH_AUTH_MODE'] == 'password' and not secret:
                    fail(400, 'missing_credentials', f'密码认证模式下重建节点 {node["name"]} 的 machine-id 需填写 SSH 密码。')
                if secret:
                    env[node['password_env']] = secret
                    any_ssh_pw = True
            if run_cfg['settings']['SSH_AUTH_MODE'] == 'bootstrap' and any_ssh_pw:
                env['BOOTSTRAP'] = '1'
            reset_dir = protected_directory(self.work / ('.reset-mid-' + uuid.uuid4().hex), self.trusted_uid)
            try:
                env_path = reset_dir / 'reset-mid.env'
                worker_only = all(set(n.get('roles') or []) == {'worker'} for n in run_cfg['nodes'])
                env_text = export_env(run_cfg) + ("VALIDATION_SCOPE='workers'\n" if worker_only else '')
                private_write(env_path, env_text.encode('utf-8'))
                rc, stdout, stderr = self.machine_id_reset_runner(env_path, normalized_nodes, env)
                if rc != 0:
                    detail = (stderr or stdout or '').strip()[-800:]
                    fail(409, 'reset_machine_id_failed', f'受控重建 machine-id 失败：{detail or "请查看控制端权限与 SSH 连通性"}')
                return {
                    'ok': True,
                    'nodes': normalized_nodes,
                    'output': stdout.strip(),
                }
            finally:
                shutil.rmtree(str(reset_dir), ignore_errors=True)
        finally:
            env.clear()

    def inspect_log(self, body):
        """Read tail lines of a log file or directory under executor data/work roots for in-browser troubleshooting."""
        if not isinstance(body, dict) or not isinstance(body.get('path'), str) or not body['path'].strip():
            fail(400, 'invalid_path', '请提供有效的日志路径。')
        raw_lines = body.get('lines', 120)
        try:
            max_lines = max(10, min(500, int(raw_lines)))
        except (TypeError, ValueError):
            max_lines = 120
        try:
            target = Path(body['path'].strip()).resolve(strict=True)
        except OSError:
            fail(404, 'log_not_found', '目标日志路径不存在或不可访问。')
        allowed_roots = (self.data.resolve(), self.work.resolve())
        if not any(target == r or r in target.parents for r in allowed_roots):
            fail(403, 'forbidden_path', '仅允许查看当前执行器运行目录下的日志文件。')
        def _extract_error_snippet(text):
            lines = [ln for ln in text.splitlines() if ln.strip()]
            if not lines:
                return ''
            anchor = -1
            for idx in range(len(lines) - 1, -1, -1):
                ln = lines[idx]
                if any(tok in ln for tok in ('Error: task ', 'Traceback (most recent call last):', 'FATAL', '[ERROR]')):
                    anchor = idx
                    break
            if anchor >= 0:
                start = max(0, anchor - 1)
                return '\n'.join(lines[start:start + 24])
            err_hits = [
                idx for idx, ln in enumerate(lines)
                if any(tok in ln for tok in ('stderr:', 'error:', 'Error:', 'FAILED!', 'failed'))
            ]
            if err_hits:
                start = max(0, err_hits[-1] - 6)
                return '\n'.join(lines[start:err_hits[-1] + 10])
            return '\n'.join(lines[-20:])

        files = []
        if target.is_file():
            try:
                text = target.read_text(encoding='utf-8', errors='replace')
                tail = '\n'.join(text.splitlines()[-max_lines:])
                files.append({
                    'name': target.name, 'path': str(target),
                    'size': target.stat().st_size, 'content': tail,
                    'summary': _extract_error_snippet(text),
                })
            except OSError as exc:
                fail(500, 'log_read_failed', f'读取日志失败：{exc}')
        elif target.is_dir():
            candidates = sorted(
                (p for p in target.iterdir() if p.is_file() and not p.is_symlink() and p.suffix == '.log'),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for p in candidates[:8]:
                try:
                    text = p.read_text(encoding='utf-8', errors='replace')
                    tail = '\n'.join(text.splitlines()[-max_lines:])
                    files.append({
                        'name': p.name, 'path': str(p),
                        'size': p.stat().st_size, 'content': tail,
                        'summary': _extract_error_snippet(text),
                    })
                except OSError:
                    continue
        return {'ok': True, 'path': str(target), 'is_dir': target.is_dir(), 'files': files}

    def probe_nodes(self, config, credentials=None):
        """Run read-only check.sh --collect-only for configured nodes without mutating state."""
        self._source_check()
        try:
            config = normalize_config(config)
        except ModelError as error:
            fail(400, 'invalid_config', str(error))
        if not config['nodes']:
            fail(400, 'no_nodes', '请先添加至少一个节点。')
        settings = config['settings']
        for idx, node in enumerate(config['nodes'], 1):
            node['password_env'] = 'RISE_WEB_NODE_%s_PASSWORD' % idx if node['connection'] == 'ssh' else ''
        config = normalize_config(config)
        self._inputs(config)
        creds = {} if credentials is None else credentials
        if not isinstance(creds, dict):
            fail(400, 'invalid_credentials', 'credentials 必须是对象。')
        allowed_creds = {'harbor'} | {'node:' + n['name'] for n in config['nodes'] if n.get('name')}
        if set(creds) - allowed_creds:
            fail(400, 'invalid_credentials', '凭据键必须是 harbor 或当前节点名称。')
        for val in creds.values():
            self._validate_secret_text(val)
        env = self._base_env()
        try:
            any_ssh_pw = False
            for node in config['nodes']:
                if node['connection'] != 'ssh':
                    continue
                secret = creds.get('node:' + node['name'], '')
                if settings['SSH_AUTH_MODE'] == 'password' and not secret:
                    fail(400, 'missing_credentials', '密码认证模式下探测节点需填写节点 %s 的 SSH 密码。' % node['name'])
                if secret:
                    env[node['password_env']] = secret
                    any_ssh_pw = True
            if settings['SSH_AUTH_MODE'] == 'bootstrap' and any_ssh_pw:
                env['BOOTSTRAP'] = '1'
            probe_dir = protected_directory(self.work / ('.probe-' + uuid.uuid4().hex), self.trusted_uid)
            try:
                env_path = probe_dir / 'probe.env'
                worker_only = all(set(n.get('roles') or []) == {'worker'} for n in config['nodes'])
                env_text = export_env(config) + ("VALIDATION_SCOPE='workers'\n" if worker_only else '')
                private_write(env_path, env_text.encode('utf-8'))
                run_dir = probe_dir / 'run'
                rc, tail = self.probe_runner(env_path, run_dir, env)
                checks_file = run_dir / 'checks.json'
                if not checks_file.is_file():
                    fail(400, 'probe_failed', '节点探测未能生成检查报告：' + (tail.strip() or '请核对配置与控制端连通性。'))
                checks = strict_json(checks_file.read_text(encoding='utf-8'))
                summary_file = run_dir / 'summary.json'
                summary_map = {}
                if summary_file.is_file():
                    for item in strict_json(summary_file.read_text(encoding='utf-8')):
                        summary_map[item.get('name', '')] = item
                global_errors = list(checks.get('global_errors') or [])
                dup_fields_seen = {
                    err.get('field') for err in global_errors
                    if isinstance(err, dict) and err.get('code') == 'duplicate_node_identity' and err.get('field')
                }
                identity_conflicts_by_node = {}
                for field_key, field_label in (
                    ('machine_id', 'machine_id'),
                    ('uuid', 'product_uuid'),
                ):
                    groups = {}
                    for s_name, s_item in summary_map.items():
                        val = str(s_item.get(field_key) or '').strip()
                        if val:
                            groups.setdefault(val, []).append(s_name)
                    colliding_groups = [(val, sorted(names)) for val, names in groups.items() if len(names) > 1]
                    if not colliding_groups:
                        continue
                    for val, names in colliding_groups:
                        for n_name in names:
                            others = [o for o in names if o != n_name]
                            identity_conflicts_by_node.setdefault(n_name, []).append(
                                '节点标识重复:%s 与 %s 相同（%s），请检查克隆虚机' % (field_label, '、'.join(others), val)
                            )
                    if field_key not in dup_fields_seen:
                        desc = '；'.join('%s（%s=%s）' % ('、'.join(names), field_label, val) for val, names in colliding_groups)
                        all_nodes = sorted({n for _, names in colliding_groups for n in names})
                        global_errors.append({
                            'code': 'duplicate_node_identity',
                            'field': field_key,
                            'nodes': all_nodes,
                            'message': '节点标识重复（%s）：%s；多见于同模板克隆虚机，请先重建唯一 machine-id 或 BIOS UUID' % (field_label, desc),
                        })
                node_by_name = {n['name']: n for n in config['nodes']}
                probed = []
                for item in checks.get('nodes', []):
                    name = item.get('node', '')
                    report = summary_map.get(name, {})
                    id_log = run_dir / 'reports' / name / 'identity.log'
                    os_id = os_ver = os_detail = raw_arch = cgroup_ver = ''
                    managed_harbor = False
                    binaries = set()
                    if id_log.is_file():
                        for line in id_log.read_text(encoding='utf-8', errors='replace').splitlines():
                            if line.startswith('RISE_OS='):
                                os_id = line.split('=', 1)[1]
                            elif line.startswith('RISE_OS_VERSION='):
                                os_ver = line.split('=', 1)[1]
                            elif line.startswith('RISE_OS_DETAIL='):
                                os_detail = line.split('=', 1)[1]
                            elif line.startswith('RISE_ARCH='):
                                raw_arch = line.split('=', 1)[1]
                            elif line.startswith('RISE_BINARY='):
                                binaries.add(line.split('=', 1)[1].strip())
                            elif line.startswith('RISE_CGROUP_VERSION='):
                                cgroup_ver = line.split('=', 1)[1].strip()
                            elif line.strip() == 'RISE_MANAGED_HARBOR=1':
                                managed_harbor = True
                    podman_installed = 'podman' in binaries
                    arch = self._norm_arch(report.get('arch') or raw_arch)
                    os_pkg = self._map_os_package(os_id, os_ver, os_detail)
                    disks, existing_mounts, rec_mode, root_mount = _parse_node_storage(
                        run_dir / 'reports' / name / 'BLOCKS.json',
                        run_dir / 'reports' / name / 'MOUNTS.json',
                    )
                    node_cfg = node_by_name.get(name, {})
                    conflicts = list(report.get('conflicts', []))
                    extra_id_conflicts = identity_conflicts_by_node.get(name, [])
                    for id_conflict in extra_id_conflicts:
                        if id_conflict not in conflicts:
                            conflicts.append(id_conflict)
                    conflicts_detail, cleanable_services = _classify_node_conflicts(conflicts, managed_harbor=managed_harbor)
                    capacity_warnings = _evaluate_node_capacity(
                        node_cfg, settings, root_mount, existing_mounts, disks,
                    )
                    node_status = item.get('status', 'unknown')
                    if extra_id_conflicts and node_status == 'passed':
                        node_status = 'collected_with_conflicts'
                    probed.append({
                        'name': name,
                        'ip': report.get('ip') or node_cfg.get('internal_address', ''),
                        'status': node_status,
                        'arch': arch,
                        'os_id': os_id,
                        'os_version': os_ver,
                        'os_package': os_pkg,
                        'hostname': report.get('hostname', ''),
                        'machine_id': report.get('machine_id', ''),
                        'cgroup_version': cgroup_ver,
                        'managed_harbor': managed_harbor,
                        'podman_installed': podman_installed,
                        'conflicts': conflicts,
                        'conflicts_detail': conflicts_detail,
                        'cleanable_services': cleanable_services,
                        'error_summary': item.get('error_summary', ''),
                        'disks': disks,
                        'root_mount': root_mount,
                        'existing_mounts': existing_mounts,
                        'capacity_warnings': capacity_warnings,
                        'recommended_data_mode': rec_mode,
                    })
                external_registry = None
                vips = []
                if not worker_only:
                    if settings.get('REGISTRY_MODE') == 'external-registry':
                        external_registry = _probe_external_registry(settings, creds)
                    vips = _probe_vips(settings, config['nodes'], env)
                ext_ok = (external_registry is None) or (external_registry.get('status') == 'passed')
                vips_ok = all(v.get('status') == 'passed' for v in vips)
                return {
                    'ok': rc == 0 and not global_errors and ext_ok and vips_ok,
                    'exit_code': rc,
                    'nodes': probed,
                    'global_errors': global_errors,
                    'external_registry': external_registry,
                    'vips': vips,
                }
            finally:
                shutil.rmtree(str(probe_dir), ignore_errors=True)
        finally:
            env.clear()

    def _cluster_dirs(self):
        return state_store.discover_state_dirs(
            self.cluster_dir,
            project_root=self.project,
            path_guard=lambda p, directory=False: protected_path(p, self.trusted_uid, directory=directory),
        )

    def _read_cluster_record(self, state_dir):
        return state_store.inspect_cluster(
            state_dir,
            import_env,
            path_guard=lambda p, directory=False: protected_path(p, self.trusted_uid, directory=directory),
        )

    def clusters(self):
        items = []
        for state_dir in self._cluster_dirs():
            try:
                summary, _ = self._read_cluster_record(state_dir)
                items.append(summary)
            except (OSError, ValueError, ModelError, ExecutionError):
                continue
        return {'clusters': items}

    def expand_workers(self, body):
        allowed_keys = ({'request_id', 'cluster_name', 'new_nodes', 'credentials', 'debug'},
                        {'request_id', 'cluster_name', 'new_nodes', 'credentials', 'debug', 'state_dir'},
                        {'request_id', 'cluster_name', 'new_nodes', 'credentials', 'debug', 'confirm_cluster'},
                        {'request_id', 'cluster_name', 'new_nodes', 'credentials', 'debug', 'state_dir', 'confirm_cluster'})
        if not isinstance(body, dict) or set(body) not in allowed_keys:
            fail(400, 'invalid_request', '扩容请求字段不完整或包含不支持的字段。')
        identifier = body['request_id']
        if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
            fail(400, 'invalid_id', 'request_id 必须为 UUID v4。')
        cluster = body['cluster_name']
        if not isinstance(cluster, str) or not CLUSTER.fullmatch(cluster):
            fail(400, 'invalid_cluster', '集群名称无效。')
        if type(body['debug']) is not bool:
            fail(400, 'invalid_request', 'debug 必须是布尔值。')
        raw_nodes = body['new_nodes']
        if not isinstance(raw_nodes, list) or not 1 <= len(raw_nodes) <= 32:
            fail(400, 'invalid_nodes', 'new_nodes 必须为 1–32 项节点数组。')

        requested_state = body.get('state_dir')
        matches = []
        for candidate in self._cluster_dirs():
            try:
                summary, parsed = self._read_cluster_record(candidate)
            except (OSError, ValueError, ModelError, ExecutionError):
                continue
            if summary['cluster_name'] != cluster:
                continue
            if requested_state and os.path.realpath(str(candidate)) != os.path.realpath(str(requested_state)):
                continue
            matches.append((candidate, summary, parsed))
        if not matches:
            fail(404, 'cluster_not_found', '未找到匹配的可扩容受管集群状态目录。')
        if len(matches) > 1:
            fail(409, 'ambiguous_cluster', '存在多个同名集群状态目录，请指定 state_dir。')
        state_dir, summary, existing = matches[0]
        if summary['pending_expansion']:
            fail(409, 'expansion_pending', '该集群存在未完成的扩容标记，请先通过 CLI 核查。')
        if summary['deployment_status'] != 'complete':
            fail(409, 'cluster_not_complete', '只有已完成交付（complete）的集群才支持在线扩容 Worker。')

        try:
            norm = normalize_config({'schema_version': 1, 'settings': existing['settings'], 'nodes': raw_nodes})
        except ModelError as error:
            fail(400, 'invalid_config', str(error))
        new_nodes = norm['nodes']
        existing_names = {n['name'] for n in existing['nodes']}
        existing_ips = {n['address'] for n in existing['nodes']} | {n['internal_address'] for n in existing['nodes']}
        seen_names, seen_ips = set(), set()
        for idx, node in enumerate(new_nodes, 1):
            if set(node.get('roles') or []) != {'worker'}:
                fail(400, 'invalid_worker_roles', '在线扩容仅允许纯 worker 角色，禁止包含 control_plane、etcd 或 registry。')
            if node.get('data_mode') not in ('native', 'existing', 'provision', 'auto', 'format'):
                fail(400, 'unsupported_storage', '数据策略必须为 native、existing、provision、auto 或 format。')
            if node.get('data_mode') == 'format' and not (node.get('device') or '').strip():
                fail(400, 'device_required', '新增节点 %s 选择了 format 数据策略，必须指定整盘设备路径。' % node['name'])
            if not re.fullmatch(r'[a-z][a-z0-9-]*', node.get('name', '')):
                fail(400, 'invalid_node_name', '新节点名称必须为小写字母开头的字母、数字或连字符。')
            for ip_key in ('address', 'internal_address'):
                try:
                    ipaddress.IPv4Address(node.get(ip_key, ''))
                except ipaddress.AddressValueError:
                    fail(400, 'invalid_ip', '节点 %s 的 IPv4 地址无效。' % node['name'])
            if node['name'] in existing_names or node['name'] in seen_names:
                fail(400, 'duplicate_node', '新增节点名称与原集群或批内节点重复：%s。' % node['name'])
            for ip_val in (node['address'], node['internal_address']):
                if ip_val in existing_ips:
                    fail(400, 'duplicate_ip', '新增节点 IP 与原集群重复：%s。' % ip_val)
            if node['internal_address'] in seen_ips:
                fail(400, 'duplicate_ip', '新增节点内部 IP 重复：%s。' % node['internal_address'])
            seen_names.add(node['name'])
            seen_ips.add(node['internal_address'])
            node['password_env'] = 'RISE_WEB_NEW_NODE_%s_PASSWORD' % idx if node['connection'] == 'ssh' else ''

        creds = body['credentials']
        if not isinstance(creds, dict):
            fail(400, 'invalid_credentials', 'credentials 必须是对象。')
        allowed_creds = {'harbor'} | {'node:' + n['name'] for n in new_nodes}
        if set(creds) - allowed_creds:
            fail(400, 'invalid_credentials', '凭据键必须是 harbor 或新增节点名称。')
        for val in creds.values():
            self._validate_secret_text(val)

        reg_mode = summary['registry_mode']
        need_harbor = summary['components'] != 'k8s' and reg_mode != 'external-registry'
        need_ext_auth = reg_mode == 'external-registry' and bool((summary.get('registry_username') or '').strip())
        if reg_mode == 'external-registry' and not need_ext_auth and creds.get('harbor', ''):
            fail(400, 'invalid_credentials', '外部仓库账号为空（匿名模式）时，不允许单独填写密码。')
        harbor_pw = ''
        if need_harbor:
            harbor_pw = creds.get('harbor') or DEFAULT_HARBOR_PASSWORD
            if not re.fullmatch(r'[A-Za-z0-9.!_@%+=:-]{12,128}', harbor_pw):
                fail(400, 'invalid_credentials', 'Harbor 密码需 12–128 位，字符范围与 CLI 一致。')
        elif need_ext_auth:
            harbor_pw = creds.get('harbor', '')
            if not harbor_pw:
                fail(400, 'missing_credentials', '已配置外部仓库账号（%s），扩容 Worker 必须填写仓库密码。' % summary['registry_username'])
        if summary['ssh_auth_mode'] == 'password':
            for node in new_nodes:
                if node['connection'] == 'ssh' and not creds.get('node:' + node['name']):
                    fail(400, 'missing_credentials', '密码认证模式下需填写新节点 %s 的 SSH 密码。' % node['name'])

        allow_format = any(n.get('data_mode') in DESTRUCTIVE_DATA_MODES for n in new_nodes)
        if allow_format:
            confirm_cluster = body.get('confirm_cluster', '')
            if not isinstance(confirm_cluster, str) or not confirm_cluster:
                fail(400, 'confirmation_required', '新增节点包含 provision/format/auto 存储策略时，必须输入集群名确认磁盘初始化风险。')
            if confirm_cluster != cluster:
                fail(409, 'confirmation_mismatch', '确认集群名称与目标集群（%s）不一致。' % cluster)

        binding = {'op': 'expand_workers', 'request_id': identifier, 'cluster_name': cluster,
                   'state_dir': str(state_dir), 'new_nodes': new_nodes, 'debug': body['debug']}
        if allow_format:
            binding['confirm_cluster'] = cluster
        with self.lock:
            if identifier in self.jobs:
                return self._verify_idempotency(identifier, binding)
            if self.closed:
                fail(503, 'executor_closing', '执行器正在关闭。')
            if any(job['state'] in ACTIVE for job in self.jobs.values()) or state_store.is_cluster_locked(state_dir):
                fail(409, 'job_busy', '已有部署或扩容任务执行中；不自动排队。')
            self._source_check()
            env = self._base_env()
            if need_harbor or need_ext_auth:
                env['HARBOR_PASSWORD'] = harbor_pw
            if allow_format:
                env['RISE_ALLOW_FORMAT'] = 'true'
                env['RISE_CONFIRM_CLUSTER'] = cluster
            for node in new_nodes:
                secret = creds.get('node:' + node['name'], '')
                if node['connection'] == 'ssh' and secret:
                    env[node['password_env']] = secret
            columns = [f['key'] for f in schema()['node_fields']]
            rows = ['|'.join(','.join(n[c]) if isinstance(n[c], list) else str(n[c]) for c in columns) for n in new_nodes]
            workers_text = '# Web 提交的新增 worker 清单\nNEW_NODES=' + _quote('\n'.join(rows)) + '\n'
            try:
                directory = protected_directory(self.jobs_dir / identifier, self.trusted_uid)
                if self.cluster_dir in state_dir.parents:
                    runs_dir = protected_directory(state_dir.parent / 'runs', self.trusted_uid)
                    ledger_dir = protected_directory(state_dir.parent / 'ledger', self.trusted_uid)
                    env['RISE_RUNS_DIR'] = str(runs_dir)
                    env['RISE_LEDGER_DIR'] = str(ledger_dir)
                else:
                    runs_dir = self.project / 'logs' / cluster
                    ledger_dir = runs_dir / 'ledger'
                workers_path = directory / 'workers.env'
                private_write(workers_path, workers_text.encode('utf-8'))
                private_write(directory / 'binding.json', encoded(binding))
                private_write(directory / 'output.log', b'')
                now = stamp()
                job = {'id': identifier, 'state': 'queued', 'cluster_name': cluster, 'created_at': now, 'updated_at': now,
                       'exit_code': None, 'stop_requested': False, 'message': '已提交 Worker 扩容任务。',
                       'config_sha256': hashlib.sha256(encoded(new_nodes)).hexdigest(),
                       'config_path': str(state_dir / 'cluster.env'),
                       'workers_path': str(workers_path),
                       'state_dir': str(state_dir), 'work_dir': existing['settings'].get('WORK_DIR', ''),
                       'runs_dir': str(runs_dir), 'ledger_dir': str(ledger_dir),
                       'executor': copy.deepcopy(self.identity),
                       'operation': 'add-workers', 'stage': 'add-workers', 'debug': body['debug'],
                       'log_level': 'debug' if body['debug'] else 'info',
                       'allow_format': allow_format,
                       'binding': binding}
                state_store.record_op_start(state_dir, cluster, 'add-workers', identifier, job['config_sha256'], 'add-workers')
                self.jobs[identifier] = job
                self._save(job)
                env['DELIVERY_STOP_FILE'] = str(directory / 'stop-requested')
                thread = threading.Thread(target=self._run, args=(identifier, env), name='expand-' + identifier, daemon=False)
                self.threads[identifier] = thread
                thread.start()
            except Exception:
                fail(500, 'submission_unconfirmed', '扩容任务提交结果未确认；请核查任务记录。')
            return self._snapshot(job)

    def _find_managed_cluster(self, cluster, requested_state=None):
        matches = []
        for candidate in self._cluster_dirs():
            try:
                summary, parsed = self._read_cluster_record(candidate)
            except (OSError, ValueError, ModelError, ExecutionError):
                continue
            if summary['cluster_name'] != cluster:
                continue
            if requested_state and os.path.realpath(str(candidate)) != os.path.realpath(str(requested_state)):
                continue
            matches.append((candidate, summary, parsed))
        if not matches:
            fail(404, 'cluster_not_found', '未找到匹配的受管集群状态目录。')
        if len(matches) > 1:
            fail(409, 'ambiguous_cluster', '存在多个同名集群状态目录，请指定 state_dir。')
        return matches[0]

    def reset_cluster(self, body):
        required_keys = {'request_id', 'cluster_name', 'confirm_cluster', 'credentials', 'debug'}
        if not isinstance(body, dict) or not required_keys <= set(body) or set(body) - required_keys - {'state_dir', 'purge_etcd', 'reset_all'}:
            fail(400, 'invalid_request', '集群重置请求字段不完整或包含不支持的字段。')
        identifier = body['request_id']
        if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
            fail(400, 'invalid_id', 'request_id 必须为 UUID v4。')
        cluster = body['cluster_name']
        if not isinstance(cluster, str) or not CLUSTER.fullmatch(cluster):
            fail(400, 'invalid_cluster', '集群名称无效。')
        if type(body['debug']) is not bool:
            fail(400, 'invalid_request', 'debug 必须是布尔值。')
        purge_etcd = body.get('purge_etcd', True)
        if type(purge_etcd) is not bool:
            fail(400, 'invalid_request', 'purge_etcd 必须是布尔值。')
        reset_all = body.get('reset_all', False)
        if type(reset_all) is not bool:
            fail(400, 'invalid_request', 'reset_all 必须是布尔值。')
        confirm_cluster = body['confirm_cluster']
        if not isinstance(confirm_cluster, str) or not confirm_cluster:
            fail(400, 'confirmation_required', '必须输入目标集群名称确认重置操作。')
        if confirm_cluster != cluster:
            fail(409, 'confirmation_mismatch', '确认集群名称与目标集群（%s）不一致。' % cluster)

        state_dir, summary, existing = self._find_managed_cluster(cluster, body.get('state_dir'))
        if summary['pending_expansion']:
            fail(409, 'expansion_pending', '该集群存在未完成的扩容标记，请先通过 CLI 核查。')
        if reset_all:
            if not summary['resettable_all']:
                fail(409, 'cluster_not_resettable', '当前集群状态（%s）或回执记录不允许执行全量清理 (reset --all)。' % summary['deployment_status'])
            purge_etcd = True
            confirm_token = 'RESET-ALL:' + cluster
        else:
            if summary['components'] == 'harbor':
                fail(400, 'unsupported_operation', '仅 Harbor 部署不支持默认 reset（请使用全量清理 reset --all）。')
            if not summary['resettable']:
                fail(409, 'cluster_not_resettable', '当前集群状态（%s）或回执记录不允许执行 reset。' % summary['deployment_status'])
            confirm_token = ('RESET-AND-PURGE-ETCD:' if purge_etcd else 'RESET:') + cluster

        creds = body['credentials']
        if not isinstance(creds, dict):
            fail(400, 'invalid_credentials', 'credentials 必须是对象。')
        allowed_creds = {'node:' + n['name'] for n in existing['nodes']}
        if set(creds) - allowed_creds:
            fail(400, 'invalid_credentials', 'reset 凭据键仅接受当前集群节点名称。')
        for val in creds.values():
            self._validate_secret_text(val)

        env = self._base_env()
        nodes_copy = copy.deepcopy(existing['nodes'])
        for idx, node in enumerate(nodes_copy, 1):
            if node['connection'] == 'ssh':
                node['password_env'] = 'RISE_WEB_RESET_NODE_%s_PASSWORD' % idx
                secret = creds.get('node:' + node['name'], '')
                if summary['ssh_auth_mode'] == 'password' and not secret:
                    fail(400, 'missing_credentials', '密码认证模式下执行 reset 需填写节点 %s 的 SSH 密码。' % node['name'])
                if secret:
                    env[node['password_env']] = secret
            else:
                node['password_env'] = ''

        binding = {'op': 'reset_cluster', 'request_id': identifier, 'cluster_name': cluster,
                   'state_dir': str(state_dir), 'confirm_cluster': cluster,
                   'purge_etcd': purge_etcd, 'reset_all': reset_all, 'debug': body['debug']}
        with self.lock:
            if identifier in self.jobs:
                return self._verify_idempotency(identifier, binding)
            if self.closed:
                fail(503, 'executor_closing', '执行器正在关闭。')
            if any(job['state'] in ACTIVE for job in self.jobs.values()) or state_store.is_cluster_locked(state_dir):
                fail(409, 'job_busy', '已有部署或运维任务执行中；不自动排队。')
            self._source_check()
            reset_cfg = {'schema_version': 1, 'settings': copy.deepcopy(existing['settings']), 'nodes': nodes_copy}
            reset_cfg['settings']['STATE_DIR'] = str(state_dir)
            try:
                directory = protected_directory(self.jobs_dir / identifier, self.trusted_uid)
                if self.cluster_dir in state_dir.parents:
                    runs_dir = protected_directory(state_dir.parent / 'runs', self.trusted_uid)
                    ledger_dir = protected_directory(state_dir.parent / 'ledger', self.trusted_uid)
                    env['RISE_RUNS_DIR'] = str(runs_dir)
                    env['RISE_LEDGER_DIR'] = str(ledger_dir)
                else:
                    runs_dir = self.project / 'logs' / cluster
                    ledger_dir = runs_dir / 'ledger'
                config_path = directory / 'reset.env'
                private_write(config_path, export_env(reset_cfg).encode('utf-8'))
                private_write(directory / 'binding.json', encoded(binding))
                private_write(directory / 'output.log', b'')
                now = stamp()
                job = {'id': identifier, 'state': 'queued', 'cluster_name': cluster, 'created_at': now, 'updated_at': now,
                       'exit_code': None, 'stop_requested': False,
                       'message': '已提交全量清理 (reset --all) 任务。' if reset_all else '已提交集群重置 (reset) 任务。',
                       'config_sha256': hashlib.sha256(encoded(binding)).hexdigest(),
                       'config_path': str(config_path),
                       'state_dir': str(state_dir), 'work_dir': existing['settings'].get('WORK_DIR', ''),
                       'runs_dir': str(runs_dir), 'ledger_dir': str(ledger_dir),
                       'executor': copy.deepcopy(self.identity),
                       'operation': 'reset', 'stage': 'reset', 'debug': body['debug'],
                       'log_level': 'debug' if body['debug'] else 'info',
                       'purge_etcd': purge_etcd,
                       'reset_all': reset_all,
                       'confirm_token': confirm_token,
                       'binding': binding}
                state_store.record_op_start(state_dir, cluster, 'reset', identifier, job['config_sha256'], 'reset')
                self.jobs[identifier] = job
                self._save(job)
                env['DELIVERY_STOP_FILE'] = str(directory / 'stop-requested')
                thread = threading.Thread(target=self._run, args=(identifier, env), name='reset-' + identifier, daemon=False)
                self.threads[identifier] = thread
                thread.start()
            except Exception:
                fail(500, 'submission_unconfirmed', '集群重置任务提交结果未确认；请核查任务记录。')
            return self._snapshot(job)

    def reset_nodes_stateless(self, body):
        """Stateless full reset (--all --stateless) directly from current form config, even if runtime/ was cleared."""
        required_keys = {'request_id', 'config', 'confirm_cluster'}
        if not isinstance(body, dict) or not required_keys <= set(body) or set(body) - required_keys - {'credentials', 'debug'}:
            fail(400, 'invalid_request', '无状态清场请求字段不完整或包含不支持的字段。')
        identifier = body['request_id']
        if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
            fail(400, 'invalid_id', 'request_id 必须为 UUID v4。')
        debug = bool(body.get('debug', False))
        try:
            config = normalize_config(body['config'])
        except ModelError as error:
            fail(400, 'invalid_config', str(error))
        cluster = config['settings'].get('CLUSTER_NAME', '')
        if not CLUSTER.fullmatch(cluster):
            fail(400, 'invalid_cluster', '集群名称无效。')
        if body.get('confirm_cluster') != cluster:
            fail(409, 'confirmation_mismatch', '确认集群名称与目标集群（%s）不一致。' % cluster)
        creds = body.get('credentials') or {}
        if not isinstance(creds, dict):
            fail(400, 'invalid_credentials', 'credentials 必须是对象。')
        for val in creds.values():
            self._validate_secret_text(val)
        parsed = self._effective(config)
        state_dir = Path(parsed['settings']['STATE_DIR'])
        env = self._base_env()
        nodes_copy = copy.deepcopy(parsed['nodes'])
        for idx, node in enumerate(nodes_copy, 1):
            if node['connection'] == 'ssh':
                node['password_env'] = 'RISE_WEB_RESET_NODE_%s_PASSWORD' % idx
                secret = creds.get('node:' + node['name'], '')
                if parsed['settings']['SSH_AUTH_MODE'] == 'password' and not secret:
                    fail(400, 'missing_credentials', '密码认证模式下清场需填写节点 %s 的 SSH 密码。' % node['name'])
                if secret:
                    env[node['password_env']] = secret
            else:
                node['password_env'] = ''
        confirm_token = 'RESET-ALL:' + cluster
        binding = {'op': 'reset_nodes_stateless', 'request_id': identifier, 'cluster_name': cluster,
                   'state_dir': str(state_dir), 'confirm_cluster': cluster,
                   'purge_etcd': True, 'reset_all': True, 'stateless': True, 'debug': debug}
        with self.lock:
            if identifier in self.jobs:
                return self._verify_idempotency(identifier, binding)
            if self.closed:
                fail(503, 'executor_closing', '执行器正在关闭。')
            if any(job['state'] in ACTIVE for job in self.jobs.values()) or state_store.is_cluster_locked(state_dir):
                fail(409, 'job_busy', '已有部署或运维任务执行中；不自动排队。')
            self._source_check()
            reset_cfg = {'schema_version': 1, 'settings': copy.deepcopy(parsed['settings']), 'nodes': nodes_copy}
            try:
                directory = protected_directory(self.jobs_dir / identifier, self.trusted_uid)
                runs_dir = protected_directory(state_dir.parent / 'runs', self.trusted_uid)
                ledger_dir = protected_directory(state_dir.parent / 'ledger', self.trusted_uid)
                env['RISE_RUNS_DIR'] = str(runs_dir)
                env['RISE_LEDGER_DIR'] = str(ledger_dir)
                config_path = directory / 'reset.env'
                private_write(config_path, export_env(reset_cfg).encode('utf-8'))
                private_write(directory / 'binding.json', encoded(binding))
                private_write(directory / 'output.log', b'')
                now = stamp()
                job = {'id': identifier, 'state': 'queued', 'cluster_name': cluster, 'created_at': now, 'updated_at': now,
                       'exit_code': None, 'stop_requested': False,
                       'message': '已提交无状态全量清场 (reset --all --stateless) 任务。',
                       'config_sha256': hashlib.sha256(encoded(binding)).hexdigest(),
                       'config_path': str(config_path),
                       'state_dir': str(state_dir), 'work_dir': parsed['settings'].get('WORK_DIR', ''),
                       'runs_dir': str(runs_dir), 'ledger_dir': str(ledger_dir),
                       'executor': copy.deepcopy(self.identity),
                       'operation': 'reset', 'stage': 'reset', 'debug': debug,
                       'log_level': 'debug' if debug else 'info',
                       'purge_etcd': True, 'reset_all': True, 'stateless': True,
                       'confirm_token': confirm_token,
                       'binding': binding}
                state_store.record_op_start(state_dir, cluster, 'reset', identifier, job['config_sha256'], 'reset')
                self.jobs[identifier] = job
                self._save(job)
                env['DELIVERY_STOP_FILE'] = str(directory / 'stop-requested')
                thread = threading.Thread(target=self._run, args=(identifier, env), name='reset-' + identifier, daemon=False)
                self.threads[identifier] = thread
                thread.start()
            except Exception:
                fail(500, 'submission_unconfirmed', '无状态全量清场任务提交结果未确认；请核查任务记录。')
            return self._snapshot(job)

    def redeploy_cluster(self, body):
        required_keys = {'request_id', 'cluster_name', 'confirm_cluster', 'credentials', 'debug'}
        if not isinstance(body, dict) or not required_keys <= set(body) or set(body) - required_keys - {'state_dir', 'kube_version', 'artifact_file'}:
            fail(400, 'invalid_request', '重新部署请求字段不完整或包含不支持的字段。')
        identifier = body['request_id']
        if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
            fail(400, 'invalid_id', 'request_id 必须为 UUID v4。')
        cluster = body['cluster_name']
        if not isinstance(cluster, str) or not CLUSTER.fullmatch(cluster):
            fail(400, 'invalid_cluster', '集群名称无效。')
        if type(body['debug']) is not bool:
            fail(400, 'invalid_request', 'debug 必须是布尔值。')
        confirm_cluster = body['confirm_cluster']
        if not isinstance(confirm_cluster, str) or not confirm_cluster:
            fail(400, 'confirmation_required', '必须输入目标集群名称确认重新部署操作。')
        if confirm_cluster != cluster:
            fail(409, 'confirmation_mismatch', '确认集群名称与目标集群（%s）不一致。' % cluster)

        state_dir, summary, existing = self._find_managed_cluster(cluster, body.get('state_dir'))
        if summary['pending_expansion']:
            fail(409, 'expansion_pending', '该集群存在未完成的扩容标记，请先通过 CLI 核查。')
        if summary['components'] == 'harbor':
            fail(400, 'unsupported_operation', '仅 Harbor 部署不支持 redeploy。')
        if not summary['redeployable']:
            fail(409, 'cluster_not_redeployable', '只有已完成 reset 且清空 etcd 数据的集群才支持重新部署（当前状态：%s）。' % summary['deployment_status'])

        kube_version = (body.get('kube_version') or '').strip()
        if kube_version:
            supported_versions = discover_kubernetes_versions()
            if kube_version not in supported_versions:
                fail(400, 'invalid_version', '不支持的 Kubernetes 版本：%s（可选：%s）。' % (kube_version, ', '.join(supported_versions)))
        artifact_file = (body.get('artifact_file') or '').strip()
        artifact_sha256 = ''
        if artifact_file:
            try:
                resolved_artifact = Path(artifact_file).resolve(strict=True)
                mode = resolved_artifact.stat().st_mode
                if stat.S_ISDIR(mode):
                    if not (resolved_artifact / 'manifests.yaml').is_file() or not (resolved_artifact / 'SHA256SUMS').is_file():
                        fail(400, 'artifact_not_regular', '离线制品目录缺少 manifests.yaml 或 SHA256SUMS。')
                elif not stat.S_ISREG(mode):
                    fail(400, 'artifact_not_regular', '离线制品必须是目录或普通归档文件。')
            except ExecutionError:
                raise
            except OSError:
                fail(400, 'artifact_unavailable', '归档文件不存在或不可读。')
            resolved_sha = resolve_artifact_sha(self.project, artifact_file, '')
            artifact_sha256 = resolved_sha or self.artifact_sha256(artifact_file)['sha256']

        creds = body['credentials']
        if not isinstance(creds, dict):
            fail(400, 'invalid_credentials', 'credentials 必须是对象。')
        allowed_creds = {'harbor'} | {'node:' + n['name'] for n in existing['nodes']}
        if set(creds) - allowed_creds:
            fail(400, 'invalid_credentials', '凭据键仅接受 harbor 或当前集群节点名称。')
        for val in creds.values():
            self._validate_secret_text(val)

        env = self._base_env()
        reg_mode = summary['registry_mode']
        need_harbor = summary['components'] != 'k8s' and reg_mode != 'external-registry'
        need_ext_auth = reg_mode == 'external-registry' and bool((summary.get('registry_username') or '').strip())
        if reg_mode == 'external-registry' and not need_ext_auth and creds.get('harbor', ''):
            fail(400, 'invalid_credentials', '外部仓库账号为空（匿名模式）时，不允许单独填写密码。')
        if need_harbor:
            harbor_pw = creds.get('harbor') or DEFAULT_HARBOR_PASSWORD
            if not re.fullmatch(r'[A-Za-z0-9.!_@%+=:-]{12,128}', harbor_pw):
                fail(400, 'invalid_credentials', 'Harbor 密码需 12–128 位，字符范围与 CLI 一致。')
            env['HARBOR_PASSWORD'] = harbor_pw
        elif need_ext_auth:
            harbor_pw = creds.get('harbor', '')
            if not harbor_pw:
                fail(400, 'missing_credentials', '已配置外部仓库账号（%s），重新部署必须填写仓库密码。' % summary['registry_username'])
            env['HARBOR_PASSWORD'] = harbor_pw

        nodes_copy = copy.deepcopy(existing['nodes'])
        for idx, node in enumerate(nodes_copy, 1):
            if node['connection'] == 'ssh':
                node['password_env'] = 'RISE_WEB_REDEPLOY_NODE_%s_PASSWORD' % idx
                secret = creds.get('node:' + node['name'], '')
                if summary['ssh_auth_mode'] == 'password' and not secret:
                    fail(400, 'missing_credentials', '密码认证模式下执行 redeploy 需填写节点 %s 的 SSH 密码。' % node['name'])
                if secret:
                    env[node['password_env']] = secret
            else:
                node['password_env'] = ''

        binding = {'op': 'redeploy_cluster', 'request_id': identifier, 'cluster_name': cluster,
                   'state_dir': str(state_dir), 'confirm_cluster': cluster,
                   'kube_version': kube_version, 'artifact_file': artifact_file,
                   'debug': body['debug']}
        with self.lock:
            if identifier in self.jobs:
                return self._verify_idempotency(identifier, binding)
            if self.closed:
                fail(503, 'executor_closing', '执行器正在关闭。')
            if any(job['state'] in ACTIVE for job in self.jobs.values()) or state_store.is_cluster_locked(state_dir):
                fail(409, 'job_busy', '已有部署或运维任务执行中；不自动排队。')
            self._source_check()
            redeploy_cfg = {'schema_version': 1, 'settings': copy.deepcopy(existing['settings']), 'nodes': nodes_copy}
            redeploy_cfg['settings']['STATE_DIR'] = str(state_dir)
            try:
                directory = protected_directory(self.jobs_dir / identifier, self.trusted_uid)
                if self.cluster_dir in state_dir.parents:
                    runs_dir = protected_directory(state_dir.parent / 'runs', self.trusted_uid)
                    ledger_dir = protected_directory(state_dir.parent / 'ledger', self.trusted_uid)
                    env['RISE_RUNS_DIR'] = str(runs_dir)
                    env['RISE_LEDGER_DIR'] = str(ledger_dir)
                else:
                    runs_dir = self.project / 'logs' / cluster
                    ledger_dir = runs_dir / 'ledger'
                config_path = directory / 'redeploy.env'
                private_write(config_path, export_env(redeploy_cfg).encode('utf-8'))
                private_write(directory / 'binding.json', encoded(binding))
                private_write(directory / 'output.log', b'')
                now = stamp()
                job = {'id': identifier, 'state': 'queued', 'cluster_name': cluster, 'created_at': now, 'updated_at': now,
                       'exit_code': None, 'stop_requested': False, 'message': '已提交集群重新部署 (redeploy) 任务。',
                       'config_sha256': hashlib.sha256(encoded(binding)).hexdigest(),
                       'config_path': str(config_path),
                       'state_dir': str(state_dir), 'work_dir': existing['settings'].get('WORK_DIR', ''),
                       'runs_dir': str(runs_dir), 'ledger_dir': str(ledger_dir),
                       'executor': copy.deepcopy(self.identity),
                       'operation': 'redeploy', 'stage': 'redeploy', 'debug': body['debug'],
                       'log_level': 'debug' if body['debug'] else 'info',
                       'kube_version': kube_version,
                       'artifact_file': artifact_file,
                       'artifact_sha256': artifact_sha256,
                       'binding': binding}
                state_store.record_op_start(state_dir, cluster, 'redeploy', identifier, job['config_sha256'], 'redeploy')
                self.jobs[identifier] = job
                self._save(job)
                env['DELIVERY_STOP_FILE'] = str(directory / 'stop-requested')
                thread = threading.Thread(target=self._run, args=(identifier, env), name='redeploy-' + identifier, daemon=False)
                self.threads[identifier] = thread
                thread.start()
            except Exception:
                fail(500, 'submission_unconfirmed', '重新部署任务提交结果未确认；请核查任务记录。')
            return self._snapshot(job)

    def clear_recovery(self, body):
        shape(body, ('acknowledged',))
        if body['acknowledged'] is not True:
            fail(400, 'acknowledgement_required', '必须确认已完成人工核查后才能解除恢复锁。')
        with self.lock:
            if any(job['state'] in ACTIVE for job in self.jobs.values()):
                fail(409, 'job_busy', '已有部署任务执行中，不能解除恢复锁。')
            for job in self.jobs.values():
                if job.get('state') == 'interrupted':
                    job.update(
                        state='failed',
                        updated_at=stamp(),
                        message=(job.get('message') or '执行结果未知') + '（已由管理员确认解除中断恢复锁）',
                    )
                    self._save(job)
                    if job.get('state_dir'):
                        try:
                            state_store.record_op_finish(
                                job['state_dir'], job['id'], 'failed', job.get('stage') or 'all',
                                job.get('config_sha256', ''), job.get('cluster_name', ''),
                            )
                        except (OSError, state_store.StateError):
                            pass
            self.recovery_required = False
            return self.capabilities()

    def clear_claim(self, cluster_name):
        if not isinstance(cluster_name, str) or not CLUSTER.fullmatch(cluster_name):
            fail(400, 'invalid_cluster', '集群名称必须为小写字母开头的字母、数字或连字符，最多 63 位。')
        with self.lock:
            if any(job['state'] in ACTIVE for job in self.jobs.values()):
                fail(409, 'job_busy', '已有任务执行中，不能清理集群占位。')
            state_dir = self.cluster_dir / cluster_name / 'state'
            extra_markers = [
                Path(job['state_dir'] + '.workflow') / 'prepare-started'
                for job in self.jobs.values()
                if job.get('cluster_name') == cluster_name and job.get('state_dir')
            ]
            try:
                res = state_store.clear_abandoned_state(state_dir, extra_prepare_markers=extra_markers)
            except state_store.StateError as err:
                fail(err.status, err.code, err.message)
            return {
                'ok': True,
                'cluster_name': cluster_name,
                'cleared_claim': res['cleared_state'],
                'cleared_prepare_started': res['cleared_prepare_started'],
            }

    def clear_expansion(self, body):
        allowed = ({'cluster_name', 'confirm_cluster'}, {'cluster_name', 'confirm_cluster', 'state_dir'})
        if not isinstance(body, dict) or set(body) not in allowed:
            fail(400, 'invalid_request', '清理扩容占位请求字段不完整或包含不支持的字段。')
        cluster = body['cluster_name']
        if not isinstance(cluster, str) or not CLUSTER.fullmatch(cluster):
            fail(400, 'invalid_cluster', '集群名称无效。')
        confirm = body['confirm_cluster']
        if not isinstance(confirm, str) or confirm != cluster:
            fail(409, 'confirmation_mismatch', '确认集群名称与目标集群（%s）不一致。' % cluster)
        requested_state = body.get('state_dir')
        matches = []
        for candidate in self._cluster_dirs():
            try:
                summary, _ = self._read_cluster_record(candidate)
            except (OSError, ValueError, ModelError, ExecutionError):
                continue
            if summary['cluster_name'] != cluster:
                continue
            if requested_state and os.path.realpath(str(candidate)) != os.path.realpath(str(requested_state)):
                continue
            matches.append((candidate, summary))
        if not matches:
            fail(404, 'cluster_not_found', '未找到匹配的受管集群状态目录。')
        if len(matches) > 1:
            fail(409, 'ambiguous_cluster', '存在多个同名集群状态目录，请指定 state_dir。')
        state_dir, summary = matches[0]
        exp_dir = Path(str(state_dir) + '.expansion')
        with self.lock:
            if any(job['state'] in ACTIVE for job in self.jobs.values()):
                fail(409, 'job_busy', '已有任务执行中，不能清理扩容占位标记。')
            if not exp_dir.exists() and not exp_dir.is_symlink():
                fail(404, 'expansion_not_found', '当前集群不存在未完成的扩容占位标记。')
            archived = Path(str(state_dir) + '.expansion.cleared-' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S'))
            idx = 1
            while archived.exists():
                archived = Path(str(state_dir) + '.expansion.cleared-' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S') + ('-%d' % idx))
                idx += 1
            os.replace(str(exp_dir), str(archived))
            return {
                'ok': True,
                'cluster_name': cluster,
                'state_dir': str(state_dir),
                'archived_expansion': str(archived),
                'cleared_expansion': True,
            }

    def _workflow_stage_status(self, state_dir, stage):
        return state_store.workflow_stage_status(
            state_dir,
            stage,
            path_guard=lambda p, directory=False: protected_path(p, self.trusted_uid, directory=directory),
        )

    @staticmethod
    def _storage_signature(nodes):
        return [
            (
                str(n.get('name') or ''),
                str(n.get('data_path') or ''),
                str(n.get('data_mode') or ''),
                str(n.get('device') or ''),
            )
            for n in (nodes or [])
        ]

    def _resume_needs_format_confirmation(self, orig, parsed, state_dir, from_step, has_config):
        destructive = any(n.get('data_mode') in DESTRUCTIVE_DATA_MODES for n in parsed.get('nodes', []))
        if not destructive:
            return False
        prepare_done = (self._workflow_stage_status(state_dir, 'prepare') == 'succeeded')
        if not prepare_done or from_step in ('access', 'prepare'):
            return True
        if has_config:
            orig_config_path = Path(orig.get('config_path') or '')
            if not orig_config_path.is_file():
                return True
            try:
                orig_parsed = import_env(orig_config_path.read_text(encoding='utf-8'))
            except (OSError, ModelError):
                return True
            if self._storage_signature(parsed.get('nodes', [])) != self._storage_signature(orig_parsed.get('nodes', [])):
                return True
        return False

    def resume_job(self, body):
        required_keys = {'id', 'request_id', 'credentials', 'debug'}
        if not isinstance(body, dict) or not required_keys <= set(body) or set(body) - required_keys - {'config', 'force_resume', 'confirm_cluster', 'from_step'}:
            fail(400, 'invalid_request', '续跑请求字段不完整或包含不支持的字段。')
        orig_id = body['id']
        identifier = body['request_id']
        if not isinstance(orig_id, str) or not UUID.fullmatch(orig_id):
            fail(400, 'invalid_id', '原任务 ID 必须为 UUID v4。')
        if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
            fail(400, 'invalid_id', 'request_id 必须为 UUID v4。')
        if type(body['debug']) is not bool:
            fail(400, 'invalid_request', 'debug 必须是布尔值。')
        if not isinstance(body['credentials'], dict):
            fail(400, 'invalid_credentials', 'credentials 必须是对象。')
        from_step = ''
        if 'from_step' in body and body['from_step'] is not None:
            if not isinstance(body['from_step'], str):
                fail(400, 'invalid_request', 'from_step 必须为文本。')
            from_step = body['from_step'].strip()
            if from_step and from_step not in RESUMABLE_FROM_STEPS:
                fail(400, 'invalid_from_step', '不支持的重跑起始阶段: %s。' % from_step)
        has_config = 'config' in body
        if has_config and body['config'] is None:
            fail(400, 'invalid_config', '续跑配置不能为空。')
        if 'force_resume' in body:
            if type(body['force_resume']) is not bool:
                fail(400, 'invalid_request', 'force_resume 必须是布尔值。')
            force_resume = body['force_resume']
        else:
            force_resume = has_config
        normalized_submitted = None
        if has_config:
            try:
                normalized_submitted = normalize_config(body['config'])
            except ModelError as error:
                fail(400, 'invalid_config', str(error))
        binding = {
            'request_id': identifier, 'orig_id': orig_id, 'debug': body['debug'],
            'stage': 'resume', 'force_resume': force_resume,
        }
        if from_step:
            binding['from_step'] = from_step
        if 'confirm_cluster' in body:
            if not isinstance(body['confirm_cluster'], str):
                fail(400, 'invalid_request', 'confirm_cluster 必须为文本。')
            binding['confirm_cluster'] = body['confirm_cluster']
        if normalized_submitted is not None:
            binding['config_sha256'] = hashlib.sha256(encoded(normalized_submitted)).hexdigest()
        with self.lock:
            if identifier in self.jobs:
                return self._verify_idempotency(identifier, binding)
            if self.closed:
                fail(503, 'executor_closing', '执行器正在关闭。')
            if any(job['state'] in ACTIVE for job in self.jobs.values()):
                fail(409, 'job_busy', '已有部署任务执行中；不自动排队。')
            orig = self._job(orig_id)
            if orig.get('state') not in ('failed', 'stopped', 'interrupted'):
                fail(409, 'invalid_job_state', '只有失败、已停止或已中断的任务支持续跑。')
            if orig.get('stage') in ('add-workers', 'reset', 'redeploy'):
                fail(400, 'unsupported_stage', '维护操作任务不支持直接续跑，请从已有集群面板重新发起。')
            self._source_check()
            if has_config:
                parsed = self._effective(normalized_submitted)
                if parsed['settings']['CLUSTER_NAME'] != orig['cluster_name']:
                    fail(400, 'cluster_mismatch', '续跑配置中的集群名称必须与原任务一致（%s）。' % orig['cluster_name'])
                cluster = orig['cluster_name']
                state_dir = Path(parsed['settings']['STATE_DIR'])
                work_dir = parsed['settings']['WORK_DIR']
                config_sha256 = hashlib.sha256(encoded(parsed)).hexdigest()
            else:
                orig_config_path = Path(orig.get('config_path') or '')
                if not orig.get('config_path') or not orig_config_path.is_file():
                    fail(400, 'missing_config', '原任务配置文件不存在，无法续跑。')
                try:
                    parsed = import_env(orig_config_path.read_text(encoding='utf-8'))
                except (OSError, ModelError) as error:
                    fail(400, 'invalid_config', '原任务配置无法读取：%s' % error)
                for idx, node in enumerate(parsed['nodes'], 1):
                    if node['connection'] == 'ssh' and not node.get('password_env'):
                        node['password_env'] = 'RISE_WEB_NODE_%s_PASSWORD' % idx
                self._inputs(parsed)
                cluster = orig['cluster_name']
                state_dir = Path(orig['state_dir'])
                work_dir = orig.get('work_dir', '')
                config_sha256 = orig['config_sha256']
            req_creds = self._credentials(parsed, 'all')
            allowed_keys = {item['key'] for item in req_creds}
            for item_val in body['credentials'].values():
                self._validate_secret_text(item_val)
            scoped_creds = {k: v for k, v in body['credentials'].items() if k in allowed_keys}
            env = self._environment({'effective_config': parsed, 'required_credentials': req_creds}, scoped_creds)
            allow_format = self._resume_needs_format_confirmation(orig, parsed, state_dir, from_step, has_config)
            if allow_format:
                confirm_cluster = body.get('confirm_cluster', '')
                if not confirm_cluster:
                    fail(400, 'confirmation_required', '续跑配置包含新建挂载/格式化存储策略（provision/format/auto）且将执行或变更存储初始化时，必须输入集群名确认磁盘初始化风险。')
                if confirm_cluster != cluster:
                    fail(409, 'confirmation_mismatch', '确认集群名称与目标集群（%s）不一致。' % cluster)
                env['RISE_ALLOW_FORMAT'] = 'true'
                env['RISE_CONFIRM_CLUSTER'] = cluster
            if state_store.is_cluster_locked(state_dir):
                fail(409, 'job_busy', '此集群已有操作正在执行；不自动排队。')
            runs_dir = orig.get('runs_dir') or str(state_dir.parent / 'runs')
            ledger_dir = orig.get('ledger_dir') or str(state_dir.parent / 'ledger')
            state_store.record_op_start(state_dir, cluster, 'resume', identifier, config_sha256, 'resume')
            try:
                directory = protected_directory(self.jobs_dir / identifier, self.trusted_uid)
                if has_config:
                    cluster_root = protected_directory(state_dir.parent, self.trusted_uid)
                    runs_dir = str(protected_directory(cluster_root / 'runs', self.trusted_uid))
                    ledger_dir = str(protected_directory(cluster_root / 'ledger', self.trusted_uid))
                    protected_directory(work_dir, self.trusted_uid)
                    config_path = directory / 'config.env'
                    private_write(config_path, export_env(parsed).encode('utf-8'))
                else:
                    config_path = orig_config_path
                private_write(directory / 'binding.json', encoded(binding))
                private_write(directory / 'output.log', b'')
                now = stamp()
                job = {'id': identifier, 'state': 'queued', 'cluster_name': cluster, 'created_at': now, 'updated_at': now,
                       'exit_code': None, 'stop_requested': False, 'message': '已提交断点续跑 (resume) 任务。',
                       'config_sha256': config_sha256, 'config_path': str(config_path),
                       'state_dir': str(state_dir), 'work_dir': work_dir,
                       'runs_dir': str(runs_dir), 'ledger_dir': str(ledger_dir),
                       'executor': copy.deepcopy(self.identity),
                       'operation': 'resume', 'stage': 'resume', 'debug': body['debug'],
                       'log_level': 'debug' if body['debug'] else 'info',
                       'force_resume': force_resume,
                       'from_step': from_step,
                       'allow_format': allow_format,
                       'resumed_from': orig_id,
                       'binding': binding}
                self.jobs[identifier] = job
                self._save(job)
                env['RISE_RUNS_DIR'] = str(runs_dir)
                env['RISE_LEDGER_DIR'] = str(ledger_dir)
                env['DELIVERY_STOP_FILE'] = str(directory / 'stop-requested')
                thread = threading.Thread(target=self._run, args=(identifier, env), name='resume-' + identifier, daemon=False)
                self.threads[identifier] = thread
                thread.start()
            except Exception:
                fail(500, 'submission_unconfirmed', '续跑任务提交结果未确认；请核查任务记录。')
            return self._snapshot(job)

    def request(self, op, body=None):
        body = {} if body is None else body
        if op == 'capabilities':
            shape(body, ()); return self.capabilities()
        if op == 'clear_recovery':
            return self.clear_recovery(body)
        if op == 'clear_claim':
            shape(body, ('cluster_name',)); return self.clear_claim(body['cluster_name'])
        if op == 'clear_expansion':
            return self.clear_expansion(body)
        if op == 'ledger':
            shape(body, ()); return self.ledger()
        if op == 'ledger_html':
            shape(body, ()); return self.ledger_html()
        if op == 'artifact_sha256':
            shape(body, ('path',)); return self.artifact_sha256(body['path'])
        if op == 'probe_nodes':
            if set(body) not in ({'config'}, {'config', 'credentials'}):
                fail(400, 'invalid_request', '节点探测请求字段无效。')
            return self.probe_nodes(body['config'], body.get('credentials'))
        if op == 'cleanup_node_conflicts':
            return self.cleanup_node_conflicts(body)
        if op == 'reset_nodes_machine_id':
            return self.reset_nodes_machine_id(body)
        if op == 'inspect_log':
            return self.inspect_log(body)
        if op == 'clusters':
            shape(body, ()); return self.clusters()
        if op == 'expand_workers':
            return self.expand_workers(body)
        if op == 'reset_cluster':
            return self.reset_cluster(body)
        if op == 'reset_nodes_stateless':
            return self.reset_nodes_stateless(body)
        if op == 'redeploy_cluster':
            return self.redeploy_cluster(body)
        if op == 'preview':
            if set(body) not in ({'config'}, {'config', 'stage'}):
                fail(400, 'invalid_request', '预览字段不完整或包含不支持的字段。')
            return self.preview(body['config'], body.get('stage', 'all'))
        if op == 'submit':
            return self.submit(body)
        if op == 'resume':
            return self.resume_job(body)
        if op == 'list':
            shape(body, ())
            with self.lock:
                return {'jobs': [self._snapshot(job) for job in sorted(self.jobs.values(), key=lambda x: x['created_at'], reverse=True)]}
        if op == 'get':
            shape(body, ('id',))
            with self.lock:
                return self._snapshot(self._job(body['id']))
        if op == 'logs':
            shape(body, ('id', 'offset')); return self.logs(body['id'], body['offset'])
        if op == 'stop':
            shape(body, ('id',)); return self.stop(body['id'])
        fail(404, 'not_found', '执行器不支持该操作。')

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            for identifier, job in self.jobs.items():
                if job['state'] in ACTIVE:
                    try:
                        self.stop(identifier)
                    except ExecutionError:
                        pass  # Keep waiting; never force-kill on disk failure.
        for thread in self.threads.values():
            thread.join()
        fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
        os.close(self.lock_fd)
