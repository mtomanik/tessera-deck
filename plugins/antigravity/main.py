"""Tessera plugin for Google Antigravity (App, IDE and agy CLI).

Publishes live $(var:antigravity.status), $(var:antigravity.surface), $(var:antigravity.project) and
$(var:antigravity.conversations) variables from local ~/.gemini brain transcripts, and handles plugin
commands: open-ide, open-app, status-notify and run-prompt. Only the Python standard library is used.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

WORKING_SECONDS = 15
RECENT_SECONDS = 3600
MAX_FAILURES = 5
TAIL_BYTES = 16384
HEAD_BYTES = 4096
WORKSPACE = re.compile(rb'"workspacePaths"\s*:\s*\[\s*"((?:[^"\\]|\\.)*)"')
CWD = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')

SURFACES = (
    ('IDE', 'antigravity-ide'),
    ('App', 'antigravity'),
    ('CLI', 'antigravity-cli'),
)


def call(api: str, token: str, method: str, path: str, data: dict | None = None, timeout: float = 35):
    body = None if data is None else json.dumps(data).encode('utf-8')
    request = urllib.request.Request(
        api + path,
        data=body,
        method=method,
        headers={'X-Deck-Token': token, 'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.loads(reply.read())


def newest_event(api: str, token: str) -> int:
    reply = call(api, token, 'GET', '/v1/events')
    while len(reply['events']) >= 100:
        reply = call(api, token, 'GET', f"/v1/events?since={reply['last']}")
    return reply['last']


def brain_roots(home: Path | None = None) -> list[tuple[str, Path]]:
    base = Path(home) if home is not None else Path.home()
    return [(label, base / '.gemini' / folder / 'brain') for label, folder in SURFACES]


def _read_slice(path: Path, tail: bool, size: int) -> bytes:
    try:
        with open(path, 'rb') as stream:
            if tail:
                stream.seek(0, 2)
                stream.seek(max(0, stream.tell() - size))
            return stream.read(size)
    except OSError:
        return b''


def _project_from_bytes(data: bytes) -> str:
    found = WORKSPACE.findall(data) or CWD.findall(data)
    if not found:
        return ''
    raw = found[-1].decode('utf-8', 'replace').replace('\\\\', '\\').replace('\\/', '/')
    parts = [part for part in re.split(r'[\\/]', raw.rstrip('\\/')) if part]
    return (parts[-1] if parts else '')[:40]


def scan_sessions(roots: list[tuple[str, Path]] | None = None, now: float | None = None) -> dict:
    """Summarize Antigravity sessions across App, IDE and CLI brain folders."""
    now = time.time() if now is None else now
    roots = brain_roots() if roots is None else roots
    conversations = 0
    best_mtime = 0.0
    best_surface = ''
    best_path: Path | None = None
    for surface, root in roots:
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            transcript = Path(entry.path) / '.system_generated' / 'logs' / 'transcript.jsonl'
            try:
                mtime = os.stat(transcript).st_mtime
            except OSError:
                continue
            conversations += 1
            if mtime > best_mtime:
                best_mtime = mtime
                best_surface = surface
                best_path = transcript
    if best_path is None:
        return {'status': 'idle', 'surface': '', 'project': '', 'conversations': '0'}
    age = max(0.0, now - best_mtime)
    status = 'working' if age <= WORKING_SECONDS else 'idle'
    project = _project_from_bytes(_read_slice(best_path, True, TAIL_BYTES)) or _project_from_bytes(
        _read_slice(best_path, False, HEAD_BYTES)
    )
    if age > RECENT_SECONDS and not project:
        project = ''
    return {
        'status': status,
        'surface': best_surface,
        'project': project,
        'conversations': str(conversations),
    }


def resolve_executable(custom: str, windows_candidates: tuple[str, ...], unix_names: tuple[str, ...]) -> str | None:
    cleaned = str(custom or '').strip().strip('"')
    if cleaned:
        expanded = os.path.expandvars(os.path.expanduser(cleaned))
        if Path(expanded).is_file():
            return expanded
        found = shutil.which(expanded)
        if found:
            return found
    if os.name == 'nt':
        local_app = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
        for rel in windows_candidates:
            candidate = Path(local_app) / rel
            if candidate.is_file():
                return str(candidate)
    for name in unix_names:
        found = shutil.which(name)
        if found:
            return found
    return None


def _launch_detached(cmd: list[str]) -> None:
    flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags if os.name == 'nt' else 0,
        start_new_session=os.name != 'nt',
    )


def _run_agy_prompt(api: str, token: str, agy_cmd: str, prompt: str, cwd: str, button: int | None) -> None:
    exe = shutil.which(agy_cmd) or agy_cmd
    try:
        completed = subprocess.run(
            [exe, '-p', prompt],
            cwd=cwd or None,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=120,
        )
        ok = completed.returncode == 0
        summary = (completed.stdout or completed.stderr or ('Done' if ok else 'Failed')).strip().splitlines()[0]
        if button:
            call(api, token, 'POST', '/v1/feedback', {'button': button, 'ok': ok})
        call(api, token, 'POST', '/v1/notify', {
            'text': f'Antigravity: {summary[:85]}',
            'level': 'ok' if ok else 'error',
            'seconds': 8,
        })
    except (OSError, subprocess.SubprocessError, urllib.error.URLError) as exc:
        try:
            if button:
                call(api, token, 'POST', '/v1/feedback', {'button': button, 'ok': False})
            call(api, token, 'POST', '/v1/notify', {
                'text': f'Antigravity CLI failed: {str(exc)[:70]}',
                'level': 'error',
                'seconds': 6,
            })
        except (urllib.error.URLError, OSError):
            pass


def handle_command(api: str, token: str, plugin_id: str, settings: dict, event: dict, latest: dict) -> None:
    command = str(event.get('command') or '')
    args = event.get('args') if isinstance(event.get('args'), dict) else {}
    button = event.get('button') if isinstance(event.get('button'), int) else None

    def feedback(ok: bool) -> None:
        if button:
            call(api, token, 'POST', '/v1/feedback', {'button': button, 'ok': ok})

    if command == 'open-ide':
        exe = resolve_executable(
            settings.get('ide_path', ''),
            ('Programs\\Antigravity IDE\\Antigravity IDE.exe',),
            ('antigravity-ide', 'antigravity'),
        )
        if not exe:
            feedback(False)
            call(api, token, 'POST', '/v1/notify', {'text': 'Antigravity IDE executable not found', 'level': 'error'})
            return
        _launch_detached([exe])
        feedback(True)
    elif command == 'open-app':
        exe = resolve_executable(
            settings.get('app_path', ''),
            ('Programs\\antigravity\\Antigravity.exe',),
            ('antigravity',),
        )
        if not exe:
            feedback(False)
            call(api, token, 'POST', '/v1/notify', {'text': 'Antigravity App executable not found', 'level': 'error'})
            return
        _launch_detached([exe])
        feedback(True)
    elif command == 'status-notify':
        surface = latest.get('surface') or 'Antigravity'
        proj = f" ({latest['project']})" if latest.get('project') else ''
        call(api, token, 'POST', '/v1/notify', {
            'text': f"Antigravity {surface}: {latest.get('status', 'idle')}{proj}"[:100],
            'level': 'info',
            'seconds': 6,
        })
        feedback(True)
    elif command == 'run-prompt':
        prompt = str(args.get('prompt') or '').strip()
        if not prompt:
            feedback(False)
            call(api, token, 'POST', '/v1/notify', {'text': 'run-prompt requires args.prompt', 'level': 'warn'})
            return
        agy_cmd = str(settings.get('agy_command') or 'agy').strip() or 'agy'
        cwd = str(args.get('cwd') or '').strip()
        threading.Thread(
            target=_run_agy_prompt,
            args=(api, token, agy_cmd, prompt, cwd, button),
            daemon=True,
        ).start()
    else:
        feedback(False)
        call(api, token, 'POST', '/v1/notify', {'text': f'Unknown {plugin_id} command: {command}'[:100], 'level': 'warn'})


def main() -> int:
    api = os.environ['TESSERA_API']
    token = os.environ['TESSERA_TOKEN']
    plugin_id = os.environ['TESSERA_PLUGIN']
    settings = json.loads(os.environ.get('TESSERA_SETTINGS') or '{}')
    interval = max(1.0, min(60.0, float(settings.get('poll_seconds', 3) or 3)))

    since = newest_event(api, token)
    next_poll, failures = 0.0, 0
    latest = {'status': 'idle', 'surface': '', 'project': '', 'conversations': '0'}
    last_sent: dict | None = None

    while failures < MAX_FAILURES:
        try:
            now = time.monotonic()
            if now >= next_poll:
                latest = scan_sessions()
                payload = {f'{plugin_id}.{key}': value for key, value in latest.items()}
                if payload != last_sent:
                    call(api, token, 'POST', '/v1/vars', {'set': payload})
                    last_sent = payload
                next_poll = now + interval
            reply = call(api, token, 'GET', f'/v1/events?since={since}&wait={min(interval, 20):g}')
            for event in reply['events']:
                if event.get('type') == 'command':
                    handle_command(api, token, plugin_id, settings, event, latest)
            since = reply['last']
            failures = 0
        except (urllib.error.URLError, OSError, ValueError):
            failures += 1
            time.sleep(2)
    return 1 if failures >= MAX_FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
