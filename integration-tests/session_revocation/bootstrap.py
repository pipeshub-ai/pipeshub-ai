"""The first organisation + SMTP to this stack's mailpit + invited people. Writes state-<STACK>.json (ids and emails, no tokens)."""
import json, sys, time
from harness import *

ADMIN = f'admin@{DOM}'
import os
SF=f'{STATE_DIR}/state-{STACK}.json'
state = json.load(open(SF)) if os.path.exists(SF) else {'admin': ADMIN, 'people': {}}
c, j, _, _ = req(NODE, 'POST', '/api/v1/org', {'accountType': 'business', 'registeredName': 'LqaOrg', 'shortName': 'lqaorg', 'contactEmail': ADMIN, 'adminFullName': 'Lqa Admin', 'password': PW, 'sendEmail': False, 'setupToken': SETUP_TOKEN})
log(f'create org -> {c} {short(j)}')
for _ in range(30):
    c, a = login(ADMIN)
    if c == 200:
        break
    time.sleep(3)
assert c == 200, (c, a)
A = a['accessToken']
state['org'] = claims(A)['orgId']
state['adminId'] = claims(A)['userId']
c, j, _, _ = req(NODE, 'POST', '/api/v1/configurationManager/smtpConfig', {'host': SINK_IP, 'port': 1025, 'fromEmail': f'noreply@{DOM}', 'username': '', 'password': '', 'allowUnencrypted': True}, A)
log(f'smtp -> {c} {short(j)}')
# An invitation needs an embedding model, which a member cannot add; the built-in one needs no key.
c, j, _, _ = req(NODE, 'GET', '/api/v1/configurationManager/ai-models', None, A)
if not any(m.get('isDefault') for m in (((j or {}).get('models') or {}).get('embedding') or [])):
    c, j, _, _ = req(NODE, 'GET', '/api/v1/configurationManager/ai-models/registry?capability=embedding', None, A)
    name = next((p.get('modelName') for p in (j or {}).get('providers') or [] if p.get('providerId') == 'default'), None)
    assert name, 'the registry names no built-in embedding model'
    c, j, _, _ = req(NODE, 'POST', '/api/v1/configurationManager/ai-models/providers', {'modelType': 'embedding', 'provider': 'default', 'configuration': {'model': name}, 'isDefault': True}, A, timeout=600)
    log(f'embedding -> {c} {short(j)}')
    assert c in (200, 201), (c, j)
failed = []
for name, role in [tuple(n.split(':')) if ':' in n else (n, 'member') for n in sys.argv[1:]] or [('b', 'admin'), ('c', 'member'), ('d', 'member'), ('e', 'member'), ('f', 'member'), ('g', 'admin')]:
    email = f'{name}@{DOM}'
    c, j, _, _ = req(NODE, 'POST', '/api/v1/users/bulk/invite', {'emails': [email], 'role': role}, A)
    tok = wait_mail(email, r'#token=([\w\-.]+)')
    c2 = req(NODE, 'POST', '/api/v1/userAccount/password/reset/token', {'password': PW}, tok)[0] if tok else None
    cl, s = login(email) if c2 == 200 else (None, None)
    uid = claims(s['accessToken']).get('userId') if cl == 200 and isinstance(s, dict) and s.get('accessToken') else None
    log(f'invite {name} ({role}) -> {c}; mail token {bool(tok)}; set password {c2}; sign in {cl}')
    step = ('the invitation mail did not arrive' if not tok else 'setting the password failed' if c2 != 200
            else 'signing in failed' if not uid else None)
    if step:
        log(f'FAIL  {name}: {step}; not added to the state file')
        failed.append(name)
        continue
    state['people'][name] = {'email': email, 'role': role, 'id': uid}
json.dump(state, open(f'{STATE_DIR}/state-{STACK}.json', 'w'), indent=1)
log(f'RESULT bootstrap: {"FAIL (" + ", ".join(failed) + ")" if failed else "PASS"}')
save(f'{OUT_DIR}/{STACK}-bootstrap-{len(sys.argv)}.txt')
sys.exit(1 if failed else 0)
