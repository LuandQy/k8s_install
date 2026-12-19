#!/usr/bin/env python3
"""OS dependency bundle catalog, detection, matching, and checksum verification."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

LEGACY_TO_CANONICAL = {
    'ubuntu-22.04-debs': 'ubuntu2204',
    'ubuntu-24.04-debs': 'ubuntu2404',
    'kylin-v10SP3-2403-rpms': 'kylinv10sp3-2403',
}

CANONICAL_LABELS = {
    'almalinux90': 'AlmaLinux 9.0',
    'anolis23': 'Anolis OS 23',
    'anolis23.1': 'Anolis OS 23.1',
    'anolis23.2': 'Anolis OS 23.2',
    'anolis23.3': 'Anolis OS 23.3',
    'anolis23.4': 'Anolis OS 23.4',
    'anolis8': 'Anolis OS 8',
    'anolis8.6-anck': 'Anolis OS 8.6 ANCK',
    'anolis8.6-rhck': 'Anolis OS 8.6 RHCK',
    'centos7': 'CentOS 7 (amd64)',
    'centos8': 'CentOS 8',
    'centos9': 'CentOS Stream 9',
    'centos10': 'CentOS Stream 10',
    'debian10': 'Debian 10',
    'debian11': 'Debian 11',
    'debian12': 'Debian 12',
    'kylinv10sp1': 'Kylin V10 SP1',
    'kylinv10sp2': 'Kylin V10 SP2',
    'kylinv10sp3': 'Kylin V10 SP3',
    'kylinv10sp3-2403': 'Kylin V10 SP3 2403',
    'openeuler22.03sp1': 'openEuler 22.03 LTS SP1',
    'openeuler22.03sp2': 'openEuler 22.03 LTS SP2',
    'openeuler22.03sp3': 'openEuler 22.03 LTS SP3',
    'openeuler22.03sp4': 'openEuler 22.03 LTS SP4',
    'openeuler24.03': 'openEuler 24.03 LTS',
    'openeuler24.03sp1': 'openEuler 24.03 LTS SP1',
    'openeuler24.03sp2': 'openEuler 24.03 LTS SP2',
    'openeuler24.03sp3': 'openEuler 24.03 LTS SP3',
    'openeuler24.03sp4': 'openEuler 24.03 LTS SP4',
    'rhel8.6': 'RHEL 8.6',
    'rhel9': 'RHEL 9',
    'rhel10': 'RHEL 10',
    'rocky8': 'Rocky Linux 8',
    'rocky9': 'Rocky Linux 9',
    'ubuntu1804': 'Ubuntu 18.04',
    'ubuntu2004': 'Ubuntu 20.04',
    'ubuntu2204': 'Ubuntu 22.04',
    'ubuntu2404': 'Ubuntu 24.04',
    'uos20-1070a': 'UOS Server 20 (1070a)',
    'uos20-1070e': 'UOS Server 20 (1070e)',
    'uos20-1070u1a': 'UOS Server 20 (1070u1a)',
    'uos20-1070u1e': 'UOS Server 20 (1070u1e)',
}

_TARBALL_RE = re.compile(r'^k8s-depends_(.+)_(amd64|arm64)\.tgz$')
_SAFE_KEY_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._-]*$')


def default_deps_dir():
    root = Path(__file__).resolve().parent.parent
    try:
        from assets_path import deps_dir as _resolve_deps_dir
        return _resolve_deps_dir(root)
    except ImportError:
        bundled = root / 'assets' / 'deps'
        return bundled if bundled.exists() else root / 'deps'


def clean_field(value):
    return (value or '').strip().strip('"').strip("'")


def canonical_key(os_value):
    value = clean_field(os_value)
    if value in LEGACY_TO_CANONICAL:
        return LEGACY_TO_CANONICAL[value]
    return value


def discovered_keys(deps_dir):
    keys = {}
    if deps_dir and Path(deps_dir).is_dir():
        for item in sorted(Path(deps_dir).iterdir()):
            m = _TARBALL_RE.match(item.name)
            if m and item.is_file():
                os_key, arch = m.group(1), m.group(2)
                keys.setdefault(os_key, set()).add(arch)
    return keys


def valid_keys(deps_dir=None):
    all_keys = set(CANONICAL_LABELS) | set(LEGACY_TO_CANONICAL)
    if deps_dir:
        all_keys |= set(discovered_keys(deps_dir))
    return all_keys


def detect_os(os_id, version_id, detail='', legacy=False):
    ident = clean_field(os_id).lower()
    ver = clean_field(version_id).lower()
    det = clean_field(detail).lower()
    if ident == 'ubuntu':
        if ver == '24.04':
            return 'ubuntu-24.04-debs' if legacy else 'ubuntu2404'
        if ver == '22.04':
            return 'ubuntu-22.04-debs' if legacy else 'ubuntu2204'
        if ver in ('20.04', '18.04'):
            return 'ubuntu' + ver.replace('.', '')
        return ''
    if ident == 'debian':
        major = ver.split('.', 1)[0]
        key = f'debian{major}'
        return key if key in CANONICAL_LABELS else ''
    if ident in ('kylin', 'neokylin'):
        if '10' in ver or ver.startswith('v10'):
            if 'halberd' in det or '2403' in det or '2403' in ver:
                return 'kylin-v10SP3-2403-rpms' if legacy else 'kylinv10sp3-2403'
            if 'sp3' in det or 'sword' in det:
                return 'kylinv10sp3'
            if 'sp2' in det or 'lance' in det:
                return 'kylinv10sp2'
            if 'sp1' in det or 'tercel' in det:
                return 'kylinv10sp1'
            return 'kylin-v10SP3-2403-rpms' if legacy else 'kylinv10sp3-2403'
        return ''
    if ident == 'openeuler':
        sp_match = re.search(r'\bsp([1-4])\b', det or ver)
        sp = f'sp{sp_match.group(1)}' if sp_match else ''
        key = f'openeuler{ver}{sp}'
        if key in CANONICAL_LABELS:
            return key
        return f'openeuler{ver}' if f'openeuler{ver}' in CANONICAL_LABELS else ''
    if ident == 'rocky':
        major = ver.split('.', 1)[0]
        key = f'rocky{major}'
        return key if key in CANONICAL_LABELS else ''
    if ident == 'almalinux':
        if ver.startswith('9'):
            return 'almalinux90'
        return ''
    if ident == 'rhel':
        if ver == '8.6':
            return 'rhel8.6'
        major = ver.split('.', 1)[0]
        key = f'rhel{major}'
        return key if key in CANONICAL_LABELS else ''
    if ident == 'centos':
        major = ver.split('.', 1)[0]
        key = f'centos{major}'
        return key if key in CANONICAL_LABELS else ''
    if ident == 'anolis':
        if ver in ('23', '23.1', '23.2', '23.3', '23.4'):
            return f'anolis{ver}'
        if ver == '8.6':
            if 'rhck' in det:
                return 'anolis8.6-rhck'
            return 'anolis8.6-anck'
        if ver.startswith('8'):
            return 'anolis8'
        return ''
    if ident in ('uos', 'uniontech', 'uniontechos'):
        for cand in ('uos20-1070u1e', 'uos20-1070u1a', 'uos20-1070e', 'uos20-1070a'):
            suffix = cand.split('-', 1)[1]
            if suffix in det or suffix in ver:
                return cand
        return 'uos20-1070a' if '20' in ver else ''
    return ''


def match_declared(declared, os_id, version_id, detail=''):
    ident = clean_field(os_id).lower()
    ver = clean_field(version_id).lower()
    det = clean_field(detail)
    det_lower = det.lower()
    detected_legacy = detect_os(ident, ver, det_lower, legacy=True)
    measured = f'{ident or "?"} {ver or "?"}' + (f' -> {detected_legacy}' if detected_legacy else '')
    mismatch_msg = f'实际OS({measured})与配置依赖包({declared})不匹配'
    if declared.startswith('ubuntu-') and declared.endswith('-debs'):
        if ident != 'ubuntu' or f'-{ver}-' not in declared:
            return False, mismatch_msg
        return True, ''
    if declared == 'kylin-v10SP3-2403-rpms':
        if ident not in ('kylin', 'neokylin') or 'Halberd' not in det:
            return False, f'需核对麒麟V10SP3-2403版本(实测 {measured} {det})'
        return True, ''
    canon = canonical_key(declared)
    detected = detect_os(ident, ver, det_lower, legacy=False)
    if canon == detected and detected:
        return True, ''
    # Family/version prefixes when point release tags differ only in detail string
    if canon.startswith('ubuntu') and ident == 'ubuntu':
        return canon == f'ubuntu{ver.replace(".", "")}', mismatch_msg
    if canon.startswith('debian') and ident == 'debian':
        return canon == f'debian{ver.split(".", 1)[0]}', mismatch_msg
    if canon.startswith('rocky') and ident == 'rocky':
        return canon == f'rocky{ver.split(".", 1)[0]}', mismatch_msg
    if canon.startswith('almalinux') and ident == 'almalinux':
        return canon == 'almalinux90' and ver.startswith('9'), mismatch_msg
    if canon.startswith('centos') and ident == 'centos':
        return canon == f'centos{ver.split(".", 1)[0]}', mismatch_msg
    if canon.startswith('rhel') and ident == 'rhel':
        if canon == 'rhel8.6':
            return ver.startswith('8'), mismatch_msg
        return canon == f'rhel{ver.split(".", 1)[0]}', mismatch_msg
    if canon.startswith('anolis') and ident == 'anolis':
        major = ver.split('.', 1)[0]
        return canon.startswith(f'anolis{major}'), mismatch_msg
    if canon.startswith('openeuler') and ident == 'openeuler':
        return canon.startswith(f'openeuler{ver}'), mismatch_msg
    if canon.startswith('kylin') and ident in ('kylin', 'neokylin'):
        if '10' in ver or ver.startswith('v10'):
            if canon == 'kylinv10sp3-2403' and ('halberd' in det_lower or '2403' in det_lower):
                return True, ''
            return canon in ('kylinv10sp1', 'kylinv10sp2', 'kylinv10sp3', 'kylinv10sp3-2403'), f'需核对麒麟V10版本(实测 {measured})'
    if canon.startswith('uos20') and ident in ('uos', 'uniontech', 'uniontechos'):
        return '20' in ver, mismatch_msg
    return False, mismatch_msg


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def parse_checksums(sums_file):
    entries = {}
    for raw in Path(sums_file).read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].lower(), parts[1].lstrip('*')
        if name.startswith('./'):
            name = name[2:]
        entries[name] = digest
    return entries


def resolve_bundle(os_value, arch, deps_dir, verify_sha256=False):
    canon = canonical_key(os_value)
    if not _SAFE_KEY_RE.fullmatch(canon) or '..' in canon:
        raise ValueError(f'无效系统依赖标识: {os_value}')
    if arch not in ('amd64', 'arm64'):
        raise ValueError(f'不支持的架构: {arch}')
    base = Path(deps_dir)
    if not base.is_dir():
        raise FileNotFoundError(f'离线系统依赖目录不存在: {base}')
    filename = f'k8s-depends_{canon}_{arch}.tgz'
    target = base / filename
    if not target.is_file():
        raise FileNotFoundError(f'缺少匹配的系统依赖包: {target}')
    if verify_sha256:
        sums_file = base / 'sha256sums.txt'
        if not sums_file.is_file():
            sums_file = base / 'SHA256SUMS'
        if sums_file.is_file():
            entries = parse_checksums(sums_file)
            expected = entries.get(filename)
            if not expected:
                raise ValueError(f'{sums_file.name} 缺少条目: {filename}')
            actual = sha256_file(target)
            if actual != expected:
                raise ValueError(f'系统依赖包 SHA256 不匹配: {filename} ({actual} != {expected})')
    return target


def list_options(deps_dir):
    disc = discovered_keys(deps_dir)
    keys = sorted(set(disc) or set(CANONICAL_LABELS))
    items = []
    for k in keys:
        items.append({
            'value': k,
            'label': CANONICAL_LABELS.get(k, k),
            'arches': sorted(disc.get(k, ('amd64', 'arm64'))),
        })
    return items


def main(argv=None):
    parser = argparse.ArgumentParser(description='Rise OS dependency helper')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_canon = sub.add_parser('canonical')
    p_canon.add_argument('os_value')

    p_val = sub.add_parser('validate')
    p_val.add_argument('os_value')
    p_val.add_argument('--deps-dir', default='')

    p_res = sub.add_parser('resolve')
    p_res.add_argument('os_value')
    p_res.add_argument('arch')
    p_res.add_argument('--deps-dir', default='')
    p_res.add_argument('--verify-sha256', action='store_true')

    p_det = sub.add_parser('detect')
    p_det.add_argument('--id', required=True, dest='os_id')
    p_det.add_argument('--version-id', default='', dest='version_id')
    p_det.add_argument('--detail', default='')
    p_det.add_argument('--legacy', action='store_true')

    p_mat = sub.add_parser('match')
    p_mat.add_argument('declared')
    p_mat.add_argument('--id', required=True, dest='os_id')
    p_mat.add_argument('--version-id', default='', dest='version_id')
    p_mat.add_argument('--detail', default='')

    p_list = sub.add_parser('list')
    p_list.add_argument('--deps-dir', default='')

    args = parser.parse_args(argv)
    if args.cmd == 'canonical':
        print(canonical_key(args.os_value))
        return 0
    if args.cmd == 'validate':
        dd = Path(args.deps_dir) if args.deps_dir else default_deps_dir()
        val = clean_field(args.os_value)
        if val in valid_keys(dd):
            return 0
        sys.stderr.write(f'无效 OS 依赖包: {args.os_value}\n')
        return 1
    if args.cmd == 'resolve':
        dd = Path(args.deps_dir) if args.deps_dir else default_deps_dir()
        try:
            path = resolve_bundle(args.os_value, args.arch, dd, verify_sha256=args.verify_sha256)
        except Exception as exc:
            sys.stderr.write(f'{exc}\n')
            return 1
        print(str(path))
        return 0
    if args.cmd == 'detect':
        res = detect_os(args.os_id, args.version_id, args.detail, legacy=args.legacy)
        if res:
            print(res)
        return 0
    if args.cmd == 'match':
        ok, msg = match_declared(args.declared, args.os_id, args.version_id, args.detail)
        if ok:
            return 0
        print(msg)
        return 1
    if args.cmd == 'list':
        dd = Path(args.deps_dir) if args.deps_dir else default_deps_dir()
        print(json.dumps(list_options(dd), ensure_ascii=False))
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
