"""P2: each session-ending event; Node and every Python service, with a token 2.2 s old (must be refused at once) and
one ~0.2 s old (Node's 1 s allowance where it applies; Python must agree with Node). usage: p_events.py <label>"""
import json, sys, time
from harness import *

label = sys.argv[1]
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
P = st['people']
NEW = 'Lqa!N3wPassw0rd'
pwd = {}
c, a = login(st['admin']); A = a['accessToken']


def tok(who):
    c, s = login(P[who]['email'], pwd.get(who, PW))
    assert c == 200, (who, c, s)
    return s['accessToken']


def state(t, uid):
    return (req(NODE, 'GET', f'/api/v1/users/{uid}', tok=t)[0], pyall(t))


def event(name, who, fn, fresh=True):
    uid = P[who]['id']
    old = tok(who)
    w = state(old, uid)
    time.sleep(2.2)
    young = tok(who) if fresh else None
    if young:
        state(young, uid)
    time.sleep(0.15)
    t0 = time.time(); r = fn(); dt = time.time() - t0
    o0 = state(old, uid); y0 = state(young, uid) if young else None
    time.sleep(1.0)
    o1 = state(old, uid); y1 = state(young, uid) if young else None
    log(f'{name}: event -> {r} ({dt*1000:.0f} ms); old token before {w}; at 0 s {o0}; at +1 s {o1}; young (0.2 s) at 0 s {y0}; +1 s {y1}')
    return {'event': name, 'old_before': w, 'old_0': o0, 'old_1': o1, 'young_0': y0, 'young_1': y1}


res = []


def pw_change():
    t = tok('e')
    c = req(NODE, 'POST', '/api/v1/userAccount/password/reset', {'currentPassword': PW, 'newPassword': NEW}, t)[0]
    pwd['e'] = NEW
    return c


res.append(event('password change (self)', 'e', pw_change, fresh=False))
res.append(event('role demotion b admin->member', 'b', lambda: req(NODE, 'PUT', f'/api/v1/users/{P["b"]["id"]}', {'role': 'member'}, A)[0]))


def lock():
    return [login(P['f']['email'], 'Wr0ng!pass')[0] for _ in range(11)][-1]


res.append(event('account lock f (11 wrong)', 'f', lock))
res.append(event('deactivate i by admin', 'i', lambda: req(NODE, 'PUT', f'/api/v1/users/{P["i"]["id"]}/deactivate', {}, A)[0]))
res.append(event('delete d by admin', 'd', lambda: req(NODE, 'DELETE', f'/api/v1/users/{P["d"]["id"]}', None, A)[0]))
# restore d: re-invite the deleted address; d's tokens from before the deletion must stay dead
log(f'restore d by re-invite -> {req(NODE, "POST", "/api/v1/users/bulk/invite", {"emails": [P["d"]["email"]], "role": "member"}, A)[0]}')
for k in redis('--scan', '--pattern', '*sessionEnded*').split():
    log(f'  marker {k.split("/")[-1]} = {redis("get", k)}')
log('RESULT ' + json.dumps(res))
save(f'{OUT_DIR}/{label}.txt')
