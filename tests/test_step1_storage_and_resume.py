"""Tests for STEP 01 pluggable extensions, 2-strategy storage, and resume --from-step / effective.env sync."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "lib"))
import assets_path  # noqa: E402
import config_model  # noqa: E402
import execution  # noqa: E402


def bash_supports_mapfile() -> bool:
    res = subprocess.run(
        ["/bin/bash", "-c", '(( BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4) ))'],
        capture_output=True,
        check=False,
    )
    return res.returncode == 0


class ExtensionFrameworkTests(unittest.TestCase):
    def test_schema_discovers_builtin_env_check_extension(self):
        spec = config_model.schema()
        self.assertIn("extensions", spec)
        ids = [item["id"] for item in spec["extensions"]]
        self.assertIn("env-check", ids)
        cfg = config_model.default_config()
        cfg["settings"]["PRE_DEPLOY_EXTENSIONS"] = "env-check"
        normalized = config_model.normalize_config(cfg)
        self.assertEqual(normalized["settings"]["PRE_DEPLOY_EXTENSIONS"], "env-check")

        bad = config_model.default_config()
        bad["settings"]["PRE_DEPLOY_EXTENSIONS"] = "nonexistent-plugin"
        with self.assertRaises(config_model.ModelError):
            config_model.normalize_config(bad)

    @unittest.skipUnless(bash_supports_mapfile(), "requires Bash >= 4.4 for lib/extensions.sh")
    def test_shell_extension_discovery_validation_and_runner(self):
        script = """
set -euo pipefail
ROOT="$1"
. "$ROOT/lib/common.sh"
cat=$(extensions_discover_json)
printf '%s' "$cat" | jq -e 'any(.[]; .id=="env-check")' >/dev/null
extensions_validate_csv ""
extensions_validate_csv "env-check"
ENV_FILE="$ROOT/cluster-vars.env.example" bash "$ROOT/extensions/env-check/run.sh" check
printf 'EXT_SHELL_OK\n'
"""
        res = subprocess.run(
            ["/bin/bash", "-c", script, "ext-test", str(ROOT)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertIn("EXT_SHELL_OK", res.stdout)


class StorageAndResumeContractTests(unittest.TestCase):
    def test_execution_service_snapshot_exposes_failed_stage_and_from_step_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            state_dir = tmp_p / "state" / "rise"
            wf_dir = Path(str(state_dir) + ".workflow")
            wf_dir.mkdir(parents=True)
            (wf_dir / "access.json").write_text(
                json.dumps({"stage": "access", "status": "succeeded"}), encoding="utf-8"
            )
            (wf_dir / "prepare.json").write_text(
                json.dumps({"stage": "prepare", "status": "succeeded"}), encoding="utf-8"
            )
            (wf_dir / "services-init.json").write_text(
                json.dumps({"stage": "services-init", "status": "failed"}), encoding="utf-8"
            )
            svc = execution.ExecutionService.__new__(execution.ExecutionService)
            svc.project = ROOT
            svc.trusted_uid = os.getuid()
            snap = svc._snapshot({
                "id": "11111111-1111-4111-8111-111111111111",
                "state": "failed",
                "stage": "all",
                "state_dir": str(state_dir),
                "config_path": "/tmp/fake.env",
            })
            self.assertEqual(snap["failed_stage"], "services-init")
            self.assertIn("--from-step services-init", snap["cli_resume_command"])
            self.assertIn("--force-resume", snap["cli_force_resume_command"])

    @unittest.skipUnless(bash_supports_mapfile(), "requires Bash >= 4.4 for lib/workflow.sh")
    def test_force_resume_syncs_effective_env_and_resets_from_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            wf_dir = tmp_p / "state" / "rise.workflow"
            wf_dir.mkdir(parents=True)
            old_env = tmp_p / "old.env"
            new_env = tmp_p / "new.env"

            base_body = f"""
CLUSTER_NAME=rise
COMPONENTS=all
KUBE_VERSION=v1.36.4
KK_VERSION=v4.0.10
WORK_DIR={tmp_p}/work
STATE_DIR={tmp_p}/state/rise
ENDPOINT_TYPE=local
ENDPOINT_PORT=6443
K8S_DOMAIN=lb.rise.io
HARBOR_DOMAIN=harbor.rise.io
HARBOR_PORT=443
HARBOR_HTTP=false
REGISTRY_MODE=harbor
DEPS_MODE=bundle
ARTIFACT_FILE={assets_path.artifact_dir(ROOT) / 'kubekey'}
ARTIFACT_SHA256={"0"*64}
SSH_AUTH_MODE=key
SSH_KEY=/tmp/fake_key
NTP_MODE=node
NTP_NODE=node1
NTP_ALLOW_LOCAL=true
NODES='node1|192.0.2.10|192.0.2.10|root|22|arm64|ubuntu2204|control_plane,worker,etcd,registry|local|/data|provision||
node2|192.0.2.11|192.0.2.11|root|22|arm64|ubuntu2204|worker|ssh|/data|native||'
"""
            old_env.write_text(base_body + "NFS_MODE=new\nNFS_NODE=node1\nNFS_PATH=/data/share/nfs-data\n", encoding="utf-8")
            # Effective snapshot created by prepare resolves node1 to existing and node2 to native.
            eff_body = base_body.replace(
                "node1|192.0.2.10|192.0.2.10|root|22|arm64|ubuntu2204|control_plane,worker,etcd,registry|local|/data|provision||",
                "node1|192.0.2.10|192.0.2.10|root|22|arm64|ubuntu2204|control_plane,worker,etcd,registry|local|/data|existing||",
            ) + "NFS_MODE=new\nNFS_NODE=node1\nNFS_PATH=/data/share/nfs-data\n"
            (wf_dir / "effective.env").write_text(eff_body, encoding="utf-8")
            (wf_dir / "prepare-scope").write_text("all\n", encoding="utf-8")
            (wf_dir / "services-init.json").write_text(json.dumps({"stage": "services-init", "status": "failed"}), encoding="utf-8")
            (wf_dir / "services-verify.json").write_text(json.dumps({"stage": "services-verify", "status": "succeeded"}), encoding="utf-8")

            # Now user turns off NFS in new_env and resumes from services-init with FORCE_RESUME=true
            new_env.write_text(base_body + "NFS_MODE=none\nNFS_NODE=\nNFS_PATH=/data/share/nfs-data\n", encoding="utf-8")

            script = """
set -euo pipefail
ROOT="$1"
ENV_FILE="$2"
WF_DIR="$3"
. "$ROOT/lib/common.sh"
. "$ROOT/lib/config.sh"
. "$ROOT/lib/cluster-state.sh"
. "$ROOT/lib/workflow.sh"
load_env "$ENV_FILE"
FORCE_RESUME=true
WF_FROM_STEP=services-init
workflow_sync_effective_on_resume
workflow_reset_from_step resume
grep -qx "NFS_MODE=none" "$WF_DIR/effective.env"
# Resolved storage mode (existing for node1) must be preserved
grep -q "node1|.*|existing|" "$WF_DIR/effective.env"
[ "$(jq -r .status "$WF_DIR/services-verify.json")" = "pending" ]
printf 'WORKFLOW_RESUME_SYNC_OK\n'
"""
            res = subprocess.run(
                ["/bin/bash", "-c", script, "wf-sync", str(ROOT), str(new_env), str(wf_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertIn("WORKFLOW_RESUME_SYNC_OK", res.stdout)

    def test_storage_sh_syntax_and_mode_contracts(self):
        storage_sh = (ROOT / "kk-project" / "roles" / "rise" / "storage" / "files" / "storage.sh").read_text(encoding="utf-8")
        self.assertIn("is_already_provisioned", storage_sh)
        self.assertIn("_rollback_provision", storage_sh)
        self.assertIn("findmnt --verify --tab-file", storage_sh)
        self.assertIn("check_min_free_space", storage_sh)

    def test_unified_logs_directory_contracts(self):
        pack_sh = (ROOT / "tools" / "pack-release.sh").read_text(encoding="utf-8")
        self.assertIn("--exclude=\"${BASE_NAME}/runtime\"", pack_sh)
        self.assertIn("--exclude=\"${BASE_NAME}/logs\"", pack_sh)
        self.assertIn("--exclude=\"${BASE_NAME}/runs\"", pack_sh)
        self.assertIn("--exclude=\"${BASE_NAME}/state\"", pack_sh)
        ext_sh = (ROOT / "lib" / "extensions.sh").read_text(encoding="utf-8")
        self.assertIn('$ROOT/runtime/cli/extensions', ext_sh)
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            proj = tpath / "proj"
            ledger_dir = proj / "runtime" / "cli" / "demo" / "ledger"
            ledger_dir.mkdir(parents=True)
            (proj / "deploy.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            target = ledger_dir / "k8s_harbor_deployment_inventory.xlsx"
            target.write_bytes(b"PK-runtime-cli-ledger")
            svc = execution.ExecutionService(
                project_root=str(proj),
                data_dir=str(tpath / "runtime" / "web-executor"),
                work_root=str(tpath / "runtime" / "work"),
                allowed_uid=os.getuid(),
                trusted_uid=os.getuid(),
            )
            self.addCleanup(svc.close)
            res = svc.request("ledger", {})
            self.assertEqual(res["filename"], "k8s_harbor_deployment_inventory.xlsx")


if __name__ == "__main__":
    unittest.main()
