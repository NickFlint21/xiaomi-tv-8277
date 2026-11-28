import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import tvtool


ANALYTICS, PROMO, CHANNEL, AUTOINSTALLS, RECOMMENDATIONS, TV_PLUS, MUSIC, GAMES, PATCHWALL = (
    package.name for package in tvtool.PACKAGES
)


class FakeTV:
    def __init__(self):
        self.states = {package.name: 0 for package in tvtool.PACKAGES}
        self.states[PROMO] = 1
        self.states[CHANNEL] = 3
        self.privileged = set()
        self.home = 'com.gathin.tvhome/.MainActivity'
        self.inputs = ['com.mediatek.tvinput/.hdmi.HDMIInputService']
        self.serial_number = 'test-tv-one'
        self.failure = None
        self.rollback_failure = False
        self.commands = []

    def serial(self):
        return self.serial_number

    def identify(self):
        return {'model': 'MiTV-MOOQ1', 'build': '8277'}

    def require_baseline(self):
        return self.critical_state()

    def critical_state(self):
        return {'home': self.home, 'inputs': self.inputs.copy(), 'play': 'com.android.vending/.TvMainActivity'}

    def list_packages(self, flag=''):
        if flag == '-e':
            return {package for package, state in self.states.items() if state in (0, 1)}
        if flag == '-d':
            return {package for package, state in self.states.items() if state == 3}
        return set(self.states)

    def package_state(self, package):
        return self.states[package], package in self.privileged

    def shell(self, command):
        pm, action, option, user, package = command.split()
        assert (pm, option, user) == ('pm', '--user', '0')
        self.commands.append((action, package))
        if self.rollback_failure and action != 'disable-user':
            raise tvtool.ToolError('disconnected during rollback')
        self.states[package] = {'disable-user': 3, 'default-state': 0, 'enable': 1}[action]
        if package == self.failure and action == 'disable-user':
            self.failure = None
            raise tvtool.ToolError('connection dropped after the change')
        return ''


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'rollback.json'
        local_tmp = patch.object(tvtool.tempfile, 'gettempdir', return_value=self.temporary.name)
        local_tmp.start()
        self.addCleanup(local_tmp.stop)
        self.tv = FakeTV()

    def test_plan_guards_tv_inputs_and_stock_home(self):
        self.tv.home = 'com.google.android.tvlauncher/.MainActivity'
        self.tv.privileged = {ANALYTICS}
        self.tv.inputs.append(f'{PROMO}/.TvInputService')
        plan = tvtool.make_plan(self.tv, self.tv.critical_state(), patchwall=True)
        states = {item['package']: item['status'] for item in plan}
        self.assertEqual(states[ANALYTICS], 'пропуск: связано с ТВ-входами')
        self.assertEqual(states[PROMO], 'пропуск: связано с ТВ-входами')
        self.assertEqual(states[CHANNEL], 'уже отключено')
        self.assertEqual(states[AUTOINSTALLS], 'будет отключено')
        self.assertTrue(states[RECOMMENDATIONS].startswith('требуется'))
        self.assertTrue(states[PATCHWALL].startswith('требуется'))
        self.assertNotIn(TV_PLUS, states)

    def test_round_trip_preserves_already_disabled_apps_and_exact_states(self):
        initial = self.tv.states.copy()
        _, changed = tvtool.apply_cleanup(self.tv, self.path, extras=True, patchwall=True)
        self.assertEqual(set(changed), set(initial) - {CHANNEL})
        self.assertTrue(all(value == 3 for value in self.tv.states.values()))
        self.assertNotIn(self.tv.serial_number, self.path.read_text())
        restored, match = tvtool.restore_cleanup(self.tv, self.path)
        self.assertEqual(restored, changed)
        self.assertTrue(match)
        self.assertEqual(self.tv.states, initial)
        self.assertEqual(tvtool.restore_cleanup(self.tv, self.path), ([], True))
        self.assertIn(('enable', PROMO), self.tv.commands)
        self.assertNotIn(CHANNEL, [package for _, package in self.tv.commands])

    def test_timeout_after_write_restores_only_attempted_packages(self):
        initial = self.tv.states.copy()
        self.tv.failure = PROMO
        with self.assertRaisesRegex(tvtool.ToolError, 'исходные состояния восстановлены'):
            tvtool.apply_cleanup(self.tv, self.path)
        self.assertEqual(self.tv.states, initial)
        self.assertEqual(self.tv.commands, [('disable-user', ANALYTICS), ('disable-user', PROMO),
                                           ('enable', PROMO), ('default-state', ANALYTICS)])
        self.assertEqual(tvtool.read_journal(self.path)['pending'], [])

    def test_interrupted_rollback_can_be_retried(self):
        initial = self.tv.states.copy()
        self.tv.failure = PROMO
        self.tv.rollback_failure = True
        with self.assertRaisesRegex(tvtool.ToolError, 'Автооткат не завершён'):
            tvtool.apply_cleanup(self.tv, self.path)
        self.assertEqual(tvtool.read_journal(self.path)['pending'], [ANALYTICS, PROMO])
        self.tv.rollback_failure = False
        tvtool.restore_cleanup(self.tv, self.path)
        self.assertEqual(self.tv.states, initial)

    def test_different_tv_cannot_use_the_journal(self):
        tvtool.apply_cleanup(self.tv, self.path)
        second = FakeTV()
        second.serial_number = 'test-tv-two'
        with self.assertRaisesRegex(tvtool.ToolError, 'другому телевизору'):
            tvtool.restore_cleanup(second, self.path)
        self.assertEqual(second.commands, [])

    def test_tampered_package_cannot_be_restored(self):
        tvtool.apply_cleanup(self.tv, self.path)
        data = json.loads(self.path.read_text())
        data['original']['com.android.vending'] = 0
        data['pending'].append('com.android.vending')
        self.path.write_text(json.dumps(data))
        before = self.tv.commands.copy()
        with self.assertRaisesRegex(tvtool.ToolError, 'Некорректный файл'):
            tvtool.restore_cleanup(self.tv, self.path)
        self.assertEqual(self.tv.commands, before)

    def test_noop_does_not_create_journal(self):
        self.tv.states = dict.fromkeys(self.tv.states, 3)
        _, changed = tvtool.apply_cleanup(self.tv, self.path, extras=True, patchwall=True)
        self.assertEqual(changed, [])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.tv.commands, [])

    def test_existing_journal_is_not_overwritten(self):
        self.path.write_text('previous')
        with self.assertRaisesRegex(tvtool.ToolError, 'уже существует'):
            tvtool.apply_cleanup(self.tv, self.path)
        self.assertEqual(self.path.read_text(), 'previous')
        self.assertEqual(self.tv.commands, [])


class MeasurementTests(unittest.TestCase):
    def test_cpu_samples_omit_pids_and_preserve_one_core_units(self):
        log = ('Tasks: 4 total\n400%cpu 4%user 96%nice 0%sys 300%idle 0%iow\n'
               '  PID %CPU[NAME]\n  19 98.1 ru.ivi.client\n')
        self.assertEqual(tvtool.cpu_samples(log), [{
            'capacity': 400, 'idle': 300, 'iowait': 0,
            'processes': [{'name': 'ru.ivi.client', 'cpu_percent_of_one_core': 98.1}],
        }])

    def test_frames_skip_flagged_stale_and_unfinished_rows(self):
        frames = ('Stats since: 100000000ns\nFlags,IntendedVsync,Vsync,FrameCompleted,\n'
                  '0,99000000,99000000,132000000,\n1,100000000,100000000,999000000,\n'
                  '0,100000000,100000000,140000000,\n0,110000000,110000000,0,\n'
                  '0,120000000,120000000,134000000,\n0,120000000,120000000,,' )
        self.assertEqual(tvtool.frame_times(frames), [40.0, 14.0])


if __name__ == '__main__':
    unittest.main()
