"""Integration tests: disposable Git remotes and a simulated systemd service."""
import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'update.sh'


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='metar-updater-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / 'remote.git'
        self.source = self.root / 'source'
        self.home = self.root / 'home'
        self.local = self.home / 'Projects' / 'metar_monitor'
        self.local.parent.mkdir(parents=True)
        self.fakebin = self.root / 'bin'
        self.fakebin.mkdir()
        self.calls = self.root / 'calls'
        self.env = dict(os.environ, HOME=str(self.home),
                        PATH=str(self.fakebin) + os.pathsep + os.environ['PATH'],
                        GIT_AUTHOR_NAME='Updater Test', GIT_AUTHOR_EMAIL='test@example.invalid',
                        GIT_COMMITTER_NAME='Updater Test', GIT_COMMITTER_EMAIL='test@example.invalid',
                        GIT_CONFIG_NOSYSTEM='1', UPDATE_TEST_CALLS=str(self.calls))
        self.git(self.root, 'init', '--bare', '--initial-branch=main', str(self.remote))
        self.git(self.root, 'clone', str(self.remote), str(self.source))
        (self.source / 'app.py').write_text('initial\n')
        (self.source / 'metar_config.json').write_text('{"visited": false}\n')
        self.git(self.source, 'add', '.')
        self.git(self.source, 'commit', '-m', 'Initial')
        self.git(self.source, 'push', 'origin', 'main')
        self.git(self.root, 'clone', str(self.remote), str(self.local))
        self.initial = self.git(self.local, 'rev-parse', 'HEAD').strip()
        self.log = self.local / 'logs' / 'update.log'
        self.pending = self.local / '.git' / 'metar-update.pending'
        self.applied = self.local / '.git' / 'metar-update.applied'
        self.make_stub('sudo', '''#!/bin/bash
printf 'sudo %s\\n' "$*" >> "$UPDATE_TEST_CALLS"
[[ "$*" == '-n systemctl restart metar-monitor.service' ]] || exit 99
exit "${UPDATE_TEST_RESTART_RESULT:-0}"
''')
        self.make_stub('systemctl', '''#!/bin/bash
printf 'systemctl %s\\n' "$*" >> "$UPDATE_TEST_CALLS"
[[ "$*" == 'is-active --quiet metar-monitor.service' ]] || exit 99
exit "${UPDATE_TEST_ACTIVE_RESULT:-0}"
''')

    def make_stub(self, name, text):
        path = self.fakebin / name
        path.write_text(text)
        path.chmod(0o755)

    def git(self, cwd, *args):
        return subprocess.check_output(['git', *args], cwd=cwd, env=self.env,
                                       stderr=subprocess.STDOUT, universal_newlines=True)

    def upstream(self, file='app.py', text='updated\n'):
        (self.source / file).write_text(text)
        self.git(self.source, 'add', file)
        self.git(self.source, 'commit', '-m', 'Upstream update')
        self.git(self.source, 'push', 'origin', 'main')
        return self.git(self.source, 'rev-parse', 'HEAD').strip()

    def update(self, **extra):
        return subprocess.run(['bash', str(SCRIPT)], cwd=self.root,
                              env=dict(self.env, **extra), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)

    def head(self):
        return self.git(self.local, 'rev-parse', 'HEAD').strip()

    def call_log(self):
        return self.calls.read_text() if self.calls.exists() else ''

    def test_noop_does_not_restart_or_claim_applied(self):
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.call_log(), '')
        self.assertFalse(self.applied.exists())

    def test_fast_forward_keeps_unrelated_local_visit_flags_and_records_restart(self):
        config = self.local / 'metar_config.json'
        config.write_text('{"visited": true}\n')
        visit_history = self.local / 'visited_log.json'
        visit_history.write_text('{"KPLU": ["visit"]}\n')
        target = self.upstream()
        result = self.update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.head(), target)
        self.assertEqual(config.read_text(), '{"visited": true}\n')
        self.assertEqual(visit_history.read_text(), '{"KPLU": ["visit"]}\n')
        self.assertEqual(self.applied.read_text().strip(), target)
        self.assertFalse(self.pending.exists())
        self.assertIn('Service restarted for ' + target, self.log.read_text())
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.call_log().count('sudo '), 1)

    def test_overlapping_config_update_preserves_local_bytes_without_restart_or_autostash(self):
        path = self.local / 'metar_config.json'
        path.write_text('{"visited": true}\n')
        self.git(self.local, 'config', 'merge.autostash', 'true')
        self.upstream('metar_config.json', '{"visited": false,"led": 67}\n')
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(path.read_text(), '{"visited": true}\n')
        self.assertEqual(self.head(), self.initial)
        self.assertEqual(self.git(self.local, 'stash', 'list'), '')
        self.assertEqual(self.call_log(), '')
        self.assertFalse(self.pending.exists())
        self.assertIn('Fast-forward failed', self.log.read_text())
        self.assertNotIn('Service restarted', self.log.read_text())

    def test_fetch_failure_stops_even_if_tracking_ref_exists(self):
        self.upstream()
        self.git(self.local, 'fetch', 'origin')
        self.git(self.local, 'remote', 'set-url', 'origin', str(self.root / 'missing.git'))
        self.assertNotEqual(self.update().returncode, 0)
        self.assertEqual(self.head(), self.initial)
        self.assertIn('Fetch failed', self.log.read_text())
        self.assertEqual(self.call_log(), '')

    def test_restart_failure_retries_when_revisions_match(self):
        target = self.upstream()
        self.assertNotEqual(self.update(UPDATE_TEST_RESTART_RESULT='1').returncode, 0)
        self.assertEqual(self.head(), target)
        self.assertEqual(self.pending.read_text().strip(), target)
        self.assertFalse(self.applied.exists())
        self.assertIn('Service restart failed', self.log.read_text())
        self.assertNotIn('Service restarted', self.log.read_text())
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.call_log().count('sudo '), 2)
        self.assertEqual(self.applied.read_text().strip(), target)
        self.assertFalse(self.pending.exists())
        self.assertIn('Service restarted for ' + target, self.log.read_text())

    def test_service_not_active_keeps_pending_receipt(self):
        target = self.upstream()
        self.assertNotEqual(self.update(UPDATE_TEST_ACTIVE_RESULT='1').returncode, 0)
        self.assertEqual(self.pending.read_text().strip(), target)
        self.assertFalse(self.applied.exists())
        self.assertIn('Service not active', self.log.read_text())
        self.assertNotIn('Service restarted', self.log.read_text())
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.applied.read_text().strip(), target)

    def test_crash_after_checkout_retries_recorded_target(self):
        target = self.upstream()
        self.git(self.local, 'fetch', 'origin')
        self.pending.write_text(target + '\n')
        self.git(self.local, 'merge', '--ff-only', target)
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.applied.read_text().strip(), target)
        self.assertEqual(self.call_log().count('sudo '), 1)

    def test_diverged_local_commit_is_not_overwritten(self):
        (self.local / 'local.txt').write_text('local commit')
        self.git(self.local, 'add', 'local.txt')
        self.git(self.local, 'commit', '-m', 'Local change')
        local = self.head()
        self.upstream()
        self.assertNotEqual(self.update().returncode, 0)
        self.assertEqual(self.head(), local)
        self.assertEqual(self.call_log(), '')
        self.assertIn('Cannot fast-forward', self.log.read_text())

    def test_wrong_branch_and_detached_head_are_not_updated(self):
        self.upstream()
        self.git(self.local, 'checkout', '-b', 'work')
        self.assertNotEqual(self.update().returncode, 0)
        self.git(self.local, 'checkout', '--detach', self.initial)
        self.assertNotEqual(self.update().returncode, 0)
        self.assertEqual(self.head(), self.initial)
        self.assertEqual(self.call_log(), '')

    def test_parallel_job_lock_prevents_another_update(self):
        self.upstream()
        with (self.local / '.git' / 'metar-update.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.update().returncode, 0)
            self.assertEqual(self.head(), self.initial)
            self.assertEqual(self.call_log(), '')
            self.assertIn('another update holds the lock', self.log.read_text())
        self.assertEqual(self.update().returncode, 0)


if __name__ == '__main__':
    unittest.main()
