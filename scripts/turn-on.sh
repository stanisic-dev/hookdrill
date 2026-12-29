#!/bin/sh
# turn-on.sh bus | monitoring | support: writes the setting into .env, so that every later `docker compose` command has it too.
# As a variable for one command only, the next `docker compose up -d worker` would quietly turn it off again.
set -eu
cd "$(dirname "$0")/.."
case "$1" in
bus) line='HOOKDRILL_BUS_BROKERS=redpanda:9092' ;;
monitoring) line='OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318' ;;
support) line="SUPPORT_API_KEY=$(head -c 24 /dev/urandom | base64 | tr '+/' '-_')" ;;
*) echo "bus, monitoring or support" >&2; exit 2 ;;
esac
grep -q "^${line%%=*}=." .env || echo "$line" >> .env
profiles=$(sed -n 's/^COMPOSE_PROFILES=//p' .env)
case ",$profiles," in *",$1,"*) exit 0 ;; esac
sed -i.old '/^COMPOSE_PROFILES=/d' .env && rm .env.old
echo "COMPOSE_PROFILES=${profiles:+$profiles,}$1" >> .env
echo "$1 is on (.env). To turn it off: make down, remove its two lines from .env, make up"
