#!/usr/bin/env bash
# After `btcli subnets create` on testnet: start emissions and
# register the miner hotkeys. A new subnet's burn starts near 1 TAO and halves every 360 blocks;
# registration stops if the burn is above GUARD.
#
#   scripts/testnet_setup.sh <wallet> <netuid> [hotkey ...]   (default: the four demo miners)
set -uo pipefail   # no -e: the testnet RPC drops often, every step checks the chain instead
WALLET=${1:?wallet name}; NETUID=${2:?netuid}; shift 2
HOTKEYS=("$@"); [ ${#HOTKEYS[@]} -eq 0 ] && HOTKEYS=(miner-honest miner-weak miner-random miner-liar)
NET=test
B=.venv/bin/btcli
PY=.venv/bin/python
GUARD=5000000   # rao, 0.005 TAO

q() { # read one SubtensorModule storage value for this netuid
  $PY -c "import bittensor as bt
st=bt.Subtensor(network='$NET'); print(st.query(('SubtensorModule','$1'),[$NETUID]))" 2>/dev/null | tail -1
}
# max_burn cannot be capped this low (the chain's MaxBurnLowerBound refuses it), so instead stop
# before any registration whose burn is above GUARD. A new subnet's burn decays to MinBurn
# (0.0005 TAO) within a few hours of creation.
registered() { # is this hotkey already a neuron on the subnet?
  local ss58; ss58=$($PY -c "import json,os;print(json.load(open(os.path.expanduser('~/.bittensor/wallets/$WALLET/hotkeys/${1}pub.txt')))['ss58Address'])")
  $PY -c "import bittensor as bt
st=bt.Subtensor(network='$NET'); print(any(n.hotkey=='$ss58' for n in st.neurons.all($NETUID)))" 2>/dev/null | tail -1
}
# The testnet RPC drops connections often, so every step retries and checks the chain.
[ "$(q FirstEmissionBlockNumber)" != None ] || \
  $B --network $NET hparams start --netuid "$NETUID" --wallet "$WALLET" --yes >/dev/null 2>&1 || true
echo "first emission block: $(q FirstEmissionBlockNumber)"
for hk in "${HOTKEYS[@]}"; do
  for try in 1 2 3 4 5; do
    [ "$(registered "$hk")" = True ] && { echo "$hk registered"; break; }
    burn=$(q Burn); echo "burn $burn rao before registering $hk (try $try)"
    [[ "$burn" =~ ^[0-9]+$ ]] || { sleep 10; continue; }
    [ "$burn" -le $GUARD ] || { echo "burn above guard, stopping"; exit 1; }
    $B --network $NET subnets register --netuid "$NETUID" --wallet "$WALLET" --hotkey "$hk" --yes 2>&1 | grep -v Warning | tail -3 || true
  done
done
$PY -c "import bittensor as bt
st=bt.Subtensor(network='$NET')
for n in st.neurons.all($NETUID): print('uid', n.uid, n.hotkey[:10])"
