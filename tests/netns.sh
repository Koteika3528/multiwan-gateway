#!/bin/bash
# Builds a small network out of namespaces and breaks its lines one by one. Needs root.
#
#   client ── gw ──┬── isp1 ┐
#                  ├── isp2 ├ each answers for 198.18.0.0/15 with its own name
#                  └── isp3 ┘
set -u
cd "$(dirname "$0")/.."
T=$(mktemp -d); P=mwt; failed=0
ns() { ip netns exec "$P-$1" "${@:2}"; }
cleanup() {
    exec 2>/dev/null      # no "Terminated" messages
    [ -n "${daemon:-}" ] && kill "$daemon"
    for s in client gw isp1 isp2 isp3; do
        ip netns pids "$P-$s" 2>/dev/null | xargs -r kill 2>/dev/null
        ip netns del "$P-$s" 2>/dev/null
    done
    rm -rf "$T"
}
trap cleanup EXIT
set +m

for s in client gw isp1 isp2 isp3; do ip netns add "$P-$s" || exit 1; ns $s ip link set lo up; done
ip link add lan netns $P-gw type veth peer name eth0 netns $P-client
ns gw ip addr add 192.168.1.1/24 dev lan; ns gw ip link set lan up
ns client ip addr add 192.168.1.2/24 dev eth0; ns client ip link set eth0 up
ns client ip route add default via 192.168.1.1
cat > "$T/isp.py" <<'E'
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = (sys.argv[1] + " " + self.client_address[0]).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
class S(http.server.ThreadingHTTPServer):
    request_queue_size = 128
S(("0.0.0.0", 80), H).serve_forever()
E
for i in 1 2 3; do
    ip link add wan$i netns $P-gw type veth peer name net0 netns $P-isp$i
    ns gw ip addr add 10.0.$i.2/24 dev wan$i; ns gw ip link set wan$i up
    ns isp$i ip addr add 10.0.$i.1/24 dev net0; ns isp$i ip link set net0 up
    ns isp$i ip route add local 198.18.0.0/15 dev lo
    ns gw ip route add default via 10.0.$i.1 dev wan$i metric $((100 * i))
    (ns isp$i python3 "$T/isp.py" isp$i 2>/dev/null &)
done
cat > "$T/conf" <<'E'
LINES=(one:wan1 two:wan2 three:wan3)
LAN=lan
SHARE=40
MAIN_ONLY=(198.19.7.0/24)
TARGETS=(198.18.0.1 198.18.0.2)
RECOVER=4
E
MULTIWAN_STATE=$T/state ip netns exec $P-gw bash multiwan.sh run "$T/conf" > "$T/log" 2>&1 & daemon=$!; disown

# which line serves N different /24 networks, e.g. "60 40 0"
spread() {
    seq 1 100 | ns client xargs -P20 -I{} sh -c 'echo "$(curl -s -m 2 http://198.18.{}.1/)"' | awk '{c[$1]++} END {print c["isp1"]+0, c["isp2"]+0, c["isp3"]+0}'
}
check() { # check "text" condition...
    local text=$1; shift
    if "$@"; then echo "ok    $text"; else echo "FAIL  $text"; failed=1; fi
}
wait_line() { for _ in $(seq 60); do [ "$(cat "$T/state/line" 2>/dev/null)/$(cat "$T/state/sharing" 2>/dev/null)" = "$1" ] && return; sleep 0.25; done; return 1; }

check "both lines are in use" wait_line one/on
read -r a b c <<< "$(spread)"; echo "      $a / $b / $c"
check "about 40% goes through the second line" test "$b" -ge 25 -a "$b" -le 55
check "nothing is lost, the reserve is not used" test $((a + b)) = 100 -a "$c" = 0
check "the same site always sees one address" test "$(for i in 1 50 100 150 200; do ns client curl -s http://198.18.5.$i/; echo; done | sort -u | wc -l)" = 1
check "MAIN_ONLY stays on the main line" test "$(for i in $(seq 1 30); do ns client curl -s http://198.19.7.$i/; echo; done | cut -d' ' -f1 | sort -u)" = isp1

ns isp2 ip link set net0 down
check "second line is down: sharing is off" wait_line one/off
check "everything goes through the first" test "$(spread)" = "100 0 0"

ns isp2 ip link set net0 up
ns isp1 nft add table ip t; ns isp1 nft add chain ip t in '{ type filter hook input priority 0; policy drop; }'
check "first line is silent, link is still up: the second takes over" wait_line two/off || wait_line two/on
check "everything goes through the second" test "$(spread)" = "0 100 0"

ns isp2 ip link set net0 down
check "two lines are down: the reserve is used" wait_line three/off
check "everything goes through the reserve" test "$(spread)" = "0 0 100"

ns isp1 nft delete table ip t
check "the main line is back" wait_line one/off
check "everything goes through the first again" test "$(spread)" = "100 0 0"

(ns gw python3 -m http.server 81 -d "$T" >/dev/null 2>&1 &); sleep 0.7
check "answer to an incoming connection leaves through the same line" ns isp3 curl -s -m 3 -o /dev/null --interface 198.18.0.9 http://10.0.3.2:81/

kill $daemon; for _ in $(seq 20); do kill -0 $daemon 2>/dev/null || break; sleep 0.2; done; daemon=
check "stop removes the rules" test "$(ns gw nft list tables | grep -c multiwan)$(ns gw ip rule | grep -c fwmark)" = 00
[ $failed = 0 ] || { echo; cat "$T/log"; }
exit $failed
