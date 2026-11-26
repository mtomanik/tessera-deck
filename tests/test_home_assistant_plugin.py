"""Tests for enhanced Home Assistant smart-home plugin commands and brightness/state reporting."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_ha():
    spec = importlib.util.spec_from_file_location('ha_plugin_main', ROOT / 'plugins' / 'home-assistant' / 'main.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class HomeAssistantPluginTests(unittest.TestCase):
    def test_states_reports_light_brightness_and_lights_on_counter(self):
        ha = load_ha()
        ha.PLUGIN = 'home-assistant'
        ha.HOME = 'http://192.168.188.74:8123'
        ha.HOME_TOKEN = 'tok'
        ha.ENTITIES = ['light.obyvacka', 'light.pracovna', 'sensor.temp']

        def fake_home(method, path, data=None):
            if path.endswith('light.obyvacka'):
                return {'state': 'on', 'attributes': {'brightness': 128}}
            if path.endswith('light.pracovna'):
                return {'state': 'off', 'attributes': {}}
            return {'state': '22.4', 'attributes': {'unit_of_measurement': 'C'}}

        with patch.object(ha, 'home', side_effect=fake_home):
            vals = ha.states()
        self.assertEqual(vals['home-assistant.light.obyvacka'], 'on')
        self.assertEqual(vals['home-assistant.light.obyvacka.bri'], '50%')
        self.assertEqual(vals['home-assistant.light.pracovna.bri'], '0%')
        self.assertEqual(vals['home-assistant.sensor.temp'], '22.4 C')
        self.assertEqual(vals['home-assistant.lights_on'], '1/2')

    def test_run_toggle_turn_on_off_brightness_and_call(self):
        ha = load_ha()
        with patch.object(ha, 'home') as call:
            ha.run('toggle', {'entity': 'light.obyvacka'})
            call.assert_called_with('POST', '/api/services/homeassistant/toggle', {'entity_id': 'light.obyvacka'})

            ha.run('turn-off', {'entity': 'light.obyvacka, light.kuchyna'})
            call.assert_called_with('POST', '/api/services/homeassistant/turn_off', {'entity_id': ['light.obyvacka', 'light.kuchyna']})

            ha.run('brightness-up', {'entity': 'light.pracovna', 'step': 20})
            call.assert_called_with('POST', '/api/services/light/turn_on', {'entity_id': 'light.pracovna', 'brightness_step_pct': 20})

            ha.run('brightness-down', {'entity': 'light.pracovna', 'step': 15})
            call.assert_called_with('POST', '/api/services/light/turn_on', {'entity_id': 'light.pracovna', 'brightness_step_pct': -15})

            ha.run('set-brightness', {'entity': 'light.pracovna', 'level': 35, 'color_temp_kelvin': 2700})
            call.assert_called_with('POST', '/api/services/light/turn_on', {'entity_id': 'light.pracovna', 'brightness_pct': 35, 'color_temp_kelvin': 2700})

            ha.run('call', {'service': 'scene.turn_on', 'entity': 'scene.vecer'})
            call.assert_called_with('POST', '/api/services/scene/turn_on', {'entity_id': 'scene.vecer'})

            with self.assertRaises(ValueError):
                ha.run('unknown', {'entity': 'light.pracovna'})

    def test_manifest_includes_feedback_permission(self):
        manifest = json.loads((ROOT / 'plugins' / 'home-assistant' / 'plugin.json').read_text(encoding='utf-8'))
        self.assertEqual(set(manifest['permissions']), {'vars', 'events', 'feedback'})


if __name__ == '__main__':
    unittest.main()
