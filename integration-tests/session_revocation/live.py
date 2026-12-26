#!/usr/bin/env python3
"""Session-ending and sign-in answer checks. usage: live.py <label> <base-url> [<base-url-2>]
Writes a redacted transcript to evidence/logout-live/<label>.txt. Tokens are shown as <tok:N> (length) only."""
import os, json, sys, time, urllib.request, urllib.error, statistics, base64, threading, re
from harness import SETUP_TOKEN
LABEL, BASE = sys.argv[1], sys.argv[2]
BASE2 = sys.argv[3] if len(sys.argv) > 3 else None
OUT = os.environ.get('OUT_DIR', '.session-revocation/out') + f'/{LABEL}.txt'
os.makedirs(os.path.dirname(OUT), exist_ok=True)
PW = 'Passw0rd!x9'; EMAIL = 'admin@logout-live.test'
lines = []
def log(s):
    print(s); lines.append(s)
def redact(o):
    if isinstance(o, dict): return {k: (f'<tok:{len(v)}>' if k.lower() in ('accesstoken','refreshtoken','emailverifiedtoken','token','access_token','secret') and isinstance(v, str) else redact(v)) for k, v in o.items()}
    if isinstance(o, list): return [redact(x) for x in o]
    return o
def req(base, m, p, body=None, tok=None, hdr=None, note=''):
    d = json.dumps(body).encode() if body is not None else None
    q = urllib.request.Request(base + p, d, method=m); q.add_header('content-type', 'application/json')
    if tok: q.add_header('authorization', 'Bearer ' + tok)
    for k, v in (hdr or {}).items(): q.add_header(k, v)
    t = time.time()
    try: x = urllib.request.urlopen(q, timeout=60); c, b, h = x.status, x.read(), dict(x.headers)
    except urllib.error.HTTPError as e: c, b, h = e.code, e.read(), dict(e.headers)
    ms = (time.time() - t) * 1000
    try: j = json.loads(b)
    except Exception: j = b.decode(errors='replace')[:200]
    return c, j, h, ms
def call(m, p, body=None, tok=None, hdr=None, label='', base=None):
    c, j, h, ms = req(base or BASE, m, p, body, tok, hdr)
    sb = json.dumps(redact(j))[:160]
    log(f'  {m} {p} {("[" + label + "]") if label else ""} -> {c} ({ms:.0f} ms) {sb}')
    return c, j, h
def login(email=EMAIL, pw=PW, base=None):
    c, j, h = call('POST', '/api/v1/userAccount/initAuth', {'email': email}, base=base, label='initAuth')
    st = h.get('x-session-token') or h.get('X-Session-Token')
    c, j, h = call('POST', '/api/v1/userAccount/authenticate', {'method': 'password', 'credentials': {'password': pw}, 'email': email}, hdr={'x-session-token': st}, base=base, label='authenticate')
    return c, j
def uid(tok): return json.loads(base64.urlsafe_b64decode(tok.split('.')[1] + '=='))['userId']
log(f'== {LABEL}: base {BASE}')
# bootstrap
c, j, h = call('POST', '/api/v1/org', {'accountType': 'business', 'registeredName': 'LogoutLive', 'shortName': 'logoutlive', 'contactEmail': EMAIL, 'adminFullName': 'Admin Live', 'password': PW, 'sendEmail': False, 'setupToken': SETUP_TOKEN}, label='create org')
for _ in range(20):
    c, j = login()
    if c == 200: break
    time.sleep(3)
assert c == 200, 'cannot sign in'
A = j['accessToken']; R = j['refreshToken']; U = uid(A)
c, j = login(); A2, R2 = j['accessToken'], j['refreshToken']   # a second session of the same user (a second device)
log('-- PAT created before the sign-out (a separate credential)')
c, j, h = call('POST', '/api/v1/personal-access-tokens', {'name': 'logout-probe', 'expiryDays': 7}, tok=A, label='create PAT')
PAT = None
if isinstance(j, dict):
    t = j.get('token')
    PAT = (t.get('token') or t.get('accessToken') or t.get('value')) if isinstance(t, dict) else t
if PAT is None: log('  (could not read the PAT value from the response keys: %s)' % (list(j.get('token', {}).keys()) if isinstance(j, dict) and isinstance(j.get('token'), dict) else j))
ME = f'/api/v1/users/{U}'
log('-- before the sign-out')
call('GET', ME, tok=A, label='access token'); call('POST', '/api/v1/userAccount/refresh/token', {}, tok=R, label='refresh token')
if PAT: call('GET', ME, tok=PAT, label='PAT')
PY = os.environ.get('PYBASE')
r = {}
if PY:
    log('-- Python query service reached directly (port 8000 published in this test stack), before the sign-out')
    pb = call('GET', '/api/v1/health', tok=A, base=PY, label='python direct, access token')[0]
    call('GET', '/api/v1/health', tok=A, base=PY, label='python direct again (answer now cached)')
log('-- the sign-out, straight after the sign-in (same second)')
call('POST', '/api/v1/userAccount/logout/manual', {}, tok=A, label='logout')
if PY:
    t0 = time.time()
    for wait in (0, 0.3, 0.6, 1.0):
        time.sleep(max(0, wait - (time.time() - t0)))
        c = call('GET', '/api/v1/health', tok=A, base=PY, label=f'python direct, {time.time()-t0:.1f}s after logout')[0]
        r[f'python direct +{wait}s'] = c
r['access'] = call('GET', ME, tok=A, label='access token after logout')[0]
r['users'] = call('GET', '/api/v1/users', tok=A, label='access token, list route')[0]
r['refresh'] = call('POST', '/api/v1/userAccount/refresh/token', {}, tok=R, label='refresh token after logout')[0]
r['other device access'] = call('GET', ME, tok=A2, label='second session of the same user (account-wide sign-out)')[0]
r['other device refresh'] = call('POST', '/api/v1/userAccount/refresh/token', {}, tok=R2, label='second session refresh')[0]
if PAT: r['pat'] = call('GET', ME, tok=PAT, label='PAT after logout (separate credential)')[0]
log('-- signing in again straight after the sign-out')
c, j = login()
r['relogin'] = c
if c == 200:
    A3 = j['accessToken']; R3 = j['refreshToken']
    r['new access'] = call('GET', ME, tok=A3, label='new access token')[0]
    r['new refresh'] = call('POST', '/api/v1/userAccount/refresh/token', {}, tok=R3, label='new refresh token')[0]
    log('-- sign-out a second or more after the sign-in')
    time.sleep(2.2)
    call('POST', '/api/v1/userAccount/logout/manual', {}, tok=A3, label='logout')
    r['late access'] = call('GET', ME, tok=A3, label='access token after a late logout')[0]
    r['late refresh'] = call('POST', '/api/v1/userAccount/refresh/token', {}, tok=R3, label='refresh after a late logout')[0]
    c, j = login(); A4 = j['accessToken']
    if BASE2:
        log('-- two instances sharing one store: sign in and out on instance 1, use on instance 2')
        c, j = login(base=BASE); A5, R5 = j['accessToken'], j['refreshToken']
        r['i2 before'] = call('GET', ME, tok=A5, base=BASE2, label='instance 2, before')[0]
        call('POST', '/api/v1/userAccount/logout/manual', {}, tok=A5, base=BASE, label='logout on instance 1')
        r['i2 access'] = call('GET', ME, tok=A5, base=BASE2, label='instance 2, access token after logout on 1')[0]
        r['i2 refresh'] = call('POST', '/api/v1/userAccount/refresh/token', {}, tok=R5, base=BASE2, label='instance 2, refresh after logout on 1')[0]
        c, j = login(); A4 = j['accessToken']
import os
if os.environ.get('SKIP_ENUM'):
    log('RESULT ' + json.dumps({'logout': r})); open(OUT, 'w').write('\n'.join(lines) + '\n'); sys.exit(0)
# sign-in answers by kind of address
log('-- password check, known vs unknown vs locked')
def probe(n, email, pw):
    out = []
    for _ in range(n):
        c0, j0, h0, ms0 = req(BASE, 'POST', '/api/v1/userAccount/initAuth', {'email': email})
        st = h0.get('x-session-token') or h0.get('X-Session-Token') or ''
        c, j, h, ms = req(BASE, 'POST', '/api/v1/userAccount/authenticate', {'method': 'password', 'credentials': {'password': pw}, 'email': email}, hdr={'x-session-token': st})
        ms += ms0
        out.append((c, re.sub(r'"requestId": "[^"]*"', '"requestId": "-"', json.dumps(j)), ms))
    return out
def summ(name, o):
    ms = sorted(x[2] for x in o); st = sorted(set(x[0] for x in o)); bodies = sorted(set(x[1] for x in o))
    log(f'  {name}: n={len(o)} status={st} p50={statistics.median(ms):.0f} ms min={ms[0]:.0f} max={ms[-1]:.0f} bodies={[b[:110] for b in bodies][:3]}')
    return st, bodies, statistics.median(ms)
unk = probe(25, 'nobody-here@logout-live.test', 'Wr0ng!Passw0rd')
known = probe(8, EMAIL, 'Wr0ng!Passw0rd')
su = summ('unknown address, wrong password', unk); sk = summ('known address, wrong password (8 attempts)', known)
more = probe(8, EMAIL, 'Wr0ng!Passw0rd')   # this crosses the lock (10 attempts) in the middle
locked = probe(20, EMAIL, PW)
sl = summ('locked address, the RIGHT password', locked)
log('RESULT ' + json.dumps({'logout': r, 'enum_status': {'unknown': su[0], 'known': sk[0], 'locked': sl[0]}, 'enum_same_body': su[1] == sk[1] == sl[1]}))
open(OUT, 'w').write('\n'.join(lines) + '\n')
