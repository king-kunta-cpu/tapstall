/* Tapstall mail over personal Gmail (v2.2.0, 2026-10-29; was inbox.lv), ported from STPi edge/src/mail.js
 * (itself AttestOS worker/src/mail/*). One Gmail box carries both halves:
 *   - the merchant's own mail: the welcome + email-confirm link, the PIN-reset link, the
 *     "your PIN was reset" and "a money setting changed" alerts, renewal notices, new-order
 *     alerts (opt-in), crypto reports, Whop payment claims;
 *   - cold first touches to merchants (the cron's outreach tick, a few an hour at most).
 *
 * Route (docs/GMAIL.md): SMTP 465 to smtp.gmail.com with a 16-character Google app password.
 * No Google Cloud project, no OAuth, no billing: 2-Step Verification on, then
 * myaccount.google.com/apppasswords.
 *
 * Config  MAILBOXES = '[{"id":"owner","provider":"gmail","fromName":"Tapstall","hourly":6}]'  (var)
 *         secrets GMAIL_<ID>_USER / GMAIL_<ID>_APP_PASSWORD (the same names the outreach runner
 *         reads, so the Worker and the runner share one inbox); MAILBOX_<ID>_USER / _PASS also work.
 * Nothing armed = every caller gets {sent:false, why:'no_lane'} and carries on (never a 500).
 *
 * Budget: personal Gmail allows ~500 recipients per rolling 24 h, shared with the outreach runner
 * and anything sent by hand. A gmail lane is clamped to 18/hour (18 x 24 = 432) and defaults to 6. Transactional mail always goes first; outreach only spends what is left
 * after one slot per hour is held back for a merchant who is waiting for a link.
 * KV: one write per sent message (the lane's hour counter), one per queued retry. No outbox for
 * outreach — a skipped first touch is simply picked up by the next tick.
 *
 * Workers' connect() blocks port 25 only; SMTPS 465 works. `cloudflare:sockets` is imported
 * lazily so the bundle still loads in Node for the test suites (they pass env.MAIL_TEST_OPEN).
 * No classes on purpose: build_bundle.sh inlines this file and strips `export` from
 * const/function declarations only.
 */

const MAIL_ENC = new TextEncoder();
const MAIL_DEC = new TextDecoder();
const mailB64 = (u8) => { let s = ''; for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode(...u8.subarray(i, i + 0x8000)); return btoa(s); };
const mailB64s = (s) => mailB64(MAIL_ENC.encode(s));

function mailErr(stage, code, msg) {
  const e = new Error(`${stage}${code ? ' ' + code : ''}: ${String(msg || '').slice(0, 200)}`);
  e.stage = stage; e.code = code || 0;
  e.permanent = code >= 500 && code < 600 && (stage === 'rcpt' || stage === 'body' || stage === 'mail');
  e.authFail = stage === 'auth' && (code === 535 || code === 534 || code === 530);
  return e;
}

/* ------------------------------------------------------------------ wire */
export function mailConn(readable, writable, timeoutMs) {
  const reader = readable.getReader();
  const writer = writable.getWriter();
  let buf = '';
  const t = timeoutMs || 15000;
  const withTimeout = (p, what) => Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(mailErr('timeout', 0, what)), t))]);
  return {
    async line() {
      for (;;) {
        const i = buf.indexOf('\r\n');
        if (i >= 0) { const l = buf.slice(0, i); buf = buf.slice(i + 2); return l; }
        const { value, done } = await withTimeout(reader.read(), 'read');
        if (done) throw mailErr('connection', 0, 'closed by server');
        buf += MAIL_DEC.decode(value, { stream: true });
      }
    },
    async write(s) { await withTimeout(writer.write(MAIL_ENC.encode(s)), 'write'); },
    async close() { try { await writer.close(); } catch (e) { void e; } try { reader.releaseLock(); } catch (e) { void e; } },
  };
}

async function mailOpenTls(host, port, timeoutMs) {
  const mod = await import('cloudflare:sockets');
  const sock = mod.connect({ hostname: host, port }, { secureTransport: 'on', allowHalfOpen: false });
  const c = mailConn(sock.readable, sock.writable, timeoutMs);
  const close0 = c.close;
  c.close = async () => { await close0(); try { await sock.close(); } catch (e) { void e; } };
  return c;
}

export async function mailReadReply(c) {
  const lines = [];
  for (;;) {
    const l = await c.line();
    lines.push(l);
    if (!/^\d{3}-/.test(l)) break;
    if (lines.length > 100) throw mailErr('protocol', 0, 'reply too long');
  }
  const code = parseInt(lines[lines.length - 1].slice(0, 3), 10) || 0;
  return { code, lines: lines.map((l) => l.slice(4)) };
}

/** Open, greet, authenticate. Returns a session { send(from,to,mime), quit() }. */
export async function smtpSession(c, o) {
  const g = await mailReadReply(c);
  if (g.code !== 220) throw mailErr('greeting', g.code, g.lines.join(' '));
  await c.write(`EHLO ${o.helo || 'tapstall.local'}\r\n`);
  const e = await mailReadReply(c);
  if (e.code !== 250) throw mailErr('ehlo', e.code, e.lines.join(' '));
  const caps = e.lines.slice(1).map((l) => l.toUpperCase());
  const auth = caps.find((l) => l.startsWith('AUTH')) || 'AUTH PLAIN LOGIN';
  let r;
  if (/\bPLAIN\b/.test(auth)) {
    await c.write(`AUTH PLAIN ${mailB64s(`\0${o.user}\0${o.pass}`)}\r\n`);
    r = await mailReadReply(c);
  } else {
    await c.write('AUTH LOGIN\r\n'); r = await mailReadReply(c);
    if (r.code === 334) { await c.write(`${mailB64s(o.user)}\r\n`); r = await mailReadReply(c); }
    if (r.code === 334) { await c.write(`${mailB64s(o.pass)}\r\n`); r = await mailReadReply(c); }
  }
  if (r.code !== 235) throw mailErr('auth', r.code, r.lines.join(' '));
  const step = async (cmd, stage, ok) => {
    await c.write(cmd);
    const rr = await mailReadReply(c);
    if (!ok.includes(rr.code)) {
      try { await c.write('RSET\r\n'); await mailReadReply(c); } catch (er) { void er; }
      throw mailErr(stage, rr.code, rr.lines.join(' '));
    }
    return rr;
  };
  return {
    async send(from, to, mime) {
      await step(`MAIL FROM:<${from}>${caps.some((x) => x.startsWith('8BITMIME')) ? ' BODY=8BITMIME' : ''}\r\n`, 'mail', [250]);
      await step(`RCPT TO:<${to}>\r\n`, 'rcpt', [250, 251]);
      await step('DATA\r\n', 'data', [354]);
      const body = mime.replace(/\r?\n/g, '\r\n').split('\r\n').map((l) => (l.startsWith('.') ? '.' + l : l)).join('\r\n').replace(/(\r\n)*$/, '');
      const rr = await step(`${body}\r\n.\r\n`, 'body', [250]);
      return rr.lines.join(' ').slice(0, 200);
    },
    async quit() { try { await c.write('QUIT\r\n'); await mailReadReply(c); } catch (er) { void er; } await c.close(); },
  };
}

/* ------------------------------------------------------------------ mime */
const mailClean = (v) => String(v == null ? '' : v).replace(/[\r\n]+/g, ' ').trim();   // header-injection guard
export function mailHeaderWord(v) {
  const c = mailClean(v);
  if (/^[\x20-\x7e]*$/.test(c)) return c;
  const words = []; let chunk = [];
  for (const ch of c) {
    const bytes = MAIL_ENC.encode(ch);
    if (chunk.length + bytes.length > 45) { words.push(`=?UTF-8?B?${mailB64(new Uint8Array(chunk))}?=`); chunk = []; }
    chunk.push(...bytes);
  }
  if (chunk.length) words.push(`=?UTF-8?B?${mailB64(new Uint8Array(chunk))}?=`);
  return words.join('\r\n ');
}
export function mailAddress(email, name) {
  const e = mailClean(email);
  if (!/^[^@\s<>"]+@[^@\s<>"]+$/.test(e)) throw new Error('Invalid email: ' + e);
  const n = mailClean(name || '').replace(/["\\]/g, '').trim();
  if (!n) return e;
  const display = /^[\x20-\x7e]*$/.test(n) ? (/[()<>[\]:;@,.]/.test(n) ? `"${n}"` : n) : mailHeaderWord(n);
  return `${display} <${e}>`;
}
/** m: { from, fromName, to, subject, text, replyTo?, messageId?, unsubscribe?: {mailto, url}, auto? } */
export function buildMail(m) {
  const h = [
    `From: ${mailAddress(m.from, m.fromName)}`,
    `To: ${mailAddress(m.to)}`,
    `Subject: ${mailHeaderWord(m.subject)}`,
    `Date: ${new Date().toUTCString().replace('GMT', '+0000')}`,
    'MIME-Version: 1.0',
  ];
  if (m.messageId) h.push(`Message-ID: ${mailClean(m.messageId)}`);
  if (m.inReplyTo) h.push(`In-Reply-To: ${mailClean(m.inReplyTo)}`, `References: ${mailClean(m.inReplyTo)}`);   // v2: T2/T3/link stay in T1's thread
  if (m.replyTo) h.push(`Reply-To: ${mailAddress(m.replyTo)}`);
  if (m.unsubscribe && (m.unsubscribe.url || m.unsubscribe.mailto)) {
    const parts = [];
    if (m.unsubscribe.mailto) parts.push(`<mailto:${mailClean(m.unsubscribe.mailto)}?subject=unsubscribe>`);
    if (m.unsubscribe.url) parts.push(`<${mailClean(m.unsubscribe.url)}>`);
    h.push(`List-Unsubscribe: ${parts.join(', ')}`);
    if (m.unsubscribe.url) h.push('List-Unsubscribe-Post: List-Unsubscribe=One-Click');   // RFC 8058
  }
  if (m.auto) h.push('Auto-Submitted: auto-generated');
  if (m.attachments && m.attachments.length) {   // the day-7 guide: multipart/mixed, the plain text first
    const mb = mailMixedBody(String(m.text || ''), m.attachments);
    h.push('Content-Type: ' + mb.contentType);
    return `${h.join('\r\n')}\r\n\r\n${mb.body}`;
  }
  h.push('Content-Type: text/plain; charset="UTF-8"', 'Content-Transfer-Encoding: base64');
  const body = mailB64(MAIL_ENC.encode(String(m.text || ''))).replace(/.{1,76}/g, '$&\r\n').trimEnd();
  return `${h.join('\r\n')}\r\n\r\n${body}\r\n`;
}

/* ------------------------------------------------------------------ lanes */
/** Provider presets: a lane names a provider instead of hosts. 18/hour keeps any rolling 24 h under 432. */
export const MAIL_PROVIDERS = { gmail: { host: 'smtp.gmail.com', imapHost: 'imap.gmail.com', hourlyMax: 18 } };
export function mailLanes(env) {
  let cfg = [];
  try { cfg = JSON.parse(String((env && env.MAILBOXES) || '[]')); } catch (e) { return []; }
  if (!Array.isArray(cfg)) return [];
  const out = [];
  for (const c of cfg) {
    const id = String((c && c.id) || '').toLowerCase();
    if (!/^[a-z0-9]{1,12}$/.test(id)) continue;
    const K = id.toUpperCase();
    const provider = String(c.provider || (c.host && c.host !== MAIL_PROVIDERS.gmail.host ? 'custom' : 'gmail')).toLowerCase();
    const preset = MAIL_PROVIDERS[provider] || null;
    const user = String(env['GMAIL_' + K + '_USER'] || env['MAILBOX_' + K + '_USER'] || '').trim();
    // Google shows app passwords as four groups of four; the spaces are display only.
    const pass = String(env['GMAIL_' + K + '_APP_PASSWORD'] || env['MAILBOX_' + K + '_PASS'] || '').replace(/\s+/g, '');
    const host = String(c.host || (preset && preset.host) || '');
    if (!user.includes('@') || !pass || !host) continue;
    out.push({ id, provider, user, pass, host, imapHost: String(c.imapHost || (preset && preset.imapHost) || host), port: Number(c.smtpPort) || 465,
      fromName: String(c.fromName || 'Tapstall'), hourly: Math.max(1, Math.min(preset ? preset.hourlyMax : 60, Number(c.hourly) || 6)) });
  }
  return out;
}
export const mailArmed = (env) => mailLanes(env).length > 0;

const mailHourKey = (id, now) => 'mail:h:' + id + ':' + new Date(now).toISOString().slice(0, 13);
const mailMem = new Map();   // isolate cache of hour counters: a read saved, never a write
async function laneUsedThisHour(env, id, now) {
  const k = mailHourKey(id, now);
  if (mailMem.has(k)) return mailMem.get(k);
  let n = 0;
  try { n = Number(await env.STORES.get(k)) || 0; } catch (e) { void e; }
  mailMem.set(k, n);
  return n;
}
async function laneBump(env, id, now) {
  const k = mailHourKey(id, now);
  const n = (await laneUsedThisHour(env, id, now)) + 1;
  mailMem.set(k, n);
  try { await env.STORES.put(k, String(n), { expirationTtl: 7200 }); } catch (e) { void e; }
  return n;
}
async function laneState(env, id) {
  try { return (await env.STORES.get('mail:lane:' + id, 'json')) || { status: 'active' }; } catch (e) { return { status: 'active' }; }
}
async function laneSetState(env, id, st) {
  try { await env.STORES.put('mail:lane:' + id, JSON.stringify(st)); } catch (e) { void e; }
}

/** Which lane may send a transactional message right now. */
async function pickLane(env, kind, now, onlyUser) {
  for (const l of mailLanes(env)) {
    if (onlyUser && l.user.toLowerCase() !== String(onlyUser).toLowerCase()) continue;
    const st = await laneState(env, l.id);
    if (st.status === 'paused') continue;
    if (st.cooldown_until && Date.parse(st.cooldown_until) > now) continue;
    const used = await laneUsedThisHour(env, l.id, now);
    const cap = l.hourly;
    if (used < cap) return l;
  }
  return null;
}

/** Is there a lane with room for this kind of message right now? (no write) */
export async function mailRoom(env, kind) { return !!(await pickLane(env, 'transactional', Date.now())); } // kind arg kept for call-site compat; outreach removed 2026-12-29

/** Send one message on the first lane with room. Never throws.
 *  msg: { to, subject, text, kind, replyTo?, unsubscribe? }  kind: 'transactional' only (outreach removed 2026-12-29)
 *  -> { sent, lane?, why?, permanent? } */
export async function mailSend(env, msg, opts) {
  const o = opts || {};
  const now = o.now || Date.now();
  const kind = 'transactional';
  if (msg.kind === 'outreach') return { sent: false, why: 'outreach_removed_2026-12-29', permanent: true };
  const to = String(msg.to || '').trim().toLowerCase();
  if (!/^[^@\s<>"]+@[^@\s<>"]+\.[a-z]{2,}$/i.test(to)) return { sent: false, why: 'bad_address', permanent: true };
  if (!mailArmed(env)) return { sent: false, why: 'no_lane' };
  const lane = await pickLane(env, kind, now, msg.laneUser);
  if (!lane) return { sent: false, why: 'lanes_full' };
  const messageId = `<${now.toString(36)}.${Math.random().toString(36).slice(2, 10)}@tapstall.mail>`;
  const mime = buildMail({ from: lane.user, fromName: msg.fromName || lane.fromName, to, subject: msg.subject, text: msg.text,
    replyTo: msg.replyTo || lane.user, unsubscribe: msg.unsubscribe, auto: kind === 'transactional', inReplyTo: msg.inReplyTo, messageId,
    attachments: msg.attachments });
  let s = null;
  try {
    const open = env.MAIL_TEST_OPEN || (async (l) => smtpSession(await mailOpenTls(l.host, l.port, 15000), { user: l.user, pass: l.pass }));
    s = await open(lane);
    await s.send(lane.user, to, mime);
    await laneBump(env, lane.id, now);
    return { sent: true, lane: lane.id, user: lane.user, messageId };
  } catch (e) {
    // a refused password parks the lane for six hours instead of hammering the box (repeated bad logins
    // get a Google account challenged); it comes back by itself, so nobody has to press resume
    if (e && e.authFail) await laneSetState(env, lane.id, { status: 'active', auth_failed: true, cooldown_until: new Date(now + 6 * 3600e3).toISOString(), why: String(e.message).slice(0, 160), at: new Date(now).toISOString() });
    else if (e && !e.permanent) await laneSetState(env, lane.id, { status: 'active', cooldown_until: new Date(now + 10 * 60e3).toISOString(), why: String(e && e.message || e).slice(0, 160) });
    return { sent: false, why: String(e && e.message || e).slice(0, 160), permanent: !!(e && e.permanent) };
  } finally {
    if (s) { try { await s.quit(); } catch (e) { void e; } }
  }
}

/** Transactional with retry: sends now, or parks it in `mailq:` for the hourly tick. */
export async function mailDeliver(env, msg, opts) {
  const r = await mailSend(env, { ...msg, kind: 'transactional' }, opts);
  if (r.sent || r.permanent || r.why === 'no_lane') return r;
  try {
    const id = Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
    await env.ORDERS.put('mailq:' + id, JSON.stringify({ to: msg.to, subject: msg.subject, text: msg.text, replyTo: msg.replyTo || '',
      tries: 1, first: new Date().toISOString(), why: r.why }), { expirationTtl: 3 * 86400 });
    // The flag the hourly tick reads instead of listing: a read is 1/100,000 of the day, a list 1/1,000.
    try { await env.ORDERS.put(MAILQ_FLAG, String(Date.now()), { expirationTtl: 3 * 86400 }); } catch (e) { void e; }
    return { ...r, queued: true };
  } catch (e) { return r; }
}

/** The tick: retry parked transactional mail, oldest first, while a lane has room. */
const MAILQ_FLAG = 'mailflag:queued';   // outside the mailq: prefix, so it is never mistaken for a message

/** opts.full: list even without the flag (the nightly sweep does, so a flag lost to a race costs hours, not mail). */
export async function mailDrain(env, max, opts) {
  const out = { sent: 0, failed: 0, dropped: 0, left: 0 };
  if (!mailArmed(env) || !env.ORDERS) return out;
  const full = !!(opts && opts.full);
  let flag = null;
  if (!full) {
    try { flag = await env.ORDERS.get(MAILQ_FLAG); } catch (e) { return out; }
    if (!flag) { out.idle = true; return out; }
  }
  let keys = [];
  try { keys = ((await env.ORDERS.list({ prefix: 'mailq:', limit: 50 })).keys || []).map((k) => k.name).sort(); } catch (e) { return out; }
  out.left = keys.length;
  const clearFlag = async () => {
    // Only the flag this pass saw: an enqueue that landed meanwhile re-set it with a newer stamp.
    try { const now = await env.ORDERS.get(MAILQ_FLAG); if (now && (full || now === flag)) await env.ORDERS.delete(MAILQ_FLAG); } catch (e) { void e; }
  };
  if (!keys.length) { await clearFlag(); return out; }
  for (const k of keys.slice(0, max || 4)) {
    const m = await env.ORDERS.get(k, 'json').catch(() => null);
    if (!m) { continue; }
    const r = await mailSend(env, { ...m, kind: 'transactional' });
    if (r.sent) { out.sent++; out.left--; try { await env.ORDERS.delete(k); } catch (e) { void e; } continue; }
    if (r.why === 'lanes_full') break;
    if (r.permanent || (m.tries || 0) >= 6) { out.dropped++; out.left--; try { await env.ORDERS.delete(k); } catch (e) { void e; } continue; }
    out.failed++;
    try { await env.ORDERS.put(k, JSON.stringify({ ...m, tries: (m.tries || 0) + 1, why: r.why }), { expirationTtl: 3 * 86400 }); } catch (e) { void e; }
  }
  if (out.left <= 0) await clearFlag();
  else if (full) { try { await env.ORDERS.put(MAILQ_FLAG, String(Date.now()), { expirationTtl: 3 * 86400 }); } catch (e) { void e; } }
  return out;
}

export async function mailStatus(env) {
  const now = Date.now();
  const lanes = [];
  for (const l of mailLanes(env)) {
    lanes.push({ id: l.id, user: l.user.replace(/^(.).*(@.*)$/, '$1***$2'), host: l.host, hourly: l.hourly,
      used_this_hour: await laneUsedThisHour(env, l.id, now), state: await laneState(env, l.id) });
  }
  return { armed: lanes.length > 0, lanes };
}
export async function mailResume(env) {
  for (const l of mailLanes(env)) await laneSetState(env, l.id, { status: 'active' });
  return mailStatus(env);
}

/* ------------------------------------------------------------------ MX */
const mxMem = new Map();
/** Does this domain accept mail at all? DNS-over-HTTPS, cached per isolate. Unknown = true
 *  (a resolver hiccup must not mark a real shop undeliverable); NXDOMAIN or no MX/A = false. */
export async function mxOk(domain, fetcher) {
  const d = String(domain || '').toLowerCase().replace(/[^a-z0-9.-]/g, '');
  if (!d || !d.includes('.')) return false;
  if (mxMem.has(d)) return mxMem.get(d);
  const f = fetcher || fetch;
  let ok = true;
  try {
    const r = await f('https://cloudflare-dns.com/dns-query?name=' + encodeURIComponent(d) + '&type=MX', { headers: { accept: 'application/dns-json' } });
    const j = await r.json();
    if (j.Status === 3) ok = false;                                     // NXDOMAIN
    else if (j.Status === 0) ok = (j.Answer || []).some((a) => a.type === 15 && !/^0 \.$/.test(String(a.data || '')));   // null MX (RFC 7505) = no mail
  } catch (e) { ok = true; }
  mxMem.set(d, ok);
  return ok;
}

/* ------------------------------------------------------------------ PDF (day-7 attachment) */
// Dependency-free A4 PDF writer, inlined here because build_bundle.sh inlines only rail/discover/mail/wa/core.
// Helvetica advance widths (1/1000 em) for ASCII 32..126 (standard AFM metrics).
const MAIL_HW = [278,278,355,556,556,889,667,191,333,333,389,584,278,333,278,278,556,556,556,556,556,556,556,556,556,556,278,278,584,584,584,556,1015,667,667,722,722,667,611,778,722,278,500,667,556,833,722,778,667,778,722,667,611,722,667,944,667,667,611,278,278,278,469,556,333,556,556,500,556,556,278,556,556,222,222,500,222,833,556,556,556,556,333,500,278,556,500,722,500,500,500,334,260,334,584];
const MAIL_HBW = [278,333,474,556,556,889,722,238,333,333,389,584,278,333,278,278,556,556,556,556,556,556,556,556,556,556,333,333,584,584,584,611,975,722,722,722,722,667,611,778,722,278,556,722,611,833,722,778,667,778,722,667,611,722,667,944,667,667,611,333,278,333,584,556,333,556,611,556,611,556,333,611,611,278,278,556,278,889,611,611,611,611,389,556,333,611,556,778,556,556,500,389,280,389,584];

/** Text the built-in fonts can print: curly quotes, dashes, ellipses and accents folded to ASCII. */
export function mailPdfSafe(s) {
  return String(s ?? "")
    .replace(/[\u2018\u2019\u201A\u2032]/g, "'").replace(/[\u201C\u201D\u201E\u2033]/g, '"')
    .replace(/[\u2013\u2014\u2212]/g, "-").replace(/\u2026/g, "...").replace(/[\u00A0\u2009\u202F]/g, " ")
    .replace(/\u2022/g, "-").replace(/\u00D7/g, "x")
    .normalize("NFKD").replace(/[\u0300-\u036f]/g, "").replace(/[^\x20-\x7E\n]/g, "");
}
const mailPdfEsc = (s) => s.replace(/\\/g, "\\\\").replace(/\(/g, "\\(").replace(/\)/g, "\\)");
const mailPdfWidth = (s, size, bold) => { const w = bold ? MAIL_HBW : MAIL_HW; let n = 0; for (const ch of s) n += w[ch.charCodeAt(0) - 32] ?? 556; return (n * size) / 1000; };

function mailPdfWrap(text, size, bold, max) {
  const out = [];
  for (const para of mailPdfSafe(text).split("\n")) {
    let line = "";
    for (const word of para.split(/\s+/).filter(Boolean)) {
      const next = line ? line + " " + word : word;
      if (mailPdfWidth(next, size, bold) <= max || !line) line = next; else { out.push(line); line = word; }
    }
    out.push(line);
  }
  return out;
}

function mailPdfRgb(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || "")) || [0, "1f3a5f"];
  const n = parseInt(m[1], 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255].map((v) => (v / 255).toFixed(3)).join(" ");
}

export function mailPdf({ title = "", subtitle = "", accent = "#1f3a5f", sections = [], footer = "" } = {}) {
  const W = 595, H = 842, L = 56, R = 56, TOP = 70, BOTTOM = 64, MAX = W - L - R;
  const pages = [];
  let ops = [], y = H - TOP;
  const newPage = () => { if (ops.length) pages.push(ops); ops = []; y = H - TOP; ops.push(`${mailPdfRgb(accent)} rg 0 ${H - 18} ${W} 18 re f 0 g`); };
  const need = (h) => { if (y - h < BOTTOM) newPage(); };
  const text = (s, size, bold, x = L, color = "0 g") => { ops.push(`BT ${color} /${bold ? "F2" : "F1"} ${size} Tf ${x} ${y.toFixed(1)} Td (${mailPdfEsc(s)}) Tj ET`); };
  newPage();
  for (const line of mailPdfWrap(title, 20, true, MAX)) { need(26); text(line, 20, true, L, `${mailPdfRgb(accent)} rg`); y -= 26; }
  if (subtitle) { y -= 2; for (const line of mailPdfWrap(subtitle, 11, false, MAX)) { need(15); text(line, 11, false, L, "0.35 g"); y -= 15; } }
  y -= 10;
  for (const sec of sections) {
    if (sec.heading) { y -= 6; need(34); for (const line of mailPdfWrap(sec.heading, 13, true, MAX)) { text(line, 13, true); y -= 18; } }
    for (const p of sec.paras || []) { for (const line of mailPdfWrap(p, 10.5, false, MAX)) { need(14.5); text(line, 10.5, false); y -= 14.5; } y -= 6; }
    if (sec.code && sec.code.length) { // monospace (Courier, built in)
      y -= 2; const per = Math.floor(MAX / (0.6 * 8.5));
      for (const raw of sec.code) {
        let rest = mailPdfSafe(raw), first = true; // long lines wrap with an indent; code is never cut
        do { const w = first ? per - 2 : per - 6; const piece = (first ? "" : "    ") + rest.slice(0, w); rest = rest.slice(w); first = false;
          need(11.5); ops.push(`BT 0.12 g /F3 8.5 Tf ${L + 8} ${y.toFixed(1)} Td (${mailPdfEsc(piece)}) Tj ET`); y -= 11.5; } while (rest.length);
      }
      y -= 8;
    }
    for (const b of sec.bullets || []) {
      const lines = mailPdfWrap(b, 10.5, false, MAX - 14);
      lines.forEach((line, i) => { need(14.5); if (i === 0) text("-", 10.5, true); text(line, 10.5, false, L + 14); y -= 14.5; });
      y -= 3;
    }
  }
  pages.push(ops);
  const objs = [];
  const add = (s) => { objs.push(s); return objs.length; };
  const f1 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>");
  const f2 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>");
  const f3 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>");
  const pagesId = objs.length + 1; objs.push(null);
  const kids = [];
  pages.forEach((p, i) => {
    const foot = `BT 0.45 g /F1 8.5 Tf ${L} 36 Td (${mailPdfEsc(mailPdfSafe(footer))}) Tj ET BT 0.45 g /F1 8.5 Tf ${W - R - 30} 36 Td (${i + 1}/${pages.length}) Tj ET`;
    const stream = [...p, foot].join("\n");
    const c = add(`<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`);
    kids.push(add(`<< /Type /Page /Parent ${pagesId} 0 R /MediaBox [0 0 ${W} ${H}] /Resources << /Font << /F1 ${f1} 0 R /F2 ${f2} 0 R /F3 ${f3} 0 R >> >> /Contents ${c} 0 R >>`));
  });
  objs[pagesId - 1] = `<< /Type /Pages /Kids [${kids.map((k) => `${k} 0 R`).join(" ")}] /Count ${kids.length} >>`;
  const info = add(`<< /Title (${mailPdfEsc(mailPdfSafe(title))}) /Producer (Jacaranda Labs) >>`);
  const catalog = add(`<< /Type /Catalog /Pages ${pagesId} 0 R >>`);
  let out = "%PDF-1.4\n";
  const offs = [];
  objs.forEach((o, i) => { offs.push(out.length); out += `${i + 1} 0 obj\n${o}\nendobj\n`; });
  const xref = out.length;
  out += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n` + offs.map((o) => String(o).padStart(10, "0") + " 00000 n \n").join("");
  out += `trailer\n<< /Size ${objs.length + 1} /Root ${catalog} 0 R /Info ${info} 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  const bytes = new Uint8Array(out.length);
  for (let i = 0; i < out.length; i++) bytes[i] = out.charCodeAt(i) & 255;
  return bytes;
}

/** base64 of bytes, wrapped at 76 columns (MIME). */
export function mailB64wrap(bytes) {
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(bin).replace(/.{1,76}/g, "$&\r\n").trimEnd();
}

/** A multipart/mixed body: the plain text first, then each attachment. Returns { contentType, body }. */
export function mailMixedBody(text, attachments, boundary = "jl" + Math.random().toString(36).slice(2, 14)) {
  const parts = [`--${boundary}\r\nContent-Type: text/plain; charset=UTF-8\r\nContent-Transfer-Encoding: base64\r\n\r\n${mailB64wrap(new TextEncoder().encode(text))}\r\n`];
  for (const a of attachments) {
    const name = mailPdfSafe(a.filename).replace(/["\\\r\n]/g, "").slice(0, 80) || "brief.pdf";
    parts.push(`--${boundary}\r\nContent-Type: ${a.type || "application/pdf"}; name="${name}"\r\nContent-Disposition: attachment; filename="${name}"\r\nContent-Transfer-Encoding: base64\r\n\r\n${mailB64wrap(a.content)}\r\n`);
  }
  return { contentType: `multipart/mixed; boundary="${boundary}"`, body: parts.join("") + `--${boundary}--\r\n` };
}

/* ------------------------------------------------------------------ outreach v2 */
// Outreach v2 (owner, 2026-11-04). Pure, so tests can hold it to the rules:
//  T1 is plain text with NO links and no attachments ("reply stop" + postal; the one-click unsubscribe
//  lives in the List-Unsubscribe header, not the body). The link goes out when the business replies
//  (a short threaded answer), or on day 7 if they don't (T2). Day 14 is one short last note (T3), then stop.
//  Two Gmail boxes; each lead stays on one box. Daily = ramp 10/25/50 from 5 Nov 2026; the brake stops
//  new first touches when a week shows >5% bounces or >3% stops (from 20 sends).
// --- 2026-12-29 certification: the outreach-v2 section (cold templates in 9 languages,
// ramp/brake/box-pinning) was deleted with the hunt/outreach engine. mail.js now carries
// transactional merchant mail only (SMTP lane, queue drain, PDF receipts).
