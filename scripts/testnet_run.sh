#!/usr/bin/env bash
# Run the Sabi miners and validator against Bittensor TESTNET (subnet already created and
# hotkeys registered, see README "Testnet"). Starts the given miner modes on consecutive ports,
# waits for them to serve, then runs the validator in the foreground. Logs: logs/testnet-*.
#
#   scripts/testnet_run.sh <wallet> <netuid> <external-ip|auto> <steps> [modes...]
#
# Miners publish <external-ip> on chain. Behind NAT (no inbound ports) use the LAN address:
# the chain accepts it, the local validator reaches it, outside validators cannot.
set -euo pipefail
WALLET=${1:?wallet}; NETUID=${2:?netuid}; IP=${3:-auto}; STEPS=${4:-60}; shift 4 || true
MODES=("$@"); [ ${#MODES[@]} -eq 0 ] && MODES=(honest weak)
[ "$IP" = auto ] && IP=$(hostname -I | tr ' ' '\n' | grep -vE '^(127\.|$)' | head -1)
PY=.venv/bin/python
mkdir -p logs
stamp=$(date +%Y%m%d-%H%M%S)

pids=()
cleanup() { for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT

port=8091
for mode in "${MODES[@]}"; do
  $PY -m sabi.miner --wallet "$WALLET" --hotkey "miner-$mode" --netuid "$NETUID" --network test \
      --port $port --external-ip "$IP" --mode "$mode" > "logs/testnet-miner-$mode-$stamp.log" 2>&1 &
  pids+=($!)
  echo "miner $mode pid $! port $port"
  port=$((port + 1))
done
for _ in $(seq 1 90); do
  [ "$(grep -l listening logs/testnet-miner-*-"$stamp".log 2>/dev/null | wc -l)" -ge ${#MODES[@]} ] && break
  sleep 2
done

$PY -m sabi.validator --wallet "$WALLET" --hotkey owner --netuid "$NETUID" --network test \
    --steps "$STEPS" --interval 12 --weights-every 10 --logdir logs 2>&1 | tee "logs/testnet-validator-$stamp.log"
