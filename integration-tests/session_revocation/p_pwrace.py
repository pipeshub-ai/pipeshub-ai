"""A password change racing a sign-out of the same person (another session), at random offsets (-30 to +60 ms). Outcomes per
trial: the change answered 200 (the sign-out came after), the change refused and the password NOT changed (closed), the change
refused but the password changed anyway (the residual: a sign-out that landed between the last look at the session and the
write). usage: p_pwrace.py <label> <who> <trials>"""
import concurrent.futures as cf, json, os, random, sys, time
from harness import *

label, who, trials = sys.argv[1], sys.argv[2], int(sys.argv[3])
seed = int.from_bytes(os.urandom(4), 'big')
rng = random.Random(seed)
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
email = st['people'][who]['email']
cur = PW
log(f'seed {seed}, {trials} trials')
tally = {}
for t in range(trials):
    c, s = login(email, cur); T = s['accessToken']
    c2, o = login(email, cur); OT = o['accessToken']
    new = f'Lqa!Rc{t}x{rng.randint(1000, 9999)}'
    off = rng.uniform(-0.03, 0.06)
    with cf.ThreadPoolExecutor(2) as ex:
        if off >= 0:
            f1 = ex.submit(req, NODE, 'POST', '/api/v1/userAccount/password/reset', {'currentPassword': cur, 'newPassword': new}, T); time.sleep(off)
            f2 = ex.submit(req, NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, OT)
        else:
            f2 = ex.submit(req, NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, OT); time.sleep(-off)
            f1 = ex.submit(req, NODE, 'POST', '/api/v1/userAccount/password/reset', {'currentPassword': cur, 'newPassword': new}, T)
        ch, lo = f1.result()[0], f2.result()[0]
    new_ok = login(email, new)[0] == 200
    if new_ok:
        cur = new
    k = ('change 200' if ch == 200 else f'change {ch}') + (', password changed' if new_ok else ', password unchanged')
    tally[k] = tally.get(k, 0) + 1
    time.sleep(1.1)
log(f'sign-out race: {tally}')
refused_changed = sum(v for k, v in tally.items() if k.startswith('change 401') and k.endswith('password changed'))
refused = sum(v for k, v in tally.items() if k.startswith('change 401'))
log(f'RESULT refused but password changed: {refused_changed} of {refused} refused ({trials} trials)')
save(f'{OUT_DIR}/{label}.txt')
