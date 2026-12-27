#!/bin/sh
set -eu
umask 077

# Materialize the REST secret only in the container's tmpfs, never in argv.
secret=$(cat /run/secrets/turn_secret)
case "$secret" in
    *[!0-9a-fA-F]*) echo "Expected a hex TURN secret" >&2; exit 1 ;;
esac
test "${#secret}" -ge 32 || exit 1
case "$1" in
    test)
        ip=$(hostname -i | awk '{print $1}')
        realm=turn.test
        ;;
    production)
        ip=$TURN_IP
        realm=$TURN_REALM
        test -r /etc/simplechat/privkey.pem
        test -r /etc/simplechat/fullchain.pem
        ;;
    *) exit 1 ;;
esac
case "$ip" in ''|*[!0-9.]*) exit 1 ;; esac
case "$realm" in ''|*[!a-zA-Z0-9.-]*) exit 1 ;; esac
max_bps=${TURN_MAX_BPS:-131072}
case "$max_bps" in ''|*[!0-9]*) echo "Expected a positive TURN_MAX_BPS" >&2; exit 1 ;; esac
test "$max_bps" -gt 0 || exit 1

cat > /tmp/turnserver.conf <<EOF
realm=$realm
listening-ip=$ip
relay-ip=$ip
listening-port=3478
use-auth-secret
static-auth-secret=$secret
fingerprint
min-port=49160
max-port=49259
user-quota=8
total-quota=90
max-bps=$max_bps
no-tcp-relay
no-multicast-peers
no-rfc5780
no-software-attribute
pidfile=/tmp/turnserver.pid
log-file=stdout
log-min-level=warning
EOF

if [ "$1" = test ]; then
    # Allow only another allocation on this container. In relay-only mode
    # both clients send their media via the loopback-published listener.
    cat >> /tmp/turnserver.conf <<EOF
no-tls
denied-peer-ip=0.0.0.0-255.255.255.255
allowed-peer-ip=$ip
EOF
else
    cat >> /tmp/turnserver.conf <<EOF
tls-listening-port=5349
cert=/etc/simplechat/fullchain.pem
pkey=/etc/simplechat/privkey.pem
denied-peer-ip=0.0.0.0-0.255.255.255
denied-peer-ip=10.0.0.0-10.255.255.255
denied-peer-ip=100.64.0.0-100.127.255.255
denied-peer-ip=127.0.0.0-127.255.255.255
denied-peer-ip=169.254.0.0-169.254.255.255
denied-peer-ip=172.16.0.0-172.31.255.255
denied-peer-ip=192.168.0.0-192.168.255.255
denied-peer-ip=198.18.0.0-198.19.255.255
denied-peer-ip=224.0.0.0-255.255.255.255
EOF
fi

exec turnserver -c /tmp/turnserver.conf
