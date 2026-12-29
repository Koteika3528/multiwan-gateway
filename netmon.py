#!/usr/bin/env python3
"""Watches several internet lines around the clock and answers "was it us or the provider?".

    netmon.py run    [config.json]     measure (systemd runs this)
    netmon.py report [config.json] [HOURS]

Once a second every line pings its targets: the router, the provider's gateway, hosts in the
country and abroad. Results go to SQLite:

  sec     every second, one row per line, kept for raw_days
  m1, h1  per minute and per hour for every target: median, p95, maximum, losses; kept forever
  lm      load of the line per minute
  events  latency spikes, losses, outages, address changes, switches between lines

When something breaks, the event gets a scope: it is worked out from which targets suffered.
A route snapshot (mtr) is taken while the problem lasts.
"""
import collections
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import threading
import time

VER = 1
DB = ""
RAW_DAYS = 30
WAN_STATE = ""
TARGETS = {}      # id -> (title, address, group: lan | hop | near | far)
LINES = {}        # id -> {title, dev, hop: (title, address), targets, v6, mark}


def load(path):
    global DB, RAW_DAYS, WAN_STATE
    with open(path, encoding="utf-8") as f:
        c = json.load(f)
    DB, RAW_DAYS = c.get("db", "/var/lib/netmon/netmon.db"), c.get("raw_days", 30)
    WAN_STATE = c.get("wan_state", "/run/multiwan/line")
    TARGETS.clear()
    LINES.clear()
    for tid, t in c["targets"].items():
        TARGETS[tid] = (t["title"], t["address"], t["group"])
    for lid, x in c["lines"].items():
        LINES[lid] = {"title": x["title"], "dev": x["dev"], "hop": ("provider gateway", x["gateway"]),
                      "targets": x["targets"], "v6": x.get("targets_v6", []), "mark": x.get("mark")}


def line_targets(line):
    """[(target, address, is_v6)] in a fixed order: the layout of rows in sec depends on it."""
    c = LINES[line]
    out = [("hop", c["hop"][1], False)] + [(t, TARGETS[t][1], False) for t in c["targets"]]
    return out + [(t, TARGETS[t][1], True) for t in c["v6"]]


def tgroup(tid):
    return "hop" if tid == "hop" else TARGETS[tid][2]


RE = re.compile(r"^\[(\d+\.\d+)\]\s+(\S+)\s+: \[\d+\], (?:\d+ bytes, ([\d.]+) ms|timed out)")


class Pinger(threading.Thread):
    """One "fping -l" per line, a separate one for IPv6. Restarted if it goes silent: the line is down or ppp was recreated."""

    def __init__(self, line, v6, addrs, sink):
        super().__init__(daemon=True)
        self.line, self.v6, self.sink = line, v6, sink
        self.by_addr = {a: t for t, a in addrs}
        self.addrs = [a for _, a in addrs]
        self.last = time.time()

    def run(self):
        dev = LINES[self.line]["dev"]
        while True:
            if not os.path.exists(f"/sys/class/net/{dev}"):
                time.sleep(3)
                continue
            cmd = ["fping", "-6" if self.v6 else "-4", "-l", "-p", "1000", "-D", "-e", "-I", dev] + self.addrs
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            self.last = time.time()
            self.proc = p
            for ln in p.stdout:
                m = RE.match(ln)
                if not m:
                    continue
                ts, addr, ms = float(m.group(1)), m.group(2), m.group(3)
                tid = self.by_addr.get(addr)
                if tid is None:
                    continue
                self.last = time.time()
                if ms is None:                       # fping reports a timeout about a second after sending
                    self.sink(int(ts - 1.0), self.line, tid, None)
                else:
                    rtt = float(ms)
                    self.sink(int(ts - rtt / 1000), self.line, tid, rtt)
            p.wait()
            time.sleep(2)

    def watchdog(self):
        p = getattr(self, "proc", None)
        if p and p.poll() is None and time.time() - self.last > 6:
            p.kill()


def pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    f = int(k)
    return xs[f] + (xs[min(f + 1, len(xs) - 1)] - xs[f]) * (k - f)


def rd(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def v4addr(dev):
    try:
        for a in json.loads(subprocess.run(["ip", "-4", "-j", "addr", "show", "dev", dev], capture_output=True,
                                           text=True, timeout=3).stdout or "[]"):
            for ai in a.get("addr_info", []):
                if ai.get("scope") == "global":
                    return ai["local"]
    except (ValueError, subprocess.SubprocessError):
        pass
    return None


class Mon:
    def __init__(self):
        os.makedirs(os.path.dirname(DB), exist_ok=True)
        self.db = sqlite3.connect(DB, check_same_thread=False, isolation_level=None)
        self.dbl = threading.Lock()
        x = self.db.execute
        x("pragma journal_mode=wal")
        x("pragma synchronous=normal")
        x("create table if not exists layout(ver int, line text, tids text, primary key(ver, line))")
        x("create table if not exists sec(t int, line text, ver int, v text, rx int, tx int, primary key(t, line))")
        for tb in ("m1", "h1"):
            x(f"""create table if not exists {tb}(t int, line text, tid text, n int, lost int, mn real, p50 real,
                  avg real, p95 real, mx real, primary key(t, line, tid))""")
        x("create table if not exists lm(t int, line text, rx real, tx real, rxm real, txm real, primary key(t, line))")
        x("""create table if not exists events(id integer primary key, line text, kind text, start int, end int,
             secs int, peak real, base real, scope text, tids text, detail text, rx real, tx real, mtr text)""")
        x("create index if not exists ev_t on events(start)")
        x("create table if not exists tmeta(line text, tid text, title text, grp text, addr text, ord int, primary key(line, tid))")
        x("create table if not exists lmeta(line text primary key, title text, ord int)")
        x("delete from tmeta")
        x("delete from lmeta")
        for i, line in enumerate(LINES):
            x("insert or replace into layout values(?,?,?)", (VER, line, ",".join(t for t, _, _ in line_targets(line))))
            x("insert into lmeta values(?,?,?)", (line, LINES[line]["title"], i))
            for j, (tid, addr, _) in enumerate(line_targets(line)):
                title = LINES[line]["hop"][0] if tid == "hop" else TARGETS[tid][0]
                x("insert into tmeta values(?,?,?,?,?,?)", (line, tid, title, tgroup(tid), addr, j))
        self.lock = threading.Lock()
        self.buf = collections.defaultdict(dict)          # second -> {(line, tid): rtt or None}
        self.rates = {}                                   # second -> {line: (rx, tx)}, bit/s
        self.prev_bytes = {}
        self.hist = {(l, t): collections.deque(maxlen=600) for l in LINES for t, _, _ in line_targets(l)}
        self.base = {}
        self.base_t = 0
        self.mbuf = collections.defaultdict(lambda: [0, []])   # (line, tid) -> [lost, [rtt]] of this minute
        self.hbuf = collections.defaultdict(lambda: [0, []])   # the same for the hour
        self.lbuf = collections.defaultdict(list)              # line -> [(rx, tx)] of this minute
        self.cur_min = self.cur_hour = None
        self.open = {}                                    # line -> event
        self.last_mtr = {}
        self.state = {}                                   # links and the current line, for link/failover events
        self.pingers = []
        for line in LINES:
            lt = line_targets(line)
            for v6 in (False, True):
                a = [(t, ad) for t, ad, six in lt if six == v6]
                if a:
                    self.pingers.append(Pinger(line, v6, a, self.sink))

    def sink(self, sec, line, tid, rtt):
        with self.lock:
            self.buf[sec][(line, tid)] = rtt

    # -- load
    def sample_rates(self, now):
        r = {}
        for line, c in LINES.items():
            d = f"/sys/class/net/{c['dev']}/statistics/"
            try:
                b = (int(rd(d + "rx_bytes", "0")), int(rd(d + "tx_bytes", "0")), now)
            except ValueError:
                continue
            p = self.prev_bytes.get(line)
            self.prev_bytes[line] = b
            if p and b[2] > p[2] and b[0] >= p[0] and b[1] >= p[1]:
                dt = b[2] - p[2]
                r[line] = ((b[0] - p[0]) * 8 / dt, (b[1] - p[1]) * 8 / dt)
        self.rates[int(now)] = r

    # -- links and switches between lines
    def watch_state(self, now):
        st = {"wan": rd(WAN_STATE, "?")}
        for line, c in LINES.items():
            dev = c["dev"]
            up = os.path.exists(f"/sys/class/net/{dev}") and rd(f"/sys/class/net/{dev}/carrier", "0") == "1"
            st[line] = up
        if int(now) % 15 == 0 or not self.state:
            for line, c in LINES.items():
                st[line + "_ip"] = v4addr(c["dev"])
        else:
            for line in LINES:
                st[line + "_ip"] = self.state.get(line + "_ip")
        if self.state:
            if st["wan"] != self.state.get("wan"):
                self.add_event("all", "failover", now, f"main traffic: {self.state.get('wan')} -> {st['wan']}")
            for line in LINES:
                if st[line] != self.state.get(line):
                    self.add_event(line, "link", now, "link is up" if st[line] else "link is down")
                elif st[line + "_ip"] and self.state.get(line + "_ip") and st[line + "_ip"] != self.state[line + "_ip"]:
                    self.add_event(line, "link", now, f"address changed: {self.state[line + '_ip']} -> {st[line + '_ip']}")
        self.state = st

    def add_event(self, line, kind, t, detail):
        with self.dbl:
            self.db.execute("insert into events(line, kind, start, end, secs, scope, detail) values(?,?,?,?,0,'',?)",
                            (line, kind, int(t), int(t), detail))

    # -- normal latency of a target: 20th percentile of the last 10 minutes
    def update_base(self, now):
        if now - self.base_t < 30:
            return
        self.base_t = now
        for k, d in self.hist.items():
            if len(d) >= 30:
                self.base[k] = pct(list(d), 0.2)

    @staticmethod
    def thr(b):
        return b + max(50.0, b)       # spike: 50 ms above normal and at least twice as high

    def process(self, sec, vals):
        rate = self.rates.get(sec, {})
        rows = []
        for line in LINES:
            lt = line_targets(line)
            enc, n_valid, n_lost, n_rep, n_spike = [], 0, 0, 0, 0
            per = {}
            for tid, _, _ in lt:
                k = (line, tid)
                if k not in vals:
                    enc.append("-2")
                    continue
                rtt = vals[k]
                n_valid += 1
                mb, hb = self.mbuf[k], self.hbuf[k]
                if rtt is None:
                    enc.append("-1")
                    n_lost += 1
                    mb[0] += 1
                    hb[0] += 1
                    per[tid] = None
                    continue
                enc.append(str(round(rtt * 10)))
                n_rep += 1
                mb[1].append(rtt)
                hb[1].append(rtt)
                b = self.base.get(k)
                bad = b is not None and rtt >= self.thr(b)
                if bad:
                    n_spike += 1
                else:
                    self.hist[k].append(rtt)
                per[tid] = rtt
            rx, tx = rate.get(line, (None, None))
            if rx is not None:
                self.lbuf[line].append((rx, tx))
            rows.append((sec, line, VER, ",".join(enc), None if rx is None else int(rx), None if tx is None else int(tx)))
            kind = None
            if n_valid >= 3 and n_lost == n_valid:
                kind = "down"
            elif n_lost >= max(2, 0.4 * n_valid):
                kind = "loss"
            elif n_rep and n_spike >= max(2, 0.4 * n_rep):
                kind = "spike"
            self.track(line, sec, kind, per, rx, tx)
        with self.dbl:
            self.db.executemany("insert or replace into sec values(?,?,?,?,?,?)", rows)

    # -- opening, extending and closing events
    RANK = {"spike": 1, "loss": 2, "down": 3}

    def track(self, line, sec, kind, per, rx, tx):
        ev = self.open.get(line)
        if kind:
            if not ev:
                ev = self.open[line] = {"start": sec, "last": sec, "kind": kind, "secs": 0, "t": {}, "rx": 0, "tx": 0,
                                        "base": {t: self.base.get((line, t)) for t in per}, "id": None}
                with self.dbl:
                    ev["id"] = self.db.execute("""insert into events(line, kind, start, end, secs, scope, detail)
                                                 values(?,?,?,?,1,'','in progress')""", (line, kind, sec, sec)).lastrowid
            ev["last"] = sec
            ev["secs"] += 1
            if self.RANK[kind] > self.RANK[ev["kind"]]:
                ev["kind"] = kind
        if not ev:
            return
        if sec - ev["last"] > 5:
            self.close(line)
            return
        ev["rx"] = max(ev["rx"], rx or 0)
        ev["tx"] = max(ev["tx"], tx or 0)
        if sec <= ev["last"]:
            for tid, rtt in per.items():
                s = ev["t"].setdefault(tid, {"mx": 0.0, "lost": 0, "spk": 0})
                if rtt is None:
                    s["lost"] += 1
                else:
                    s["mx"] = max(s["mx"], rtt)
                    b = ev["base"].get(tid)
                    if b is not None and rtt >= self.thr(b):
                        s["spk"] += 1
        if ev["secs"] == 2 and time.time() - self.last_mtr.get(line, 0) > 120:
            self.last_mtr[line] = time.time()
            threading.Thread(target=self.mtr, args=(line, ev), daemon=True).start()

    def close(self, line):
        ev = self.open.pop(line)
        n = max(ev["secs"], 1)
        hit = {t: s for t, s in ev["t"].items() if s["spk"] + s["lost"] >= max(1, 0.3 * n)}
        grp = {tgroup(t) for t in hit}
        has_near = any(tgroup(t) == "near" for t, _, _ in line_targets(line))
        if "lan" in grp:
            scope = "home: router or local network"
        elif "hop" in grp:
            scope = "last mile: up to the provider gateway"
        elif grp and grp <= {"far"} and has_near:
            scope = "far targets only"
        elif grp and grp <= {"near"}:
            scope = "near targets only"
        else:
            scope = "provider or backbone"
        peaks = [(s["mx"] - (ev["base"].get(t) or 0), s["mx"], ev["base"].get(t)) for t, s in hit.items() if s["mx"]]
        peak, base = (max(peaks)[1], max(peaks)[2]) if peaks else (None, None)
        lost = sum(s["lost"] for s in ev["t"].values())
        tot = sum(1 for _ in ev["t"]) * n
        det = {t: {"mx": round(s["mx"], 1) if s["mx"] else None, "lost": s["lost"], "spk": s["spk"],
                   "base": round(ev["base"][t], 1) if ev["base"].get(t) else None} for t, s in ev["t"].items()}
        txt = f"loss {round(100 * lost / tot) if tot else 0}%"
        with self.dbl:
            self.db.execute("""update events set kind=?, end=?, secs=?, peak=?, base=?, scope=?, tids=?, detail=?, rx=?, tx=?
                               where id=?""", (ev["kind"], ev["last"], ev["secs"], peak, base, scope,
                                               json.dumps(sorted(hit)), json.dumps({"txt": txt, "t": det}),
                                               ev["rx"], ev["tx"], ev["id"]))

    def mtr(self, line, ev):
        """Route to the target that suffers most, taken while the problem lasts."""
        try:
            worst, wv = None, -1
            for t, st in ev["t"].items():
                v = st["mx"] - (ev["base"].get(t) or 0) + 100 * st["lost"]
                if t != "hop" and tgroup(t) != "lan" and ":" not in TARGETS[t][1] and v > wv:
                    worst, wv = t, v
            if worst is None:
                return
            addr = TARGETS[worst][1]
            c = LINES[line]
            if c["mark"]:
                src = v4addr(c["dev"])
                if not src:
                    return
                cmd = ["mtr", "-n", "-r", "-c", "10", "-i", "0.3", "-M", str(c["mark"]), "-a", src, addr]
            else:
                cmd = ["mtr", "-n", "-r", "-c", "10", "-i", "0.3", "-I", c["dev"], addr]
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=40).stdout
            out = f"{time.strftime('%H:%M:%S', time.localtime())} -> {TARGETS[worst][0]}\n" + out
            with self.dbl:
                self.db.execute("update events set mtr=? where id=?", (out, ev["id"]))
        except Exception as e:  # noqa: BLE001
            print("mtr:", e, flush=True)

    # -- summaries
    def flush(self, tb, t, buf):
        rows = []
        for (line, tid), (lost, rt) in buf.items():
            n = lost + len(rt)
            if not n:
                continue
            rows.append((t, line, tid, n, lost, min(rt) if rt else None, pct(rt, .5), statistics.fmean(rt) if rt else None,
                         pct(rt, .95), max(rt) if rt else None))
        buf.clear()
        with self.dbl:
            self.db.executemany(f"insert or replace into {tb} values(?,?,?,?,?,?,?,?,?,?)", rows)

    def roll(self, sec):
        m, h = sec - sec % 60, sec - sec % 3600
        if self.cur_min is not None and m != self.cur_min:
            self.flush("m1", self.cur_min, self.mbuf)
            lr = []
            for line, v in self.lbuf.items():
                if v:
                    lr.append((self.cur_min, line, statistics.fmean(x[0] for x in v), statistics.fmean(x[1] for x in v),
                               max(x[0] for x in v), max(x[1] for x in v)))
            self.lbuf.clear()
            with self.dbl:
                self.db.executemany("insert or replace into lm values(?,?,?,?,?,?)", lr)
        if self.cur_hour is not None and h != self.cur_hour:
            self.flush("h1", self.cur_hour, self.hbuf)
            with self.dbl:
                self.db.execute("delete from sec where t < ?", (int(time.time()) - RAW_DAYS * 86400,))
        self.cur_min, self.cur_hour = m, h

    def run(self):
        for p in self.pingers:
            p.start()
        # events left open by a restart
        with self.dbl:
            self.db.execute("update events set detail='interrupted by a restart' where detail='in progress'")
        while True:
            now = time.time()
            self.sample_rates(now)
            self.watch_state(now)
            self.update_base(now)
            for p in self.pingers:
                p.watchdog()
            with self.lock:
                ready = sorted(s for s in self.buf if s <= int(now) - 3)
                batch = [(s, self.buf.pop(s)) for s in ready]
            for s, vals in batch:
                self.roll(s)
                self.process(s, vals)
                self.rates.pop(s - 30, None)
            for s in [s for s in self.rates if s < now - 60]:
                self.rates.pop(s, None)
            time.sleep(max(0.05, 1 - (time.time() - now)))


def report(hours=24, out=print):
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    since = int(time.time() - hours * 3600)
    out(f"Last {hours} h")
    out(f"{'line':<10}{'target':<24}{'median':>8}{'p95':>8}{'max':>8}{'loss':>8}")
    rows = db.execute("""select l.title, t.title, avg(m.p50), avg(m.p95), max(m.mx), 100.0 * sum(m.lost) / sum(m.n)
                         from m1 m join lmeta l on l.line = m.line join tmeta t on t.line = m.line and t.tid = m.tid
                         where m.t >= ? group by m.line, m.tid order by l.ord, t.ord""", (since,)).fetchall()
    for line, target, p50, p95, mx, loss in rows:
        ms = "".join(f"{x:>8.1f}" if x is not None else f"{'-':>8}" for x in (p50, p95, mx))
        out(f"{line:<10.9}{target:<24.23}{ms}{loss:>7.2f}%")
    out("")
    for start, line, kind, secs, peak, scope, detail in db.execute(
            "select start, line, kind, secs, peak, scope, detail from events where start >= ? order by start", (since,)):
        text = json.loads(detail)["txt"] if detail and detail.startswith("{") else detail
        peak = f", up to {peak:.0f} ms" if peak else ""
        took = f" {secs} s" if secs else ""
        out(f"{time.strftime('%d.%m %H:%M:%S', time.localtime(start))}  {line}  {kind}{took}{peak}  {scope}  {text}".rstrip())


def main():
    args = sys.argv[1:]
    if not args or args[0] not in ("run", "report"):
        sys.exit(__doc__)
    load(args[1] if len(args) > 1 else "/etc/netmon.json")
    if args[0] == "run":
        Mon().run()
    else:
        report(float(args[2]) if len(args) > 2 else 24)


if __name__ == "__main__":
    main()
