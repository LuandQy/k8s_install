#!/usr/bin/env python3
"""Unified resolver for bundled or external read-only cold assets (assets/)."""
import os
from pathlib import Path


def _sibling_assets_dir(root_path):
    """Return <root>/../assets when it looks like a standalone cold-assets directory."""
    try:
        sibling = root_path.resolve().parent / 'assets'
    except OSError:
        return None
    if sibling.is_dir() and any((sibling / sub).exists() for sub in ('artifact', 'deps', 'tools')):
        return sibling
    return None


def assets_dir(root, explicit=None):
    """Return the configured assets root:
    1. explicit / RISE_ASSETS_DIR
    2. <root>/assets (if present)
    3. <root>/../assets (sibling shared cold-assets dir, if artifact/deps/tools exists)
    4. <root>/assets (default fallback)
    """
    raw = explicit if explicit else os.environ.get('RISE_ASSETS_DIR')
    if raw:
        return Path(str(raw).rstrip('/') or '/')
    root_path = Path(root)
    local = root_path / 'assets'
    if local.is_dir():
        return local
    sibling = _sibling_assets_dir(root_path)
    if sibling is not None:
        return sibling
    return local


def resolve_asset(root, rel, explicit=None):
    """Resolve <assets_dir>/<rel>, with legacy <root>/<rel> fallback when no external override is set."""
    root_path = Path(root)
    base = assets_dir(root_path, explicit)
    candidate = base / rel
    if candidate.exists():
        return candidate
    if not explicit and not os.environ.get('RISE_ASSETS_DIR'):
        legacy = root_path / rel
        if legacy.exists():
            return legacy
    return candidate


def artifact_dir(root, explicit=None):
    return resolve_asset(root, 'artifact', explicit)


def deps_dir(root, explicit=None):
    return resolve_asset(root, 'deps', explicit)


def tools_dir(root, arch='', explicit=None):
    rel = f'tools/{arch}' if arch else 'tools'
    return resolve_asset(root, rel, explicit)


def is_within_allowed_roots(root, target_path, explicit=None):
    """Check whether resolved target_path sits inside project root or assets root."""
    try:
        resolved = Path(target_path).resolve(strict=True)
    except OSError:
        return False
    allowed = [Path(root).resolve()]
    base = assets_dir(root, explicit)
    try:
        allowed.append(base.resolve())
    except OSError:
        pass
    for base_root in allowed:
        try:
            resolved.relative_to(base_root)
            return True
        except ValueError:
            continue
    return False
