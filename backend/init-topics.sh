#!/bin/sh
set -eu
topics=$(/opt/kafka/bin/kafka-topics.sh --bootstrap-server kafka:9092 --list)
for topic in chat.events.v1 identity.events.v1 media.events.v1 media.commands.v1 notification.commands.v1; do
  echo "$topics" | grep -Fxq "$topic" && continue
  /opt/kafka/bin/kafka-topics.sh --bootstrap-server kafka:9092 --create --if-not-exists \
    --topic "$topic" --partitions 3 --replication-factor 1
done
if ! echo "$topics" | grep -Fxq delivery.dlq.v1; then
  /opt/kafka/bin/kafka-topics.sh --bootstrap-server kafka:9092 --create --if-not-exists \
    --topic delivery.dlq.v1 --partitions 3 --replication-factor 1 \
    --config retention.ms=1209600000 --config max.message.bytes=2097152
fi
