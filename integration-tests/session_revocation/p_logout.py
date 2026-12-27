"""P1: logout ends every session-derived token at once, on Node (both instances) and on each Python service directly.
Also: other device of the same user, another user, PAT, re-login straight after. usage: p_logout.py <label> <who>"""
import json, sys, time
from harness import *

label, who = sys.argv[1], sys.argv[2]
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
email = st['people'][who]['email']
other = st['people']['d']['email'] if who != 'd' else st['people']['e']['email']
APP2 = os.environ.get('APP2_CONTAINER', f'{STACK}-app2-1')
log(f'== {label} ({STACK}), user {who}')
c, s1 = login(email); A1, R1 = s1['accessToken'], s1['refreshToken']
c, s2 = login(email); A2, R2 = s2['accessToken'], s2['refreshToken']
c, so = login(other); AO = so['accessToken']
uid = claims(A1)['userId']; ME = f'/api/v1/users/{uid}'
c, pj, _, _ = req(NODE, 'POST', '/api/v1/personal-access-tokens', {'name': 'lqa', 'expiryDays': 7}, A1)
pt = pj.get('token') if isinstance(pj, dict) else None
PAT = (pt.get('token') or pt.get('accessToken')) if isinstance(pt, dict) else pt
log(f'PAT create -> {c}, have PAT {bool(PAT)}')
# warm Python's 30 s cache on both instances, every service
log(f'before: node1 {req(NODE,"GET",ME,tok=A1)[0]} node2 {req(NODE2,"GET",ME,tok=A1)[0]} py(app) {pyall(A1)} py(app2) {pyall(A1, APP2)} dev2 {pyall(A2)}')
R = {}
t0 = time.time()
c, j, _, ms = req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, A1)
log(f'logout (instance 1) -> {c} {ms:.0f} ms, {time.time()-t0:.3f}s since sign-in phase end')
R['py app access'] = pyall(A1)
R['py app2 access'] = pyall(A1, APP2)
R['py app dev2'] = pyall(A2)
R['py published 8000'] = (py(A1), py(A1, PY2))
R['node1 access'] = req(NODE, 'GET', ME, tok=A1)[0]
R['node2 access'] = req(NODE2, 'GET', ME, tok=A1)[0]
R['node1 users list'] = req(NODE, 'GET', '/api/v1/users', tok=A1)[0]
R['node dev2 access'] = req(NODE, 'GET', ME, tok=A2)[0]
R['node2 refresh'] = req(NODE2, 'POST', '/api/v1/userAccount/refresh/token', {}, R1)[0]
R['node1 refresh dev2'] = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, R2)[0]
R['other user node'] = req(NODE, 'GET', '/api/v1/users', tok=AO)[0]
R['other user python'] = pyall(AO)
if PAT:
    R['PAT node'] = req(NODE, 'GET', ME, tok=PAT)[0]
    R['PAT python'] = pyall(PAT)
log(f'marker in redis: {[k for k in redis("--scan", "--pattern", "*sessionEnded*").split()]}')
for k in redis('--scan', '--pattern', '*sessionEnded*').split():
    log(f'  {k} = {redis("get", k)[:120]}')
c, s3 = login(email)
A3, R3 = s3['accessToken'], s3['refreshToken']
R['relogin'] = c
R['relogin node'] = req(NODE, 'GET', ME, tok=A3)[0]
R['relogin python'] = pyall(A3)
R['relogin refresh'] = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, R3)[0]
time.sleep(1.1)
R['old access +1s'] = (req(NODE, 'GET', ME, tok=A1)[0], pyall(A1))
for k, v in R.items():
    log(f'  {k}: {v}')
log('RESULT ' + json.dumps(R))
save(f'{OUT_DIR}/{label}.txt')
