"""Unit tests for no-slice Scheme B efficiency optimizations and offline tool resolution."""

import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import oci_preload  # noqa: E402


def bash_supported() -> bool:
    res = subprocess.run(
        ["/bin/bash", "-c", 'test "${BASH_VERSINFO[0]:-0}" -gt 4 || { test "${BASH_VERSINFO[0]:-0}" -eq 4 && test "${BASH_VERSINFO[1]:-0}" -ge 4; }'],
        capture_output=True,
    )
    return res.returncode == 0


@unittest.skipUnless(bash_supported(), "Requires Bash 4.4+")
class ResolveNerdctlArchiveTests(unittest.TestCase):
    def test_falls_back_to_repo_artifact_dir_when_artifact_file_is_external(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext_dir = Path(tmp) / "external"
            work_dir = Path(tmp) / "work"
            ext_dir.mkdir(parents=True)
            work_dir.mkdir(parents=True)
            ext_art = ext_dir / "kubekey-artifact.tgz"
            ext_art.write_bytes(b"stub")

            script = f'''
set -euo pipefail
export ROOT="{ROOT}"
. "$ROOT/lib/common.sh"
. "$ROOT/lib/artifact.sh"
ARTIFACT_FILE="{ext_art}"
WORK_DIR="{work_dir}"
curl() {{
  echo "UNEXPECTED_NETWORK_CALL" >&2
  return 99
}}
export -f curl
res="$(resolve_nerdctl_archive arm64)"
printf '%s\\n' "$res"
'''
            proc = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                proc.stdout.strip(),
                str((ROOT / "assets" / "artifact" / "tools" / "arm64" / "nerdctl-2.2.1-linux-arm64.tar.gz").resolve()),
            )


class OciPreloadTests(unittest.TestCase):
    def test_builds_deduplicated_oci_layout_tar_for_target_arch(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            images_dir = tmp_path / "images"
            blobs_dir = images_dir / "blobs"
            blobs_dir.mkdir(parents=True)

            shared_layer = b"shared-layer-bytes"
            shared_layer_dig = "sha256:" + hashlib.sha256(shared_layer).hexdigest()
            (blobs_dir / shared_layer_dig).write_bytes(shared_layer)

            cfg_a = b'{"architecture":"arm64","os":"linux"}'
            cfg_a_dig = "sha256:" + hashlib.sha256(cfg_a).hexdigest()
            (blobs_dir / cfg_a_dig).write_bytes(cfg_a)

            cfg_b = b'{"architecture":"arm64","os":"linux","component":"calico"}'
            cfg_b_dig = "sha256:" + hashlib.sha256(cfg_b).hexdigest()
            (blobs_dir / cfg_b_dig).write_bytes(cfg_b)

            def write_multiarch_image(reg: str, repo: str, tag: str, cfg_dig: str) -> str:
                mf_dir = images_dir / reg / repo / "manifests"
                mf_dir.mkdir(parents=True)
                child = json.dumps({
                    "schemaVersion": 2,
                    "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                    "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "digest": cfg_dig, "size": 10},
                    "layers": [{"mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip", "digest": shared_layer_dig, "size": len(shared_layer)}],
                }).encode()
                child_dig = "sha256:" + hashlib.sha256(child).hexdigest()
                (mf_dir / child_dig).write_bytes(child)

                idx = json.dumps({
                    "schemaVersion": 2,
                    "mediaType": "application/vnd.docker.distribution.manifest.list.v2+json",
                    "manifests": [
                        {"mediaType": "application/vnd.docker.distribution.manifest.v2+json", "digest": "sha256:" + ("0" * 64), "size": 1, "platform": {"os": "linux", "architecture": "amd64"}},
                        {"mediaType": "application/vnd.docker.distribution.manifest.v2+json", "digest": child_dig, "size": len(child), "platform": {"os": "linux", "architecture": "arm64"}},
                    ],
                }).encode()
                idx_dig = "sha256:" + hashlib.sha256(idx).hexdigest()
                (mf_dir / idx_dig).write_bytes(idx)
                (mf_dir / "layout").write_text(json.dumps({tag: idx_dig}), encoding="utf-8")
                return child_dig

            pause_child = write_multiarch_image("registry.k8s.io", "pause", "3.10.2", cfg_a_dig)
            calico_child = write_multiarch_image("registry-1.docker.io", "calico/node", "v3.32.2", cfg_b_dig)

            out_tar = tmp_path / "oci-preload-arm64.tar"
            cnt, blobs, nbytes = oci_preload.build_preload_tar(
                images_dir,
                ["registry.k8s.io/pause:3.10.2", "docker.io/calico/node:v3.32.2"],
                "harbor.rise.io:443",
                "arm64",
                out_tar,
            )
            self.assertEqual(cnt, 2)
            # 2 child manifests + 2 configs + 1 deduplicated shared layer = 5 blobs
            self.assertEqual(blobs, 5)
            self.assertGreater(nbytes, 0)

            with tarfile.open(out_tar, "r") as tf:
                names = tf.getnames()
                self.assertIn("oci-layout", names)
                self.assertIn("index.json", names)
                index_obj = json.loads(tf.extractfile("index.json").read().decode())
                refs = {m["digest"]: m["annotations"]["io.containerd.image.name"] for m in index_obj["manifests"]}
                self.assertEqual(refs[pause_child], "harbor.rise.io:443/kubernetes/pause:3.10.2")
                self.assertEqual(refs[calico_child], "harbor.rise.io:443/calico/node:v3.32.2")
                shared_hex = shared_layer_dig.split(":", 1)[1]
                self.assertEqual(names.count(f"blobs/sha256/{shared_hex}"), 1)


class ParallelDagWiringTests(unittest.TestCase):
    def test_workflow_and_playbooks_wire_parallel_dag_cleanly(self):
        deploy = (ROOT / "deploy.sh").read_text(encoding="utf-8")
        wf = (ROOT / "lib" / "workflow.sh").read_text(encoding="utf-8")
        ck = (ROOT / "kk-project" / "playbooks" / "create_k8s.yaml").read_text(encoding="utf-8")
        self.assertLess(deploy.index("verify_cluster()"), deploy.index('workflow_main "$stage"'))
        self.assertLess(deploy.index("configure_master_completions()"), deploy.index('workflow_main "$stage"'))
        self.assertIn("workflow_can_parallel_dag()", wf)
        self.assertIn("workflow_run_parallel_dag()", wf)
        self.assertIn("oci_preload.py", wf)
        self.assertIn("rise_pki.yaml", wf)
        self.assertIn("rise_verify.yaml", wf)
        self.assertIn(".rise.preload_dir", ck)
        self.assertIn(".rise.defer_verify", ck)
        self.assertTrue((ROOT / "kk-project" / "playbooks" / "rise_pki.yaml").is_file())
        self.assertTrue((ROOT / "kk-project" / "playbooks" / "rise_verify.yaml").is_file())


if __name__ == "__main__":
    unittest.main()
