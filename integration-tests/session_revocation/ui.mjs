import { chromium } from '/pwc/index.mjs';
const BASE = process.env.BASE, OUT = '/out', LABEL = process.env.LABEL, EMAIL = process.env.EMAIL, PW = process.env.PW;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const log = [];
const b = await chromium.launch();
const ctx = await b.newContext({ viewport: { width: 1280, height: 800 } });
const tab1 = await ctx.newPage(); const tab2 = await ctx.newPage();
const shot = async (p, n) => { await sleep(1200); await p.screenshot({ path: `${OUT}/${LABEL}-${n}.png` }); log.push(`shot ${n} ${p.url().replace(BASE, '')}`); };
// 1 log in (tab 1)
await tab1.goto(BASE + '/login', { waitUntil: 'networkidle' });
const e = tab1.locator('input[type=email], input[name=email], input[autocomplete=email]').first();
await e.fill(EMAIL); await e.press('Enter'); await sleep(2000);
const pw = tab1.locator('input[type=password]').first(); await pw.fill(PW); await pw.press('Enter'); await sleep(6000);
log.push('after login url ' + tab1.url().replace(BASE, ''));
await shot(tab1, '01-tab1-logged-in');
// 2 the second tab, same browser session
await tab2.goto(BASE + '/', { waitUntil: 'networkidle' }); await sleep(2500);
await shot(tab2, '02-tab2-logged-in');
// 3 what the browser holds (names only; values are never printed)
const held = await tab1.evaluate(() => { const o = []; for (const k of Object.keys(localStorage)) { const v = localStorage.getItem(k) || ''; if (/^eyJ[\w-]+\.[\w-]+\.[\w-]+/.test(v) || /eyJ[\w-]+\.[\w-]+\.[\w-]+/.test(v)) o.push([k, v]); } return o; });
log.push('jwt-like localStorage keys: ' + held.map(x => x[0]).join(','));
const jwtOf = v => (v.match(/eyJ[\w-]+\.[\w-]+\.[\w-]+/) || [null])[0];
let oldAccess = null;
for (const [k, v] of held) { const t = jwtOf(v); if (t) { try { const c = JSON.parse(Buffer.from(t.split('.')[1], 'base64url')); if (c.userId) { oldAccess = t; log.push('access-token key: ' + k); break; } } catch {} } }
if (!oldAccess) {
  const cks = await ctx.cookies(); log.push('cookie names: ' + cks.map(c => c.name + (c.httpOnly ? '(httpOnly)' : '')).join(','));
  for (const c of cks) { const t = jwtOf(c.value || ''); if (t) { try { const cl = JSON.parse(Buffer.from(t.split('.')[1], 'base64url')); if (cl.userId) { oldAccess = t; log.push('access-token cookie: ' + c.name); break; } } catch {} } }
}
const status = async (t) => (await fetch(BASE + '/api/v1/users', { headers: { authorization: 'Bearer ' + t } })).status;
if (oldAccess) log.push('old access token before logout -> ' + await status(oldAccess));
// 4 log out in tab 1, through the UI when its menu can be found
let clicked = false;
for (const sel of [/log ?out|sign ?out/i]) {
  let t = tab1.getByText(sel).first();
  if (!(await t.count())) { for (const opener of [tab1.getByRole('button', { name: /account|profile|user|admin|menu/i }).last(), tab1.locator('[data-testid*=user], [aria-label*=profile i], [aria-label*=account i]').first()]) { if (await opener.count()) { try { await opener.click({ timeout: 3000 }); await sleep(800); } catch {} t = tab1.getByText(sel).first(); if (await t.count()) break; } } }
  if (await t.count()) { try { await t.click({ timeout: 4000 }); clicked = true; } catch (err) { log.push('logout click failed: ' + String(err).slice(0, 80)); } }
}
log.push('logged out through the UI menu: ' + clicked);
if (!clicked && held.length && oldAccess) { const r = await fetch(BASE + '/api/v1/userAccount/logout/manual', { method: 'POST', headers: { authorization: 'Bearer ' + oldAccess, 'content-type': 'application/json' }, body: '{}' }); log.push('UI menu not found; the same call the UI makes (bearer): logout/manual -> ' + r.status); }
else if (!clicked) { const code = await tab1.evaluate(async () => (await fetch('/api/v1/userAccount/logout/manual', { method: 'POST', credentials: 'include', headers: { 'content-type': 'application/json', ...(Object.keys(localStorage).length ? {} : {}) }, body: '{}' })).status); log.push('UI menu not found; the same-origin call the UI makes (cookie session): logout/manual -> ' + code); }
if (false) { const r = await fetch(BASE + '/api/v1/userAccount/logout/manual', { method: 'POST', headers: { authorization: 'Bearer ' + oldAccess, 'content-type': 'application/json' }, body: '{}' }); log.push('UI menu not found; the same call the UI makes: logout/manual -> ' + r.status); }
await sleep(3500);
await shot(tab1, '03-tab1-after-logout');
// 5 the old tab, and the old token
await tab2.reload({ waitUntil: 'networkidle' }); await sleep(3000);
await shot(tab2, '04-tab2-old-tab-after-reload');
if (oldAccess) log.push('old access token after logout -> ' + await status(oldAccess));
console.log(JSON.stringify({ log }, null, 1));
await b.close();
