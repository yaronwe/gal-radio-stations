"""python3 -m unittest discover tools"""
import argparse
import copy
import datetime
import pathlib
import unittest
from unittest import mock

import check_stations as c

RAW = (pathlib.Path(__file__).parent.parent / 'stations.json').read_text('utf-8')
DATA = c.json.loads(RAW)
DAY = datetime.date(2030, 1, 2)
NOW = datetime.datetime.now(datetime.timezone.utc)


def station(sid):
    return next(s for s in DATA['stations'] if s['id'] == sid)


def entry(name, url, uuid='x', ok=1, checked=NOW):
    return {'name': name, 'url': url, 'url_resolved': url, 'stationuuid': uuid,
            'lastcheckok': ok, 'lastcheckoktime_iso8601': checked.isoformat()}


class ListTest(unittest.TestCase):
    def test_real_list_is_valid_and_keeps_its_formatting(self):
        self.assertEqual(c.validate(DATA), [])
        self.assertEqual(c.encode(DATA), RAW)

    def test_every_current_url_is_safe(self):
        for s in DATA['stations']:
            for key in ('streamUrl', 'fallbackStreamUrl'):
                if key in s:
                    self.assertTrue(c.is_safe_url(s[key]), s[key])

    def test_validation_finds_what_the_app_rejects(self):
        def first(key, value):
            return lambda d: d['stations'][0].update({key: value})
        for change in (
            lambda d: d.update(format=2),
            lambda d: d.update(version='1'),
            lambda d: d.update(version=True),
            lambda d: d.update(stations=d['stations'][:3]),
            lambda d: d.update(stations=None),
            first('nameHe', ' '),
            first('id', DATA['stations'][1]['id']),
            first('streamUrl', 'ftp://x'),
            first('streamUrl', 'https://'),
            first('fallbackStreamUrl', 'http:///live'),
            first('frequency', '88'),
        ):
            d = copy.deepcopy(DATA)
            change(d)
            self.assertTrue(c.validate(d))

    def test_version_always_rises(self):
        self.assertEqual(c.next_version(2029010203, DAY), 2030010201)
        self.assertEqual(c.next_version(2030010201, DAY), 2030010202)
        self.assertEqual(c.next_version(2031010101, DAY), 2031010102)

    def test_fallback_is_swapped_and_nothing_else_changes(self):
        old = station('galgalatz')
        out = c.apply_fixes(
            DATA, {'galgalatz': old['fallbackStreamUrl']}, DAY)
        new = next(s for s in out['stations'] if s['id'] == 'galgalatz')
        self.assertEqual(new['streamUrl'], old['fallbackStreamUrl'])
        self.assertEqual(new['fallbackStreamUrl'], old['streamUrl'])
        rest = [s for s in out['stations'] if s['id'] != 'galgalatz']
        self.assertEqual(
            rest, [s for s in DATA['stations'] if s['id'] != 'galgalatz'])
        self.assertEqual(out['version'], 2030010201)

    def test_new_url_keeps_the_fallback(self):
        out = c.apply_fixes(DATA, {'galgalatz': 'https://new.example/a'}, DAY)
        new = next(s for s in out['stations'] if s['id'] == 'galgalatz')
        self.assertEqual(new['streamUrl'], 'https://new.example/a')
        self.assertEqual(new['fallbackStreamUrl'],
                         station('galgalatz')['fallbackStreamUrl'])


class MatchTest(unittest.TestCase):
    def test_names(self):
        s = {'nameEn': 'Kol Rega', 'nameHe': 'קול רגע', 'frequency': 91.5}
        self.assertTrue(c.name_matches(s, 'Radio Kol-Rega FM'))
        self.assertTrue(c.name_matches(s, 'רדיו קול רגע'))
        self.assertFalse(c.name_matches(s, 'Kol Chai'))
        self.assertFalse(c.name_matches(s, 'Kol Rega Gold'))
        self.assertFalse(c.name_matches(s, 'Radio'))

    def test_a_number_alone_is_only_a_suggestion(self):
        s = {'nameEn': 'Radio 90FM', 'nameHe': 'רדיו 90FM', 'frequency': 90.0}
        self.assertFalse(c.name_matches(s, '90 FM'))
        self.assertTrue(c.frequency_matches(s, '90 FM'))
        self.assertFalse(c.frequency_matches(s, '90.5 FM'))

    def test_usable_drops_unsafe_used_and_rejected(self):
        s = station('galgalatz')
        self.assertEqual(c.usable(
            [None, s['streamUrl'], station('kan_88')['streamUrl'],
             "https://x.example/'$a", 'ftp://x', 'https://no.example/a',
             'https://ok.example/a', 'https://ok.example/a'],
            s, DATA, {('galgalatz', 'https://no.example/a')}),
            ['https://ok.example/a'])

    def test_works_elsewhere_needs_a_recent_good_check(self):
        u = 'https://a.example/s'
        old = NOW - datetime.timedelta(days=5)
        self.assertTrue(c.works_elsewhere(u, [entry('a', u)], NOW))
        self.assertFalse(c.works_elsewhere(u, [entry('a', u, ok=0)], NOW))
        self.assertFalse(c.works_elsewhere(u, [entry('a', u, checked=old)], NOW))
        self.assertFalse(c.works_elsewhere(u, [entry('a', u + '2')], NOW))

    def test_marker_round_trip(self):
        state = {'fixes': {'a': 'https://x.example/--a'}}
        self.assertEqual(c.read_marker('hi\n' + c.marker(state)), state)
        self.assertEqual(c.read_marker(None), {})


class CheckTest(unittest.TestCase):
    """check() with the network replaced."""

    def check(self, dead, entries=(), rejected=(), preferred=None):
        args = argparse.Namespace(simulate='', attempts=1, wait=0)
        with mock.patch.object(
                c, 'probe', lambda u: (u not in dead, 'HTTP 404')), \
             mock.patch.object(c, 'radio_browser',
                               lambda path, form=None: list(entries)):
            return c.check(DATA, args, preferred or {}, set(rejected))

    def test_all_working(self):
        self.assertEqual(self.check(()), ({}, [], []))

    def test_fallback_then_rejection(self):
        s = station('galgalatz')
        dead = {s['streamUrl']}
        fixes, broken, _ = self.check(dead)
        self.assertEqual(fixes, {'galgalatz': s['fallbackStreamUrl']})
        self.assertEqual(broken, [])
        fixes, broken, _ = self.check(
            dead, rejected=[('galgalatz', s['fallbackStreamUrl'])])
        self.assertEqual(fixes, {})
        self.assertEqual(broken[0][0]['id'], 'galgalatz')

    def test_radio_browser_by_uuid_and_by_name(self):
        web = next(s for s in DATA['stations'] if s['id'].startswith('rb_'))
        fm = station('kol_rega')
        fixes, broken, _ = self.check(
            {web['streamUrl'], fm['streamUrl']},
            [entry('Other name', 'https://a.example/w', uuid=web['id'][3:]),
             entry('Kol Rega', 'https://a.example/k')])
        self.assertEqual(fixes, {web['id']: 'https://a.example/w',
                                 'kol_rega': 'https://a.example/k'})
        self.assertEqual(broken, [])

    def test_frequency_match_is_reported_not_proposed(self):
        s = station('kol_rega')
        fixes, broken, _ = self.check(
            {s['streamUrl']}, [entry('91.5 FM', 'https://a.example/k')])
        self.assertEqual(fixes, {})
        self.assertEqual(broken[0][3], ['https://a.example/k'])

    def test_blocked_from_here_is_not_broken(self):
        s = station('galgalatz')
        fixes, broken, unreachable = self.check(
            {s['streamUrl']}, [entry('G', s['streamUrl'])])
        self.assertEqual((fixes, broken), ({}, []))
        self.assertEqual(unreachable[0][0]['id'], 'galgalatz')

    def test_waiting_fix_is_kept(self):
        s = station('kol_rega')
        fixes, _, _ = self.check(
            {s['streamUrl']}, [entry('Kol Rega', 'https://a.example/1')],
            preferred={'kol_rega': 'https://a.example/2'})
        self.assertEqual(fixes, {'kol_rega': 'https://a.example/2'})


if __name__ == '__main__':
    unittest.main()
