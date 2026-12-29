"""Delivery journal (press-state.json).

Invariants: a create receipt is persisted the moment it returns; an
ambiguous create (timeout/5xx after send) becomes pending_verify and is
NEVER auto-reposted; failures keep their reason string.
"""
import json
import os
import time


class Journal:
    def __init__(self, path):
        self.path = path
        self.data = {'sent': [], 'by_hash': {}, 'log': []}
        if path and os.path.exists(path):
            try:
                with open(path, encoding='utf-8') as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception:
                pass

    def save(self):
        if not self.path:
            return
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.path)

    def entry(self, topic_id):
        for e in self.data['log']:
            if e.get('id') == topic_id:
                return e
        return None

    def record(self, topic_id, content_hash, rail, status, **kw):
        e = self.entry(topic_id)
        if e is None:
            e = {'id': topic_id, 'hash': content_hash, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'rails': {}}
            self.data['log'].append(e)
        rec = {'status': status, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
        rec.update(kw)
        e['rails'][rail] = rec
        self.data['by_hash'][content_hash] = topic_id
        if status == 'verified' and topic_id not in self.data['sent']:
            self.data['sent'].append(topic_id)
        self.save()
        return e

    def rail_status(self, topic_id, rail):
        e = self.entry(topic_id)
        if not e:
            return None
        return e['rails'].get(rail)

    def hash_owner(self, content_hash):
        return self.data['by_hash'].get(content_hash)
