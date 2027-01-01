
local entry = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 1)
if #entry == 0 then return nil end
redis.call('ZREM', KEYS[1], entry[1])
return entry[1]
