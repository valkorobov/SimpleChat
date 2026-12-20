#!/bin/sh
# Run inside a disposable container only. Existing data or repositories are refused.
set -eu
umask 077
test "$(id -un)" = postgres
test "$(pg_config --version | cut -d' ' -f2 | cut -d. -f1)" = 18
test "$PGDATA" = /var/lib/postgresql/18/docker
test ! -e "$PGDATA/PG_VERSION"
test ! -e /var/lib/pgbackrest/backup
test ! -e /var/lib/pgbackrest/archive
unset PGBACKREST_REPO1_CIPHER_PASS
export PGHOST=/var/run/postgresql PGDATABASE=postgres
PGBACKREST_CONFIG_INCLUDE_PATH=$(mktemp -d)
export PGBACKREST_CONFIG_INCLUDE_PATH
pass=$(openssl rand -hex 32)
printf '[global]\nrepo1-cipher-pass=%s\n' "$pass" > "$PGBACKREST_CONFIG_INCLUDE_PATH/cipher.conf"
unset pass

backup() { pgbackrest --stanza=simplechat "$@"; }
sql() { psql -X -v ON_ERROR_STOP=1 -Atq -c "$1"; }
postgres --version
pgbackrest version
initdb --auth-local=peer --auth-host=reject --encoding=UTF8 --locale=C > /dev/null
printf "listen_addresses = ''\ninclude = '/etc/postgresql-wal.conf'\n" >> "$PGDATA/postgresql.conf"
pg_ctl -D "$PGDATA" -l /tmp/source.log -w start
backup stanza-create
backup check
sql "CREATE TABLE drill (id integer PRIMARY KEY)"
sql "INSERT INTO drill VALUES (1)"
backup --type=full backup
sql "INSERT INTO drill VALUES (2)"
sql "SELECT pg_create_restore_point('simplechat_wal_marker')" > /dev/null
sql "INSERT INTO drill VALUES (3)"
sql "SELECT pg_switch_wal()" > /dev/null
backup check
test "$(sql 'SELECT count(*) FROM drill')" = 3
pg_ctl -D "$PGDATA" -w -m fast stop
backup verify
backup info

target="$(mktemp -d)"
backup --pg1-path="$target" --archive-mode=off --type=name --target=simplechat_wal_marker \
    --target-action=promote restore
pg_ctl -D "$target" -l /tmp/replay.log -w start
for _ in $(seq 1 30); do
    test "$(sql 'SELECT pg_is_in_recovery()')" = f && break
    sleep 1
done
test "$(sql 'SELECT pg_is_in_recovery()')" = f
test "$(sql 'SHOW archive_mode')" = off
test "$(sql "SELECT string_agg(id::text, ',' ORDER BY id) FROM drill")" = 1,2
pg_ctl -D "$target" -w -m fast stop
echo "PITR OK — base record 1 and WAL record 2 restored, later record 3 excluded"
