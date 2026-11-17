#!/bin/bash
# Echo "peter@<first reachable address>" for the miner host.
#
# 2026-09-18: peter is dual-homed (wired enp2s0 10.0.0.17, wifi 10.0.0.30) and the
# scripts here used to hardcode the wifi IP. At 03:11:56 that day NetworkManager
# renewed the wifi lease, ARP-probed 10.0.0.30 for duplicate-address detection,
# and peter's OWN wired NIC answered the probe (Linux ARP flux: default
# arp_ignore=0 lets any NIC reply for any local IP). NM logged "conflict
# detected" and dropped the address, leaving the wifi with no IPv4 at all.
# Every ssh to .30 then failed with EHOSTUNREACH and the rig sat idle.
#
# Probing TCP/22 rather than ping: an unreachable-but-ARP-cached host can still
# answer ICMP from a mesh AP, whereas a usable SSH target must accept on 22.
for h in 10.0.0.17 10.0.0.30; do
    if timeout 2 bash -c "exec 3<>/dev/tcp/$h/22" 2>/dev/null; then
        echo "peter@$h"
        exit 0
    fi
done
# Nothing answered; emit the wired IP so callers fail with a real ssh error
# rather than an empty hostname.
echo "peter@10.0.0.17"
exit 1
