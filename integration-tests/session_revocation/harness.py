"""Shared helpers for the session checks (stdlib only). Tokens are never printed: only <tok:len>."""
import base64, json, os, re, subprocess, time, urllib.error, urllib.request

STACK = os.environ.get('STACK', 'eeh')

NODE = os.environ.get('NODE', 'http://127.0.0.1:3000')
NODE2 = os.environ.get('NODE2', 'http://127.0.0.1:3001')
PY = os.environ.get('PY', 'http://127.0.0.1:8000')
PY2 = os.environ.get('PY2', 'http://127.0.0.1:8001')
MP = os.environ.get('MP', 'http://127.0.0.1:8025')
SINK_IP = os.environ.get('SINK_IP', '')
APP = os.environ.get('APP_CONTAINER', f'{STACK}-app-1')
PW = 'Lqa!Passw0rd7'
DOM = 'lqa.test'
OUT = []
STATE_DIR = os.environ.get("STATE_DIR", ".session-revocation")
OUT_DIR = os.environ.get("OUT_DIR", ".session-revocation/out")
PROJECT = os.environ.get("PROJECT", STACK)
SECRETS_FILE = os.environ.get("SECRETS_FILE", f"{STATE_DIR}/secrets-{STACK}.env")


def _setup_token():
    """What the first account of a new stack asks for: the environment's, else the one stack/up.sh saved."""
    token = os.environ.get('PIPESHUB_SETUP_TOKEN')
    if token or not os.path.exists(SECRETS_FILE):
        return token or ''
    with open(SECRETS_FILE, encoding='utf-8') as f:
        return dict(line.split('=', 1) for line in f.read().split()).get('PIPESHUB_SETUP_TOKEN', '')


SETUP_TOKEN = _setup_token()


def log(s):
    print(s, flush=True)
    OUT.append(s)


def save(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, 'w').write('\n'.join(OUT) + '\n')


def redact(o):
    if isinstance(o, dict):
        return {k: (f'<tok:{len(v)}>' if isinstance(v, str) and (k.lower().endswith('token') or k.lower() in ('token', 'secret', 'jwtauthtoken')) else redact(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [redact(x) for x in o]
    if isinstance(o, str):
        return re.sub(r'eyJ[\w-]+\.[\w-]+\.[\w-]+', '<jwt>', o)
    return o


def req(base, m, path, body=None, tok=None, hdr=None, timeout=60):
    d = json.dumps(body).encode() if body is not None else None
    q = urllib.request.Request(base + path, d, method=m)
    q.add_header('content-type', 'application/json')
    if tok:
        q.add_header('authorization', 'Bearer ' + tok)
    for k, v in (hdr or {}).items():
        q.add_header(k, v)
    t = time.time()
    try:
        x = urllib.request.urlopen(q, timeout=timeout)
        c, b, h = x.status, x.read(), dict(x.headers)
    except urllib.error.HTTPError as e:
        c, b, h = e.code, e.read(), dict(e.headers)
    ms = (time.time() - t) * 1000
    try:
        j = json.loads(b)
    except Exception:
        j = b.decode(errors='replace')[:300]
    return c, j, h, ms


def short(j, n=140):
    return json.dumps(redact(j))[:n]


def claims(t):
    return json.loads(base64.urlsafe_b64decode(t.split('.')[1] + '=='))


class ProbeError(Exception):
    """A request could not be made or gave no HTTP status, so no status can be reported."""


def inside(port, path, tok, container=None, method='GET', strict=True):
    """Status of <method> http://127.0.0.1:<port><path> from inside the app container (Python services not published).
    Raises ProbeError when docker or curl fails or no HTTP status comes back; strict=False returns 0 instead."""
    extra = ['-X', 'POST', '-H', 'content-type: application/json', '-d', '{}'] if method == 'POST' else []
    r = subprocess.run(['docker', 'exec', container or APP, 'curl', '-s', '-m', '20', '-o', '/dev/null', '-w', '%{http_code}', *extra, '-H', f'authorization: Bearer {tok}', f'http://127.0.0.1:{port}{path}'], capture_output=True, text=True)
    out = r.stdout.strip()
    if r.returncode == 0 and re.fullmatch(r'[1-5]\d\d', out):
        return int(out)
    if not strict:
        return 0
    err = (r.stderr or '').replace(tok, '<tok>') if tok else (r.stderr or '')
    raise ProbeError(f'{method} :{port}{path} in {container or APP}: exit {r.returncode}, status {out[:10]!r}, {err.strip()[:200]!r}')


def py(tok, base=None, path='/api/v1/health'):
    return req(base or PY, 'GET', path, tok=tok)[0]


# ---------- sign-in ----------
def login(email, pw=PW, base=None, org=None):
    """Session tokens (access, refresh) for email."""
    base = base or NODE
    c, j, h, _ = req(base, 'POST', '/api/v1/userAccount/initAuth', {'email': email})
    st = h.get('x-session-token') or h.get('X-Session-Token')
    c, j, h, _ = req(base, 'POST', '/api/v1/userAccount/authenticate', {'method': 'password', 'credentials': {'password': pw}, 'email': email}, hdr={'x-session-token': st or ''})
    return c, j


def mails(to=None):
    ms = json.load(urllib.request.urlopen(f'{MP}/api/v1/messages?limit=500'))['messages']
    return [m for m in ms if to is None or any(t['Address'].lower() == to.lower() for t in m['To'])]


def mail_body(mid):
    d = json.load(urllib.request.urlopen(f'{MP}/api/v1/message/{mid}'))
    return d['HTML'] + '\n' + d['Text']


def wait_mail(to, pattern, after=0, tries=60):
    for _ in range(tries):
        for m in mails(to):
            if after and m['Created'] and _ts(m['Created']) < after:
                continue
            g = re.search(pattern, mail_body(m['ID']))
            if g:
                return g.group(1)
        time.sleep(0.5)
    return None


def _ts(s):
    from datetime import datetime
    return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()


def mongo(js):
    """Runs a mongosh script against this stack's DB; returns stdout."""
    env = dict(l.split('=', 1) for l in open(SECRETS_FILE).read().split())
    r = subprocess.run(['docker', 'exec', f'{PROJECT}-mongodb-1', 'mongosh', '--quiet', '-u', 'admin', '-p', env['MONGO_PASSWORD'], '--authenticationDatabase', 'admin', 'es', '--eval', js], capture_output=True, text=True)
    return r.stdout.strip() + r.stderr.strip()[:300]


def redis(*args):
    r = subprocess.run(['docker', 'exec', f'{PROJECT}-redis-1', 'redis-cli', *args], capture_output=True, text=True)
    return r.stdout.strip()


def pyall(tok, container=None, strict=True):
    """query 8000, connectors 8088, indexing 8091, each reached directly inside the container."""
    return (inside(8000, '/api/v1/health', tok, container, strict=strict), inside(8088, '/api/v1/connectors/registry', tok, container, strict=strict),
            inside(8091, '/admin/implicit-relations/run', tok, container, 'POST', strict=strict))
