"""Tessera plugin for Sonos and IKEA SYMFONISK speakers over local UPnP/SOAP.

Publishes $(var:sonos.room), $(var:sonos.volume), $(var:sonos.muted) and $(var:sonos.state),
and handles commands: volume-up, volume-down, set-volume, mute, play-pause, next and previous.
Only the Python standard library is used.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

MAX_FAILURES = 5
SONOS_PORT = 1400
TIMEOUT = 1.8
HOST_PATTERN = re.compile(r'^[A-Za-z0-9.-]{1,64}$')
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call_api(api: str, token: str, method: str, path: str, data: dict | None = None, timeout: float = 35):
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
    reply = call_api(api, token, 'GET', '/v1/events')
    while len(reply['events']) >= 100:
        reply = call_api(api, token, 'GET', f"/v1/events?since={reply['last']}")
    return reply['last']


def _soap(ip: str, path: str, service: str, action: str, body_inner: str = '') -> ET.Element:
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="{service}">{body_inner}</u:{action}></s:Body></s:Envelope>'
    ).encode('utf-8')
    req = urllib.request.Request(
        f'http://{ip}:{SONOS_PORT}{path}',
        data=envelope,
        method='POST',
        headers={'Content-Type': 'text/xml; charset="utf-8"', 'SOAPACTION': f'"{service}#{action}"'},
    )
    with LOCAL.open(req, timeout=TIMEOUT) as reply:
        return ET.fromstring(reply.read().decode('utf-8', 'replace'))


def _first_tag(root: ET.Element, name: str) -> str | None:
    for elem in root.iter():
        if elem.tag == name or elem.tag.endswith('}' + name):
            return (elem.text or '').strip()
    return None


def discover_coordinator(preferred: str = '') -> tuple[str, str] | None:
    """Return (coordinator_ip, room_name) or None."""
    preferred = preferred.strip()
    seeds = [preferred] if preferred and HOST_PATTERN.fullmatch(preferred) else []
    if not seeds:
        query = (
            'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n'
            'MAN: "ssdp:discover"\r\nMX: 1\r\nST: urn:schemas-upnp-org:device:ZonePlayer:1\r\n\r\n'
        ).encode('ascii')
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        found: set[str] = set()
        try:
            sock.settimeout(1.5)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            sock.sendto(query, ('239.255.255.250', 1900))
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    break
                text = data.decode('utf-8', 'replace')
                if 'sonos' in text.lower() or f':{SONOS_PORT}/' in text:
                    found.add(addr[0])
        except OSError:
            return None
        finally:
            sock.close()
        seeds = sorted(found)
    for seed in seeds:
        try:
            root = _soap(seed, '/ZoneGroupTopology/Control',
                         'urn:schemas-upnp-org:service:ZoneGroupTopology:1', 'GetZoneGroupState')
            state_xml = _first_tag(root, 'ZoneGroupState')
            if state_xml:
                zroot = ET.fromstring(state_xml)
                groups = []
                for group in zroot.iter('ZoneGroup'):
                    coord_uuid = group.attrib.get('Coordinator', '')
                    members = list(group.iter('ZoneGroupMember'))
                    coord = next((m for m in members if m.attrib.get('UUID') == coord_uuid), None)
                    if coord is None:
                        coord = next((m for m in members if m.attrib.get('Invisible') != '1'), None)
                    if coord is None or coord.attrib.get('Invisible') == '1':
                        continue
                    ip = urlparse(coord.attrib.get('Location', '')).hostname or ''
                    if ip:
                        groups.append((ip, (coord.attrib.get('ZoneName') or ip).strip()))
                if groups:
                    if preferred:
                        groups.sort(key=lambda pair: pair[0] != preferred)
                    return groups[0]
        except (OSError, urllib.error.URLError, ET.ParseError):
            continue
    return (seeds[0], seeds[0]) if seeds else None


def read_status(ip: str) -> dict:
    try:
        v_root = _soap(ip, '/MediaRenderer/GroupRenderingControl/Control',
                       'urn:schemas-upnp-org:service:GroupRenderingControl:1',
                       'GetGroupVolume', '<InstanceID>0</InstanceID>')
        m_root = _soap(ip, '/MediaRenderer/GroupRenderingControl/Control',
                       'urn:schemas-upnp-org:service:GroupRenderingControl:1',
                       'GetGroupMute', '<InstanceID>0</InstanceID>')
    except (OSError, urllib.error.URLError):
        v_root = _soap(ip, '/MediaRenderer/RenderingControl/Control',
                       'urn:schemas-upnp-org:service:RenderingControl:1',
                       'GetVolume', '<InstanceID>0</InstanceID><Channel>Master</Channel>')
        m_root = _soap(ip, '/MediaRenderer/RenderingControl/Control',
                       'urn:schemas-upnp-org:service:RenderingControl:1',
                       'GetMute', '<InstanceID>0</InstanceID><Channel>Master</Channel>')
    t_root = _soap(ip, '/MediaRenderer/AVTransport/Control',
                   'urn:schemas-upnp-org:service:AVTransport:1',
                   'GetTransportInfo', '<InstanceID>0</InstanceID>')
    volume = max(0, min(100, int(_first_tag(v_root, 'CurrentVolume') or 0)))
    muted = (_first_tag(m_root, 'CurrentMute') or '0') in ('1', 'true', 'True')
    state = (_first_tag(t_root, 'CurrentTransportState') or 'STOPPED').upper()
    return {'volume': volume, 'muted': muted, 'state': state}


def set_volume(ip: str, level: int) -> None:
    clamped = max(0, min(100, int(level)))
    try:
        _soap(ip, '/MediaRenderer/GroupRenderingControl/Control',
              'urn:schemas-upnp-org:service:GroupRenderingControl:1',
              'SetGroupVolume', f'<InstanceID>0</InstanceID><DesiredVolume>{clamped}</DesiredVolume>')
    except (OSError, urllib.error.URLError):
        _soap(ip, '/MediaRenderer/RenderingControl/Control',
              'urn:schemas-upnp-org:service:RenderingControl:1',
              'SetVolume', f'<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredVolume>{clamped}</DesiredVolume>')


def set_mute(ip: str, muted: bool) -> None:
    val = 1 if muted else 0
    try:
        _soap(ip, '/MediaRenderer/GroupRenderingControl/Control',
              'urn:schemas-upnp-org:service:GroupRenderingControl:1',
              'SetGroupMute', f'<InstanceID>0</InstanceID><DesiredMute>{val}</DesiredMute>')
    except (OSError, urllib.error.URLError):
        _soap(ip, '/MediaRenderer/RenderingControl/Control',
              'urn:schemas-upnp-org:service:RenderingControl:1',
              'SetMute', f'<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredMute>{val}</DesiredMute>')


def handle_command(api: str, token: str, plugin_id: str, settings: dict, event: dict,
                   speaker: tuple[str, str] | None) -> tuple[tuple[str, str] | None, dict | None]:
    command = str(event.get('command') or '')
    args = event.get('args') if isinstance(event.get('args'), dict) else {}
    button = event.get('button') if isinstance(event.get('button'), int) else None
    step = max(1, min(25, int(settings.get('step', 5) or 5)))

    def feedback(ok: bool) -> None:
        if button:
            call_api(api, token, 'POST', '/v1/feedback', {'button': button, 'ok': ok})

    if speaker is None:
        speaker = discover_coordinator(str(settings.get('host') or ''))
    if speaker is None:
        feedback(False)
        call_api(api, token, 'POST', '/v1/notify', {'text': 'No Sonos speaker found on LAN', 'level': 'error'})
        return None, None
    ip, _ = speaker
    try:
        status = read_status(ip)
        if command == 'volume-up':
            target = min(100, status['volume'] + step)
            set_volume(ip, target)
            status['volume'] = target
        elif command == 'volume-down':
            target = max(0, status['volume'] - step)
            set_volume(ip, target)
            status['volume'] = target
        elif command == 'set-volume':
            target = max(0, min(100, int(args.get('level', status['volume']))))
            set_volume(ip, target)
            status['volume'] = target
        elif command == 'mute':
            target_mute = not status['muted']
            set_mute(ip, target_mute)
            status['muted'] = target_mute
        elif command == 'play-pause':
            action = 'Pause' if status['state'] in ('PLAYING', 'TRANSITIONING') else 'Play'
            extra = '<Speed>1</Speed>' if action == 'Play' else ''
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', action, f'<InstanceID>0</InstanceID>{extra}')
            status['state'] = 'PAUSED_PLAYBACK' if action == 'Pause' else 'PLAYING'
        elif command in ('next', 'previous'):
            action = 'Next' if command == 'next' else 'Previous'
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', action, '<InstanceID>0</InstanceID>')
        else:
            feedback(False)
            call_api(api, token, 'POST', '/v1/notify', {'text': f'Unknown {plugin_id} command: {command}'[:100], 'level': 'warn'})
            return speaker, None
        feedback(True)
        return speaker, status
    except (OSError, urllib.error.URLError, ValueError, ET.ParseError) as exc:
        feedback(False)
        call_api(api, token, 'POST', '/v1/notify', {'text': f'Sonos error: {str(exc)[:80]}', 'level': 'error'})
        return None, None


def main() -> int:
    api = os.environ['TESSERA_API']
    token = os.environ['TESSERA_TOKEN']
    plugin_id = os.environ['TESSERA_PLUGIN']
    settings = json.loads(os.environ.get('TESSERA_SETTINGS') or '{}')
    interval = max(2.0, min(60.0, float(settings.get('poll_seconds', 5) or 5)))

    since = newest_event(api, token)
    next_poll, failures = 0.0, 0
    speaker: tuple[str, str] | None = None
    last_sent: dict | None = None

    def publish(room: str, status: dict) -> None:
        nonlocal last_sent
        payload = {
            f'{plugin_id}.room': room[:40],
            f'{plugin_id}.volume': str(status['volume']),
            f'{plugin_id}.muted': 'ON' if status['muted'] else 'OFF',
            f'{plugin_id}.state': status['state'],
        }
        if payload != last_sent:
            call_api(api, token, 'POST', '/v1/vars', {'set': payload})
            last_sent = payload

    while failures < MAX_FAILURES:
        try:
            now = time.monotonic()
            if now >= next_poll:
                if speaker is None:
                    speaker = discover_coordinator(str(settings.get('host') or ''))
                if speaker is not None:
                    try:
                        status = read_status(speaker[0])
                        publish(speaker[1], status)
                    except (OSError, urllib.error.URLError, ValueError, ET.ParseError):
                        speaker = None
                next_poll = now + interval
            reply = call_api(api, token, 'GET', f'/v1/events?since={since}&wait={min(interval, 20):g}')
            for event in reply['events']:
                if event.get('type') == 'command':
                    speaker, updated = handle_command(api, token, plugin_id, settings, event, speaker)
                    if speaker is not None and updated is not None:
                        publish(speaker[1], updated)
            since = reply['last']
            failures = 0
        except (urllib.error.URLError, OSError, ValueError):
            failures += 1
            time.sleep(2)
    return 1 if failures >= MAX_FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
