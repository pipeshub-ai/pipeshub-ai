"""P14: the person's own password change keeps them signed in (the token the change answers with works on Node and on every
Python service at once and later) while the token they used does not; sign-out, then signing in again, works.
usage: p_self.py <label> <who> <rounds>"""
import json, sys, time
from harness import *

label, who, rounds = sys.argv[1], sys.argv[2], int(sys.argv[3])
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
P = st['people'][who]
uid = P['id']; ME = f'/api/v1/users/{uid}'
pw = PW
bad = 0
for i in range(rounds):
    c, s = login(P['email'], pw)
    assert c == 200, ('login', c)
    old = s['accessToken']
    base = pyall(old)   # what each Python service answers this person's working token: the fresh token must get the same
    new_pw = f'Lqa!Self{i}x{int(time.time()) % 100000}'
    c, j, _, _ = req(NODE, 'POST', '/api/v1/userAccount/password/reset', {'currentPassword': pw, 'newPassword': new_pw}, old)
    fresh = j.get('accessToken') if isinstance(j, dict) else None
    row = {'round': i, 'change': c, 'answered_token': bool(fresh), 'python baseline': base}
    for tag, delay in (('0s', 0), ('1s', 1.0), ('3s', 2.0)):
        time.sleep(delay)
        row['new ' + tag] = (req(NODE, 'GET', ME, tok=fresh)[0], pyall(fresh)) if fresh else None
        row['old ' + tag] = (req(NODE, 'GET', ME, tok=old)[0], pyall(old))
    pw = new_pw
    c2, s2 = login(P['email'], pw)
    row['relogin'] = c2
    cl = req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, s2['accessToken'])[0] if c2 == 200 else None
    c3, s3 = login(P['email'], pw)
    row['logout'] = cl; row['login_after_logout'] = c3
    row['old_pw_refused'] = login(P['email'], 'Lqa!Wrong0ld')[0] != 200
    log(json.dumps(row))
    base_ok = base[0] == 200 and base[1] == 200 and base[2] != 401 and base[2] < 500
    ok = (base_ok and c == 200 and fresh and all(row['new ' + t][0] == 200 and row['new ' + t][1] == base for t in ('0s', '1s', '3s'))
          and all(row['old ' + t][0] == 401 and all(x == 401 for x in row['old ' + t][1]) for t in ('0s', '1s', '3s'))
          and c2 == 200 and cl == 200 and c3 == 200)
    bad += 0 if ok else 1
log(f'RESULT own password change: {rounds - bad}/{rounds} rounds as required')
save(f'{OUT_DIR}/{label}.txt')
