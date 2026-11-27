"""Tessera plugin for Sonos and IKEA SYMFONISK speakers over local UPnP/SOAP.

Publishes $(var:sonos.room), $(var:sonos.volume), $(var:sonos.muted), $(var:sonos.state),
$(var:sonos.title), $(var:sonos.artist) and $(var:sonos.mode), and handles commands:
volume-up, volume-down, set-volume, mute, play-pause, next, previous, play-favorite,
play-radio, select-spotify and play-spotify. Only the Python standard library is used
(with optional WinRT media controls on Windows).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

MAX_FAILURES = 5
SONOS_PORT = 1400
TIMEOUT = 1.8
PLAY_TIMEOUT = 8.0
FAVORITES_TTL = 300.0
HOST_PATTERN = re.compile(r'^[A-Za-z0-9.-]{1,64}$')
STREAM_SCHEMES = ('http://', 'https://', 'x-rincon-mp3radio://', 'aac://')
HOST_DIR = Path(__file__).resolve().parents[2] / 'host'
SPOTIFY_SESSION_PATH = HOST_DIR / 'sonos-spotify.local.json'
SONOS_MODE_PATH = HOST_DIR / 'sonos-mode.local.json'
SPOTIFY_MODE_TTL = 180.0
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_fav_cache: dict[str, tuple[float, list[dict]]] = {}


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
        headers={'Content-Type': 'text/xml; charset="utf-8"', 'SOAPACTION': f'"{service}#{action}"'},
    )
    with LOCAL.open(req, timeout=timeout) as reply:
        return ET.fromstring(reply.read().decode('utf-8', 'replace'))


def _first_tag(root: ET.Element, name: str) -> str | None:
    for elem in root.iter():
        if elem.tag == name or elem.tag.endswith('}' + name):
            return (elem.text or '').strip()
    return None


def _local_tag(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _parse_didl(xml_text: str) -> dict:
    text = (xml_text or '').strip()
    if not text or text.upper() == 'NOT_IMPLEMENTED':
        return {}
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return {}
    fields = {'title': '', 'artist': '', 'album': '', 'stream_content': ''}
    mapping = {'title': 'title', 'creator': 'artist', 'album': 'album', 'streamContent': 'stream_content'}
    for elem in root.iter():
        key = mapping.get(_local_tag(elem.tag))
        if key and not fields[key] and elem.text:
            fields[key] = elem.text.strip()
    return fields


def _clean_stream_content(text: str) -> str:
    raw = (text or '').strip()
    return '' if not raw or raw.startswith(('ZPSTR_', 'TYPE=', 'BR=')) else raw


def _parse_duration(text: str) -> float:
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
    hours, mins, secs = (0.0, nums[0], nums[1]) if len(nums) == 2 else nums
    total = hours * 3600 + mins * 60 + secs
    return total if total > 0 else 0.0


def is_spotify_uri(uri: str, media_meta: str = '') -> bool:
    return 'spotify' in (uri or '').lower() or '<dc:title>spotify</dc:title>' in (media_meta or '').lower()


def _extract_track_uri(track_meta_xml: str) -> str:
    text = (track_meta_xml or '').strip()
    if not text or text.upper() == 'NOT_IMPLEMENTED':
        return ''
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return ''
    for elem in root.iter():
        if _local_tag(elem.tag) == 'res' and elem.text:
            return elem.text.strip()
    return ''


def _write_json(path: Path, data: dict) -> None:
    try:
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, path)
    except OSError:
        pass


def save_spotify_session(current_uri: str, current_meta: str, track_uri: str, track_meta: str,
                         title: str = '', artist: str = '', path: Path | None = None) -> None:
    if not current_uri:
        return
    _write_json(SPOTIFY_SESSION_PATH if path is None else path, {
        'vli_uri': current_uri,
        'vli_meta': current_meta,
        'track_uri': track_uri,
        'track_meta': track_meta,
        'title': title,
        'artist': artist,
        'updated': time.time(),
    })


def load_spotify_session(path: Path | None = None) -> dict:
    target = SPOTIFY_SESSION_PATH if path is None else path
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_mode(mode: str, path: Path | None = None) -> None:
    _write_json(SONOS_MODE_PATH if path is None else path, {'mode': mode, 'updated': time.time()})


def read_mode(path: Path | None = None, now: float | None = None) -> str:
    target = SONOS_MODE_PATH if path is None else path
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 'sonos'
    if not isinstance(data, dict) or data.get('mode') != 'spotify':
        return 'sonos'
    updated = float(data.get('updated') or 0.0)
    current = time.time() if now is None else now
    return 'spotify' if 0 <= current - updated < SPOTIFY_MODE_TTL else 'sonos'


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
    title = artist = current_uri = ''
    is_spotify = False
    try:
        p_root = _soap(ip, '/MediaRenderer/AVTransport/Control',
                       'urn:schemas-upnp-org:service:AVTransport:1',
                       'GetPositionInfo', '<InstanceID>0</InstanceID>')
        m_info = _soap(ip, '/MediaRenderer/AVTransport/Control',
                       'urn:schemas-upnp-org:service:AVTransport:1',
                       'GetMediaInfo', '<InstanceID>0</InstanceID>')
        current_uri = _first_tag(m_info, 'CurrentURI') or ''
        raw_media_meta = _first_tag(m_info, 'CurrentURIMetaData') or ''
        raw_track_meta = _first_tag(p_root, 'TrackMetaData') or ''
        duration = _parse_duration(_first_tag(p_root, 'TrackDuration') or '')
        track_meta = _parse_didl(raw_track_meta)
        media_meta = _parse_didl(raw_media_meta)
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
        is_spotify = is_spotify_uri(current_uri, raw_media_meta)
        if is_spotify and current_uri:
            save_spotify_session(current_uri, raw_media_meta, _extract_track_uri(raw_track_meta), raw_track_meta, title, artist)
    except (OSError, urllib.error.URLError, ET.ParseError):
        pass
    return {'volume': volume, 'muted': muted, 'state': state, 'title': title, 'artist': artist,
            'current_uri': current_uri, 'is_spotify': is_spotify}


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


def browse_favorites(ip: str, count: int = 50, force: bool = False) -> list[dict]:
    now = time.monotonic()
    cached = _fav_cache.get(ip)
    if not force and cached is not None and now - cached[0] < FAVORITES_TTL:
        return list(cached[1])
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
    items = []
    for item in didl:
        if _local_tag(item.tag) != 'item':
            continue
        title = uri = res_md = description = ''
        for child in item:
            tag = _local_tag(child.tag)
            text = (child.text or '').strip()
            if tag == 'title' and not title:
                title = text
            elif tag == 'res' and not uri:
                uri = text
            elif tag == 'resMD' and not res_md:
                res_md = text
            elif tag == 'description' and not description:
                description = text
        if uri:
            items.append({'title': title, 'uri': uri, 'res_md': res_md, 'description': description})
    _fav_cache[ip] = (now, list(items))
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
    candidates = []
    seen_uris = set()
    for item in exact + partial:
        uri = item.get('uri') or ''
        if uri and uri not in seen_uris:
            seen_uris.add(uri)
            candidates.append(item)
    return candidates


def play_favorite(ip: str, name: str = '', uri: str = '', res_md: str = '', fallback_url: str = '') -> dict:
    if uri:
        candidates = [{'title': name or 'Sonos Favorite', 'uri': uri, 'res_md': res_md}]
    else:
        needle = (name or '').strip().casefold()
        if not needle:
            if fallback_url:
                play_radio(ip, fallback_url, title=name or 'Online Radio')
                return {'title': name or 'Online Radio', 'uri': fallback_url, 'res_md': ''}
            raise ValueError('play-favorite requires name or uri')
        candidates = _favorite_candidates(browse_favorites(ip), needle)
        if not candidates:
            candidates = _favorite_candidates(browse_favorites(ip, force=True), needle)

    last_err: Exception | None = None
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
        except (OSError, urllib.error.URLError) as exc:
            last_err = exc
    if fallback_url:
        play_radio(ip, fallback_url, title=name or 'Online Radio')
        return {'title': name or 'Online Radio', 'uri': fallback_url, 'res_md': ''}
    raise last_err or OSError(f'Sonos favorite not found: {name}')


def play_radio(ip: str, url: str, title: str = 'Online Radio', art_url: str = '') -> None:
    raw_url = (url or '').strip()
    if not raw_url.lower().startswith(STREAM_SCHEMES):
        raise ValueError('play-radio url must start with http://, https://, x-rincon-mp3radio:// or aac://')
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


def smtc_spotify(action: str):
    """Control or query the Windows Spotify SMTC session when available."""
    try:
        import asyncio
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
    except ImportError:
        return '' if action == 'status' else False

    async def _run():
        mgr = await Manager.request_async()
        session = next(
            (s for s in mgr.get_sessions() if 'spotify' in (s.source_app_user_model_id or '').lower()),
            None,
        )
        if session is None:
            return '' if action == 'status' else False
        if action == 'status':
            st = int(session.get_playback_info().playback_status)
            return {4: 'PLAYING', 5: 'PAUSED', 3: 'STOPPED'}.get(st, '')
        if action == 'play':
            return bool(await session.try_play_async())
        if action == 'pause':
            return bool(await session.try_pause_async())
        return False

    try:
        return asyncio.run(_run())
    except (OSError, RuntimeError, ValueError, AttributeError):
        return '' if action == 'status' else False


def resume_spotify_on_sonos(ip: str, wait_seconds: float = 1.8) -> tuple[bool, str]:
    """Switch Sonos back to Spotify playback via SMTC Connect or saved Sonos session URIs."""
    if smtc_spotify('play'):
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            try:
                st = read_status(ip)
                if st.get('is_spotify') and st.get('state') in ('PLAYING', 'TRANSITIONING'):
                    return True, 'smtc'
            except (OSError, urllib.error.URLError, ET.ParseError):
                pass
            time.sleep(0.35)
        if smtc_spotify('status') == 'PLAYING':
            smtc_spotify('pause')

    saved = load_spotify_session()
    for uri_key, meta_key, source_name in (('vli_uri', 'vli_meta', 'sonos-vli'), ('track_uri', 'track_meta', 'sonos-track')):
        uri = str(saved.get(uri_key) or '').strip()
        meta = str(saved.get(meta_key) or '')
        if not uri:
            continue
        body = f'<InstanceID>0</InstanceID><CurrentURI>{xml_escape(uri)}</CurrentURI><CurrentURIMetaData>{xml_escape(meta)}</CurrentURIMetaData>'
        try:
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', 'SetAVTransportURI', body, timeout=PLAY_TIMEOUT)
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', 'Play', '<InstanceID>0</InstanceID><Speed>1</Speed>', timeout=PLAY_TIMEOUT)
            return True, source_name
        except (OSError, urllib.error.URLError):
            continue
    return False, 'Select Office in Spotify Connect once, then press Play'


def _detach_spotify(ip: str, status: dict) -> None:
    """Pause active Spotify Connect cleanly so Sonos releases its cloud-queue lock before starting radio."""
    if not status.get('is_spotify'):
        return
    if status.get('state') in ('PLAYING', 'TRANSITIONING'):
        try:
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', 'Pause', '<InstanceID>0</InstanceID>', timeout=PLAY_TIMEOUT)
        except (OSError, urllib.error.URLError):
            pass
    smtc_spotify('pause')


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
            if read_mode() == 'spotify' and not status.get('is_spotify'):
                ok, detail = resume_spotify_on_sonos(ip)
                if ok:
                    write_mode('sonos')
                    status['state'] = 'PLAYING'
                    status['mode'] = 'sonos'
                    feedback(True)
                    return speaker, status
                feedback(False)
                call_api(api, token, 'POST', '/v1/notify', {'text': detail[:100], 'level': 'warn'})
                return speaker, None
            action = 'Pause' if status['state'] in ('PLAYING', 'TRANSITIONING') else 'Play'
            extra = '<Speed>1</Speed>' if action == 'Play' else ''
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', action, f'<InstanceID>0</InstanceID>{extra}')
            status['state'] = 'PAUSED_PLAYBACK' if action == 'Pause' else 'PLAYING'
            if action == 'Play':
                write_mode('sonos')
                status['mode'] = 'sonos'
        elif command == 'select-spotify':
            write_mode('spotify')
            if not status.get('is_spotify') and status['state'] in ('PLAYING', 'TRANSITIONING'):
                _soap(ip, '/MediaRenderer/AVTransport/Control',
                      'urn:schemas-upnp-org:service:AVTransport:1', 'Pause', '<InstanceID>0</InstanceID>')
                status['state'] = 'PAUSED_PLAYBACK'
            status['mode'] = 'spotify'
            call_api(api, token, 'POST', '/v1/notify', {'text': 'Spotify ready - tap Play', 'level': 'ok', 'seconds': 3})
        elif command == 'play-spotify':
            ok, detail = resume_spotify_on_sonos(ip)
            if ok:
                write_mode('sonos')
                status['state'] = 'PLAYING'
                status['mode'] = 'sonos'
                feedback(True)
                return speaker, status
            feedback(False)
            call_api(api, token, 'POST', '/v1/notify', {'text': detail[:100], 'level': 'warn'})
            return speaker, None
        elif command in ('next', 'previous'):
            action = 'Next' if command == 'next' else 'Previous'
            _soap(ip, '/MediaRenderer/AVTransport/Control',
                  'urn:schemas-upnp-org:service:AVTransport:1', action, '<InstanceID>0</InstanceID>')
        elif command == 'play-favorite':
            _detach_spotify(ip, status)
            write_mode('sonos')
            matched = play_favorite(
                ip,
                name=str(args.get('name') or ''),
                uri=str(args.get('uri') or ''),
                res_md=str(args.get('res_md') or ''),
                fallback_url=str(args.get('fallback_url') or ''),
            )
            status['state'] = 'PLAYING'
            status['title'] = matched.get('title') or str(args.get('name') or '')
            status['artist'] = 'Live radio'
            status['mode'] = 'sonos'
        elif command == 'play-radio':
            _detach_spotify(ip, status)
            write_mode('sonos')
            title = str(args.get('title') or 'Online Radio')
            play_radio(ip, url=str(args.get('url') or ''), title=title, art_url=str(args.get('art_url') or ''))
            status['state'] = 'PLAYING'
            status['title'] = title
            status['artist'] = 'Live radio'
            status['mode'] = 'sonos'
        else:
            feedback(False)
            call_api(api, token, 'POST', '/v1/notify', {'text': f'Unknown {plugin_id} command: {command}'[:100], 'level': 'warn'})
            return speaker, None
        feedback(True)
        return speaker, status
    except (OSError, urllib.error.URLError, ValueError, ET.ParseError) as exc:
        feedback(False)
        call_api(api, token, 'POST', '/v1/notify', {'text': f'Sonos error: {str(exc)[:80]}', 'level': 'error'})
        return speaker, None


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
            f'{plugin_id}.title': str(status.get('title') or '')[:60],
            f'{plugin_id}.artist': str(status.get('artist') or '')[:60],
            f'{plugin_id}.mode': str(status.get('mode') or read_mode()),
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
