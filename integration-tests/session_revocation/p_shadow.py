"""P3: (a) a demoted admin's token minted <1 s before the demotion: does it keep admin rights (Node admin route, Python
require_org_admin)? (b) logout followed within the token's second by an allowance-type event (role change by the admin,
lock by an outsider's wrong passwords): does the event shadow the logout and revive the signed-out token?
usage: p_shadow.py <label> <admin-who> <member-who> <lock-who>"""
import json, sys, time
from harness import *

label, adm, mem, lck = sys.argv[1:5]
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
P = st['people']
c, a = login(st['admin']); A = a['accessToken']
R = {}


def at_second_start():
    while time.time() % 1 > 0.05:
        time.sleep(0.01)


def admin_probe(t):
    """an admin-only Node write (invite) and a Python admin route (indexing /admin/knowledge/extract)."""
    c1 = req(NODE, 'GET', f'/api/v1/users/{claims(t)["userId"]}/adminCheck', tok=t)[0]
    c2 = inside(8088, '/health/vector-db/memory', t)
    return c1, c2


# (a) demotion
req(NODE, 'PUT', f'/api/v1/users/{P[adm]["id"]}', {'role': 'admin'}, A)
time.sleep(2.2)
at_second_start()
c, s = login(P[adm]['email']); T = s['accessToken']
cl = claims(T); log(f'(a) {adm} token iat={cl["iat"]} sst%1000={cl.get("sst", 0) % 1000} role={cl.get("role")}; admin probe before: {admin_probe(T)}')
d = req(NODE, 'PUT', f'/api/v1/users/{P[adm]["id"]}', {'role': 'member'}, A)[0]
time.sleep(0.05)
R['demoted_token_admin_probe_0s'] = admin_probe(T)
time.sleep(1.5)
R['demoted_token_admin_probe_1.5s'] = admin_probe(T)
c, s = login(P[adm]['email']); R['fresh_token_role'] = claims(s['accessToken']).get('role'); R['fresh_token_admin_probe'] = admin_probe(s['accessToken'])
log(f'(a) demotion -> {d}; {R}')
# (b1) logout then role change in the same second
time.sleep(2.2)
at_second_start()
c, s = login(P[mem]['email']); T = s['accessToken']; RT = s['refreshToken']
lo = req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, T)[0]
after_logout = (req(NODE, 'GET', '/api/v1/users', tok=T)[0], pyall(T))
rc = req(NODE, 'PUT', f'/api/v1/users/{P[mem]["id"]}', {'role': 'admin'}, A)[0]
req(NODE, 'PUT', f'/api/v1/users/{P[mem]["id"]}', {'role': 'member'}, A)
el = time.time() % 1
time.sleep(0.2)
R['b1'] = {'logout': lo, 'after_logout': after_logout, 'role change': rc, 'fraction at role change': round(el, 3),
           'after role change (node, python)': (req(NODE, 'GET', '/api/v1/users', tok=T)[0], pyall(T)),
           'refresh after': req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, RT)[0]}
time.sleep(3)
R['b1']['+3s'] = (req(NODE, 'GET', '/api/v1/users', tok=T)[0], pyall(T), req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, RT)[0])
log(f'(b1) {R["b1"]}')
# (b2) logout then an outsider locks the account with wrong passwords (no token needed)
time.sleep(2.2)
at_second_start()
c, s = login(P[lck]['email']); T = s['accessToken']; RT = s['refreshToken']
lo = req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, T)[0]
import concurrent.futures as cf
with cf.ThreadPoolExecutor(12) as ex:
    codes = list(ex.map(lambda _: login(P[lck]['email'], 'Wr0ng!x')[0], range(12)))
el = time.time() % 1
time.sleep(0.2)
R['b2'] = {'logout': lo, 'wrong attempts': codes, 'fraction after lock': round(el, 3),
           'after lock (node, python)': (req(NODE, 'GET', '/api/v1/users', tok=T)[0], pyall(T)),
           'refresh after': req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, RT)[0]}
log(f'(b2) {R["b2"]}')
ub = req(NODE, 'PUT', f'/api/v1/users/{P[lck]["id"]}/unblock', {}, A)
time.sleep(0.3)
R['b2']['admin unblock'] = (ub[0], short(ub[1], 80))
R['b2']['after unblock (node, python)'] = (req(NODE, 'GET', '/api/v1/users', tok=T)[0], pyall(T))
R['b2']['refresh after unblock'] = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, RT)[0]
log(f'(b2 unblock) {R["b2"]}')
log('marker ' + str({k.split('/')[-1]: redis('get', k) for k in redis('--scan', '--pattern', '*sessionEnded*').split() if k.split('/')[-1] in (P[mem]['id'], P[lck]['id'], P[adm]['id'])}))
log('RESULT ' + json.dumps(R))
save(f'{OUT_DIR}/{label}.txt')
