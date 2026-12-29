#!/bin/sh
# make example: starts examples/receiver.py as the container hookdrill-example and connects it. Nothing in it is needed by Hookdrill.
set -eu
cd "$(dirname "$0")/.."
./scripts/setup.sh
# The application needs the secret of its destination, and Hookdrill shows that only once. So: a secret first, then both sides get it.
grep -q '^EXAMPLE_SECRET=' .env || echo "EXAMPLE_SECRET=whsec_$(head -c 32 /dev/urandom | base64 | tr -d '\n')" >> .env
HOOKDRILL_SECRET=$(sed -n 's/^EXAMPLE_SECRET=//p' .env); export HOOKDRILL_SECRET
docker compose up -d --build --wait
docker rm -f hookdrill-example >/dev/null 2>&1 || true
docker run -d --name hookdrill-example --network hookdrill_default -e HOOKDRILL_SECRET -e HOST=0.0.0.0 -v "$PWD/examples:/app:ro" -w /tmp \
  python:3.12-slim python /app/receiver.py >/dev/null
sleep 2
KIND=github URL=http://hookdrill-example:3000/webhooks NAME=example DESTINATION_SECRET=$HOOKDRILL_SECRET \
  docker compose exec -T -e KIND -e URL -e NAME -e DESTINATION_SECRET api python -m app.connect
echo
echo "The application says:   docker logs hookdrill-example"
echo "Attack it:              SECRET=\$(sed -n 's/^EXAMPLE_SECRET=//p' .env) make check-receiver URL=http://hookdrill-example:3000/webhooks PROBE=http://hookdrill-example:3000/webhook-effects"
echo "Stop it:                docker rm -f hookdrill-example"
