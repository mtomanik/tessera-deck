"""Tests for Sonos LAN mixer fader, zone topology parsing, config validation and Sonos plugin."""
import json
from pathlib import Path
import sys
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


if __name__ == '__main__':
    unittest.main()
