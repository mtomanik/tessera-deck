"""Connect Antigravity to the panel: install or remove Tessera's hooks in ~/.gemini/config/hooks.json.

Two independent parts, both explicit and reversible:
  events      state hooks (working, waiting for you, idle) that feed the agents screen
  permission  PreToolUse hook for run_command that lets Allow and Deny on the panel answer prompts

Only entries whose command runs deckctl.py are ever added or removed. Everything else in the file is left as it is,
a backup is written before every change, and a file Tessera cannot read as JSON is never touched.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import time
from pathlib import Path

import adapters
import permission

MARKER = 'deckctl.py'
EVENTS = adapters.ANTIGRAVITY_EVENTS
EVENTS_KEY = 'tessera-events'
PERMISSION_KEY = 'tessera-permission'
PERMISSION_MATCHER = 'run_command'


def settings_path(home: Path | None = None) -> Path:
    return Path(home or Path.home()) / '.gemini' / 'config' / 'hooks.json'


def _runs(hook, deckctl: Path | None = None) -> bool:
    """A Tessera hook; with `deckctl`, only one that runs that copy's deckctl.py (the path is quoted in the command)."""
    command = str(hook.get('command', '')) if isinstance(hook, dict) else ''
    return MARKER in command and (deckctl is None or f'"{deckctl}"' in command)


def _ours(entry, deckctl: Path | None = None) -> bool:
    return isinstance(entry, dict) and any(_runs(hook, deckctl) for hook in entry.get('hooks', []))


def _has_our_event(definition, event: str, deckctl: Path | None = None) -> bool:
    if not isinstance(definition, dict):
        return False
    return any(_ours(entry, deckctl) for entry in definition.get(event, []))


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('Antigravity hooks.json cannot be read as JSON; nothing was changed.') from exc
    if not isinstance(document, dict):
        raise ValueError('Antigravity hooks.json has an unexpected shape; nothing was changed.')
    return document


def state(home: Path | None = None, deckctl: Path | None = None) -> dict:
    """{'events': bool, 'permission': bool}: which parts are installed right now."""
    document = _read(settings_path(home))
    events_on = any(all(_has_our_event(definition, event, deckctl) for event in EVENTS)
                    for key, definition in document.items()
                    if key != PERMISSION_KEY and isinstance(definition, dict))
    perm_def = document.get(PERMISSION_KEY)
    perm_on = _has_our_event(perm_def, 'PreToolUse', deckctl)
    return {'events': events_on, 'permission': perm_on}


def _strip_ours_from_definition(definition: dict, deckctl: Path | None = None) -> dict:
    cleaned = {}
    for key, value in definition.items():
        if key not in EVENTS or not isinstance(value, list):
            cleaned[key] = value
            continue
        kept_entries = []
        for entry in value:
            if _ours(entry, deckctl):
                rem_hooks = [hook for hook in entry.get('hooks', []) if not _runs(hook, deckctl)]
                if rem_hooks:
                    kept_entries.append(dict(entry, hooks=rem_hooks))
            else:
                kept_entries.append(entry)
        if kept_entries:
            cleaned[key] = kept_entries
    return cleaned


def update(events: bool, allow: bool, python: Path, deckctl: Path, home: Path | None = None,
           only_this: bool = False) -> dict:
    """Make ~/.gemini/config/hooks.json match the wish; returns the new state. Keeps a backup of the old file."""
    if type(events) is not bool or type(allow) is not bool:
        raise ValueError('Choose on or off for each part.')
    path = settings_path(home)
    original = _read(path)
    document = copy.deepcopy(original)
    scope = deckctl if only_this else None

    for key in list(document):
        definition = document[key]
        if not isinstance(definition, dict):
            continue
        cleaned = _strip_ours_from_definition(definition, scope)
        if not cleaned or (set(cleaned) <= {'enabled'} and key in (EVENTS_KEY, PERMISSION_KEY)):
            document.pop(key, None)
        else:
            document[key] = cleaned

    if events:
        prefix = adapters.deckctl_antigravity_command(python, deckctl)
        document[EVENTS_KEY] = adapters.antigravity_hooks(prefix)

    if allow:
        perm_cmd = adapters.deckctl_command(python, deckctl).removesuffix('adapter claude') + 'permission antigravity'
        document[PERMISSION_KEY] = {
            'PreToolUse': [{
                'matcher': PERMISSION_MATCHER,
                'hooks': [{'type': 'command', 'command': perm_cmd, 'timeout': permission.WAIT_SECONDS + 5}],
            }],
        }

    if document != original:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            stamp, data = time.strftime('%Y%m%d-%H%M%S'), path.read_bytes()
            for number in range(1, 1000):
                suffix = '' if number == 1 else f'-{number}'
                kept = path.with_name(f'hooks.tessera-backup-{stamp}{suffix}.json')
                try:
                    with open(kept, 'xb') as backup:
                        backup.write(data)
                    shutil.copymode(path, kept)
                    break
                except FileExistsError:
                    continue
            else:
                raise OSError('No free name for a backup of the Antigravity hooks')
        temporary = path.with_suffix('.tmp')
        temporary.write_text('', encoding='utf-8')
        if path.exists():
            shutil.copymode(path, temporary)
        temporary.write_text(json.dumps(document, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.replace(temporary, path)
    return state(home)
