"""Local LAN control for Sonos (and IKEA SYMFONISK) speakers over UPnP/SOAP on port 1400.

Used by the Mixer screen (`sonos:<ip>` faders) so Spotify Connect / direct-stream speakers
can be controlled even when audio bypasses Windows Core Audio. Pure Python stdlib only.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

FADER_PREFIX = 'sonos:'
COLOR = '#FFA726'
NAME_LENGTH = 15
SONOS_PORT = 1400
TIMEOUT = 1.5
PLAY_TIMEOUT = 8.0
DISCOVERY_TTL = 60.0
HOST_PATTERN = re.compile(r'^[A-Za-z0-9.-]{1,64}$')
MAX_LINE = 1100
LIVE_KINDS = ('sonos_media', 'sonos_volume', 'sonos_transport')
STREAM_SCHEMES = ('http://', 'https://', 'x-rincon-mp3radio://', 'aac://')
SPOTIFY_MODE_PATH = Path(__file__).resolve().with_name('sonos-mode.local.json')
SPOTIFY_MODE_TTL = 180.0
EMPTY_STATE = {
    'sonos:room': '',
    'sonos:title': '',
    'sonos:artist': '',
    'sonos:source': '',
    'sonos:volume': None,
    'sonos_muted': False,
    'sonos_playing': False,
    'sonos_state': '',
    'sonos_position': 0.0,
    'sonos_duration': 0.0,
    'sonos_art': '',
    'sonos_mode': 'sonos',
    'sonos_is_spotify': False,
}

LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_cache: dict[str, tuple[float, list[dict]]] = {}
_usage: tuple = (None, False)


def check_setting(setting) -> None:
    """Validate `panel.sonos`: {'enabled': bool, 'host': optional IP/hostname}."""
    if not isinstance(setting, dict) or set(setting) - {'enabled', 'host'}:
        raise ValueError('panel.sonos may only set enabled and host')
    if 'enabled' in setting and type(setting['enabled']) is not bool:
        raise ValueError('panel.sonos.enabled must be true or false')
    host = setting.get('host', '')
    if not isinstance(host, str) or (host and not HOST_PATTERN.fullmatch(host.strip())):
        raise ValueError('panel.sonos.host must be an IP address or hostname')


def is_fader(fader_id: str) -> bool:
    return isinstance(fader_id, str) and fader_id.startswith(FADER_PREFIX)


def _ip_of(fader_id: str) -> str:
    ip = fader_id.removeprefix(FADER_PREFIX).strip()
    if not HOST_PATTERN.fullmatch(ip):
        raise OSError('Invalid Sonos speaker address')
    return ip


def _soap(ip: str, path: str, service: str, action: str, body_inner: str = '', timeout: float = TIMEOUT) -> ET.Element:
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
        headers={
            'Content-Type': 'text/xml; charset="utf-8"',
            'SOAPACTION': f'"{service}#{action}"',
        },
    )
    try:
        with LOCAL.open(req, timeout=timeout) as reply:
            raw = reply.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as exc:
        raise OSError(f'Sonos HTTP {exc.code}') from exc
    except (urllib.error.URLError, OSError) as exc:
        raise OSError(f'Sonos unreachable: {exc}') from exc
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise OSError('Sonos returned unreadable XML') from exc


def _first_tag(root: ET.Element, name: str) -> str | None:
    for elem in root.iter():
        if elem.tag == name or elem.tag.endswith('}' + name):
            return (elem.text or '').strip()
    return None


def _discover_ips(timeout: float = TIMEOUT) -> list[str]:
    """Find Sonos speakers on the LAN using UPnP SSDP multicast."""
    query = (
        'M-SEARCH * HTTP/1.1\r\n'
        'HOST: 239.255.255.250:1900\r\n'
        'MAN: "ssdp:discover"\r\n'
        'MX: 1\r\n'
        'ST: urn:schemas-upnp-org:device:ZonePlayer:1\r\n\r\n'
    ).encode('ascii')
    ips: set[str] = set()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.settimeout(timeout)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.sendto(query, ('239.255.255.250', 1900))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                break
            text = data.decode('utf-8', 'replace')
            loc = next((line.split(':', 1)[1].strip() for line in text.splitlines()
                        if line.lower().startswith('location:')), '')
            if f':{SONOS_PORT}/' in loc or 'sonos' in text.lower():
                parsed_host = urlparse(loc).hostname if loc else None
                candidate = parsed_host or addr[0]
                if candidate and HOST_PATTERN.fullmatch(candidate):
                    ips.add(candidate)
    except OSError:
        return []
    finally:
        sock.close()
    return sorted(ips)


def _room_name(ip: str) -> str:
    req = urllib.request.Request(f'http://{ip}:{SONOS_PORT}/xml/device_description.xml')
    with LOCAL.open(req, timeout=TIMEOUT) as reply:
        root = ET.fromstring(reply.read().decode('utf-8', 'replace'))
    return _first_tag(root, 'roomName') or _first_tag(root, 'friendlyName') or ip


def parse_zone_group_state(xml_text: str) -> list[dict]:
    """Extract visible group coordinators [{'ip', 'name', 'uuid'}] from ZoneGroupState XML."""
    root = ET.fromstring(xml_text)
    found: list[dict] = []
    seen_ips: set[str] = set()
    for group in root.iter('ZoneGroup'):
        coord_uuid = group.attrib.get('Coordinator', '')
        members = list(group.iter('ZoneGroupMember'))
        coord = next((m for m in members if m.attrib.get('UUID') == coord_uuid), None)
        if coord is None:
            coord = next((m for m in members if m.attrib.get('Invisible') != '1'), None)
        if coord is None or coord.attrib.get('Invisible') == '1':
            continue
        ip = urlparse(coord.attrib.get('Location', '')).hostname or ''
        if not ip or not HOST_PATTERN.fullmatch(ip) or ip in seen_ips:
            continue
        seen_ips.add(ip)
        found.append({
            'ip': ip,
            'name': (coord.attrib.get('ZoneName') or ip).strip() or ip,
            'uuid': coord.attrib.get('UUID', ''),
        })
    return found


def _resolve_coordinators(seed_ips: list[str]) -> list[dict]:
    for seed in seed_ips:
        try:
            root = _soap(seed, '/ZoneGroupTopology/Control',
                         'urn:schemas-upnp-org:service:ZoneGroupTopology:1', 'GetZoneGroupState')
            state_xml = _first_tag(root, 'ZoneGroupState')
            if state_xml:
                groups = parse_zone_group_state(state_xml)
                if groups:
                    return groups
        except (OSError, ET.ParseError):
            continue
    fallback = []
    for ip in seed_ips:
        try:
            fallback.append({'ip': ip, 'name': _room_name(ip), 'uuid': ''})
        except (OSError, ET.ParseError):
            fallback.append({'ip': ip, 'name': ip, 'uuid': ''})
    return fallback


def coordinators(host: str = '', force: bool = False, clock=time.monotonic) -> list[dict]:
    """Cached list of Sonos group coordinators on the LAN."""
    key = host.strip()
    now = clock()
    cached = _cache.get(key)
    if not force and cached is not None and now - cached[0] < DISCOVERY_TTL:
        return list(cached[1])
    seeds = [key] if key else _discover_ips()
    groups = _resolve_coordinators(seeds) if seeds else []
    if key and groups:
        # When the user pinned one speaker IP, put its group first (or return all reachable groups if single).
        groups = sorted(groups, key=lambda item: item['ip'] != key)
    _cache[key] = (now, groups)
    return list(groups)


def read_volume(ip: str) -> tuple[int, bool]:
    """Read (volume 0..100, muted) via GroupRenderingControl, falling back to RenderingControl."""
    try:
        v_root = _soap(ip, '/MediaRenderer/GroupRenderingControl/Control',
                       'urn:schemas-upnp-org:service:GroupRenderingControl:1',
                       'GetGroupVolume', '<InstanceID>0</InstanceID>')
        m_root = _soap(ip, '/MediaRenderer/GroupRenderingControl/Control',
                       'urn:schemas-upnp-org:service:GroupRenderingControl:1',
                       'GetGroupMute', '<InstanceID>0</InstanceID>')
        vol = int(_first_tag(v_root, 'CurrentVolume') or 0)
        muted = (_first_tag(m_root, 'CurrentMute') or '0') in ('1', 'true', 'True')
        return max(0, min(100, vol)), muted
    except OSError:
        v_root = _soap(ip, '/MediaRenderer/RenderingControl/Control',
                       'urn:schemas-upnp-org:service:RenderingControl:1',
                       'GetVolume', '<InstanceID>0</InstanceID><Channel>Master</Channel>')
        m_root = _soap(ip, '/MediaRenderer/RenderingControl/Control',
                       'urn:schemas-upnp-org:service:RenderingControl:1',
                       'GetMute', '<InstanceID>0</InstanceID><Channel>Master</Channel>')
        vol = int(_first_tag(v_root, 'CurrentVolume') or 0)
        muted = (_first_tag(m_root, 'CurrentMute') or '0') in ('1', 'true', 'True')
        return max(0, min(100, vol)), muted


def faders(setting) -> list[dict]:
    """Mixer faders for enabled Sonos speakers; unreachable speakers are skipped without failing the mixer."""
    if not isinstance(setting, dict) or not setting.get('enabled'):
        return []
    host = str(setting.get('host') or '').strip()
    groups = coordinators(host)
    if host:
        groups = groups[:1]
    result = []
    for item in groups:
        ip = item['ip']
        try:
            level, muted = read_volume(ip)
        except (OSError, ValueError):
            continue
        result.append({
            'id': FADER_PREFIX + ip,
            'name': item['name'][:NAME_LENGTH],
            'level': level,
            'muted': muted,
            'color': COLOR,
        })
    return result


def set_volume(fader_id: str, level: int) -> None:
    ip = _ip_of(fader_id)
    clamped = max(0, min(100, int(level)))
    try:
        _soap(ip, '/MediaRenderer/GroupRenderingControl/Control',
              'urn:schemas-upnp-org:service:GroupRenderingControl:1',
              'SetGroupVolume', f'<InstanceID>0</InstanceID><DesiredVolume>{clamped}</DesiredVolume>')
    except OSError:
        _soap(ip, '/MediaRenderer/RenderingControl/Control',
              'urn:schemas-upnp-org:service:RenderingControl:1',
              'SetVolume', f'<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredVolume>{clamped}</DesiredVolume>')


def toggle_mute(fader_id: str) -> None:
    ip = _ip_of(fader_id)
    _, muted = read_volume(ip)
    target = 0 if muted else 1
    try:
        _soap(ip, '/MediaRenderer/GroupRenderingControl/Control',
              'urn:schemas-upnp-org:service:GroupRenderingControl:1',
              'SetGroupMute', f'<InstanceID>0</InstanceID><DesiredMute>{target}</DesiredMute>')
    except OSError:
        _soap(ip, '/MediaRenderer/RenderingControl/Control',
              'urn:schemas-upnp-org:service:RenderingControl:1',
              'SetMute', f'<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredMute>{target}</DesiredMute>')


def transport(ip: str, action: str) -> None:
    """Control AVTransport: 'Play', 'Pause', 'Next', 'Previous', or 'PlayPause'."""
    ip = _ip_of(FADER_PREFIX + ip)
    if action == 'PlayPause':
        info = _soap(ip, '/MediaRenderer/AVTransport/Control',
                     'urn:schemas-upnp-org:service:AVTransport:1',
                     'GetTransportInfo', '<InstanceID>0</InstanceID>')
        state = (_first_tag(info, 'CurrentTransportState') or '').upper()
        action = 'Pause' if state in ('PLAYING', 'TRANSITIONING') else 'Play'
    if action not in ('Play', 'Pause', 'Next', 'Previous'):
        raise ValueError(f'Unsupported Sonos transport action: {action}')
    extra = '<Speed>1</Speed>' if action == 'Play' else ''
    _soap(ip, '/MediaRenderer/AVTransport/Control',
          'urn:schemas-upnp-org:service:AVTransport:1',
          action, f'<InstanceID>0</InstanceID>{extra}', timeout=PLAY_TIMEOUT)


def parse_duration(text: str) -> float:
    """Parse UPnP H:MM:SS or MM:SS duration text into seconds."""
    raw = (text or '').strip()
    if not raw or raw.upper() == 'NOT_IMPLEMENTED':
        return 0.0
    parts = raw.split(':')
    if len(parts) not in (2, 3):
        return 0.0
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return 0.0
    if len(nums) == 2:
        mins, secs = nums
        hours = 0.0
    else:
        hours, mins, secs = nums
    total = hours * 3600 + mins * 60 + secs
    return total if total > 0 else 0.0


def _local_tag(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def parse_didl(xml_text: str) -> dict:
    """Extract track/station fields from DIDL-Lite XML."""
    text = (xml_text or '').strip()
    if not text or text.upper() == 'NOT_IMPLEMENTED':
        return {}
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return {}
    fields = {'title': '', 'artist': '', 'album': '', 'album_art': '', 'stream_content': ''}
    mapping = {
        'title': 'title',
        'creator': 'artist',
        'album': 'album',
        'albumArtURI': 'album_art',
        'streamContent': 'stream_content',
    }
    for elem in root.iter():
        key = mapping.get(_local_tag(elem.tag))
        if key and not fields[key] and elem.text:
            fields[key] = elem.text.strip()
    return fields


def _normalize_art(ip: str, url: str) -> str:
    raw = (url or '').strip()
    if not raw:
        return ''
    if raw.startswith('/'):
        return f'http://{ip}:{SONOS_PORT}{raw}'
    if raw.startswith(('http://', 'https://')):
        return raw
    return ''


def _clean_stream_content(text: str) -> str:
    raw = (text or '').strip()
    if not raw or raw.startswith(('ZPSTR_', 'TYPE=', 'BR=')):
        return ''
    return raw


def read_now_playing(ip: str, room: str = '') -> dict:
    """Read transport state, track/radio metadata, progress and volume from a Sonos coordinator."""
    ip = _ip_of(FADER_PREFIX + ip)
    t_root = _soap(ip, '/MediaRenderer/AVTransport/Control',
                   'urn:schemas-upnp-org:service:AVTransport:1',
                   'GetTransportInfo', '<InstanceID>0</InstanceID>')
    p_root = _soap(ip, '/MediaRenderer/AVTransport/Control',
                   'urn:schemas-upnp-org:service:AVTransport:1',
                   'GetPositionInfo', '<InstanceID>0</InstanceID>')
    m_root = _soap(ip, '/MediaRenderer/AVTransport/Control',
                   'urn:schemas-upnp-org:service:AVTransport:1',
                   'GetMediaInfo', '<InstanceID>0</InstanceID>')
    volume, muted = read_volume(ip)

    state = (_first_tag(t_root, 'CurrentTransportState') or 'STOPPED').upper()
    current_uri = _first_tag(m_root, 'CurrentURI') or ''
    position = parse_duration(_first_tag(p_root, 'RelTime') or '')
    duration = parse_duration(_first_tag(p_root, 'TrackDuration') or '')
    track_meta = parse_didl(_first_tag(p_root, 'TrackMetaData') or '')
    media_meta = parse_didl(_first_tag(m_root, 'CurrentURIMetaData') or '')

    source = media_meta.get('title', '')
    stream = _clean_stream_content(track_meta.get('stream_content', ''))
    if duration > 0:
        title = track_meta.get('title') or source or ''
        artist = track_meta.get('artist') or track_meta.get('album') or source
    elif stream:
        if ' - ' in stream:
            left, right = stream.split(' - ', 1)
            artist, title = left.strip(), right.strip()
        else:
            title = stream
            artist = source or 'Live radio'
    else:
        title = source or track_meta.get('title') or ''
        artist = track_meta.get('artist') or ('Live radio' if title else '')

    album_art = _normalize_art(ip, track_meta.get('album_art') or media_meta.get('album_art') or '')
    is_spotify = 'spotify' in current_uri.lower() or source.strip().lower() == 'spotify'
    return {
        'room': room,
        'ip': ip,
        'state': state,
        'title': title,
        'artist': artist,
        'source': source,
        'position': position,
        'duration': duration,
        'album_art': album_art,
        'volume': volume,
        'muted': muted,
        'is_spotify': is_spotify,
    }


def browse_favorites(ip: str, count: int = 50) -> list[dict]:
    """List saved Sonos Favorites (FV:2) that have a playable URI."""
    ip = _ip_of(FADER_PREFIX + ip)
    body = (
        '<ObjectID>FV:2</ObjectID>'
        '<BrowseFlag>BrowseDirectChildren</BrowseFlag>'
        '<Filter>*</Filter>'
        '<StartingIndex>0</StartingIndex>'
        f'<RequestedCount>{max(1, min(100, int(count)))}</RequestedCount>'
        '<SortCriteria></SortCriteria>'
    )
    root = _soap(ip, '/MediaServer/ContentDirectory/Control',
                 'urn:schemas-upnp-org:service:ContentDirectory:1', 'Browse', body)
    result_xml = _first_tag(root, 'Result') or ''
    if not result_xml:
        return []
    didl = ET.fromstring(result_xml)
    items: list[dict] = []
    for item in didl:
        if _local_tag(item.tag) != 'item':
            continue
        title = uri = res_md = album_art = description = ''
        for child in item:
            tag = _local_tag(child.tag)
            text = (child.text or '').strip()
            if tag == 'title' and not title:
                title = text
            elif tag == 'res' and not uri:
                uri = text
            elif tag == 'resMD' and not res_md:
                res_md = text
            elif tag == 'albumArtURI' and not album_art:
                album_art = _normalize_art(ip, text)
            elif tag == 'description' and not description:
                description = text
        if not uri:
            continue
        items.append({
            'title': title,
            'uri': uri,
            'res_md': res_md,
            'album_art': album_art,
            'description': description,
        })
    return items


def _favorite_priority(item: dict) -> tuple[int, int, int]:
    uri = (item.get('uri') or '').lower()
    desc = (item.get('description') or '').lower()
    is_deprecated_tunein = 1 if ('sid=333' in uri or 'tunein (new)' in desc) else 0
    is_sonos_radio = 0 if ('sid=303' in uri or 'sonos radio' in desc) else 1
    missing_md = 0 if item.get('res_md') else 1
    return (is_deprecated_tunein, is_sonos_radio, missing_md)


def _favorite_candidates(favorites: list[dict], needle: str) -> list[dict]:
    exact = sorted((f for f in favorites if f['title'].strip().casefold() == needle), key=_favorite_priority)
    partial = sorted(
        (f for f in favorites if needle in f['title'].casefold() and f['title'].strip().casefold() != needle),
        key=_favorite_priority,
    )
    candidates: list[dict] = []
    seen_uris: set[str] = set()
    for item in exact + partial:
        uri = item.get('uri') or ''
        if uri and uri not in seen_uris:
            seen_uris.add(uri)
            candidates.append(item)
    return candidates


def play_favorite(ip: str, name: str = '', uri: str = '', res_md: str = '', fallback_url: str = '') -> dict:
    """Start playback of a Sonos Favorite by title match, preferring working sources and optional fallback stream."""
    ip = _ip_of(FADER_PREFIX + ip)
    if uri:
        candidates = [{'title': name or 'Sonos Favorite', 'uri': uri, 'res_md': res_md, 'album_art': ''}]
    else:
        needle = (name or '').strip().casefold()
        if not needle:
            if fallback_url:
                play_stream(ip, fallback_url, title=name or 'Online Radio')
                return {'title': name or 'Online Radio', 'uri': fallback_url, 'res_md': '', 'album_art': ''}
            raise OSError('Sonos favorite name is empty')
        candidates = _favorite_candidates(browse_favorites(ip), needle)

    last_err: OSError | None = None
    for candidate in candidates:
        body = (
            '<InstanceID>0</InstanceID>'
            f'<CurrentURI>{xml_escape(candidate["uri"])}</CurrentURI>'
            f'<CurrentURIMetaData>{xml_escape(candidate.get("res_md") or "")}</CurrentURIMetaData>'
        )
        try:
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', 'SetAVTransportURI', body, timeout=PLAY_TIMEOUT)
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', 'Play', '<InstanceID>0</InstanceID><Speed>1</Speed>', timeout=PLAY_TIMEOUT)
            return candidate
        except OSError as exc:
            last_err = exc
    if fallback_url:
        play_stream(ip, fallback_url, title=name or 'Online Radio')
        return {'title': name or 'Online Radio', 'uri': fallback_url, 'res_md': '', 'album_art': ''}
    raise last_err or OSError(f'Sonos favorite not found: {name}')


def play_stream(ip: str, url: str, title: str = 'Online Radio', art_url: str = '') -> None:
    """Start playback of a direct online radio stream URL on Sonos."""
    ip = _ip_of(FADER_PREFIX + ip)
    raw_url = (url or '').strip()
    if not raw_url.lower().startswith(STREAM_SCHEMES):
        raise ValueError('Sonos radio stream must start with http://, https://, x-rincon-mp3radio:// or aac://')
    sonos_uri = raw_url
    if raw_url.lower().startswith('https://'):
        sonos_uri = 'x-rincon-mp3radio://' + raw_url[8:]
    elif raw_url.lower().startswith('http://'):
        sonos_uri = 'x-rincon-mp3radio://' + raw_url[7:]
    safe_title = xml_escape((title or 'Online Radio').strip() or 'Online Radio')
    art = (art_url or '').strip()
    art_xml = f'<upnp:albumArtURI>{xml_escape(art)}</upnp:albumArtURI>' if art.startswith(('http://', 'https://')) else ''
    didl = (
        '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
        'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
        '<item id="R:0/0/0" parentID="R:0/0" restricted="true">'
        f'<dc:title>{safe_title}</dc:title>'
        f'{art_xml}'
        '<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>'
        '<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">SA_RINCON65031_</desc>'
        '</item></DIDL-Lite>'
    )
    body = (
        '<InstanceID>0</InstanceID>'
        f'<CurrentURI>{xml_escape(sonos_uri)}</CurrentURI>'
        f'<CurrentURIMetaData>{xml_escape(didl)}</CurrentURIMetaData>'
    )
    _soap(ip, '/MediaRenderer/AVTransport/Control',
          'urn:schemas-upnp-org:service:AVTransport:1', 'SetAVTransportURI', body, timeout=PLAY_TIMEOUT)
    _soap(ip, '/MediaRenderer/AVTransport/Control',
          'urn:schemas-upnp-org:service:AVTransport:1', 'Play', '<InstanceID>0</InstanceID><Speed>1</Speed>', timeout=PLAY_TIMEOUT)


def needs_state(config) -> bool:
    """Whether the configuration reads Sonos live playback state, skipping polling otherwise."""
    global _usage
    if _usage[0] is config:
        return _usage[1]
    used = False
    panel = config.get('panel') if isinstance(config, dict) else None
    if isinstance(panel, dict) and isinstance(panel.get('sonos'), dict) and panel['sonos'].get('enabled'):
        for profile in (config.get('profiles') or {}).values():
            buttons = list((profile.get('pages') or {}).values()) + [profile.get('pinned') or []]
            for page_buttons in buttons:
                for btn in page_buttons:
                    if not isinstance(btn, dict):
                        continue
                    if btn.get('live') in LIVE_KINDS or btn.get('bind') == 'sonos_playing':
                        used = True
                        break
                    labels = [btn.get('label', '')] + [s.get('label', '') for s in (btn.get('states') or []) if isinstance(s, dict)]
                    if any('$(sonos:' in str(lbl) for lbl in labels):
                        used = True
                        break
                if used:
                    break
            if used:
                break
    _usage = (config, used)
    return used


def read_mode(path: Path | None = None, now: float | None = None) -> str:
    """Read armed Sonos input mode ('spotify' when waiting to switch from radio, else 'sonos')."""
    target = SPOTIFY_MODE_PATH if path is None else path
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 'sonos'
    if not isinstance(data, dict) or data.get('mode') != 'spotify':
        return 'sonos'
    updated = float(data.get('updated') or 0.0)
    current = time.time() if now is None else now
    return 'spotify' if 0 <= current - updated < SPOTIFY_MODE_TTL else 'sonos'


def poll(config) -> dict:
    """Poll Sonos coordinator playback/volume metadata when enabled and referenced by the config."""
    if not needs_state(config):
        return dict(EMPTY_STATE)
    sonos_cfg = (config.get('panel') or {}).get('sonos') or {}
    host = str(sonos_cfg.get('host') or '').strip()
    groups = coordinators(host)
    if not groups:
        return dict(EMPTY_STATE)
    coord = groups[0]
    try:
        info = read_now_playing(coord['ip'], coord['name'])
    except (OSError, ValueError, ET.ParseError):
        return dict(EMPTY_STATE)
    return {
        'sonos:room': info['room'],
        'sonos:title': info['title'],
        'sonos:artist': info['artist'],
        'sonos:source': info['source'],
        'sonos:volume': info['volume'],
        'sonos_muted': info['muted'],
        'sonos_playing': info['state'] in ('PLAYING', 'TRANSITIONING'),
        'sonos_state': info['state'],
        'sonos_position': info['position'],
        'sonos_duration': info['duration'],
        'sonos_art': info['album_art'],
        'sonos_mode': read_mode(),
        'sonos_is_spotify': bool(info.get('is_spotify')),
    }
