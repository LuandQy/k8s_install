#!/usr/bin/env python3
"""Loader, YAML injector, and shell-spec serializer for configs/managed-resources.json.

Single source of truth shared by storage preparation, init verification,
reset --all cleanup, and the unattended E2E regression runner.
"""
import argparse
import json
from pathlib import Path
import re
import shlex

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / 'configs' / 'managed-resources.json'


def load_manifest(path=None):
    target = Path(path) if path else DEFAULT_MANIFEST
    data = json.loads(target.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('schema_version') != 1:
        raise ValueError(f'Invalid managed-resources manifest schema in {target}')
    resources = data.get('runtime_resources')
    if not isinstance(resources, list) or not resources:
        raise ValueError(f'runtime_resources must be a non-empty list in {target}')
    for item in resources:
        for key in ('id', 'unit', 'source', 'data_subdir', 'roles'):
            if not item.get(key):
                raise ValueError(f'Missing {key} in runtime_resources entry: {item}')
        if not isinstance(item['roles'], list) or not item['roles']:
            raise ValueError(f'roles must be a non-empty list in entry: {item}')
    return data


def shell_spec(manifest=None):
    """Return semicolon-delimited entries: unit|source|data_subdir|role1,role2"""
    data = manifest or load_manifest()
    entries = []
    for item in data['runtime_resources']:
        roles = ','.join(item['roles'])
        entries.append(f"{item['unit']}|{item['source']}|{item['data_subdir']}|{roles}")
    return ';'.join(entries)


def registry_extra_files_spec(manifest=None):
    data = manifest or load_manifest()
    return ';'.join(data.get('registry_extra_files') or [])


def yaml_rise_fields(manifest=None):
    data = manifest or load_manifest()
    return {
        'managed_resources_spec': shell_spec(data),
        'managed_dropin_name': data['dropin_name'],
        'managed_hosts_regex': data['hosts_marker_regex'],
        'managed_node_marker_dir': data['node_marker_dir'],
        'managed_registry_extra_files': registry_extra_files_spec(data),
    }


def inject_yaml(yaml_path, manifest=None):
    """Inject managed_* keys under spec.rise in a KubeKey Config YAML without --set."""
    target = Path(yaml_path)
    text = target.read_text(encoding='utf-8')
    fields = yaml_rise_fields(manifest)
    block_lines = [f'    {k}: {json.dumps(v, ensure_ascii=False)}' for k, v in fields.items()]
    managed_keys = set(fields.keys())

    lines = text.splitlines()
    rise_idx = None
    for idx, line in enumerate(lines):
        if re.match(r'^  rise:\s*(?:#.*)?$', line):
            rise_idx = idx
            break

    if rise_idx is not None:
        end_idx = rise_idx + 1
        while end_idx < len(lines):
            cur = lines[end_idx]
            if cur.strip() and not cur.startswith('    '):
                break
            end_idx += 1
        existing_sub = [
            ln for ln in lines[rise_idx + 1:end_idx]
            if not any(re.match(rf'^    {re.escape(k)}:\s*', ln) for k in managed_keys)
        ]
        new_lines = lines[:rise_idx + 1] + existing_sub + block_lines + lines[end_idx:]
    else:
        new_lines = list(lines)
        if new_lines and new_lines[-1].strip():
            new_lines.append('')
        new_lines.append('  rise:')
        new_lines.extend(block_lines)

    target.write_text('\n'.join(new_lines) + '\n', encoding='utf-8')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Emit or inject managed resource manifest fields.')
    parser.add_argument('--manifest', default=str(DEFAULT_MANIFEST), help='Path to managed-resources.json')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--shell-spec', action='store_true')
    group.add_argument('--dropin-name', action='store_true')
    group.add_argument('--hosts-regex', action='store_true')
    group.add_argument('--registry-hosts-regex', action='store_true')
    group.add_argument('--node-marker-dir', action='store_true')
    group.add_argument('--registry-extra-files', action='store_true')
    group.add_argument('--shell-env', action='store_true')
    group.add_argument('--inject-yaml', metavar='PATH', help='Inject spec.rise.managed_* fields into a KubeKey Config YAML')
    args = parser.parse_args(argv)

    data = load_manifest(args.manifest)
    if args.shell_spec:
        print(shell_spec(data))
    elif args.dropin_name:
        print(data['dropin_name'])
    elif args.hosts_regex:
        print(data['hosts_marker_regex'])
    elif args.registry_hosts_regex:
        print(data['registry_hosts_marker_regex'])
    elif args.node_marker_dir:
        print(data['node_marker_dir'])
    elif args.registry_extra_files:
        print(registry_extra_files_spec(data))
    elif args.shell_env:
        pairs = {
            'MANAGED_RESOURCES_SPEC': shell_spec(data),
            'MANAGED_DROPIN_NAME': data['dropin_name'],
            'MANAGED_HOSTS_REGEX': data['hosts_marker_regex'],
            'MANAGED_REGISTRY_HOSTS_REGEX': data['registry_hosts_marker_regex'],
            'MANAGED_NODE_MARKER_DIR': data['node_marker_dir'],
            'MANAGED_REGISTRY_EXTRA_FILES': registry_extra_files_spec(data),
        }
        for key, value in pairs.items():
            print(f'{key}={shlex.quote(value)}')
    elif args.inject_yaml:
        inject_yaml(args.inject_yaml, data)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
