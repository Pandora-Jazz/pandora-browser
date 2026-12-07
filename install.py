#!/usr/bin/env python3
"""Install a pinned Pandora Browser release for the current Linux user."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

SOURCE = Path(__file__).resolve().parent
sys.path.insert(0, str(SOURCE / 'runtime'))
from codex_project import configure, write

NODE_VERSION = '24.23.0'
NODE_ARCHIVE = f'node-v{NODE_VERSION}-linux-x64'
NODE_SHA256 = '2fc22187ff0f84142061112bb34fa8e1f5161172f0735b8aa98ba45917fa2369'
FILES = ('browser.py', 'session.py', 'codex_project.py', 'pandora-browser-persistent.service')
UNIT_NAME = 'pandora-browser-persistent.service'


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise RuntimeError(f'Expected a private directory owned by this user: {path}')
    return path


def json_write(path, value):
    write(path, (json.dumps(value, sort_keys=True, indent=2) + '\n').encode(), 0o600)


def match(path, expected):
    if path.is_symlink() or path.exists() and (not path.is_file() or path.read_bytes() != expected):
        raise RuntimeError(f'Existing file differs from Pandora Browser managed content: {path}')


def checked_json(path, default):
    if path.is_symlink():
        raise RuntimeError(f'Refusing a symlink for installer state: {path}')
    return json.loads(path.read_text()) if path.exists() else default


def runtime_node(prefix):
    runtimes = private_directory(prefix / 'runtimes')
    target = runtimes / NODE_ARCHIVE
    receipt = target / '.archive-sha256'
    if target.exists():
        if target.is_symlink() or not receipt.is_file() or receipt.read_text().strip() != NODE_SHA256:
            raise RuntimeError(f'Node installation provenance mismatch: {target}')
        return target
    download = f'https://nodejs.org/dist/v{NODE_VERSION}/{NODE_ARCHIVE}.tar.xz'
    with tempfile.TemporaryDirectory(dir=runtimes) as temporary:
        area = Path(temporary)
        archive = area / 'node.tar.xz'
        print(f'Downloading pinned Node {NODE_VERSION}', flush=True)
        with urllib.request.urlopen(download, timeout=45) as response, archive.open('wb') as output:
            shutil.copyfileobj(response, output)
        if sha256(archive) != NODE_SHA256:
            raise RuntimeError('Pinned Node archive checksum mismatch')
        with tarfile.open(archive) as source:
            source.extractall(area, filter='data')
        staged = area / NODE_ARCHIVE
        (staged / '.archive-sha256').write_text(NODE_SHA256 + '\n')
        staged.rename(target)
    return target


def build_release(prefix, baseline):
    sources = {name: SOURCE / 'runtime' / name for name in FILES}
    dependencies = SOURCE / 'runtime'
    if baseline:
        dependencies /= 'baseline'
    sources.update({name: dependencies / name for name in ('package.json', 'package-lock.json')})
    sources['SKILL.md'] = SOURCE / '.agents/skills/pandora-browser/SKILL.md'
    hashes = {name: sha256(source) for name, source in sources.items()}
    identity = {'schema': 'pandora-browser/release-v1', 'source': hashes, 'nodeVersion': NODE_VERSION,
                'nodeArchiveSha256': NODE_SHA256}
    release_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    releases = private_directory(prefix / 'releases')
    release = releases / release_id
    if release.exists():
        manifest = checked_json(release / 'release.json', {})
        chromium = release / manifest.get('chromiumExecutable', 'missing')
        if (release.is_symlink() or manifest.get('release') != release_id or manifest.get('source') != hashes
                or any(sha256(release / name) != digest for name, digest in hashes.items())
                or not chromium.is_file() or manifest.get('chromiumSha256') != sha256(chromium)):
            raise RuntimeError(f'Installed release does not match its manifest: {release}')
        return release_id
    if shutil.disk_usage(releases).free < 2 * 1024**3:
        raise RuntimeError('At least 2 GiB free is required to stage the pinned browser release.')
    node = runtime_node(prefix)
    with tempfile.TemporaryDirectory(dir=releases, prefix='.stage-') as temporary:
        stage = Path(temporary) / 'release'
        stage.mkdir()
        for name, source in sources.items():
            shutil.copyfile(source, stage / name)
        (stage / 'browser.py').chmod(0o755)
        (stage / 'bin').mkdir()
        for name in ('playwright-cli', 'playwright-mcp'):
            (stage / 'bin' / name).symlink_to('../browser.py')
        (stage / 'node').symlink_to(node)
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith(('PLAYWRIGHT_', 'NPM_CONFIG_')) and key not in {'NODE_OPTIONS', 'NODE_PATH'}}
        env.update(PLAYWRIGHT_BROWSERS_PATH=str(stage / 'browsers'), CI='1')
        exe = str(node / 'bin/node')
        subprocess.run([exe, str(node / 'lib/node_modules/npm/bin/npm-cli.js'), 'ci', '--ignore-scripts',
                        '--no-fund', '--no-audit', '--registry=https://registry.npmjs.org',
                        '--userconfig=' + str(Path(temporary) / 'user.npmrc'),
                        '--globalconfig=' + str(Path(temporary) / 'global.npmrc'),
                        '--cache', str(Path(temporary) / 'npm')],
                       cwd=stage, env=env, check=True, timeout=180)
        subprocess.run([exe, str(stage / 'node_modules/playwright/cli.js'), 'install', 'chromium'],
                       cwd=stage, env=env, check=True, timeout=420)
        package = json.loads((stage / 'node_modules/playwright-core/browsers.json').read_text())
        browser = next(item for item in package['browsers'] if item['name'] == 'chromium')
        directory = stage / 'browsers' / ('chromium-' + browser['revision'])
        executable = next((entry for entry in (directory / 'chrome-linux64/chrome', directory / 'chrome-linux/chrome')
                           if entry.is_file() and os.access(entry, os.X_OK)), None)
        if executable is None:
            raise RuntimeError('Playwright installation did not provide the pinned Chromium executable')
        manifest = {**identity, 'release': release_id, 'chromiumRevision': browser['revision'],
                    'chromiumVersion': browser.get('browserVersion'),
                    'chromiumExecutable': str(executable.relative_to(stage)), 'chromiumSha256': sha256(executable)}
        json_write(stage / 'release.json', manifest)
        stage.rename(release)
    return release_id


def launcher_content(prefix):
    return f'''#!/usr/bin/python3
# Managed by the Pandora Browser installer.
import json
import os
from pathlib import Path
import re
import sys

prefix = Path({str(prefix)!r})
try:
    with (prefix / "activation.json").open() as manifest:
        release = json.load(manifest)["current"]
    if not re.fullmatch(r"[a-f0-9]{{64}}", release):
        raise ValueError("invalid release identity")
    program = str(prefix / "releases" / release / "browser.py")
    os.execv(sys.executable, [sys.executable, "-B", program, *sys.argv[1:]])
except (OSError, ValueError, KeyError) as error:
    sys.exit(f"Pandora Browser installation unavailable: {{error}}")
'''.encode()


def systemd_unit(launcher, template):
    if '\n' in str(launcher) or '\r' in str(launcher):
        raise RuntimeError('The launcher path cannot contain a newline')
    escaped = str(launcher).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$')
    return template.read_text().replace('@LAUNCHER@', '"' + escaped + '"').encode()


def installed_release(prefix, identifier):
    if not isinstance(identifier, str) or not re.fullmatch('[a-f0-9]{64}', identifier):
        raise RuntimeError('Invalid installed release ID.')
    release = prefix / 'releases' / identifier
    if checked_json(release / 'release.json', {}).get('release') != identifier:
        raise RuntimeError(f'Installed release manifest is missing or invalid: {identifier}')
    return release


@contextlib.contextmanager
def exclusive_slots(state):
    with contextlib.ExitStack() as stack:
        for number in range(2):
            path = state / 'slots' / str(number)
            if not path.exists():
                continue
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            stack.callback(os.close, descriptor)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError('Close this installation’s active browsers before uninstalling.') from error
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--baseline', action='store_true', help='Install the historical Playwright pins for comparison')
    mode.add_argument('--rollback', action='store_true', help='Switch future launches to the previous release')
    mode.add_argument('--uninstall', action='store_true', help='Deactivate and remove managed entry points')
    parser.add_argument('--skip-demo', action='store_true', help='Leave the fixture project configuration untouched')
    args = parser.parse_args()
    if os.getuid() == 0 or sys.platform != 'linux' or platform.machine() != 'x86_64' or sys.version_info < (3, 12):
        raise RuntimeError('Use an ordinary Linux x86-64 account with Python 3.12 or later.')
    os.umask(0o077)
    home = Path.home()
    prefix = private_directory(Path(os.environ.get('XDG_DATA_HOME', home / '.local/share')) / 'pandora-browser')
    state = Path(os.environ.get('XDG_STATE_HOME', home / '.local/state')) / 'pandora-browser'
    launcher = home / '.local/bin/pandora-browser'
    unit = Path(os.environ.get('XDG_CONFIG_HOME', home / '.config')) / 'systemd/user' / UNIT_NAME
    location = prefix / 'location.json'
    activation = prefix / 'activation.json'
    location_data = {'state': str(state), 'launcher': str(launcher)}
    if not all(path.is_absolute() for path in (prefix, state, launcher, unit)):
        raise RuntimeError('XDG installation paths must be absolute.')
    demo_config = None
    with os.fdopen(os.open(prefix / '.install.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved_location = checked_json(location, None)
        if saved_location not in (None, location_data):
            raise RuntimeError('The installation uses a different state path. Reuse its original XDG configuration.')
        installed = checked_json(activation, {})
        launch_data = launcher_content(prefix)
        unit_data = systemd_unit(launcher, SOURCE / 'runtime' / UNIT_NAME)
        match(launcher, launch_data)
        possible_unit_contents = [unit_data]
        for identifier in ('current', 'previous'):
            if installed.get(identifier):
                active = installed_release(prefix, installed[identifier])
                possible_unit_contents.append(systemd_unit(launcher, active / UNIT_NAME))
        if unit.is_symlink() or unit.exists() and (not unit.is_file() or unit.read_bytes() not in possible_unit_contents):
            raise RuntimeError(f'Existing user unit differs from Pandora Browser managed content: {unit}')
        if args.uninstall:
            with exclusive_slots(state):
                launcher.unlink(missing_ok=True)
                unit.unlink(missing_ok=True)
                activation.unlink(missing_ok=True)
            print(f'Deactivated. Private state and cached releases remain in {state} and {prefix}.')
            return
        if args.rollback:
            previous = installed.get('previous')
            if not previous:
                raise RuntimeError('No previous installed release is available.')
            previous_release = installed_release(prefix, previous)
            previous_unit = systemd_unit(launcher, previous_release / UNIT_NAME)
            if not unit.exists() or unit.read_bytes() != previous_unit:
                write(unit, previous_unit, 0o644)
            json_write(activation, {'current': previous, 'previous': installed['current']})
            print(f'Active release {previous}. Existing processes retain their release.')
            return
        private_directory(state)
        slots = private_directory(state / 'slots')
        for number in range(2):
            os.close(os.open(slots / str(number), os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600))
        release = build_release(prefix, args.baseline)
        if not args.skip_demo and (SOURCE / 'examples/fixture').is_dir():
            current_id = installed.get('current')
            previous_id = installed.get('previous') if current_id == release else current_id
            previous_skill = (installed_release(prefix, previous_id) / 'SKILL.md').read_bytes() if previous_id else None
            demo_config = configure(SOURCE / 'examples/fixture', launcher,
                                    prefix / 'releases' / release / 'SKILL.md', previous_skill=previous_skill)
        if saved_location is None:
            json_write(location, location_data)
        if not launcher.exists():
            write(launcher, launch_data, 0o755)
        if not unit.exists() or unit.read_bytes() != unit_data:
            write(unit, unit_data, 0o644)
        if installed.get('current') != release:
            json_write(activation, {'current': release, 'previous': installed.get('current')})
    print(f'Installed {release}\nLauncher: {launcher}')
    if demo_config:
        print('Demo config: ' + str(demo_config))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Pandora Browser: {error}')
