"""P13: a notification socket that was open before the sign-out is told and closed within the re-check time (10 s), and a
new socket with the old token is refused. Needs aiohttp (the pipeshub python-deps image has it). usage: p_socket.py <label> <who>"""
import asyncio, json, sys, time
import aiohttp
from harness import *

label, who = sys.argv[1], sys.argv[2]
st = json.load(open(f'{STATE_DIR}/state-{STACK}.json'))
c, s = login(st['people'][who]['email'])
assert c == 200, c
TOK = s['accessToken']
WS = NODE.replace('http', 'ws', 1) + '/socket.io/?EIO=4&transport=websocket'


async def connect(session, tok):
    ws = await session.ws_connect(WS)
    m = await ws.receive(timeout=10)                    # 0{"sid":..}
    await ws.send_str('40' + json.dumps({'token': 'Bearer ' + tok}))
    while True:
        m = await ws.receive(timeout=10)
        if m.type != aiohttp.WSMsgType.TEXT:
            return ws, 'closed'
        if m.data == '2':
            await ws.send_str('3'); continue
        if m.data.startswith('40'):
            return ws, 'connected'
        if m.data.startswith('44'):
            return ws, 'refused'


async def main():
    async with aiohttp.ClientSession() as session:
        ws, state = await connect(session, TOK)
        log(f'socket before logout: {state}')
        loop = asyncio.get_running_loop()
        t0 = time.time()
        c = (await loop.run_in_executor(None, lambda: req(NODE, 'POST', '/api/v1/userAccount/logout/manual', {}, TOK)))[0]
        log(f'logout -> {c}')
        told = closed = None
        while time.time() - t0 < 25:
            try:
                m = await ws.receive(timeout=1)
            except asyncio.TimeoutError:
                continue
            if m.type == aiohttp.WSMsgType.TEXT:
                if m.data == '2':
                    await ws.send_str('3'); continue
                if 'force_logout' in m.data and told is None:
                    told = time.time() - t0
            elif m.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                closed = time.time() - t0; break
        log(f'force_logout after {told if told is None else round(told, 2)} s; connection closed after {closed if closed is None else round(closed, 2)} s')
        # A refused session is let in only to be told and closed: it must get force_logout at once and be closed.
        ws2, state2 = await connect(session, TOK)
        told2 = closed2 = None
        t1 = time.time()
        while state2 == 'connected' and time.time() - t1 < 8:
            try:
                m = await ws2.receive(timeout=1)
            except asyncio.TimeoutError:
                continue
            if m.type == aiohttp.WSMsgType.TEXT and 'force_logout' in m.data and told2 is None:
                told2 = time.time() - t1
            elif m.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                closed2 = time.time() - t1; break
        log(f'new socket with the signed-out token: {state2}; force_logout after {told2} s; closed after {closed2} s')
        ok = (told is not None and told <= 12 and closed is not None and closed <= 12 and state == 'connected'
              and (state2 != 'connected' or (told2 is not None and closed2 is not None)))
        log(f'RESULT socket: {"PASS" if ok else "FAIL"}')
        save(f'{OUT_DIR}/{label}.txt')

asyncio.run(main())
