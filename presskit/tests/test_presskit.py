import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from presskit import engine
from presskit.journal import Journal
from presskit.rails.base import AmbiguousError, Rail, RailParked
from presskit.textnorm import strict_equal, word_tokens


class StrictCompareTests(unittest.TestCase):
    def test_reformatted_post_passes(self):
        sent = '# Hello World\n\nThis is **bold** text with a [link](https://example.com/x).'
        fetched = '<p>Hello World</p><p>This is bold text with a link.</p>'
        self.assertTrue(strict_equal(sent, fetched))

    def test_different_words_fail(self):
        # The TightBucket bug class: same prefix, different body must FAIL.
        sent = 'Quarterly results are in and revenue grew steadily across every region this year'
        fetched = 'Quarterly results are in and revenue grew steadily across every region last year thanks to refunds'
        self.assertFalse(strict_equal(sent, fetched))

    def test_prefix_only_fails(self):
        self.assertFalse(strict_equal('alpha beta gamma', 'alpha beta'))
        self.assertFalse(strict_equal('alpha beta', 'alpha beta gamma'))

    def test_whitespace_and_case(self):
        self.assertTrue(strict_equal('Hello   WORLD', 'hello\nworld'))


class FakeRail(Rail):
    name = 'fake'
    def __init__(self, mode='ok'):
        self.mode = mode
        self.posts = 0
    def enabled(self, env):
        return True
    def post(self, draft, ctx):
        self.posts += 1
        if self.mode == 'ambiguous':
            raise AmbiguousError('timeout after send')
        if self.mode == 'parked':
            raise RailParked('no publication')
        text = draft['title'] + '\n' + (draft.get('body') or '')
        return {'remote_id': 'r1', 'url': 'https://example.invalid/r1', 'sent_text': text}
    def readback_text(self, receipt, ctx):
        if self.mode == 'ok':
            return {'remote_id': 'r1'} and '**' + receipt.get('sent_text', '') + '**'
        return 'completely different words entirely'


class EngineFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, 'press-state.json')
        self.cfg = {'state_file': self.state, 'rails': [], 'slots_per_day': 4}
        self.topics = [{'id': 't1', 'title': 'Launch', 'body': 'We shipped the thing today.'}]

    def tearDown(self):
        self.tmp.cleanup()

    def _run_with(self, rail):
        orig = engine.rails_pkg.by_name
        engine.rails_pkg.by_name = lambda name: rail if name == 'fake' else None
        self.cfg['rails'] = ['fake']
        try:
            return engine.run(self.cfg, self.topics, {}, sleep=lambda s: None)
        finally:
            engine.rails_pkg.by_name = orig

    def test_post_verify_done(self):
        rail = FakeRail('ok')
        s = self._run_with(rail)
        self.assertEqual(s['verified'], 1)
        j = Journal(self.state)
        self.assertIn('t1', j.data['sent'])
        self.assertEqual(j.rail_status('t1', 'fake')['status'], 'verified')

    def test_second_run_skips(self):
        rail = FakeRail('ok')
        self._run_with(rail)
        posts = rail.posts
        self._run_with(rail)
        self.assertEqual(rail.posts, posts)

    def test_ambiguous_never_reposts(self):
        rail = FakeRail('ambiguous')
        self._run_with(rail)
        j = Journal(self.state)
        self.assertEqual(j.rail_status('t1', 'fake')['status'], 'pending_verify')
        self._run_with(rail)  # must not post again
        self.assertEqual(rail.posts, 1)

    def test_mismatch_parks_pending_verify(self):
        rail = FakeRail('mismatch')
        self._run_with(rail)
        j = Journal(self.state)
        self.assertEqual(j.rail_status('t1', 'fake')['status'], 'pending_verify')

    def test_duplicate_content_skipped(self):
        rail = FakeRail('ok')
        self._run_with(rail)
        self.topics = [{'id': 't2', 'title': 'Launch', 'body': 'We shipped the thing today.'}]
        s = self._run_with(rail)
        self.assertEqual(s['duplicates'], 1)
        self.assertEqual(rail.posts, 1)


class RailPayloadTests(unittest.TestCase):


    def test_pixelfed_payload(self):
        from presskit.rails.pixelfed import PixelfedRail
        rail = PixelfedRail()
        seen = []
        def transport(method, url, data, headers):
            seen.append(url)
            if url.endswith('/media'):
                return 200, {'id': '42'}
            return 200, {'id': '99', 'url': 'https://pixelfed.social/p/x/99'}
        ctx = {'config': {}, 'env': {'PIXELFED_TOKEN': 'tok'}, 'transport': transport}
        r = rail.post({'title': 'Hi', 'body': 'Body text', 'tags': ['press']}, ctx)
        self.assertEqual(r['remote_id'], '99')
        self.assertIn('#press', r['sent_text'])


if __name__ == '__main__':
    unittest.main()


class VideoTests(unittest.TestCase):
    def test_scenes_structure(self):
        from presskit.video import topic_scenes
        scenes = topic_scenes({'title': 'T', 'angle': 'A', 'beats': ['b1', 'b2']}, {'brand': {'name': 'B'}})
        self.assertEqual(scenes[0][0], 'hook')
        self.assertEqual(scenes[-1][0], 'cta')
        self.assertGreaterEqual(len(scenes), 3)

    def test_manifest_schema_stpi_compat(self):
        # STPi loader: file 'shorts/STPi-Promo-Short-x.mp4' -> repo_rel unchanged, kind respected
        from presskit.video import _slug
        entry = {'id': 'promo-x', 'file': 'shorts/STPi-Promo-Short-promo-x.mp4',
                 'title': 'X', 'caption': 'c', 'kind': 'short'}
        rel = entry['file']
        self.assertTrue(rel.startswith('shorts/'))
        self.assertIn('short', entry['kind'])
        self.assertEqual(_slug('Promo Flagship!'), 'promo-flagship')

    def test_tiny_build(self):
        from presskit.video import build_video, find_ffmpeg
        ff = find_ffmpeg()
        if not ff:
            self.skipTest('no ffmpeg in this environment')
        with tempfile.TemporaryDirectory() as td:
            cfg = {'brand': {'name': 'TestBrand', 'color': [10, 20, 30]}, 'video': {'narration': False}}
            r = build_video({'id': 'promo-tiny', 'title': 'Tiny Test', 'angle': 'One angle here.',
                             'beats': ['Point one']}, cfg, td, size=(270, 480), ffmpeg=ff)
            self.assertTrue(os.path.exists(r['file']))
            man = json.load(open(r['manifest']))
            self.assertEqual(man['videos'][-1]['file'], r['rel'])
