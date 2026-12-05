"""P9: an organisation that is removed ends every session in it at once: its admin's old token no longer writes the instance
settings, and a member's no longer reads anything, on this API and on the Python services reached directly.
Run it last on a stack (the organisation does not come back). usage: p_orgremoved.py <label> <admin-email> <member>"""
import json, sys, time
from harness import *

label, adm, who = sys.argv[1], sys.argv[2], sys.argv[3]
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
member = st['people'][who]
c, a = login(adm); A = a['accessToken']
c, m = login(member['email']); M = m['accessToken']
log(f'before: admin token on this API {req(NODE, "GET", "/api/v1/users", tok=A)[0]}, on Python {py(A)}; member token on this API {req(NODE, "GET", "/api/v1/users", tok=M)[0]}, on Python {py(M)}')
time.sleep(2.2)
c, j, _, _ = req(NODE, 'DELETE', '/api/v1/org', tok=A)
log(f'remove the organisation -> {c} {short(j)}')
t0 = time.time()
res = {}
for wait in (0.0, 1.0):
    time.sleep(max(0, wait - (time.time() - t0)))
    smtp = req(NODE, 'POST', '/api/v1/configurationManager/smtpConfig', {'host': 'sink.invalid', 'port': 1025, 'fromEmail': 'x@y.test', 'username': '', 'password': ''}, A)[0]
    res[wait] = {'admin writes instance settings': smtp,
                 'admin reads users': req(NODE, 'GET', '/api/v1/users', tok=A)[0],
                 'member reads users': req(NODE, 'GET', '/api/v1/users', tok=M)[0],
                 'admin on Python': py(A), 'member on Python': py(M),
                 'admin refresh': req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, a.get('refreshToken'))[0] if a.get('refreshToken') else None}
    log(f'at {wait:.0f} s after: {res[wait]}')
log('RESULT ' + json.dumps({str(k): v for k, v in res.items()}))
save(f'{OUT_DIR}/{label}.txt')
