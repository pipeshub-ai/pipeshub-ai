"""P17: the cases a sign-in and its tokens must satisfy, one table, so the same run can be repeated on a base and a head image.
  1 sign-out            access token and refresh token refused afterwards; another person untouched; a PAT survives
  2 password reset      (mail link) every existing session of the person refused, access and refresh; PAT survives
  3 password change     (by the person) the other sessions end; the person's own request gets a token that works
  4 removal by an admin session, refresh token and PAT refused
  6 refresh rotation    does a refresh answer with a new refresh token, and is the replaced one refused? (reported, not asserted:
                        the answer is the design of the build under test)
  7 PAT                 survives sign-out and reset; refused after its own revoke and after the person's removal; scopes enforced
Case 5 (the organisation deleted) is p_deleted_org.py and p_orgremoved.py: they delete the organisation, so they run last.
usage: p_cases.py <label>      people used: c, d, e, f, g, h, i, j (members); bootstrap them first:
  bootstrap.py b:admin c d e f g h i j
Prints one line per assertion, `PASS`/`FAIL` against the expected status; the last line is `RESULT n/N`."""
import json, sys, time
from harness import *

label = sys.argv[1]
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
P = st['people']
NEW = 'Lqa!N3wPassw0rd9'
REFRESH = '/api/v1/userAccount/refresh/token'
RESULTS = []
forgot = '/api/v1/userAccount/password/forgot'
WANT = set(os.environ.get('CASES', '1 2 3 4 6 7').split())   # a subset: the cases change people's passwords and remove one, so each run needs a fresh stack


def check(name, got, want):
    ok = got == want
    RESULTS.append(ok)
    log(f'{"PASS" if ok else "FAIL"}  {name}: got {got}, want {want}')


def session(who, pw=PW, org=None):
    c, s = login(P[who]['email'] if who in P else who, pw, org=org)
    assert c == 200 and isinstance(s, dict) and s.get('accessToken'), (who, c, short(s))
    return s['accessToken'], s['refreshToken']


def node(tok, path=None):
    return req(NODE, 'GET', path or '/api/v1/users', tok=tok)[0]


def refresh(rt, rotate=False):
    c, j, _, _ = req(NODE, 'POST', REFRESH, {}, rt, hdr={'x-pipeshub-refresh-rotation': '1'} if rotate else None)
    return c, (j.get('refreshToken') if isinstance(j, dict) else None), (j.get('accessToken') if isinstance(j, dict) else None)


def make_pat(access, name='p17', scopes=None):
    body = {'name': name, 'expiryDays': 7}
    if scopes:
        body['scopes'] = scopes
    c, pj, _, _ = req(NODE, 'POST', '/api/v1/personal-access-tokens', body, access)
    pt = pj.get('token') if isinstance(pj, dict) else None
    tok = (pt.get('token') or pt.get('accessToken')) if isinstance(pt, dict) else pt
    tid = (pt.get('id') or pt.get('_id') or pt.get('tokenId')) if isinstance(pt, dict) else None
    tid = tid or (pj.get('id') if isinstance(pj, dict) else None)
    assert tok, (c, short(pj))
    return tok, tid, c


def uid_of(access):
    return claims(access)['userId']


log(f'== {label} ({STACK})')
c, a = login(st['admin']); ADMIN = a['accessToken']

# ---- 1 sign-out
if '1' in WANT:
    A, R = session('c'); A2, R2 = session('c')
    PAT1, _, _ = make_pat(A)
    ME1 = f'/api/v1/users/{uid_of(A)}'
    Ao, _ = session('d')
    MEo = f'/api/v1/users/{uid_of(Ao)}'
    check('1 before: access / refresh / PAT work', (node(A, ME1), refresh(R)[0], node(PAT1, ME1)), (200, 200, 200))
    check('1 before: another person\'s session works', node(Ao, MEo), 200)
    c, *_ = req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, A)
    check('1 logout answered', c, 200)
    check('1 old access token', node(A, ME1), 401)
    check('1 old refresh token', refresh(R)[0], 401)
    check('1 same person, other device: access', node(A2, ME1), 401)
    check('1 same person, other device: refresh', refresh(R2)[0], 401)
    check('1 PAT survives', node(PAT1, ME1), 200)
    check('1 another person untouched (session made before the logout)', node(Ao, MEo), 200)
    A3, R3 = session('c')
    check('1 signing in again works', (node(A3, ME1), refresh(R3)[0]), (200, 200))


# ---- 2 password reset by the mail link
if '2' in WANT:
    A, R = session('e'); A2, R2 = session('e')
    PAT2, _, _ = make_pat(A)
    ME2 = f'/api/v1/users/{uid_of(A)}'
    t0 = time.time()
    check('2 forgot-password answered', req(NODE, 'POST', forgot, {'email': P['e']['email']})[0] in (200, 201, 202, 204), True)
    link = wait_mail(P['e']['email'], r'#token=([\w\-.]+)', after=t0)
    check('2 the mail carries a link token', bool(link), True)
    check('2 reset by the link', req(NODE, 'POST', '/api/v1/userAccount/password/reset/token', {'password': NEW}, link)[0], 200)
    check('2 old access token (device 1)', node(A, ME2), 401)
    check('2 old access token (device 2)', node(A2, ME2), 401)
    check('2 old refresh token (device 1)', refresh(R)[0], 401)
    check('2 old refresh token (device 2)', refresh(R2)[0], 401)
    check('2 PAT survives', node(PAT2, ME2), 200)
    check('2 old password refused', login(P['e']['email'], PW)[0] != 200, True)
    A3, R3 = session('e', NEW)
    check('2 new password signs in', (node(A3, ME2), refresh(R3)[0]), (200, 200))
    P['e']['pw'] = NEW


# ---- 3 password change by the person
if '3' in WANT:
    A1, R1 = session('f'); A2, R2 = session('f')
    ME3 = f'/api/v1/users/{uid_of(A1)}'
    c, j, _, _ = req(NODE, 'POST', '/api/v1/userAccount/password/reset', {'currentPassword': PW, 'newPassword': NEW}, A1)
    check('3 change answered', c, 200)
    own = (j.get('accessToken') if isinstance(j, dict) else None)
    own_r = (j.get('refreshToken') if isinstance(j, dict) else None)
    check('3 the request that changed it gets a token that works', node(own, ME3) if own else None, 200)
    log(f'INFO 3  the change answers with a refresh token: {bool(own_r)} (by design only an access token: the person signs in again for a refresh token)')
    check('3 the token it used', node(A1, ME3), 401)
    check('3 the other device: access', node(A2, ME3), 401)
    check('3 the other device: refresh', refresh(R2)[0], 401)
    check('3 the used refresh token', refresh(R1)[0], 401)
    P['f']['pw'] = NEW


# ---- 4 removal by an admin
if '4' in WANT:
    A1, R1 = session('g'); A2, R2 = session('g')
    PAT4, PTID4, _ = make_pat(A1)
    ME4 = f'/api/v1/users/{uid_of(A1)}'
    check('4 before: access / PAT', (node(A1, ME4), node(PAT4, ME4)), (200, 200))
    check('4 admin removes the person', req(NODE, 'DELETE', f'/api/v1/users/{P["g"]["id"]}', None, ADMIN)[0], 200)
    check('4 session (device 1)', node(A1, ME4), 401)
    check('4 session (device 2)', node(A2, ME4), 401)
    check('4 refresh token (device 1)', refresh(R1)[0], 401)
    check('4 refresh token (device 2)', refresh(R2)[0], 401)
    check('4 PAT', node(PAT4, ME4), 401)


# ---- 6 refresh rotation (reported)
if '6' in WANT:
    A, R = session('h')
    c1, new_r, _ = refresh(R)
    check('6 without the rotation header the answer keeps the token (older clients)', (c1, bool(new_r)), (200, False))
    c2, r2, _ = refresh(R, True)
    check('6 asking for rotation answers with a new refresh token', (c2, bool(r2) and r2 != R), (200, True))
    c3, r3, _ = refresh(R, True)
    check('6 the replaced token, replayed at once (a retry or a second tab), is answered with the family\'s current token', (c3, r3 == r2), (200, True))
    time.sleep(61)   # REFRESH_REUSE_GRACE_MS is 60 s
    check('6 the replaced token, replayed after the grace, is refused', refresh(R, True)[0], 401)
    check('6 the replay ended the whole family: the replacement is refused too', refresh(r2, True)[0] if r2 else None, 401)

# ---- 7 PAT
if '7' in WANT:
    A, R = session('i')
    ME7 = f'/api/v1/users/{uid_of(A)}'
    PAT7, PTID7, c = make_pat(A, 'p17-own')
    check('7 PAT works', node(PAT7, ME7), 200)
    if PTID7:
        check('7 its own revoke answered', req(NODE, 'DELETE', f'/api/v1/personal-access-tokens/{PTID7}', None, A)[0] in (200, 204), True)
        check('7 PAT after its own revoke', node(PAT7, ME7), 401)
    else:
        log('FAIL  7 no token id in the create answer: cannot revoke')
        RESULTS.append(False)
    # scopes: a PAT limited to reading the organisation must not write a conversation
    scs = req(NODE, 'GET', '/api/v1/personal-access-tokens/scopes', None, A)[1]
    names = [s.get('name') or s.get('scope') for s in (scs.get('scopes') if isinstance(scs, dict) else scs or [])] if scs else []
    narrow = 'org:read' if 'org:read' in names else (names[0] if names else None)
    if narrow:
        PATN, _, _ = make_pat(A, 'p17-narrow', [narrow])
        c, j, _, _ = req(NODE, 'POST', '/api/v1/conversations/create', {'query': 'hi'}, PATN)
        check(f'7 PAT limited to {narrow} cannot create a conversation', c in (401, 403), True)
    else:
        log('FAIL  7 no PAT scopes listed')
        RESULTS.append(False)


n = sum(RESULTS)
log(f'RESULT {n}/{len(RESULTS)}')
save(f'{OUT_DIR}/{label}.txt')
