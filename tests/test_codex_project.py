import stat
import sys
from pathlib import Path
import tempfile
import tomllib
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from codex_project import configure


class CodexProjectTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.project = self.root / 'project with spaces'
        self.project.mkdir()
        self.config = self.project / '.codex/config.toml'
        self.config.parent.mkdir()
        self.skill = self.root / 'SKILL.md'
        self.skill.write_text('# Fixture skill\n')
        self.launcher = self.root / 'bin space/pandora-browser'

    def test_additive_and_idempotent(self):
        original = b'# owned by the project\n[mcp_servers.fixture]\ncommand = "fixture"\n'
        self.config.write_bytes(original)
        self.config.chmod(0o640)
        configure(self.project, self.launcher, self.skill)
        result = self.config.read_bytes()
        self.assertTrue(result.startswith(original))
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)
        servers = tomllib.loads(result.decode())['mcp_servers']
        self.assertEqual(servers['fixture'], {'command': 'fixture'})
        self.assertEqual(servers['pandora-browser']['command'], str(self.launcher))
        self.assertFalse(servers['pandora-browser-persistent']['enabled'])
        configure(self.project, self.launcher, self.skill)
        self.assertEqual(self.config.read_bytes(), result)

    def test_conflict_preserves_config_and_skill(self):
        original = b'[mcp_servers.pandora-browser]\ncommand = "someone-else"\n'
        self.config.write_bytes(original)
        with self.assertRaisesRegex(RuntimeError, 'Conflicting MCP entry'):
            configure(self.project, self.launcher, self.skill)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse((self.project / '.agents').exists())

    def test_updates_only_the_previous_installed_skill(self):
        configure(self.project, self.launcher, self.skill)
        previous = self.skill.read_bytes()
        self.skill.write_text('# Upgraded fixture skill\n')
        config = self.config.read_bytes()
        configure(self.project, self.launcher, self.skill, previous_skill=previous)
        destination = self.project / '.agents/skills/pandora-browser/SKILL.md'
        self.assertEqual(destination.read_bytes(), self.skill.read_bytes())
        self.assertEqual(self.config.read_bytes(), config)
        destination.write_text('# Operator-edited fixture skill\n')
        with self.assertRaisesRegex(RuntimeError, 'Conflicting skill'):
            configure(self.project, self.launcher, self.skill, previous_skill=previous)
        self.assertEqual(destination.read_text(), '# Operator-edited fixture skill\n')

    def test_reject_config_symlink(self):
        original = self.root / 'other.toml'
        original.write_text('# unrelated project\n')
        self.config.symlink_to(original)
        with self.assertRaisesRegex(RuntimeError, 'symlink'):
            configure(self.project, self.launcher, self.skill)
        self.assertEqual(original.read_text(), '# unrelated project\n')
