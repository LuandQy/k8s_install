"""Tests for directory-based offline artifact store, CLI hooks, and Web integration."""

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "web"))
import artifact_digest  # noqa: E402
import execution  # noqa: E402
import server  # noqa: E402


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bash_supports_mapfile() -> bool:
    res = subprocess.run(
        ["/bin/bash", "-c", '(( BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4) ))'],
        capture_output=True,
        check=False,
    )
    return res.returncode == 0


def make_fake_artifact_dir(
    art_dir: Path,
    kube_version: str = "v1.36.4",
    arch: str = "arm64",
    shared_blob: bytes = b"shared-layer-bytes",
    unique_blob: bytes = b"unique-layer-bytes",
    image_refs: list[str] | None = None,
) -> dict:
    art_dir.mkdir(parents=True, exist_ok=True)
    manifests_yaml = f"""download:
  kubernetes:
    kube_version: ["{kube_version}"]
    helm_version: ["v3.18.5"]
  etcd:
    etcd_version: ["v3.6.8"]
  image_registry:
    type: ["harbor"]
    harbor_version: ["v2.16.0"]
    dockercompose_version: ["v2.20.3"]
    keepalived_version: ["2.3.4"]
  cri:
    containerd_version: ["v2.3.3"]
    runc_version: ["v1.4.3"]
    crictl_version: ["v1.36.0"]
    docker_version: ["29.7.2"]
    cridockerd_version: ["v0.3.21"]
  cni:
    cni_plugins_version: ["v1.9.1"]
    calico_version: ["v3.32.2"]
  storage_class:
    localpv_provisioner_version: ["4.4.0"]
    nfs_provisioner_version: ["4.0.18"]
  iso: []
  images:
    manifests:
      - registry.k8s.io/kube-apiserver:{kube_version}
"""
    (art_dir / "manifests.yaml").write_text(manifests_yaml, encoding="utf-8")

    # Minimal binaries & charts matching v1.36 defaults for testing
    rel_files = {
        f"kube/{kube_version}/{arch}/kubelet": b"kubelet-bin",
        f"kube/{kube_version}/{arch}/kubeadm": b"kubeadm-bin",
        f"kube/{kube_version}/{arch}/kubectl": b"kubectl-bin",
        f"containerd/v2.3.3/{arch}/containerd-2.3.3-linux-{arch}.tar.gz": b"containerd-tgz",
        f"runc/v1.4.3/{arch}/runc.{arch}": b"runc-bin",
        f"crictl/v1.36.0/{arch}/crictl-v1.36.0-linux-{arch}.tar.gz": b"crictl-tgz",
        f"etcd/v3.6.8/{arch}/etcd-v3.6.8-linux-{arch}.tar.gz": b"etcd-tgz",
        f"helm/v3.18.5/{arch}/helm-v3.18.5-linux-{arch}.tar.gz": b"helm-tgz",
        f"cni/plugins/v1.9.1/{arch}/cni-plugins-linux-{arch}-v1.9.1.tgz": b"cni-tgz",
        f"cni/calico/v3.32.2/{arch}/calicoctl-linux-{arch}": b"calicoctl",
        "cni/calico/tigera-operator-v3.32.2.tgz": b"tigera-chart",
        "cni/calico/crd.projectcalico.org.v1-v3.32.2.tgz": b"crd-chart",
        f"image-registry/harbor/v2.16.0/{arch}/harbor-offline-installer-v2.16.0.tgz": b"harbor-tgz",
        f"docker/29.7.2/{arch}/docker-29.7.2.tgz": b"docker-tgz",
        f"image-registry/docker-compose/v2.20.3/{arch}/docker-compose": b"compose-bin",
        f"image-registry/keepalived/2.3.4/{arch}/keepalived-2.3.4-linux-{arch}.tgz": b"keepalived-tgz",
        "storageclass/local/localpv-provisioner-4.4.0.tgz": b"localpv-chart",
    }
    for rel, content in rel_files.items():
        fp = art_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(content)

    # CAS OCI image entry for all requested image refs
    shared_dig = "sha256:" + sha256_bytes(shared_blob)
    unique_dig = "sha256:" + sha256_bytes(unique_blob)
    cfg_bytes = json.dumps({"architecture": arch, "os": "linux"}).encode("utf-8")
    cfg_dig = "sha256:" + sha256_bytes(cfg_bytes)
    child_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"digest": cfg_dig, "size": len(cfg_bytes)},
            "layers": [
                {"digest": shared_dig, "size": len(shared_blob)},
                {"digest": unique_dig, "size": len(unique_blob)},
            ],
        },
        sort_keys=True,
    ).encode("utf-8")
    child_dig = "sha256:" + sha256_bytes(child_manifest)
    top_index = json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": child_dig,
                    "size": len(child_manifest),
                    "platform": {"architecture": arch, "os": "linux"},
                }
            ],
        },
        sort_keys=True,
    ).encode("utf-8")
    top_dig = "sha256:" + sha256_bytes(top_index)

    blobs_dir = art_dir / "images" / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    for dig, payload in (
        (shared_dig, shared_blob),
        (unique_dig, unique_blob),
        (cfg_dig, cfg_bytes),
    ):
        (blobs_dir / dig).write_bytes(payload)

    refs = image_refs or [f"registry.k8s.io/kube-apiserver:{kube_version}"]
    for ref in refs:
        reg_repo, tag = ref.rsplit(":", 1)
        src_reg, repo = reg_repo.split("/", 1)
        reg_dir = "registry-1.docker.io" if src_reg == "docker.io" else src_reg
        man_dir = art_dir / "images" / reg_dir / repo / "manifests"
        man_dir.mkdir(parents=True, exist_ok=True)
        (man_dir / top_dig).write_bytes(top_index)
        (man_dir / child_dig).write_bytes(child_manifest)
        layout_path = man_dir / "layout"
        cur_layout = json.loads(layout_path.read_text(encoding="utf-8")) if layout_path.is_file() else {}
        cur_layout[tag] = top_dig
        layout_path.write_text(json.dumps(cur_layout, indent=2) + "\n", encoding="utf-8")

    return {
        "shared_dig": shared_dig,
        "unique_dig": unique_dig,
        "cfg_dig": cfg_dig,
        "child_dig": child_dig,
        "top_dig": top_dig,
    }


def run_store(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, str(ROOT / "lib" / "artifact-store.py"), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class ArtifactStoreTests(unittest.TestCase):
    def test_refresh_verify_dir_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "artifact"
            art_dir = base / "kubekey"
            tools_dir = base / "tools" / "arm64"
            tools_dir.mkdir(parents=True)
            (tools_dir / "nerdctl-2.2.1-linux-arm64.tar.gz").write_bytes(b"nerdctl-tar")

            meta = make_fake_artifact_dir(art_dir, kube_version="v1.36.4", arch="arm64")
            res = run_store("refresh", str(art_dir), "--artifact-root", str(base))
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertTrue((art_dir / "SHA256SUMS").is_file())
            self.assertTrue((base / "SHA256SUMS").is_file())

            root_res = run_store("root-sha", str(art_dir))
            self.assertEqual(root_res.returncode, 0, msg=root_res.stderr)
            root_sha = root_res.stdout.strip()
            self.assertRegex(root_sha, r"^[a-f0-9]{64}$")
            self.assertIn(f"{root_sha}  ./kubekey/SHA256SUMS", (base / "SHA256SUMS").read_text(encoding="utf-8"))

            req_file = Path(tmp) / "req.txt"
            req_file.write_text("kube/v1.36.4/arm64/kubeadm\ncni/calico/tigera-operator-v3.32.2.tgz\n", encoding="utf-8")
            sel_json = Path(tmp) / "selected.json"
            sel_json.write_text(json.dumps(["registry.k8s.io/kube-apiserver:v1.36.4"]), encoding="utf-8")
            idx_out = Path(tmp) / "index.txt"

            ver = run_store(
                "verify-dir",
                str(art_dir),
                "--expected-sha",
                root_sha,
                "--required-members-file",
                str(req_file),
                "--selected-images-json",
                str(sel_json),
                "--arches",
                "arm64",
                "--write-index",
                str(idx_out),
            )
            self.assertEqual(ver.returncode, 0, msg=ver.stderr + ver.stdout)
            self.assertIn("VERIFY_DIR_OK", ver.stdout)
            self.assertIn("kube/v1.36.4/arm64/kubeadm", idx_out.read_text(encoding="utf-8"))

            full_ver = run_store("verify-dir", str(art_dir), "--expected-sha", root_sha, "--full")
            self.assertEqual(full_ver.returncode, 0, msg=full_ver.stderr + full_ver.stdout)

            # Wrong expected root SHA fails
            bad_root = run_store("verify-dir", str(art_dir), "--expected-sha", "0" * 64)
            self.assertNotEqual(bad_root.returncode, 0)

            # Tampered blob fails
            blob_path = art_dir / "images" / "blobs" / meta["unique_dig"]
            orig_blob = blob_path.read_bytes()
            blob_path.write_bytes(b"tampered")
            bad_blob = run_store(
                "verify-dir",
                str(art_dir),
                "--expected-sha",
                root_sha,
                "--required-members-file",
                str(req_file),
                "--selected-images-json",
                str(sel_json),
                "--arches",
                "arm64",
            )
            self.assertNotEqual(bad_blob.returncode, 0)
            blob_path.write_bytes(orig_blob)

            # Untracked symlink rejected in full verify & refresh
            (art_dir / "evil-link").symlink_to("/etc/passwd")
            bad_link = run_store("verify-dir", str(art_dir), "--expected-sha", root_sha, "--full")
            self.assertNotEqual(bad_link.returncode, 0)
            bad_ref = run_store("refresh", str(art_dir))
            self.assertNotEqual(bad_ref.returncode, 0)
            (art_dir / "evil-link").unlink()

    def test_merge_and_prune_with_shared_blob_gc(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            dst_dir = tmp_p / "artifact" / "kubekey"
            src_dir = tmp_p / "delta-dir"
            old_meta = make_fake_artifact_dir(
                dst_dir,
                kube_version="v1.36.4",
                arch="arm64",
                shared_blob=b"shared-core-layer",
                unique_blob=b"v1364-only-layer",
            )
            new_meta = make_fake_artifact_dir(
                src_dir,
                kube_version="v1.37.0",
                arch="arm64",
                shared_blob=b"shared-core-layer",
                unique_blob=b"v1370-only-layer",
            )
            # Also add an ISO in delta source to verify --include-iso defaults to false
            (src_dir / "repository").mkdir()
            (src_dir / "repository" / "ubuntu-22.04-debs-arm64.iso").write_bytes(b"iso-bytes")

            run_store("refresh", str(dst_dir), "--artifact-root", str(dst_dir.parent))
            mres = run_store("merge", str(src_dir), str(dst_dir))
            self.assertEqual(mres.returncode, 0, msg=mres.stderr + mres.stdout)
            self.assertIn("MERGE_OK", mres.stdout)

            self.assertFalse((dst_dir / "repository").exists())
            self.assertTrue((dst_dir / "kube" / "v1.36.4" / "arm64" / "kubeadm").is_file())
            self.assertTrue((dst_dir / "kube" / "v1.37.0" / "arm64" / "kubeadm").is_file())
            layout = json.loads(
                (dst_dir / "images" / "registry.k8s.io" / "kube-apiserver" / "manifests" / "layout").read_text(encoding="utf-8")
            )
            self.assertIn("v1.36.4", layout)
            self.assertIn("v1.37.0", layout)
            merged_manifests = (dst_dir / "manifests.yaml").read_text(encoding="utf-8")
            self.assertIn("v1.36.4", merged_manifests)
            self.assertIn("v1.37.0", merged_manifests)

            # Prune v1.36.4 and GC orphan blobs while preserving shared_blob and v1.37.0 unique blob
            pres = run_store("prune", str(dst_dir), "--remove-kube-version", "v1.36.4", "--gc-blobs")
            self.assertEqual(pres.returncode, 0, msg=pres.stderr + pres.stdout)
            self.assertIn("PRUNE_OK", pres.stdout)
            self.assertFalse((dst_dir / "kube" / "v1.36.4").exists())
            self.assertTrue((dst_dir / "kube" / "v1.37.0" / "arm64" / "kubeadm").is_file())
            self.assertFalse((dst_dir / "images" / "blobs" / old_meta["unique_dig"]).exists())
            self.assertTrue((dst_dir / "images" / "blobs" / old_meta["shared_dig"]).is_file())
            self.assertTrue((dst_dir / "images" / "blobs" / new_meta["unique_dig"]).is_file())

            # Full verify after prune passes cleanly
            root_sha = run_store("root-sha", str(dst_dir)).stdout.strip()
            self.assertEqual(
                run_store("verify-dir", str(dst_dir), "--expected-sha", root_sha, "--full").returncode,
                0,
            )

    def test_merge_accepts_tgz_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            dst_dir = tmp_p / "dst" / "kubekey"
            src_dir = tmp_p / "src"
            make_fake_artifact_dir(dst_dir, kube_version="v1.36.4", arch="amd64")
            make_fake_artifact_dir(src_dir, kube_version="v1.36.5", arch="amd64")
            tgz_path = tmp_p / "delta.tgz"
            with tarfile.open(tgz_path, "w:gz") as tf:
                for p in sorted(src_dir.rglob("*")):
                    if p.is_file():
                        tf.add(p, arcname=p.relative_to(src_dir).as_posix())
            mres = run_store("merge", str(tgz_path), str(dst_dir))
            self.assertEqual(mres.returncode, 0, msg=mres.stderr + mres.stdout)
            self.assertTrue((dst_dir / "kube" / "v1.36.5" / "amd64" / "kubelet").is_file())


class WebDirectoryArtifactTests(unittest.TestCase):
    def test_artifact_digest_and_suggestion_support_directory_and_legacy_tgz(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "delivery"
            art_dir = project / "artifact" / "kubekey"
            make_fake_artifact_dir(art_dir, kube_version="v1.36.4", arch="amd64")
            run_store("refresh", str(art_dir), "--artifact-root", str(project / "artifact"))
            expected_sha = sha256_bytes((art_dir / "SHA256SUMS").read_bytes())

            self.assertEqual(artifact_digest.resolve(project, str(art_dir)), expected_sha)
            # Symlink to artifact directory resolves cleanly
            sym_dir = project / "artifact" / "current-art"
            sym_dir.symlink_to(art_dir)
            self.assertEqual(artifact_digest.resolve(project, str(sym_dir)), expected_sha)

            # Sidecar overrides manifest
            sidecar = project / "artifact" / "kubekey.sha256"
            sidecar.write_text("f" * 64 + "  kubekey/SHA256SUMS\n", encoding="utf-8")
            self.assertEqual(artifact_digest.resolve(project, str(art_dir)), "f" * 64)
            sidecar.unlink()

            # Suggestion prefers directory when both exist
            sugg = server.artifact_suggestion(project)
            self.assertEqual(sugg["value"], str(art_dir))

            # Fallback to tgz when kubekey/ removed
            import shutil
            shutil.rmtree(art_dir)
            sym_dir.unlink()
            tgz = project / "artifact" / "kubekey-artifact.tgz"
            tgz.write_bytes(b"legacy-tgz")
            self.assertEqual(server.artifact_suggestion(project)["value"], str(tgz))

    def test_execution_artifact_sha256_directory_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            art_dir = tmp_p / "ext-kubekey"
            make_fake_artifact_dir(art_dir, kube_version="v1.36.4", arch="amd64")
            run_store("refresh", str(art_dir))
            expected_sha = sha256_bytes((art_dir / "SHA256SUMS").read_bytes())

            svc = execution.ExecutionService.__new__(execution.ExecutionService)
            info = svc.artifact_sha256(str(art_dir))
            self.assertEqual(info["sha256"], expected_sha)
            self.assertEqual(info["kind"], "directory")

            (art_dir / "SHA256SUMS").unlink()
            with self.assertRaises(execution.ExecutionError) as ctx:
                svc.artifact_sha256(str(art_dir))
            self.assertEqual(ctx.exception.code, "artifact_invalid_dir")


class OfflineAuditDirectoryTests(unittest.TestCase):
    def test_audit_module_handles_directory_helpers(self):
        spec = importlib.util.spec_from_file_location("offline_audit", ROOT / "lib" / "offline-audit.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertFalse(hasattr(mod, "iso_members"))
        self.assertTrue(callable(mod.detect_host_os_key))


class ArtifactShellDirectoryTests(unittest.TestCase):
    @unittest.skipUnless(bash_supports_mapfile(), "requires Bash >= 4.4 for lib/artifact.sh")
    def test_shell_verify_and_symlink_stage_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            art_base = tmp_p / "ext-artifact"
            art_dir = art_base / "kubekey"
            tools_dir = art_base / "tools" / "arm64"
            tools_dir.mkdir(parents=True)
            nerdctl_tgz = tools_dir / "nerdctl-2.2.1-linux-arm64.tar.gz"
            nerdctl_tgz.write_bytes(b"fake-nerdctl")

            sel_out = subprocess.check_output(
                [
                    "/bin/bash",
                    "-c",
                    'set -euo pipefail; ROOT="$1"; KUBE_VERSION=v1.36.4; ENDPOINT_TYPE=local; LOCAL_STORAGE=true; NFS_MODE=none; NFS_CSI_ENABLED=false; . "$ROOT/lib/artifact-requirements.sh"; . "$ROOT/lib/images.sh"; selected_target_images',
                    "sel",
                    str(ROOT),
                ],
                text=True,
            )
            refs = json.loads(sel_out)
            make_fake_artifact_dir(art_dir, kube_version="v1.36.4", arch="arm64", image_refs=refs)
            run_store("refresh", str(art_dir), "--artifact-root", str(art_base))
            root_sha = run_store("root-sha", str(art_dir)).stdout.strip()

            work_dir = tmp_p / "work"
            run_dir = tmp_p / "run"
            run_dir.mkdir()
            script = """
set -euo pipefail
ROOT="$1"
WORK_DIR="$2"
RUN_DIR="$3"
ARTIFACT_FILE="$4"
ARTIFACT_SHA256="$5"
KUBE_VERSION="v1.36.4"
DEPS_MODE="bundle"
COMPONENTS="all"
LOCAL_STORAGE=true
NFS_MODE=none
NFS_CSI_ENABLED=false
ENDPOINT_TYPE=local
ARCHES=(arm64)
NODES="node1|192.0.2.10|192.0.2.10|root|22|arm64|ubuntu2204|control_plane,worker,etcd,registry|local|/data|native||"
. "$ROOT/lib/common.sh"
. "$ROOT/lib/artifact.sh"
. "$ROOT/lib/images.sh"
verify_artifact
ensure_artifact_extracted
test -L "$WORK_DIR/kubekey"
[ "$(cd "$WORK_DIR/kubekey" && pwd -P)" = "$(cd "$ARTIFACT_FILE" && pwd -P)" ]
test ! -e "$ARTIFACT_FILE/.artifact-extracted.meta"
nerd="$(resolve_nerdctl_archive arm64)"
printf 'NERDCTL=%s\n' "$nerd"
# Second verify hits artifact-cache cleanly
verify_artifact
test -f "$WORK_DIR/artifact-cache/$ARTIFACT_SHA256/verified-dir.meta"
printf 'DIR_SHELL_OK\n'
"""
            res = subprocess.run(
                ["/bin/bash", "-c", script, "test", str(ROOT), str(work_dir), str(run_dir), str(art_dir), root_sha],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertIn(f"NERDCTL={nerdctl_tgz}", res.stdout)
            self.assertIn("DIR_SHELL_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
