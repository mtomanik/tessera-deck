"""Tests for Sonos LAN mixer fader, zone topology parsing, config validation and Sonos plugin."""
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
import cockpit  # noqa: E402
import config_check  # noqa: E402
import plugins  # noqa: E402
import sonos_audio  # noqa: E402
import host_support  # noqa: E402

ZONE_STATE_XML = '''
<ZoneGroupState>
  <ZoneGroups>
    <ZoneGroup Coordinator="RINCON_38420B90E79401400" ID="RINCON_38420B90E79401400:1">
      <ZoneGroupMember ZoneName="Office" UUID="RINCON_38420B90E79401400" Location="http://192.168.188.59:1400/xml/device_description.xml" ChannelMapSet="RINCON_38420B90E79401400:RF,RF;RINCON_38420B9169E801400:LF,LF"/>
      <ZoneGroupMember ZoneName="Office" UUID="RINCON_38420B9169E801400" Location="http://192.168.188.65:1400/xml/device_description.xml" Invisible="1"/>
    </ZoneGroup>
  </ZoneGroups>
</ZoneGroupState>
'''


class SonosAudioTests(unittest.TestCase):
    def setUp(self):
        sonos_audio._cache.clear()

    def test_zone_group_state_picks_visible_coordinator_and_skips_bonded_slave(self):
        groups = sonos_audio.parse_zone_group_state(ZONE_STATE_XML)
        self.assertEqual(groups, [{'ip': '192.168.188.59', 'name': 'Office', 'uuid': 'RINCON_38420B90E79401400'}])

    def test_check_setting_accepts_valid_and_rejects_bad_configs(self):
        sonos_audio.check_setting({'enabled': True, 'host': '192.168.188.59'})
        sonos_audio.check_setting({'enabled': False, 'host': ''})
        for bad in ({'enabled': 'yes'}, {'host': 'http://bad/path'}, {'extra': 1}, 'on'):
            with self.assertRaises(ValueError, msg=repr(bad)):
                sonos_audio.check_setting(bad)
        cfg = json.loads((ROOT / 'host/profiles.default.json').read_text(encoding='utf-8'))
        config_check.validate_config(dict(cfg, panel={'sonos': {'enabled': True, 'host': '192.168.188.59'}}))

    def test_faders_volume_and_mute_control_with_fallback(self):
        with patch.object(sonos_audio, 'coordinators', return_value=[{'ip': '192.168.188.59', 'name': 'Office', 'uuid': 'u'}]), \
                patch.object(sonos_audio, 'read_volume', return_value=(18, False)):
            faders = sonos_audio.faders({'enabled': True, 'host': '192.168.188.59'})
        self.assertEqual(faders, [{'id': 'sonos:192.168.188.59', 'name': 'Office', 'level': 18, 'muted': False, 'color': sonos_audio.COLOR}])
        self.assertEqual(sonos_audio.faders({'enabled': False}), [])

        with patch.object(sonos_audio, '_soap') as soap:
            sonos_audio.set_volume('sonos:192.168.188.59', 150)
            self.assertIn('<DesiredVolume>100</DesiredVolume>', soap.call_args.args[4])
            self.assertEqual(soap.call_args.args[3], 'SetGroupVolume')

        with patch.object(sonos_audio, '_soap', side_effect=[OSError('500'), ET.Element('ok')]) as soap:
            sonos_audio.set_volume('sonos:192.168.188.59', 22)
            self.assertEqual(soap.call_args_list[1].args[3], 'SetVolume')

        with patch.object(sonos_audio, 'read_volume', return_value=(18, False)), \
                patch.object(sonos_audio, '_soap') as soap:
            sonos_audio.toggle_mute('sonos:192.168.188.59')
            self.assertIn('<DesiredMute>1</DesiredMute>', soap.call_args.args[4])

    def test_cockpit_read_mixer_and_daemon_route_sonos_faders(self):
        local = [
            {'id': 'speaker', 'name': 'Master', 'level': 60, 'muted': False, 'color': '#58E09B'},
            {'id': 'app:steam.exe', 'name': 'Steam', 'level': 50, 'muted': False, 'color': '#B388FF'},
            {'id': 'mic', 'name': 'Mic', 'level': 70, 'muted': False, 'mic': True, 'color': '#4DD0E1'},
        ]
        sonos_fader = [{'id': 'sonos:192.168.188.59', 'name': 'Office', 'level': 14, 'muted': False, 'color': '#FFA726'}]
        with patch('system_audio.read_mixer', return_value=local), \
                patch.object(sonos_audio, 'faders', return_value=sonos_fader):
            mixed = cockpit.read_mixer(None, True, None, {'enabled': True, 'host': '192.168.188.59'})
        self.assertEqual([item['id'] for item in mixed], ['speaker', 'sonos:192.168.188.59', 'app:steam.exe', 'mic'])

        daemon = host_support.test_daemon()
        with patch('tesserad.control_audio') as win_audio, \
                patch.object(sonos_audio, 'set_volume') as s_vol, \
                patch.object(sonos_audio, 'toggle_mute') as s_mute:
            daemon.handle_job(('fader', 'sonos:192.168.188.59', 25))
            daemon.handle_job(('mute', 'sonos:192.168.188.59'))
        s_vol.assert_called_once_with('sonos:192.168.188.59', 25)
        s_mute.assert_called_once_with('sonos:192.168.188.59')
        win_audio.assert_not_called()

    def test_sonos_plugin_manifest_loads(self):
        manifest = plugins.load_manifest(ROOT / 'plugins' / 'sonos')
        self.assertEqual(manifest.id, 'sonos')
        self.assertEqual(manifest.permissions, frozenset({'vars', 'events', 'notify', 'feedback'}))

    def test_parse_duration_and_didl_and_now_playing_spotify_and_radio(self):
        self.assertEqual(sonos_audio.parse_duration('0:03:25'), 205.0)
        self.assertEqual(sonos_audio.parse_duration('04:10'), 250.0)
        self.assertEqual(sonos_audio.parse_duration('NOT_IMPLEMENTED'), 0.0)

        didl_track = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<item><dc:title>Midnight City</dc:title><dc:creator>M83</dc:creator>'
            '<upnp:album>Hurry Up</upnp:album>'
            '<upnp:albumArtURI>https://i.scdn.co/image/abc</upnp:albumArtURI></item></DIDL-Lite>'
        )
        t_xml = ET.fromstring('<r><CurrentTransportState>PLAYING</CurrentTransportState></r>')
        p_xml = ET.fromstring(f'<r><RelTime>0:01:00</RelTime><TrackDuration>0:04:00</TrackDuration><TrackMetaData>{sonos_audio.xml_escape(didl_track)}</TrackMetaData></r>')
        m_xml = ET.fromstring('<r><CurrentURIMetaData></CurrentURIMetaData></r>')
        with patch.object(sonos_audio, '_soap', side_effect=[t_xml, p_xml, m_xml]), \
                patch.object(sonos_audio, 'read_volume', return_value=(16, False)):
            info = sonos_audio.read_now_playing('192.168.188.59', 'Office')
        self.assertEqual((info['title'], info['artist'], info['position'], info['duration'], info['album_art']),
                         ('Midnight City', 'M83', 60.0, 240.0, 'https://i.scdn.co/image/abc'))

        didl_radio = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/">'
            '<item><r:streamContent>Moderat - Bad Kingdom</r:streamContent>'
            '<upnp:albumArtURI>/getaa?s=1&amp;u=x</upnp:albumArtURI></item></DIDL-Lite>'
        )
        didl_station = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<item><dc:title>Rtvs radio fm</dc:title></item></DIDL-Lite>'
        )
        t2 = ET.fromstring('<r><CurrentTransportState>PLAYING</CurrentTransportState></r>')
        p2 = ET.fromstring(f'<r><RelTime>0:00:10</RelTime><TrackDuration>0:00:00</TrackDuration><TrackMetaData>{sonos_audio.xml_escape(didl_radio)}</TrackMetaData></r>')
        m2 = ET.fromstring(f'<r><CurrentURIMetaData>{sonos_audio.xml_escape(didl_station)}</CurrentURIMetaData></r>')
        with patch.object(sonos_audio, '_soap', side_effect=[t2, p2, m2]), \
                patch.object(sonos_audio, 'read_volume', return_value=(12, True)):
            radio = sonos_audio.read_now_playing('192.168.188.59', 'Office')
        self.assertEqual((radio['title'], radio['artist'], radio['source'], radio['album_art'], radio['muted']),
                         ('Bad Kingdom', 'Moderat', 'Rtvs radio fm', 'http://192.168.188.59:1400/getaa?s=1&u=x', True))

    def test_browse_favorites_play_favorite_and_play_stream(self):
        didl_favs = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/">'
            '<item><dc:title>Empty Item</dc:title></item>'
            '<item><dc:title>Rtvs radio fm</dc:title>'
            '<res>x-sonosapi-stream:s20225?sid=333&amp;flags=8232&amp;sn=3</res>'
            '<upnp:albumArtURI>https://cdn.example/fm.png</upnp:albumArtURI>'
            '<r:resMD>&lt;DIDL&gt;meta&lt;/DIDL&gt;</r:resMD>'
            '<r:description>TuneIn Station</r:description></item>'
            '</DIDL-Lite>'
        )
        browse_xml = ET.fromstring(f'<r><Result>{sonos_audio.xml_escape(didl_favs)}</Result></r>')
        with patch.object(sonos_audio, '_soap', side_effect=[browse_xml, ET.Element('ok'), ET.Element('ok')]) as soap:
            matched = sonos_audio.play_favorite('192.168.188.59', name='radio fm')
        self.assertEqual(matched['title'], 'Rtvs radio fm')
        self.assertEqual(soap.call_args_list[1].args[3], 'SetAVTransportURI')
        self.assertIn('x-sonosapi-stream:s20225', soap.call_args_list[1].args[4])
        self.assertEqual(soap.call_args_list[2].args[3], 'Play')

        with patch.object(sonos_audio, '_soap', return_value=browse_xml):
            with self.assertRaises(OSError):
                sonos_audio.play_favorite('192.168.188.59', name='Nonexistent Station')

        with patch.object(sonos_audio, '_soap') as soap:
            sonos_audio.play_stream('192.168.188.59', 'https://icecast.stv.livebox.sk/fm_128.mp3', 'Radio_FM')
        self.assertEqual(soap.call_args_list[0].args[3], 'SetAVTransportURI')
        self.assertIn('x-rincon-mp3radio://icecast.stv.livebox.sk/fm_128.mp3', soap.call_args_list[0].args[4])
        self.assertIn('Radio_FM', soap.call_args_list[0].args[4])
        self.assertEqual(soap.call_args_list[1].args[3], 'Play')

        with self.assertRaises(ValueError):
            sonos_audio.play_stream('192.168.188.59', 'file:///bad.mp3', 'Bad')

    def test_needs_state_and_poll_and_plugin_commands(self):
        cfg = json.loads((ROOT / 'host/profiles.default.json').read_text(encoding='utf-8'))
        sonos_audio._usage = (None, False)
        self.assertFalse(sonos_audio.needs_state(cfg))
        self.assertEqual(sonos_audio.poll(cfg), sonos_audio.EMPTY_STATE)

        cfg_sonos = json.loads((ROOT / 'host/profiles.default.json').read_text(encoding='utf-8'))
        cfg_sonos['panel'] = {'sonos': {'enabled': True, 'host': '192.168.188.59'}}
        cfg_sonos['profiles']['Sonos'] = {'pages': {'main': [{'id': 1, 'span': 3, 'live': 'sonos_media', 'label': 'Sonos', 'icon': 'lc:e122', 'color': '#1DB954', 'actions': []}]}}
        sonos_audio._usage = (None, False)
        self.assertTrue(sonos_audio.needs_state(cfg_sonos))
        fake_np = {'room': 'Office', 'ip': '192.168.188.59', 'state': 'PLAYING', 'title': 'Song', 'artist': 'Band',
                   'source': 'Spotify', 'position': 30.0, 'duration': 120.0, 'album_art': 'https://img/a.jpg', 'volume': 20, 'muted': False}
        with patch.object(sonos_audio, 'coordinators', return_value=[{'ip': '192.168.188.59', 'name': 'Office', 'uuid': 'u'}]), \
                patch.object(sonos_audio, 'read_now_playing', return_value=fake_np):
            polled = sonos_audio.poll(cfg_sonos)
        self.assertEqual(polled['sonos:title'], 'Song')
        self.assertTrue(polled['sonos_playing'])
        self.assertEqual(polled['sonos_art'], 'https://img/a.jpg')

        import importlib.util
        spec = importlib.util.spec_from_file_location('sonos_plugin_main', ROOT / 'plugins' / 'sonos' / 'main.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with patch.object(mod, 'call_api'), \
                patch.object(mod, 'read_status', return_value={'volume': 15, 'muted': False, 'state': 'STOPPED', 'title': '', 'artist': ''}), \
                patch.object(mod, 'play_favorite', return_value={'title': 'Europa 2', 'uri': 'u', 'res_md': ''}) as pf:
            spk, st = mod.handle_command('http://x', 'tok', 'sonos', {}, {'command': 'play-favorite', 'args': {'name': 'Europa 2'}, 'button': 16}, ('192.168.188.59', 'Office'))
        pf.assert_called_once()
        self.assertEqual((spk, st['title'], st['state']), (('192.168.188.59', 'Office'), 'Europa 2', 'PLAYING'))

        with patch.object(mod, 'call_api'), \
                patch.object(mod, 'read_status', return_value={'volume': 15, 'muted': False, 'state': 'STOPPED', 'title': '', 'artist': '', 'is_spotify': False}), \
                patch.object(mod, 'play_radio') as pr, \
                patch.object(mod, 'write_mode') as wm:
            _, st2 = mod.handle_command('http://x', 'tok', 'sonos', {}, {'command': 'play-radio', 'args': {'url': 'https://s/a.mp3', 'title': 'FM', 'art_url': 'https://cdn.example/fm.png'}, 'button': 13}, ('192.168.188.59', 'Office'))
        pr.assert_called_once_with('192.168.188.59', url='https://s/a.mp3', title='FM', art_url='https://cdn.example/fm.png')
        wm.assert_called_with('sonos')
        self.assertEqual(st2['title'], 'FM')

    def test_spotify_select_play_pause_and_resume_fallback(self):
        import importlib.util
        import tempfile
        spec = importlib.util.spec_from_file_location('sonos_plugin_main', ROOT / 'plugins' / 'sonos' / 'main.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            sess_path = Path(tmp) / 'sonos-spotify.local.json'
            mode_path = Path(tmp) / 'sonos-mode.local.json'
            with patch.object(mod, 'SPOTIFY_SESSION_PATH', sess_path), \
                    patch.object(mod, 'SONOS_MODE_PATH', mode_path):
                mod.save_spotify_session('x-sonos-vli:RINCON_1:2,spotify:abc', '<meta/>', 'x-sonos-spotify:spotify:track:123', '<tmeta/>', 'Track', 'Artist')
                loaded = mod.load_spotify_session(sess_path)
                self.assertEqual(loaded['track_uri'], 'x-sonos-spotify:spotify:track:123')

                mod.write_mode('spotify', mode_path)
                self.assertEqual(mod.read_mode(mode_path, now=time.time()), 'spotify')

        # select-spotify pauses playing online radio, arms spotify mode, and notifies
        with patch.object(mod, 'call_api') as api_mock, \
                patch.object(mod, 'read_status', return_value={'volume': 15, 'muted': False, 'state': 'PLAYING', 'title': 'Radio_FM', 'artist': 'Live radio', 'is_spotify': False}), \
                patch.object(mod, 'write_mode') as wm, \
                patch.object(mod, '_soap') as soap:
            _, st = mod.handle_command('http://x', 'tok', 'sonos', {}, {'command': 'select-spotify', 'args': {}, 'button': 6}, ('192.168.188.59', 'Office'))
        wm.assert_called_once_with('spotify')
        self.assertEqual(soap.call_args.args[3], 'Pause')
        self.assertEqual(st['mode'], 'spotify')
        self.assertTrue(any('/v1/notify' in c.args[3] for c in api_mock.call_args_list))

        # play-pause when spotify mode is armed resumes Spotify on Sonos and resets mode to sonos
        with patch.object(mod, 'call_api'), \
                patch.object(mod, 'read_status', return_value={'volume': 15, 'muted': False, 'state': 'PAUSED_PLAYBACK', 'title': 'Radio_FM', 'artist': 'Live radio', 'is_spotify': False}), \
                patch.object(mod, 'read_mode', return_value='spotify'), \
                patch.object(mod, 'write_mode') as wm2, \
                patch.object(mod, 'resume_spotify_on_sonos', return_value=(True, 'smtc')) as res:
            _, st_play = mod.handle_command('http://x', 'tok', 'sonos', {}, {'command': 'play-pause', 'args': {}, 'button': 8}, ('192.168.188.59', 'Office'))
        res.assert_called_once_with('192.168.188.59')
        wm2.assert_called_with('sonos')
        self.assertEqual((st_play['state'], st_play['mode']), ('PLAYING', 'sonos'))

        # resume_spotify_on_sonos falls back from SMTC -> VLI -> saved Sonos track URI
        with patch.object(mod, 'smtc_spotify', side_effect=[True, 'PLAYING', True]), \
                patch.object(mod, 'read_status', return_value={'is_spotify': False, 'state': 'PAUSED_PLAYBACK'}), \
                patch.object(mod.time, 'sleep'), \
                patch.object(mod, 'load_spotify_session', return_value={'vli_uri': 'x-sonos-vli:1', 'vli_meta': '', 'track_uri': 'x-sonos-spotify:spotify:track:1', 'track_meta': '<m/>'}), \
                patch.object(mod, '_soap', side_effect=[OSError('500'), ET.Element('ok'), ET.Element('ok')]) as soap:
            ok, src = mod.resume_spotify_on_sonos('192.168.188.59', wait_seconds=0.1)
        self.assertTrue(ok)
        self.assertEqual(src, 'sonos-track')
        self.assertIn('x-sonos-spotify:spotify:track:1', soap.call_args_list[1].args[4])

        # play-spotify handles failure with warning notification and False feedback
        with patch.object(mod, 'call_api') as api_mock, \
                patch.object(mod, 'read_status', return_value={'volume': 15, 'muted': False, 'state': 'PAUSED_PLAYBACK', 'title': '', 'artist': '', 'is_spotify': False}), \
                patch.object(mod, 'resume_spotify_on_sonos', return_value=(False, 'Select Office in Spotify Connect once, then press Play')):
            _, st_fail = mod.handle_command('http://x', 'tok', 'sonos', {}, {'command': 'play-spotify', 'args': {}, 'button': 6}, ('192.168.188.59', 'Office'))
        self.assertIsNone(st_fail)
        self.assertIn({'button': 6, 'ok': False}, [c.args[4] for c in api_mock.call_args_list if c.args[3] == '/v1/feedback'])

    def test_play_favorite_signature_priority_and_fallback_stream_in_host_and_plugin(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('sonos_plugin_main', ROOT / 'plugins' / 'sonos' / 'main.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        mixed_favs = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/">'
            '<item><dc:title>Rtvs radio fm</dc:title>'
            '<res>x-sonosapi-stream:s20225?sid=333&amp;flags=8232&amp;sn=3</res>'
            '<r:resMD>&lt;DIDL&gt;old&lt;/DIDL&gt;</r:resMD>'
            '<r:description>TuneIn (New) Station</r:description></item>'
            '<item><dc:title>Radio_FM</dc:title>'
            '<res>x-sonosapi-stream:tunein%3a200389?sid=303&amp;flags=8232&amp;sn=1</res>'
            '<r:resMD>&lt;DIDL&gt;new&lt;/DIDL&gt;</r:resMD>'
            '<r:description>Sonos Radio Station</r:description></item>'
            '</DIDL-Lite>'
        )
        browse_mixed = ET.fromstring(f'<r><Result>{sonos_audio.xml_escape(mixed_favs)}</Result></r>')

        for target_mod in (sonos_audio, mod):
            with patch.object(target_mod, '_soap', side_effect=[browse_mixed, ET.Element('ok'), ET.Element('ok')]) as soap:
                picked = target_mod.play_favorite('192.168.188.59', name='radio', fallback_url='https://icecast.stv.livebox.sk/fm_128.mp3')
            self.assertEqual(picked['title'], 'Radio_FM')
            self.assertIn('sid=303', soap.call_args_list[1].args[4])

            with patch.object(target_mod, '_soap', side_effect=[
                browse_mixed,
                OSError('Sonos HTTP 500'),
                OSError('Sonos HTTP 500'),
                ET.Element('ok'),
                ET.Element('ok'),
            ]) as soap:
                fb = target_mod.play_favorite('192.168.188.59', name='radio', fallback_url='https://icecast.stv.livebox.sk/fm_128.mp3')
            self.assertEqual(fb['uri'], 'https://icecast.stv.livebox.sk/fm_128.mp3')
            self.assertIn('x-rincon-mp3radio://icecast.stv.livebox.sk/fm_128.mp3', soap.call_args_list[3].args[4])

    def test_play_favorite_uses_play_timeout_and_detaches_spotify_and_keeps_speaker(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('sonos_plugin_main', ROOT / 'plugins' / 'sonos' / 'main.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._fav_cache.clear()

        didl = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<item><dc:title>Radio_FM</dc:title><res>x-sonosapi-stream:tunein%3a200389?sid=303</res></item>'
            '</DIDL-Lite>'
        )
        browse_res = ET.fromstring(f'<r><Result>{sonos_audio.xml_escape(didl)}</Result></r>')
        with patch.object(mod, '_soap', side_effect=[browse_res, ET.Element('ok'), ET.Element('ok')]) as soap:
            mod.play_favorite('192.168.188.59', name='Radio_FM')
        self.assertGreaterEqual(soap.call_args_list[1].kwargs.get('timeout', 0), 8.0)
        self.assertGreaterEqual(soap.call_args_list[2].kwargs.get('timeout', 0), 8.0)

        with patch.object(sonos_audio, '_soap', side_effect=[ET.Element('ok'), ET.Element('ok')]) as h_soap:
            sonos_audio.play_stream('192.168.188.59', 'http://icecast.stv.livebox.sk/fm_128.mp3', 'Radio_FM', art_url='https://cdn.example/fm.png')
        self.assertGreaterEqual(h_soap.call_args_list[0].kwargs.get('timeout', 0), 8.0)
        self.assertGreaterEqual(h_soap.call_args_list[1].kwargs.get('timeout', 0), 8.0)
        self.assertIn('albumArtURI&gt;https://cdn.example/fm.png&lt;/upnp:albumArtURI', h_soap.call_args_list[0].args[4])

        with patch.object(mod, '_soap', side_effect=[ET.Element('ok'), ET.Element('ok')]) as p_soap:
            mod.play_radio('192.168.188.59', 'http://rozhlas.stream/vltava_mp3_128.mp3', 'CRo 3 Vltava', art_url='https://cdn.example/vltava.png')
        self.assertIn('x-rincon-mp3radio://rozhlas.stream/vltava_mp3_128.mp3', p_soap.call_args_list[0].args[4])
        self.assertIn('https://cdn.example/vltava.png', p_soap.call_args_list[0].args[4])

        # Switching from Spotify Connect to radio detaches Spotify cleanly first and keeps speaker on timeout
        with patch.object(mod, 'call_api'), \
                patch.object(mod, 'read_status', return_value={'volume': 10, 'muted': False, 'state': 'PLAYING', 'title': 'Song', 'artist': 'Artist', 'is_spotify': True}), \
                patch.object(mod, '_soap', return_value=ET.Element('ok')) as pause_soap, \
                patch.object(mod, 'smtc_spotify') as smtc, \
                patch.object(mod, 'play_favorite', side_effect=OSError('timed out')):
            spk, st = mod.handle_command('http://x', 'tok', 'sonos', {}, {'command': 'play-favorite', 'args': {'name': 'Radio_FM'}, 'button': 13}, ('192.168.188.59', 'Office'))
        pause_soap.assert_called_once()
        self.assertEqual(pause_soap.call_args.args[3], 'Pause')
        smtc.assert_called_once_with('pause')
        self.assertEqual(spk, ('192.168.188.59', 'Office'))
        self.assertIsNone(st)


if __name__ == '__main__':
    unittest.main()
