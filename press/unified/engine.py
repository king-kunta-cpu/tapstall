#!/usr/bin/env python3
"""Unified venture posting engine — ONE engine per venture.

Absorbs three older systems into a single Python runner installed in each
venture repo (GitHub Actions, dispatch or schedule):

  1. Press bank     — rotation posts from the venture's press bank
                      (legacy press.py BANK) to Pixelfed/Bluesky/Mastodon/nostr.
  2. Legacy queue   — dated queue items (e.g. STPi press/queue.json) sent via
                      Buffer (X/LinkedIn/Pinterest). Past-due items are
                      RE-DATED per item — a stale item can never poison the
                      slate the way push.py's validate-then-abort did.
  3. Engagement     — post / self-reply / reply-to-others / follower-greet
                      with grounding gates (facts must appear verbatim),
                      no links, length caps, journal-before-post. Runs on
                      every secret-enabled rail (Pixelfed, Bluesky,
                      Mastodon, nostr), not just Pixelfed.

Safety model (shared with Press Engine + engagement workers):
  * journal-before-verify: INTENT fsynced before any rail call; RESULT after.
    Ambiguous (accepted, no id/URL) => pending_verify, never auto-retried.
  * content-hash dedupe per (mode, rail, item).
  * rails are silent until their secrets exist (env candidate lists include
    legacy per-venture names, so existing repo secrets work unchanged).
  * kill switches: cfg engage_enabled / press_enabled / queue_live, plus
    per-rail secret presence. Dry-run is the default; --go posts.

Deps: stdlib + coincurve + websocket-client (nostr). Python 3.10+.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 unified-engine/1.0"
SPENT = {"published", "pending_verify"}

# Canonical venture repos (fallback when cfg lacks repo/ghRepo).
KNOWN_REPOS = {
    "tapstall": "king-kunta-cpu/tapstall", "stpi": "stpi-cloud/stpi",
    "attestos": "AttestOS/attestos", "jacaranda": "Jacaranda-Labs/jacaranda-labs",
    "kiln": "kiln-arch/kiln-control", "openpractice": "open-practice/open-practice",
    "tightbucket": "tight-bucket/tightbucket", "deskos": "Desk-oS/deskos",
    "mecha": "mechanism-audit/mechanism-audit",
}


def now() -> datetime:
    return datetime.now(timezone.utc)


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            return default
    return default


def save_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n")


def env_first(*names: str) -> str:
    for n in names:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return ""


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:24]


def http(method: str, url: str, data: bytes | None = None,
         headers: dict | None = None, timeout: int = 60):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {e}".encode()


def http_json(method: str, url: str, obj=None, headers=None, timeout: int = 60):
    data = json.dumps(obj).encode() if obj is not None else None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    st, raw = http(method, url, data, hdrs, timeout)
    try:
        return st, json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return st, {"_raw": raw.decode("utf-8", "replace")[:400]}


def fetch_bytes(url: str) -> bytes:
    st, raw = http("GET", url, timeout=30)
    if st and 200 <= st < 300 and raw:
        return raw
    raise RuntimeError(f"fetch {st}: {url}")


# --------------------------------------------------------------------------
# Journal / state
# --------------------------------------------------------------------------

class Journal:
    def __init__(self, path: Path):
        self.path = path
        self.rows: list[dict] = []
        if path.exists():
            for line in path.read_text().splitlines():
                line = line.strip()
                if line:
                    try:
                        self.rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass

    def add(self, entry: dict) -> None:
        entry = {"ts": now().strftime("%Y-%m-%dT%H:%M:%SZ"), **entry}
        self.rows.append(entry)
        with self.path.open("a") as f:
            f.write(json.dumps(entry) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def spent_hashes(self) -> set[str]:
        return {r["hash"] for r in self.rows
                if r.get("event") == "result" and r.get("status") in SPENT
                and r.get("hash")}

    def results(self, **match) -> list[dict]:
        out = []
        for r in self.rows:
            if r.get("event") != "result":
                continue
            if all(r.get(k) == v for k, v in match.items()):
                out.append(r)
        return out

    def last_result(self, **match) -> dict:
        rs = self.results(**match)
        return rs[-1] if rs else {}

    def today_count(self, mode: str, status_in=SPENT) -> int:
        today = now().strftime("%Y-%m-%d")
        return sum(1 for r in self.rows
                   if r.get("event") == "result" and r.get("mode") == mode
                   and r.get("status") in status_in
                   and str(r.get("ts", ""))[:10] == today)

    def last_ts(self, mode: str) -> datetime | None:
        rs = [r for r in self.rows if r.get("event") == "result"
              and r.get("mode") == mode and r.get("status") in SPENT]
        if not rs:
            return None
        try:
            return datetime.strptime(rs[-1]["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except Exception:
            return None


# --------------------------------------------------------------------------
# Rail adapters. Each: (verdict, ref, detail) verdict in
# published|pending_verify|failed|parked. ref kept for self-reply chaining.
# --------------------------------------------------------------------------

def _multipart(field: str, filename: str, ctype: str, data: bytes,
               extra: dict | None = None) -> tuple[bytes, str]:
    boundary = "----unified" + uuid.uuid4().hex
    parts = []
    for k, v in (extra or {}).items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
        f"filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class Rails:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        slug = cfg.get("slug", "")
        prefixes = [str(p).upper() for p in (cfg.get("secret_prefixes") or [])]
        if slug and slug.upper() not in prefixes:
            prefixes = [slug.upper()] + prefixes
        def cand(base):
            return [base] + [f"{p}_{base}" for p in prefixes]
        self.px_token = env_first(*cand("PIXELFED_TOKEN"))
        self.px_inst = (cfg.get("pixelfed_instance") or "pixelfed.social").replace("https://", "").strip("/")
        self.bsky_id = env_first("BSKY_ID", "BSKY_HANDLE", *cand("BSKY_ID"), *cand("BSKY_HANDLE"))
        self.bsky_pw = env_first("BSKY_PASS", "BSKY_APP_PASSWORD", *cand("BSKY_PASS"), *cand("BSKY_APP_PASSWORD"))
        self.mas_inst = (env_first("MASTODON_INSTANCE", *cand("MASTODON_INSTANCE"))
                         or str(cfg.get("mastodon_instance", "") or "")).replace("https://", "").strip("/")
        self.mas_tok = env_first("MASTODON_TOKEN", *cand("MASTODON_TOKEN"))
        self.nostr_sk_raw = env_first("NOSTR_SK", "NOSTR_NSEC", *cand("NOSTR_SK"), *cand("NOSTR_NSEC"))
        self.buffer_token = env_first("BUFFER_TOKEN", *cand("BUFFER_TOKEN"),
                                      *[f"{p}_BUFFER_TOKEN_A_CO" for p in prefixes],
                                      *[f"{p}_BUFFER_KEY" for p in prefixes],
                                      "STPI_BUFFER_TOKEN")
        self.gh_token = env_first("GH_TOKEN", "GITHUB_TOKEN", *cand("GH_TOKEN"), *cand("GITHUB_TOKEN"))
        self.whop_key = env_first("WHOP_API_KEY", *cand("WHOP_API_KEY"), "PRESS_WHOP_KEY", "WHOP_APP_API_KEY")
        self.whop_company = env_first("WHOP_COMPANY_ID", *cand("WHOP_COMPANY_ID"), "PRESS_WHOP_COMPANY")
        self.whop_exp = env_first("WHOP_PUBLIC_EXP_ID", *cand("WHOP_PUBLIC_EXP_ID"),
                                  "PRESS_WHOP_PUBLIC_EXP", *cand("WHOP_EXPERIENCE_ID"))
        self._img_cache: dict[str, bytes] = {}
        self._sess = None
        self._me_cache: dict[str, str] = {}

    def image_bytes(self, url: str) -> bytes:
        if url not in self._img_cache:
            self._img_cache[url] = fetch_bytes(url)
        return self._img_cache[url]

    # -- pixelfed ------------------------------------------------------------
    def pixelfed(self, text: str, image: bytes | None = None, reply_to: str = ""):
        if not self.px_token:
            return "parked", {}, "PIXELFED_TOKEN not set"
        if not image:
            return "failed", {}, "pixelfed requires media (no image bytes)"
        img = image
        body, ctype = _multipart("file", "card.png", "image/png", img)
        st, raw = http("POST", f"https://{self.px_inst}/api/v1/media", body,
                       {"Authorization": f"Bearer {self.px_token}", "Content-Type": ctype})
        try:
            media = json.loads(raw.decode())
        except Exception:
            media = {}
        if st not in (200, 201, 202) or not isinstance(media, dict) or not media.get("id"):
            return "failed", {}, f"media upload {st}: {str(media)[:160]}"
        mid = str(media["id"])
        for _ in range(10):
            st2, m2 = http_json("GET", f"https://{self.px_inst}/api/v1/media/{mid}", None,
                                {"Authorization": f"Bearer {self.px_token}"})
            if isinstance(m2, dict) and m2.get("url"):
                break
            time.sleep(1.5)
        payload: dict = {"status": text, "media_ids[]": mid, "visibility": "public"}
        if reply_to:
            payload["in_reply_to_id"] = reply_to
        st, body_json = http_json("POST", f"https://{self.px_inst}/api/v1/statuses",
                                  payload, {"Authorization": f"Bearer {self.px_token}"})
        if st in (200, 201) and isinstance(body_json, dict) and body_json.get("id"):
            return "published", {"id": str(body_json["id"]), "url": body_json.get("url", "")}, "ok"
        if st in (200, 201):
            return "pending_verify", {}, f"accepted no id: {str(body_json)[:160]}"
        return "failed", {}, f"statuses {st}: {str(body_json)[:160]}"

    def pixelfed_timeline(self, limit: int = 5) -> list[dict]:
        if not self.px_token:
            return []
        st, items = http_json("GET", f"https://{self.px_inst}/api/v1/timelines/home?limit={limit}", None,
                              {"Authorization": f"Bearer {self.px_token}"})
        return items if isinstance(items, list) else []

    def pixelfed_notifications(self, limit: int = 10) -> list[dict]:
        if not self.px_token:
            return []
        st, items = http_json("GET", f"https://{self.px_inst}/api/v1/notifications?limit={limit}", None,
                              {"Authorization": f"Bearer {self.px_token}"})
        return items if isinstance(items, list) else []

    def px_me_id(self) -> str:
        if not self.px_token:
            return ""
        if "px" not in self._me_cache:
            st, me = http_json("GET", f"https://{self.px_inst}/api/v1/accounts/verify_credentials", None,
                               {"Authorization": f"Bearer {self.px_token}"})
            self._me_cache["px"] = str(me.get("id", "")) if isinstance(me, dict) else ""
        return self._me_cache["px"]

    def px_follow(self, acct_id: str):
        if not self.px_token:
            return "parked", {}, "PIXELFED_TOKEN not set"
        st, body = http_json("POST", f"https://{self.px_inst}/api/v1/accounts/{acct_id}/follow", {},
                             {"Authorization": f"Bearer {self.px_token}"})
        if st == 200:
            return "published", {"id": str(acct_id)}, "ok"
        return "failed", {}, f"follow {st}: {str(body)[:140]}"

    def px_public_timeline(self, limit: int = 20) -> list[dict]:
        if not self.px_token:
            return []
        st, items = http_json("GET", f"https://{self.px_inst}/api/v1/timelines/public?limit={limit}", None,
                              {"Authorization": f"Bearer {self.px_token}"})
        return items if isinstance(items, list) else []

    # -- bluesky -------------------------------------------------------------
    def _bsky_session(self):
        st, sess = http_json("POST", "https://bsky.social/xrpc/com.atproto.server.createSession",
                             {"identifier": self.bsky_id, "password": self.bsky_pw})
        if st != 200 or not isinstance(sess, dict) or "accessJwt" not in sess:
            raise RuntimeError(f"bsky login {st}")
        return sess

    def _bsky(self):
        if self._sess is None:
            self._sess = self._bsky_session()
        return self._sess

    def bsky_notifications(self, limit: int = 30) -> list[dict]:
        if not (self.bsky_id and self.bsky_pw):
            return []
        try:
            sess = self._bsky()
        except Exception:
            return []
        st, body = http_json("GET", "https://bsky.social/xrpc/app.bsky.notification.listNotifications"
                                   f"?limit={limit}", None,
                             {"Authorization": f"Bearer {sess['accessJwt']}"})
        return (body.get("notifications") or []) if isinstance(body, dict) else []

    def bsky_search(self, q: str, limit: int = 25) -> list[dict]:
        if not (self.bsky_id and self.bsky_pw) or not q:
            return []
        try:
            sess = self._bsky()
        except Exception:
            return []
        url = ("https://bsky.social/xrpc/app.bsky.feed.searchPosts?q="
               + urllib.parse.quote(q) + f"&sort=latest&limit={limit}")
        st, body = http_json("GET", url, None, {"Authorization": f"Bearer {sess['accessJwt']}"})
        return (body.get("posts") or []) if isinstance(body, dict) else []

    def bsky_follow(self, did: str):
        if not (self.bsky_id and self.bsky_pw):
            return "parked", {}, "BSKY_ID/BSKY_PASS not set"
        try:
            sess = self._bsky()
        except Exception as e:
            return "failed", {}, str(e)
        record = {"$type": "app.bsky.graph.follow", "subject": did,
                  "createdAt": now().strftime("%Y-%m-%dT%H:%M:%S.000Z")}
        st, body = http_json("POST", "https://bsky.social/xrpc/com.atproto.repo.createRecord",
                             {"repo": sess["did"], "collection": "app.bsky.graph.follow",
                              "record": record},
                             {"Authorization": f"Bearer {sess['accessJwt']}"})
        if st == 200 and isinstance(body, dict) and body.get("uri"):
            return "published", {"id": did, "uri": body["uri"]}, "ok"
        return "failed", {}, f"follow {st}: {str(body)[:140]}"

    @staticmethod
    def _facets(text: str, link: str) -> list[dict]:
        out, seen = [], set()
        b = text.encode()
        for token in ([link] if link else []) + [w for w in text.split() if w.startswith(("http://", "https://"))]:
            if not token:
                continue
            i = b.find(token.encode())
            if i < 0 or i in seen:
                continue
            seen.add(i)
            out.append({"index": {"byteStart": i, "byteEnd": i + len(token.encode())},
                        "features": [{"$type": "app.bsky.richtext.facet#link", "uri": token}]})
        return out

    def bluesky(self, text: str, image: bytes | None = None, link: str = "",
                reply_ref: dict | None = None):
        if not (self.bsky_id and self.bsky_pw):
            return "parked", {}, "BSKY_ID/BSKY_PASS not set"
        if len(text) > 300:
            return "failed", {}, f"bluesky text {len(text)} > 300 graphemes"
        try:
            sess = self._bsky_session()
        except Exception as e:
            return "failed", {}, str(e)
        auth = {"Authorization": f"Bearer {sess['accessJwt']}"}
        record: dict = {"$type": "app.bsky.feed.post", "text": text,
                        "createdAt": now().strftime("%Y-%m-%dT%H:%M:%S.000Z")}
        facets = self._facets(text, link)
        if facets:
            record["facets"] = facets
        if image:
            try:
                img = image
                st, blob = http("POST", "https://bsky.social/xrpc/com.atproto.repo.uploadBlob",
                                img, {**auth, "Content-Type": "image/png"})
                blob_obj = json.loads(blob.decode()).get("blob") if st == 200 else None
                if not blob_obj:
                    return "failed", {}, f"blob upload {st}"
                record["embed"] = {"$type": "app.bsky.embed.images",
                                   "images": [{"alt": "", "image": blob_obj}]}
            except Exception as e:
                return "failed", {}, f"image: {e}"
        if reply_ref and reply_ref.get("uri"):
            post_ref = {"uri": reply_ref["uri"], "cid": reply_ref.get("cid", "")}
            record["reply"] = {"root": post_ref, "parent": post_ref}
        st, body = http_json("POST", "https://bsky.social/xrpc/com.atproto.repo.createRecord",
                             {"repo": sess["did"], "collection": "app.bsky.feed.post",
                              "record": record}, auth)
        if st == 200 and isinstance(body, dict) and body.get("uri"):
            return "published", {"id": body["uri"], "uri": body["uri"],
                                 "cid": body.get("cid", ""), "url": body["uri"]}, "ok"
        return "failed", {}, f"createRecord {st}: {str(body)[:160]}"

    # -- mastodon ------------------------------------------------------------
    def mastodon(self, text: str, image: bytes | None = None, reply_to: str = ""):
        if not (self.mas_inst and self.mas_tok):
            return "parked", {}, "MASTODON_INSTANCE/TOKEN not set"
        auth = {"Authorization": f"Bearer {self.mas_tok}"}
        media_id = ""
        if image:
            img = image
            body, ctype = _multipart("file", "card.png", "image/png", img,
                                     {"description": "card"})
            st, raw = http("POST", f"https://{self.mas_inst}/api/v2/media", body,
                           {**auth, "Content-Type": ctype})
            try:
                media = json.loads(raw.decode())
            except Exception:
                media = {}
            if st not in (200, 201, 202) or not isinstance(media, dict) or not media.get("id"):
                return "failed", {}, f"media {st}: {str(media)[:140]}"
            media_id = str(media["id"])
            if st == 202:
                for _ in range(10):
                    st2, m2 = http_json("GET", f"https://{self.mas_inst}/api/v1/media/{media_id}", None, auth)
                    if st2 == 200:
                        break
                    time.sleep(1.5)
        fields = {"status": text, "visibility": "public"}
        if media_id:
            fields["media_ids[]"] = media_id
        if reply_to:
            fields["in_reply_to_id"] = reply_to
        st, raw = http("POST", f"https://{self.mas_inst}/api/v1/statuses",
                       urllib.parse.urlencode(fields, doseq=True).encode(),
                       {**auth, "Content-Type": "application/x-www-form-urlencoded"})
        try:
            body_json = json.loads(raw.decode())
        except Exception:
            body_json = {}
        if st in (200, 201) and isinstance(body_json, dict) and body_json.get("id"):
            return "published", {"id": str(body_json["id"]), "url": body_json.get("url", "")}, "ok"
        if st in (200, 201):
            return "pending_verify", {}, "accepted no id"
        return "failed", {}, f"statuses {st}: {str(body_json)[:140]}"

    def mas_me_id(self) -> str:
        if not (self.mas_inst and self.mas_tok):
            return ""
        if "mas" not in self._me_cache:
            st, me = http_json("GET", f"https://{self.mas_inst}/api/v1/accounts/verify_credentials", None,
                               {"Authorization": f"Bearer {self.mas_tok}"})
            self._me_cache["mas"] = str(me.get("id", "")) if isinstance(me, dict) else ""
        return self._me_cache["mas"]

    def mas_notifications(self, limit: int = 30) -> list[dict]:
        if not (self.mas_inst and self.mas_tok):
            return []
        q = (f"limit={limit}&exclude_types[]=favourite&exclude_types[]=reblog"
             "&exclude_types[]=poll&exclude_types[]=follow_request")
        st, items = http_json("GET", f"https://{self.mas_inst}/api/v1/notifications?{q}", None,
                              {"Authorization": f"Bearer {self.mas_tok}"})
        return items if isinstance(items, list) else []

    def mas_search(self, q: str, limit: int = 20) -> list[dict]:
        if not (self.mas_inst and self.mas_tok) or not q:
            return []
        url = (f"https://{self.mas_inst}/api/v2/search?q={urllib.parse.quote(q)}"
               f"&type=statuses&limit={limit}")
        st, body = http_json("GET", url, None, {"Authorization": f"Bearer {self.mas_tok}"})
        return (body.get("statuses") or []) if isinstance(body, dict) else []

    def mas_follow(self, acct_id: str):
        if not (self.mas_inst and self.mas_tok):
            return "parked", {}, "MASTODON_INSTANCE/TOKEN not set"
        st, body = http_json("POST", f"https://{self.mas_inst}/api/v1/accounts/{acct_id}/follow", {},
                             {"Authorization": f"Bearer {self.mas_tok}"})
        if st == 200:
            return "published", {"id": str(acct_id)}, "ok"
        return "failed", {}, f"follow {st}: {str(body)[:140]}"

    # -- nostr ---------------------------------------------------------------
    @staticmethod
    def _bech32_decode(s: str) -> bytes:
        ch = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
        pos = s.rfind("1")
        data = [ch.index(c) for c in s[pos + 1:]][:-6]
        acc = bits = 0
        out = bytearray()
        for v in data:
            acc, bits = (acc << 5) | v, bits + 5
            while bits >= 8:
                bits -= 8
                out.append((acc >> bits) & 0xFF)
        return bytes(out)

    def _nostr_sk(self) -> bytes:
        raw = self.nostr_sk_raw
        if not raw:
            return b""
        try:
            return self._bech32_decode(raw) if raw.startswith("nsec") else bytes.fromhex(raw)
        except Exception:
            return b""

    def nostr(self, text: str, image_url: str = "", reply_to_id: str = "", reply_to_pubkey: str = ""):
        sk = self._nostr_sk()
        if not sk:
            return "parked", {}, "NOSTR_SK/NOSTR_NSEC not set"
        try:
            import coincurve
            import websocket  # websocket-client
        except ImportError as e:
            return "failed", {}, f"nostr deps missing: {e}"
        relays = [r.strip() for r in (env_first("NOSTR_RELAYS") or self.cfg.get("nostr_relays") or
                                      "wss://relay.damus.io,wss://relay.primal.net,wss://relay.nostr.net").split(",") if r.strip()]
        content = text + (f"\n{image_url}" if image_url else "")
        tags = [["t", t] for t in self.cfg.get("hashtags", [])]
        if reply_to_id:
            tags.append(["e", reply_to_id, "", "reply"])
        pk = coincurve.PrivateKey(sk).public_key.format(compressed=True)[1:].hex()
        if reply_to_pubkey and reply_to_pubkey != pk:
            tags.append(["p", reply_to_pubkey])
        ev = {"pubkey": pk, "created_at": int(time.time()), "kind": 1, "tags": tags, "content": content}
        ser = json.dumps([0, ev["pubkey"], ev["created_at"], ev["kind"], ev["tags"], ev["content"]],
                         separators=(",", ":"), ensure_ascii=False)
        eid = hashlib.sha256(ser.encode()).hexdigest()
        sig = coincurve.PrivateKey(sk).sign_schnorr(bytes.fromhex(eid), aux_randomness=os.urandom(32)).hex()
        ev.update({"id": eid, "sig": sig})
        for url in relays:
            ws = None
            try:
                ws = websocket.create_connection(url, timeout=12, header=[f"User-Agent: {UA}"])
                ws.send(json.dumps(["EVENT", ev]))
                deadline = time.time() + 8
                while time.time() < deadline:
                    ws.settimeout(max(1, deadline - time.time()))
                    msg = json.loads(ws.recv())
                    if msg[0] == "OK" and msg[1] == eid:
                        if msg[2]:
                            return "published", {"id": eid, "url": eid}, f"relay {url}"
                        break
            except Exception:
                continue
            finally:
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
        return "failed", {}, "no relay accepted"

    def nostr_own_pubkey(self) -> str:
        sk = self._nostr_sk()
        if not sk:
            return ""
        try:
            import coincurve
            return coincurve.PrivateKey(sk).public_key.format(compressed=True)[1:].hex()
        except Exception:
            return ""

    def nostr_query(self, filt: dict, seconds: int = 6) -> list[dict]:
        """REQ subscription across the posting relays; kind-1 events seen."""
        try:
            import websocket
        except ImportError:
            return []
        relays = [r.strip() for r in (env_first("NOSTR_RELAYS") or self.cfg.get("nostr_relays") or
                                      "wss://relay.damus.io,wss://relay.primal.net,wss://relay.nostr.net").split(",") if r.strip()]
        out, seen = [], set()
        for url in relays[:3]:
            ws = None
            try:
                ws = websocket.create_connection(url, timeout=10, header=[f"User-Agent: {UA}"])
                sub = "interact" + sha(url + json.dumps(filt, sort_keys=True))[:10]
                ws.send(json.dumps(["REQ", sub, filt]))
                deadline = time.time() + seconds
                while time.time() < deadline:
                    ws.settimeout(max(1, deadline - time.time()))
                    msg = json.loads(ws.recv())
                    if msg[0] == "EVENT" and len(msg) > 2:
                        ev = msg[2]
                        if ev.get("id") not in seen:
                            seen.add(ev.get("id"))
                            out.append(ev)
                    elif msg[0] == "EOSE":
                        break
                try:
                    ws.send(json.dumps(["CLOSE", sub]))
                except Exception:
                    pass
            except Exception:
                continue
            finally:
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
        return out

    # -- whop (forum rail) -----------------------------------------------------
    def _whop_exp_params(self) -> dict:
        if self.whop_exp:
            return {"experience_id": self.whop_exp}
        return {"experience_id": "public", "account_id": self.whop_company}

    def whop_list_posts(self, parent_id: str = "", first: int = 20) -> list[dict]:
        if not self.whop_key:
            return []
        params = {**self._whop_exp_params(), "first": first}
        if parent_id:
            params["parent_id"] = parent_id
        url = "https://api.whop.com/api/v1/forum_posts?" + urllib.parse.urlencode(params)
        st, body = http_json("GET", url, None, {"Authorization": f"Bearer {self.whop_key}"})
        return (body.get("data") or []) if isinstance(body, dict) else []

    def whop_create(self, content: str, parent_id: str = "", title: str = ""):
        if not self.whop_key:
            return "parked", {}, "WHOP_API_KEY not set"
        payload = {**self._whop_exp_params(), "content": content}
        if parent_id:
            payload["parent_id"] = parent_id
        if title:
            payload["title"] = title
        st, body = http_json("POST", "https://api.whop.com/api/v1/forum_posts", payload,
                             {"Authorization": f"Bearer {self.whop_key}", "Content-Type": "application/json"})
        if st in (200, 201) and isinstance(body, dict) and body.get("id"):
            return "published", {"id": str(body["id"])}, "ok"
        return "failed", {}, f"whop forum_posts {st}: {str(body)[:160]}"

    # -- github (own-repo engagement rail) -------------------------------------
    def _gh_headers(self):
        return {"Authorization": f"Bearer {self.gh_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    def gh_me_login(self) -> str:
        if not self.gh_token:
            return ""
        if "gh" not in self._me_cache:
            st, me = http_json("GET", "https://api.github.com/user", None, self._gh_headers())
            self._me_cache["gh"] = str(me.get("login", "")) if isinstance(me, dict) else ""
        return self._me_cache["gh"]

    def gh_notifications(self, repo: str, per_page: int = 30) -> list[dict]:
        if not self.gh_token or not repo:
            return []
        st, items = http_json("GET", f"https://api.github.com/repos/{repo}/notifications?per_page={per_page}", None,
                              self._gh_headers())
        return items if isinstance(items, list) else []

    def gh_thread_read(self, repo: str, thread_id: str) -> None:
        if self.gh_token and repo and thread_id:
            http_json("PUT", f"https://api.github.com/repos/{repo}/notifications/threads/{thread_id}", {},
                      self._gh_headers())

    def gh_comment_issue(self, repo: str, number, body_text: str):
        if not self.gh_token:
            return "parked", {}, "GH_TOKEN not set"
        st, body = http_json("POST", f"https://api.github.com/repos/{repo}/issues/{number}/comments",
                             {"body": body_text}, self._gh_headers())
        if st in (200, 201) and isinstance(body, dict) and body.get("id"):
            return "published", {"id": str(body["id"]), "url": body.get("html_url", "")}, "ok"
        return "failed", {}, f"gh comment {st}: {str(body)[:160]}"

    def gh_comment_discussion(self, repo: str, number, body_text: str):
        if not self.gh_token:
            return "parked", {}, "GH_TOKEN not set"
        st, disc = http_json("GET", f"https://api.github.com/repos/{repo}/discussions/{number}", None,
                             self._gh_headers())
        node = disc.get("node_id") if isinstance(disc, dict) else ""
        if not node:
            return "failed", {}, f"gh discussion lookup {st}"
        mut = ("mutation($id: ID!, $b: String!) { addDiscussionComment(input: {discussionId: $id, body: $b}) "
               "{ comment { id url } } }")
        st2, resp = http_json("POST", "https://api.github.com/graphql",
                              {"query": mut, "variables": {"id": node, "b": body_text}}, self._gh_headers())
        c = (((resp.get("data") or {}).get("addDiscussionComment") or {}).get("comment") or {}) if isinstance(resp, dict) else {}
        if c.get("id"):
            return "published", {"id": str(c["id"]), "url": c.get("url", "")}, "ok"
        return "failed", {}, f"gh discussion comment {st2}: {str(resp)[:160]}"

    def gh_follow(self, login: str):
        if not self.gh_token:
            return "parked", {}, "GH_TOKEN not set"
        st, body = http_json("PUT", f"https://api.github.com/user/following/{login}", {},
                             self._gh_headers())
        if st in (202, 204):
            return "published", {"id": login}, "ok"
        return "failed", {}, f"gh follow {st}: {str(body)[:140]}"

    def gh_followers(self, per_page: int = 30) -> list[str]:
        if not self.gh_token:
            return []
        st, items = http_json("GET", f"https://api.github.com/user/followers?per_page={per_page}", None,
                              self._gh_headers())
        if isinstance(items, list):
            return [str(u.get("login", "")) for u in items if u.get("login")]
        return []

    def gh_search_issues(self, q: str, per_page: int = 20) -> list[dict]:
        if not self.gh_token or not q:
            return []
        url = ("https://api.github.com/search/issues?q=" + urllib.parse.quote(q)
               + f"&sort=updated&order=desc&per_page={per_page}")
        st, body = http_json("GET", url, None, self._gh_headers())
        return (body.get("items") or []) if isinstance(body, dict) else []

    # -- buffer (queue lane) ---------------------------------------------------
    def buffer_discover(self) -> dict:
        """{service: channel_id} for connected channels on this token's Buffer
        account (account -> organizations -> channels). Mirrors the legacy
        autopilot discovery; {} on any failure."""
        if not self.buffer_token:
            return {}
        st, orgs_resp = http_json("POST", "https://api.buffer.com/graphql",
                                  {"query": "query { account { organizations { id } } }"},
                                  {"Authorization": f"Bearer {self.buffer_token}"}, timeout=30)
        orgs = (((orgs_resp.get("data") or {}).get("account") or {}).get("organizations") or []) \
            if isinstance(orgs_resp, dict) else []
        out: dict[str, str] = {}
        for o in orgs[:3]:
            if not o.get("id"):
                continue
            st, resp = http_json("POST", "https://api.buffer.com/graphql",
                                 {"query": "query($input: ChannelsInput!) { channels(input: $input) { id service isDisconnected } }",
                                  "variables": {"input": {"organizationId": o["id"]}}},
                                 {"Authorization": f"Bearer {self.buffer_token}"}, timeout=30)
            for c in ((resp.get("data") or {}).get("channels") or []) if isinstance(resp, dict) else []:
                if c.get("isDisconnected"):
                    continue
                out.setdefault(str(c.get("service") or "").lower(), str(c["id"]))
        return out

    def buffer_create(self, item: dict, channels: dict | None = None):
        if not self.buffer_token:
            return "parked", {}, "BUFFER_TOKEN not set"
        channels = channels if channels is not None else self.cfg.get("buffer_channels", {})
        ch = item.get("channel")
        if ch not in channels:
            return "failed", {}, f"no buffer channel_id for {ch!r}"
        inp = {
            "channelId": channels[ch],
            "text": item["text"],
            "assets": [],
            "mode": "customScheduled",
            "schedulingType": "automatic",
            "dueAt": item["due"],
        }
        src = item.get("image_url") or item.get("image") or ""
        if src:
            url = src if src.startswith("https://") else self.cfg.get("buffer_img_base", "") + src
            inp["assets"] = [{"image": {"url": url}}]
            if item.get("alt"):
                inp["assets"][0]["image"]["metadata"] = {"altText": str(item["alt"])[:500]}
        if item.get("url") and item["url"] not in inp["text"]:
            inp["text"] = inp["text"] + "\n\n" + item["url"]
        if item.get("board"):
            inp["metadata"] = {"pinterest": {"boardServiceId": item["board"],
                                             "title": (item.get("pin_title") or item.get("text", ""))[:100],
                                             "url": item.get("link")}}
        # Mutation/response shapes mirrored from stpi press/push.py (proven
        # against Buffer's live schema; ChannelReconnectRequired is a member
        # of the post() query union, NOT the createPost mutation payload).
        fields = ("id status dueAt sentAt createdAt schedulingType "
                  "notificationStatus channelId text")
        mutation = ("mutation($i: CreatePostInput!) { createPost(input: $i) { __typename "
                    f"... on PostActionSuccess {{ post {{ {fields} }} }} "
                    "... on InvalidInputError { message } ... on UnexpectedError { message } "
                    "... on LimitReachedError { message } ... on MutationError { message } } }")
        st, resp = http_json("POST", "https://api.buffer.com/graphql",
                             {"query": mutation, "variables": {"i": inp}},
                             {"Authorization": f"Bearer {self.buffer_token}"}, timeout=45)
        if st >= 400 or not isinstance(resp, dict):
            return "pending_verify", {}, f"graphql {st}: {str(resp)[:180]}"
        if resp.get("errors"):
            # GraphQL errors do not prove the mutation was not applied.
            return "pending_verify", {}, f"graphql errors: {str(resp.get('errors'))[:180]}"
        cp = (resp.get("data") or {}).get("createPost") or {}
        typename = str(cp.get("__typename") or "")
        if typename in ("InvalidInputError", "LimitReachedError", "UnauthorizedError", "NotFoundError"):
            return "failed", {}, f"{typename}: {cp.get('message','')}"
        post = cp.get("post") or {}
        if typename != "PostActionSuccess" or not post.get("id"):
            return "pending_verify", {}, f"typename={typename or 'missing'}: {str(cp)[:160]}"
        # Readback via post() query; confirm channel matches expectation.
        q = f"query($i: PostInput!) {{ post(input: $i) {{ __typename {fields} }} }}"
        st2, rb = http_json("POST", "https://api.buffer.com/graphql",
                            {"query": q, "variables": {"i": {"id": str(post["id"])}}},
                            {"Authorization": f"Bearer {self.buffer_token}"}, timeout=45)
        got = ((rb.get("data") or {}).get("post") or {}) if isinstance(rb, dict) else {}
        if got.get("channelId") and str(got["channelId"]) != str(channels[ch]):
            return "pending_verify", {"id": str(post["id"])}, f"readback channel mismatch {got.get('channelId')}"
        return "published", {"id": str(post["id"]), "url": ""}, "ok"


# --------------------------------------------------------------------------
# Content composition
# --------------------------------------------------------------------------

QUESTIONS = ["How do you handle that today?",
             "What does that look like in your shop?",
             "Where does it break down for you?",
             "How are you managing that right now?"]


def engage_text(action: str, facts: list[str], cfg: dict) -> str | None:
    """Template-ladder engagement copy. Every variant embeds a fact verbatim
    (grounding gate) and contains no links. Longer fact may overflow caps —
    callers enforce per-rail length and fail closed."""
    if not facts:
        return None
    fact = facts[int(time.time() // 3600) % len(facts)] if action == "post" \
        else facts[int(time.time() // 1800) % len(facts)]
    fact = fact.strip()
    q = QUESTIONS[int(time.time() // 7200) % len(QUESTIONS)]
    if action == "post":
        return f"{fact} {q}"
    if action == "self_reply":
        return f"On that note: {fact[0].lower() + fact[1:] if fact else fact}"
    if action == "reply":
        return f"Thanks for sharing this. {fact} {q}"
    if action == "greet":
        return f"Welcome — glad you're here. {fact}"
    return None


def _cap_text(text: str, limit: int = 280) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(". ", 1)[0]
    return (cut + ".") if len(cut) >= 40 else text[:limit].strip()


def interact_text(kind: str, facts: list[str], seed: str, target_text: str = "") -> str | None:
    """Grounded Tier1/Tier2 copy: a fact verbatim inside a short template.
    Deterministic per target (hash-seeded) so a lost state file can never
    produce a second, different reply — the journal hash dedupe then
    blocks any re-send. No links (comment-spam tripwire)."""
    if not facts:
        return None
    n = int(sha(seed)[:8], 16)
    fact = facts[n % len(facts)].strip()
    lower = (fact[0].lower() + fact[1:]) if fact else fact
    if kind == "reply":
        if "?" in (target_text or ""):
            tpl = f"Good question — {lower}"
        else:
            tpl = ["Thanks for the note! " + fact,
                   f"Appreciate it. {fact}",
                   f"Glad this landed — {lower}"][n % 3]
        return _cap_text(tpl)
    if kind == "comment":
        tpl = [f"This is spot on. {fact}",
               f"Ran into this too — {lower}",
               f"Worth adding: {fact}"][n % 3]
        return _cap_text(tpl)
    return None


def press_text(post: dict, cfg: dict) -> tuple[str, str]:
    text = post["text"].strip()
    link = post.get("link") or ""
    return text, link


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------

class Runner:
    def __init__(self, cfg: dict, vdir: Path, dry: bool):
        self.cfg = cfg
        self.vdir = vdir
        self.dry = dry
        self.journal = Journal(vdir / "journal.jsonl")
        self.state = load_json(vdir / "state.json", {"press_pointer": 0})
        self.rails = Rails(cfg)
        self._card_cache: dict[str, bytes] = {}
        self._new_card_files: set[str] = set()

    def save_state(self):
        if not self.dry:
            save_json(self.vdir / "state.json", self.state)

    def emit(self, mode: str, rail: str, item_id: str, text: str, fn, **kw):
        """Journal-intent -> call rail -> journal-result. fn() -> (verdict, ref, detail)."""
        h = sha(f"{self.cfg.get('slug','')}|{mode}|{rail}|{item_id}|{text}")
        if h in self.journal.spent_hashes():
            print(f"  [{mode}/{rail}] {item_id}: SKIP already posted")
            return "skip"
        if self.dry:
            print(f"  [{mode}/{rail}] {item_id}: DRY-RUN would post {text[:70]!r}…")
            return "dry"
        self.journal.add({"event": "intent", "mode": mode, "rail": rail,
                          "item": item_id, "hash": h})
        verdict, ref, detail = fn()
        entry = {"event": "result", "mode": mode, "rail": rail, "item": item_id,
                 "hash": h, "status": verdict, "ref": ref, "detail": str(detail)[:300]}
        self.journal.add(entry)
        print(f"  [{mode}/{rail}] {item_id}: {verdict.upper()} {ref.get('url','') if ref else ''} {str(detail)[:120]}")
        return verdict

    def rail_ready(self, rail: str) -> bool:
        """True when the rail's secrets exist. Unready rails are skipped
        silently (no journal row) — a missing Pixelfed token must never
        spam 'parked' rows or gate the other rails."""
        r = self.rails
        if rail == "pixelfed":
            return bool(r.px_token)
        if rail == "bluesky":
            return bool(r.bsky_id and r.bsky_pw)
        if rail == "mastodon":
            return bool(r.mas_inst and r.mas_tok)
        if rail == "nostr":
            return bool(r.nostr_sk_raw)
        if rail == "buffer":
            return bool(r.buffer_token)
        if rail == "whop":
            return bool(r.whop_key and (r.whop_exp or r.whop_company))
        if rail == "github":
            return bool(r.gh_token)
        return False

    # -- card generation (autonomous media) ----------------------------------
    @staticmethod
    def _card_font(bold: bool, size: int):
        from PIL import ImageFont
        names = ["DejaVuSans-Bold.ttf", "DejaVuSans.ttf"] if bold else ["DejaVuSans.ttf"]
        for n in names:
            p = Path("/usr/share/fonts/truetype/dejavu") / n
            if p.exists():
                return ImageFont.truetype(str(p), size)
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    def make_card(self, text: str) -> bytes | None:
        """Render a branded PNG card for a post. Used when no hosted card URL
        exists — the venture makes its own media (legacy cards.py pattern).
        Deterministic colors from slug unless cfg brand_color [r,g,b] set."""
        try:
            import io as _io
            from PIL import Image, ImageDraw
        except ImportError:
            return None
        key = sha(text)
        if key in self._card_cache:
            return self._card_cache[key]
        W = H = 1200
        color = self.cfg.get("brand_color")
        if not (isinstance(color, (list, tuple)) and len(color) == 3):
            h = int(sha(self.cfg.get("slug", "venture"))[:6], 16)
            color = [40 + (h >> 16) % 120, 40 + (h >> 8) % 120, 60 + h % 140]
        r, g, b = (int(c) for c in color)
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        fg = (24, 24, 28) if lum > 150 else (245, 245, 245)
        img = Image.new("RGB", (W, H), (r, g, b))
        d = ImageDraw.Draw(img)
        brand = str(self.cfg.get("brand_name") or (self.cfg.get("slug", "") or "POST").upper())
        body = re.sub(r"\s+", " ", text).strip()[:200]
        f_brand = self._card_font(True, 46)
        f_body = self._card_font(False, 42)
        f_foot = self._card_font(False, 30)
        d.text((80, 64), brand, font=f_brand, fill=fg)
        d.rectangle([80, 128, 320, 136], fill=fg)
        lines, cur = [], ""
        for w_ in body.split():
            t = (cur + " " + w_).strip()
            if d.textlength(t, font=f_body) <= W - 160:
                cur = t
            else:
                if cur:
                    lines.append(cur)
                cur = w_
            if len(lines) >= 7:
                break
        if cur and len(lines) < 8:
            lines.append(cur)
        y = 220
        for ln in lines:
            d.text((80, y), ln, font=f_body, fill=fg)
            y += 64
        site = re.sub(r"^https?://", "", str(self.cfg.get("site_url", ""))).strip("/").split("/")[0]
        if site:
            d.text((80, H - 110), site, font=f_foot, fill=fg)
        buf = _io.BytesIO()
        img.save(buf, format="PNG")
        data = buf.getvalue()
        self._card_cache[key] = data
        if not self.dry:
            fname = self.card_filename(text)
            dest = self.vdir / "cards" / fname
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                self._new_card_files.add(fname)
        return data

    def card_filename(self, text: str) -> str:
        return f"{self.cfg.get('slug', 'venture')}-{sha(text)[:12]}.png"

    def resolve_image(self, url: str, text: str) -> bytes | None:
        """Hosted card URL wins; otherwise generate. None only if generation
        is disabled/unavailable — pixelfed then fails closed as before."""
        if url:
            try:
                return fetch_bytes(url)
            except Exception as e:
                print(f"  card fetch failed ({url}): {e} — generating instead")
        if self.cfg.get("card_generate", True):
            return self.make_card(text)
        return None

    # -- press ------------------------------------------------------------
    def run_press(self):
        if not self.cfg.get("press_enabled", True):
            print("press: disabled in config")
            return
        bank = load_json(self.vdir / "bank.json", {})
        posts = bank.get("posts", {})
        rotation = bank.get("rotation", [])
        if not posts or not rotation:
            if self.cfg.get("press_autofill", True):
                bank = self.autofill_bank()
                posts = bank.get("posts", {})
                rotation = bank.get("rotation", [])
                if rotation and not self.dry:
                    save_json(self.vdir / "bank.json", bank)
                    print(f"press: autonomous bank generated ({len(rotation)} posts from facts)")
            if not posts or not rotation:
                print("press: no bank.json rotation and no facts to autofill — skip")
                return
        last = self.journal.last_ts("press")
        cadence_h = float(self.cfg.get("press_cadence_hours", 30))
        if last and (now() - last).total_seconds() < cadence_h * 3600:
            print(f"press: not due (cadence {cadence_h}h, last {last.isoformat()})")
            return
        idx = int(self.state.get("press_pointer", int(bank.get("start_index", 0))))
        if idx >= len(rotation):
            print("press: bank spent")
            return
        post = posts[rotation[idx]]
        text, link = press_text(post, self.cfg)
        card = post.get("card", "")
        img = self.resolve_image(card, text)
        print(f"press: item={post['id']} kind={post.get('kind')} pointer={idx}")
        results = []
        for rail in ("pixelfed", "bluesky", "mastodon", "nostr"):
            if not self.rail_ready(rail):
                print(f"press: {rail} not configured — skip rail")
                continue
            if rail == "pixelfed":
                results.append(self.emit("press", rail, post["id"], text,
                                         lambda: self.rails.pixelfed(text, img)))
            elif rail == "bluesky":
                results.append(self.emit("press", rail, post["id"], text,
                                         lambda: self.rails.bluesky(text, img, link)))
            elif rail == "mastodon":
                results.append(self.emit("press", rail, post["id"], text,
                                         lambda: self.rails.mastodon(text, img)))
            else:
                results.append(self.emit("press", rail, post["id"], text,
                                         lambda: self.rails.nostr(text, card)))
        if not self.dry and any(r in SPENT or r == "published" for r in results):
            self.state["press_pointer"] = idx + 1
            self.save_state()
            print(f"press: pointer -> {idx + 1}")

    def autofill_bank(self) -> dict:
        """Autonomous bank: the venture fills its own topics.json-equivalent
        from its configured facts. Deterministic (same input -> same bank),
        grounded (facts verbatim, no invented claims), ~3:1 value:promo.
        Persisted as bank.json by the caller so it stays stable and the
        pointer/dedupe machinery applies unchanged."""
        facts = [str(f).strip() for f in self.cfg.get("facts", []) if str(f).strip()]
        if not facts:
            return {}
        site = self.cfg.get("site_url", "") or ""
        card = self.cfg.get("engage_card_url", "")
        templates = [
            lambda f: f,
            lambda f: f + " If that sounds familiar, you're not alone.",
            lambda f: ("A small thing that makes a big difference: " + f[0].lower() + f[1:]) if f else f,
            lambda f: f + " Small change, daily relief.",
            lambda f: f + " It quietly does the heavy lifting in the background.",
            lambda f: f + " Worth saying out loud, because busy weeks hide it.",
        ]
        posts, rotation = {}, []
        for i in range(18):
            fact = facts[i % len(facts)]
            text = re.sub(r"\s+", " ", templates[i % len(templates)](fact)).strip()
            if len(text) > 480:
                text = text[:480].rsplit(". ", 1)[0] + "."
            pid = f"auto-{i:02d}"
            posts[pid] = {"id": pid, "text": text,
                          "kind": "promo" if i % 4 == 3 else "value",
                          "link": site, "card": card}
            rotation.append(pid)
        return {"posts": posts, "rotation": rotation, "start_index": 0}

    # -- queue (legacy Buffer slate) ---------------------------------------
    def pinterest_board(self) -> str:
        slug = self.cfg.get("slug", "")
        prefixes = [str(p).upper() for p in (self.cfg.get("secret_prefixes") or [])]
        if slug and slug.upper() not in prefixes:
            prefixes = [slug.upper()] + prefixes
        cands = ["PRESS_PINBOARD"]
        for p in prefixes:
            cands += [f"{p}_PINTEREST_BOARD", f"{p}_PINBOARD"]
        return env_first(*cands) or str(self.cfg.get("pinterest_board", "") or "")

    def ensure_buffer_channels(self) -> dict:
        """cfg channels + state-cached discovery; discovers via Buffer API
        when pinterest is still unknown and a token is present."""
        ch = dict(self.cfg.get("buffer_channels") or {})
        for k, v in (self.state.get("buffer_channels") or {}).items():
            ch.setdefault(k, v)
        if not ch.get("pinterest") and self.rails.buffer_token:
            found = self.rails.buffer_discover()
            if found:
                self.state["buffer_channels"] = found
                if not self.dry:
                    self.save_state()
                for k, v in found.items():
                    ch.setdefault(k, v)
                print(f"queue: Buffer channels discovered: {sorted(found)}")
        return ch

    def build_pin_slate(self, channels: dict) -> list[dict]:
        """Default Buffer→Pinterest slate generated from the venture's bank.
        Cards: hosted bank card wins; otherwise a generated card file in
        press/unified/cards/ referenced via jsDelivr (committed by the
        workflow; sends defer one run until the file is live)."""
        board = self.pinterest_board()
        if not board:
            print("queue: no Pinterest board resolved (PRESS_PINBOARD / <P>_PINTEREST_BOARD / <P>_PINBOARD) — slate skipped")
            return []
        repo = self.cfg.get("repo", "")
        bank = load_json(self.vdir / "bank.json", {})
        posts = bank.get("posts", {})
        rotation = bank.get("rotation", [])
        if not posts or not rotation:
            bank = self.autofill_bank()
            posts, rotation = bank.get("posts", {}), bank.get("rotation", [])
            if rotation and not self.dry:
                save_json(self.vdir / "bank.json", bank)
        items = []
        for i, pid in enumerate(rotation[:12]):
            post = posts.get(pid) or {}
            text = post.get("text", "")
            if not text:
                continue
            url = post.get("card", "")
            if not url and repo and self.cfg.get("repo_public", True):
                self.make_card(text)
                url = f"https://cdn.jsdelivr.net/gh/{repo}@main/press/unified/cards/{self.card_filename(text)}"
            if not url:
                continue
            items.append({
                "id": f"pin-{pid}", "channel": "pinterest", "text": text[:500],
                "pin_title": text[:100], "board": board,
                "link": post.get("link") or self.cfg.get("site_url", ""),
                "image_url": url,
                "due": (now() + timedelta(days=i + 1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        if items:
            print(f"queue: default Pinterest slate generated ({len(items)} pins, board {board[:6]}…)")
        return items

    def run_queue(self):
        qpath = self.vdir / self.cfg.get("queue_path", "queue.json")
        q = load_json(qpath, {})
        items = q.get("items", []) if isinstance(q, dict) else []
        live = bool(self.cfg.get("queue_live", False))
        channels = self.ensure_buffer_channels() if (live or items) else dict(self.cfg.get("buffer_channels") or {})
        if not items and self.cfg.get("queue_autogen", True):
            items = self.build_pin_slate(channels)
            if items and not self.dry:
                save_json(qpath, {"items": items})
        if not items:
            print("queue: empty/missing — skip")
            return
        print(f"queue: {len(items)} items (live={live})")
        limits = self.cfg.get("buffer_limits", {"twitter": 280, "x": 280, "linkedin": 3000, "pinterest": 500})
        bump = 0
        dirty = False
        for it in items:
            iid = it.get("id", "?")
            ch = it.get("channel", "")
            problems = []
            if ch not in channels:
                problems.append(f"unknown channel {ch!r}")
            if len(it.get("text", "")) > int(limits.get(ch, 500)):
                problems.append("text over limit")
            if ch == "pinterest":
                if not (it.get("image") or it.get("image_url")):
                    problems.append("pinterest requires image")
                if not it.get("board"):
                    problems.append("pinterest requires board")
            if problems:
                print(f"  [queue/buffer] {iid}: QUARANTINE {'; '.join(problems)} (slate unaffected)")
                if not self.dry and not it.get("quarantined"):
                    it["quarantined"] = "; ".join(problems)
                    dirty = True
                    self.journal.add({"event": "skip", "mode": "queue", "rail": "buffer",
                                      "item": iid, "reason": "; ".join(problems)})
                continue
            if it.get("sent"):
                continue  # sent in an earlier run; never re-attempt
            parked_until = str(it.get("parked_until", "") or "")
            if parked_until:
                try:
                    pu = datetime.fromisoformat(parked_until.replace("Z", "+00:00"))
                except Exception:
                    pu = None
                if pu and pu > now():
                    continue  # failing item parked; attempt budget resets after park
                it["parked_until"] = ""
                it["attempts"] = 0
                dirty = True
            due_raw = str(it.get("due", ""))
            try:
                due = datetime.fromisoformat(due_raw.replace("Z", "+00:00"))
            except Exception:
                due = now()
            if due <= now():
                # stale policy: re-date per item, staggered — never poison slate
                bump += 1
                it["due"] = (now() + timedelta(minutes=15 * bump)).strftime("%Y-%m-%dT%H:%M:%SZ")
                print(f"  [queue/buffer] {iid}: STALE due {due_raw} -> re-dated {it['due']}")
            elif not self.dry:
                pass  # future item: Buffer customScheduled handles the timing
            if not live:
                print(f"  [queue/buffer] {iid}: DRY (queue_live=false) would send to {ch}")
                continue
            if self.dry:
                print(f"  [queue/buffer] {iid}: DRY-RUN would send to {ch} due {it['due']}")
                continue
            src_url = str(it.get("image_url") or it.get("image") or "")
            if (not self.cfg.get("repo_public", True)) and "cdn.jsdelivr.net/gh/" in src_url:
                print(f"  [queue/buffer] {iid}: SKIP — repo private, generated-card hosting unavailable")
                if not it.get("quarantined"):
                    it["quarantined"] = "repo private: card hosting unavailable"
                    dirty = True
                    self.journal.add({"event": "skip", "mode": "queue", "rail": "buffer",
                                      "item": iid, "reason": "repo private: card hosting unavailable"})
                continue
            if "/press/unified/cards/" in src_url and Path(src_url).name in self._new_card_files:
                print(f"  [queue/buffer] {iid}: DEFER — generated card commits after this run")
                self.journal.add({"event": "skip", "mode": "queue", "rail": "buffer",
                                  "item": iid, "reason": "card awaiting commit"})
                continue
            verdict = self.emit("queue", "buffer", iid, it.get("text", ""),
                                lambda it=it: self.rails.buffer_create(it, channels))
            if verdict in ("published", "skip"):
                # 'skip' = hash already spent in an earlier run — mark it sent
                it["sent"] = True
                it.pop("parked_until", None)
                dirty = True
            elif verdict in ("failed", "pending_verify", "parked"):
                it["attempts"] = int(it.get("attempts", 0) or 0) + 1
                lr = self.journal.last_result(mode="queue", rail="buffer", item=iid)
                it["last_error"] = str(lr.get("detail", ""))[:200]
                if it["attempts"] >= 3 or verdict == "pending_verify":
                    # Stop the retry hammering (Buffer rate + journal spam):
                    # park 24h, then a fresh 3-attempt budget.
                    it["parked_until"] = (now() + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    it["attempts"] = 0
                dirty = True
        if not self.dry and dirty:
            if isinstance(q, dict):
                q["items"] = items
            else:
                q = {"items": items}
            save_json(qpath, q)

    # -- engagement ----------------------------------------------------------
    def run_engage(self):
        if not self.cfg.get("engage_enabled", True):
            print("engage: disabled in config")
            return
        facts = self.cfg.get("facts", [])
        max_day = int(self.cfg.get("engage_max_day", 6))
        gap_min = int(self.cfg.get("engage_min_gap_min", 90))
        today = now().strftime("%Y-%m-%d")
        # Daily cap counts ACTIONS (distinct items), not rail-rows: one
        # action legitimately journals one result row per ready rail.
        done_today = len({r.get("item") for r in self.journal.rows
                          if r.get("event") == "result" and r.get("mode") == "engage"
                          and r.get("status") in SPENT
                          and str(r.get("ts", ""))[:10] == today})
        if done_today >= max_day:
            print(f"engage: daily cap {max_day} reached")
            return
        last = self.journal.last_ts("engage")
        if last and (now() - last).total_seconds() < gap_min * 60:
            print(f"engage: spacing gate (<{gap_min}min since last)")
            return
        cycle = ["post", "self_reply", "post", "reply", "post", "greet"]
        action = cycle[done_today % len(cycle)]
        text = engage_text(action, facts, self.cfg)
        if not text:
            print("engage: no facts configured — skip")
            return
        if len(text) > 280:
            print(f"engage: template {len(text)} chars > 280 — fail closed, skip")
            return
        card = self.cfg.get("engage_card_url", "")
        img = self.resolve_image(card, text)
        print(f"engage: action={action} today={done_today}/{max_day}")
        iid = f"{action}-{int(time.time())}"
        # post / self-reply on every secret-enabled rail
        for rail in ("pixelfed", "bluesky", "mastodon", "nostr"):
            if not self.rail_ready(rail):
                print(f"  [engage/{rail}] not configured — skip rail")
                continue
            last_ref = self.journal.last_result(mode="engage", rail=rail) or \
                       self.journal.last_result(mode="press", rail=rail)
            ref = (last_ref.get("ref") or {}) if last_ref else {}
            if action == "self_reply":
                if not ref.get("id"):
                    print(f"  [engage/{rail}] self_reply: no parent ref — falls back to post")
                    action_eff = "post"
                else:
                    action_eff = action
            else:
                action_eff = "post" if action in ("reply", "greet") else action
                if action in ("reply", "greet") and rail != "pixelfed":
                    print(f"  [engage/{rail}] {action}: pixelfed-only in v1 — skipped")
                    continue
            if rail == "pixelfed":
                if action_eff == "reply":
                    tgt = self._pixelfed_reply_target()
                    if not tgt:
                        print("  [engage/pixelfed] reply: no timeline target — skip")
                        continue
                    self.emit("engage", rail, iid, text + tgt["id"],
                              lambda tgt=tgt: self.rails.pixelfed(text, img, reply_to=tgt["id"]))
                elif action_eff == "greet":
                    tgt = self._pixelfed_greet_target()
                    if not tgt:
                        print("  [engage/pixelfed] greet: no new follower/mention — skip")
                        continue
                    self.emit("engage", rail, iid, text + tgt["id"],
                              lambda tgt=tgt: self.rails.pixelfed(tgt["text"], img, reply_to=tgt["id"]))
                else:
                    rt = ref.get("id", "") if action_eff == "self_reply" else ""
                    self.emit("engage", rail, iid, text,
                              lambda rt=rt: self.rails.pixelfed(text, img, reply_to=rt))
            elif rail == "bluesky":
                rr = ref if action_eff == "self_reply" else None
                self.emit("engage", rail, iid, text,
                          lambda rr=rr: self.rails.bluesky(text, img, reply_ref=rr))
            elif rail == "mastodon":
                rt = ref.get("id", "") if action_eff == "self_reply" else ""
                self.emit("engage", rail, iid, text,
                          lambda rt=rt: self.rails.mastodon(text, img, reply_to=rt))
            elif rail == "nostr":
                rt = ref.get("id", "") if action_eff == "self_reply" else ""
                self.emit("engage", rail, iid, text,
                          lambda rt=rt: self.rails.nostr(text, card, reply_to_id=rt))

    def _pixelfed_reply_target(self):
        own_id = None
        me = self.journal.last_result(mode="engage", rail="pixelfed")
        if me:
            own_id = str((me.get("ref") or {}).get("id", ""))
        for st in self.rails.pixelfed_timeline(10):
            if own_id and str(st.get("id")) == own_id:
                continue
            acct = st.get("account", {})
            if acct.get("id") == own_id:
                continue
            return {"id": str(st.get("id", ""))}
        return None

    def _pixelfed_greet_target(self):
        facts = self.cfg.get("facts", [])
        if not facts:
            return None
        for n in self.rails.pixelfed_notifications(10):
            if n.get("type") not in ("follow", "mention"):
                continue
            acct = (n.get("account") or {}).get("acct", "there")
            text = engage_text("greet", facts, self.cfg) or ""
            text = text.replace("Welcome — glad you're here.", f"Welcome aboard, @{acct} — glad you're here.")
            status_id = str((n.get("status") or {}).get("id", ""))
            return {"id": status_id, "text": text[:280]}
        return None

    # -- engagement tiers 1+2: inbound-first + proactive comments -------------
    @staticmethod
    def _icount(counts, rail, kind):
        return counts.get(f"{rail}:{kind}", 0)

    def _interact_counts_today(self) -> dict:
        """Published interact actions today, keyed f"{rail}:{kind}" —
        caps are PER RAIL so early rails in run order cannot starve
        later ones (GitHub/Whop comments were crowded out by Bluesky)."""
        today = now().strftime("%Y-%m-%d")
        counts: dict[str, int] = {}
        seen = set()
        for r in self.journal.rows:
            if r.get("event") != "result" or r.get("mode") != "interact":
                continue
            if r.get("status") not in SPENT or str(r.get("ts", ""))[:10] != today:
                continue
            key = (r.get("rail"), r.get("item"))
            if key in seen:
                continue
            seen.add(key)
            kind = str(r.get("item", "")).split("-", 1)[0]
            if kind in ("reply", "followback", "comment", "whoppost"):
                ck = f"{r.get('rail')}:{kind}"
                counts[ck] = counts.get(ck, 0) + 1
        return counts

    def _interact_emit(self, rail, kind, target_id, text, fn, counts, caps):
        """Journaled, deduped, attempt-capped interaction. Returns verdict.
        Caps are per rail per kind per day (reply/followback/comment/
        whoppost). A target gets 3 attempts across runs, then is done."""
        tkey = f"{rail}:{kind}:{target_id}"
        done = self.state.setdefault("interact_done", {})
        att = self.state.setdefault("interact_attempts", {})
        if tkey in done:
            return "skip"
        if counts.get(f"{rail}:{kind}", 0) >= int(caps.get(kind, 0)):
            return "cap"
        if int(att.get(tkey, 0)) >= 3:
            done[tkey] = now().strftime("%Y-%m-%dT%H:%M:%SZ")
            return "skip"
        verdict = self.emit("interact", rail, f"{kind}-{target_id}", text, fn)
        if verdict == "published":
            done[tkey] = now().strftime("%Y-%m-%dT%H:%M:%SZ")
            counts[f"{rail}:{kind}"] = counts.get(f"{rail}:{kind}", 0) + 1
        elif verdict in ("failed", "pending_verify", "parked"):
            att[tkey] = int(att.get(tkey, 0)) + 1
            if att[tkey] >= 3:
                done[tkey] = now().strftime("%Y-%m-%dT%H:%M:%SZ")
        elif verdict == "skip":
            done[tkey] = now().strftime("%Y-%m-%dT%H:%M:%SZ")
        return verdict

    def run_interact(self):
        if not self.cfg.get("interact_enabled", True):
            print("interact: disabled in config")
            return
        facts = [str(f).strip() for f in self.cfg.get("facts", []) if str(f).strip()]
        if not facts:
            print("interact: no facts configured — fail closed, skip")
            return
        caps = {
            "reply": int(self.cfg.get("interact_tier1_max_day", 6)),
            "followback": int(self.cfg.get("followback_max_day", 5)),
            "comment": int(self.cfg.get("interact_tier2_max_day", 2)),
            "whoppost": int(self.cfg.get("whop_post_max_day", 1)),
        }
        tier1 = bool(self.cfg.get("interact_tier1", True))
        tier2 = bool(self.cfg.get("interact_tier2", True))
        counts = self._interact_counts_today()
        queries = [str(q) for q in (self.cfg.get("discover_queries") or self.cfg.get("keywords")
                                    or [self.cfg.get("slug", "")]) if str(q).strip()]
        repo = (self.cfg.get("repo") or self.cfg.get("ghRepo")
                or KNOWN_REPOS.get(str(self.cfg.get("slug", "")), ""))
        print(f"interact: tier1={tier1} tier2={tier2} already={counts} caps={caps}")
        if tier1:
            self._tier1_bluesky(facts, counts, caps)
            self._tier1_mastodon(facts, counts, caps)
            self._tier1_pixelfed(facts, counts, caps)
            self._tier1_nostr(facts, counts, caps)
            self._tier1_github(facts, counts, caps, repo)
            self._tier1_whop(facts, counts, caps)
        if tier2:
            self._tier2_bluesky(facts, counts, caps, queries)
            self._tier2_mastodon(facts, counts, caps, queries)
            self._tier2_pixelfed(facts, counts, caps, queries)
            self._tier2_nostr(facts, counts, caps, queries)
            self._tier2_github(facts, counts, caps, repo)
            self._tier2_whop(facts, counts, caps)
        if not self.dry:
            self.save_state()

    def _tier1_bluesky(self, facts, counts, caps):
        if not self.rail_ready("bluesky"):
            return
        try:
            own = self.rails._bsky().get("did", "")
        except Exception:
            own = ""
        for n in self.rails.bsky_notifications(30):
            reason = str(n.get("reason", ""))
            author = n.get("author") or {}
            did = str(author.get("did", ""))
            if not did or (own and did == own):
                continue
            if reason == "follow":
                self._interact_emit("bluesky", "followback", did,
                                    f"follow {author.get('handle', did)}",
                                    lambda did=did: self.rails.bsky_follow(did), counts, caps)
            elif reason in ("mention", "reply", "quote"):
                uri, cid = str(n.get("uri", "")), str(n.get("cid", ""))
                text = interact_text("reply", facts, uri, str((n.get("record") or {}).get("text", "")))
                if text and uri:
                    self._interact_emit("bluesky", "reply", uri, text,
                                        lambda text=text, uri=uri, cid=cid: self.rails.bluesky(
                                            text, reply_ref={"uri": uri, "cid": cid}), counts, caps)

    def _tier2_bluesky(self, facts, counts, caps, queries):
        if not self.rail_ready("bluesky"):
            return
        try:
            own = self.rails._bsky().get("did", "")
        except Exception:
            own = ""
        for q in queries:
            if self._icount(counts, "bluesky", "comment") >= caps["comment"]:
                break
            for p in self.rails.bsky_search(q, 25):
                author = p.get("author") or {}
                if own and str(author.get("did", "")) == own:
                    continue
                uri, cid = str(p.get("uri", "")), str(p.get("cid", ""))
                text = interact_text("comment", facts, uri, str((p.get("record") or {}).get("text", "")))
                if text and uri:
                    self._interact_emit("bluesky", "comment", uri, text,
                                        lambda text=text, uri=uri, cid=cid: self.rails.bluesky(
                                            text, reply_ref={"uri": uri, "cid": cid}), counts, caps)

    @staticmethod
    def _strip_html(s: str) -> str:
        return re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", s or "")).strip()

    def _tier1_mastodon(self, facts, counts, caps):
        if not self.rail_ready("mastodon"):
            return
        me = self.rails.mas_me_id()
        for n in self.rails.mas_notifications(30):
            typ = str(n.get("type", ""))
            acct = n.get("account") or {}
            aid = str(acct.get("id", ""))
            if not aid or (me and aid == me):
                continue
            if typ == "follow":
                self._interact_emit("mastodon", "followback", aid,
                                    f"follow {acct.get('acct', aid)}",
                                    lambda aid=aid: self.rails.mas_follow(aid), counts, caps)
            elif typ == "mention":
                st = n.get("status") or {}
                sid = str(st.get("id", ""))
                text = interact_text("reply", facts, sid, self._strip_html(str(st.get("content", ""))))
                if text and sid:
                    self._interact_emit("mastodon", "reply", sid, text,
                                        lambda text=text, sid=sid: self.rails.mastodon(text, reply_to=sid),
                                        counts, caps)

    def _tier2_mastodon(self, facts, counts, caps, queries):
        if not self.rail_ready("mastodon"):
            return
        me = self.rails.mas_me_id()
        for q in queries:
            if self._icount(counts, "mastodon", "comment") >= caps["comment"]:
                break
            for st in self.rails.mas_search(q, 20):
                acct = st.get("account") or {}
                aid = str(acct.get("id", ""))
                sid = str(st.get("id", ""))
                if not sid or (me and aid == me):
                    continue
                text = interact_text("comment", facts, sid, self._strip_html(str(st.get("content", ""))))
                if text:
                    self._interact_emit("mastodon", "comment", sid, text,
                                        lambda text=text, sid=sid: self.rails.mastodon(text, reply_to=sid),
                                        counts, caps)

    def _tier1_pixelfed(self, facts, counts, caps):
        if not self.rail_ready("pixelfed"):
            return
        me = self.rails.px_me_id()
        for n in self.rails.pixelfed_notifications(20):
            typ = str(n.get("type", ""))
            acct = n.get("account") or {}
            aid = str(acct.get("id", ""))
            if not aid or (me and aid == me):
                continue
            if typ == "follow":
                self._interact_emit("pixelfed", "followback", aid,
                                    f"follow {acct.get('acct', aid)}",
                                    lambda aid=aid: self.rails.px_follow(aid), counts, caps)
            elif typ == "mention":
                st = n.get("status") or {}
                sid = str(st.get("id", ""))
                text = interact_text("reply", facts, sid, self._strip_html(str(st.get("content", ""))))
                if text and sid:
                    def _fn(text=text, sid=sid):
                        img = self.resolve_image(self.cfg.get("engage_card_url", ""), text)
                        return self.rails.pixelfed(text, img, reply_to=sid)
                    self._interact_emit("pixelfed", "reply", sid, text, _fn, counts, caps)

    def _tier2_pixelfed(self, facts, counts, caps, queries):
        if not self.rail_ready("pixelfed"):
            return
        me = self.rails.px_me_id()
        needles = [q.lower() for q in queries if q]
        for st in self.rails.px_public_timeline(20):
            if self._icount(counts, "pixelfed", "comment") >= caps["comment"]:
                break
            acct = st.get("account") or {}
            aid = str(acct.get("id", ""))
            sid = str(st.get("id", ""))
            if not sid or (me and aid == me) or st.get("in_reply_to_id"):
                continue
            content = self._strip_html(str(st.get("content", "")))
            if needles and not any(x in content.lower() for x in needles):
                continue
            text = interact_text("comment", facts, sid, content)
            if text:
                def _fn(text=text, sid=sid):
                    img = self.resolve_image(self.cfg.get("engage_card_url", ""), text)
                    return self.rails.pixelfed(text, img, reply_to=sid)
                self._interact_emit("pixelfed", "comment", sid, text, _fn, counts, caps)

    def _tier1_nostr(self, facts, counts, caps):
        if not self.rail_ready("nostr"):
            return
        own = self.rails.nostr_own_pubkey()
        if not own:
            return
        for ev in self.rails.nostr_query({"kinds": [1], "#p": [own], "limit": 25}):
            pk = str(ev.get("pubkey", ""))
            eid = str(ev.get("id", ""))
            if not pk or pk == own or not eid:
                continue
            text = interact_text("reply", facts, eid, str(ev.get("content", "")))
            if text:
                self._interact_emit("nostr", "reply", eid, text,
                                    lambda text=text, eid=eid, pk=pk: self.rails.nostr(
                                        text, reply_to_id=eid, reply_to_pubkey=pk), counts, caps)

    def _tier2_nostr(self, facts, counts, caps, queries):
        if not self.rail_ready("nostr"):
            return
        own = self.rails.nostr_own_pubkey()
        if not own:
            return
        for q in queries:
            if self._icount(counts, "nostr", "comment") >= caps["comment"]:
                break
            for ev in self.rails.nostr_query({"kinds": [1], "search": q, "limit": 25}):
                pk = str(ev.get("pubkey", ""))
                eid = str(ev.get("id", ""))
                if not pk or pk == own or not eid:
                    continue
                text = interact_text("comment", facts, eid, str(ev.get("content", "")))
                if text:
                    self._interact_emit("nostr", "comment", eid, text,
                                        lambda text=text, eid=eid, pk=pk: self.rails.nostr(
                                            text, reply_to_id=eid, reply_to_pubkey=pk), counts, caps)

    def _tier1_github(self, facts, counts, caps, repo):
        if not self.rail_ready("github") or not repo:
            return
        for n in self.rails.gh_notifications(repo, 30):
            subj = n.get("subject") or {}
            url = str(subj.get("url", ""))
            parts = url.rstrip("/").split("/")
            if len(parts) < 2 or not parts[-1].isdigit():
                continue
            number = parts[-1]
            text = interact_text("reply", facts, url, str(subj.get("title", "")))
            if not text:
                continue
            if str(subj.get("type", "")) == "Discussion":
                fn = lambda text=text, number=number: self.rails.gh_comment_discussion(repo, number, text)
            else:
                fn = lambda text=text, number=number: self.rails.gh_comment_issue(repo, number, text)
            v = self._interact_emit("github", "reply", url, text, fn, counts, caps)
            if v in ("published", "skip"):
                self.rails.gh_thread_read(repo, str(n.get("id", "")))
        for login in self.rails.gh_followers(30):
            self._interact_emit("github", "followback", login, f"follow {login}",
                                lambda login=login: self.rails.gh_follow(login), counts, caps)

    def _tier2_github(self, facts, counts, caps, repo):
        if not self.rail_ready("github"):
            return
        repos = [repo] if repo else []
        for r in (self.cfg.get("github_tier2_repos") or []):
            if r and str(r) not in repos:
                repos.append(str(r))
        for r in repos:
            if self._icount(counts, "github", "comment") >= caps["comment"]:
                break
            for it in self.rails.gh_search_issues(f"repo:{r} state:open comments:0", 10):
                url = str(it.get("html_url", ""))
                number = str(it.get("number", ""))
                if not url or not number:
                    continue
                text = interact_text("comment", facts, url, str(it.get("title", "")))
                if text:
                    self._interact_emit("github", "comment", url, text,
                                        lambda text=text, r=r, number=number: self.rails.gh_comment_issue(r, number, text),
                                        counts, caps)

    def _whop_feed(self):
        items = self.rails.whop_list_posts(first=25)
        by_id = {str(p.get("id", "")): p for p in items if p.get("id")}
        own_ids = {str(x) for x in (self.state.get("whop_own_posts") or [])}
        for pid in list(own_ids)[:5]:
            for c in self.rails.whop_list_posts(parent_id=pid, first=10):
                if c.get("id") and str(c["id"]) not in by_id:
                    by_id[str(c["id"])] = c
                    items.append(c)
        return items, by_id, own_ids

    def _whop_track(self, post_id):
        lst = self.state.setdefault("whop_own_posts", [])
        if post_id and post_id not in lst:
            lst.append(post_id)
        self.state["whop_own_posts"] = lst[-200:]

    def _tier1_whop(self, facts, counts, caps):
        if not self.rail_ready("whop"):
            return
        items, by_id, own_ids = self._whop_feed()
        for p in items:
            pid = str(p.get("id", ""))
            parent = str(p.get("parent_id") or "")
            if not pid or not parent or pid in own_ids:
                continue  # comments only, never our own
            parent_post = by_id.get(parent) or {}
            if parent not in own_ids and not parent_post.get("is_poster_admin"):
                continue  # only comments on our own (admin) posts
            text = interact_text("reply", facts, pid, str(p.get("content", "")))
            if not text:
                continue
            def _fn(text=text, pid=pid):
                verdict, ref, detail = self.rails.whop_create(text, parent_id=pid)
                if verdict == "published":
                    self._whop_track(str(ref.get("id", "")))
                return verdict, ref, detail
            self._interact_emit("whop", "reply", pid, text, _fn, counts, caps)

    def _tier2_whop(self, facts, counts, caps):
        if not self.rail_ready("whop"):
            return
        items, by_id, own_ids = self._whop_feed()
        for p in items:
            if self._icount(counts, "whop", "comment") >= caps["comment"]:
                break
            pid = str(p.get("id", ""))
            if not pid or p.get("parent_id") or pid in own_ids or p.get("is_poster_admin"):
                continue  # top-level member posts only
            text = interact_text("comment", facts, pid, str(p.get("content", "")))
            if not text:
                continue
            def _fn(text=text, pid=pid):
                verdict, ref, detail = self.rails.whop_create(text, parent_id=pid)
                if verdict == "published":
                    self._whop_track(str(ref.get("id", "")))
                return verdict, ref, detail
            self._interact_emit("whop", "comment", pid, text, _fn, counts, caps)
        # At most one top-level grounded post/day — actual posting to Whop.
        if self._icount(counts, "whop", "whoppost") < caps["whoppost"]:
            day = now().strftime("%Y%m%d")
            n = int(sha(f"whoppost-{day}")[:8], 16)
            f1 = facts[n % len(facts)].strip()
            f2 = facts[(n + 1) % len(facts)].strip()
            content = _cap_text(f"{f1} {f2}" if f2 != f1 else f1, 1500)
            def _fn2(content=content):
                verdict, ref, detail = self.rails.whop_create(content)
                if verdict == "published":
                    self._whop_track(str(ref.get("id", "")))
                return verdict, ref, detail
            self._interact_emit("whop", "whoppost", day, content, _fn2, counts, caps)

    # -- status ---------------------------------------------------------------
    def status(self):
        j = self.journal
        print(f"venture={self.cfg.get('slug')} press_pointer={self.state.get('press_pointer')}")
        for mode in ("press", "queue", "engage"):
            rs = j.results(mode=mode)
            print(f"  {mode}: published={sum(1 for r in rs if r['status']=='published')} "
                  f"pending_verify={sum(1 for r in rs if r['status']=='pending_verify')} "
                  f"failed={sum(1 for r in rs if r['status']=='failed')} "
                  f"parked={sum(1 for r in rs if r['status']=='parked')}")
        print(f"  engage today: {j.today_count('engage')}/{self.cfg.get('engage_max_day', 6)}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(HERE / "unified-config.json"))
    ap.add_argument("--dir", default=str(HERE), help="venture dir (journal/state/bank live here)")
    ap.add_argument("--mode", choices=["all", "press", "queue", "engage", "interact"], default="all")
    ap.add_argument("--go", action="store_true", help="actually post (default dry-run)")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    vdir = Path(args.dir)
    cfg = load_json(Path(args.config), {})
    if not cfg:
        print(f"config missing: {args.config}", file=sys.stderr)
        return 2
    r = Runner(cfg, vdir, dry=not args.go)
    if args.status:
        r.status()
        return 0
    if args.mode in ("all", "interact"):
        r.run_interact()
    if args.mode in ("all", "engage"):
        r.run_engage()
    if args.mode in ("all", "press"):
        r.run_press()
    if args.mode in ("all", "queue"):
        r.run_queue()
    return 0


if __name__ == "__main__":
    sys.exit(main())
