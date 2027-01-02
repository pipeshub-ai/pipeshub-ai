"""Lua for the shared window of indexing model calls (see ``llm_window``). Each script touches the two keys of one provider
key only (one hash tag), and reads the clock from Redis ``TIME`` unless a test passes one.

The state hash: ``limit`` calls at once; ``ceil`` / ``ceil_until`` the level a refusal taught; ``hold_until`` no growth before;
``cut_at`` / ``grew_at`` the last changes; ``full_at`` when a call last found no room; ``block_until`` no call before;
``next_at`` the earliest next start, ``next_by`` the call that reserved it, ``gap`` the spacing it took and ``base`` the part of
that not due to the stated request rate; ``lgap`` the learned spacing (ms); ``rreq`` / ``rtok`` the stated request and token
rates we may use (per ms) and ``rreq_at`` / ``rtok_at`` when each was last stated; ``lat`` / ``tok`` the average duration (ms)
and size of a call; ``base_first`` / ``base_later`` the usual duration at the starting size or below, per lane, and ``rn`` / ``rs``
/ ``slow`` the answers of this round, the sum of their durations relative to it and the slow rounds in a row; ``first_at`` when
a first-lane call last had to wait and ``later_at`` the last start of a later-lane one.

The last argument is ``chat`` while people use the same provider key.
"""

_PRELUDE = """
local STATE_TTL = 86400
-- A rate nobody has stated for this long is no longer believed.
local RATE_TTL = 3600000
local function now_ms(arg)
  if arg ~= nil and arg ~= '' then return tonumber(arg) end
  local t = redis.call('TIME')
  return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
local st, leases = KEYS[1], KEYS[2]
local s = {}
local flat = redis.call('HGETALL', st)
for i = 1, #flat, 2 do s[flat[i]] = tonumber(flat[i + 1]) end
local now = now_ms(ARGV[1])
local start, cap = tonumber(ARGV[2]), tonumber(ARGV[3])
local chatting = ARGV[#ARGV] == 'chat'
for _, name in ipairs({'rreq', 'rtok'}) do
  if s[name] and (s[name .. '_at'] or 0) < now - RATE_TTL then
    s[name] = nil
    redis.call('HDEL', st, name)
  end
end
-- What the stated rates need at the average call duration, with a little room for jitter.
local function needed()
  local rate = s.rreq
  if s.rtok and (s.tok or 0) > 0 then
    local by_tokens = s.rtok / s.tok
    if rate == nil or by_tokens < rate then rate = by_tokens end
  end
  if rate == nil or s.lat == nil then return cap end
  return math.max(1, math.ceil(rate * s.lat * 1.2))
end
-- Stated rates leave chat its share. Without them the starting size is all that is known to leave it room.
local function ceiling_now()
  if chatting and not s.rreq and not s.rtok then return math.min(cap, start) end
  return cap
end
local function effective()
  return math.max(1, math.min(s.limit or start, ceiling_now(), needed()))
end
"""

# ARGV: now, start, cap, token, lease_ms, tokens, force, later (1: work that others go before), chat
# -> {granted, wait_ms, limit, in flight}
ACQUIRE = _PRELUDE + """
local token, lease = ARGV[4], tonumber(ARGV[5])
local tokens, force, later = tonumber(ARGV[6]), ARGV[7] == '1', ARGV[8] == '1'
redis.call('ZREMRANGEBYSCORE', leases, '-inf', now)
local inflight = redis.call('ZCARD', leases)
local limit = effective()
if not s.grew_at then redis.call('HSET', st, 'limit', math.min(start, cap), 'grew_at', now) end
redis.call('EXPIRE', st, STATE_TTL)
-- A full window, or a call that must wait for its turn, shows there may be more work than the window lets through. The call that
-- takes the last place counts: stage consumers admit only as many jobs as the window, so none of theirs would find it full.
-- At one place that would be any lone caller, so there a second call has to ask.
if inflight + ((force or limit > 1) and 1 or 0) >= limit or (not force and (s.next_at or 0) > now) then redis.call('HSET', st, 'full_at', now) end
if not force then
  local wait = 0
  if (s.block_until or 0) > now then wait = math.ceil(s.block_until - now)
  elseif (s.next_at or 0) > now then wait = math.ceil(s.next_at - now)
  elseif inflight >= limit then wait = 250
  -- A first-lane call asked in the last moments and is still waiting: it goes first, but not for ever.
  elseif later and (s.first_at or 0) > now - 3000 and (s.later_at or 0) > now - 10000 then wait = 250 end
  if wait > 0 then
    if not later then redis.call('HSET', st, 'first_at', now) end
    return {0, wait, limit, inflight}
  end
end
redis.call('HSET', st, later and 'later_at' or 'first_at', later and now or 0)
local base = s.lgap or 0
if tokens <= 0 then tokens = s.tok or 0 end
-- A call of up to a whole minute's stated tokens needs two minutes at half the rate. A larger one is an estimate gone wrong or
-- a call the provider refuses anyway, and must not hold the key for hours.
if s.rtok then base = math.max(base, math.min(tokens / s.rtok, 120000)) end
local gap = base
if s.rreq then gap = math.max(gap, math.min(1 / s.rreq, RATE_TTL)) end
if gap > 0 then redis.call('HSET', st, 'next_at', now + gap, 'next_by', token) end
redis.call('HSET', st, 'gap', gap, 'base', base)
redis.call('ZADD', leases, now + lease, token)
redis.call('PEXPIRE', leases, lease)
return {1, 0, limit, inflight + 1}
"""

# ARGV: now, start, cap, token, lease_ms, verdict (ok | throttle | none | unsent), retry_after_ms (-1 not sent), latency_ms, tokens,
#       requests/min we may use (0 not stated), tokens/min we may use, share left (-1 not stated), its reset_ms (-1),
#       grow_ms, grow_stated_ms, hold_ms, ceiling_ms, low_share, empty_share, later, slower, round_calls,
#       behind (0 | 1 do not grow | 2 shrink), chat
# -> {limit, what changed ('' | cut | slow | behind | grow), rates stated (0 | 1), in flight}
SETTLE = _PRELUDE + """
local token, lease, verdict = ARGV[4], tonumber(ARGV[5]), ARGV[6]
local retry_after, latency, tokens = tonumber(ARGV[7]), tonumber(ARGV[8]), tonumber(ARGV[9])
local rpm, tpm, left, reset = tonumber(ARGV[10]), tonumber(ARGV[11]), tonumber(ARGV[12]), tonumber(ARGV[13])
local grow, grow_stated, hold, ceiling = tonumber(ARGV[14]), tonumber(ARGV[15]), tonumber(ARGV[16]), tonumber(ARGV[17])
local low, empty = tonumber(ARGV[18]), tonumber(ARGV[19])
local lane = ARGV[20] == '1' and 'base_later' or 'base_first'
local slower, round, behind = tonumber(ARGV[21]), tonumber(ARGV[22]), tonumber(ARGV[23]) or 0
local expiry = redis.call('ZSCORE', leases, token)
local started = expiry and (tonumber(expiry) - lease) or (now - latency)
redis.call('ZREM', leases, token)
local inflight = redis.call('ZCARD', leases)
if verdict == 'unsent' and expiry and (s.next_at or 0) > now and redis.call('HGET', st, 'next_by') == token then
  -- Nothing went out, so the next call need not keep its distance from this one (unless another has started since).
  redis.call('HSET', st, 'next_at', math.max(now, s.next_at - (s.gap or 0)))
end
if verdict == 'none' or verdict == 'unsent' then return {effective(), '', s.rreq and 1 or 0, inflight} end

if rpm > 0 then
  s.rreq, s.rreq_at = rpm / 60000, now
  -- A higher rate than the one the next start was spaced by brings that start forward.
  local gap = math.max(s.base or s.gap or 0, math.min(1 / s.rreq, RATE_TTL))
  if (s.next_at or 0) > now and gap < (s.gap or 0) then
    redis.call('HSET', st, 'next_at', math.max(now, s.next_at - s.gap + gap), 'gap', gap)
  end
end
if tpm > 0 then s.rtok, s.rtok_at = tpm / 60000, now end
if verdict == 'ok' then
  -- A caller that falls behind times its own delay, and a longer call would let stated rates run more of them at once.
  if behind == 0 or latency < (s.lat or math.huge) then s.lat = s.lat and (s.lat * 0.8 + latency * 0.2) or latency end
  if tokens > 0 then s.tok = s.tok and (s.tok * 0.8 + tokens * 0.2) or tokens end
end
local stated = s.rreq ~= nil or s.rtok ~= nil
local limit, changed = math.min(s.limit or start, cap), ''
s.grew_at = s.grew_at or now
local throttled = verdict == 'throttle'
-- A server that queues never refuses: past what it serves at once, every answer only takes longer, chat's too. A hosted provider
-- that states its rates says when to stop, so this is for the others. A caller that falls behind times its own delay.
if verdict == 'ok' and not stated and not chatting and behind == 0 then
  if limit <= start then
    -- Calls sent before a cut still carry the load it ended.
    if started > (s.cut_at or -1) then s[lane] = s[lane] and (s[lane] * 0.9 + latency * 0.1) or latency end
  elseif (s[lane] or 0) > 0 then
    s.rn, s.rs = (s.rn or 0) + 1, (s.rs or 0) + latency / s[lane]
    if s.rn >= math.max(round, limit) then
      s.slow = s.rs / s.rn > slower and (s.slow or 0) + 1 or 0
      s.rn, s.rs = 0, 0
    end
  end
end
local scarce = left >= 0 and left < low

if throttled or scarce then
  -- Calls already in flight at the last cut tell nothing new: one burst of refusals is one cut.
  if started > (s.cut_at or -1) then
    if throttled then
      local level = math.min(effective(), inflight + 1)
      s.ceil, s.ceil_until = math.max(1, level - 1), now + ceiling
      if limit <= 1 then s.lgap = math.min(60000, math.max(2000, (s.lgap or 0) * 2)) end
    end
    limit = math.max(1, math.floor(math.min(limit, effective()) / 2))
    s.cut_at, s.grew_at, s.hold_until = now, now, now + hold
    s.rn, s.rs, s.slow = 0, 0, 0
    changed = 'cut'
  end
  local wait = 0
  if throttled then wait = retry_after >= 0 and retry_after or 2000 end
  if scarce and left < empty then wait = math.max(wait, reset >= 0 and reset or 5000) end
  if wait > 0 then s.block_until = math.max(s.block_until or 0, now + math.min(wait, 60000)) end
elseif (s.slow or 0) >= 2 then
  -- One round can be slow by chance; two are the server.
  s.ceil, s.ceil_until = math.max(1, limit - 1), now + ceiling
  limit = math.min(limit, start)
  s.cut_at, s.grew_at, s.hold_until, s.slow = now, now, now + hold, 0
  changed = 'slow'
elseif behind > 0 then
  -- Held a little longer than a step, so another process that keeps up does not grow what this one gives up.
  s.hold_until = math.max(s.hold_until or 0, now + 2 * grow)
  -- Stated rates may allow fewer calls than the stored limit: what really runs is what has to shrink.
  local running = math.min(limit, needed())
  if behind > 1 and running > start and now - s.grew_at >= grow then
    limit = running - 1
    s.grew_at, changed = now, 'behind'
    -- A round begun at the larger size says nothing of this one, and at the start none is judged to clear a slow one.
    s.rn, s.rs, s.slow = 0, 0, 0
  end
else
  local every = stated and grow_stated or grow
  if (s.slow or 0) == 0 and now >= (s.hold_until or 0) and now - s.grew_at >= every and (s.full_at or -1) >= now - every then
    if (s.lgap or 0) > 0 then
      s.lgap = s.lgap / 2
      if s.lgap < 1000 then s.lgap = 0 end
      s.grew_at, changed = now, 'grow'
    else
      local top = math.min(ceiling_now(), needed())
      if (s.ceil_until or 0) > now then top = math.min(top, s.ceil) end
      if limit < top then
        limit = limit + 1
        s.grew_at, changed = now, 'grow'
      end
    end
  end
end
s.limit = limit
for _, name in ipairs({'limit', 'ceil', 'ceil_until', 'hold_until', 'cut_at', 'grew_at', 'block_until', 'lgap', 'rreq', 'rtok', 'rreq_at', 'rtok_at', 'lat', 'tok',
  'base_first', 'base_later', 'rn', 'rs', 'slow'}) do
  if s[name] ~= nil then redis.call('HSET', st, name, string.format('%.17g', s[name])) end
end
redis.call('EXPIRE', st, STATE_TTL)
return {effective(), changed, stated and 1 or 0, inflight}
"""

# ARGV: now, start, cap, token, lease_ms. A call that waited after its grant starts its lease again. -> {1 still held | 0 lost}
RENEW = _PRELUDE + """
redis.call('ZADD', leases, 'XX', now + tonumber(ARGV[5]), ARGV[4])
redis.call('PEXPIRE', leases, tonumber(ARGV[5]))
return {redis.call('ZSCORE', leases, ARGV[4]) and 1 or 0}
"""
