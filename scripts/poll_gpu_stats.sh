#!/bin/bash
# poll_gpu_stats.sh — SSH to GPU server, collect nvidia-smi + miner status
# Writes .gpu_stats.json for HA command_line sensors

set -euo pipefail

SSH_KEY="$HOME/.ssh/id_ed25519_alexchen"
# 2026-09-18: was hardcoded to peter@10.0.0.30, which NetworkManager dropped
# after an ARP-flux duplicate-address conflict. Resolve it live instead.
GPU_HOST="$(/home/bowen/ha-smartshift/scripts/peter_host.sh)"
STATS_FILE="/home/bowen/ha-smartshift/.gpu_stats.json"
MINER_CTL="/home/peter/Documents/miner/miner_ctl.sh"

# SSH to GPU server and collect everything
DATA=$(ssh -o ConnectTimeout=5 -o StrictHostKeyChecking=no -i "$SSH_KEY" "$GPU_HOST" "
MINER_STATUS=\$(bash $MINER_CTL status 2>/dev/null || echo unknown)
echo \"\$MINER_STATUS\"
nvidia-smi --query-gpu=index,gpu_name,temperature.gpu,power.draw,utilization.gpu,memory.used,memory.total,fan.speed --format=csv,noheader,nounits 2>/dev/null || true
" 2>/dev/null)

if [ -z "$DATA" ]; then
    STATS_FILE="$STATS_FILE" python3 -c 'import json, os, datetime; json.dump({"timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "error": "ssh_failed", "gpus": [], "total_power_w": 0, "miner_status": "unknown", "any_mining": False}, open(os.environ["STATS_FILE"], "w"), indent=2)'
    exit 0
fi

# Pass to Python for parsing (data via env + quoted heredoc: no shell expansion into code)
export DATA STATS_FILE
python3 << 'PYEOF'
import json, os, datetime

data = os.environ["DATA"]
lines = [l.strip() for l in data.strip().split('\n') if l.strip()]

miner_status = lines[0] if lines else "unknown"
any_mining = miner_status == "active"

gpus = []
total_power = 0.0
for line in lines[1:]:
    parts = [p.strip() for p in line.split(',')]
    if len(parts) < 8:
        continue
    gpu = {
        'index': int(float(parts[0])),
        'name': parts[1],
        'temp': int(float(parts[2])),
        'power': round(float(parts[3]), 1),
        'util': int(float(parts[4])),
        'mem_used': int(float(parts[5])),
        'mem_total': int(float(parts[6])),
        'fan': int(float(parts[7]))
    }
    gpus.append(gpu)
    total_power += gpu['power']

result = {
    'timestamp': datetime.datetime.now().isoformat(),
    'gpus': gpus,
    'total_power_w': round(total_power, 1),
    'gpu_count': len(gpus),
    'miner_status': miner_status,
    'any_mining': any_mining
}

with open(os.environ["STATS_FILE"], 'w') as f:
    json.dump(result, f, indent=2)
PYEOF
