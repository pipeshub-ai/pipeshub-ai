"""A deleted organisation's admin token on the routers that read models or run chats, against a fake OpenAI-compatible
endpoint that must receive nothing. Two steps, so the token can outlive an image swap (a deletion made before a deploy):
  p_deleted_org.py prepare <label> <admin-email> <fake-host>   point the organisation's chat model at the fake endpoint, mint a
                                                               session token, a personal access token and an OAuth app token,
                                                               check the routes work, delete the organisation, keep the tokens
  p_deleted_org.py check <label> <fake-host>                   with that token: every route refuses, the endpoint got 0 requests
<fake-host> is this machine as the stack sees it (the stack network's gateway). The fake endpoint listens on port FAKE_PORT
(default 48999) while the step runs. The token is kept in STATE_DIR/deleted-org-token.txt: delete it afterwards."""
import http.server, json, os, sys, threading
from harness import *

mode, label = sys.argv[1], sys.argv[2]
PORT = int(os.environ.get('FAKE_PORT', '48999'))
TOKEN_FILE = f'{STATE_DIR}/deleted-org-token.txt'   # three lines: session, personal access token, OAuth app token
hits = []


class Fake(http.server.BaseHTTPRequestHandler):
    def _answer(self):
        n = int(self.headers.get('content-length') or 0)
        if n: self.rfile.read(n)
        hits.append(f'{self.command} {self.path}')
        body = json.dumps({'id': 'x', 'object': 'chat.completion', 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'hi'}, 'finish_reason': 'stop'}], 'data': []}).encode()
        self.send_response(200); self.send_header('content-type', 'application/json'); self.send_header('content-length', str(len(body))); self.end_headers(); self.wfile.write(body)
    do_GET = do_POST = _answer
    def log_message(self, *a): pass


srv = http.server.ThreadingHTTPServer(('0.0.0.0', PORT), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()

ROUTES = [
    ('models list', 'GET', '/api/v1/openai/models', None),
    ('models list (/v1)', 'GET', '/v1/models', None),
    ('model retrieve', 'GET', '/api/v1/openai/models/fake', None),
    ('chat completions', 'POST', '/api/v1/openai/chat/completions', {'model': 'fake', 'messages': [{'role': 'user', 'content': 'hi'}]}),
    ('responses', 'POST', '/api/v1/openai/responses', {'model': 'fake', 'input': 'hi'}),
    ('models list (/api/v1/models)', 'GET', '/api/v1/models', None),
    ('create a conversation', 'POST', '/api/v1/conversations/create', {'query': 'hi'}),
    ('userinfo (OAuth profile)', 'GET', '/api/v1/oauth2/userinfo', None),
    ('stream a conversation', 'POST', '/api/v1/conversations/stream', {'query': 'hi'}),
    ('add a message', 'POST', '/api/v1/conversations/0123456789abcdef01234567/messages', {'query': 'hi'}),
    ('stream a message', 'POST', '/api/v1/conversations/0123456789abcdef01234567/messages/stream', {'query': 'hi'}),
    ('agent chat: create', 'POST', '/api/v1/agents/some-agent/conversations', {'query': 'hi'}),
    ('agent chat: stream', 'POST', '/api/v1/agents/some-agent/conversations/stream', {'query': 'hi'}),
    ('agent chat: stream a message', 'POST', '/api/v1/agents/some-agent/conversations/0123456789abcdef01234567/messages/stream', {'query': 'hi'}),
]


def sweep(tok):
    out = {}
    for name, m, p, b in ROUTES:
        out[name] = req(NODE, m, p, b, tok)[0]
    return out


if mode == 'prepare':
    admin, fake_host = sys.argv[3], sys.argv[4]
    c, s = login(admin); T = s['accessToken']
    model = {'provider': 'openAICompatible', 'configuration': {'endpoint': f'http://{fake_host}:{PORT}/v1', 'model': 'fake', 'apiKey': 'not-a-real-key'}, 'isDefault': True, 'isMultimodal': False, 'isReasoning': False, 'contextLength': 8192, 'modelFriendlyName': 'fake'}
    c, j, _, _ = req(NODE, 'POST', '/api/v1/configurationManager/aiModelsConfig', {'llm': [model]}, T)
    log(f'point the chat model at the fake endpoint -> {c} {short(j, 100)}')
    c, pj, _, _ = req(NODE, 'POST', '/api/v1/personal-access-tokens', {'name': 'probe', 'expiryDays': 7}, T)
    pt = pj.get('token') if isinstance(pj, dict) else None
    PAT = (pt.get('token') or pt.get('accessToken')) if isinstance(pt, dict) else pt
    log(f'personal access token -> {c}, have it: {bool(PAT)}')
    APP = ''
    # a client-credentials app acts as a service account of the organisation
    c, sj, _, _ = req(NODE, 'POST', '/api/v1/service-accounts', {'slug': 'probe-bot', 'fullName': 'Probe bot'}, T)
    sa = (sj.get('data', sj) if isinstance(sj, dict) else {}) or {}
    sa_id = sa.get('_id') or sa.get('id') or (sa.get('user') or {}).get('_id')
    log(f'service account -> {c}, id: {bool(sa_id)}')
    c, aj, _, _ = req(NODE, 'POST', '/api/v1/oauth-clients', {'name': 'probe-app', 'allowedGrantTypes': ['client_credentials'], 'allowedScopes': ['conversation:chat', 'org:read'], **({'tokenIdentityUserId': sa_id} if sa_id else {})}, T)
    app = aj.get('app', aj) if isinstance(aj, dict) else {}
    cid, csec = app.get('clientId'), app.get('clientSecret') or aj.get('clientSecret')
    if cid and csec:
        c2, tj, _, _ = req(NODE, 'POST', '/api/v1/oauth2/token', {'grant_type': 'client_credentials', 'client_id': cid, 'client_secret': csec, 'scope': 'conversation:chat'})
        APP = tj.get('access_token', '') if isinstance(tj, dict) else ''
        log(f'OAuth app {c}, its client-credentials token -> {c2}, have it: {bool(APP)}')
    else:
        log(f'OAuth app -> {c} {short(aj, 120)} (no token: the app could not be made)')
    before = sweep(T)
    log(f'while the organisation is live (routes work, the fake endpoint is reached by chat): {before}; fake hits so far: {len(hits)}')
    log(f'  personal access token: {sweep(PAT) if PAT else None}; OAuth app token: {sweep(APP) if APP else None}')
    c, j, _, _ = req(NODE, 'DELETE', '/api/v1/org', None, T)
    log(f'delete the organisation -> {c} {short(j, 100)}')
    open(TOKEN_FILE, 'w').write('\n'.join([T, PAT or '', APP]) + '\n')
    missing = [k for k, v in (('session token', T), ('personal access token', PAT), ('OAuth app token', APP)) if not v]
    log(f'RESULT prepare: FAIL (not made: {", ".join(missing)})' if missing else 'RESULT prepared')
else:
    fake_host = sys.argv[3] if len(sys.argv) > 3 else ''
    T, PAT, APP = (open(TOKEN_FILE).read().split('\n') + ['', '', ''])[:3]
    hits.clear()
    ok = True
    for kind, tok in (('session token', T), ('personal access token', PAT), ('OAuth app token', APP)):
        if not tok:
            log(f'{kind}: none was made (prepare did not complete)')
            ok = False
            continue
        out = sweep(tok)
        log(f'old {kind} after the organisation was deleted: {out}')
        ok = ok and all(v == 401 for v in out.values())
    log(f'requests the fake endpoint received: {len(hits)} {hits}')
    ok = ok and not hits
    log(f'RESULT deleted-org token: {"PASS" if ok else "FAIL"}')
save(f'{OUT_DIR}/{label}.txt')
