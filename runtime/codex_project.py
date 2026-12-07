"""Register Pandora Browser in an explicitly selected Codex project."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import tempfile
import tomllib


def write(path, content, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            if mode is not None:
                os.fchmod(output.fileno(), mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def local_path(project, relative):
    path = project
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise RuntimeError(f'Refusing to follow a project configuration symlink: {path}')
    return path


def configure(project, launcher, skill, *, previous_skill=None):
    project = project.resolve(strict=True)
    if not project.is_dir():
        raise RuntimeError(f'Expected a project directory: {project}')
    cfg = local_path(project, '.codex/config.toml')
    target = local_path(project, '.agents/skills/pandora-browser/SKILL.md')
    current = cfg.read_bytes() if cfg.exists() else b''
    existing = tomllib.loads(current.decode()).get('mcp_servers', {})
    def quote(value):
        return json.dumps(str(value), ensure_ascii=False)
    definitions = {
        'pandora-browser': {'args': ['mcp'], 'enabled': True},
        'pandora-browser-persistent': {'args': ['session', 'mcp'], 'enabled': False},
    }
    addition = []
    for name, definition in definitions.items():
        expected = {'command': str(launcher), 'cwd': str(project), **definition}
        if name in existing:
            if existing[name] != expected:
                raise RuntimeError(f'Conflicting MCP entry {name} in {cfg}. Existing configuration was preserved.')
            continue
        addition.append('\n'.join([
            f'[mcp_servers.{name}]', f'command = {quote(launcher)}', f'cwd = {quote(project)}',
            f'args = {json.dumps(definition["args"])}', f'enabled = {str(definition["enabled"]).lower()}',
        ]))
    skill_content = skill.read_bytes()
    prior_content = target.read_bytes() if target.exists() else None
    if prior_content not in (None, skill_content, previous_skill):
        raise RuntimeError(f'Conflicting skill at {target}. Existing content was preserved.')
    if addition:
        updated = current + (b'\n\n' if current else b'') + ('\n\n'.join(addition) + '\n').encode()
        tomllib.loads(updated.decode())
        if (cfg.read_bytes() if cfg.exists() else b'') != current:
            raise RuntimeError(f'Project configuration changed while being read: {cfg}')
        mode = cfg.stat().st_mode & 0o777 if cfg.exists() else 0o600
        write(cfg, updated, mode)
    if prior_content != skill_content:
        if (target.read_bytes() if target.exists() else None) != prior_content:
            raise RuntimeError(f'Project skill changed while being read: {target}')
        write(target, skill_content, 0o644)
    return cfg


def main(argv):
    from browser import RELEASE, SETTINGS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['init'])
    parser.add_argument('--project', type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    launcher = SETTINGS.get('launcher')
    if not launcher:
        raise RuntimeError('Run ./install.sh before registering a project.')
    prefix = RELEASE.parent.parent
    with os.fdopen(os.open(prefix / '.install.lock', os.O_RDWR | os.O_NOFOLLOW), 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        activation = json.loads((prefix / 'activation.json').read_text())
        previous = activation.get('previous')
        path = RELEASE.parent / (previous or '') / 'SKILL.md'
        previous_skill = path.read_bytes() if previous and path.is_file() else None
        print(configure(args.project, Path(launcher), RELEASE / 'SKILL.md', previous_skill=previous_skill))
    return 0
