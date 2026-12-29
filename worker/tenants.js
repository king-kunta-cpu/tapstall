/*
 * Tenant pre-provisioning pools (wired into the live sign-up + ops door 2026-12-29;
 * piloted the same day).
 *
 * A Tapstall store used to be created whole inside the sign-up request: build the
 * document, mint PIN + renew token, write it, load the feed, send mail — all in one
 * request, mid-onboarding. Anything slow or unlucky in that request (feed fetch, KV
 * write budget) could leave a merchant half-provisioned.
 *
 * The pool splits that in two:
 *   1. Provision (ops door, ahead of demand): create empty store "shells" in two
 *      tiers — demo (14 days) and paid (the free60 trial every new shop gets) — and
 *      index them.
 *   2. Claim (hot path, inside register()): a sign-up carrying tenant_payer_ref pops
 *      one shell of the right tier and stamps the buyer's identity onto it. Retries
 *      are idempotent by that reference: the same ref always resolves to the same
 *      store, and its PIN is shown once, on the first completion only. No reference,
 *      an empty pool, or any pool failure falls back to today's create-on-demand —
 *      the pool can never break sign-up.
 *
 * Coordination: when TS_DB is bound (production), claims run through the TsDb
 * Durable Object, whose single thread serializes pool.take — two simultaneous
 * claims can never receive the same shell. Without TS_DB (older bindings, unit
 * tests) the KV index path below is used; it can race two simultaneous claims onto
 * one shell, which is why production binds TS_DB.
 *
 * Invariants:
 *   - Tier isolation: a demo claim can never consume a paid shell and vice versa.
 *   - Unclaimed shells carry no usable credentials (pin:null, no admin token, no
 *     renew token): nothing can sign into a shell before it is claimed. List
 *     metadata flags them (storeMeta `pool`), the cron sweep skips them, and the
 *     public storefront/config/lookup surfaces 404 them — a shell is not a shop.
 *   - Reaping: unclaimed demo shells older than 30 days are dropped by the nightly
 *     cron sweep. Paid shells are NEVER auto-reaped; an ops reap with force:true
 *     is the only way, taken deliberately.
 */

import { genPin, pinRecord } from './core.js';

export const TENANT_TIERS = {
  demo: { plan: 'demo', days: 14, label: 'Demo store' },
  paid: { plan: 'free60', days: 60, label: 'New store' },
};

const POOL_FIELDS = ['shop_name', 'tagline', 'whatsapp', 'location', 'owner_email', 'feed_url', 'business_type', 'currency', 'logo', 'hours'];
const ALNUM = 'abcdefghijklmnopqrstuvwxyz0123456789';

function randStr(n, rand) {
  if (rand) return rand(n);
  const bytes = new Uint8Array(n);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => ALNUM[b % ALNUM.length]).join('');
}

const nowIso = (now) => new Date(now).toISOString();
const poolKey = (tier) => 'pool:' + tier + ':index';
const claimKey = (tier, payerRef) => 'poolclaim:' + tier + ':' + payerRef;

async function defaultPersist(env, st) {
  await env.STORES.put('store:' + st.handle, JSON.stringify(st));
}

async function loadIndex(env, tier) {
  const raw = await env.STORES.get(poolKey(tier), 'json');
  return Array.isArray(raw) ? raw : [];
}

async function saveIndex(env, tier, handles) {
  await env.STORES.put(poolKey(tier), JSON.stringify(handles));
}

async function loadStore(env, handle) {
  return env.STORES.get('store:' + handle, 'json');
}

/** Stamp a claimant's identity + a fresh PIN onto a shell. Returns the PIN shown once. */
async function stampShell(shell, { fields, spec, payerRef, now, pin }) {
  for (const k of POOL_FIELDS) {
    if (fields[k] === undefined) continue;
    shell[k] = k === 'shop_name' ? String(fields[k]).slice(0, 60) : fields[k];
  }
  const shownPin = pin || genPin();
  shell.pin = await pinRecord(shownPin);
  shell.plan = spec.plan;
  shell.term_days = spec.days;
  shell.paid_until = now + spec.days * 864e5;
  shell.created_at = shell.created_at || nowIso(now);
  shell.tenant_pool = { ...(shell.tenant_pool || {}), state: 'claimed', claimed_at: nowIso(now), claim_ref: String(payerRef) };
  return shownPin;
}

/* --- TS_DB coordination (the production path) ---------------------------------- */

function tsdbStub(env) {
  try { return env && env.TS_DB ? env.TS_DB.get(env.TS_DB.idFromName('main')) : null; }
  catch (e) { return null; }
}
const hasPoolDb = (env) => !!tsdbStub(env);

async function poolOp(env, op, args) {
  const stub = tsdbStub(env);
  if (!stub) throw new Error('no TS_DB binding');
  const r = await stub.fetch('https://tsdb/' + op, {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify(Object.assign({ op }, args || {})),
  });
  const j = await r.json().catch(() => null);
  if (!j || j.ok === false) throw new Error('pool ' + op + ': ' + ((j && j.error) || ('http ' + r.status)));
  return j;
}

/* --- shells -------------------------------------------------------------------- */

/** One empty, not-yet-claimable store record in the same shape the signup path writes. */
export function tenantShell({ tier, handle, now = Date.now() }) {
  const spec = TENANT_TIERS[tier];
  if (!spec) throw new Error('unknown tenant tier: ' + tier);
  return {
    handle,
    shop_name: spec.label,
    tagline: '',
    business_type: 'general',
    currency: 'USD',
    whatsapp: '',
    location: '',
    owner_email: '',
    feed_url: '',
    pin: null,
    admin_token: '',
    auth_gen: '0',
    plan: spec.plan,
    term_days: spec.days,
    paid_until: 0,
    created_at: nowIso(now),
    tenant_pool: { tier, state: 'unclaimed', precreated_at: nowIso(now) },
  };
}

/** Create `count` shells of one tier and index them. Provisioning is batch/admin work. */
export async function provisionTenants(env, { tier, count, now = Date.now(), rand, hooks = {} } = {}) {
  if (!TENANT_TIERS[tier]) throw new Error('unknown tenant tier: ' + tier);
  const persist = hooks.persistStore || defaultPersist;
  const made = [];

  if (hasPoolDb(env)) {
    // Documents first, index second: a failed index write is a loud ops error with
    // harmless unindexed shells behind it (metadata-flagged, never sold, never
    // swept), while an index-first failure would wedge the pool on ghost handles.
    const rows = [];
    for (let i = 0; i < count; i++) {
      const handle = tier + '-' + randStr(6, rand);
      if (made.includes(handle)) continue;
      await persist(env, tenantShell({ tier, handle, now }));
      rows.push({ handle, tier, created_at: now });
      made.push(handle);
    }
    if (rows.length) await poolOp(env, 'pool.add', { handles: rows });
    const counts = await poolOp(env, 'pool.count', {});
    return { tier, made, pool: (counts.tiers && counts.tiers[tier] && counts.tiers[tier].unclaimed) ?? made.length };
  }

  const handles = await loadIndex(env, tier);
  for (let i = 0; i < count; i++) {
    const handle = tier + '-' + randStr(6, rand);
    if (handles.includes(handle) || made.includes(handle)) continue;
    await persist(env, tenantShell({ tier, handle, now }));
    handles.push(handle);
    made.push(handle);
  }
  await saveIndex(env, tier, handles);
  return { tier, made, pool: handles.length };
}

export async function poolCount(env, tier) {
  if (hasPoolDb(env)) {
    const c = await poolOp(env, 'pool.count', {});
    return (c.tiers && c.tiers[tier] && c.tiers[tier].unclaimed) || 0;
  }
  return (await loadIndex(env, tier)).length;
}

/** Both tiers, both states — the ops door's read. The KV fallback counts claims by key. */
export async function poolCounts(env) {
  if (hasPoolDb(env)) {
    const c = await poolOp(env, 'pool.count', {});
    return c.tiers || {};
  }
  const out = {};
  for (const tier of Object.keys(TENANT_TIERS)) {
    let claimed = 0;
    if (env.STORES && typeof env.STORES.list === 'function') {
      try { claimed = (await env.STORES.list({ prefix: claimKey(tier, '') })).keys.length; }
      catch (e) { claimed = 0; }
    }
    out[tier] = { unclaimed: (await loadIndex(env, tier)).length, claimed };
  }
  return out;
}

/**
 * Assign one pre-created shell to a claimant. `payerRef` is the idempotency key
 * (Whop payment id, signup id): the same ref always resolves to the same shell.
 * `fields` are the already-sanitised identity fields from the signup body.
 * Returns { ok:true, reused, handle, store, pin? } — pin is shown once, on the
 * first claim only. Pool exhaustion returns { ok:false, reason:'pool_empty' } and
 * any pool trouble returns another reason; every !ok tells the caller to fall
 * back to create-on-demand.
 */
export async function claimTenant(env, { tier, payerRef, fields = {}, now = Date.now(), pin, rand, hooks = {} } = {}) {
  const spec = TENANT_TIERS[tier];
  if (!spec) return { ok: false, reason: 'unknown_tier' };
  if (!payerRef) return { ok: false, reason: 'missing_ref' };
  const persist = hooks.persistStore || defaultPersist;
  const ref = String(payerRef);

  if (hasPoolDb(env)) {
    let take;
    try { take = await poolOp(env, 'pool.take', { tier, ref, now }); }
    catch (e) { return { ok: false, reason: 'pool_unavailable' }; }
    if (!take.handle) return { ok: false, reason: 'pool_empty' };
    const shell = await loadStore(env, take.handle);
    if (take.reused) {
      // The claim already landed (a retried sign-up): hand back the same store.
      // The PIN was shown on the first completion and is never shown again.
      return shell ? { ok: true, reused: true, handle: take.handle, store: shell } : { ok: false, reason: 'pool_empty' };
    }
    if (!shell || shell.tenant_pool?.state !== 'unclaimed') {
      // Indexed but unusable (document gone, or stamped by another path): drop the
      // row rather than release it, so the next claim takes a healthy shell. This
      // sign-up falls back to create-on-demand either way.
      try { await poolOp(env, 'pool.drop', { handle: take.handle }); } catch (e) { void e; }
      return { ok: false, reason: 'pool_empty' };
    }
    const shownPin = await stampShell(shell, { fields, spec, payerRef: ref, now, pin });
    try {
      await persist(env, shell);
    } catch (e) {
      // The stamp did not land: give the shell back so a retry can claim it whole.
      try { await poolOp(env, 'pool.release', { handle: take.handle, ref }); } catch (e2) { void e2; }
      return { ok: false, reason: 'pool_unavailable' };
    }
    return { ok: true, reused: false, handle: take.handle, store: shell, pin: shownPin };
  }

  // KV-index fallback (no TS_DB bound): two simultaneous claims can pop the same
  // snapshot. Production binds TS_DB; this path serves tests and old bindings.
  const prior = await env.STORES.get(claimKey(tier, payerRef), 'json');
  if (prior && prior.handle) {
    const store = await loadStore(env, prior.handle);
    if (store) return { ok: true, reused: true, handle: prior.handle, store };
  }

  const handles = await loadIndex(env, tier);
  while (handles.length) {
    const handle = handles.shift();
    const shell = await loadStore(env, handle);
    if (!shell || shell.tenant_pool?.state !== 'unclaimed') continue; // stale index entry: skip
    const shownPin = await stampShell(shell, { fields, spec, payerRef: ref, now, pin });
    await persist(env, shell);
    await env.STORES.put(claimKey(tier, payerRef), JSON.stringify({ handle, at: now }));
    await saveIndex(env, tier, handles);
    return { ok: true, reused: false, handle, store: shell, pin: shownPin };
  }
  await saveIndex(env, tier, handles);
  return { ok: false, reason: 'pool_empty' };
}

/**
 * Drop unclaimed shells older than maxAgeDays. Demo shells are reaped by the
 * nightly sweep on age alone; paid shells are deliberate inventory and are only
 * reaped when the caller passes force — never by a timer.
 */
export async function reapUnclaimed(env, { tier = 'demo', now = Date.now(), maxAgeDays = 30, force = false } = {}) {
  if (tier === 'paid' && !force) {
    return { tier, reaped: 0, remaining: await poolCount(env, tier), skipped: 'paid shells are reaped explicitly only (force)' };
  }

  if (hasPoolDb(env)) {
    const r = await poolOp(env, 'pool.reap', { tier, before: now - maxAgeDays * 864e5 });
    const handles = Array.isArray(r.handles) ? r.handles : [];
    for (const h of handles) {
      try { await env.STORES.delete('store:' + h); } catch (e) { void e; }
    }
    return { tier, reaped: handles.length, remaining: await poolCount(env, tier) };
  }

  const handles = await loadIndex(env, tier);
  const kept = [];
  let reaped = 0;
  for (const handle of handles) {
    const st = await loadStore(env, handle);
    const born = st?.tenant_pool?.precreated_at ? Date.parse(st.tenant_pool.precreated_at) : NaN;
    const expired = st?.tenant_pool?.state === 'unclaimed' && Number.isFinite(born) && now - born > maxAgeDays * 864e5;
    if (expired) {
      await env.STORES.delete('store:' + handle);
      reaped++;
    } else if (st) {
      kept.push(handle);
    }
  }
  await saveIndex(env, tier, kept);
  return { tier, reaped, remaining: kept.length };
}

// Wiring (2026-12-29): scripts/build_bundle.sh inlines this module after core.js;
// register() claims via tenant_payer_ref/tenant_tier and falls back to
// create-on-demand on any !ok; POST /ops/api/tenants provisions and reaps behind
// the ops gate; the 6-hourly cron sweep skips pool-flagged shells and reaps stale
// demo shells nightly; storefront/config/lookup 404 unclaimed shells.
