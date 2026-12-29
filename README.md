# multiwan-gateway

[По-русски](README.ru.md)

Two scripts for a Linux box that serves as a home or small office gateway and has several internet providers.

`multiwan.sh` uses the first two lines at the same time and switches to another one when a line stops working. `netmon.py` measures latency and losses on every line around the clock, so that later I can tell whether the problem was the Wi-Fi, the last mile or the provider's backbone.

They grew out of my home gateway, which has three providers. This repository is a version without the parts specific to my network.

```mermaid
flowchart LR
    H["Home or office"] --> G["Linux gateway"]
    G -->|"new connections, 2 of 3"| A["Provider A"]
    G -->|"1 of 3"| B["Provider B"]
    G -.->|"only when both are down"| C["Mobile internet"]
    A --> I(("Internet"))
    B --> I
    C -.-> I
```

## Sharing and failover

Every second each line gets a ping, sent through that particular interface. An interface being "up" proves nothing: a provider can fail while the cable is fine. After three failed checks the main traffic moves to the next working line. It moves back only after ten good checks in a row, otherwise an unstable line would keep switching everyone back and forth.

While the first two lines work, new TCP connections are split between them in the given proportion. The choice depends on a hash of the destination /24, so one site always sees the same address of yours. Without that, banks and other services with several IP addresses end sessions, because the visitor seems to jump between two providers.

An existing connection never changes its line. The mark is stored in conntrack, and policy routing picks the table by it. Answers to incoming connections go back through the line they came from, so port forwarding works on all providers at once.

One download is not faster than one line. The gain is visible when there are many connections.

### Installation

nftables, iproute2, conntrack and ping are needed, plus fping and mtr for the monitor. Each line should already have an address and a default route, for example from DHCP, with a metric above 50.

```
sudo install -m 755 multiwan.sh netmon.py /usr/local/sbin/
sudo cp multiwan.conf netmon.json /etc/        # edit both
sudo cp systemd/*.service /etc/systemd/system/
sudo systemctl enable --now multiwan netmon
```

`multiwan.sh` creates its own nftables table named `multiwan` and does not touch the others. `multiwan.sh stop` removes everything it has added. Filtering rules are up to you.

## Monitoring

`netmon.py` pings several targets through every line once a second: the router, the provider's gateway, a server nearby, servers abroad. When several of them get worse at once, it records an event and works out the scope from which targets suffered. It also saves a route trace made during the problem.

```
$ netmon.py report /etc/netmon.json 24
line      target                    median     p95     max    loss
Fiber     provider gateway             2.0     3.1    48.0   0.01%
...
24.12 03:12:40  fiber  spike 14 s, up to 412 ms  last mile: up to the provider gateway  loss 0%
```

Raw data is kept for a month, minute and hour summaries are kept forever.

## Tests

```
sudo bash tests/netns.sh
pip install pytest && pytest
```

The first one builds a client, a gateway and three providers out of network namespaces, then breaks the lines one by one, including the case when the link is up but the provider is silent. It does not affect the network of the machine it runs on. The second one feeds the monitor made-up measurements.

IPv4 only: sharing and failover do not cover IPv6. The monitor supports both.

## Contact

I take on work like this: network setups like this one, for homes and offices. Telegram [@kotik3528](https://t.me/kotik3528). Bugs go to [Issues](https://github.com/Koteika3528/multiwan-gateway/issues).

MIT license. <sub>Written with the help of Claude.</sub>
