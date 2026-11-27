"""Wide keys: a key two or three slots wide can show the music that plays or a timer's countdown."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from datetime import datetime
import tesserad as deck
import widgets
from host_support import HostCase

CONFIG = json.loads((Path(__file__).resolve().parents[1] / 'host/profiles.default.json').read_text(encoding='utf-8'))


def page(*buttons):
    config = copy.deepcopy(CONFIG)
    config['profiles']['main']['pages']['wide'] = [dict({'label': 'K', 'icon': 'ok', 'color': '#35D07F', 'actions': []}, **b) for b in buttons]
    return config


class ValidationTests(unittest.TestCase):
    def test_a_wide_key_needs_free_slots_to_its_right_on_the_same_row(self):
        deck.validate_config(page({'id': 1, 'span': 3, 'live': 'media'}, {'id': 4}))
        for bad in (page({'id': 1, 'span': 3}, {'id': 3}),            # a key sits in a covered slot
                    page({'id': 5, 'span': 3}),                        # runs off the end of the row
                    page({'id': 6, 'span': 2}),
                    page({'id': 1, 'span': 4}), page({'id': 1, 'span': 'wide'}),
                    page({'id': 1, 'span': 1, 'live': 'media'}),      # live needs room
                    page({'id': 1, 'span': 2, 'live': 'weather'}), page({'id': 1, 'span': 2, 'live': 'timer:bad name'})):
            with self.assertRaises(ValueError, msg=str(bad['profiles']['main']['pages']['wide'])):
                deck.validate_config(bad)

    def test_a_timer_key_is_valid(self):
        deck.validate_config(page({'id': 1, 'span': 2, 'live': 'timer:pomodoro'}))

    def test_sonos_live_keys_require_wide_span(self):
        for kind in ('sonos_media', 'sonos_volume', 'sonos_transport'):
            deck.validate_config(page({'id': 1, 'span': 2, 'live': kind}))
            with self.assertRaises(ValueError):
                deck.validate_config(page({'id': 1, 'span': 1, 'live': kind}))


class ContentTests(HostCase):
    def test_a_media_key_shows_title_artist_and_progress(self):
        daemon = self.daemon(page({'id': 1, 'span': 3, 'live': 'media', 'icon': 'play'}))
        daemon.profile, daemon.page = 'main', 'wide'
        daemon.pc._values.update(title='Midnight City', artist='M83', status='PLAYING', position=61.0, duration=244.0)
        entry = daemon.current_buttons()[0]
        self.assertEqual((entry['span'], entry['label'], entry['sub'], entry['progress']), (3, 'Midnight City', 'M83', 25))
        daemon.pc._values.update(title='', artist='', status='', duration=0.0)
        entry = daemon.current_buttons()[0]
        self.assertEqual(entry['label'], 'No music')
        self.assertNotIn('progress', entry)

    def test_a_live_label_with_a_tab_is_shown_and_pressed_with_a_space(self):
        """A calendar SUMMARY or a media title may hold a tab: the press reports the label the panel showed."""
        daemon = self.daemon(page({'id': 1, 'span': 3, 'live': 'media', 'icon': 'play'}))
        daemon.profile, daemon.page = 'main', 'wide'
        daemon.pc._values.update(title='Team\tsync', artist='M83', status='PLAYING', duration=0.0)
        self.assertEqual(daemon.current_buttons()[0]['label'], 'Team sync')
        daemon.start_press = Mock()
        daemon.handle_job(('press', 1, 'Team sync'))
        daemon.start_press.assert_called_once_with(1, hold=False)

    def test_a_timer_key_shows_the_time_left_as_a_ring(self):
        daemon = self.daemon(page({'id': 1, 'span': 2, 'live': 'timer:pomodoro'}))
        daemon.profile, daemon.page = 'main', 'wide'
        daemon.live.apply_timer({'type': 'timer', 'name': 'pomodoro', 'op': 'start', 'seconds': 100})
        entry = daemon.current_buttons()[0]
        self.assertTrue(entry['ring'])
        self.assertGreaterEqual(entry['progress'], 99)
        self.assertEqual(entry['label'], '01:40')
        self.assertIn('pomodoro', entry['sub'])

    def test_an_ordinary_key_gets_none_of_the_wide_fields(self):
        daemon = self.daemon(page({'id': 1}))
        daemon.profile, daemon.page = 'main', 'wide'
        entry = daemon.current_buttons()[0]
        self.assertFalse({'span', 'sub', 'progress', 'ring'} & set(entry))

    def test_sonos_live_keys_show_media_volume_transport_and_cached_art(self):
        cfg = page(
            {'id': 1, 'span': 3, 'live': 'sonos_media', 'icon': 'lc:e122'},
            {'id': 4, 'span': 2, 'live': 'sonos_volume', 'icon': 'lc:e1ab'},
            {'id': 8, 'span': 2, 'live': 'sonos_transport', 'icon': 'lc:e13c'},
        )
        daemon = self.daemon(cfg)
        daemon.profile, daemon.page = 'main', 'wide'
        daemon.sonos_art_cache['https://img/cover.jpg'] = 'im:0123456789ab'
        daemon.pc._values.update({
            'sonos:room': 'Office',
            'sonos:title': 'Bad Kingdom',
            'sonos:artist': 'Moderat',
            'sonos:source': 'Spotify',
            'sonos:volume': 24,
            'sonos_muted': True,
            'sonos_playing': True,
            'sonos_position': 60.0,
            'sonos_duration': 240.0,
            'sonos_art': 'https://img/cover.jpg',
        })
        by_id = {b['id']: b for b in daemon.current_buttons()}
        media_btn, vol_btn, tr_btn = by_id[1], by_id[4], by_id[8]
        self.assertEqual((media_btn['label'], media_btn['sub'], media_btn['progress'], media_btn['icon']),
                         ('Bad Kingdom', 'Moderat · Office', 25, 'im:0123456789ab'))
        self.assertEqual((vol_btn['label'], vol_btn['sub'], vol_btn['progress'], vol_btn['icon']),
                         ('Muted', 'Office · Sonos', 24, 'lc:e1ac'))
        self.assertEqual((tr_btn['label'], tr_btn['sub'], tr_btn['icon']),
                         ('Pause', 'Playing · Office', 'lc:e12e'))

        daemon.pc._values.update({
            'sonos:room': 'Office',
            'sonos:title': 'Radio_FM',
            'sonos_playing': False,
            'sonos_mode': 'spotify',
            'sonos_is_spotify': False,
        })
        by_id = {b['id']: b for b in daemon.current_buttons()}
        self.assertEqual((by_id[1]['label'], by_id[1]['sub']), ('Spotify', 'Tap Play · Office'))
        self.assertEqual((by_id[8]['label'], by_id[8]['sub'], by_id[8]['icon']), ('Play', 'Spotify · Office', 'lc:e13c'))


class WidgetTests(HostCase):
    def test_every_widget_is_a_valid_live_kind(self):
        for kind in widgets.WIDGETS:
            deck.validate_config(page({'id': 1, 'span': 2, 'live': kind}))

    def test_the_clock_shows_the_time_the_date_and_how_far_the_day_is(self):
        entry = widgets.content('clock', datetime(2026, 11, 10, 12, 0, 0), {}, {}, {})
        self.assertEqual((entry['label'], entry['sub'], entry['progress']), ('12:00', 'Tuesday 10 Nov', 50))

    def test_readings_fill_the_bar_and_a_missing_reading_says_so(self):
        entry = widgets.content('cpu', datetime.now(), {'cpu_load': 41.6, 'cpu_temp': 63.2, 'cpu_clock': 4200}, {}, {})
        self.assertEqual((entry['label'], entry['sub'], entry['progress']), ('CPU 42%', '63 °C · 4.2 GHz', 42))
        self.assertEqual(widgets.content('gpu', datetime.now(), {}, {}, {}), {'label': 'GPU', 'sub': 'No reading'})
        self.assertEqual(widgets.content('network', datetime.now(), {'net_down': 3 * 1024 * 1024, 'net_up': 512}, {}, {}),
                         {'label': '3.0 MB/s', 'sub': 'Up 512 B/s'})

    def test_volume_and_agents(self):
        entry = widgets.content('volume', datetime.now(), {}, {'volume': 40, 'speaker_muted': True, 'mic_muted': False}, {})
        self.assertEqual((entry['label'], entry['sub'], entry['progress']), ('Muted', 'Volume · mic on', 40))
        agents = {'Claude Code': 'waiting', 'Codex': 'working', 'ZCode': 'idle'}
        self.assertEqual(widgets.content('agents', datetime.now(), {}, {}, agents), {'label': '1 waiting for you', 'sub': 'Claude Code'})
        self.assertEqual(widgets.content('agents', datetime.now(), {}, {}, {})['label'], 'Agents idle')

    def test_a_widget_key_reaches_the_panel_with_its_text(self):
        daemon = self.daemon(page({'id': 1, 'span': 2, 'live': 'ram'}))
        daemon.profile, daemon.page = 'main', 'wide'
        daemon.stats.raw = {'ram': 61.0}
        entry = daemon.current_buttons()[0]
        self.assertEqual((entry['span'], entry['label'], entry['progress']), (2, 'RAM 61%', 61))


if __name__ == '__main__':
    unittest.main()
