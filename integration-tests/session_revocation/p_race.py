"""P4: refresh racing logout. Many refreshes in flight while the logout lands; every access (and, OSS, refresh) token
minted by them is then tried on Node and Python, at once and after Python's cache time.
usage: p_race.py <label> <who> <rounds>"""
import concurrent.futures as cf, json, os, sys, threading, time
from harness import *

ROT = os.environ.get('ROT_HEADER', 'x-pipeshub-refresh-rotation')
label, who, rounds = sys.argv[1], sys.argv[2], int(sys.argv[3])
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
email = st['people'][who]['email']
survivors = []
survivor_tokens = []   # (round, access, refresh) kept in memory only, to probe again after Python's cache time
later = []   # statuses of those probes, never the tokens
minted_total = 0
for rnd in range(rounds):
    c, s = login(email); A, R = s['accessToken'], s['refreshToken']
    uid = claims(A)['userId']
    out = []
    go = threading.Event()

    def refresher(i):
        go.wait()
        time.sleep(i * 0.002)
        c, j, h, ms = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, R, hdr={ROT: '1'})
        return (c, j.get('accessToken') if isinstance(j, dict) else None, j.get('refreshToken') if isinstance(j, dict) else None, time.time())

    with cf.ThreadPoolExecutor(24) as ex:
        futs = [ex.submit(refresher, i) for i in range(20)]
        go.set()
        time.sleep(0.012)
        tl = time.time(); lo = req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, A)[0]; tl2 = time.time()
        res = [f.result() for f in futs]
    minted = [r for r in res if r[0] == 200 and r[1]]
    minted_total += len(minted)
    alive = []
    for c, at, rt, t in minted:
        n = req(NODE, 'GET', f'/api/v1/users/{uid}', tok=at)[0]
        p = py(at)
        r2 = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, rt, hdr={ROT: '1'})[0] if rt else None
        if n == 200 or p == 200 or r2 == 200:
            alive.append({'node': n, 'python': p, 'rotated refresh': r2, 'sst-logout_ms': claims(at).get('sst', 0) - tl * 1000})
            survivor_tokens.append((rnd, at, rt))
    log(f'round {rnd}: logout {lo}; refreshes {[r[0] for r in res]}; minted {len(minted)}; alive after logout {len(alive)} {alive[:3]}')
    survivors += [(rnd, a) for a in alive]
    # This round's survivors are checked again after Python's cache time, before the next round's sign-out could end them.
    mine = [t for t in survivor_tokens if t[0] == rnd]
    if mine:
        time.sleep(31)
        for _, at, rt in mine:
            n = req(NODE, 'GET', f'/api/v1/users/{claims(at)["userId"]}', tok=at)[0]
            p = py(at)
            r2 = req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, rt, hdr={ROT: '1'})[0] if rt else None
            later.append({'round': rnd, 'node': n, 'python': p, 'refresh': r2})
        log(f'round {rnd}: survivors 31 s later (after Python\'s cache time): {later[-len(mine):]}')
    time.sleep(1.2)
log(f'TOTAL rounds {rounds}, minted {minted_total}, survived logout {len(survivors)}')
# Only 401 counts as refused (no refresh token to try is fine); any other answer (503, 500, a transport failure) is
# inconclusive, never a clean result.
alive_later = sum(1 for x in later if 200 in (x['node'], x['python'], x['refresh']))
refused_later = sum(1 for x in later if x['node'] == 401 and x['python'] == 401 and x['refresh'] in (401, None))
inconclusive_later = len(later) - alive_later - refused_later
log('RESULT ' + json.dumps({'rounds': rounds, 'minted': minted_total, 'survived': len(survivors),
                            'alive 31 s later': alive_later, 'inconclusive 31 s later': inconclusive_later}))
save(f'{OUT_DIR}/{label}.txt')
