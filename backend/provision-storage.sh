#!/bin/sh
# One-shot job. Keep admin credentials out of the API and file serving processes.
set -eu
: "${SIMPLECHAT_S3_SECRET_KEY:?}" "${SIMPLECHAT_S3_READER_KEY:?}" "${SIMPLECHAT_S3_UPLOAD_KEY:?}"
mc alias set local http://minio:9000 simplechat-local "$SIMPLECHAT_S3_SECRET_KEY" >/dev/null
mc mb --ignore-existing local/simplechat-media
cat >/tmp/delivery.json <<'POLICY'
{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["s3:GetObject"],"Resource":["arn:aws:s3:::simplechat-media/objects/*/content","arn:aws:s3:::simplechat-media/objects/*/preview"]}]}
POLICY
cat >/tmp/upload.json <<'POLICY'
{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["s3:PutObject","s3:GetObject"],"Resource":["arn:aws:s3:::simplechat-media/incoming/*"]}]}
POLICY
# Only during a rollback can Chat read prepared content itself.
if [ "$SIMPLECHAT_FILES_OWNER" = chat ]; then
    cat >/tmp/upload.json <<'POLICY'
{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["s3:PutObject","s3:GetObject"],"Resource":["arn:aws:s3:::simplechat-media/incoming/*"]},{"Effect":"Allow","Action":["s3:GetObject"],"Resource":["arn:aws:s3:::simplechat-media/objects/*/content","arn:aws:s3:::simplechat-media/objects/*/preview"]}]}
POLICY
fi
for role in delivery upload; do
    key=$SIMPLECHAT_S3_READER_KEY
    if [ "$role" = upload ]; then key=$SIMPLECHAT_S3_UPLOAD_KEY; fi
    mc admin user add local "simplechat-$role" "$key" >/dev/null
    mc admin policy create local "simplechat-$role" "/tmp/$role.json"
    mc admin policy attach local "simplechat-$role" --user "simplechat-$role"
done
