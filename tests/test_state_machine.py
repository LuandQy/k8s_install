"""Contract tests proving CLI and Web share one execution/state path."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'web'))
import execution  # noqa: E402


class StateMachineContractTests(unittest.TestCase):
    def test_cli_and_web_call_the_same_stage_workflow(self):
        deploy = (ROOT / 'deploy.sh').read_text(encoding='utf-8')
        runner = (ROOT / 'web' / 'execution.py').read_text(encoding='utf-8')
        server = (ROOT / 'web' / 'server.py').read_text(encoding='utf-8')
        workflow = (ROOT / 'lib' / 'workflow.sh').read_text(encoding='utf-8')
        state = (ROOT / 'lib' / 'cluster-state.sh').read_text(encoding='utf-8')
        self.assertIn('workflow_main', deploy)
        self.assertIn('workflow_main', workflow)
        self.assertIn("'cli', '--step', step", runner)
        self.assertIn("'prepare': ('access', 'prepare', 'deps', 'services-init', 'services-verify')", runner)
        self.assertIn("'harbor': ('harbor-install', 'harbor-projects', 'images-import', 'images-verify')", runner)
        self.assertIn("'k8s': ('k8s-install', 'node-images-verify', 'cluster-verify', 'ledger')", runner)
        self.assertIn('/api/ledger', server)
        self.assertIn('/api/execution/artifact-sha256', server)
        self.assertIn('artifact-sha256', deploy)
        self.assertIn('state', state.lower())
        self.assertIn('workflow_write_hosts', workflow)
        self.assertIn('rise_prepare.yaml', workflow)
        self.assertIn('component_sync_registry_ca', workflow)
        self.assertIn('rise_registry_ca.yaml', (ROOT / 'lib' / 'components.sh').read_text(encoding='utf-8'))
        for pb in ('rise_prepare.yaml', 'rise_deps.yaml', 'rise_services.yaml', 'rise_registry_ca.yaml', 'rise_reset.yaml'):
            self.assertTrue((ROOT / 'kk-project' / 'playbooks' / pb).is_file(), f'missing playbook {pb}')
        for role in ('hosts', 'storage', 'kernel', 'nerdctl', 'deps', 'ntp', 'nfs-server', 'nfs-client', 'registry-ca', 'reset-support', 'reset-network', 'verify'):
            self.assertTrue((ROOT / 'kk-project' / 'roles' / 'rise' / role / 'tasks' / 'main.yaml').is_file(), f'missing role {role}')
        for sunk in ('hosts.sh', 'storage.sh', 'kernel.sh', 'nerdctl.sh', 'deps.sh', 'ntp.sh', 'nfs-server.sh', 'nfs-client.sh', 'reset-support.sh', 'reset-network.sh', 'registry-ca.sh', 'mkdir-state.sh'):
            self.assertFalse((ROOT / 'node_scripts' / sunk).exists(), f'sunk script still in node_scripts: {sunk}')
        self.assertFalse((ROOT / 'lib' / 'reset-playbook.yaml').exists())
        reset_support = (ROOT / 'kk-project' / 'roles' / 'rise' / 'reset-support' / 'files' / 'reset-support.sh').read_text(encoding='utf-8')
        self.assertIn('systemctl cat docker.service', reset_support)
        self.assertIn('systemctl cat harbor.service', reset_support)
        self.assertIn('lib/resume.sh', (ROOT / 'redeploy.sh').read_text(encoding='utf-8'))
        self.assertIn("'prepare': ('access', 'prepare', 'deps', 'services-init', 'services-verify')", runner)

    def test_web_runner_uses_cli_step_and_debug(self):
        class Stream:
            def __init__(self):
                self.file = tempfile.TemporaryFile()
                self.file.write(b'ok\n')
                self.file.seek(0)
            def fileno(self):
                return self.file.fileno()

        class Child:
            def __init__(self):
                self.stdout = Stream()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stdout.file.close()
                return False
            def wait(self):
                return 0

        class Popen:
            called = None
            def __new__(cls, argv, **kwargs):
                cls.called = (argv, kwargs)
                return Child()

        config = Path(tempfile.mkdtemp(prefix='rise-state-')) / 'site.env'
        config.write_text('CLUSTER_NAME=test\n', encoding='utf-8')
        job = {'config_path': str(config), 'debug': True}
        with mock.patch.object(execution.subprocess, 'Popen', Popen):
            rc = execution.CLIRunner(str(ROOT))(job, {'PATH': '/usr/bin:/bin'}, lambda _data: None)
        self.assertEqual(rc, 0)
        argv, kwargs = Popen.called
        self.assertEqual(argv[0], '/bin/bash')
        deploy_index = next(i for i, item in enumerate(argv) if item.endswith('/deploy.sh'))
        self.assertEqual(argv[deploy_index + 1:deploy_index + 5],
                         ['cli', '--step', 'all', '--env'])
        self.assertIn('--non-interactive', argv)
        self.assertIn('--debug', argv)
        self.assertEqual(kwargs['env']['RISE_LOG_LEVEL'], 'debug')

    def test_web_runner_runs_stage_sequence(self):
        class Stream:
            def __init__(self):
                self.file = tempfile.TemporaryFile()
                self.file.write(b'ok\n')
                self.file.seek(0)
            def fileno(self):
                return self.file.fileno()
        class Child:
            def __init__(self):
                self.stdout = Stream()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stdout.file.close()
                return False
            def wait(self):
                return 0
        calls = []
        class Popen:
            def __new__(cls, argv, **kwargs):
                calls.append(argv)
                return Child()
        config = Path(tempfile.mkdtemp(prefix='rise-stage-')) / 'site.env'
        config.write_text('CLUSTER_NAME=test\n', encoding='utf-8')
        job = {'config_path': str(config), 'debug': False, 'stage': 'prepare'}
        with mock.patch.object(execution.subprocess, 'Popen', Popen):
            rc = execution.CLIRunner(str(ROOT))(job, {'PATH': '/usr/bin:/bin'}, lambda _data: None)
        self.assertEqual(rc, 0)
        steps = [argv[argv.index('--step') + 1] for argv in calls]
        self.assertEqual(steps, ['access', 'prepare', 'deps', 'services-init', 'services-verify'])

    def test_web_runner_runs_add_workers_expansion(self):
        class Stream:
            def __init__(self):
                self.file = tempfile.TemporaryFile()
                self.file.write(b'expanded\n')
                self.file.seek(0)
            def fileno(self):
                return self.file.fileno()
        class Child:
            def __init__(self):
                self.stdout = Stream()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stdout.file.close()
                return False
            def wait(self):
                return 0
        calls = []
        class Popen:
            def __new__(cls, argv, **kwargs):
                calls.append((argv, kwargs))
                return Child()
        tmp = Path(tempfile.mkdtemp(prefix='rise-expand-'))
        workers = tmp / 'workers.env'
        workers.write_text("NEW_NODES='w2|192.0.2.2|192.0.2.2|root|22|amd64|ubuntu-24.04-debs|worker|ssh|/data|native||'\n", encoding='utf-8')
        job = {'stage': 'add-workers', 'state_dir': str(tmp / 'state'), 'workers_path': str(workers), 'debug': True}
        with mock.patch.object(execution.subprocess, 'Popen', Popen):
            rc = execution.CLIRunner(str(ROOT))(job, {'PATH': '/usr/bin:/bin'}, lambda _data: None)
        self.assertEqual(rc, 0)
        argv, kwargs = calls[0]
        self.assertIn('add-workers', argv)
        self.assertIn('--state-dir', argv)
        self.assertIn('--nodes', argv)
        self.assertIn('-y', argv)
        self.assertNotIn('--debug', argv)
        self.assertEqual(kwargs['env']['RISE_LOG_LEVEL'], 'debug')

    def test_web_runner_supports_resume_step(self):
        class Stream:
            def __init__(self):
                self.file = tempfile.TemporaryFile()
                self.file.write(b'resumed\n')
                self.file.seek(0)
            def fileno(self):
                return self.file.fileno()
        class Child:
            def __init__(self):
                self.stdout = Stream()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stdout.file.close()
                return False
            def wait(self):
                return 0
        calls = []
        class Popen:
            def __new__(cls, argv, **kwargs):
                calls.append((argv, kwargs))
                return Child()
        config = Path(tempfile.mkdtemp(prefix='rise-resume-')) / 'site.env'
        config.write_text('CLUSTER_NAME=test\n', encoding='utf-8')
        job = {'stage': 'resume', 'config_path': str(config), 'debug': True, 'force_resume': True}
        with mock.patch.object(execution.subprocess, 'Popen', Popen):
            rc = execution.CLIRunner(str(ROOT))(job, {'PATH': '/usr/bin:/bin'}, lambda _data: None)
        self.assertEqual(rc, 0)
        argv, _kwargs = calls[0]
        deploy_index = next(i for i, item in enumerate(argv) if item.endswith('/deploy.sh'))
        self.assertEqual(argv[deploy_index + 1:deploy_index + 6],
                         ['cli', '--step', 'resume', '--env', str(config)])
        self.assertIn('--non-interactive', argv)
        self.assertIn('--force-resume', argv)
        self.assertIn('--debug', argv)

        job_no_force = {'stage': 'resume', 'config_path': str(config), 'debug': False, 'force_resume': False}
        with mock.patch.object(execution.subprocess, 'Popen', Popen):
            rc = execution.CLIRunner(str(ROOT))(job_no_force, {'PATH': '/usr/bin:/bin'}, lambda _data: None)
        self.assertEqual(rc, 0)
        self.assertNotIn('--force-resume', calls[1][0])

    def test_cli_menu_workflow_and_http_validation_contracts(self):
        status_sh = (ROOT / 'lib' / 'status.sh').read_text(encoding='utf-8')
        workflow = (ROOT / 'lib' / 'workflow.sh').read_text(encoding='utf-8')
        config_sh = (ROOT / 'lib' / 'config.sh').read_text(encoding='utf-8')
        deploy = (ROOT / 'deploy.sh').read_text(encoding='utf-8')
        self.assertIn('deployment_status()', status_sh)
        self.assertIn('logs/web-executor', status_sh)
        self.assertIn('/var/lib/rise-web-executor', status_sh)
        self.assertNotIn('web-executor', deploy)
        self.assertNotIn('--executor-socket', deploy)
        self.assertNotIn('--data-dir', deploy)
        self.assertIn('ensure_root', deploy)
        self.assertIn('--force-resume', deploy)
        self.assertIn('--allow-format', deploy)
        self.assertNotIn('resume_project_digest', workflow[workflow.index('workflow_fingerprint()'):workflow.index('workflow_steps()')])
        self.assertNotIn('prepare-started', workflow)
        self.assertNotIn('wizard_summary', workflow)
        self.assertIn('FORCE_RESUME', workflow)
        self.assertIn('含 K8s 的部署流程', config_sh)

    def test_state_store_flock_admission_and_cli(self):
        sys.path.insert(0, str(ROOT / 'lib'))
        import state_store
        import json as _json

        with tempfile.TemporaryDirectory(prefix='rise-state-store-') as td:
            state_dir = Path(td) / 'demo' / 'state'

            # 1) Fresh cluster admission passes
            adm = state_store.check_submit_admission(state_dir, 'prepare', 'sha1')
            self.assertEqual(adm, {'is_continuation': False, 'reset_access_wf': False})

            # 2) ClusterLock prevents concurrent process/holder acquisition
            with state_store.ClusterLock(state_dir):
                self.assertTrue(state_store.is_cluster_locked(state_dir))
                with self.assertRaises(state_store.StateError) as busy:
                    state_store.check_submit_admission(state_dir, 'prepare', 'sha1')
                self.assertEqual(busy.exception.code, 'job_busy')
                with self.assertRaises(state_store.StateError) as busy_clear:
                    state_store.clear_abandoned_state(state_dir)
                self.assertEqual(busy_clear.exception.code, 'job_busy')
            self.assertFalse(state_store.is_cluster_locked(state_dir))

            # 3) Zero-mutation access failure allows in-place retry with changed config
            state_store.record_op_start(state_dir, 'demo', 'prepare', 'job-1', 'sha1', 'prepare')
            state_store.record_op_finish(state_dir, 'job-1', 'failed', 'prepare', 'sha1', 'demo')
            adm_retry = state_store.check_submit_admission(state_dir, 'prepare', 'sha2')
            self.assertEqual(adm_retry, {'is_continuation': True, 'reset_access_wf': True})

            # 4) Staged continuation enforces config_sha256 match and blocks post-k8s replay
            state_store.record_op_start(state_dir, 'demo', 'prepare', 'job-2', 'sha2', 'prepare')
            state_store.record_op_finish(state_dir, 'job-2', 'succeeded', 'prepare', 'sha2', 'demo')
            with self.assertRaises(state_store.StateError) as drift:
                state_store.check_submit_admission(state_dir, 'harbor', 'sha3')
            self.assertEqual(drift.exception.code, 'config_changed_between_stages')
            adm_cont = state_store.check_submit_admission(state_dir, 'harbor', 'sha2')
            self.assertEqual(adm_cont, {'is_continuation': True, 'reset_access_wf': False})

            state_store.record_op_start(state_dir, 'demo', 'k8s', 'job-3', 'sha2', 'k8s')
            state_store.record_op_finish(state_dir, 'job-3', 'succeeded', 'k8s', 'sha2', 'demo')
            with self.assertRaises(state_store.StateError) as claimed:
                state_store.check_submit_admission(state_dir, 'prepare', 'sha2')
            self.assertEqual(claimed.exception.code, 'cluster_claimed')

            # 5) reset --all removes state.json and unblocks fresh deploy
            state_store.record_op_start(state_dir, 'demo', 'reset', 'job-4', 'sha2', 'reset')
            state_store.record_op_finish(state_dir, 'job-4', 'succeeded', 'reset', 'sha2', 'demo', reset_all=True)
            self.assertIsNone(state_store.read_state(state_dir))
            adm_fresh = state_store.check_submit_admission(state_dir, 'all', 'sha-new')
            self.assertEqual(adm_fresh, {'is_continuation': False, 'reset_access_wf': False})

            # 6) CLI stage-set and archive-all subcommands work end-to-end
            res_set = subprocess.run(
                [sys.executable, str(ROOT / 'lib' / 'state_store.py'),
                 'stage-set', '--state-dir', str(state_dir), '--stage', 'prepare', '--status', 'succeeded'],
                capture_output=True, text=True, check=True,
            )
            parsed_set = _json.loads(res_set.stdout)
            self.assertEqual(parsed_set['workflow']['stages']['prepare'], 'succeeded')
            self.assertEqual(state_store.workflow_stage_status(state_dir, 'prepare'), 'succeeded')

            res_arch = subprocess.run(
                [sys.executable, str(ROOT / 'lib' / 'state_store.py'),
                 'archive-all', '--state-dir', str(state_dir)],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(_json.loads(res_arch.stdout)['removed'])
            self.assertIsNone(state_store.read_state(state_dir))

            # 7) CLI op-start / op-finish / lock-status round-trip (Phase 2 Bash<->Python symmetry)
            res_start = subprocess.run(
                [sys.executable, str(ROOT / 'lib' / 'state_store.py'),
                 'op-start', '--state-dir', str(state_dir), '--cluster', 'demo',
                 '--op', 'all', '--stage', 'all', '--job-id', 'cli-123', '--config-sha', 'sha-cli'],
                capture_output=True, text=True, check=True,
            )
            started = _json.loads(res_start.stdout)
            self.assertEqual(started['active_op']['job_id'], 'cli-123')
            self.assertEqual(started['lifecycle'], 'provisioning')

            with state_store.ClusterLock(state_dir):
                res_lock_busy = subprocess.run(
                    [sys.executable, str(ROOT / 'lib' / 'state_store.py'),
                     'lock-status', '--state-dir', str(state_dir)],
                    capture_output=True, text=True, check=True,
                )
                self.assertTrue(_json.loads(res_lock_busy.stdout)['locked'])
            res_lock_free = subprocess.run(
                [sys.executable, str(ROOT / 'lib' / 'state_store.py'),
                 'lock-status', '--state-dir', str(state_dir)],
                capture_output=True, text=True, check=True,
            )
            self.assertFalse(_json.loads(res_lock_free.stdout)['locked'])

            res_fin = subprocess.run(
                [sys.executable, str(ROOT / 'lib' / 'state_store.py'),
                 'op-finish', '--state-dir', str(state_dir), '--state', 'succeeded',
                 '--stage', 'all', '--job-id', 'cli-123', '--cluster', 'demo'],
                capture_output=True, text=True, check=True,
            )
            finished = _json.loads(res_fin.stdout)
            self.assertEqual(finished['lifecycle'], 'complete')
            self.assertEqual(finished['last_op']['state'], 'succeeded')
            self.assertNotIn('active_op', finished)

            res_reset_all = subprocess.run(
                [sys.executable, str(ROOT / 'lib' / 'state_store.py'),
                 'op-finish', '--state-dir', str(state_dir), '--state', 'succeeded',
                 '--stage', 'reset', '--job-id', 'cli-124', '--cluster', 'demo', '--reset-all'],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(_json.loads(res_reset_all.stdout)['removed'])
            self.assertIsNone(state_store.read_state(state_dir))

    def test_phase2_bash_state_store_and_cluster_lock_wiring(self):
        common_sh = (ROOT / 'lib' / 'common.sh').read_text(encoding='utf-8')
        workflow_sh = (ROOT / 'lib' / 'workflow.sh').read_text(encoding='utf-8')
        deploy_sh = (ROOT / 'deploy.sh').read_text(encoding='utf-8')
        reset_sh = (ROOT / 'reset.sh').read_text(encoding='utf-8')
        scale_sh = (ROOT / 'scale-worker.sh').read_text(encoding='utf-8')
        status_sh = (ROOT / 'lib' / 'status.sh').read_text(encoding='utf-8')

        self.assertIn('cluster_lock()', common_sh)
        self.assertIn('RISE_CLUSTER_LOCK_HELD', common_sh)
        self.assertIn('state_store_sync()', common_sh)

        self.assertIn('cluster_lock', workflow_sh)
        self.assertIn('state_store_sync stage-set', workflow_sh)
        self.assertIn('state_store_sync op-start', workflow_sh)
        self.assertIn('state_store_sync op-finish', workflow_sh)

        self.assertIn('cluster_lock', deploy_sh)
        self.assertIn('state_store_sync op-start', deploy_sh)
        self.assertIn('state_store_sync op-finish', deploy_sh)

        self.assertIn('cluster_lock', reset_sh)
        self.assertIn('${STATE_DIR}.state.json', reset_sh)
        self.assertIn('state_store_sync archive-all', reset_sh)
        self.assertIn('state_store_sync op-finish', reset_sh)

        self.assertIn('cluster_lock', scale_sh)
        self.assertIn('state_store_sync op-start', scale_sh)
        self.assertIn('state_store_sync op-finish', scale_sh)

        self.assertIn('*.lock)', status_sh)
        self.assertIn('*.state.json)', status_sh)
        self.assertIn('lock-status', status_sh)

        resume_sh = (ROOT / 'lib' / 'resume.sh').read_text(encoding='utf-8')
        self.assertIn('state_store_sync op-finish', resume_sh)

    def test_phase3_cross_process_flock_sigkill_and_crash_recovery(self):
        sys.path.insert(0, str(ROOT / 'lib'))
        import state_store

        with tempfile.TemporaryDirectory(prefix='rise-flock-crash-') as td:
            state_dir = Path(td) / 'demo' / 'state'
            holder_code = (
                f"import sys, time; sys.path.insert(0, {str(ROOT / 'lib')!r}); "
                f"import state_store; "
                f"lock = state_store.ClusterLock({str(state_dir)!r}).acquire(); "
                f"state_store.record_op_start({str(state_dir)!r}, 'demo', 'all', 'proc-1', 'sha1', 'all'); "
                f"print('LOCKED', flush=True); "
                f"time.sleep(30)"
            )
            proc = subprocess.Popen(
                [sys.executable, '-c', holder_code],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                line = proc.stdout.readline().strip()
                self.assertEqual(line, 'LOCKED')
                # While child holds flock, parent sees live lock and rejects submit & clear
                self.assertTrue(state_store.is_cluster_locked(state_dir))
                with self.assertRaises(state_store.StateError) as err_busy:
                    state_store.check_submit_admission(state_dir, 'prepare', 'sha1')
                self.assertEqual(err_busy.exception.code, 'job_busy')
                with self.assertRaises(state_store.StateError) as err_clear:
                    state_store.clear_abandoned_state(state_dir)
                self.assertEqual(err_clear.exception.code, 'job_busy')

                # Simulate hard crash (SIGKILL): kernel releases flock, active_op remains on disk
                proc.kill()
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            self.assertFalse(state_store.is_cluster_locked(state_dir))
            # Dangling active_op without lock is treated as interrupted (blocks silent overwrite)
            with self.assertRaises(state_store.StateError) as err_claimed:
                state_store.check_submit_admission(state_dir, 'prepare', 'sha1')
            self.assertEqual(err_claimed.exception.code, 'cluster_claimed')

            # Explicit clear_abandoned_state unblocks fresh deployment
            cleared = state_store.clear_abandoned_state(state_dir)
            self.assertTrue(cleared['cleared_state'])
            adm = state_store.check_submit_admission(state_dir, 'all', 'sha-fresh')
            self.assertEqual(adm, {'is_continuation': False, 'reset_access_wf': False})


if __name__ == '__main__':
    unittest.main()
