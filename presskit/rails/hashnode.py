"""Hashnode rail — gql-beta.hashnode.com (gql.hashnode.com retired 2026-05-13).

Env: HASHNODE_API_KEY (required), HASHNODE_PUBLICATION_ID (optional; else the
first publication from me.publications). Publishing needs Hashnode Pro on the
publication; refusals arrive as HTTP 200 with errors[] — surfaced verbatim.
No publication -> parked with Hashnode's own shape (create one in the UI).
"""
import json

from .base import Rail, RailParked

ENDPOINT = 'https://gql-beta.hashnode.com/'


def gql_error_text(j):
    errs = (j or {}).get('errors') or []
    if errs:
        return '; '.join(str(e.get('message') or e) for e in errs)[:400]
    return json.dumps(j)[:400]


class HashnodeRail(Rail):
    name = 'hashnode'

    def enabled(self, env):
        return bool(env.get('HASHNODE_API_KEY'))

    def disabled_reason(self, env):
        return 'HASHNODE_API_KEY not set'

    def _gql(self, ctx, query, variables=None):
        body = {'query': query}
        if variables:
            body['variables'] = variables
        return self.http_json(ctx, 'POST', ENDPOINT, body,
                              {'Authorization': ctx['env']['HASHNODE_API_KEY']}, ambiguous=True)

    def publication_id(self, ctx):
        pid = (ctx.get('config', {}).get('hashnode_publication_id')
               or ctx.get('env', {}).get('HASHNODE_PUBLICATION_ID'))
        if pid:
            return pid
        _, j = self._gql(ctx, 'query { me { publications(first: 1) { edges { node { id } } } } }')
        try:
            edges = j['data']['me']['publications']['edges']
            pid = edges[0]['node']['id'] if edges else None
        except Exception:
            pid = None
        if not pid:
            raise RailParked('hashnode: account has no publication — create one at hashnode.com first, or set HASHNODE_PUBLICATION_ID')
        return pid

    def post(self, draft, ctx):
        pub = self.publication_id(ctx)
        tags = [{'slug': t, 'name': t} for t in (draft.get('tags') or [])]
        inp = {'title': draft['title'], 'contentMarkdown': draft.get('body') or draft['title'],
               'publicationId': pub, 'tags': tags}
        q = 'mutation($i: PublishPostInput!) { publishPost(input: $i) { post { id url title } } }'
        status, j = self._gql(ctx, q, {'i': inp})
        post = (((j or {}).get('data') or {}).get('publishPost') or {}).get('post') or {}
        if not post.get('id'):
            raise RailParked(f'hashnode publishPost failed (HTTP {status}): {gql_error_text(j)}')
        sent = draft['title'] + '\n' + inp['contentMarkdown']
        return {'remote_id': post['id'], 'url': post.get('url') or '', 'sent_text': sent}

    def readback_text(self, receipt, ctx):
        q = 'query($id: ID!) { post(id: $id) { title content { markdown } } }'
        _, j = self._gql(ctx, q, {'id': receipt['remote_id']})
        try:
            p = j['data']['post']
            return p['title'] + '\n' + (p.get('content') or {}).get('markdown', '')
        except Exception:
            return None
