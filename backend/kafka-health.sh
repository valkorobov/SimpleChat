#!/bin/bash
# Probe the single-node KRaft broker without launching a JVM. Docker bounds
# connect/read time. kafka-init still verifies topic operations on startup.
set -euo pipefail

exec 3<>/dev/tcp/127.0.0.1/9092
# Kafka Metadata v1: 14 bytes, API key 3, version 1, correlation ID "SCPi",
# empty client ID and zero requested topics (independent of topic count).
printf '\x00\x00\x00\x0e\x00\x03\x00\x01SCPi\x00\x00\x00\x00\x00\x00' >&3

# Read only the size prefix before decoding the variable-length response.
hex_size=$(dd bs=1 count=4 status=none <&3 | xxd -p)
[[ ${#hex_size} == 8 ]]
size=$((16#$hex_size))
(( size >= 29 && size <= 4096 ))
body=$(xxd -p -c "$size" -l "$size" <&3)
(( ${#body} == size * 2 ))

# Require our correlation ID, one broker with our ID and an elected controller
# with the same ID. Skip the variable host, port and rack before the final
# controller ID and empty topic array.
printf -v node '%08x' "$KAFKA_NODE_ID"
[[ ${body:0:24} == "5343506900000001$node" ]]
[[ ${body: -16} == "${node}00000000" ]]
