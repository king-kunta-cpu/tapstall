"""Pixelfed rail (Mastodon-compatible API). Naive: one card image + caption.

Env: PIXELFED_TOKEN (required), PIXELFED_INSTANCE (default pixelfed.social).
Post: POST /api/v1/media (multipart) then POST /api/v1/statuses.
Readback: GET /api/v1/statuses/{id} -> content HTML (engine strips + compares).
"""
import json
import os
import uuid

from .base import AmbiguousError, Rail, RailParked, UA


class PixelfedRail(Rail):
    name = 'pixelfed'

    def base(self, ctx):
        inst = (ctx.get('config', {}).get('pixelfed_instance')
                or ctx.get('env', {}).get('PIXELFED_INSTANCE')
                or 'pixelfed.social')
        return f'https://{inst}/api/v1'

    def enabled(self, env):
        return bool(env.get('PIXELFED_TOKEN'))

    def disabled_reason(self, env):
        return 'PIXELFED_TOKEN not set'

    def _headers(self, ctx):
        return {'Authorization': f"Bearer {ctx['env']['PIXELFED_TOKEN']}"}

    def post(self, draft, ctx):
        from ..cards import make_card
        if draft.get('video_path') and os.path.exists(draft['video_path']):
            img = open(draft['video_path'], 'rb').read()
            media_name, media_ctype = 'video.mp4', 'video/mp4'
        else:
            img = draft.get('image_bytes') or make_card(draft['title'])
            media_name, media_ctype = 'card.png', 'image/png'
        boundary = '----presskit' + uuid.uuid4().hex
        mp = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{media_name}"\r\n'
              f'Content-Type: {media_ctype}\r\n\r\n').encode() + img + f'\r\n--{boundary}--\r\n'.encode()
        url = f"{self.base(ctx)}/media"
        headers = dict(self._headers(ctx))
        headers['Content-Type'] = f'multipart/form-data; boundary={boundary}'
        if ctx.get('transport'):
            status, media = ctx['transport']('POST', url, mp, headers)
        else:
            import urllib.request, urllib.error
            req = urllib.request.Request(url, data=mp, headers={**headers, 'User-Agent': UA}, method='POST')
            try:
                with urllib.request.urlopen(req, timeout=90) as resp:
                    media = json.loads(resp.read().decode('utf-8', 'replace')); status = resp.status
            except urllib.error.HTTPError as e:
                raw = e.read().decode('utf-8', 'replace')
                raise RailParked(f'pixelfed media upload HTTP {e.code}: {raw[:300]}')
            except Exception as e:
                raise AmbiguousError(f'pixelfed media upload: {type(e).__name__}: {e}'[:300])
        if status >= 400 or not isinstance(media, dict) or not media.get('id'):
            raise RailParked(f'pixelfed media upload failed HTTP {status}: {json.dumps(media)[:300]}')
        text = draft['title']
        if draft.get('body'):
            text += '\n\n' + draft['body']
        for tag in draft.get('tags') or []:
            text += f' #{tag}'
        status_code, j = self.http_json(ctx, 'POST', f'{self.base(ctx)}/statuses',
                                        {'status': text[:500], 'media_ids': [media['id']]},
                                        self._headers(ctx), ambiguous=True)
        if status_code >= 400 or not isinstance(j, dict) or not j.get('id'):
            raise RailParked(f'pixelfed status create failed HTTP {status_code}: {json.dumps(j)[:300]}')
        return {'remote_id': str(j['id']), 'url': j.get('url') or '', 'sent_text': text[:500]}

    def readback_text(self, receipt, ctx):
        status, j = self.http_json(ctx, 'GET', f"{self.base(ctx)}/statuses/{receipt['remote_id']}", None, self._headers(ctx))
        if status >= 400 or not isinstance(j, dict):
            return None
        return j.get('content')
