#!/usr/bin/env python3
"""Manage directory-based KubeKey offline artifacts (refresh, verify, merge, prune)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

HEX64_RE = re.compile(r"^[a-fA-F0-9]{64}$")
SAFE_KUBE_VER_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+([+-][A-Za-z0-9._-]+)?$")
SKIP_NAMES = frozenset({"SHA256SUMS", ".SHA256SUMS.tmp", ".artifact-extracted.meta", ".DS_Store"})
YAML_LIST_SECTIONS = (
    ("download.kubernetes.kube_version", "kube_version:"),
    ("download.kubernetes.helm_version", "helm_version:"),
    ("download.etcd.etcd_version", "etcd_version:"),
    ("download.image_registry.keepalived_version", "keepalived_version:"),
    ("download.image_registry.dockercompose_version", "dockercompose_version:"),
    ("download.image_registry.harbor_version", "harbor_version:"),
    ("download.image_registry.docker_registry_version", "docker_registry_version:"),
    ("download.cri.crictl_version", "crictl_version:"),
    ("download.cri.docker_version", "docker_version:"),
    ("download.cri.cridockerd_version", "cridockerd_version:"),
    ("download.cri.containerd_version", "containerd_version:"),
    ("download.cri.runc_version", "runc_version:"),
    ("download.cni.cni_plugins_version", "cni_plugins_version:"),
    ("download.cni.calico_version", "calico_version:"),
)


def err(msg: str) -> None:
    print(f"[ERROR] {msg}", file=sys.stderr)


def relpath_clean(raw: str) -> str:
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw:
        raise ValueError(f"不安全路径: {raw!r}")
    s = raw[2:] if raw.startswith("./") else raw
    if not s or s.startswith("/"):
        raise ValueError(f"不允许绝对路径或空路径: {raw!r}")
    p = PurePosixPath(s)
    if p.is_absolute() or ".." in p.parts or "." in p.parts:
        raise ValueError(f"不安全相对路径: {raw!r}")
    return p.as_posix()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_regular_no_symlink(base: Path, rel: str) -> Path:
    cur = base
    for part in PurePosixPath(rel).parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError as exc:
            raise FileNotFoundError(f"文件不存在: {rel}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"目录含符号链接，拒绝处理: {rel}")
    st = os.lstat(cur)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"目标不是普通文件: {rel}")
    return cur


def walk_regular_files(root_dir: Path, ignore_top_sums: bool = True) -> list[str]:
    files: list[str] = []
    for cur_root, dirs, filenames in os.walk(root_dir, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        rel_dir = cur_path.relative_to(root_dir)
        clean_dirs: list[str] = []
        for d in sorted(dirs):
            if d in ("__pycache__",):
                continue
            dp = cur_path / d
            st = os.lstat(dp)
            if stat.S_ISLNK(st.st_mode):
                rel = (rel_dir / d).as_posix()
                raise ValueError(f"离线制品目录包含符号链接，拒绝处理: {rel}")
            if not stat.S_ISDIR(st.st_mode):
                rel = (rel_dir / d).as_posix()
                raise ValueError(f"离线制品目录包含非目录条目: {rel}")
            clean_dirs.append(d)
        dirs[:] = clean_dirs

        for fn in filenames:
            if fn.startswith("._") or fn == ".DS_Store":
                continue
            fp = cur_path / fn
            rel = (rel_dir / fn).as_posix() if rel_dir != Path(".") else fn
            if ignore_top_sums and rel in SKIP_NAMES:
                continue
            st = os.lstat(fp)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"离线制品目录包含符号链接，拒绝处理: {rel}")
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"离线制品目录包含特殊文件，拒绝处理: {rel}")
            files.append(relpath_clean(rel))
    files.sort(key=lambda x: x.encode("utf-8"))
    return files


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "wb") as out_f, src.open("rb") as in_f:
            shutil.copyfileobj(in_f, out_f, length=4 * 1024 * 1024)
        st_mode = stat.S_IMODE(src.stat().st_mode)
        os.chmod(tmp_name, st_mode or 0o644)
        os.replace(tmp_name, dst)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def require_artifact_dir(raw_dir: str) -> Path:
    p = Path(raw_dir)
    if not p.exists():
        raise FileNotFoundError(f"离线制品目录不存在: {raw_dir}")
    resolved = p.resolve(strict=True)
    if not resolved.is_dir():
        raise NotADirectoryError(f"不是目录: {raw_dir}")
    return resolved


def parse_sha256sums(manifest_path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for lineno, raw_line in enumerate(manifest_path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not HEX64_RE.fullmatch(parts[0]):
            raise ValueError(f"SHA256SUMS 第 {lineno} 行格式无效: {raw_line}")
        digest = parts[0].lower()
        rel = relpath_clean(parts[1].lstrip("*").strip())
        if rel in entries:
            raise ValueError(f"SHA256SUMS 存在重复路径: {rel}")
        entries[rel] = digest
    if "manifests.yaml" not in entries:
        raise ValueError("SHA256SUMS 缺少 manifests.yaml 条目")
    return entries


def refresh_parent_artifact_sums(artifact_dir: Path, artifact_root: Path, root_sha: str) -> int:
    entries: list[tuple[str, str]] = []
    rel_sums = f"{artifact_dir.name}/SHA256SUMS"
    entries.append((root_sha, rel_sums))

    tools_dir = artifact_root / "tools"
    if tools_dir.is_dir():
        for rel in walk_regular_files(tools_dir, ignore_top_sums=False):
            p = tools_dir / rel
            entries.append((sha256_file(p), f"tools/{rel}"))

    for legacy in ("kubekey-artifact.tgz", "manifests.yaml"):
        lp = artifact_root / legacy
        if lp.is_file() and not lp.is_symlink():
            entries.append((sha256_file(lp), legacy))

    entries.sort(key=lambda item: item[1].encode("utf-8"))
    lines = [f"{digest}  ./{rel}\n" for digest, rel in entries]
    atomic_write_bytes(artifact_root / "SHA256SUMS", "".join(lines).encode("utf-8"))
    return len(entries)


def cmd_root_sha(args: argparse.Namespace) -> int:
    art_dir = require_artifact_dir(args.artifact_dir)
    ensure_regular_no_symlink(art_dir, "manifests.yaml")
    sums_path = ensure_regular_no_symlink(art_dir, "SHA256SUMS")
    print(sha256_file(sums_path))
    return 0


def do_refresh(art_dir: Path, artifact_root: Path | None = None) -> tuple[str, int, int | None]:
    ensure_regular_no_symlink(art_dir, "manifests.yaml")
    files = walk_regular_files(art_dir, ignore_top_sums=True)
    lines = []
    for rel in files:
        fp = art_dir / rel
        digest = sha256_file(fp)
        if fp.name.startswith("sha256:") and HEX64_RE.fullmatch(fp.name[7:]) and fp.name[7:] != digest:
            raise ValueError(f"CAS 内容与文件名摘要不一致: {rel} (实际 {digest})")
        lines.append(f"{digest}  ./{rel}\n")
    atomic_write_bytes(art_dir / "SHA256SUMS", "".join(lines).encode("utf-8"))
    root_sha = sha256_file(art_dir / "SHA256SUMS")

    parent_count: int | None = None
    target_root = artifact_root
    if target_root is None:
        parent = art_dir.parent
        if art_dir.name == "kubekey" and ((parent / "tools").is_dir() or (parent / "SHA256SUMS").is_file()):
            target_root = parent
    if target_root is not None:
        parent_count = refresh_parent_artifact_sums(art_dir, target_root.resolve(strict=True), root_sha)
    return root_sha, len(files), parent_count


def cmd_refresh(args: argparse.Namespace) -> int:
    art_dir = require_artifact_dir(args.artifact_dir)
    root_arg = Path(args.artifact_root) if args.artifact_root else None
    root_sha, count, parent_count = do_refresh(art_dir, root_arg)
    if args.quiet_sha:
        print(root_sha)
    else:
        print(f"ARTIFACT_DIR={art_dir}")
        print(f"FILES={count}")
        print(f"ROOT_SHA256={root_sha}")
        if parent_count is not None:
            print(f"PARENT_SHA256SUMS_ENTRIES={parent_count}")
    return 0


def map_image_repo_dir(images_dir: Path, img: str) -> tuple[Path, str]:
    if ":" not in img or "/" not in img:
        raise ValueError(f"镜像引用格式无效: {img}")
    reg_and_repo, tag = img.rsplit(":", 1)
    src_reg, repo = reg_and_repo.split("/", 1)
    reg_dir = "registry-1.docker.io" if src_reg == "docker.io" else src_reg
    candidates = [images_dir / reg_dir / repo]
    if src_reg == "docker.io" and "/" not in repo:
        candidates.append(images_dir / reg_dir / "library" / repo)
    candidates.append(images_dir / src_reg / repo)
    for cand in candidates:
        if cand.is_dir():
            return cand, tag
    return candidates[0], tag


def resolve_oci_blob_rel(images_dir: Path, repo_dir: Path, digest: str, art_dir: Path) -> str:
    for p in (repo_dir / "manifests" / digest, images_dir / "blobs" / digest):
        rel = p.relative_to(art_dir).as_posix()
        if p.is_file():
            return rel
    raise FileNotFoundError(f"缺少镜像对象 {digest} (仓库 {repo_dir.relative_to(art_dir)})")


def collect_selected_image_files(
    art_dir: Path, manifest: dict[str, str], selected_json: Path, arches: list[str]
) -> set[str]:
    selected = json.loads(selected_json.read_text(encoding="utf-8"))
    if not isinstance(selected, list):
        raise ValueError("selected-images JSON 必须是数组")
    images_dir = art_dir / "images"
    needed: set[str] = set()
    for img in selected:
        repo_dir, tag = map_image_repo_dir(images_dir, str(img))
        layout_rel = (repo_dir / "manifests" / "layout").relative_to(art_dir).as_posix()
        if layout_rel not in manifest:
            raise FileNotFoundError(f"离线目录清单缺少镜像 layout: {layout_rel}")
        needed.add(layout_rel)
        layout_path = ensure_regular_no_symlink(art_dir, layout_rel)
        layout = json.loads(layout_path.read_text(encoding="utf-8"))
        if tag not in layout:
            raise FileNotFoundError(f"镜像仓库缺少 tag {tag}: {img}")
        top_dig = layout[tag]
        top_rel = resolve_oci_blob_rel(images_dir, repo_dir, top_dig, art_dir)
        if top_rel not in manifest:
            raise FileNotFoundError(f"离线目录清单缺少 manifest: {top_rel}")
        needed.add(top_rel)
        top_obj = json.loads(ensure_regular_no_symlink(art_dir, top_rel).read_text(encoding="utf-8"))

        target_manifests: list[tuple[str, dict]] = []
        if "manifests" in top_obj:
            for arch in arches:
                matched = None
                for entry in top_obj["manifests"]:
                    plat = entry.get("platform") or {}
                    if plat.get("architecture") == arch and plat.get("os", "linux") == "linux":
                        matched = entry
                        break
                if not matched:
                    raise FileNotFoundError(f"镜像 {img} 缺少 linux/{arch} 平台清单")
                child_dig = matched["digest"]
                child_rel = resolve_oci_blob_rel(images_dir, repo_dir, child_dig, art_dir)
                if child_rel not in manifest:
                    raise FileNotFoundError(f"离线目录清单缺少平台 manifest: {child_rel}")
                needed.add(child_rel)
                child_obj = json.loads(ensure_regular_no_symlink(art_dir, child_rel).read_text(encoding="utf-8"))
                target_manifests.append((child_dig, child_obj))
        else:
            target_manifests.append((top_dig, top_obj))

        for _dig, mobj in target_manifests:
            cfg = (mobj.get("config") or {}).get("digest")
            if cfg:
                cfg_rel = resolve_oci_blob_rel(images_dir, repo_dir, cfg, art_dir)
                if cfg_rel not in manifest:
                    raise FileNotFoundError(f"离线目录清单缺少 config blob: {cfg_rel}")
                needed.add(cfg_rel)
            for layer in mobj.get("layers", []):
                ldig = layer.get("digest")
                if ldig:
                    l_rel = resolve_oci_blob_rel(images_dir, repo_dir, ldig, art_dir)
                    if l_rel not in manifest:
                        raise FileNotFoundError(f"离线目录清单缺少 layer blob: {l_rel}")
                    needed.add(l_rel)
    return needed


def cmd_verify_dir(args: argparse.Namespace) -> int:
    art_dir = require_artifact_dir(args.artifact_dir)
    if not HEX64_RE.fullmatch(args.expected_sha):
        raise ValueError("离线制品预期 SHA256 格式无效（需 64 位十六进制）")
    expected_sha = args.expected_sha.lower()
    ensure_regular_no_symlink(art_dir, "manifests.yaml")
    sums_path = ensure_regular_no_symlink(art_dir, "SHA256SUMS")
    actual_sums_sha = sha256_file(sums_path)
    if actual_sums_sha != expected_sha:
        raise ValueError(f"离线制品目录 SHA256SUMS 摘要不匹配: 期望 {expected_sha}，实际 {actual_sums_sha}")

    manifest = parse_sha256sums(sums_path)
    if args.write_index:
        idx_lines = "".join(f"{name}\n" for name in sorted(manifest.keys(), key=lambda x: x.encode("utf-8")))
        atomic_write_bytes(Path(args.write_index), idx_lines.encode("utf-8"))

    to_verify: set[str] = {"manifests.yaml"}
    if args.full:
        disk_files = walk_regular_files(art_dir, ignore_top_sums=True)
        disk_set = set(disk_files)
        manifest_set = set(manifest.keys())
        extra = sorted(disk_set - manifest_set)
        missing = sorted(manifest_set - disk_set)
        if extra:
            raise ValueError(f"离线目录包含未登记文件（共 {len(extra)} 项）: {extra[0]}")
        if missing:
            raise FileNotFoundError(f"离线目录缺少已登记文件（共 {len(missing)} 项）: {missing[0]}")
        to_verify.update(manifest_set)
    else:
        if args.required_members_file:
            req_path = Path(args.required_members_file)
            for raw in req_path.read_text(encoding="utf-8").splitlines():
                item = raw.strip()
                if not item:
                    continue
                rel = relpath_clean(item)
                if rel not in manifest:
                    raise FileNotFoundError(f"离线依赖缺失: {rel}")
                to_verify.add(rel)
        if args.selected_images_json:
            arches = [a.strip() for a in (args.arches or "amd64,arm64").split(",") if a.strip()]
            to_verify.update(collect_selected_image_files(art_dir, manifest, Path(args.selected_images_json), arches))

    for rel in sorted(to_verify):
        if rel not in manifest:
            raise FileNotFoundError(f"离线清单缺少必需成员: {rel}")
        fp = ensure_regular_no_symlink(art_dir, rel)
        actual = sha256_file(fp)
        if actual != manifest[rel]:
            raise ValueError(f"文件 SHA256 不匹配: {rel} (期望 {manifest[rel]}, 实际 {actual})")
        if fp.name.startswith("sha256:") and HEX64_RE.fullmatch(fp.name[7:]) and fp.name[7:] != actual:
            raise ValueError(f"CAS 文件名与内容 SHA256 不一致: {rel}")

    print(f"VERIFY_DIR_OK verified={len(to_verify)} indexed={len(manifest)} root_sha={actual_sums_sha}")
    return 0


def merge_manifests_yaml(dst_text: str, src_text: str, include_iso: bool) -> str:
    """Merge inline YAML version lists and image manifests from src into dst preserving structure."""
    def parse_inline_lists(text: str) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for line in text.splitlines():
            m = re.match(r"^(\s*)([a-zA-Z0-9_]+):\s*(\[[^\]]*\])\s*$", line)
            if not m:
                continue
            key = m.group(2)
            raw_list = m.group(3)
            try:
                vals = json.loads(raw_list)
            except json.JSONDecodeError:
                vals = [x.strip().strip("'\"") for x in raw_list[1:-1].split(",") if x.strip()]
            if isinstance(vals, list):
                found[key] = [str(v) for v in vals]
        return found

    def extract_images_manifests(text: str) -> list[str]:
        imgs: list[str] = []
        in_section = False
        for line in text.splitlines():
            if re.match(r"^\s{4}manifests:\s*$", line):
                in_section = True
                continue
            if in_section:
                if re.match(r"^\s{0,4}[a-zA-Z0-9_]+:", line):
                    break
                m = re.match(r"^\s*-\s+(.+?)\s*$", line)
                if m:
                    val = m.group(1).strip().strip("'\"")
                    if val and val not in imgs:
                        imgs.append(val)
        return imgs

    src_lists = parse_inline_lists(src_text)
    src_imgs = extract_images_manifests(src_text)
    dst_imgs = set(extract_images_manifests(dst_text))
    missing_imgs = [img for img in src_imgs if img not in dst_imgs]

    out_lines: list[str] = []
    lines = dst_text.splitlines()
    i = 0
    in_manifests_block = False
    injected_imgs = False
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^(\s*)([a-zA-Z0-9_]+):\s*(\[[^\]]*\])\s*$", line)
        if m:
            indent, key, raw_list = m.group(1), m.group(2), m.group(3)
            if key == "iso" and not include_iso:
                out_lines.append(line)
                i += 1
                continue
            if key in src_lists:
                try:
                    cur_vals = [str(v) for v in json.loads(raw_list)]
                except json.JSONDecodeError:
                    cur_vals = [x.strip().strip("'\"") for x in raw_list[1:-1].split(",") if x.strip()]
                merged = list(cur_vals)
                for item in src_lists[key]:
                    if item not in merged:
                        merged.append(item)
                out_lines.append(f"{indent}{key}: {json.dumps(merged)}")
                i += 1
                continue

        if re.match(r"^\s{4}manifests:\s*$", line):
            in_manifests_block = True
            out_lines.append(line)
            i += 1
            continue

        if in_manifests_block and re.match(r"^\s{0,4}[a-zA-Z0-9_]+:", line):
            if missing_imgs and not injected_imgs:
                out_lines.append("      # merged incremental images")
                for img in missing_imgs:
                    out_lines.append(f"      - {img}")
                injected_imgs = True
            in_manifests_block = False

        out_lines.append(line)
        i += 1

    if in_manifests_block and missing_imgs and not injected_imgs:
        out_lines.append("      # merged incremental images")
        for img in missing_imgs:
            out_lines.append(f"      - {img}")

    return "\n".join(out_lines) + "\n"


def safe_extract_tgz(tgz_path: Path, tmp_dir: Path) -> Path:
    with tarfile.open(tgz_path, "r:gz") as tf:
        for member in tf:
            if member.isdir():
                target = tmp_dir / relpath_clean(member.name.rstrip("/")) if member.name not in (".", "./") else tmp_dir
                target.mkdir(parents=True, exist_ok=True)
                continue
            rel = relpath_clean(member.name)
            if not member.isreg() or member.issym() or member.islnk():
                raise ValueError(f"归档含符号链接或特殊文件，拒绝解包: {rel}")
            target = (tmp_dir / rel).resolve()
            if tmp_dir.resolve() not in target.parents:
                raise ValueError(f"归档路径越界: {rel}")
            target.parent.mkdir(parents=True, exist_ok=True)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise ValueError(f"无法读取归档成员: {rel}")
            with src_fh, target.open("wb") as out_fh:
                shutil.copyfileobj(src_fh, out_fh, length=4 * 1024 * 1024)
    return tmp_dir


def cmd_merge(args: argparse.Namespace) -> int:
    src_input = Path(args.source).resolve(strict=True)
    dst_dir = Path(args.dest).resolve() if Path(args.dest).exists() else Path(args.dest)
    if dst_dir.is_symlink():
        raise ValueError(f"目标目录路径不能为符号链接: {args.dest}")

    tmp_ctx = None
    try:
        if src_input.is_file():
            tmp_ctx = tempfile.TemporaryDirectory(prefix="rise-art-merge-")
            src_dir = safe_extract_tgz(src_input, Path(tmp_ctx.name))
        elif src_input.is_dir():
            src_dir = src_input
        else:
            raise ValueError(f"不支持的合并源: {args.source}")

        src_files = walk_regular_files(src_dir, ignore_top_sums=True)
        if "manifests.yaml" not in src_files and not dst_dir.is_dir():
            raise ValueError("首次创建目标目录时，源离线包必须包含 manifests.yaml")

        added = 0
        updated = 0
        skipped = 0
        merged_layouts = 0

        for rel in src_files:
            if not args.include_iso and rel.startswith("repository/") and rel.endswith(".iso"):
                skipped += 1
                continue
            src_file = src_dir / rel
            dst_file = dst_dir / rel

            if rel == "manifests.yaml":
                src_text = src_file.read_text(encoding="utf-8")
                if dst_file.is_file():
                    merged_text = merge_manifests_yaml(
                        dst_file.read_text(encoding="utf-8"), src_text, args.include_iso
                    )
                else:
                    merged_text = src_text
                    if not args.include_iso:
                        merged_text = re.sub(
                            r"^(\s*iso:\s*)\[[^\]]*\]\s*$",
                            r"\1[]",
                            merged_text,
                            flags=re.MULTILINE,
                        )
                if not args.dry_run:
                    atomic_write_bytes(dst_file, merged_text.encode("utf-8"))
                updated += 1
                continue

            if rel.startswith("images/") and rel.endswith("/manifests/layout"):
                src_layout = json.loads(src_file.read_text(encoding="utf-8"))
                dst_layout = json.loads(dst_file.read_text(encoding="utf-8")) if dst_file.is_file() else {}
                changed = False
                for tag, dig in src_layout.items():
                    if dst_layout.get(tag) != dig:
                        dst_layout[tag] = dig
                        changed = True
                if changed or not dst_file.is_file():
                    if not args.dry_run:
                        payload = json.dumps(dst_layout, indent=2, sort_keys=True) + "\n"
                        atomic_write_bytes(dst_file, payload.encode("utf-8"))
                    merged_layouts += 1
                else:
                    skipped += 1
                continue

            if src_file.name.startswith("sha256:") and HEX64_RE.fullmatch(src_file.name[7:]):
                src_dig = sha256_file(src_file)
                if src_dig != src_file.name[7:]:
                    raise ValueError(f"源 CAS 文件内容与文件名摘要不符: {rel} (实际 {src_dig})")
                if dst_file.is_file():
                    dst_dig = sha256_file(dst_file)
                    if dst_dig != src_dig:
                        raise ValueError(f"目标 CAS 文件摘要冲突: {rel}")
                    skipped += 1
                else:
                    if not args.dry_run:
                        atomic_copy_file(src_file, dst_file)
                    added += 1
                continue

            if dst_file.is_file() and sha256_file(dst_file) == sha256_file(src_file):
                skipped += 1
            else:
                existed = dst_file.is_file()
                if not args.dry_run:
                    atomic_copy_file(src_file, dst_file)
                if existed:
                    updated += 1
                else:
                    added += 1

        root_sha = ""
        if not args.dry_run:
            root_sha, _, _ = do_refresh(dst_dir)

        print(
            f"MERGE_OK added={added} updated={updated} layouts={merged_layouts} "
            f"skipped={skipped} dry_run={str(args.dry_run).lower()}"
            + (f" root_sha={root_sha}" if root_sha else "")
        )
        return 0
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def reachable_oci_files(art_dir: Path) -> set[Path]:
    images_dir = art_dir / "images"
    reachable: set[Path] = set()
    if not images_dir.is_dir():
        return reachable

    def resolve_blob(repo_dir: Path, digest: str) -> Path | None:
        for p in (repo_dir / "manifests" / digest, images_dir / "blobs" / digest):
            if p.is_file():
                return p
        return None

    for layout_path in sorted(images_dir.rglob("manifests/layout")):
        if layout_path.is_symlink() or not layout_path.is_file():
            continue
        reachable.add(layout_path)
        repo_dir = layout_path.parent.parent
        layout = json.loads(layout_path.read_text(encoding="utf-8"))
        for top_dig in layout.values():
            top_path = resolve_blob(repo_dir, top_dig)
            if not top_path:
                continue
            reachable.add(top_path)
            top_obj = json.loads(top_path.read_text(encoding="utf-8"))
            manifests_to_scan = [top_obj]
            if "manifests" in top_obj:
                for entry in top_obj["manifests"]:
                    cdig = entry.get("digest")
                    if not cdig:
                        continue
                    cpath = resolve_blob(repo_dir, cdig)
                    if cpath:
                        reachable.add(cpath)
                        manifests_to_scan.append(json.loads(cpath.read_text(encoding="utf-8")))
            for mobj in manifests_to_scan:
                cfg = (mobj.get("config") or {}).get("digest")
                if cfg:
                    cp = resolve_blob(repo_dir, cfg)
                    if cp:
                        reachable.add(cp)
                for layer in mobj.get("layers", []):
                    ldig = layer.get("digest")
                    if ldig:
                        lp = resolve_blob(repo_dir, ldig)
                        if lp:
                            reachable.add(lp)
    return reachable


def cmd_prune(args: argparse.Namespace) -> int:
    art_dir = require_artifact_dir(args.artifact_dir)
    removed_files = 0
    reclaimed_bytes = 0

    for ver in args.remove_kube_version or []:
        if not SAFE_KUBE_VER_RE.fullmatch(ver):
            raise ValueError(f"Kubernetes 版本号格式无效: {ver}")
        kube_ver_dir = art_dir / "kube" / ver
        if kube_ver_dir.is_dir():
            for fp in list(kube_ver_dir.rglob("*")):
                if fp.is_file():
                    removed_files += 1
                    reclaimed_bytes += fp.stat().st_size
            if not args.dry_run:
                shutil.rmtree(kube_ver_dir)

        for img_name in ("kube-apiserver", "kube-controller-manager", "kube-scheduler", "kube-proxy"):
            layout_path = art_dir / "images" / "registry.k8s.io" / img_name / "manifests" / "layout"
            if layout_path.is_file():
                layout = json.loads(layout_path.read_text(encoding="utf-8"))
                if ver in layout:
                    del layout[ver]
                    if not args.dry_run:
                        if layout:
                            atomic_write_bytes(
                                layout_path, (json.dumps(layout, indent=2, sort_keys=True) + "\n").encode("utf-8")
                            )
                        else:
                            shutil.rmtree(layout_path.parent.parent)

    if args.gc_blobs or args.remove_kube_version:
        keep = reachable_oci_files(art_dir)
        images_dir = art_dir / "images"
        if images_dir.is_dir():
            for fp in sorted(images_dir.rglob("sha256:*")):
                if fp.is_symlink() or not fp.is_file():
                    continue
                if fp not in keep:
                    removed_files += 1
                    reclaimed_bytes += fp.stat().st_size
                    if not args.dry_run:
                        fp.unlink()

    root_sha = ""
    if not args.dry_run:
        root_sha, _, _ = do_refresh(art_dir)
    print(
        f"PRUNE_OK removed_files={removed_files} reclaimed_bytes={reclaimed_bytes} "
        f"dry_run={str(args.dry_run).lower()}"
        + (f" root_sha={root_sha}" if root_sha else "")
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_root = sub.add_parser("root-sha", help="输出离线目录 SHA256SUMS 的 64 位 SHA256")
    p_root.add_argument("artifact_dir")
    p_root.set_defaults(func=cmd_root_sha)

    p_ref = sub.add_parser("refresh", help="重算离线目录内部及上层 artifact/SHA256SUMS")
    p_ref.add_argument("artifact_dir")
    p_ref.add_argument("--artifact-root", default="")
    p_ref.add_argument("--quiet-sha", action="store_true")
    p_ref.set_defaults(func=cmd_refresh)

    p_ver = sub.add_parser("verify-dir", help="按根摘要校验离线目录及按需校验本次所需文件与 OCI 镜像")
    p_ver.add_argument("artifact_dir")
    p_ver.add_argument("--expected-sha", required=True)
    p_ver.add_argument("--required-members-file", default="")
    p_ver.add_argument("--selected-images-json", default="")
    p_ver.add_argument("--arches", default="")
    p_ver.add_argument("--write-index", default="")
    p_ver.add_argument("--full", action="store_true")
    p_ver.set_defaults(func=cmd_verify_dir)

    p_mrg = sub.add_parser("merge", help="将增量目录或 .tgz 合并进已有离线目录并刷新 SHA256SUMS")
    p_mrg.add_argument("source")
    p_mrg.add_argument("dest")
    p_mrg.add_argument("--include-iso", action="store_true")
    p_mrg.add_argument("--dry-run", action="store_true")
    p_mrg.set_defaults(func=cmd_merge)

    p_prn = sub.add_parser("prune", help="按需裁剪旧 K8s 版本并执行 OCI CAS 孤儿 blob 垃圾回收")
    p_prn.add_argument("artifact_dir")
    p_prn.add_argument("--remove-kube-version", action="append", default=[])
    p_prn.add_argument("--gc-blobs", action="store_true")
    p_prn.add_argument("--dry-run", action="store_true")
    p_prn.set_defaults(func=cmd_prune)

    return ap


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        err(str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
