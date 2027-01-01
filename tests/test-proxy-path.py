#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""健康自检「代理链路 / 代理出口」这一项的判定表(checks.check_proxy_path), 不用真内核。

为什么要有这一项: 手机走代理的连接目标都是网关自己, 内核嗅不出域名就会被反自环规则立刻关掉 —— 手机上整片
打不开约 10 分钟, 而服务 / DNS / 证书三项全绿, 每 10 分钟一次的自检一声不吭。

这里把内核的本机入口换成一个会说 SOCKS5 的替身, 按「目标报的是 IP 还是域名」分别决定通不通, 断言两件事:
判成什么(内核不认 / 节点断 / 没测成), 以及**实际发出去的连接**(几条、目标写的什么、首包里有没有域名)。
配置由产品自己的模板与渲染器生成 —— 那边改了形状、这一项找不到入口, 这里就会红。
真内核那一半见 test-proxy-path-realbin.py。不联网。
"""
import importlib.util as u
import json
import os
import socket
import sys
import threading
import time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "deploy", "bot"))
import sb2mihomo  # noqa: E402
import tmpguard  # noqa: E402

spec = u.spec_from_file_location("pdg_checks", os.path.join(ROOT, "deploy", "bot", "checks.py"))
checks = u.module_from_spec(spec)
spec.loader.exec_module(checks)
PASS, FAIL = [0], [0]
GW = "192.0.2.10"
G, C = "www.gstatic.com", "www.cloudflare.com"


def check(cond, m):
    print("%s %s" % ("[OK]  " if cond else "[FAIL]", m), flush=True)
    (PASS if cond else FAIL)[0] += 1


class Entry:
    """替身入口。rule(目标是不是 IP, 首包里的域名, 第几条) → "tls" / "alert" / "junk" / "close" / "hang"。"""

    def __init__(self, addr="127.0.0.1"):
        self.ls = socket.create_server((addr, 0), backlog=64)
        self.port, self.seen, self.lock = self.ls.getsockname()[1], [], threading.Lock()
        self.rule = lambda ip, sni, n: "tls"
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                c = self.ls.accept()[0]
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        def rd(n):
            b = b""
            while len(b) < n:
                x = c.recv(n - len(b))
                if not x:
                    raise OSError
                b += x
            return b
        try:
            with c:
                c.settimeout(5)
                rd(rd(2)[1])
                c.sendall(b"\x05\x00")
                t = rd(4)[3]
                dst = socket.inet_ntoa(rd(4)) if t == 1 else rd(rd(1)[0]).decode()
                port = int.from_bytes(rd(2), "big")
                c.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                hello = c.recv(65536)
                sni = next((h for h in (G, C) if h.encode() in hello), "")
                with self.lock:
                    self.seen.append((t == 1, dst, port, hello[:1] == b"\x16", sni))
                    n = len(self.seen)
                do = self.rule(t == 1, sni, n)
                if do == "hang":
                    c.recv(1)
                elif do != "close":
                    c.sendall({"tls": b"\x16\x03\x03", "alert": b"\x15\x03\x03", "junk": b"HTTP/1.1 502"}[do])
        except OSError:
            pass


WORK = tmpguard.mkdtemp(prefix="pdg-proxypath.")
with open(os.path.join(ROOT, "deploy", "singbox", "config.json.tmpl"), encoding="utf-8") as fh:
    TMPL = fh.read().replace("__SERVER_IP__", GW)
E, REDIR = Entry(), socket.create_server(("127.0.0.1", 0))      # REDIR 扮「手机走代理进来的那个口」
STATE = ["active"]
checks._run = lambda cmd, t=10: (0, STATE[0] + "\n", "") if cmd[:2] == ["systemctl", "is-active"] else (1, "", "不该跑: %r" % cmd)
checks.PX_WAIT, checks.PX_GAP = 0.6, 0.05


def cfg(change=None, pin=None, final="node1", port=None):
    m = json.loads(TMPL)
    m["outbounds"][:0] = [{"type": "socks", "tag": t, "server": "198.51.100.7", "server_port": 1} for t in ("node1", "node2")]
    m["route"]["final"] = final
    if pin:
        m["route"]["rules"].insert(1, {"inbound": ["tg-proxy"], "outbound": pin})
    c, _meta = sb2mihomo.singbox_to_mihomo(m, redir_port=REDIR.getsockname()[1])
    for x in c.get("listeners") or []:
        x["port"] = port or E.port
    if change:
        change(c)
    checks.MIHOMO_CFG = os.path.join(WORK, "c.json")
    with open(checks.MIHOMO_CFG, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False)


def run(rule=None):
    E.seen.clear()
    E.rule = rule or (lambda ip, sni, n: "tls")
    t = time.monotonic()
    r = checks.check_proxy_path()
    return r, list(E.seen), time.monotonic() - t


def is_(r, level, label, *words):
    return r is not None and r[:2] == (level, label) and all(w in r[2] for w in words)


KER, EXI, OK = ("fail", "代理链路"), ("fail", "代理出口"), ("ok", "代理链路")

print("══ 1. 正常 ══")
cfg()
r, seen, _t = run()
check(is_(r, *OK), "通 → 🟢")
check(seen == [(True, GW, 443, True, G)],
      "只发一条, 而且和手机的一样: 目标写网关自己的 IP:443, 域名只在 TLS 首包里 (%r)" % (seen,))
r, seen, _t = run(lambda ip, sni, n: "alert")
check(is_(r, *OK) and len(seen) == 1, "对端回的是 TLS 告警: 那头真的有人答话, 也算通")

print("══ 2. 手机那种不通、报域名的通 → 内核不认 ══")
r, seen, _t = run(lambda ip, sni, n: "close" if ip else "tls")
check(is_(r, *KER, "内核无法处理", "重启服务", "pdg restart"), "判内核, 给出下一步: %s" % (r,))
check(len(seen) == 1 + 3 * 4 and sum(1 for s in seen if not s[0]) == 6
      and {(s[1], s[4]) for s in seen if not s[0]} == {(G, G), (C, C)},
      "先一条, 再三轮、每轮两个网站各发手机那种与报域名的(共 %d 条)" % len(seen))

print("══ 3. 都不通 → 节点, 不赖内核 ══")
r, _s, _t = run(lambda ip, sni, n: "close")
check(is_(r, *EXI, "默认出口"), "全被关掉 → 代理出口: %s" % (r,))
r, _s, t = run(lambda ip, sni, n: "hang")
check(is_(r, *EXI) and t < 0.6 * 4 + 1.5, "全不回话 → 代理出口, 而且按时收手(%.1f 秒)" % t)
r, _s, _t = run(lambda ip, sni, n: "junk")
check(is_(r, *EXI), "回的不是 TLS(比如节点自己的报错页)→ 不算通")
r, _s, _t = run(lambda ip, sni, n: "close" if ip or n > 9 else "tls")
check(is_(r, *EXI), "报域名的前两轮通、第三轮不通 → 分不清, 归节点(要连续两轮才通知), 不赖内核")
cfg(pin="node2")
r, _s, _t = run(lambda ip, sni, n: "close")
check(is_(r, *EXI, "Telegram 专用"), "给 Telegram 单独指定过出口 → 说清断的是那个出口")
cfg(pin="node1")
r, _s, _t = run(lambda ip, sni, n: "close")
check(is_(r, *EXI, "默认出口"), "单独指定的就是默认出口 → 仍说默认出口")

print("══ 4. 不该报的 ══")
cfg()
r, _s, _t = run(lambda ip, sni, n: "close" if sni == G else "tls")
check(is_(r, *OK), "只有第一个网站不通 → 🟢")
r, _s, _t = run(lambda ip, sni, n: "close" if n <= 5 else "tls")
check(is_(r, *OK), "第一轮全不通、第二轮好了 → 🟢")
r, _s, _t = run(lambda ip, sni, n: "close" if n <= 9 else "tls")
check(is_(r, *OK), "前两轮全不通、第三轮好了 → 🟢")
STATE[0] = "inactive"
r, seen, _t = run()
check(r is None and not seen, "内核服务没在跑 → 不说话(「服务」那项会报), 也不发连接")
STATE[0] = "active"

print("══ 5. 没测成 → ℹ️(健康自检对 🟡 也发通知, 所以不能是 🟡)══")
for name, ch in (("没有本机入口", lambda c: c.pop("listeners")),
                 ("入口不是 mixed", lambda c: c["listeners"][0].update(type="http")),
                 ("没有反自环规则, 不知道网关地址", lambda c: c.update(rules=["MATCH,DIRECT"])),
                 ("rules 不是列表", lambda c: c.update(rules=5))):
    cfg(ch)
    r, seen, _t = run()
    check(is_(r, "info", "代理链路", "未测试") and not seen, name)
with open(checks.MIHOMO_CFG, "w", encoding="utf-8") as fh:
    fh.write("redir-port: 7893\nrules:\n  - MATCH,DIRECT\n")
check(is_(run()[0], "info", "代理链路", "未测试"), "配置是手写的 YAML(不是 JSON)")
checks.MIHOMO_CFG = os.path.join(WORK, "none")
check(is_(run()[0], "info", "代理链路", "未测试"), "配置文件不在")

print("══ 6. 口没开 ══")
s = socket.create_server(("127.0.0.1", 0))
FREE = s.getsockname()[1]
s.close()
cfg(port=FREE)
r, _s, _t = run()
check(is_(r, *KER, str(FREE), "Telegram 代理端口"), "本机入口没开 → 说入口没开, 不说节点断了: %s" % (r,))
cfg(lambda c: c.update({"redir-port": FREE}))
r, _s, _t = run()
check(is_(r, *KER, str(FREE), "手机无法使用代理"), "入口通, 但手机走的那个口没开 → 🔴")
E2 = Entry("127.0.0.2")
cfg(lambda c: c["listeners"][0].update(listen="127.0.0.2", port=E2.port))
r, _s, _t = run()
check(is_(r, *OK) and len(E2.seen) == 1, "入口只听某一个地址 → 连的是那个地址")

print("══ 7. 放在哪里跑 ══")
f = checks.check_proxy_path
check(f not in checks.ALL, "不在普通 doctor 里: 那里有 🔴, pdg update 会回滚, 而这一项取决于外面的节点")
check(f in checks.ALERT and f in checks.DEEP, "在每 10 分钟的健康自检与 doctor --deep 里")
check(checks.check_redirect in checks.ALERT, "手机流量的转发规则也在健康自检里(它丢了代理同样整片断)")

print("-" * 62)
print("test-proxy-path.py: 通过 %d, 失败 %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
