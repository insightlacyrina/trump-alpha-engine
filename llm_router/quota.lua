-- One atomic rolling RPM/TPM reservation and Pacific-day RPD allocation.
local reqs, weights, state, day, cooldown, claims = unpack(KEYS)
local now, cost, rpm, tpm, rpd = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local bucket, bank, request = ARGV[6], tonumber(ARGV[7]), ARGV[8]
local day_ttl, action = tonumber(ARGV[9]), ARGV[10]
local cutoff = now - 60000
local tokens = tonumber(redis.call("HGET", state, "tokens")) or 0
for _, id in ipairs(redis.call("ZRANGEBYSCORE", reqs, "-inf", cutoff)) do
    tokens = tokens - (tonumber(redis.call("HGET", weights, id)) or 0)
    redis.call("HDEL", weights, id)
    redis.call("ZREM", reqs, id)
end
tokens = math.max(0, tokens)
if redis.call("EXISTS", state) == 1 then
    redis.call("HSET", state, "tokens", tokens)
end
local count = redis.call("ZCARD", reqs)
local daily = tonumber(redis.call("HGET", day, "total")) or 0
local spent = tonumber(redis.call("HGET", day, bucket)) or 0
local blocked_until = tonumber(redis.call("GET", cooldown)) or 0
local result = "ok"

if action == "reserve" then
    if blocked_until > now then
        result = "provider_cooldown"
    elseif redis.call("EXISTS", claims) == 1 then
        result = "already_attempted"
    elseif count >= rpm then
        result = "rpm"
    elseif tokens + cost > tpm then
        result = "tpm"
    elseif daily >= rpd then
        result = "rpd"
    elseif spent >= bank then
        result = "reserved_daily_budget"
    else
        count = count + 1
        tokens = tokens + cost
        daily = daily + 1
        spent = spent + 1
        redis.call("ZADD", reqs, now, request)
        redis.call("HSET", weights, request, cost)
        redis.call("HSET", state, "tokens", tokens)
        redis.call("PEXPIRE", reqs, 120000)
        redis.call("PEXPIRE", weights, 120000)
        redis.call("PEXPIRE", state, 120000)
        redis.call("HSET", day, "total", daily, bucket, spent)
        redis.call("EXPIRE", day, day_ttl)
        redis.call("SET", claims, "1", "EX", 604800)
    end
end

return {result, math.max(0, rpm - count), math.max(0, tpm - tokens),
        math.max(0, rpd - daily), math.max(0, bank - spent), blocked_until,
        tonumber(redis.call("HGET", day, "market")) or 0,
        tonumber(redis.call("HGET", day, "after_hours")) or 0,
        tonumber(redis.call("HGET", day, "review")) or 0}
