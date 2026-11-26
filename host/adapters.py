"""Adapters turn what AI coding tools can report into panel variables.

An adapter is a function from an event (the JSON the tool hands to its hook) to `{variable: value}`. The
`deckctl adapter NAME` command feeds it and sends the result to the running host, so labels, key colors
(`status`) and toggle states can follow the tool. Only fields the tools document are used; nothing is guessed.

  claude   Claude Code hooks (JSON on stdin): UserPromptSubmit, PreToolUse, PostToolUse, Notification, Stop,
           SubagentStop, SessionStart, SessionEnd.
  codex    Codex `notify` program (JSON as the last argument): agent-turn-complete. Codex reports nothing while it
           works, so "working" for Codex still comes from the process detection ($(agent:codex)).
  generic  any tool: `deckctl adapter generic NAME STATE [MESSAGE]`.
"""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePath
from typing import Callable

MAX_INPUT = 1024 * 1024
NAME = re.compile(r'[A-Za-z0-9_-]{1,32}')
CLAUDE_EVENTS = ('SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Notification', 'Stop',
                 'SubagentStop', 'SessionEnd')
ANTIGRAVITY_EVENTS = ('SessionStart', 'PreInvocation', 'PostInvocation', 'PreToolUse', 'PostToolUse', 'Stop')


def short(value, limit: int = 60) -> str:
    text = ' '.join(str(value or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _project(cwd) -> str:
    return short(PurePath(str(cwd or '').replace('\\', '/')).name, 40)


def claude(event: dict) -> dict[str, str]:
    """State (working / waiting / idle / ended), the tool in use, the project folder and the last notice."""
    name = event.get('hook_event_name')
    updates: dict[str, str] = {}
    project = _project(event.get('cwd'))
    if project:
        updates['claude.project'] = project
    if name in ('UserPromptSubmit', 'PostToolUse'):
        updates['claude'] = 'working'
    elif name == 'PreToolUse':
        updates.update({'claude': 'working', 'claude.tool': short(event.get('tool_name'), 30)})
    elif name == 'Notification':
        updates.update({'claude': 'waiting', 'claude.message': short(event.get('message'))})
    elif name in ('Stop', 'SubagentStop', 'SessionStart'):
        updates.update({'claude': 'idle', 'claude.tool': '', 'claude.message': ''})
    elif name == 'SessionEnd':
        updates.update({'claude': 'ended', 'claude.tool': '', 'claude.message': ''})
    else:
        return {}
    return updates


def codex(event: dict) -> dict[str, str]:
    """A finished turn: state idle, the project folder and the start of the last answer."""
    if event.get('type') != 'agent-turn-complete':
        return {}
    updates = {'codex': 'idle', 'codex.message': short(event.get('last-assistant-message'))}
    project = _project(event.get('cwd'))
    if project:
        updates['codex.project'] = project
    return updates


def generic(name: str, state: str, message: str = '') -> dict[str, str]:
    if not NAME.fullmatch(name or ''):
        raise ValueError('The tool name must be 1-32 letters, digits, dashes or underscores')
    return {name: short(state, 30), f'{name}.message': short(message)}


def _antigravity_project(event: dict) -> str:
    workspaces = event.get('workspacePaths')
    if isinstance(workspaces, list):
        for item in workspaces:
            if isinstance(item, str) and item.strip():
                return _project(item)
    return _project(event.get('cwd'))


def _antigravity_event_name(event: dict, hook_event: str) -> str:
    if hook_event in ANTIGRAVITY_EVENTS:
        return hook_event
    explicit = event.get('hook_event_name')
    if explicit in ANTIGRAVITY_EVENTS:
        return explicit
    if isinstance(event.get('toolCall'), dict):
        return 'PostToolUse' if 'error' in event else 'PreToolUse'
    if 'fullyIdle' in event or 'terminationReason' in event:
        return 'Stop'
    if 'invocationNum' in event:
        return 'PreInvocation'
    return ''


def antigravity(event: dict, hook_event: str = '') -> dict[str, str]:
    """State (working / waiting / idle), the tool in use and the workspace name from an Antigravity hook event."""
    if not isinstance(event, dict):
        return {}
    name = _antigravity_event_name(event, hook_event)
    if not name:
        return {}
    updates: dict[str, str] = {}
    project = _antigravity_project(event)
    if project:
        updates['antigravity.project'] = project
    if name == 'SessionStart':
        updates.update({'antigravity': 'idle', 'antigravity.tool': '', 'antigravity.message': ''})
    elif name in ('PreInvocation', 'PostInvocation'):
        updates['antigravity'] = 'working'
    elif name == 'PreToolUse':
        call = event.get('toolCall')
        tool_name = call.get('name') if isinstance(call, dict) else ''
        args = call.get('args') if isinstance(call, dict) and isinstance(call.get('args'), dict) else {}
        if tool_name == 'ask_question':
            questions = args.get('questions')
            first = questions[0].get('question') if isinstance(questions, list) and questions and isinstance(questions[0], dict) else ''
            updates.update({'antigravity': 'waiting', 'antigravity.tool': 'ask_question',
                            'antigravity.message': short(first or 'Waiting for your answer')})
        else:
            updates.update({'antigravity': 'working', 'antigravity.tool': short(tool_name, 30)})
    elif name == 'PostToolUse':
        updates['antigravity'] = 'working'
        updates['antigravity.message'] = short(event.get('error')) if event.get('error') else ''
    elif name == 'Stop':
        if event.get('fullyIdle') is False:
            updates['antigravity'] = 'working'
        else:
            updates.update({'antigravity': 'idle', 'antigravity.tool': '',
                            'antigravity.message': short(event.get('error')) if event.get('error') else ''})
    return updates


def antigravity_hook_reply(hook_event: str) -> dict:
    """Antigravity PreToolUse requires a JSON decision on stdout; other events accept {}."""
    return {'decision': 'allow'} if hook_event == 'PreToolUse' else {}


ADAPTERS: dict[str, Callable[[dict], dict[str, str]]] = {'claude': claude, 'codex': codex, 'antigravity': antigravity}


def parse_event(text: str) -> dict:
    """The JSON object a tool sent; anything unreadable counts as no event (hooks must never break the tool)."""
    if not text or len(text) > MAX_INPUT:
        return {}
    try:
        event = json.loads(text)
    except ValueError:
        return {}
    return event if isinstance(event, dict) else {}


def claude_hooks(command: str) -> dict:
    """The `hooks` block to merge into ~/.claude/settings.json; every event runs `command`."""
    entry = {'hooks': [{'type': 'command', 'command': command}]}
    return {'hooks': {event: [dict(entry, matcher='*') if event in ('PreToolUse', 'PostToolUse') else dict(entry)]
                      for event in CLAUDE_EVENTS}}


def deckctl_command(python: Path, deckctl: Path) -> str:
    return f'"{python}" "{deckctl}" adapter claude'


def deckctl_antigravity_command(python: Path, deckctl: Path) -> str:
    return f'"{python}" "{deckctl}" adapter antigravity'


def antigravity_hooks(command_prefix: str) -> dict:
    """The `tessera-events` definition to merge into ~/.gemini/config/hooks.json."""
    definition = {}
    for event in ANTIGRAVITY_EVENTS:
        handler = {'type': 'command', 'command': f'{command_prefix} {event}'}
        if event in ('PreToolUse', 'PostToolUse'):
            definition[event] = [{'matcher': '*', 'hooks': [handler]}]
        else:
            definition[event] = [{'hooks': [handler]}]
    return definition
