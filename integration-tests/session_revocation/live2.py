#!/usr/bin/env python3
"""Every session-ending event, then the Python query service reached directly (port 8000 published in the test stack).
usage: live2.py <label> <node-base> <python-base> <sink-ip>
Events on a second person (B) and a third (C), made by the org admin (A): password change, role demotion, account lock,
deletion. Python is asked with the person's token before, at 0 s and at 1 s after each event."""
import os, json, sys, time, re, base64, urllib.request, urllib.error
from harness import SETUP_TOKEN
LABEL, NODE, PY, SINK = sys.argv[1:5]
PW = 'Passw0rd!x9'; NEW = 'N3w!Passw0rd7'; A_EMAIL = 'admin@logout-live.test'
out = []
def p(s): print(s); out.append(s)
def req(base, m, path, body=None, tok=None, hdr=None):
    q = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None, method=m); q.add_header('content-type', 'application/json')
    if tok: q.add_header('authorization', 'Bearer ' + tok)
    for k, v in (hdr or {}).items(): q.add_header(k, v)
    try: x = urllib.request.urlopen(q, timeout=60); return x.status, x.read(), dict(x.headers)
    except urllib.error.HTTPError as e: return e.code, e.read(), dict(e.headers)
def js(b):
    try: return json.loads(b)
    except Exception: return {}
pwd = {}
def login(email, pw=None):
    pw = pw or pwd.get(email, PW)
    c, b, h = req(NODE, 'POST', '/api/v1/userAccount/initAuth', {'email': email}); st = h.get('x-session-token') or h.get('X-Session-Token')
    c, b, h = req(NODE, 'POST', '/api/v1/userAccount/authenticate', {'method': 'password', 'credentials': {'password': pw}, 'email': email}, hdr={'x-session-token': st})
    return c, js(b)
def claims(t): return json.loads(base64.urlsafe_b64decode(t.split('.')[1] + '=='))
def py(tok): return req(PY, 'GET', '/api/v1/health', tok=tok)[0]
def sink_token(email):
    for _ in range(40):
        time.sleep(0.5)
        for m in json.load(urllib.request.urlopen(f'http://{SINK}:8025/api/v1/messages?limit=100'))['messages']:
            if any(t['Address'] == email for t in m['To']):
                d = json.load(urllib.request.urlopen(f'http://{SINK}:8025/api/v1/message/' + m['ID']))
                t = re.search(r'#token=([\w\-.]+)', d['HTML'] + d['Text'])
                if t: return t.group(1)
    return None
c0, b0, _ = req(NODE, 'POST', '/api/v1/org', {'accountType': 'business', 'registeredName': 'LogoutLive', 'shortName': 'logoutlive', 'contactEmail': A_EMAIL, 'adminFullName': 'Admin Live', 'password': PW, 'sendEmail': False, 'setupToken': SETUP_TOKEN})
# A signs in, points the SMTP at the sink, invites B (admin) and C (member)
p(f'== {LABEL}: node {NODE}, python {PY}')
for _ in range(20):
    c, a = login(A_EMAIL)
    if c == 200: break
    time.sleep(3)
A = a['accessToken']
c, b, _ = req(NODE, 'POST', '/api/v1/configurationManager/smtpConfig', {'host': SINK, 'port': 1025, 'fromEmail': 'no@x.test', 'username': '', 'password': '', 'allowUnencrypted': True}, A)
p(f'  smtp -> {c}')
people = {}
for name, role in (('b', 'admin'), ('c', 'member')):
    email = f'{name}-{int(time.time())}@logout-live.test'
    c, b, _ = req(NODE, 'POST', '/api/v1/users/bulk/invite', {'emails': [email], 'role': role}, A)
    tok = sink_token(email)
    c2, b2, _ = req(NODE, 'POST', '/api/v1/userAccount/password/reset/token', {'password': PW}, tok) if tok else (None, b'', {})
    cl, s = login(email)
    people[name] = {'email': email, 'id': claims(s['accessToken'])['userId'] if cl == 200 else None}
    p(f'  invited {name} ({role}): invite {c}, mail token {bool(tok)}, set password {c2}, sign in {cl}')
def event(label, fn, who):
    cl, s = login(people[who]['email'])
    tok = s['accessToken']
    before = (py(tok), py(tok))
    time.sleep(2.2)  # the Node API spares a token issued within a second of a password change, role change or lock
    t0 = time.time(); r = fn(); res = {}
    for wait in (0.0, 1.0):
        time.sleep(max(0, wait - (time.time() - t0))); res[wait] = py(tok)
    p(f'  {label}: event -> {r}; python before {before[0]}/{before[1]}, at 0 s {res[0.0]}, at 1 s {res[1.0]}')
    return {'event': label, 'before': before[0], 'at0': res[0.0], 'at1': res[1.0]}
results = []
bid, cid = people['b']['id'], people['c']['id']
# 1 password change by the person
def pw_change():
    cl, s = login(people['b']['email']); t = s['accessToken']
    return req(NODE, 'POST', '/api/v1/userAccount/password/reset', {'currentPassword': PW, 'newPassword': NEW}, t)[0]
cl, s = login(people['b']['email']); tok_pw = s['accessToken']; w = (py(tok_pw), py(tok_pw)); time.sleep(2.2)
t0 = time.time(); r = pw_change(); r0 = py(tok_pw); time.sleep(max(0, 1 - (time.time() - t0))); r1 = py(tok_pw)
p(f'  password change by the person: event -> {r}; python (token issued before it) before {w[0]}/{w[1]}, at 0 s {r0}, at 1 s {r1}')
results.append({'event': 'password change', 'before': w[0], 'at0': r0, 'at1': r1})
pwd[people['b']['email']] = NEW
# 2 role demotion of B (admin -> member) by A
results.append(event('role demotion (admin to member)', lambda: req(NODE, 'PUT', f'/api/v1/users/{bid}', {'role': 'member'}, A)[0], 'b'))
# 3 account lock of B by wrong passwords
def lock():
    last = None
    for i in range(12):
        last = login(people['b']['email'], 'Wr0ng!Passw0rd')[0]
    return last
results.append(event('account lock (12 wrong passwords)', lock, 'b'))
# 4 deletion of C by A
results.append(event('account deleted by the admin', lambda: req(NODE, 'DELETE', f'/api/v1/users/{cid}', None, A)[0], 'c'))
p('RESULT ' + json.dumps(results))
OUT_DIR = os.environ.get('OUT_DIR', '.session-revocation/out')
os.makedirs(OUT_DIR, exist_ok=True)
open(f'{OUT_DIR}/{LABEL}-events.txt', 'w').write('\n'.join(out) + '\n')
