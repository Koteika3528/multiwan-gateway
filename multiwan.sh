#!/bin/bash
# Several internet lines on one Linux gateway: sharing and failover.
#
#   multiwan.sh run  [config]     set up the rules and watch the lines (systemd runs this)
#   multiwan.sh stop [config]     remove everything this script has added
#
# Connections are never moved between lines. A new one gets a mark in conntrack, the mark
# selects a routing table, and the table has the default route of that line.
set -u
CONF=${2:-/etc/multiwan.conf}
FAILS=3 RECOVER=10 SHARE=0 MAIN_ONLY=() TARGETS=(1.1.1.1 8.8.8.8 9.9.9.9)
source "$CONF" || exit 1
STATE=${MULTIWAN_STATE:-/run/multiwan}
PRIVATE="0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3"

NAMES=() DEVS=()
for l in "${LINES[@]}"; do NAMES+=("${l%%:*}"); DEVS+=("${l#*:}"); done
N=${#NAMES[@]}
declare -a ok fail pid
for ((n = 0; n < N; n++)); do ok[n]=0; fail[n]=0; done

log() { logger -t multiwan "$*" 2>/dev/null; echo "$*"; }
mark() { printf '0x%x' $((0x100 + $1)); }
table() { echo $((100 + $1)); }
good() { [ "${fail[$1]}" -lt "$FAILS" ]; }
# the line's own gateway; metric 50 is ours
gateway() { ip -4 route show default dev "${DEVS[$1]}" 2>/dev/null | awk '/via/ && !/metric 50( |$)/ {print $3; exit}'; }

setup() {
    sysctl -qw net.ipv4.ip_forward=1 net.ipv4.conf.all.rp_filter=2
    local devs="" incoming="" n
    for ((n = 0; n < N; n++)); do
        sysctl -qw "net.ipv4.conf.${DEVS[n]}.rp_filter=2"
        ip rule show | grep -q "lookup $(table $n)\b" || ip rule add fwmark "$(mark $n)" lookup "$(table $n)" pref $((1100 + n))
        devs+="\"${DEVS[n]}\", "
        incoming+="iifname \"${DEVS[n]}\" ct state new ct mark set $(mark $n)"$'\n        '
    done
    nft delete table inet multiwan 2>/dev/null
    nft -f - <<EOF || exit 1
table inet multiwan {
    chain share { }
    chain prerouting {
        type filter hook prerouting priority mangle; policy accept;
        # an answer to an incoming connection must leave through the line it came from
        $incoming
        iifname "$LAN" ct state new jump share
        iifname "$LAN" meta mark set ct mark
    }
    chain output {
        type route hook output priority mangle; policy accept;
        meta mark set ct mark
    }
    chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        oifname { ${devs%, } } masquerade
    }
}
EOF
}

# the gateway address may arrive over DHCP later than we start, so this is repeated
tables() {
    local n g
    for ((n = 0; n < N; n++)); do
        g=$(gateway $n)
        [ -n "$g" ] && ip route replace default via "$g" dev "${DEVS[n]}" table "$(table $n)"
    done
}

# share on|off
share() {
    [ "$1" = "$sharing" ] && return
    nft flush chain inet multiwan share
    if [ "$1" = on ]; then
        local main=""
        [ ${#MAIN_ONLY[@]} -gt 0 ] && main="ip daddr { $(IFS=,; echo "${MAIN_ONLY[*]}") } return"
        # Hash of the destination /24 and not of the connection: a site with several addresses
        # must not see one visitor coming from two providers.
        nft -f - <<EOF || return
table inet multiwan {
    chain share {
        meta l4proto != tcp return
        ip daddr { $PRIVATE } return
        $main
        jhash ip daddr & 255.255.255.0 mod 100 < $SHARE ct mark set $(mark 1)
    }
}
EOF
    else
        conntrack -D -m "$(mark 1)" >/dev/null 2>&1
    fi
    sharing=$1
    echo "$1" > "$STATE/sharing"
    log "sharing with ${NAMES[1]}: $1"
}

# use N: where unmarked traffic goes
use() {
    [ "$1" = "$current" ] && return
    if [ "$1" = 0 ]; then
        ip route del default metric 50 2>/dev/null
    else
        local g; g=$(gateway "$1")
        [ -n "$g" ] || return
        ip route replace default via "$g" dev "${DEVS[$1]}" metric 50
    fi
    # connections through the old line are dead: forget them, so that programs reconnect at once
    conntrack -D -m 0/0xffffffff >/dev/null 2>&1
    log "main traffic: ${NAMES[$current]} -> ${NAMES[$1]}"
    current=$1
    echo "${NAMES[$1]}" > "$STATE/line"
}

probe() { ping -nqc1 -W1 -I "${DEVS[$1]}" "${TARGETS[$((tick % ${#TARGETS[@]}))]}" >/dev/null 2>&1; }

watch() {
    local n best
    tick=0 current=0 sharing=off
    mkdir -p "$STATE"
    echo "${NAMES[0]}" > "$STATE/line"; echo off > "$STATE/sharing"
    ip route del default metric 50 2>/dev/null
    while true; do
        [ $((tick % 15)) = 0 ] && tables
        for ((n = 0; n < N; n++)); do probe $n & pid[n]=$!; done
        for ((n = 0; n < N; n++)); do
            if wait "${pid[n]}"; then ok[n]=$((ok[n] + 1)); fail[n]=0
            else fail[n]=$((fail[n] + 1)); ok[n]=0; fi
        done
        if ! good $current; then
            for ((best = 0; best < N; best++)); do good $best && break; done
            [ $best -lt $N ] && use $best
        else
            # go back up only to a line that has been stable for a while
            for ((best = 0; best < current; best++)); do
                [ "${ok[best]}" -ge "$RECOVER" ] && { use $best; break; }
            done
        fi
        if [ $N -gt 1 ] && [ "$SHARE" -gt 0 ]; then
            if ! good 1; then share off
            elif [ "${ok[1]}" -ge 5 ] && good 0; then share on; fi
        fi
        tick=$((tick + 1))
        sleep 1
    done
}

stop() {
    local n
    nft delete table inet multiwan 2>/dev/null
    ip route del default metric 50 2>/dev/null
    for ((n = 0; n < N; n++)); do
        ip rule del fwmark "$(mark $n)" lookup "$(table $n)" 2>/dev/null
        ip route flush table "$(table $n)" 2>/dev/null
    done
    rm -rf "$STATE"
}

case "${1:-}" in
    run) trap 'stop; exit 0' TERM INT; setup; watch ;;
    stop) stop ;;
    *) grep '^#   ' "$0"; exit 2 ;;
esac
