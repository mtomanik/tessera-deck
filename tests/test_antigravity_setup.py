"""Connecting Antigravity: Tessera's hooks in ~/.gemini/config/hooks.json are added and removed safely."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
import adapters
import antigravity_setup
import setup_tool

PYTHON, DECKCTL = Path('C:/py/python.exe'), Path('C:/tessera/host/deckctl.py')
OTHER_DEF = {'PostToolUse': [{'matcher': 'run_command', 'hooks': [{'type': 'command', 'command': 'prettier --check'}]}]}


class AntigravitySetupTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name)
        (self.home / '.gemini' / 'config').mkdir(parents=True)
        self.file = self.home / '.gemini' / 'config' / 'hooks.json'

    def write(self, document):
        self.file.write_text(json.dumps(document), encoding='utf-8')

    def update(self, events, allow):
        return antigravity_setup.update(events, allow, PYTHON, DECKCTL, self.home)

    def test_both_parts_are_installed_and_other_hooks_stay(self):
        self.write({'my-linter': OTHER_DEF})
        self.assertEqual(self.update(True, True), {'events': True, 'permission': True})
        document = json.loads(self.file.read_text(encoding='utf-8'))
        self.assertEqual(document['my-linter'], OTHER_DEF)
        self.assertEqual(set(document[antigravity_setup.EVENTS_KEY]), set(adapters.ANTIGRAVITY_EVENTS))
        perm = document[antigravity_setup.PERMISSION_KEY]['PreToolUse'][0]
        self.assertEqual(perm['matcher'], 'run_command')
        self.assertTrue(perm['hooks'][0]['command'].endswith('deckctl.py" permission antigravity'))
        self.assertGreater(perm['hooks'][0]['timeout'], 25)

    def test_running_twice_is_idempotent_and_removing_restores_original(self):
        original = {'my-linter': OTHER_DEF}
        self.write(original)
        self.update(True, True)
        once = self.file.read_text(encoding='utf-8')
        self.update(True, True)
        self.assertEqual(self.file.read_text(encoding='utf-8'), once)
        self.assertEqual(self.update(False, False), {'events': False, 'permission': False})
        self.assertEqual(json.loads(self.file.read_text(encoding='utf-8')), original)

    def test_the_parts_are_independent(self):
        self.assertEqual(self.update(False, True), {'events': False, 'permission': True})
        self.assertEqual(self.update(True, False), {'events': True, 'permission': False})
        self.assertEqual(antigravity_setup.state(self.home), {'events': True, 'permission': False})

    def test_backup_is_kept_and_broken_json_is_untouched(self):
        self.write({})
        self.update(True, False)
        self.assertTrue(list((self.home / '.gemini' / 'config').glob('hooks.tessera-backup-*.json')))
        self.file.write_text('{broken', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.update(True, True)
        self.assertEqual(self.file.read_text(encoding='utf-8'), '{broken')

    def test_moved_copy_detection_and_uninstall_helper(self):
        old, new = Path('D:/old/host/deckctl.py'), Path('D:/new/host/deckctl.py')
        antigravity_setup.update(True, True, Path('D:/old/python.exe'), old, self.home)
        self.assertEqual(antigravity_setup.state(self.home, new), {'events': False, 'permission': False})
        self.assertEqual(antigravity_setup.state(self.home, old), {'events': True, 'permission': True})
        antigravity_setup.update(True, True, Path('D:/new/python.exe'), new, self.home)
        self.assertEqual(antigravity_setup.state(self.home, new), {'events': True, 'permission': True})

        with patch.object(setup_tool, 'ROOT', Path('D:/new')):
            said = []
            self.assertTrue(setup_tool.forget_antigravity_hooks(self.home, said.append))
            self.assertEqual(antigravity_setup.state(self.home), {'events': False, 'permission': False})
            self.assertIn('Antigravity', said[0])

    def test_editor_antigravity_hooks_command_reads_state(self):
        import tessera_app
        antigravity_setup.update(True, True, Path('D:/old/python.exe'), Path('D:/old/host/deckctl.py'), self.home)
        editor = tessera_app.Editor.__new__(tessera_app.Editor)
        with patch.object(Path, 'home', return_value=self.home):
            self.assertEqual(tessera_app.Editor.antigravity_hooks(editor, {}), {'events': False, 'permission': False})


if __name__ == '__main__':
    unittest.main()
