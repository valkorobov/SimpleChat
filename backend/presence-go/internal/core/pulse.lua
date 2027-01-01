
local index, sockets, owner, closed = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local op, uid, sid = ARGV[1], ARGV[2], ARGV[3]
local now, cutoff, ttl = ARGV[4], ARGV[5], ARGV[6]
if op ~= 'disconnect' then
    if redis.call('EXISTS', closed) == 1 then return 0 end
    local prior = redis.call('GET', owner)
    if prior and prior ~= uid then return 0 end
    if tonumber(now) + tonumber(ttl) <= tonumber(redis.call('TIME')[1]) then return 0 end
end
redis.call('ZREMRANGEBYSCORE', sockets, '-inf', cutoff)
local first = redis.call('ZCARD', sockets) == 0
if op == 'disconnect' then
    if redis.call('ZREM', sockets, sid) == 0 then return 0 end
    redis.call('DEL', owner)
else
    local previous = redis.call('ZSCORE', sockets, sid)
    if op == 'renew' and not previous then return 0 end
    if previous and tonumber(previous) >= tonumber(now) then return 1 end
    redis.call('ZADD', sockets, now, sid)
    redis.call('EXPIRE', sockets, ttl)
    redis.call('SET', owner, uid, 'EX', ttl)
end
local newest = redis.call('ZREVRANGE', sockets, 0, 0, 'WITHSCORES')
if #newest == 0 then
    redis.call('ZREM', index, uid)
    return 2
end
redis.call('ZADD', index, newest[2], uid)
if first then return 2 end
return 1
