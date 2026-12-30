// Tenant pools, wired end to end (2026-12-29): the real bundled Worker, an in-memory
// KV stub and the real TsDb Durable Object (node:sqlite stand-in, as in tsdb.test.mjs).
// Covers the ops provision door, the claim inside POST /api/register (+ idempotent
// retry), tier isolation, pool-empty fallback to create-on-demand, shell invisibility,
// the cron sweep skip + nightly demo reap, and the paid force-only reap gate.
import { test, before } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { DatabaseSync } from 'node:sqlite';

// A steady clock anchored at 00:20 UTC on the 15th — the 00:xx slot is the nightly
// one in runCron, so the demo reap branch runs under this clock (the shared fixture
// anchors at noon, which would never take it).
{
  const RealDate = Date;
  const startReal = RealDate.now();
  const anchor = new RealDate(startReal);
  anchor.setUTCDate(15);
  anchor.setUTCHours(0, 20, 0, 0);
  const offset = anchor.getTime() - startReal;
  class SteadyDate extends RealDate {
    constructor(...args) { if (args.length === 0) super(RealDate.now() + offset); else super(...args); }
    static now() { return RealDate.now() + offset; }
  }
  globalThis.Date = SteadyDate;
}

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const dir = mkdtempSync(join(tmpdir(), 'tenants-live-'));
const bundle = join(dir, 'worker.js');
let W, mod, ns;

const sqlStorage = () => {
  const db = new DatabaseSync(':memory:');
  return { db, exec(q, ...args) {
    const st = db.prepare(q);
    const rows = /^\s*(select|with)\b/i.test(q) ? st.all(...args) : (st.run(...args), []);
    return { toArray: () => rows.map((r) => ({ ...r })), one: () => rows[0], [Symbol.iterator]: () => rows[Symbol.iterator]() };
  } };
};
const doNamespace = (Cls, env) => {
  const objs = new Map(); let calls = 0;
  return { idFromName: (n) => n, get(id) {
    if (!objs.has(id)) { const sql = sqlStorage(); objs.set(id, { obj: new Cls({ storage: { sql } }, env), sql }); }
    const o = objs.get(id);
    return { fetch: (u, init) => { calls++; return o.obj.fetch(new Request(u, init)); } };
  }, get calls() { return calls; }, objs };
};
const kv = () => { const m = new Map(); let writes = 0; return { m, get writes() { return writes; },
  async get(k, t) { const v = m.get(k); if (v == null) return null; return t === 'json' ? JSON.parse(v.v) : v.v; },
  async put(k, v, o) { writes++; m.set(k, { v: typeof v === 'string' ? v : JSON.stringify(v), md: o && o.metadata }); },
  async delete(k) { m.delete(k); },
  async list({ prefix = '' } = {}) { return { keys: [...m.keys()].filter((k) => k.startsWith(prefix)).map((name) => ({ name, metadata: m.get(name).md })), list_complete: true }; } }; };

const env = {
  STORES: kv(),
  ORDERS: kv(),
  ADMIN_SECRET: 'test-secret',
  REG_RL: { windowSec: 3600, max: 100000 },
  REG_RL_DAY: { windowSec: 86400, max: 100000 },
  PUBLIC_ORIGIN: 'https://tapstall.test',
};

before(async () => {
  execFileSync('bash', [join(root, 'scripts/build_bundle.sh'), dir], { cwd: root, stdio: 'pipe' });
  assert.ok(existsSync(bundle), 'build produced no bundle');
  mod = await import(pathToFileURL(bundle).href + '?tenantslive');
  W = mod.default;
  ns = doNamespace(mod.TsDb, env);
  env.TS_DB = ns;
});

async function call(path, { method = 'GET', body, cookie, confirm, ip } = {}) {
  const h = { 'content-type': 'application/json', 'cf-connecting-ip': ip || '196.0.0.1' };
  if (cookie) h.cookie = cookie;
  if (confirm) h['x-tapstall-confirm'] = '1';
  const req = new Request('https://tapstall.test' + path, {
    method, headers: h,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const res = await W.fetch(req, env, { waitUntil: () => {} });
  const text = await res.text();
  let json = null;
  try { json = JSON.parse(text); } catch (e) { /* html pages */ }
  const setCookie = (typeof res.headers.getSetCookie === 'function' ? res.headers.getSetCookie().join(', ') : res.headers.get('set-cookie')) || '';
  return { status: res.status, json, text, setCookie };
}

let cookie = null;
let paidShells = [];
let claimedPaid = null;
let otherPaid = null;
const storeDoc = (handle) => env.STORES.m.has('store:' + handle) ? JSON.parse(env.STORES.m.get('store:' + handle).v) : null;
const poolSql = () => ns.objs.get('main').sql;
const nearDays = (ms, days) => Math.abs(ms - (Date.now() + days * 864e5)) < 60e3;

test('ops door: anonymous and unconfirmed provision attempts are refused', async () => {
  const anon = await call('/ops/api/tenants', { method: 'POST', confirm: true, body: { action: 'provision', tier: 'paid', count: 1 } });
  assert.equal(anon.status, 401);
  const login = await call('/ops/login', { method: 'POST', body: { secret: 'test-secret' } });
  assert.equal(login.status, 200, login.text);
  const m = login.setCookie.match(/tp_ops=([^;,]+)/);
  assert.ok(m, 'login issued the ops cookie');
  cookie = 'tp_ops=' + m[1];
  const noConfirm = await call('/ops/api/tenants', { method: 'POST', cookie, body: { action: 'provision', tier: 'paid', count: 1 } });
  assert.equal(noConfirm.status, 403);
  const counts = await call('/ops/api/tenants', { cookie });
  assert.equal(counts.status, 200);
  assert.deepEqual(counts.json.pools, { demo: { unclaimed: 0, claimed: 0 }, paid: { unclaimed: 0, claimed: 0 } });
});

test('provision writes credential-less shells flagged in list metadata', async () => {
  const r = await call('/ops/api/tenants', { method: 'POST', cookie, confirm: true, body: { action: 'provision', tier: 'paid', count: 2 } });
  assert.equal(r.status, 200, r.text);
  assert.equal(r.json.made.length, 2);
  assert.equal(r.json.pools.paid.unclaimed, 2);
  paidShells = r.json.made;
  const doc = storeDoc(paidShells[0]);
  assert.equal(doc.pin, null, 'an unclaimed shell cannot be signed into');
  assert.equal(doc.admin_token, '');
  assert.equal(doc.tenant_pool.state, 'unclaimed');
  assert.equal(env.STORES.m.get('store:' + paidShells[0]).md.pool, 1, 'the cron skip flag rides the list metadata');
});

test('register claims a paid shell: identity stamped, PIN shown once, tier terms applied', async () => {
  const r = await call('/api/register', { method: 'POST', body: {
    shop_name: 'Sima Styles', whatsapp: '263771234567', owner_email: 'sima@example.com',
    tenant_payer_ref: 'whop_tx_1',
  } });
  assert.equal(r.status, 201, r.text);
  claimedPaid = r.json.handle;
  assert.ok(paidShells.includes(claimedPaid), 'the shop lives at a pre-created shell handle');
  otherPaid = paidShells.find((h) => h !== claimedPaid);
  assert.ok(otherPaid, 'a second unclaimed paid shell remains');
  assert.equal(r.json.tenant_claimed, true);
  assert.equal(typeof r.json.pin, 'string');
  assert.ok(r.json.pin.length >= 6);
  const doc = storeDoc(claimedPaid);
  assert.equal(doc.shop_name, 'Sima Styles');
  assert.equal(doc.owner_email, 'sima@example.com');
  assert.equal(doc.plan, 'free60');
  assert.ok(nearDays(doc.paid_until, 60), 'paid tier carries the free60 term');
  assert.equal(doc.tenant_pool.state, 'claimed');
  assert.equal(doc.tenant_pool.claim_ref, 'whop_tx_1');
  assert.ok(doc.pin && doc.pin !== r.json.pin, 'the stored PIN is a record, never the shown PIN');
  const counts = await call('/ops/api/tenants', { cookie });
  assert.deepEqual(counts.json.pools.paid, { unclaimed: 1, claimed: 1 });
});

test('a retried claim reference resolves to the same store and never re-shows the PIN', async () => {
  const r = await call('/api/register', { method: 'POST', body: {
    shop_name: 'Someone Else', whatsapp: '263771234567',
    tenant_payer_ref: 'whop_tx_1',
  } });
  assert.equal(r.status, 200, r.text);
  assert.equal(r.json.reused, true);
  assert.equal(r.json.handle, claimedPaid);
  assert.equal(r.json.pin, undefined);
  assert.equal(storeDoc(claimedPaid).shop_name, 'Sima Styles', 'a retry never re-stamps identity');
  const counts = await call('/ops/api/tenants', { cookie });
  assert.deepEqual(counts.json.pools.paid, { unclaimed: 1, claimed: 1 }, 'a retry consumes no second shell');
});

test('unclaimed shells are invisible: storefront, config and lookup all 404 them', async () => {
  const shell = otherPaid;
  assert.equal((await call('/s/' + shell)).status, 404);
  assert.equal((await call('/s/' + shell + '/config.json')).status, 404);
  const lookup = await call('/api/lookup?handle=' + shell);
  assert.equal(lookup.status, 404);
  assert.equal((await call('/s/' + claimedPaid)).status, 200, 'the claimed shop serves normally');
});

test('demo tier claims demo terms and never touches the paid pool; empty pool creates on demand', async () => {
  const prov = await call('/ops/api/tenants', { method: 'POST', cookie, confirm: true, body: { action: 'provision', tier: 'demo', count: 1 } });
  assert.equal(prov.status, 200, prov.text);
  const r = await call('/api/register', { method: 'POST', body: {
    shop_name: 'Trial Shop', whatsapp: '263771234568',
    tenant_tier: 'demo', tenant_payer_ref: 'trial_1',
  } });
  assert.equal(r.status, 201, r.text);
  assert.equal(r.json.handle, prov.json.made[0]);
  const doc = storeDoc(prov.json.made[0]);
  assert.equal(doc.plan, 'demo');
  assert.ok(nearDays(doc.paid_until, 14), 'demo tier carries demo days');
  let counts = await call('/ops/api/tenants', { cookie });
  assert.deepEqual(counts.json.pools.paid, { unclaimed: 1, claimed: 1 }, 'demo claim left the paid pool intact');

  // Demo pool now empty: the same door falls back to today's create-on-demand.
  const fallback = await call('/api/register', { method: 'POST', body: {
    shop_name: 'Fresh Shop', handle: 'freshshop', whatsapp: '263771234569',
    tenant_tier: 'demo', tenant_payer_ref: 'trial_2',
  } });
  assert.equal(fallback.status, 201, fallback.text);
  assert.equal(fallback.json.handle, 'freshshop', 'pool-empty keeps the shop\u2019s own handle');
  assert.equal(fallback.json.tenant_claimed, undefined);
  assert.equal(storeDoc('freshshop').plan, 'free60', 'fallback is exactly today\u2019s sign-up');
});

test('a sign-up without a claim reference behaves exactly as before', async () => {
  const r = await call('/api/register', { method: 'POST', body: {
    shop_name: 'Plain Dir', handle: 'plaindir', whatsapp: '263771234570',
  } });
  assert.equal(r.status, 201, r.text);
  assert.equal(r.json.handle, 'plaindir');
  assert.equal(r.json.tenant_claimed, undefined);
  assert.equal(storeDoc('plaindir').tenant_pool, undefined);
});

test('the cron sweep skips unclaimed shells (never suspends them) and reaps stale demo nightly', async () => {
  const prov = await call('/ops/api/tenants', { method: 'POST', cookie, confirm: true, body: { action: 'provision', tier: 'demo', count: 2 } });
  assert.equal(prov.status, 200, prov.text);
  const [stale, fresh] = prov.json.made;
  poolSql().exec('UPDATE pool SET created_at = ? WHERE handle = ?', Date.now() - 31 * 864e5, stale);

  // scheduled() hands the sweep to ctx.waitUntil and returns at once — await the
  // handed-over promise, or the assertions race a sweep still in flight.
  const pending = [];
  await W.scheduled({ scheduledTime: Date.now() }, env, { waitUntil: (p) => pending.push(p) });
  await Promise.all(pending);

  assert.equal(storeDoc(stale), null, 'the stale unclaimed demo shell was reaped by the nightly sweep');
  assert.ok(storeDoc(fresh), 'the fresh demo shell survives');
  const paid = storeDoc(otherPaid);
  assert.ok(paid, 'the unclaimed paid shell is still there');
  assert.equal(paid.suspended, undefined, 'the sweep never treated the shell as an expired shop');
  const counts = await call('/ops/api/tenants', { cookie });
  assert.equal(counts.json.pools.demo.unclaimed, 1);
});

test('paid shells reap only on explicit force', async () => {
  poolSql().exec('UPDATE pool SET created_at = ? WHERE handle = ?', Date.now() - 31 * 864e5, otherPaid);
  const soft = await call('/ops/api/tenants', { method: 'POST', cookie, confirm: true, body: { action: 'reap', tier: 'paid' } });
  assert.equal(soft.status, 200, soft.text);
  assert.equal(soft.json.reaped, 0);
  assert.ok(soft.json.skipped, 'the refusal says why');
  assert.ok(storeDoc(otherPaid));

  const forced = await call('/ops/api/tenants', { method: 'POST', cookie, confirm: true, body: { action: 'reap', tier: 'paid', force: true } });
  assert.equal(forced.status, 200, forced.text);
  assert.equal(forced.json.reaped, 1);
  assert.equal(storeDoc(otherPaid), null);
  assert.equal(forced.json.pools.paid.unclaimed, 0);
});
