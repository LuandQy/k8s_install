#!/usr/bin/env python3
"""Build an uncompressed OCI Image Layout tar for direct `ctr images import`."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import tarfile
import time
from pathlib import Path


def add_bytes(tf: tarfile.TarFile, arcname: str, data: bytes) -> None:
    ti = tarfile.TarInfo(name=arcname)
    ti.size = len(data)
    ti.mode = 0o644
    ti.mtime = 1700000000
    tf.addfile(ti, io.BytesIO(data))


def map_target_ref(img: str, authority: str) -> tuple[str, str, str, str]:
    reg_and_repo, tag = img.rsplit(":", 1)
    src_reg, repo = reg_and_repo.split("/", 1)
    if src_reg == "registry.k8s.io" and "/" not in repo:
        target_repo = f"kubernetes/{repo}"
    else:
        target_repo = repo
    return src_reg, repo, tag, f"{authority}/{target_repo}:{tag}"


def resolve_blob(images_dir: Path, repo_dir: Path, digest: str) -> Path:
    for p in (repo_dir / "manifests" / digest, images_dir / "blobs" / digest):
        if p.is_file():
            return p
    raise FileNotFoundError(f"Missing blob/manifest {digest} for {repo_dir}")


def build_preload_tar(images_dir: Path, selected: list[str], authority: str, arch: str, out_path: Path) -> tuple[int, int, int]:
    index_manifests = []
    inline_blobs: dict[str, bytes] = {}
    file_blobs: dict[str, Path] = {}

    for img in selected:
        src_reg, repo, tag, target_ref = map_target_ref(img, authority)
        reg_dir = "registry-1.docker.io" if src_reg == "docker.io" else src_reg
        repo_dir = images_dir / reg_dir / repo
        if not repo_dir.is_dir():
            repo_dir = images_dir / src_reg / repo
        layout = json.loads((repo_dir / "manifests" / "layout").read_text(encoding="utf-8"))
        top_dig = layout[tag]
        top_path = resolve_blob(images_dir, repo_dir, top_dig)
        top_obj = json.loads(top_path.read_text(encoding="utf-8"))

        child_dig = top_dig
        child_media = top_obj.get("mediaType", "application/vnd.oci.image.manifest.v1+json")
        if "manifests" in top_obj:
            matched = None
            for m in top_obj["manifests"]:
                plat = m.get("platform") or {}
                if plat.get("architecture") == arch and plat.get("os", "linux") == "linux":
                    matched = m
                    break
            if not matched:
                raise RuntimeError(f"No {arch} manifest for {img}")
            child_dig = matched["digest"]
            child_media = matched.get("mediaType", child_media)

        child_path = resolve_blob(images_dir, repo_dir, child_dig)
        child_bytes = child_path.read_bytes()
        actual_dig = "sha256:" + hashlib.sha256(child_bytes).hexdigest()
        if actual_dig != child_dig:
            raise RuntimeError(f"Digest mismatch for {img}: expected {child_dig}, got {actual_dig}")
        child_obj = json.loads(child_bytes.decode("utf-8"))
        inline_blobs[child_dig] = child_bytes

        cfg_dig = child_obj["config"]["digest"]
        file_blobs[cfg_dig] = resolve_blob(images_dir, repo_dir, cfg_dig)
        for layer in child_obj.get("layers", []):
            ldig = layer["digest"]
            file_blobs[ldig] = resolve_blob(images_dir, repo_dir, ldig)

        index_manifests.append({
            "mediaType": child_obj.get("mediaType", child_media),
            "digest": child_dig,
            "size": len(child_bytes),
            "platform": {"architecture": arch, "os": "linux"},
            "annotations": {
                "io.containerd.image.name": target_ref,
                "org.opencontainers.image.ref.name": tag,
            },
        })

    tmp_path = Path(str(out_path) + ".tmp")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tmp_path, "w") as tf:
        add_bytes(tf, "oci-layout", json.dumps({"imageLayoutVersion": "1.0.0"}).encode("utf-8"))
        index_data = json.dumps({"schemaVersion": 2, "manifests": index_manifests}, separators=(",", ":")).encode("utf-8")
        add_bytes(tf, "index.json", index_data)

        written: set[str] = set()
        for dig, data in inline_blobs.items():
            hex_dig = dig.split(":", 1)[1]
            if hex_dig not in written:
                add_bytes(tf, f"blobs/sha256/{hex_dig}", data)
                written.add(hex_dig)
        for dig, src_p in file_blobs.items():
            hex_dig = dig.split(":", 1)[1]
            if hex_dig not in written:
                ti = tf.gettarinfo(str(src_p), arcname=f"blobs/sha256/{hex_dig}")
                ti.mode = 0o644
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                with src_p.open("rb") as f:
                    tf.addfile(ti, f)
                written.add(hex_dig)
    os.replace(tmp_path, out_path)
    return len(index_manifests), len(written), out_path.stat().st_size


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--images-dir", required=True)
    ap.add_argument("--selected-json", required=True)
    ap.add_argument("--authority", required=True)
    ap.add_argument("--arch", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    t0 = time.monotonic()
    selected = json.loads(Path(args.selected_json).read_text(encoding="utf-8"))
    cnt, blobs, nbytes = build_preload_tar(
        Path(args.images_dir), selected, args.authority, args.arch, Path(args.out)
    )
    dt = time.monotonic() - t0
    print(f"OCI_PRELOAD_BUILT images={cnt} blobs={blobs} bytes={nbytes} elapsed={dt:.2f}s")


if __name__ == "__main__":
    main()
