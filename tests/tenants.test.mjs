// worker/tenants.js: pre-provisioned demo/paid tenant pools + idempotent claim.
// Pilot for the accounts piece (2026-12-29) — not wired into live routes yet.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { tenantShell, provisionTenants, poolCount, claimTenant, reapUnclaimed } from '../worker/tenants.js';

function fakeKv() {
  const m = new Map();
  return {
    _m: m,
    async get(k, type) { const v = m.get(k); if (v === undefined) return null; return type === 'json' ? JSON.parse(v) : v; },
    async put(k, v) { m.set(k, String(v)); },
    async delete(k) { m.delete(k); },
  };
}
let seq = 0;
const rand = (n) => String(++seq).padStart(n, '0');
const env = () => ({ STORES: fakeKv() });
const T0 = Date.UTC(2026, 11, 29, 12, 0, 0);

test('provision: demo and paid pools are separate; shells carry no usable credentials', async () => {
  const e = env();
  const d = await provisionTenants(e, { tier: 'demo', count: 2, now: T0, rand });
  const p = await provisionTenants(e, { tier: 'paid', count: 3, now: T0, rand });
  assert.equal(d.made.length, 2); assert.equal(p.made.length, 3);
  assert.equal(await poolCount(e, 'demo'), 2);
  assert.equal(await poolCount(e, 'paid'), 3);
  const shell = e.STORES._m.get('store:' + d.made[0]);
  const rec = JSON.parse(shell);
  assert.equal(rec.pin, null, 'unclaimed shell cannot be signed into');
  assert.equal(rec.plan, 'demo');
  assert.equal(rec.tenant_pool.state, 'unclaimed');
  assert.equal(JSON.parse(e.STORES._m.get('store:' + p.made[0])).plan, 'free60');
});

test('claim: stamps identity + PIN once; retry with same payerRef reuses the same shell', async () => {
  const e = env();
  await provisionTenants(e, { tier: 'paid', count: 2, now: T0, rand });
  const first = await claimTenant(e, { tier: 'paid', payerRef: 'whop_tx_1', now: T0, fields: { shop_name: 'Sima Styles', whatsapp: '263771234567', owner_email: 'sima@example.com' } });
  assert.equal(first.ok, true); assert.equal(first.reused, false);
  assert.equal(typeof first.pin, 'string'); assert.ok(first.pin.length >= 6);
  assert.equal(first.store.shop_name, 'Sima Styles');
  assert.equal(first.store.owner_email, 'sima@example.com');
  assert.equal(first.store.paid_until, T0 + 60 * 864e5);
  assert.equal(first.store.tenant_pool.state, 'claimed');
  assert.equal(first.store.tenant_pool.claim_ref, 'whop_tx_1');
  assert.ok(first.store.pin && first.store.pin !== first.pin, 'stored PIN is a record, never the shown PIN');
  assert.equal(await poolCount(e, 'paid'), 1);

  const retry = await claimTenant(e, { tier: 'paid', payerRef: 'whop_tx_1', now: T0 + 1000, fields: { shop_name: 'Someone Else' } });
  assert.equal(retry.ok, true); assert.equal(retry.reused, true);
  assert.equal(retry.handle, first.handle);
  assert.equal(retry.pin, undefined, 'PIN is shown once only');
  assert.equal(retry.store.shop_name, 'Sima Styles', 'retry never re-stamps identity');
  assert.equal(await poolCount(e, 'paid'), 1, 'retry does not consume another shell');
});

test('claim: tier isolation + pool_empty fallback signal', async () => {
  const e = env();
  await provisionTenants(e, { tier: 'demo', count: 1, now: T0, rand });
  await provisionTenants(e, { tier: 'paid', count: 1, now: T0, rand });
  const demo = await claimTenant(e, { tier: 'demo', payerRef: 'trial_1', now: T0, fields: { shop_name: 'Trial Shop' } });
  assert.equal(demo.ok, true);
  assert.equal(demo.store.paid_until, T0 + 14 * 864e5, 'demo tier gets demo terms');
  assert.equal(await poolCount(e, 'paid'), 1, 'demo claim never touches the paid pool');
  const empty = await claimTenant(e, { tier: 'demo', payerRef: 'trial_2', now: T0, fields: {} });
  assert.deepEqual(empty, { ok: false, reason: 'pool_empty' }, 'caller falls back to create-on-demand');
  const paid = await claimTenant(e, { tier: 'paid', payerRef: 'whop_tx_9', now: T0, fields: {} });
  assert.equal(paid.ok, true, 'paid pool still intact after demo exhaustion');
});

test('claim: rejects unknown tier and missing payer reference', async () => {
  const e = env();
  assert.equal((await claimTenant(e, { tier: 'vip', payerRef: 'x' })).reason, 'unknown_tier');
  assert.equal((await claimTenant(e, { tier: 'paid' })).reason, 'missing_ref');
  assert.throws(() => tenantShell({ tier: 'vip', handle: 'x' }), /unknown tenant tier/);
});

test('reap: expired unclaimed demo shells are removed; claimed and paid shells survive', async () => {
  const e = env();
  await provisionTenants(e, { tier: 'demo', count: 2, now: T0, rand });
  await provisionTenants(e, { tier: 'paid', count: 1, now: T0, rand });
  const claimed = await claimTenant(e, { tier: 'demo', payerRef: 'trial_old', now: T0, fields: {} });
  const later = T0 + 31 * 864e5;
  const res = await reapUnclaimed(e, { tier: 'demo', now: later, maxAgeDays: 30 });
  assert.equal(res.reaped, 1, 'the one unclaimed stale demo shell is reaped');
  assert.equal(await poolCount(e, 'demo'), 0);
  assert.ok(e.STORES._m.get('store:' + claimed.handle), 'claimed demo shell is kept');
  assert.equal(await poolCount(e, 'paid'), 1, 'paid shells are never reaped by the demo sweep');
  const fresh = await provisionTenants(e, { tier: 'demo', count: 1, now: later, rand });
  const res2 = await reapUnclaimed(e, { tier: 'demo', now: later + 864e5, maxAgeDays: 30 });
  assert.equal(res2.reaped, 0, 'fresh unclaimed shells survive');
  assert.equal(fresh.made.length, 1);
});
