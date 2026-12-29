"""Rail contract: enabled(env) / post(draft, ctx) / readback_text(receipt, ctx).

post() returns a Receipt dict {remote_id, url} and MUST raise AmbiguousError
when a create may have landed server-side but the response was lost —
the engine then parks the rail/topic as pending_verify and never reposts.
Parked (config-shaped) failures raise RailParked with the rail's own reason.
"""
import json
import urllib.error
import urllib.request

UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'


class RailParked(Exception):
    pass


class AmbiguousError(Exception):
    pass


class Rail:
    name = 'base'

    def enabled(self, env):
        return False

    def disabled_reason(self, env):
        return 'no credentials'

    def post(self, draft, ctx):
        raise NotImplementedError

    def readback_text(self, receipt, ctx):
        return None

    # -- tiny http helpers (transport injectable for tests via ctx) --
    def http_json(self, ctx, method, url, body=None, headers=None, ambiguous=False):
        h = {'User-Agent': UA}
        if headers:
            h.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        if ctx.get('transport'):
            return ctx['transport'](method, url, data, h)
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode('utf-8', 'replace')
                try:
                    return resp.status, json.loads(raw)
                except Exception:
                    return resp.status, {'raw': raw[:2000]}
        except urllib.error.HTTPError as e:
            raw = e.read().decode('utf-8', 'replace')
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {'raw': raw[:2000]}
        except Exception as e:
            if ambiguous:
                raise AmbiguousError(f'{type(e).__name__}: {e}'[:300])
            raise
