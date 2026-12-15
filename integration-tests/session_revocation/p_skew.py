"""Two API instances whose clocks differ by SKEW ms (the second one's, through libfaketime: see stack/compose.yml). A session
starts on one instance and is ended on the other, and both are timed by the document store's clock, so the skew must make no
difference. usage: p_skew.py <label> <who> <skew_ms> <fast|slow>   (which way the second instance's clock runs)
(A) sign in on instance 2, sign out on instance 1 at once: the session must be dead on both instances, on refresh and on
    Python, now and after the skew has passed. (B) sign in on instance 1, sign out on instance 2, sign in again on instance 1
    at once: the new session must work."""
import json, sys, time
from harness import *

label, who, skew = sys.argv[1], sys.argv[2], int(sys.argv[3])
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
email = st['people'][who]['email']; uid = st['people'][who]['id']
ME = f'/api/v1/users/{uid}'
bad = 0


def state(t, r=None):
    return (req(NODE, 'GET', ME, tok=t)[0], req(NODE2, 'GET', ME, tok=t)[0], py(t),
            req(NODE, 'POST', '/api/v1/userAccount/refresh/token', {}, r)[0] if r else None)


for rnd in range(3):
    c, s = login(email, base=NODE2); T, R = s['accessToken'], s['refreshToken']
    lag = claims(T)['sst'] - time.time() * 1000
    lo = req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, T)[0]
    a0 = state(T, R)
    time.sleep(skew / 1000 + 1)
    a1 = state(T, R)
    dead = all(x in (401, None) for x in a0 + a1)
    bad += 0 if dead else 1
    log(f'(A{rnd}) signed in on instance 2: sst - real now = {lag:.0f} ms; logout on instance 1 -> {lo}; node1, node2, python, refresh = {a0}; after {skew/1000+1:.0f} s = {a1}; dead: {dead}')
    time.sleep(1)
for rnd in range(3):
    c, s = login(email, base=NODE); T = s['accessToken']
    lo = req(NODE2, 'POST', '/api/v1/userAccount/logout/manual', {}, T)[0]
    c, s2 = login(email, base=NODE)
    ok = lo == 200 and c == 200 and tuple(state(s2['accessToken'], s2['refreshToken'])) == (200, 200, 200, 200)
    bad += 0 if ok else 1
    log(f'(B{rnd}) signed in on instance 1, logout on instance 2 -> {lo}; immediate re-sign-in {c}: works on both instances and Python: {ok}')
    time.sleep(1)
log(f'RESULT skew {skew} ms: {"PASS" if bad == 0 else "FAIL"} ({bad} rounds wrong of 6)')
save(f'{OUT_DIR}/{label}.txt')
