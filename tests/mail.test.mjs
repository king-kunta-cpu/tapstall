// v2.0.0 worker/mail.js: the SMTP dialogue over a scripted socket, MIME, lanes and budget.
import './fixtures/clock.mjs'; // first: a steady clock, see the file
import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as M from '../worker/mail.js';

function scripted(replies) {
  const wrote = [];
  const enc = new TextEncoder();
  let i = 0;
  const readable = new ReadableStream({ pull(c) { if (i < replies.length) c.enqueue(enc.encode(replies[i++])); else c.close(); } });
  const writable = new WritableStream({ write(chunk) { wrote.push(new TextDecoder().decode(chunk)); } });
  return { conn: M.mailConn(readable, writable, 2000), wrote };
}
function kv() {
  const m = new Map();
  return { _m: m, async get(k, t) { const v = m.get(k); return v == null ? null : (t === 'json' ? JSON.parse(v) : v); },
    async put(k, v) { m.set(k, String(v)); }, async delete(k) { m.delete(k); },
    async list({ prefix }) { return { keys: [...m.keys()].filter((k) => k.startsWith(prefix)).map((name) => ({ name })) }; } };
}

test('smtp: EHLO, AUTH PLAIN, MAIL/RCPT/DATA with dot-stuffing', async () => {
  const { conn, wrote } = scripted(['220 hi\r\n', '250-smtp.gmail.com\r\n250-AUTH PLAIN LOGIN\r\n250 8BITMIME\r\n', '235 ok\r\n',
    '250 ok\r\n', '250 ok\r\n', '354 go\r\n', '250 queued\r\n', '221 bye\r\n']);
  const s = await M.smtpSession(conn, { user: 'a@gmail.com', pass: 'p' });
  await s.send('a@gmail.com', 'b@shop.co.zw', 'Subject: x\r\n\r\n.leading dot\r\nok');
  await s.quit();
  const all = wrote.join('');
  assert.match(all, /AUTH PLAIN /);
  assert.match(all, /MAIL FROM:<a@gmail\.com> BODY=8BITMIME/);
  assert.match(all, /RCPT TO:<b@shop\.co\.zw>/);
  assert.match(all, /\r\n\.\.leading dot\r\n/, 'a line starting with a dot is stuffed');
  assert.match(all, /\r\n\.\r\n/);
});

test('smtp: a 535 is an auth failure, a 550 at RCPT is permanent', async () => {
  const a = scripted(['220 hi\r\n', '250 AUTH PLAIN\r\n', '535 bad\r\n']);
  await assert.rejects(M.smtpSession(a.conn, { user: 'u', pass: 'p' }), (e) => e.authFail === true);
  const b = scripted(['220 hi\r\n', '250 AUTH PLAIN\r\n', '235 ok\r\n', '250 ok\r\n', '550 no such user\r\n', '250 reset\r\n']);
  const s = await M.smtpSession(b.conn, { user: 'u', pass: 'p' });
  await assert.rejects(s.send('u@x.lv', 'gone@x.com', 'x'), (e) => e.permanent === true && e.stage === 'rcpt');
});

test('mime: headers cannot be injected, UTF-8 subjects are encoded, unsubscribe is RFC 8058', () => {
  const m = M.buildMail({ from: 'a@gmail.com', fromName: 'Tapstall', to: 'b@shop.co.zw', subject: 'Hi\r\nBcc: evil@x.com — café',
    text: 'body', unsubscribe: { url: 'https://t.example/u/1/abc' }, messageId: '<1@t>' });
  assert.doesNotMatch(m, /^Bcc:/m, 'a newline in a subject is not a new header');
  assert.match(m, /^Subject: =\?UTF-8\?B\?/m);
  assert.match(m, /^List-Unsubscribe: <https:\/\/t\.example\/u\/1\/abc>/m);
  assert.match(m, /^List-Unsubscribe-Post: List-Unsubscribe=One-Click/m);
  assert.throws(() => M.buildMail({ from: 'a@gmail.com', to: 'not an address', subject: 's', text: 't' }));
});

test('lanes: nothing armed is a quiet no-op; transactional mail uses the full hourly lane; outreach kind is refused', async () => {
  const env0 = { STORES: kv(), ORDERS: kv() };
  assert.deepEqual(await M.mailSend(env0, { to: 'a@b.co', subject: 's', text: 't' }), { sent: false, why: 'no_lane' });
  const sent = [];
  const env = { STORES: kv(), ORDERS: kv(), MAILBOXES: JSON.stringify([{ id: 'zz9', hourly: 2 }]), MAILBOX_ZZ9_USER: 'x@gmail.com', MAILBOX_ZZ9_PASS: 'p',
    MAIL_TEST_OPEN: async () => ({ async send(f, t, mime) { sent.push(t); return 'ok'; }, async quit() {} }) };
  const now = Date.UTC(2031, 0, 1, 10, 5);
  assert.equal((await M.mailSend(env, { to: 'a@b.co', subject: 's', text: 't', kind: 'outreach' }, { now })).why, 'outreach_removed_2026-12-29', 'the cold kind is refused outright (2026-12-29 certification)');
  assert.equal((await M.mailSend(env, { to: 'a@b.co', subject: 's', text: 't' }, { now })).sent, true);
  assert.equal((await M.mailSend(env, { to: 'c@d.co', subject: 's', text: 't' }, { now })).sent, true);
  assert.equal((await M.mailSend(env, { to: 'e@f.co', subject: 's', text: 't' }, { now })).why, 'lanes_full');
  assert.equal(env.STORES._m.get('mail:h:zz9:2031-01-01T10'), '2');
  assert.equal((await M.mailSend(env, { to: 'not-an-address', subject: 's', text: 't' }, { now })).permanent, true);
});

test('drain: an empty queue costs one read and no list; a queued message sets the flag the tick reads', async () => {
  const env = { STORES: kv(), ORDERS: kv(), MAILBOXES: JSON.stringify([{ id: 'xx7', hourly: 5 }]), MAILBOX_XX7_USER: 'x@gmail.com', MAILBOX_XX7_PASS: 'p',
    MAIL_TEST_OPEN: async () => { throw new Error('greeting 421: busy'); } };
  let lists = 0; const list0 = env.ORDERS.list; env.ORDERS.list = async (a) => { lists++; return list0(a); };
  const idle = await M.mailDrain(env, 3);
  assert.equal(idle.idle, true); assert.equal(lists, 0, 'no flag, no list');
  assert.equal((await M.mailDeliver(env, { to: 'a@b.co', subject: 's', text: 't' })).queued, true);
  assert.ok(env.ORDERS._m.get('mailflag:queued'), 'enqueue sets the flag');
  await M.mailDrain(env, 3); assert.equal(lists, 1, 'the flag earns a list');
  assert.ok(env.ORDERS._m.get('mailflag:queued'), 'mail still parked, flag stays');
  env.MAIL_TEST_OPEN = async () => ({ async send() { return 'ok'; }, async quit() {} });
  await env.STORES.delete('mail:lane:xx7');
  const d = await M.mailDrain(env, 3);
  assert.equal(d.sent, 1); assert.equal(env.ORDERS._m.get('mailflag:queued'), undefined, 'an emptied queue clears the flag');
  env.ORDERS._m.set('mailq:zz', JSON.stringify({ to: 'c@d.co', subject: 's', text: 't', tries: 1 }));   // a message whose flag was lost
  assert.equal((await M.mailDrain(env, 3)).idle, true);
  assert.equal((await M.mailDrain(env, 3, { full: true })).sent, 1, 'the nightly full drain finds it anyway');
});

test('lanes: a busy hour parks transactional mail, the drain sends it later; a 535 parks the lane', async () => {
  let fail = 'busy';
  const env = { STORES: kv(), ORDERS: kv(), MAILBOXES: JSON.stringify([{ id: 'yy8', hourly: 5 }]), MAILBOX_YY8_USER: 'x@gmail.com', MAILBOX_YY8_PASS: 'p',
    MAIL_TEST_OPEN: async () => { if (fail === 'busy') { const e = new Error('greeting 421: busy'); throw e; }
      if (fail === 'auth') { const e = new Error('auth 535'); e.authFail = true; throw e; }
      return { async send() { return 'ok'; }, async quit() {} }; } };
  const r = await M.mailDeliver(env, { to: 'a@b.co', subject: 's', text: 't' });
  assert.equal(r.queued, true, JSON.stringify(r));
  await env.STORES.delete('mail:lane:yy8');          // the cooldown passes
  fail = '';
  const d = await M.mailDrain(env, 4);
  assert.equal(d.sent, 1, JSON.stringify(d));
  assert.equal([...env.ORDERS._m.keys()].filter((k) => k.startsWith('mailq:')).length, 0);
  fail = 'auth';
  await M.mailSend(env, { to: 'a@b.co', subject: 's', text: 't' });
  const stt = (await M.mailStatus(env)).lanes[0].state;
  assert.ok(stt.auth_failed && Date.parse(stt.cooldown_until) > Date.now() + 5 * 3600e3, 'a wrong password parks the lane for hours instead of hammering it');
  assert.equal((await M.mailSend(env, { to: 'a@b.co', subject: 's', text: 't' })).why, 'lanes_full');
  await M.mailResume(env);
  assert.equal((await M.mailStatus(env)).lanes[0].state.cooldown_until, undefined);
});

test('mx: NXDOMAIN and null MX are undeliverable, a resolver failure is not a verdict', async () => {
  const ans = (j) => async () => new Response(JSON.stringify(j));
  assert.equal(await M.mxOk('nx-test-1.co.zw', ans({ Status: 3 })), false);
  assert.equal(await M.mxOk('nullmx-test.co.zw', ans({ Status: 0, Answer: [{ type: 15, data: '0 .' }] })), false);
  assert.equal(await M.mxOk('good-test.co.zw', ans({ Status: 0, Answer: [{ type: 15, data: '10 mx.good-test.co.zw.' }] })), true);
  assert.equal(await M.mxOk('flaky-test.co.zw', async () => { throw new Error('down'); }), true);
});

test('v2.2.0 gmail lane: provider preset, runner secret names, app-password spaces, rolling-day clamp', () => {
  const [l] = M.mailLanes({ MAILBOXES: JSON.stringify([{ id: 'owner', provider: 'gmail', hourly: 60 }]),
    GMAIL_OWNER_USER: 'Shop.Box@gmail.com', GMAIL_OWNER_APP_PASSWORD: 'abcd efgh ijkl mnop' });
  assert.equal(l.host, 'smtp.gmail.com');
  assert.equal(l.imapHost, 'imap.gmail.com');
  assert.equal(l.port, 465);
  assert.equal(l.pass, 'abcdefghijklmnop', 'the display spaces Google shows are stripped');
  assert.equal(l.hourly, M.MAIL_PROVIDERS.gmail.hourlyMax, 'clamped');
  assert.ok(l.hourly * 24 < 500, "no rolling 24 h can reach Google's ~500");
  const [d] = M.mailLanes({ MAILBOXES: '[{"id":"gm1"}]', MAILBOX_GM1_USER: 'a@gmail.com', MAILBOX_GM1_PASS: 'p' });
  assert.equal(d.host, 'smtp.gmail.com', 'no host = gmail; MAILBOX_<ID>_* names still work');
  assert.equal(d.hourly, 6, 'default 6/hour leaves room for the runner');
  assert.equal(M.mailLanes({ MAILBOXES: '[{"id":"owner","provider":"gmail"}]', GMAIL_OWNER_USER: 'a@gmail.com' }).length, 0, 'off until both secrets exist');
});

test('2026-12-29 certification: the generated MAILBOXES carries only the owner transactional lane', async () => {
  const src = (await import('node:fs')).readFileSync(new URL('../scripts/gen_wrangler_toml.py', import.meta.url), 'utf8');
  assert.match(src, /c\.get\("id"\) == "owner"/, 'gen keeps only the owner lane from the environment');
  assert.doesNotMatch(src, /OUTREACH_LV =|OUTREACH_DAILY =/, 'no outreach vars are generated');
  { // functional: a stale MAILBOXES carrying cold lanes still generates owner-only config
    const { spawnSync } = await import('node:child_process');
    const fs = await import('node:fs'); const os = await import('node:os'); const path = await import('node:path');
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'tapgen-'));
    try {
      const r = spawnSync('python3', [new URL('../scripts/gen_wrangler_toml.py', import.meta.url).pathname], { cwd: tmp, encoding: 'utf8',
        env: { ...process.env, NAME: 'tapstall', STORES_ID: 's', ORDERS_ID: 'o', MAILBOXES: JSON.stringify([{ id: 'gm1', provider: 'gmail' }, { id: 'owner', provider: 'gmail', hourly: 6 }]) } });
      assert.equal(r.status, 0, String(r.stderr || r.error || 'gen failed'));
      const toml = fs.readFileSync(path.join(tmp, 'wrangler.toml'), 'utf8');
      assert.match(toml, /"id": "owner"/, 'owner lane generated from the environment');
      assert.doesNotMatch(toml, /gm1/, 'cold lane dropped even when the environment still carries it');
    } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
  }
  const env = { MAILBOXES: '[{"id":"owner","provider":"gmail","hourly":6}]', GMAIL_OWNER_USER: 'box@gmail.com', GMAIL_OWNER_APP_PASSWORD: 'abcdabcdabcdabcd', ORDERS: kv(), STORES: kv() };
  assert.deepEqual(M.mailLanes(env).map((l) => l.id), ['owner']);
  assert.equal((await M.mailSend(env, { to: 'a@shop.co.zw', subject: 's', text: 't', kind: 'outreach' })).why, 'outreach_removed_2026-12-29');
});
