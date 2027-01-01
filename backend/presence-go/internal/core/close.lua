
redis.call('SET', KEYS[2], '1', 'EX', ARGV[1])
return redis.call('GET', KEYS[1])
