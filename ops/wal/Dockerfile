FROM postgres:18-alpine
RUN apk add --no-cache pgbackrest openssl musl-locales && \
    install -d -o postgres -g postgres -m 0700 /var/lib/pgbackrest
COPY pgbackrest.conf /etc/pgbackrest/pgbackrest.conf
COPY postgresql-wal.conf /etc/postgresql-wal.conf
COPY --chmod=755 drill.sh /usr/local/bin/simplechat-wal-drill
