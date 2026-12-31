"""The Redis script of the shared rate bucket: a line-for-line port of ``rate_bucket_ops.step``.

``KEYS[1]`` is the state hash and ``KEYS[2]`` the member sorted set; both carry one hash tag, so a cluster serves them from
one slot. ``ARGV`` is the arguments of ``rate_bucket_ops.ARG_NAMES``, in order; the last two, ``seq`` and
``share``, may be left out (they then read -1 and 0).

Time is the store's: the production text reads Redis ``TIME`` and has no clock argument. The text has exactly one place
that makes ``now`` (the ``__NOW__`` marker); ``tests/support/rate_bucket_clock.py`` renders a variant that reads it from
``ARGV[19]`` so simulated clocks and the Python reference can be compared op by op.
"""

from __future__ import annotations

from typing import Final

NOW_MARKER: Final = "__NOW__"
_PRODUCTION_NOW: Final = "local t = redis.call('TIME'); local now = tonumber(t[1]) * 1000000 + tonumber(t[2])"

_TEMPLATE: Final = r"""
local s, mkey = KEYS[1], KEYS[2]
local HUGE = math.huge
local US = 1000000
local MIN = 60 * US

local function finite(x) return x ~= nil and x == x and x ~= HUGE and x ~= -HUGE end
local function strict(v)
  if type(v) ~= 'string' then return nil end
  local m = v:match('^([^eE]*)[eE][+-]?%d+$')
  if m == nil then m = v end
  if not (m:match('^[+-]?%d+%.?%d*$') or m:match('^[+-]?%.%d+$')) then return nil end
  return tonumber(v)
end
local function num(v)
  if v == nil then return nil end
  local x = strict(v)
  if x == nil or x ~= x or x == HUGE or x == -HUGE or x < 0 then return nil end
  return x
end
local function arg(i, lo, hi)
  local x = strict(ARGV[i])
  if x == nil or x ~= x or x < lo or x > hi then return nil end
  return x
end

local op = ARGV[1]
local is_op = (op == 'ADMIT' or op == 'SETTLE' or op == 'THROTTLE' or op == 'DEBIT' or op == 'MEMBERS' or op == 'LEAVE')
if not is_op then return {5} end
local dlo = 0
if op == 'SETTLE' then dlo = -1e12 end
local rpm, tpm = arg(2, 0, 1e9), arg(3, 0, 1e9)
local tgt = arg(4, 1, 1e6)
local B, H = arg(5, 0, 3600 * US), arg(6, 0, 3600 * US)
local cost_r, cost_t = arg(7, dlo, 1e12), arg(8, dlo, 1e12)
local hint = arg(11, 0, 3600 * US)
local epoch = arg(12, -1, 1e15)
local ok = arg(13, 0, 1)
local rand = arg(14, 0, 0.999999999)
local mm = arg(15, 0, 1e6)
local single = arg(16, 0, 1)
local seq = -1
if ARGV[17] ~= nil then seq = arg(17, -1, 9e15) end
local cls = 0
if ARGV[18] ~= nil then cls = arg(18, 0, 1e6) end
if (ok ~= nil and ok ~= 0 and ok ~= 1) or (single ~= nil and single ~= 0 and single ~= 1) then return {5} end
if rpm == nil or tpm == nil or tgt == nil or B == nil or H == nil or cost_r == nil or cost_t == nil
   or hint == nil or epoch == nil or ok == nil or rand == nil or mm == nil or single == nil or seq == nil or cls == nil then
  return {5}
end
if (rpm ~= 0 and rpm < 1) or (tpm ~= 0 and tpm < 1) then return {5} end
local kind, member = ARGV[9], ARGV[10]
if kind ~= 'index' and kind ~= 'query' and kind ~= 'classify' then return {5} end
if #member > 256 then return {5} end
if (op == 'ADMIT' or op == 'LEAVE') and #member == 0 then return {5} end

__NOW__

local function tnum(v)
  local x = num(v)
  if x == nil then return nil end
  return math.min(x, now)
end

local raw = redis.call('HGETALL', s)
local st = {}
for i = 1, #raw, 2 do st[raw[i]] = raw[i + 1] end

local DIMS = {'r', 't'}
local target = tgt / US
local tat, lo, hi, lo_at, hi_at, lo_set, lo_m, hi_m, limit, unit, q = {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}
local u, v = {r = 0, t = 0}, {r = 0, t = 0}
for _, d in ipairs(DIMS) do
  tat[d] = math.min(num(st['t' .. d]) or 0, now + MIN + B + H)
  local sent = rpm
  if d == 't' then sent = tpm end
  if sent == 0 then sent = HUGE end
  local stored_lo, stored_hi = num(st['lo_' .. d]), num(st['hi_' .. d])
  local cur_lo, cur_hi = HUGE, HUGE
  if stored_lo ~= nil and stored_lo ~= 0 then cur_lo = stored_lo end
  if stored_hi ~= nil and stored_hi ~= 0 then cur_hi = stored_hi end
  local at_lo, at_hi = tnum(st['lo_' .. d .. '_at']), tnum(st['hi_' .. d .. '_at'])
  lo_m[d], hi_m[d] = st['lo_' .. d .. '_m'], st['hi_' .. d .. '_m']
  lo_set[d] = tnum(st['lo_' .. d .. '_set'])
  local new_lo, new_lo_at = cur_lo, at_lo
  if at_lo == nil or at_lo < now - MIN or sent <= cur_lo then new_lo, new_lo_at = sent, now end
  if stored_lo == nil or new_lo ~= cur_lo then lo_set[d] = now; lo_m[d] = member end
  local new_hi, new_hi_at = cur_hi, at_hi
  if at_hi == nil or at_hi < now - MIN or sent >= cur_hi then new_hi, new_hi_at = sent, now end
  if stored_hi == nil or new_hi ~= cur_hi then hi_m[d] = member end
  lo[d], hi[d] = new_lo, new_hi
  lo_at[d] = new_lo_at or now
  hi_at[d] = new_hi_at or now
  limit[d] = new_lo
  if new_lo ~= HUGE then unit[d] = MIN / (new_lo * target) end
  q[d] = num(st[d == 'r' and 'qr' or 'qk']) or 0
  if new_lo ~= HUGE then
    q[d] = math.min(q[d], 10 * new_lo / 60)
    u[d] = math.min(num(st[d == 'r' and 'ur' or 'uk']) or 0, 10 * new_lo / 60)
    v[d] = math.min(num(st[d == 'r' and 'vr' or 'vk']) or 0, 10 * new_lo / 60)
  end
end
local pz = math.min(num(st['pz']) or 0, now + MIN)
local pn = math.min(num(st['pn']) or 0, 16)
local pe = num(st['pe']) or 0
local mismatch = (lo.r ~= hi.r) or (lo.t ~= hi.t)
local mm_prev = tnum(st['mm_since'])
local mm_since = nil
if mismatch then mm_since = mm_prev or now end
local qa = num(st['qa']) or now
local tf_n = num(st['tf_n']) or 0
local tf_at = tnum(st['tf_at']) or 0
local an = num(st['an'])
if an == nil then an = math.floor(now) end
local ql, iw, cg, ig = tnum(st['ql']) or 0, tnum(st['iw']) or 0, tnum(st['cg']) or 0, tnum(st['ig']) or 0
local n0, n1, nw = num(st['n0']) or 0, num(st['n1']) or 0, tnum(st['nw']) or now
if nw == 0 then nw = now end
if now - nw >= 2 * MIN then n0, n1, nw = 0, 0, now elseif now - nw >= MIN then n0, n1, nw = 0, n0, nw + MIN end
local ll, la = num(st['ll']) or 0, tnum(st['la']) or 0
if limit.r ~= HUGE or limit.t ~= HUGE or now - la > 900 * US then ll, la = 0, 0 end
local ua = tnum(st['ua'])

local function limited()
  local out = {}
  for _, d in ipairs(DIMS) do if limit[d] ~= HUGE then out[#out + 1] = d end end
  return out
end
local function trailer(rep)
  local who_lo, who_hi = '', ''
  for _, d in ipairs(DIMS) do
    if lo[d] ~= hi[d] then who_lo, who_hi = lo_m[d] or '', hi_m[d] or ''; break end
  end
  local age = 0
  if mm_since ~= nil then age = math.floor(now - mm_since) end
  rep[#rep + 1] = mismatch and 1 or 0
  rep[#rep + 1] = age
  rep[#rep + 1] = who_lo
  rep[#rep + 1] = who_hi
  return rep
end
local function head()
  return {0, math.floor(math.max(0, pz - now)), math.floor(pe)}
end

local cost = {r = cost_r, t = cost_t}
local reply

local function faded(x, at)
  if at == nil then return x end
  return x * math.exp(-(math.max(0, now - at) / US) / 10)
end
local function use(who)
  for _, d in ipairs(limited()) do
    u[d], v[d] = faded(u[d], ua), faded(v[d], ua)
    if who == 'index' then u[d] = math.max(0, u[d] + cost[d] / 10) else v[d] = math.max(0, v[d] + cost[d] / 10) end
  end
  ua = now
end
local function query_active() return ql > 0 and now - ql < 60 * US end
local function last_minute() return n0 + n1 * (1 - (now - nw) / MIN) end
local function yields()
  local wait = 0
  if kind == 'classify' then
    if pz > 0 then wait = math.max(wait, pz + 10 * US - now) end
    if iw > 0 then wait = math.max(wait, iw + 6 * US - now) end
  end
  if ll > 0 then
    local part = tgt
    if kind == 'classify' and query_active() then part = cls end
    if last_minute() + cost.r > ll * (1 + 0.03 * (now - la) / MIN) * part / US then wait = 2 * US end
  end
  if query_active() then
    for _, d in ipairs(limited()) do
      local cap = cls / US * limit[d] / 60
      local used = faded(u[d], ua)
      if kind == 'classify' then used = used + faded(v[d], ua) + faded(q[d], qa) end
      local step_up, floor = cost[d] / 10, cap
      if step_up > 0 then floor = step_up / (math.exp(math.min(50, step_up / cap)) - 1) end
      if used > floor then wait = math.max(wait, 10 * US * math.log(used / floor)) end
    end
  end
  return math.min(math.max(0, wait), 2 * US)
end
local function trickle_due()
  if kind == 'index' then return ll > 0 and now - ig >= 2 * US end
  local every = 10 * US
  for _, d in ipairs(limited()) do every = math.max(every, cost[d] * unit[d] / 0.05) end
  return now - cg >= every
end

local function admit()
  if pz > now then return trailer({3, math.floor(pz - now), math.floor(pe)}) end
  for _, d in ipairs(limited()) do
    if cost[d] * unit[d] > MIN then
      if mismatch and mm_since ~= nil and now - mm_since < 120 * US then
        return trailer({2, 5 * US})
      end
      local terminal = (single == 1) and (not mismatch) and lo_set[d] ~= nil and (now - lo_set[d] >= 120 * US)
      local capped = false
      if terminal then
        if tf_at < now - MIN then tf_n, tf_at = 0, now end
        if tf_n >= 20 then terminal, capped = false, true else tf_n = tf_n + 1 end
      end
      local dim = 2
      if d == 'r' then dim = 1 end
      return trailer({4, dim, math.floor(lo[d]), terminal and 1 or 0, capped and 1 or 0})
    end
  end
  local wait, trickle = 0, false
  if cls > 0 then wait, trickle = yields(), trickle_due() end
  if wait > 0 and not trickle then return trailer({1, math.floor(wait)}) end
  local lim = limited()
  local start = now
  local charge = {}
  for _, d in ipairs(lim) do
    charge[d] = cost[d] * unit[d]
    start = math.max(start, tat[d] + charge[d] - math.max(B, charge[d]))
  end
  local top = now
  if #lim > 0 then
    top = tat[lim[1]]
    for _, d in ipairs(lim) do if tat[d] > top then top = tat[d] end end
  end
  local backlog = top - now
  if backlog > B + H and not trickle then return trailer({1, math.floor(backlog - (B + H))}) end
  for _, d in ipairs(lim) do tat[d] = math.max(tat[d], start) + charge[d] end
  if cls > 0 then
    use(kind)
    n0 = n0 + cost.r
    if kind == 'classify' then cg = now else ig = now end
  end
  an = an + 1
  local rep = trailer({0, math.floor(start - now), math.floor(pe)})
  rep[#rep + 1] = math.floor(an)
  return rep
end

local function debit()
  local lim = limited()
  n0 = n0 + cost.r
  local f = {r = 1.0, t = 1.0}
  if kind == 'query' then
    ql = now
    local dt = math.max(0, now - qa)
    for _, d in ipairs(lim) do
      q[d] = q[d] * math.exp(-(dt / US) / 10) + cost[d] / 10
    end
    qa = now
    local m = mm / US
    for _, d in ipairs(lim) do
      local share = q[d] * unit[d] / US
      f[d] = math.min(1.0, (1 - m) / math.max(1e-9, share))
    end
  end
  for _, d in ipairs(lim) do
    tat[d] = math.min(math.max(tat[d], now) + f[d] * cost[d] * unit[d], now + MIN)
  end
end

if op == 'ADMIT' then
  redis.call('ZADD', mkey, now, member)
  reply = admit()
  if cls > 0 then
    if reply[1] == 0 or reply[1] == 1 or reply[1] == 3 then
      if reply[1] ~= 0 then reply[#reply + 1] = -1 end
      reply[#reply + 1] = query_active() and 1 or 0
    end
    if reply[1] == 1 and kind == 'index' then iw = now end
  end
elseif op == 'SETTLE' then
  for _, d in ipairs(limited()) do
    local u = unit[d]
    if cost[d] < 0 then
      local own = rpm
      if d == 't' then own = tpm end
      if own == 0 then u = 0 else u = math.min(u, MIN / (own * target)) end
    end
    if not (cost[d] < 0 and seq >= 0 and seq ~= an) then tat[d] = math.max(now, tat[d] + cost[d] * u) end
  end
  if cls > 0 and kind ~= 'query' then use(kind) end
  if ok == 1 and epoch == pe then pn = 0 end
  reply = trailer(head())
elseif op == 'THROTTLE' then
  if #limited() == 0 and now - la > 10 * US then ll, la = math.floor(math.max(30, last_minute())), now end
  if epoch == pe or (epoch == -1 and pz <= now) then
    if pz + 120 * US < now then pn = 0 end
    pn = math.min(pn + 1, 16)
    pe = pe + 1
    local base = (1 + rand) * US
    if hint > 0 then base = hint end
    pz = math.max(pz, now + math.min(MIN, base * 2 ^ (pn - 1)))
  elseif hint > 0 then
    pz = math.max(pz, now + math.min(hint, MIN))
  end
  if kind == 'query' then pz = math.max(pz, now + 10 * US) end
  if pz > now then
    for _, d in ipairs(limited()) do tat[d] = math.max(tat[d], pz + B) end
  end
  reply = trailer(head())
elseif op == 'DEBIT' then
  debit()
  reply = trailer(head())
elseif op == 'MEMBERS' then
  redis.call('ZREMRANGEBYSCORE', mkey, '-inf', '(' .. string.format('%.0f', now - 600 * US))
  local live = redis.call('ZCOUNT', mkey, string.format('%.0f', now - 12 * US), '+inf')
  local seen = redis.call('ZCARD', mkey)
  reply = trailer({0, live, seen})
else
  redis.call('ZREM', mkey, member)
  reply = trailer(head())
end

local sets, dels = {}, {}
local function put(name, x, f)
  if x == nil then dels[#dels + 1] = name else sets[#sets + 1] = name; sets[#sets + 1] = string.format(f or '%.0f', x) end
end
local function puts(name, x)
  if x == nil then dels[#dels + 1] = name else sets[#sets + 1] = name; sets[#sets + 1] = x end
end
for _, d in ipairs(DIMS) do
  local lim = limit[d] ~= HUGE
  put('t' .. d, lim and tat[d] or nil)
  put('lo_' .. d, lo[d] == HUGE and 0 or lo[d])
  put('hi_' .. d, hi[d] == HUGE and 0 or hi[d])
  put('lo_' .. d .. '_at', lo_at[d])
  put('hi_' .. d .. '_at', hi_at[d])
  put('lo_' .. d .. '_set', lo_set[d])
  puts('lo_' .. d .. '_m', lo_m[d])
  puts('hi_' .. d .. '_m', hi_m[d])
  local k = d == 'r' and 'r' or 'k'
  put('q' .. k, lim and q[d] or nil, '%.17g')
  put('u' .. k, lim and ua ~= nil and u[d] or nil, '%.17g')
  put('v' .. k, lim and ua ~= nil and v[d] or nil, '%.17g')
end
put('pz', pz); put('pn', pn); put('pe', pe); put('qa', qa)
put('mm_since', mm_since); put('tf_n', tf_n); put('tf_at', tf_at); put('an', an)
put('ql', ql > 0 and ql or nil); put('iw', iw > 0 and iw or nil); put('cg', cg > 0 and cg or nil); put('ig', ig > 0 and ig or nil)
put('ll', ll > 0 and ll or nil); put('la', la > 0 and la or nil)
local counts = n0 + n1 > 0 and #limited() == 0
put('n0', counts and n0 or nil); put('n1', counts and n1 or nil); put('nw', counts and nw or nil)
put('ua', ua)
if #sets > 0 then redis.call('HSET', s, unpack(sets)) end
if #dels > 0 then redis.call('HDEL', s, unpack(dels)) end
redis.call('PEXPIRE', s, 900000)
redis.call('PEXPIRE', mkey, 900000)
return reply
"""


def render(now_expr: str) -> str:
    """The script with ``now_expr`` (a Lua statement defining ``local now``) in place of the marker."""
    if _TEMPLATE.count(NOW_MARKER) != 1:
        raise AssertionError("the rate bucket template must define now in exactly one place")
    return _TEMPLATE.replace(NOW_MARKER, now_expr)


RATE_BUCKET_LUA: Final = render(_PRODUCTION_NOW)
