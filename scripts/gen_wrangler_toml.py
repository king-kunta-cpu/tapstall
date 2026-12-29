#!/usr/bin/env python3
"""Generate wrangler.toml for the one Tapstall Worker.

Env: NAME, STORES_ID, ORDERS_ID, optional PUBLIC_ORIGIN. BUILD=0 is the manual
wrangler escape hatch (source instead of bundle); deploys use the bundle.
"""
import os

name = os.environ["NAME"]
sid, oid = os.environ["STORES_ID"], os.environ["ORDERS_ID"]
origin = os.environ.get("PUBLIC_ORIGIN", "").strip()
MAIN = "worker/worker.js" if os.environ.get("BUILD", "1") == "0" else ".build/worker.js"

out = f'''name = "{name}"
main = "{MAIN}"
compatibility_date = "2025-06-01"
workers_dev = true

# main points at the BUILT bundle, not the source: the suites run .build/worker.js,
# and production must ship the same bytes they just read.
[[kv_namespaces]]
binding = "STORES"
id = "{sid}"

[[kv_namespaces]]
binding = "ORDERS"
id = "{oid}"

# v2.3.0: the WhatsApp shop bot's conversations. One SQLite-backed Durable Object per buyer chat
# holds the cart and the step, so a chat costs no KV writes (the whole account has 1,000 a day and
# the shops' orders need them). Free plan: SQLite-backed classes only. The binding exists even
# before the WA_* secrets do; without them /wa/hook answers 503 and nothing runs.
[[durable_objects.bindings]]
name = "WA_BOT"
class_name = "WaBot"

# 2026-11-06 (build step 2): the SQL store. Leads and the Proof Check ledger, off KV's 1,000 writes a day.
[[durable_objects.bindings]]
name = "TS_DB"
class_name = "TsDb"

[[migrations]]
tag = "wa-v1"
new_sqlite_classes = ["WaBot"]

[[migrations]]
tag = "db-v1"
new_sqlite_classes = ["TsDb"]

[triggers]
crons = ["15 6,12,18,0 * * *", "5 * * * *"]

[observability]
# Quota-first: invocation logs are off; /__selftest + ops health are the witness.
enabled = false
'''
# 2026-12-29 certification: the cold-outreach lanes, their enable/daily vars and the postal
# var were removed with the hunt/outreach engine. Only the owner transactional lane
# (merchant mail) remains, so MAILBOXES is fixed here and never taken from the environment.
mailboxes = '[{"id":"owner","provider":"gmail","fromName":"Tapstall","hourly":6}]'
out += "
[vars]
"
if origin:
    out += f'PUBLIC_ORIGIN = "{origin}"
'
out += "MAILBOXES = '" + mailboxes + "'
"

open("wrangler.toml", "w").write(out)
print("wrangler.toml regenerated for %s" % name)
