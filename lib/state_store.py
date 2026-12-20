#!/usr/bin/env python3
"""Single-source-of-truth cluster state store shared by CLI and Web.

Replaces fragmented Web static claims (claims/<cluster>.json) and duplicated
cluster-state discovery/admissibility logic with one atomic per-cluster state
record (<state_dir>.state.json) plus a shared process-level flock
(<state_dir>.lock).

Read paths remain backward-compatible with v4.0.10.x on-disk receipts
(state/, state.deployment/, state.harbor/, state.harbor.deployment/,
state.workflow/, state.expansion/) without dual-writing legacy static claims.
"""

import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import sys

SCHEMA_VERSION = 1
ACTIVE_STATES = frozenset(('queued', 'running', 'stop_requested'))
STAGE_NAME_RE = re.compile(r'^[a-z0-9-]{1,40}$')


class StateError(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.code = code
        self.message = message
        super().__init__(message)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _strict_json(raw):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError('duplicate field')
            out[k] = v
        return out

    def invalid(_):
        raise ValueError('nonfinite number')

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)


def atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name + '.' + secrets.token_hex(12))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(tmp), str(path))
        dir_fd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if tmp.exists():
            tmp.unlink()


def state_file_path(state_dir):
    return Path(str(state_dir) + '.state.json')


def lock_file_path(state_dir):
    return Path(str(state_dir) + '.lock')


def is_cluster_locked(state_dir):
    """Return True if another process currently holds the cluster flock."""
    lf = lock_file_path(state_dir)
    if not lf.exists():
        return False
    try:
        fd = os.open(str(lf), os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


class ClusterLock:
    """Process-level non-blocking flock bound to <state_dir>.lock."""

    def __init__(self, state_dir):
        self.path = lock_file_path(state_dir)
        self.fd = None

    def acquire(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise StateError(409, 'job_busy', '此集群已有进程正在执行操作，请等待完成。')
        self.fd = fd
        return self

    def release(self):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def read_state(state_dir):
    path = state_file_path(state_dir)
    if not path.is_file():
        return None
    try:
        data = _strict_json(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError) as exc:
        raise StateError(500, 'invalid_records', f'集群状态记录损坏: {path} ({exc})')
    if not isinstance(data, dict) or data.get('schema') != SCHEMA_VERSION:
        raise StateError(500, 'invalid_records', f'集群状态记录格式无效: {path}')
    return data


def write_state(state_dir, data):
    record = dict(data)
    record['schema'] = SCHEMA_VERSION
    record['state_dir'] = str(state_dir)
    record['updated_at'] = utc_now()
    atomic_write(state_file_path(state_dir), _encoded(record))
    return record


def remove_state(state_dir):
    path = state_file_path(state_dir)
    if path.exists() or path.is_symlink():
        path.unlink()
        return True
    return False


def read_workflow_stages(state_dir, path_guard=None):
    """Read stage map and newest stage tuple from <state_dir>.workflow/*.json and state.json."""
    stages = {}
    newest = None
    record = None
    try:
        record = read_state(state_dir)
    except StateError:
        record = None
    if isinstance(record, dict):
        wf_in_state = (record.get('workflow') or {}).get('stages')
        if isinstance(wf_in_state, dict):
            for k, v in wf_in_state.items():
                if isinstance(k, str) and STAGE_NAME_RE.fullmatch(k) and isinstance(v, str):
                    stages[k] = v

    wf_dir = Path(str(state_dir) + '.workflow')
    if wf_dir.is_dir():
        if path_guard:
            path_guard(wf_dir, directory=True)
        for rec in sorted(wf_dir.glob('*.json')):
            try:
                if rec.stat().st_size > 64 * 1024:
                    continue
                if path_guard:
                    path_guard(rec, directory=False)
                val = _strict_json(rec.read_text(encoding='utf-8'))
                if isinstance(val, dict):
                    st_name = val.get('stage')
                    st_status = val.get('status')
                    if isinstance(st_name, str) and STAGE_NAME_RE.fullmatch(st_name) and isinstance(st_status, str):
                        stages[st_name] = st_status
                        item = (rec.stat().st_mtime_ns, st_name)
                        newest = max(newest, item) if newest else item
            except Exception:
                continue
    return stages, (newest[1] if newest else '')


def workflow_stage_status(state_dir, stage, path_guard=None):
    stages, _ = read_workflow_stages(state_dir, path_guard=path_guard)
    return stages.get(stage, '')


def stage_set(state_dir, stage, status, run_dir='', fingerprint=''):
    """Update a stage status in <state_dir>.state.json."""
    if not isinstance(stage, str) or not STAGE_NAME_RE.fullmatch(stage):
        raise StateError(400, 'invalid_stage', f'无效阶段名称: {stage}')
    data = read_state(state_dir) or {
        'schema': SCHEMA_VERSION,
        'cluster_name': Path(state_dir).parent.name,
        'state_dir': str(state_dir),
        'lifecycle': 'provisioning',
        'workflow': {'fingerprint': fingerprint, 'stages': {}},
    }
    wf = data.setdefault('workflow', {})
    if fingerprint:
        wf['fingerprint'] = fingerprint
    wf.setdefault('stages', {})[stage] = status
    if run_dir:
        wf['last_run'] = run_dir
    return write_state(state_dir, data)


def is_zero_mutation_access_failure(state_dir, prev_op_state='', prev_stage=''):
    """True when the previous attempt failed before mutating any node or disk."""
    if prev_op_state != 'failed':
        return False
    state_path = Path(state_dir)
    if (Path(str(state_path) + '.deployment').exists()
            or Path(str(state_path) + '.harbor.deployment').exists()
            or (state_path / 'cluster.env').exists()):
        return False
    wf_dir = Path(str(state_path) + '.workflow')
    if not wf_dir.exists():
        return prev_stage in ('prepare', 'all')
    if (wf_dir / 'prepare-started').exists():
        return False
    records = list(wf_dir.glob('*.json'))
    if not records:
        return True
    if len(records) == 1 and records[0].name == 'access.json':
        try:
            data = _strict_json(records[0].read_text(encoding='utf-8'))
            return data.get('status') in ('failed', 'running')
        except (OSError, ValueError, TypeError):
            return False
    return False


def check_submit_admission(state_dir, stage, config_sha256, jobs_by_id=None):
    """Single source of truth for fresh/staged submit admission.

    Returns dict: {'is_continuation': bool, 'reset_access_wf': bool}.
    Raises StateError(409, ...) if the cluster is already occupied or config drifted.
    """
    if is_cluster_locked(state_dir):
        raise StateError(409, 'job_busy', '此集群已有操作正在执行；不自动排队。')

    record = read_state(state_dir)
    if record is None:
        return {'is_continuation': False, 'reset_access_wf': False}

    # Resolve previous operation metadata from state_store (preferred) or jobs_by_id
    prev_op = None
    if isinstance(record, dict):
        prev_op = record.get('active_op') or record.get('last_op')
    prev_job = None
    if isinstance(prev_op, dict) and jobs_by_id and prev_op.get('job_id'):
        prev_job = jobs_by_id.get(prev_op['job_id'])

    prev_state = (prev_job or {}).get('state') or (prev_op or {}).get('state') or ''
    if isinstance(record, dict) and record.get('active_op') and not prev_state:
        prev_state = 'interrupted'
    prev_stage = (prev_job or {}).get('stage') or (prev_op or {}).get('stage') or ''
    prev_sha = (prev_job or {}).get('config_sha256') or (prev_op or {}).get('config_sha256') or ''

    if stage in ('all', 'prepare') and is_zero_mutation_access_failure(state_dir, prev_state, prev_stage):
        return {'is_continuation': True, 'reset_access_wf': True}

    if (stage in ('prepare', 'harbor', 'k8s')
            and prev_state
            and prev_state not in ACTIVE_STATES
            and prev_state != 'interrupted'
            and not (prev_stage in ('all', 'k8s') and prev_state == 'succeeded')):
        if prev_sha and prev_sha != config_sha256:
            raise StateError(
                409,
                'config_changed_between_stages',
                '分阶段提交期间集群配置已变化；请恢复原配置或由管理员通过 CLI 核查。',
            )
        return {'is_continuation': True, 'reset_access_wf': False}

    raise StateError(
        409,
        'cluster_claimed',
        '此集群已有部署任务记录；请使用原配置、页面清理占位或 CLI 核查维护。',
    )


def record_op_start(state_dir, cluster_name, op, job_id, config_sha256, stage):
    """Persist operation start atomically into <state_dir>.state.json."""
    existing = None
    try:
        existing = read_state(state_dir)
    except StateError:
        existing = None
    data = dict(existing or {})
    data['cluster_name'] = cluster_name
    data['lifecycle'] = 'expanding' if op == 'add-workers' else ('resetting' if op == 'reset' else 'provisioning')
    data['active_op'] = {
        'op': op,
        'job_id': job_id,
        'config_sha256': config_sha256,
        'stage': stage,
        'pid': os.getpid(),
        'started_at': utc_now(),
    }
    return write_state(state_dir, data)


def record_op_finish(state_dir, job_id, job_state, stage, config_sha256='', cluster_name='', reset_all=False):
    """Persist operation completion; reset --all cleanly removes state.json."""
    if job_state == 'succeeded' and stage == 'reset' and reset_all:
        remove_state(state_dir)
        return None
    existing = None
    try:
        existing = read_state(state_dir)
    except StateError:
        existing = None
    data = dict(existing or {})
    if cluster_name:
        data['cluster_name'] = cluster_name
    active = data.pop('active_op', None) or {}
    op_name = active.get('op') or stage
    sha_val = config_sha256 or active.get('config_sha256') or ''
    data['last_op'] = {
        'op': op_name,
        'job_id': job_id,
        'config_sha256': sha_val,
        'stage': stage,
        'state': job_state,
        'finished_at': utc_now(),
    }
    if job_state == 'succeeded':
        if stage in ('all', 'k8s', 'redeploy', 'add-workers', 'resume'):
            data['lifecycle'] = 'complete'
        elif stage == 'reset':
            data['lifecycle'] = 'reset'
        else:
            data['lifecycle'] = 'provisioning'
    elif job_state == 'interrupted':
        data['lifecycle'] = 'interrupted'
    else:
        data['lifecycle'] = 'failed'
    return write_state(state_dir, data)


def clear_abandoned_state(state_dir, extra_prepare_markers=()):
    """Clear abandoned cluster state.json and legacy prepare-started markers."""
    if is_cluster_locked(state_dir):
        raise StateError(409, 'job_busy', '此集群有进程正在执行，不能清理状态。')
    cleared_state = remove_state(state_dir)
    markers = {Path(str(state_dir) + '.workflow') / 'prepare-started'}
    for m in extra_prepare_markers:
        markers.add(Path(m))
    cleared_prepare = False
    for marker in markers:
        if marker.exists() or marker.is_symlink():
            marker.unlink()
            cleared_prepare = True
    return {
        'cleared_state': cleared_state,
        'cleared_prepare_started': cleared_prepare,
    }


def discover_state_dirs(cluster_dir, project_root=None, path_guard=None):
    """Discover all managed cluster state directories across Web and CLI roots."""
    candidates = []
    cluster_dir = Path(cluster_dir)
    if cluster_dir.is_dir():
        candidates.extend(sorted(cluster_dir.glob('*/state')))
        for suffix in ('*/state.deployment', '*/state.harbor', '*/state.harbor.deployment'):
            for dep in sorted(cluster_dir.glob(suffix)):
                if dep.is_dir() and (dep / 'cluster.env').is_file():
                    candidates.append(dep.parent / 'state')
    if project_root is not None:
        proj_state = Path(project_root) / 'state'
        if proj_state.is_dir():
            try:
                if path_guard:
                    path_guard(proj_state, directory=True)
                for entry in sorted(proj_state.iterdir()):
                    if entry.is_dir() and entry.name.endswith('.harbor.deployment') and (entry / 'cluster.env').is_file():
                        candidates.append(proj_state / entry.name[:-len('.harbor.deployment')])
                    elif entry.is_dir() and entry.name.endswith('.harbor') and (entry / 'cluster.env').is_file():
                        candidates.append(proj_state / entry.name[:-len('.harbor')])
                    elif entry.is_dir() and entry.name.endswith('.deployment') and (entry / 'cluster.env').is_file():
                        candidates.append(proj_state / entry.name[:-len('.deployment')])
                    else:
                        candidates.append(entry)
            except Exception:
                pass
    seen = set()
    result = []
    for path in candidates:
        receipt = Path(str(path) + '.deployment')
        harbor_state = Path(str(path) + '.harbor')
        harbor_receipt = Path(str(path) + '.harbor.deployment')
        related = [path, receipt, harbor_state, harbor_receipt]
        if not any(d.is_dir() and (d / 'cluster.env').is_file() for d in related):
            continue
        try:
            if path_guard:
                for d in related:
                    if d.exists():
                        path_guard(d, directory=True)
        except Exception:
            continue
        real = os.path.realpath(str(path))
        if real in seen:
            continue
        seen.add(real)
        result.append(path)
    return result


def inspect_cluster(state_dir, import_env_fn, path_guard=None):
    """Inspect a cluster's unified state, receipts, and allowed operations."""
    state_dir = Path(state_dir)
    receipt = Path(str(state_dir) + '.deployment')
    harbor_state = Path(str(state_dir) + '.harbor')
    harbor_receipt = Path(str(state_dir) + '.harbor.deployment')
    if not receipt.is_dir() or not ((receipt / 'status').is_file() or (receipt / 'cluster.env').is_file()):
        if harbor_receipt.is_dir():
            receipt = harbor_receipt
    env_path = None
    for cand in (state_dir / 'cluster.env', receipt / 'cluster.env',
                 harbor_state / 'cluster.env', harbor_receipt / 'cluster.env'):
        if cand.is_file():
            env_path = cand
            break
    if env_path is None:
        env_path = receipt / 'cluster.env'
    if path_guard:
        path_guard(env_path, directory=False)
    parsed = import_env_fn(env_path.read_text(encoding='utf-8'))
    settings = parsed['settings']

    dep_status = 'unknown'
    status_file = receipt / 'status'
    if status_file.is_file():
        try:
            dep_status = status_file.read_text(encoding='utf-8').strip() or 'unknown'
        except OSError:
            dep_status = 'unknown'

    etcd_cleared = False
    cleared_file = receipt / 'etcd-data-cleared'
    if cleared_file.is_file():
        try:
            etcd_cleared = cleared_file.read_text(encoding='utf-8').strip() == 'true'
        except OSError:
            etcd_cleared = False

    pending_expansion = Path(str(state_dir) + '.expansion').exists()
    components = settings.get('COMPONENTS', 'all')
    has_reset_receipt = (
        (receipt / 'id').is_file()
        and (receipt / 'last-run').is_file()
        and (receipt / 'identity.json').is_file()
    )

    harbor_ca_path = ''
    work_dir_str = settings.get('WORK_DIR') or ''
    ca_candidates = [state_dir / 'harbor-ca.pem', harbor_state / 'harbor-ca.pem']
    if work_dir_str:
        ca_candidates.append(Path(work_dir_str) / 'pki' / 'root.crt')
    for ca_cand in ca_candidates:
        try:
            if ca_cand.is_file():
                if path_guard:
                    path_guard(ca_cand, directory=False)
                harbor_ca_path = str(ca_cand)
                break
        except Exception:
            continue

    wf_stages, _ = read_workflow_stages(state_dir, path_guard=path_guard)
    live_locked = is_cluster_locked(state_dir)

    summary = {
        'cluster_name': settings.get('CLUSTER_NAME', state_dir.name),
        'state_dir': str(state_dir),
        'kube_version': settings.get('KUBE_VERSION', ''),
        'artifact_file': settings.get('ARTIFACT_FILE', ''),
        'components': components,
        'endpoint_type': settings.get('ENDPOINT_TYPE', 'local'),
        'registry_mode': settings.get('REGISTRY_MODE', 'harbor'),
        'external_registry_url': settings.get('EXTERNAL_REGISTRY_URL', ''),
        'registry_username': settings.get('REGISTRY_USERNAME', ''),
        'registry_upload': settings.get('REGISTRY_UPLOAD', True),
        'registry_skip_tls_verify': settings.get('REGISTRY_SKIP_TLS_VERIFY', False),
        'harbor_domain': settings.get('HARBOR_DOMAIN', ''),
        'harbor_vip': settings.get('HARBOR_VIP', ''),
        'harbor_port': settings.get('HARBOR_PORT', 443),
        'harbor_ca_path': harbor_ca_path,
        'ssh_auth_mode': settings.get('SSH_AUTH_MODE', 'bootstrap'),
        'ssh_key': settings.get('SSH_KEY', '/root/.ssh/rise_deploy'),
        'deployment_status': dep_status,
        'etcd_data_cleared': etcd_cleared,
        'pending_expansion': pending_expansion,
        'live_locked': live_locked,
        'expandable': dep_status == 'complete' and not pending_expansion and components != 'harbor',
        'resettable': dep_status in ('complete', 'running', 'interrupted') and not pending_expansion and components != 'harbor' and has_reset_receipt,
        'resettable_all': dep_status in ('complete', 'running', 'interrupted', 'reset') and not pending_expansion and has_reset_receipt,
        'redeployable': dep_status == 'reset' and etcd_cleared and not pending_expansion and components != 'harbor',
        'nodes': [
            {
                'name': n['name'],
                'address': n['address'],
                'internal_address': n['internal_address'],
                'arch': n['arch'],
                'os': n['os'],
                'roles': n['roles'],
            }
            for n in parsed['nodes']
        ],
        'workflow_stages': wf_stages,
    }
    return summary, parsed


def _cli():
    parser = argparse.ArgumentParser(description='Unified cluster state store CLI')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_ins = sub.add_parser('inspect')
    p_ins.add_argument('--state-dir', required=True)

    p_set = sub.add_parser('stage-set')
    p_set.add_argument('--state-dir', required=True)
    p_set.add_argument('--stage', required=True)
    p_set.add_argument('--status', required=True)
    p_set.add_argument('--run-dir', default='')
    p_set.add_argument('--fingerprint', default='')

    p_start = sub.add_parser('op-start')
    p_start.add_argument('--state-dir', required=True)
    p_start.add_argument('--cluster', default='')
    p_start.add_argument('--op', required=True)
    p_start.add_argument('--stage', required=True)
    p_start.add_argument('--job-id', default='')
    p_start.add_argument('--config-sha', default='')

    p_fin = sub.add_parser('op-finish')
    p_fin.add_argument('--state-dir', required=True)
    p_fin.add_argument('--state', required=True, choices=('succeeded', 'failed', 'stopped', 'interrupted'))
    p_fin.add_argument('--stage', required=True)
    p_fin.add_argument('--job-id', default='')
    p_fin.add_argument('--cluster', default='')
    p_fin.add_argument('--config-sha', default='')
    p_fin.add_argument('--reset-all', action='store_true')

    p_lock = sub.add_parser('lock-status')
    p_lock.add_argument('--state-dir', required=True)

    p_arch = sub.add_parser('archive-all')
    p_arch.add_argument('--state-dir', required=True)

    args = parser.parse_args()
    if args.cmd == 'inspect':
        web_dir = Path(__file__).resolve().parent.parent / 'web'
        if str(web_dir) not in sys.path:
            sys.path.insert(0, str(web_dir))
        from config_model import import_env
        summary, _ = inspect_cluster(args.state_dir, import_env)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif args.cmd == 'stage-set':
        rec = stage_set(args.state_dir, args.stage, args.status, args.run_dir, args.fingerprint)
        print(json.dumps(rec, ensure_ascii=False))
    elif args.cmd == 'op-start':
        cluster = args.cluster or Path(args.state_dir).parent.name
        rec = record_op_start(args.state_dir, cluster, args.op, args.job_id, args.config_sha, args.stage)
        print(json.dumps(rec, ensure_ascii=False))
    elif args.cmd == 'op-finish':
        rec = record_op_finish(
            args.state_dir, args.job_id, args.state, args.stage,
            config_sha256=args.config_sha, cluster_name=args.cluster, reset_all=args.reset_all,
        )
        print(json.dumps(rec if rec is not None else {'removed': True}, ensure_ascii=False))
    elif args.cmd == 'lock-status':
        print(json.dumps({'locked': is_cluster_locked(args.state_dir)}, ensure_ascii=False))
    elif args.cmd == 'archive-all':
        removed = remove_state(args.state_dir)
        print(json.dumps({'removed': removed}, ensure_ascii=False))


if __name__ == '__main__':
    try:
        _cli()
    except StateError as err:
        print(f'[state_store ERROR] {err.code}: {err.message}', file=sys.stderr)
        sys.exit(1)
