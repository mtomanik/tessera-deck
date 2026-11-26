"""Home Assistant on the panel: show the state of lights and sensors, switch them, dim/brighten and run scenes.

Settings (editor: More -> Plugins -> Home Assistant): the address, a long-lived access token and entities to show.

Show a state in a key name:  $(var:home-assistant.light.kitchen)  ->  on / off, or 21.5 for a sensor
Show brightness percentage:   $(var:home-assistant.light.kitchen.bri) -> 80%
Colour a key by state:        "status": {"var": "home-assistant.light.kitchen", "colors": {"on": "#FFB74D"}}
Commands:
  toggle:          {"entity": "light.kitchen"}  (or comma-separated / list of entities)
  turn-on:         {"entity": "light.kitchen", "data": {"brightness_pct": 80}}
  turn-off:        {"entity": "light.all_lights"}
  brightness-up:   {"entity": "light.kitchen", "step": 20}
  brightness-down: {"entity": "light.kitchen", "step": 20}
  set-brightness:  {"entity": "light.kitchen", "level": 35, "color_temp_kelvin": 2700}
  call:            {"service": "scene.turn_on", "entity": "scene.movie_night", "data": {}}

$(var:home-assistant.connected) is "yes" or a short reason. Only the Python standard library is used. The token is
left out when you export your keys.
"""
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get('TESSERA_API', '')
TOKEN = os.environ.get('TESSERA_TOKEN', '')
PLUGIN = os.environ.get('TESSERA_PLUGIN', 'home-assistant')
SETTINGS = json.loads(os.environ.get('TESSERA_SETTINGS') or '{}')
HOME = str(SETTINGS.get('url') or '').rstrip('/')
HOME_TOKEN = str(SETTINGS.get('token') or '')
ENTITIES = [item.strip() for item in str(SETTINGS.get('entities') or '').split(',') if item.strip()]
INTERVAL = max(2.0, float(SETTINGS.get('interval') or 10))
ENTITY = re.compile(r'[a-z_]+\.[a-z0-9_]+')  # also the shape of a service, domain.service
MAX_FAILURES = 5
MAX_VARS_PER_CALL = 20  # /v1/vars refuses more in one request


def tessera(method, path, data=None, timeout=35):
    body = None if data is None else json.dumps(data).encode()
    request = urllib.request.Request(API + path, data=body, method=method,
                                     headers={'X-Deck-Token': TOKEN, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.loads(reply.read())


def newest_event():
    """The id to read events after, so only keys pressed from now on count."""
    reply = tessera('GET', '/v1/events')
    while len(reply['events']) >= 100:
        reply = tessera('GET', f"/v1/events?since={reply['last']}")
    return reply['last']


def set_vars(values):
    """Post variables in batches of MAX_VARS_PER_CALL."""
    items = list(values.items())
    for start in range(0, len(items), MAX_VARS_PER_CALL):
        tessera('POST', '/v1/vars', {'set': dict(items[start:start + MAX_VARS_PER_CALL])})


def home(method, path, data=None):
    """A call to Home Assistant's REST API with the token from the settings."""
    body = None if data is None else json.dumps(data).encode()
    request = urllib.request.Request(HOME + path, data=body, method=method,
                                     headers={'Authorization': 'Bearer ' + HOME_TOKEN, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=8) as reply:
        return json.loads(reply.read() or b'null')


def _entities(value):
    """Parse an entity string, comma-separated string, or list into valid domain.name IDs."""
    if isinstance(value, str):
        raw = [part.strip() for part in value.split(',') if part.strip()]
    elif isinstance(value, list):
        raw = [str(part).strip() for part in value if str(part).strip()]
    else:
        raw = []
    return [item for item in raw if ENTITY.fullmatch(item)]


def states():
    """{'home-assistant.light.kitchen': 'on', ...} plus light brightness and lights_on summary."""
    found = {}
    lights_total = 0
    lights_on = 0
    for entity in ENTITIES:
        if ENTITY.fullmatch(entity):
            try:
                state = home('GET', '/api/states/' + urllib.parse.quote(entity))
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    raise
                state = None  # a misspelled entity must not hide the others
            if not isinstance(state, dict):
                found[f'{PLUGIN}.{entity}'[:64]] = 'unknown'
                continue
            attrs = state.get('attributes') or {}
            unit = attrs.get('unit_of_measurement', '')
            st = str(state.get('state', ''))
            found[f'{PLUGIN}.{entity}'[:64]] = f"{st}{' ' + unit if unit else ''}"[:40]
            if entity.startswith('light.'):
                lights_total += 1
                if st == 'on':
                    lights_on += 1
                bri = attrs.get('brightness')
                if isinstance(bri, (int, float)) and not isinstance(bri, bool):
                    pct = max(0, min(100, round(float(bri) / 255.0 * 100)))
                    found[f'{PLUGIN}.{entity}.bri'[:64]] = f'{pct}%'
                elif st == 'off':
                    found[f'{PLUGIN}.{entity}.bri'[:64]] = '0%'
    if lights_total > 0:
        found[f'{PLUGIN}.lights_on'[:64]] = f'{lights_on}/{lights_total}'
    return found


def run(command, args):
    """A key's command: toggle, turn-on/off, brightness control, or any Home Assistant service."""
    args = args if isinstance(args, dict) else {}
    entities = _entities(args.get('entity', ''))
    entity_payload = {'entity_id': entities[0] if len(entities) == 1 else entities} if entities else {}
    extra = dict(args.get('data')) if isinstance(args.get('data'), dict) else {}

    if command == 'toggle' and entities:
        home('POST', '/api/services/homeassistant/toggle', entity_payload)
    elif command in ('turn-on', 'turn-off') and entities:
        service = 'turn_on' if command == 'turn-on' else 'turn_off'
        home('POST', f'/api/services/homeassistant/{service}', {**extra, **entity_payload})
    elif command in ('brightness-up', 'brightness-down') and entities:
        step = max(1, min(100, int(args.get('step', 20) or 20)))
        delta = step if command == 'brightness-up' else -step
        home('POST', '/api/services/light/turn_on', {**entity_payload, 'brightness_step_pct': delta})
    elif command == 'set-brightness' and entities:
        level = max(0, min(100, int(args.get('level', 100))))
        payload = {**entity_payload, 'brightness_pct': level}
        if 'color_temp_kelvin' in args and isinstance(args['color_temp_kelvin'], (int, float)):
            payload['color_temp_kelvin'] = int(args['color_temp_kelvin'])
        home('POST', '/api/services/light/turn_on', payload)
    elif command == 'call' and ENTITY.fullmatch(str(args.get('service', ''))):
        domain, service = str(args['service']).split('.', 1)
        home('POST', f'/api/services/{domain}/{service}', {**extra, **entity_payload})
    else:
        raise ValueError(f'Invalid Home Assistant command or entity: {command}')


def reason(exc):
    if isinstance(exc, urllib.error.HTTPError):  # the server answered, so it is reachable
        return 'wrong token' if exc.code == 401 else f'HA error {exc.code}'
    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc  # urllib wraps what the socket layer raised
    if isinstance(cause, ssl.SSLCertVerificationError):
        return 'certificate not trusted'
    if isinstance(cause, ssl.SSLError) and any(text in str(cause) for text in ('wrong version number', 'record layer failure')):
        return 'use http://, not https://'
    if 'unknown url type' in str(cause):  # an address typed without http:// or https://
        return 'address must start with http:// or https://'
    return 'not reachable'


def unknown():
    """Every entity as 'unknown': a key must not go on showing 'on' when Home Assistant cannot be reached."""
    return {f'{PLUGIN}.{entity}'[:64]: 'unknown' for entity in ENTITIES if ENTITY.fullmatch(entity)}


def main():
    if not HOME or not HOME_TOKEN:
        tessera('POST', '/v1/vars', {'set': {f'{PLUGIN}.connected': 'add the address and token'}})
    since = newest_event()
    next_update, failures = 0.0, 0
    while failures < MAX_FAILURES:
        try:
            if HOME and HOME_TOKEN and time.monotonic() >= next_update:
                try:
                    values = dict(states(), **{f'{PLUGIN}.connected': 'yes'})
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    values = dict(unknown(), **{f'{PLUGIN}.connected': reason(exc)})
                set_vars(values)
                next_update = time.monotonic() + INTERVAL
            reply = tessera('GET', f'/v1/events?since={since}&wait={min(INTERVAL, 20):g}')
            for event in reply['events']:
                if event['type'] == 'command':
                    button = event.get('button') if isinstance(event.get('button'), int) else None
                    if not (HOME and HOME_TOKEN):
                        if button:
                            tessera('POST', '/v1/feedback', {'button': button, 'ok': False})
                        continue
                    try:
                        run(event.get('command'), event.get('args') or {})
                        if button:
                            tessera('POST', '/v1/feedback', {'button': button, 'ok': True})
                        next_update = 0.0  # show the new state at once
                    except (urllib.error.URLError, OSError, ValueError) as exc:
                        if button:
                            tessera('POST', '/v1/feedback', {'button': button, 'ok': False})
                        tessera('POST', '/v1/vars', {'set': {f'{PLUGIN}.connected': reason(exc)}})
            since = reply['last']
            failures = 0
        except (urllib.error.URLError, OSError, ValueError):
            failures += 1
            time.sleep(2)


if __name__ == '__main__':
    main()
