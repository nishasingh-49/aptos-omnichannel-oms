#!/usr/bin/env bash
# Run in a second terminal while the harness is running:
#   docker compose --profile harness run --rm harness     (terminal 1)
#   ./harness/chaos.sh api2                               (terminal 2)
# SIGKILLs a replica mid-run, keeps it dead for 20 s, restarts it. The load script fails over to the other
# replica with the same Idempotency-Key; afterwards it waits for the sagas to settle and re-checks invariants.
set -euo pipefail
svc="${1:-api2}"
sleep "${2:-5}"
echo "kill -9 $svc"; docker compose kill -s SIGKILL "$svc"
sleep 20
echo "restart $svc"; docker compose start "$svc"
