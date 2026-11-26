"""Tests for plugins/antigravity manifest discovery, session scanning and commands."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
sys.path.insert(0, str(ROOT / 'plugins' / 'antigravity'))
import main as agy_plugin  # noqa: E402
import plugins  # noqa: E402


class AntigravityPluginTests(unittest.TestCase):
    def test_manifest_is_valid(self):
        manifest = plugins.load_manifest(ROOT / 'plugins' / 'antigravity')
        self.assertEqual(manifest.id, 'antigravity')
        self.assertEqual(manifest.permissions, frozenset({'vars', 'events', 'notify', 'feedback'}))

    def test_scan_sessions_finds_newest_surface_and_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            ide_log = home / '.gemini' / 'antigravity-ide' / 'brain' / 'c1' / '.system_generated' / 'logs'
            app_log = home / '.gemini' / 'antigravity' / 'brain' / 'c2' / '.system_generated' / 'logs'
            ide_log.mkdir(parents=True)
            app_log.mkdir(parents=True)
            t_ide = ide_log / 'transcript.jsonl'
            t_app = app_log / 'transcript.jsonl'
            t_app.write_text('{"workspacePaths":["E:/VSCODE/Old"]}\n', encoding='utf-8')
            t_ide.write_text('{"workspacePaths":["E:/VSCODE/Tessera-deck"]}\n', encoding='utf-8')
            now = 1_700_000_000.0
            os.utime(t_app, (now - 120, now - 120))
            os.utime(t_ide, (now - 3, now - 3))
            summary = agy_plugin.scan_sessions(agy_plugin.brain_roots(home), now=now)
            self.assertEqual(summary, {
                'status': 'working',
                'surface': 'IDE',
                'project': 'Tessera-deck',
                'conversations': '2',
            })

    def test_handle_command_status_notify_and_missing_exe(self):
        calls = []
        with patch.object(agy_plugin, 'call', side_effect=lambda api, tok, m, p, d=None: calls.append((m, p, d)) or {}):
            agy_plugin.handle_command(
                'http://127.0.0.1:1', 'tok', 'antigravity', {},
                {'type': 'command', 'command': 'status-notify', 'button': 4},
                {'status': 'working', 'surface': 'IDE', 'project': 'Tessera-deck'},
            )
            self.assertEqual(calls[0], ('POST', '/v1/notify', {
                'text': 'Antigravity IDE: working (Tessera-deck)', 'level': 'info', 'seconds': 6,
            }))
            self.assertEqual(calls[1], ('POST', '/v1/feedback', {'button': 4, 'ok': True}))

            calls.clear()
            with patch.object(agy_plugin, 'resolve_executable', return_value=None):
                agy_plugin.handle_command(
                    'http://127.0.0.1:1', 'tok', 'antigravity', {},
                    {'type': 'command', 'command': 'open-ide', 'button': 2},
                    {},
                )
            self.assertEqual(calls[0], ('POST', '/v1/feedback', {'button': 2, 'ok': False}))
            self.assertEqual(calls[1][1], '/v1/notify')


if __name__ == '__main__':
    unittest.main()
