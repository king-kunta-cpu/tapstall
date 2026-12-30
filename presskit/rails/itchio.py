"""itch.io rail — naive butler push of a generated HTML bundle.

The API key is butler-scoped: there is no key-authenticated REST endpoint
to create games (/api/1/... answers "invalid api endpoint"). Naive post =
render the topic to index.html (+ card.png) and `butler push <dir>
<user>/<game>:html`. Parked with a named reason when butler is absent.
Env: ITCH_API_KEY (or BUTLER_API_KEY), ITCH_USER, ITCH_GAME (config/env).
Readback: game page returns 200 and contains the topic slug.
"""
import html
import os
import re
import shutil
import subprocess
import tempfile

from .base import Rail, RailParked, UA


class ItchioRail(Rail):
    name = 'itchio'

    def _key(self, env):
        return env.get('ITCH_API_KEY') or env.get('BUTLER_API_KEY')

    def enabled(self, env):
        return bool(self._key(env))

    def disabled_reason(self, env):
        return 'ITCH_API_KEY/BUTLER_API_KEY not set'

    def _slug(self, title):
        return re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:60] or 'post'

    def post(self, draft, ctx):
        cfg = ctx.get('config', {})
        user = cfg.get('itch_user') or ctx['env'].get('ITCH_USER')
        game = cfg.get('itch_game') or ctx['env'].get('ITCH_GAME') or 'press'
        if not user:
            raise RailParked('itchio: ITCH_USER not set (config itch_user)')
        butler = shutil.which('butler')
        if not butler:
            raise RailParked('itchio: butler binary not installed (rail is butler-scoped; install butler in CI)')
        from ..cards import make_card
        slug = self._slug(draft['title'])
        game_slug = f'{game}-{slug}' if game == 'press' else game
        with tempfile.TemporaryDirectory() as td:
            body_html = html.escape(draft.get('body') or draft['title']).replace('\n', '<br>')
            page = (f'<!doctype html><meta charset="utf-8"><title>{html.escape(draft["title"])}</title>'
                    f'<h1>{html.escape(draft["title"])}</h1><p>{body_html}</p>'
                    f'<img src="card.png">')
            with open(os.path.join(td, 'index.html'), 'w', encoding='utf-8') as f:
                f.write(page)
            with open(os.path.join(td, 'card.png'), 'wb') as f:
                f.write(draft.get('image_bytes') or make_card(draft['title']))
            if draft.get('video_path') and os.path.exists(draft['video_path']):
                shutil.copyfile(draft['video_path'], os.path.join(td, 'video.mp4'))
                with open(os.path.join(td, 'index.html'), encoding='utf-8') as f:
                    page = f.read()
                page = page.replace('<img src="card.png">', '<video controls src="video.mp4"></video><img src="card.png">')
                with open(os.path.join(td, 'index.html'), 'w', encoding='utf-8') as f:
                    f.write(page)
            env = dict(os.environ)
            env['BUTLER_API_KEY'] = self._key(ctx['env'])
            dest = f'{user}/{game_slug}:html'
            r = subprocess.run([butler, 'push', td, dest], capture_output=True, text=True, timeout=300, env=env)
            if r.returncode != 0:
                raise RailParked(f'itchio butler push failed rc={r.returncode}: {(r.stderr or r.stdout)[:300]}')
        sent = draft['title'] + '\n' + (draft.get('body') or '')
        return {'remote_id': f'{user}/{game_slug}', 'url': f'https://{user}.itch.io/{game_slug}',
                'sent_text': sent, 'slug': slug, 'game_slug': game_slug}

    def readback_text(self, receipt, ctx):
        import urllib.request, urllib.error
        req = urllib.request.Request(receipt['url'], headers={'User-Agent': UA})
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read().decode('utf-8', 'replace')
            return raw if receipt.get('slug', '') in raw else None
        except Exception:
            return None
