# Mail — how Tapstall sends, and what it refuses to do (v2.2.0)

One personal Gmail box, one job: account/merchant mail (PIN reset links, email verification,
payment claim links, cancellation notices) over SMTP (`worker/mail.js`). Cold first-touch outreach,
the GitHub runner and IMAP reply reading were removed on 2026-12-29 (outreach-free certification).
Until v2.1 the Worker used an inbox.lv box; it was retired on 2026-10-29.

## The Gmail route (no Google Cloud account)

`smtp.gmail.com:465` (implicit TLS) and `imap.gmail.com:993`, signed in with a 16-character Google
**app password**. There is no Google Cloud project, no OAuth client and no billing. You need:

1. A Gmail account with **2-Step Verification** on (myaccount.google.com/security).
2. An app password from **myaccount.google.com/apppasswords** (name it "Tapstall").
3. Two Worker secrets: `GMAIL_OWNER_USER` (the address) and `GMAIL_OWNER_APP_PASSWORD` (the app
   password; the spaces Google shows are fine, they are stripped).


## Lanes

`MAILBOXES` (a `[vars]` JSON array written by `scripts/gen_wrangler_toml.py`, overridable with the
repo variable `MAILBOXES`) lists the Worker's lanes:

```json
[{"id":"owner","provider":"gmail","fromName":"Tapstall","hourly":6}]
```

`"provider":"gmail"` fills in the hosts. A lane reads `GMAIL_<ID>_USER` / `GMAIL_<ID>_APP_PASSWORD`
(the names the runner reads too, so both share the box), or `MAILBOX_<ID>_USER` / `MAILBOX_<ID>_PASS`.
A lane with no secrets is simply off; nothing else breaks.

- **Hourly cap.** Personal Gmail allows about 500 recipients per rolling 24 hours across every client
  (this Worker, the runner, the web inbox). A gmail lane is clamped to 18/hour (18 × 24 = 432), and
  the Worker defaults to 6/hour so the runner and manual sending keep most of the day. Account mail is the only mail, so a reset link is never queued behind anything else.
- **Queue.** A message that cannot leave now (cap reached, SMTP hiccup) is parked as `mailq:<id>`
  and retried by the cron. It is never dropped silently.
- **Auth failure park.** If Google rejects the login (`535 5.7.8`), the lane is parked for **6 hours**
  (`auth_failed`, `cooldown_until`) instead of retrying every tick; repeated bad logins get a Google
  account challenged. It clears itself; make a new app password in the meantime.
- **Quota.** `550 5.4.5 Daily sending quota exceeded` cools the lane down; Google lifts it within 24 h.

## Where to look

- `/ops/api/health` → `pipeline.mail` (lane state, sent this hour, park), `pipeline.mail_queue`,
  `pipeline.dispatch_last`, `pipeline.whop_unmatched`.
- `POST /ops/api/mail` (ops cookie + `x-tapstall-confirm: 1`): `{"action":"test","to":"you@…"}`
  sends one message now; `{"action":"resume"}` clears a park after fixing the password.
- `/leads`: the leads desk where sellers and the owner work prospects by WhatsApp, phone or mail.

## What is not here, on purpose

- No Gmail scraping and no Google Sheets. The CRM Sheet was removed in v2.0.0. A merchant's own
  menu may still be a published Google Sheet; that is their catalogue, not ours.
- No sending to role addresses of unrelated companies, news sites or platforms. The gate rejects
  an address whose domain does not belong to the business.
