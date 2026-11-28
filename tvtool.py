#!/usr/bin/env python3
"""Diagnostics and reversible cleanup for the Xiaomi MiTV-MOOQ1 build 8277."""

import argparse
from contextlib import contextmanager
import csv
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
from statistics import median
from subprocess import run, TimeoutExpired
import sys
import tempfile
from time import sleep


MODEL = 'MiTV-MOOQ1'
BUILD = '8277'
CUSTOM_HOME = 'com.gathin.tvhome'
STOCK_HOME = 'com.google.android.tvlauncher'
PLAY_STORE = 'com.android.vending'
TV_SETTINGS = 'com.android.tv.settings'
TV_INPUT_PERMISSION = 'android.permission.TV_INPUT_HARDWARE'
PROFILE = f'{MODEL}/{BUILD}'
VERSION = '0.1.0'


@dataclass(frozen=True)
class Package:
    name: str
    purpose: str
    group: str = 'base'
    needs_custom_home: bool = False


PACKAGES = (
    Package('com.miui.tv.analytics', 'аналитика Xiaomi'),
    Package('com.xm.webcontent', 'промоматериалы Xiaomi'),
    Package('com.mitv.tvhome.michannel', 'лента рекомендаций Xiaomi'),
    Package('android.autoinstalls.config.xiaomi.amelie', 'автопредустановка Xiaomi'),
    Package('com.google.android.tvrecommendations', 'рекомендации штатного Android TV', needs_custom_home=True),
    Package('com.mitv.tvhome.mitvplus', 'приложение Xiaomi TV+', 'extras'),
    Package('com.xiaomi.mimusic2', 'приложение Mi Music', 'extras'),
    Package('com.google.android.play.games', 'приложение Google Play Игры', 'extras'),
    Package('com.mitv.tvhome.atv', 'главный экран PatchWall и его кнопка', 'patchwall', True),
)
PACKAGE_NAMES = {package.name for package in PACKAGES}
RESTORE = {0: 'default-state', 1: 'enable'}


class ToolError(Exception):
    pass


class TV:
    def __init__(self, adb, device, port=None):
        self.command = [adb]
        if port is not None:
            self.command += ['-P', str(port)]
        self.command += ['-s', device, 'shell']

    def shell(self, command, *, timeout=15, allow_failure=False):
        # Shell strings are fixed commands or include validated package names or numbers.
        try:
            result = run(self.command + [command], capture_output=True, text=True, timeout=timeout)
        except TimeoutExpired as error:
            raise ToolError('Тайм-аут ADB. Проверьте сеть и состояние телевизора.') from error
        except FileNotFoundError as error:
            raise ToolError('ADB не найден. Установите Android SDK Platform-Tools или укажите --adb.') from error
        if result.returncode and not allow_failure:
            detail = result.stderr.strip() or result.stdout.strip() or f'код {result.returncode}'
            raise ToolError(f'Команда ADB завершилась ошибкой: {detail}')
        return result.stdout.strip()

    def identify(self):
        identity = {key: self.shell(f'getprop {prop}') for key, prop in (
            ('model', 'ro.product.model'), ('device', 'ro.product.device'),
            ('android', 'ro.build.version.release'), ('build', 'ro.build.version.incremental'),
            ('region', 'ro.boot.region'), ('security_patch', 'ro.build.version.security_patch'),
        )}
        if (identity['model'], identity['device'], identity['android'], identity['build']) != (MODEL, 'tarzan', '11', BUILD):
            raise ToolError(f"Профиль {PROFILE} не подходит: {identity['model']} / {identity['device']} / "
                            f"Android {identity['android']} / {identity['build']}.")
        return identity

    def list_packages(self, flag=''):
        output = self.shell(f'pm list packages --user 0 {flag}')
        return {line.removeprefix('package:').strip() for line in output.splitlines() if line.startswith('package:')}

    def package_state(self, package):
        data = self.shell(f'dumpsys package {package}')
        match = re.search(r'^\s*User 0: .*?\binstalled=true\b.*?\benabled=(\d+)', data, re.MULTILINE)
        if match is None:
            raise ToolError(f'Не удалось подтвердить состояние {package} для пользователя 0.')
        privileged = f'{TV_INPUT_PERMISSION}: granted=true' in data
        return int(match.group(1)), privileged

    def component(self, intent):
        output = self.shell(f'cmd package resolve-activity --brief --user 0 {intent}')
        return next((line for line in reversed(output.splitlines()) if re.fullmatch(r'[\w.]+/[\w.$]+', line)), '')

    def critical_state(self):
        home = self.component('-a android.intent.action.MAIN -c android.intent.category.HOME')
        play = self.component(f'-a android.intent.action.MAIN -c android.intent.category.LEANBACK_LAUNCHER -p {PLAY_STORE}')
        inputs = self.shell('cmd package query-services --components --user 0 -a android.media.tv.TvInputService')
        return {
            'home': home,
            'play': play,
            'inputs': sorted(line.strip() for line in inputs.splitlines() if '/' in line),
        }

    def foreground(self):
        output = self.shell('dumpsys activity activities | grep mResumedActivity', allow_failure=True)
        match = re.search(r'\bu0 ([\w.]+)/[\w.$]+', output)
        return match.group(1) if match else ''

    def require_baseline(self):
        state = self.critical_state()
        home_package = state['home'].split('/', 1)[0]
        if home_package not in {CUSTOM_HOME, STOCK_HOME}:
            raise ToolError('Для очистки нужен штатный главный экран Android TV или CleanYourTV.')
        if not state['play'].startswith(PLAY_STORE + '/'):
            raise ToolError('Не удалось подтвердить доступность Google Play Маркета.')
        if not any('HDMIInputService' in service for service in state['inputs']):
            raise ToolError('Не удалось подтвердить наличие штатного HDMI-входа в Android.')
        return state

    def serial(self):
        value = self.shell('getprop ro.serialno')
        if not value or value.lower() in {'unknown', 'null'}:
            raise ToolError('Телевизор не сообщил серийный идентификатор для безопасной привязки отката.')
        return value


def make_plan(tv, baseline, extras=False, patchwall=False):
    installed = tv.list_packages()
    enabled = tv.list_packages('-e')
    groups = {'base'}
    if extras:
        groups.add('extras')
    if patchwall:
        groups.add('patchwall')
    custom_home = baseline['home'].split('/', 1)[0] == CUSTOM_HOME
    plan = []
    for package in PACKAGES:
        if package.group not in groups:
            continue
        if package.name not in installed:
            state, status = None, 'не установлено'
        else:
            state, privileged = tv.package_state(package.name)
            if package.name not in enabled:
                status = 'уже отключено'
            elif package.needs_custom_home and not custom_home:
                status = 'требуется CleanYourTV в качестве главного экрана'
            elif privileged or any(service.startswith(package.name + '/') for service in baseline['inputs']):
                status = 'пропуск: связано с ТВ-входами'
            elif state not in RESTORE:
                status = f'пропуск: неожиданное состояние {state}'
            else:
                status = 'будет отключено'
        plan.append({'package': package.name, 'description': package.purpose, 'state': state, 'status': status})
    return plan


def device_token(serial, salt):
    return hmac.new(bytes.fromhex(salt), serial.encode(), 'sha256').hexdigest()


@contextmanager
def device_lock(serial):
    lock_dir = Path(tempfile.gettempdir()) / f'xiaomi-tv-8277-{os.getuid()}'
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    info = lock_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ToolError(f'Небезопасный каталог блокировки: {lock_dir}.')
    digest = sha256(serial.encode()).hexdigest()
    path = lock_dir / f'{digest}.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ToolError('На этом компьютере уже выполняется очистка или откат телевизора.') from error
        yield


def save_journal(path, journal, *, create=False):
    if create and (path.exists() or path.is_symlink()):
        raise ToolError(f'Файл отката уже существует: {path}. Укажите новый файл.')
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(journal, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
            if create:
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def restore_pending(tv, path, journal):
    for package in reversed(journal['pending'].copy()):
        expected = journal['original'][package]
        current, _ = tv.package_state(package)
        if current not in {expected, 3}:
            raise ToolError(f'{package}: текущее состояние {current} отличается от записанного. Откат остановлен.')
        if current != expected:
            tv.shell(f'pm {RESTORE[expected]} --user 0 {package}')
        state, _ = tv.package_state(package)
        if state != expected or package not in tv.list_packages('-e'):
            raise ToolError(f'Не удалось восстановить {package}. Повторите restore после проверки подключения.')
        journal['pending'].remove(package)
        save_journal(path, journal)


def apply_cleanup(tv, path, *, extras=False, patchwall=False):
    serial = tv.serial()
    with device_lock(serial):
        tv.identify()
        baseline = tv.require_baseline()
        plan = make_plan(tv, baseline, extras, patchwall)
        changes = {item['package']: item['state'] for item in plan if item['status'] == 'будет отключено'}
        if not changes:
            return plan, []
        salt = secrets.token_hex(16)
        journal = {'version': 1, 'profile': PROFILE, 'salt': salt, 'device': device_token(serial, salt),
                   'original': changes, 'pending': [], 'baseline': baseline}
        save_journal(path, journal, create=True)
        try:
            for package, original in changes.items():
                if tv.package_state(package) != (original, False) or package not in tv.list_packages('-e'):
                    raise ToolError(f'{package}: состояние изменилось во время очистки.')
                journal['pending'].append(package)
                save_journal(path, journal)
                tv.shell(f'pm disable-user --user 0 {package}')
                if tv.package_state(package)[0] != 3:
                    raise ToolError(f'Android не подтвердил отключение {package}.')
            if not changes.keys() <= tv.list_packages('-d') or tv.critical_state() != baseline:
                raise ToolError('Не прошла проверка пакетов, главного экрана, Google Play или ТВ-входов.')
        except (ToolError, OSError, KeyboardInterrupt) as error:
            try:
                restore_pending(tv, path, journal)
            except (ToolError, OSError, KeyboardInterrupt) as rollback_error:
                raise ToolError(f'Очистка прервана: {error}. Автооткат не завершён: {rollback_error}. '
                                f'Файл отката: {path}') from error
            raise ToolError(f'Очистка прервана, исходные состояния восстановлены: {error}') from error
        return plan, list(changes)


def read_journal(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        original = data['original']
        pending = data['pending']
        if (data['version'] != 1 or data['profile'] != PROFILE or not isinstance(original, dict)
                or not set(original) <= PACKAGE_NAMES or any(type(state) is not int or state not in RESTORE for state in original.values())
                or not isinstance(pending, list) or len(set(pending)) != len(pending) or not set(pending) <= set(original)
                or not re.fullmatch(r'[0-9a-f]{32}', data['salt']) or not re.fullmatch(r'[0-9a-f]{64}', data['device'])
                or not isinstance(data['baseline'], dict)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ToolError(f'Некорректный файл отката: {path}') from error
    return data


def restore_cleanup(tv, path):
    serial = tv.serial()
    with device_lock(serial):
        tv.identify()
        journal = read_journal(path)
        if not hmac.compare_digest(device_token(serial, journal['salt']), journal['device']):
            raise ToolError('Файл отката принадлежит другому телевизору.')
        restored = journal['pending'].copy()
        restore_pending(tv, path, journal)
        return restored, tv.critical_state() == journal['baseline']


def cpu_samples(text):
    samples = []
    for sample in text.split('Tasks:')[1:]:
        total = re.search(r'^(\d+)%cpu.*?\b(\d+)%idle.*?\b(\d+)%iow', sample, re.MULTILINE)
        processes = []
        for line in sample.splitlines():
            match = re.fullmatch(r'\s*\d+\s+(\d+(?:\.\d+)?)\s+(\S+)\s*', line)
            if match:
                value, name = match.groups()
                processes.append({'name': name, 'cpu_percent_of_one_core': float(value)})
        if total or processes:
            capacity, idle, iowait = [int(x) for x in total.groups()] if total else (None, None, None)
            samples.append({'capacity': capacity, 'idle': idle, 'iowait': iowait, 'processes': processes})
    return samples


def frame_times(text):
    columns = []
    times = []
    marker = re.search(r'^Stats since: (\d+)ns', text, re.MULTILINE)
    since = int(marker.group(1)) if marker else 0
    for line in text.splitlines():
        if line.startswith('Flags,IntendedVsync,'):
            columns = next(csv.reader([line]))
        elif columns and re.match(r'^\d+,\d+,', line):
            try:
                frame = {key: int(value) for key, value in zip(columns, next(csv.reader([line]))) if key and value}
                start = frame['IntendedVsync']
                duration = frame['FrameCompleted'] - start
            except (KeyError, ValueError):
                continue
            if frame.get('Flags') == 0 and start >= since and 0 < duration < 5_000_000_000:
                times.append(duration / 1e6)
    return times


def diagnose(tv, identity, samples, watch):
    stats = tv.critical_state()
    enabled = tv.list_packages('-e')
    disabled = tv.list_packages('-d')
    memory = tv.shell("grep -E '^(MemTotal|MemFree|Buffers|Cached|SwapTotal|SwapFree):' /proc/meminfo")
    memory_kib = {name: int(value) for name, value in re.findall(r'^(\w+):\s+(\d+) kB', memory, re.MULTILINE)}
    sample_command = f'top -b -n {samples} -d 1 -m 12 -o PID,%CPU,NAME -s 2'
    watched = None
    if watch:
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]*(?::[A-Za-z0-9_.-]+)?', watch):
            raise ToolError('Некорректное имя процесса для --watch.')
        pids = tv.shell(f'pidof {watch}', allow_failure=True).split()
        if pids and all(re.fullmatch(r'[1-9]\d*', pid) for pid in pids):
            watched = cpu_samples(tv.shell(sample_command + ' -p ' + ','.join(pids), timeout=samples + 10))
        else:
            watched = []
    return {
        'tv': identity,
        'storage': tv.shell('df -h /data').splitlines(),
        'memory_kib': memory_kib,
        'home': stats['home'],
        'play_store_available': stats['play'].startswith(PLAY_STORE + '/'),
        'hdmi_service_present': any('HDMIInputService' in service for service in stats['inputs']),
        'cleanup_packages': {pkg.name: 'enabled' if pkg.name in enabled else 'disabled' if pkg.name in disabled else 'absent' for pkg in PACKAGES},
        'samples': cpu_samples(tv.shell(sample_command, timeout=samples + 10)),
        'watched_process': watch,
        'watched_samples': watched,
    }


def benchmark(tv, trials):
    home = tv.critical_state()['home'].split('/', 1)[0]
    if home not in {CUSTOM_HOME, STOCK_HOME} or tv.foreground() != home:
        raise ToolError('Откройте главный экран CleanYourTV или Android TV перед замером.')
    completed = []
    for _ in range(trials):
        if tv.foreground() != home:
            raise ToolError('Тест остановлен: на телевизоре открыт другой экран.')
        try:
            launched = tv.shell('am start -W -a android.settings.SETTINGS')
            if 'Status: ok' not in launched or tv.foreground() != TV_SETTINGS:
                raise ToolError('Не удалось открыть штатные Настройки для теста.')
            sleep(1)
            tv.shell(f'dumpsys gfxinfo {home} reset')
            tv.shell('input keyevent KEYCODE_HOME')
            sleep(1.2)
            if tv.foreground() != home:
                raise ToolError('После нажатия «Домой» главный экран не открылся.')
            times = frame_times(tv.shell(f'dumpsys gfxinfo {home} framestats'))
            if not times:
                raise ToolError('Android не вернул кадры для измерения. Попробуйте повторить тест.')
            completed.append({'frames': len(times), 'max_ms': round(max(times), 2),
                              'frames_over_33_ms': sum(time > 1000 / 30 for time in times)})
        finally:
            if tv.foreground() == TV_SETTINGS:
                tv.shell('input keyevent KEYCODE_HOME')
    return {'home': home, 'trials': completed,
            'median_of_max_ms': round(median(trial['max_ms'] for trial in completed), 2),
            'trials_over_33_ms': sum(trial['frames_over_33_ms'] > 0 for trial in completed)}


def bounded_int(low, high):
    def convert(value):
        number = int(value)
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f'укажите число от {low} до {high}')
        return number
    return convert


def print_json(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def print_plan(plan):
    for item in plan:
        print(f"{item['status']}: {item['description']} ({item['package']})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--device', required=True, metavar='SERIAL', help='выбранное устройство из adb devices')
    parser.add_argument('--adb', default='adb', help='путь к исполняемому файлу adb')
    parser.add_argument('--adb-port', type=bounded_int(1, 65535), help='нестандартный порт локального сервера ADB')
    commands = parser.add_subparsers(dest='command', required=True)
    audit = commands.add_parser('diagnose', help='прочитать настройки, память, хранилище и загрузку CPU')
    audit.add_argument('--samples', type=bounded_int(2, 12), default=5)
    audit.add_argument('--watch', metavar='PROCESS', help='отдельно измерить указанный процесс')
    bench = commands.add_parser('benchmark', help='замерить возврат на главный экран из Настроек')
    bench.add_argument('--trials', type=bounded_int(1, 10), default=3)
    for action, description in (('plan', 'показать предлагаемые изменения'), ('apply', 'применить очистку с файлом отката')):
        sub = commands.add_parser(action, help=description)
        sub.add_argument('--extras', action='store_true', help='включить Xiaomi TV+, Mi Music и Play Игры')
        sub.add_argument('--patchwall', action='store_true', help='включить PatchWall в список на отключение')
        if action == 'apply':
            sub.add_argument('--state', type=Path, required=True, help='новый локальный файл отката')
    undo = commands.add_parser('restore', help='восстановить исходные состояния из файла отката')
    undo.add_argument('--state', type=Path, required=True, help='файл отката от apply')
    args = parser.parse_args()
    tv = TV(args.adb, args.device, args.adb_port)
    try:
        identity = tv.identify()
        if args.command == 'diagnose':
            print_json(diagnose(tv, identity, args.samples, args.watch))
        elif args.command == 'benchmark':
            print_json(benchmark(tv, args.trials))
        elif args.command == 'plan':
            print_plan(make_plan(tv, tv.require_baseline(), args.extras, args.patchwall))
        elif args.command == 'apply':
            plan, changed = apply_cleanup(tv, args.state, extras=args.extras, patchwall=args.patchwall)
            print_plan(plan)
            if changed:
                print(f'Отключено: {len(changed)}. Файл отката: {args.state}')
            else:
                print('Подходящих активных пакетов для отключения нет.')
        else:
            restored, baseline_matches = restore_cleanup(tv, args.state)
            print(f'Восстановлено пакетов: {len(restored)}.')
            if not baseline_matches:
                print('Главный экран, Google Play или список ТВ-входов отличается от исходной проверки.', file=sys.stderr)
                return 1
    except (ToolError, OSError, KeyboardInterrupt) as error:
        print(f'Ошибка: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
