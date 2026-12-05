"""P4b (OSS): N sign-ins (separate refresh families) of one user; each rotates its refresh token while the logout
lands. A rotated refresh token that still refreshes afterwards keeps the session for its whole life (and rotates on).
usage: p_race_rot.py <label> <who> <rounds> <families>"""
import concurrent.futures as cf, json, sys, threading, time
from harness import *

label, who, rounds, fam = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
H = {'x-pipeshub-refresh-rotation': '1'}
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
email = st['people'][who]['email']
tot = alive_rt = alive_at = 0
for rnd in range(rounds):
    sess = [login(email)[1] for _ in range(fam)]
    A = sess[0]['accessToken']; uid = claims(A)['userId']
    go = threading.Event()

    def rot(i):
        go.wait(); time.sleep(i * 0.003)
        c, j, h, ms = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, sess[i]['refreshToken'], hdr=H)
        return c, (j.get('accessToken'), j.get('refreshToken')) if c == 200 and isinstance(j, dict) else (None, None)

    with cf.ThreadPoolExecutor(fam + 2) as ex:
        fs = [ex.submit(rot, i) for i in range(fam)]
        go.set(); time.sleep(0.015)
        lo = req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, A)[0]
        res = [f.result() for f in fs]
    ok = [r[1] for r in res if r[0] == 200 and r[1][1]]
    tot += len(ok)
    chain = []
    for at, rt in ok:
        a = req(NODE, 'GET', f'/api/v1/users/{uid}', tok=at)[0]
        c, j, _, _ = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, rt, hdr=H)
        alive_at += a == 200; alive_rt += c == 200
        if c == 200:
            # keep rotating: the session lives on
            c2 = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, j['refreshToken'], hdr=H)[0]
            chain.append((a, c, c2, py(j['accessToken'])))
    log(f'round {rnd}: logout {lo}; rotations {[r[0] for r in res]}; rotated pairs {len(ok)}; survivors (access, refresh, 2nd rotation, python) {chain}')
    time.sleep(1.2)
log(f'TOTAL rotated pairs minted {tot}; access alive {alive_at}; refresh alive {alive_rt}')
save(f'{OUT_DIR}/{label}.txt')
