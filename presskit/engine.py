"""Engine flow: load topics -> dedupe -> post -> journal -> readback verify.

Invariants (see PRESS-DESIGN.md): receipt journalled immediately; ambiguous
creates park as pending_verify and are never auto-reposted; a rail counts
done only when read-back strict-equals what was sent (TightBucket standard);
failed rails keep their reason.
"""
import time

from . import rails as rails_pkg
from .journal import Journal
from .rails.base import AmbiguousError
from .video import build_video, find_ffmpeg, is_video_topic
from .textnorm import content_hash, strict_equal


def run(config, topics, env, dry_run=False, sleep=time.sleep, transport=None):
    journal = Journal(config.get('state_file', 'press-state.json'))
    ctx = {'config': config, 'env': env, 'transport': transport}
    enabled = []
    for name in config.get('rails', ['pixelfed', 'itchio']):
        rail = rails_pkg.by_name(name)
        if rail is None:
            continue
        if rail.enabled(env):
            enabled.append(rail)
        else:
            print(f'[presskit] rail {name}: skipped ({rail.disabled_reason(env)})')
    summary = {'posted': 0, 'verified': 0, 'parked': 0, 'skipped': 0, 'duplicates': 0}
    max_today = int(config.get('slots_per_day', 4))
    sent_today = 0
    # crude day counter: entries at >= today's date in the journal log
    today = time.strftime('%Y-%m-%d', time.gmtime())
    sent_today = sum(1 for e in journal.data['log'] if (e.get('at') or '').startswith(today))

    for topic in topics:
        tid = topic.get('id') or content_hash(topic.get('title', ''))
        text = (topic.get('title', '') + '\n' + (topic.get('body') or ''))
        h = content_hash(text)
        owner = journal.hash_owner(h)
        if owner and owner != tid:
            print(f'[presskit] duplicate content, owned by {owner}: {tid}')
            summary['duplicates'] += 1
            continue
        if enabled and all((journal.rail_status(tid, r.name) or {}).get('status') == 'verified' for r in enabled):
            summary['skipped'] += 1
            continue
        if sent_today >= max_today and not dry_run:
            print(f'[presskit] slot cap {max_today}/day reached; {tid} waits')
            break
        # video generation (free stack) for content:promo:video topics
        if is_video_topic(topic) and (config.get('video') or {}).get('enabled', True):
            vg = journal.rail_status(tid, 'video-gen')
            if not vg or vg.get('status') != 'verified':
                try:
                    out_dir = (config.get('video') or {}).get('out_dir') or 'videos'
                    r = build_video(topic, config, out_dir, ffmpeg=find_ffmpeg())
                    journal.record(tid, h, 'video-gen', 'verified', file=r['rel'], duration_s=r['duration_s'])
                    topic = dict(topic, video_path=r['file'])
                    print(f"[presskit] video-gen VERIFIED {tid} -> {r['rel']} ({r['duration_s']}s)")
                except Exception as exc:
                    journal.record(tid, h, 'video-gen', 'parked', reason=str(exc)[:300])
                    print(f'[presskit] video-gen PARKED {tid}: {str(exc)[:200]}')
        for rail in enabled:
            prev = journal.rail_status(tid, rail.name)
            if prev and prev.get('status') == 'verified':
                continue
            receipt = prev or {}
            if prev and prev.get('status') == 'pending_verify':
                # verify-only path: never repost an ambiguous create
                fetched = rail.readback_text({'remote_id': prev.get('remote_id'), 'url': prev.get('url')}, ctx) if prev.get('remote_id') else None
                if fetched is not None and strict_equal(prev.get('sent_text', text), fetched):
                    journal.record(tid, h, rail.name, 'verified', remote_id=prev.get('remote_id'), url=prev.get('url'))
                    summary['verified'] += 1
                else:
                    journal.record(tid, h, rail.name, 'pending_verify', remote_id=prev.get('remote_id'), url=prev.get('url'), reason='readback mismatch or missing; manual review before repost')
                    summary['parked'] += 1
                continue
            if dry_run:
                print(f'[presskit] DRY {rail.name} <- {tid}: {topic.get("title","")[:60]}')
                continue
            try:
                receipt = rail.post(topic, ctx)
            except Exception as e:
                if isinstance(e, AmbiguousError):
                    journal.record(tid, h, rail.name, 'pending_verify', reason=str(e)[:300])
                    print(f'[presskit] {rail.name} AMBIGUOUS {tid}: {e}')
                else:
                    reason = str(e)[:300]
                    journal.record(tid, h, rail.name, 'parked', reason=reason)
                    print(f'[presskit] {rail.name} PARKED {tid}: {reason}')
                summary['parked'] += 1
                continue
            journal.record(tid, h, rail.name, 'posted', remote_id=receipt.get('remote_id'), url=receipt.get('url'), sent_text=receipt.get('sent_text', text))
            summary['posted'] += 1
            # read-back witness (3 tries, backoff)
            ok = False
            for attempt, wait in enumerate([0, 5, 15]):
                if wait:
                    sleep(wait)
                fetched = rail.readback_text(receipt, ctx)
                if fetched is not None and strict_equal(receipt.get('sent_text', text), fetched):
                    ok = True
                    break
            if ok:
                journal.record(tid, h, rail.name, 'verified', remote_id=receipt.get('remote_id'), url=receipt.get('url'))
                summary['verified'] += 1
                print(f'[presskit] {rail.name} VERIFIED {tid} -> {receipt.get("url")}')
            else:
                journal.record(tid, h, rail.name, 'pending_verify', remote_id=receipt.get('remote_id'), url=receipt.get('url'), reason='read-back did not strict-match after retries')
                summary['parked'] += 1
                print(f'[presskit] {rail.name} UNVERIFIED {tid} (parked pending_verify)')
            sent_today += 1
    return summary
