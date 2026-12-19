"""Resolve a packaged artifact SHA from a sidecar or artifact/SHA256SUMS."""
import re
import sys
from pathlib import Path

_LIB_DIR = Path(__file__).resolve().parents[1] / 'lib'
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))
import assets_path  # noqa: E402

HEX = re.compile(r'[a-fA-F0-9]{64}')
SAFE = re.compile(r'[A-Za-z0-9._-]+')


def _sidecar(path):
    for candidate in (path.with_name(path.name + '.sha256'), path.with_suffix('.sha256')):
        if not candidate.is_file():
            continue
        try:
            text = candidate.read_text(encoding='utf-8', errors='replace')[:4096]
        except OSError:
            continue
        match = HEX.search(text)
        if match:
            return match.group(0).lower()
    return None


def _manifest(project, path, suffix=''):
    candidates = [assets_path.artifact_dir(project) / 'SHA256SUMS']
    if path.parent / 'SHA256SUMS' not in candidates:
        candidates.append(path.parent / 'SHA256SUMS')
    for manifest in candidates:
        if not manifest.is_file():
            continue
        target_rel = path.name + suffix
        wanted = {target_rel, './' + target_rel}
        for line in manifest.read_text(encoding='utf-8', errors='replace').splitlines():
            text = line.strip()
            if not text or text.startswith('#'):
                continue
            match = HEX.match(text)
            if not match:
                continue
            rest = text[64:].strip().lstrip('*').strip()
            if rest in wanted or (not suffix and Path(rest).name == path.name):
                return match.group(0).lower()
    return None


def resolve(project, artifact, explicit=''):
    """Return a supplied/sidecar/manifest SHA without hashing a large archive.

    For directory-based artifacts (containing manifests.yaml and SHA256SUMS),
    resolves from sidecar, artifact/SHA256SUMS (<dir>/SHA256SUMS), or hashes
    the small <dir>/SHA256SUMS manifest directly.
    """
    if explicit:
        match = HEX.fullmatch(str(explicit))
        return match.group(0).lower() if match else ''
    if not artifact:
        return ''
    candidate = Path(str(artifact))
    if not candidate.is_absolute() or '..' in candidate.parts or '\x00' in str(candidate):
        return ''
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return ''
    if not assets_path.is_within_allowed_roots(project, resolved):
        return ''
    if resolved.is_dir():
        sums = resolved / 'SHA256SUMS'
        manifests = resolved / 'manifests.yaml'
        if (not sums.is_file() or sums.is_symlink()
                or not manifests.is_file() or manifests.is_symlink()):
            return ''
        hit = _sidecar(resolved) or _manifest(project, resolved, '/SHA256SUMS')
        if hit:
            return hit
        import hashlib
        return hashlib.sha256(sums.read_bytes()).hexdigest()
    if not resolved.is_file() or resolved.is_symlink():
        return ''
    return _sidecar(resolved) or _manifest(project, resolved) or ''
