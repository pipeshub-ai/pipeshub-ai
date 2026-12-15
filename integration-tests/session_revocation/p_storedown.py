"""P5: Python with a cached 'session live' answer and the key-value store unreadable must answer 503, not 200.
Pauses this stack's own Redis container for a few seconds. usage: p_storedown.py <label> <who>"""
import json, subprocess, sys, time
from harness import *

label, who = sys.argv[1:3]
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
c, s = login(st['people'][who]['email']); T = s['accessToken']
log(f'before (cached now): {pyall(T, strict=False)} published {py(T)}')
rd = f'{PROJECT}-redis-1'
subprocess.run(['docker', 'pause', rd], check=True)
try:
    t0 = time.time()
    r = req(PY, 'GET', '/api/v1/health', tok=T, timeout=60)
    log(f'redis paused: published 8000 -> {r[0]} in {r[3]:.0f} ms, retry-after={r[2].get("retry-after") or r[2].get("Retry-After")} body={short(r[1])}')
    log(f'redis paused: in-container (query, connectors, indexing) -> {pyall(T, strict=False)}')
finally:
    subprocess.run(['docker', 'unpause', rd], check=True)
time.sleep(2)
log(f'after unpause: {pyall(T, strict=False)}')
save(f'{OUT_DIR}/{label}.txt')
