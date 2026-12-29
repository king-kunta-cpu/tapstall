import argparse
import json
import os
import sys

from .engine import run


def main(argv=None):
    p = argparse.ArgumentParser(prog='presskit')
    p.add_argument('--config', default='press.json')
    p.add_argument('--topics', default=None)
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--status', action='store_true')
    a = p.parse_args(argv)
    with open(a.config, encoding='utf-8') as f:
        config = json.load(f)
    if a.status:
        from .journal import Journal
        j = Journal(config.get('state_file', 'press-state.json'))
        print(json.dumps({'sent': len(j.data['sent']), 'log_entries': len(j.data['log'])}, indent=1))
        return 0
    topics_file = a.topics or config.get('topics_file', 'topics.json')
    with open(topics_file, encoding='utf-8') as f:
        topics = json.load(f)
    if isinstance(topics, dict):
        topics = topics.get('topics', [])
    summary = run(config, topics, dict(os.environ), dry_run=a.dry_run)
    print('[presskit] summary:', json.dumps(summary))
    return 0


if __name__ == '__main__':
    sys.exit(main())
