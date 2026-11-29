-- Publish this gateway's budget spend and return the other gateways'.
--
-- KEYS: one hash per scope: {lw:<namespace>}:b:<window end>:<scope id>.
-- ARGV: lineage (this gateway's field), scope count, then three per scope:
--       write (1/0), ttl_ms, value.
--
-- The value is opaque here ("latest;ts:cum,..." written by the gateway). It
-- is an absolute, monotonic spend, so HSET overwrites and a retried batch can
-- never double count. A write always refreshes the hash's TTL (the window end
-- plus a grace period), so the hash of a finished month expires by itself.
--
-- Returns, per scope, a flat list of field, value pairs of every OTHER
-- gateway (the lineage's own field is skipped).

local lineage = ARGV[1]
local scopes = tonumber(ARGV[2])
local out = {}
local arg = 3

for s = 1, scopes do
  local hash = KEYS[s]
  local write = tonumber(ARGV[arg]); arg = arg + 1
  local ttl = tonumber(ARGV[arg]); arg = arg + 1
  local value = ARGV[arg]; arg = arg + 1

  if write == 1 then
    redis.call('HSET', hash, lineage, value)
    redis.call('PEXPIRE', hash, ttl)
  end

  local others = {}
  local fields = redis.call('HGETALL', hash)
  for i = 1, #fields, 2 do
    if fields[i] ~= lineage then
      others[#others + 1] = fields[i]
      others[#others + 1] = fields[i + 1]
    end
  end
  out[#out + 1] = others
end

return out
