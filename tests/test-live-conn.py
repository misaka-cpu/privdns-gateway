#!/usr/bin/env python3
"""「活跃连接」与「实时日志」回归。

要守住:
  · 每个网站、每条连接写的出口与内核里真的一致; 断开的只是点的那些;
  · 日志里不出现节点地址、密码和手机的地址 —— 失败的原文里就带着节点地址;
  · 听日志时用户点了别的, 不把日志盖到他正看的页面上; 到点、点停、内核断了都会收尾;
  · 没人再点的页面会把网站名收起来;
  · 流量页两段各写清楚量的是什么, 数字一律先下载后上传。
"""
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
import mihomobin
import tmpguard

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "bot"))
TMP = tmpguard.mkdtemp(prefix="pdglive.")
PASS, FAIL = [0], [0]


def eq(name, got, want):
    good = got == want
    (PASS if good else FAIL)[0] += 1
    print(f"[OK]   {name}" if good else f"[FAIL] {name}: 实得 {got!r}, 应为 {want!r}")


os.environ.update(PDG_TX_FSROOT=TMP, PDG_LOCKFILE=TMP + "/pdg.lock")
spec = importlib.util.spec_from_file_location("pdg_bot", ROOT / "deploy/bot/pdg-bot.py")
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)
NF = bot._ruleset_name(bot.APP_LIST_URL % "netflix")
MODEL = {"outbounds": [{"tag": "jp", "type": "direct"}, {"tag": "us", "type": "socks", "server": "127.0.0.1", "server_port": 1, "username": "u", "password": "s3cret-pw"},
                       {"tag": "坏 节点", "type": "socks", "server": "127.0.0.1", "server_port": 2, "username": "u", "password": "s3cret-pw"},
                       {"tag": "grp", "type": "urltest", "outbounds": ["us"]}], "route": {"rules": [], "final": "jp"}}
bot.load = lambda: MODEL
bot._rs_meta = lambda: {"rs-x": {"label": "我的清单"}}
SCREEN, POSTS = {}, []


def post(method, p, *a):
    POSTS.append((method, p))
    if method == "editMessageText":
        if SCREEN.get(p["message_id"], (0,))[0] == p["text"]:
            return {"ok": False, "error_code": 400}
        SCREEN[p["message_id"]] = (p["text"], p["reply_markup"])
    return {"ok": True, "result": {"message_id": 9}}


bot.post = post
kbd = lambda kb: [b["callback_data"] for r in kb["inline_keyboard"] for b in r]


def tap(d, mid=9):
    bot.handle_cb(1, mid, d)
    return SCREEN[mid]


# ══ 1. 归成一个网站 / 日志一行怎么读 ═══════════════════════════════════════════
eq("同一个网站的域名合成一个", [bot._site(h) for h in ("rr3---sn-x.googlevideo.com", "x.com", "www.bbc.co.uk", "a.b.co.jp", "1.2.3.4", "2001:db8::1", "a.b.io")],
   ["googlevideo.com", "x.com", "bbc.co.uk", "b.co.jp", "1.2.3.4", "2001:db8::1", "b.io"])
NAMES = {NF: "Netflix", "rs-x": "我的清单"}


def one(level, s):
    buf = {}
    bot._klog_add(buf, json.dumps({"type": level, "payload": s}), "12:00:00", "jp", NAMES)
    return bot._klog_page(buf)[0].split("\n")[1]


SRC = "10.9.8.7:50000"
eq("日志: 直出写出口名, 默认出口", one("info", f"[TCP] {SRC} --> b.example.com:443 match Match using DIRECT"), "12:00:00 b.example.com → jp · 默认出口")
eq("日志: 故障组写选中的节点, 应用写名字", one("info", f"[TCP] {SRC} --> www.netflix.com:443 match RuleSet({NF}) using grp[us]"), "12:00:00 www.netflix.com → grp(us) · Netflix")
eq("日志: 自己的规则集写它的名字", one("info", f"[UDP] {SRC} --> c.example.com:443 match RuleSet(rs-x) using us"), "12:00:00 c.example.com → us · 我的清单")
eq("日志: Telegram 入口不写地址", one("info", f"[TCP] {SRC} --> 192.0.2.5:443 match InName(tg-proxy) using us"), "12:00:00 Telegram → us")
eq("日志: IPv6 目标", one("info", f"[TCP] {SRC} --> [2001:db8::1]:443 match Match using us"), "12:00:00 2001:db8::1 → us · 默认出口")
eq("日志: 名字像组的单个节点失败时不拆", one("warning", f"[TCP] dial HK[1] (match Match/) {SRC} --> d.example.com:443 error: EOF"), "12:00:00 ❌ d.example.com → HK[1] · 默认出口 · 被对端断开")
for err, want in (("192.0.2.9:8388 connect error: dial tcp 192.0.2.9:8388: connect: connection refused", "连接被拒绝"), ("dial tcp 192.0.2.9:8388: i/o timeout", "超时"),
                  ("192.0.2.9:8388 connect error: context deadline exceeded", "超时"), ("dns resolve failed: couldn't find ip", "域名解析失败"),
                  ("read tcp 10.0.0.1:1->192.0.2.9:8388: read: connection reset by peer", "被对端断开"), ("dial tcp 192.0.2.9:8388: connect: network is unreachable", "网络不通"),
                  ("node.example.net:443 password s3cret-pw rejected", "其它错误")):
    got = one("warning", f"[TCP] dial 坏 节点 (match DomainSuffix/e.example.com) {SRC} --> e.example.com:443 error: {err}")
    eq(f"日志: 失败说人话, 不带原文 —— {want}", got, f"12:00:00 ❌ e.example.com → 坏 节点 · 域名规则 · {want}")
buf = {}
for i in range(3):
    for h in ("a", "b"):
        bot._klog_add(buf, json.dumps({"payload": f"[TCP] dial us (match Match/) {SRC} --> {h}.example.com:443 error: EOF"}), f"12:00:0{i}", "jp", {})
eq("日志: 交错重试也合成一行计数, 写最后一次的时刻", bot._klog_page(buf)[0].split("\n")[1:3], [f"12:00:02 ❌ {h}.example.com → us · 默认出口 · 被对端断开 ×3" for h in "ab"])
for x in ("不是 json", "[]", '{"type":"info"}', '{"payload":"Start initial configuration in progress"}', '{"payload":null}', ""):
    try:
        bot._klog_add(buf, x, "12", "jp", {})
    except TypeError:
        eq("日志: 看不懂的行跳过", x, "跳过")
eq("日志: 看不懂的行跳过", len(buf), 2)
for i in range(300):
    bot._klog_add(buf, json.dumps({"payload": f"[TCP] {SRC} --> h{i}.example.com:443 match Match using us"}), "12:00:09", "jp", {})
page = bot._klog_page(buf)[0]
eq("日志: 记录有上限, 页面只列最近几种", (len(buf), page.count(" → us"), "h299." in page, "较早的 185 项未列出" in page), (200, bot.KLOG_SHOW, True, True))
eq("日志: 尖括号转义", "&lt;b&gt;" in one("info", f"[TCP] {SRC} --> <b>:443 match Match using us"), True)

# ══ 流量页: 两段各写清楚量的是什么, 一律先下载后上传 ════════════════════════════
keep = bot.clash_up, bot.clash_get, bot._vnstat
bot.clash_up = lambda: True
bot.clash_get = lambda path: {"downloadTotal": 3 * 1024 ** 2, "uploadTotal": 2048, "connections": [
    {"chains": ["jp"], "download": 5 * 1024, "upload": 7}, {"chains": ["jp"], "download": 1024, "upload": 1}, {"chains": ["us"], "download": 9, "upload": 1024}]}
bot._vnstat = lambda: "今日 ↓1 ↑2"
eq("流量页: 代理流量与整机流量", bot.traffic_text(), "📈 <b>代理流量(内核重启后清零)</b>\n累计 ↓3.0MB ↑2.0KB\n活跃连接 3\n"
   "• <b>jp</b>: 2条 ↓6.0KB ↑8B\n• <b>us</b>: 1条 ↓9B ↑1.0KB\n\n📊 <b>整机流量(网卡统计)</b>\n今日 ↓1 ↑2")
bot.clash_get = lambda path: 1 / 0
bot._vnstat = lambda: ""
eq("流量页: 内核读不到、网卡统计还没有数", bot.traffic_text(), "代理流量读取失败: division by zero\n\n📊 整机流量: 暂无统计数据")
bot.clash_up, bot.clash_get, bot._vnstat = keep

# ══ 2. 列表与断开(假的内核接口) ═══════════════════════════════════════════════
CONNS, KILLED, TICK = [], [], iter(range(60))


def conn(i, host, chains, rule="Match", payload="", inb="DEFAULT-REDIR", ip="192.0.2.1", start=None, down=1024):
    return {"id": i, "metadata": {"host": host, "destinationIP": ip, "sourceIP": "10.9.8.7", "inboundName": inb}, "chains": chains, "rule": rule, "rulePayload": payload,
            "start": start or f"2026-12-31T12:00:{next(TICK):02d}.123456789+08:00", "download": down}


def fake_del(path):
    KILLED.append(path)
    CONNS[:] = [] if path == "/connections" else [x for x in CONNS if not path.endswith("/" + x["id"])]


REAL_GET, REAL_DEL = bot.clash_get, bot.clash_del
bot.clash_get = lambda p: {"connections": CONNS or None} if p == "/connections" else {}
bot.clash_del = fake_del
eq("流量页有两个入口", kbd(bot.TRAFFIC_KB)[:2], ["conn", "klog"])
eq("没有连接: 照样打开, 不给「全部断开」", ("没有经过网关的连接" in tap("conn")[0], "conn:all" in kbd(SCREEN[9][1])), (True, False))
CONNS += [conn("id-1", "www.netflix.com", ["us", "grp"], "RuleSet", NF), conn("id-2", "rr1.googlevideo.com", ["DIRECT"]), conn("id-3", "rr2.googlevideo.com", ["DIRECT"]),
          conn("id-4", "", ["us"], "InName", "tg-proxy", inb="tg-proxy"), conn("id-5", "s.googlevideo.com", ["us"], "DomainSuffix", "s.googlevideo.com"), conn("id-6", "", ["DIRECT"], ip="192.0.2.77")]
text, kb = tap("conn")
eq("列表: 按网站与去向合成一行, 刚连上的在前", text.split("\n")[1:6],
   ["192.0.2.77 → jp · 1 条 · ↓1.0KB", "googlevideo.com → us · 1 条 · ↓1.0KB", "Telegram → us · 1 条 · ↓1.0KB", "googlevideo.com → jp · 2 条 · ↓2.0KB", "netflix.com → grp(us) · 1 条 · ↓1.0KB"])
label = {b["text"]: b["callback_data"] for r in kb["inline_keyboard"] for b in r}
eq("列表: 走两个出口的网站, 按钮上写明出口", [t for t in label if "googlevideo" in t], ["googlevideo.com · us", "googlevideo.com · jp"])
eq("按钮数据都放得下(64 字节)", max(len(x.encode()) for x in kbd(kb)) <= 64, True)
eq("手机的地址不上页面", "10.9.8.7" in text, False)
text, kb = tap(label["googlevideo.com · jp"])
eq("一个网站: 每条写全名与规则", [re.sub(r" · \d+ (秒|分钟|小时) · .*", "", x) for x in text.split("\n")[1:3]], ["1. rr2.googlevideo.com · 默认出口", "2. rr1.googlevideo.com · 默认出口"])
one_btn = [x for x in kbd(kb) if x.startswith("conn:x:")]
text, _ = tap(one_btn[1])
eq("断开一条: 只断点的那条, 留在这一页", (KILLED, [x["id"] for x in CONNS], text.startswith("✅ 已断开 1 条连接。"), "rr2." in text), (["/connections/id-2"], ["id-1", "id-3", "id-4", "id-5", "id-6"], True, True))
eq("再点同一条: 说没有了, 不再发断开", (tap(one_btn[1])[0].startswith("该连接已结束。"), len(KILLED)), (True, 1))
text, _ = tap(label["googlevideo.com · us"].replace(":s:", ":k:"))
eq("断开一个网站: 不碰同名走别的出口的", (KILLED[1:], "✅ 已断开 googlevideo.com 的 1 条连接。" in text, "googlevideo.com → jp" in text), (["/connections/id-5"], True, True))
eq("点已经没连接的网站: 回到列表, 不报错", tap(label["googlevideo.com · us"])[0].startswith("该目标当前没有连接。"), True)
text, kb = tap("conn:all")
eq("全部断开先问一句, 这时还没断", ("当前有 4 条连接，是否全部断开？" in text, len(CONNS), kbd(kb)[:2]), (True, 4, ["conn:all!", "conn"]))
eq("全部断开", (tap("conn:all!")[0].startswith("✅ 已断开 4 条连接。"), KILLED[-1], CONNS), (True, "/connections", []))
CONNS += [conn(f"n-{i}", f"h{i}.site{i}.com", ["us"]) for i in range(20)]
text, kb = tap("conn")
eq("太多时只列一页, 说明还有几个", (text.count(" → us"), "另有 8 个未列出" in text, len(text) < 4096), (12, True, True))
bot.clash_get = lambda p: (_ for _ in ()).throw(OSError("s3cret http://127.0.0.1:9090"))
text, kb = tap("conn")
eq("内核没在运行: 照实说, 不带异常正文", (text.startswith("无法连接内核(OSError)"), "s3cret" in text, kbd(kb)), (True, False, ["traffic", "menu"]))
bot.clash_get = lambda p: {"connections": CONNS} if p == "/connections" else {}

# 没人再点: 收起来; 点过: 不动
bot.LIVE_HIDE = 0.4
tap("conn", 20); tap("conn", 21); time.sleep(0.2); tap("menu", 21); at21 = SCREEN[21][0]; time.sleep(0.5)
eq("放着不管的页面收起网站名; 翻走的那条不动", (SCREEN[20][0], SCREEN[21][0] == at21), ("内容已收起，如需查看请重新打开。", True))
bot.LIVE_HIDE = 600

# ══ 3. 听日志: 到点 / 点停 / 翻走 / 内核断了 ═══════════════════════════════════
LS = socket.create_server(("127.0.0.1", 0))
HOOK = {}


def logsrv():
    while True:
        c, _ = LS.accept()
        threading.Thread(target=lambda c=c: HOOK["f"](c), daemon=True).start()


def feed(n, gap=0.1, close=False, status=b"200 OK"):
    def f(c):
        try:
            HOOK["req"] = c.recv(4096).decode()
            c.sendall(b"HTTP/1.0 " + status + b"\r\nX: y\r\n\r\n")
            for i in range(n):
                x = json.dumps({"type": "info", "payload": f"[TCP] {SRC} --> k{i}.example.com:443 match Match using us"}).encode() + b"\n"
                c.sendall(x[:20]); time.sleep(gap); c.sendall(x[20:])           # 一行拆成两截到
            if close:
                c.close()
            else:
                c.recv(1); HOOK["gone"] = True
        except OSError:
            HOOK["gone"] = True
    HOOK.clear(); HOOK["f"] = f


threading.Thread(target=logsrv, daemon=True).start()
bot.CLASH = "http://127.0.0.1:%d" % LS.getsockname()[1]
bot._clash_secret = lambda: "sk"
bot.KLOG_SECS, bot.KLOG_EVERY = 2.6, 0.5
wait = lambda f, t=6: next((True for _ in range(int(t * 50)) if f() or time.sleep(0.02)), False)
feed(5); POSTS.clear()
text, kb = tap("klog", 30)
eq("开始听: 写着还听多久, 有停的按钮", ("剩余" in text, kbd(kb)[0]), (True, "klog:stop"))
eq("到点自己停", (wait(lambda: "已停止" in SCREEN[30][0]), [f"k{i}." in SCREEN[30][0] for i in range(5)], kbd(SCREEN[30][1])[0]), (True, [True] * 5, "klog"))
eq("中途改过几次消息, 不刷屏", 3 <= sum(1 for m, _ in POSTS if m == "editMessageText") <= 7, True)
eq("带着面板的密钥, 收完就断开", ("Authorization: Bearer sk" in HOOK["req"], wait(lambda: HOOK.get("gone")), bot._klog_run), (True, True, {}))
feed(3); tap("klog", 31); time.sleep(1.2); text, _ = tap("klog:stop", 31)
eq("点停: 马上停, 听到的留着", ("已停止" in text, "k2." in text, wait(lambda: HOOK.get("gone"), 2), SCREEN[31][0] == text), (True, True, True, True))
feed(30, 0.05); tap("klog", 32); time.sleep(0.8); menu = tap("menu", 32)[0]; time.sleep(2.2)
eq("听到一半翻走: 不盖用户正看的页面, 也不再听", (SCREEN[32][0] == menu, HOOK.get("gone"), bot._klog_run), (True, True, {}))
slow = {"on": True}


def late(method, p, *a):                       # 正在改消息的那一下, 用户点了别的: 迟到的日志盖上去之后要把他那页补回来
    if slow["on"] and method == "editMessageText" and "实时日志" in p["text"] and threading.current_thread() is not threading.main_thread():
        slow["on"] = False
        slow["menu"] = None
        slow["go"].set(); slow["done"].wait(3)
    return post(method, p, *a)


slow.update(go=threading.Event(), done=threading.Event())
bot.post = late
feed(30, 0.05); tap("klog", 33); slow["go"].wait(3); menu = tap("menu", 33)[0]; slow["done"].set()
eq("改到一半翻走: 迟到的日志盖上去后, 补回用户那页", (wait(lambda: any("实时日志" in p["text"] for m, p in POSTS[-3:] if m == "editMessageText")), wait(lambda: SCREEN[33][0] == menu and not bot._klog_run)), (True, True))
bot.post = post
feed(2, close=True); tap("klog", 34)
eq("内核中途断了: 照实说, 听到的留着", (wait(lambda: SCREEN[34][0].startswith("与内核的连接已断开")), "k1." in SCREEN[34][0]), (True, True))
feed(0, status=b"401 Unauthorized"); tap("klog", 35)
eq("内核不让听: 不当成「没有连接」", wait(lambda: SCREEN[35][0].startswith("与内核的连接已断开")), True)
feed(0); tap("klog", 36)
eq("什么都没听到: 照实说", (wait(lambda: "期间没有新连接" in SCREEN[36][0]), "已停止" in SCREEN[36][0]), (True, True))
feed(40, 0.05); tap("klog", 37); time.sleep(0.3); tap("klog", 38); time.sleep(3.2)
eq("同时只听一份: 后开的接着听, 先开的不再改", ("已停止" in SCREEN[38][0], "k39." in SCREEN[38][0], "剩余" in SCREEN[37][0]), (True, True, True))

# ══ 4. 真内核: 用项目自己渲染的配置 ═════════════════════════════════════════════
KERN = mihomobin.require(lambda m: eq(m, 1, 1), lambda m: eq(m, 0, 1), lambda m: print("[SKIP] " + m))
if KERN:
    import sb2mihomo

    def port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0)); return s.getsockname()[1]
    web = socket.create_server(("127.0.0.1", 0)); WP = web.getsockname()[1]; HELD = []

    def exit_srv(ls):                          # 假出口: 收下 SOCKS5, 连上就一直挂着
        while True:
            c, _ = ls.accept()

            def h(c):
                try:
                    r = c.makefile("rb").read; f = r
                    f(f(2)[1]); c.sendall(b"\x05\x02"); f(1); f(f(1)[0]); f(f(1)[0]); c.sendall(b"\x01\x00")
                    a = f(4)[3]; f(f(1)[0] if a == 3 else 4); f(2); c.sendall(b"\x05\0\0\x01\0\0\0\0\0\0"); c.sendall(b"x" * 2048); HELD.append(c)
                except OSError:
                    pass
            threading.Thread(target=h, args=(c,), daemon=True).start()
    ex = socket.create_server(("127.0.0.1", 0)); threading.Thread(target=exit_srv, args=(ex,), daemon=True).start()

    def web_srv():
        while True:
            c, _ = web.accept(); c.sendall(b"y" * 1024); HELD.append(c)
    threading.Thread(target=web_srv, daemon=True).start()
    dead, api, mix, tg, redir = (port() for _ in range(5))
    MODEL["outbounds"][1]["server_port"] = ex.getsockname()[1]; MODEL["outbounds"][2]["server_port"] = dead
    MODEL["inbounds"] = [{"type": "mixed", "tag": bot.TG_INBOUND, "listen": "127.0.0.1", "listen_port": tg}]
    MODEL["route"]["rules"] = [{"inbound": [bot.TG_INBOUND], "outbound": "us"}, {"domain_suffix": ["a.example.com"], "outbound": "grp"}, {"domain": ["c.example.com"], "outbound": "坏 节点"}]
    cfg = sb2mihomo.singbox_to_mihomo(MODEL, redir_port=redir, controller=f"127.0.0.1:{api}", secret="sk")
    cfg = cfg[0] if isinstance(cfg, tuple) else cfg
    cfg.update({"mixed-port": mix, "hosts": {"b.example.com": "127.0.0.1"}})
    d = Path(TMP, "k"); d.mkdir(); (d / "config.yaml").write_text(json.dumps(cfg))
    p = subprocess.Popen([KERN, "-d", str(d), "-f", str(d / "config.yaml")], stdout=open(TMP + "/k.log", "w"), stderr=subprocess.STDOUT)
    bot.CLASH = f"http://127.0.0.1:{api}"; bot.clash_get, bot.clash_del = REAL_GET, REAL_DEL
    bot.KLOG_SECS, bot.KLOG_EVERY = 5, 1
    try:
        eq("真内核起来了", wait(bot.clash_up, 10), True)

        def client(host, via=mix, prt=None):
            s = socket.create_connection(("127.0.0.1", via)); s.sendall(f"CONNECT {host}:{prt or WP} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode()); s.settimeout(0.6)
            try:
                s.recv(200)
            except OSError:
                pass
            return s
        tap("klog", 40); time.sleep(0.5)
        up = lambda n: wait(lambda: len(bot.clash_get("/connections")["connections"] or []) == n)      # 内核先回应再去连出口
        C = [client("www.a.example.com")]; up(1)
        C += [client("cdn.a.example.com"), client("b.example.com"), client("192.0.2.5", tg), client("c.example.com")]
        eq("真内核: 四条都建好了", up(4), True)
        text, kb = tap("conn", 41)
        eq("真内核: 每个网站的出口都对", sorted(re.sub(r" · ↓.*", "", x) for x in text.split("\n") if " 条 · " in x),
           sorted(["Telegram → us · 1 条", "example.com → grp(us) · 2 条", "example.com → jp · 1 条"]))
        key = next(b["callback_data"] for r in kb["inline_keyboard"] for b in r if b["text"] == "example.com · grp(us)")
        text, kb = tap(key, 41)
        eq("真内核: 每条的规则", [re.search(r"\d\. (\S+) · (\S+)", x).groups() for x in text.split("\n")[1:3]], [("cdn.a.example.com", "域名规则"), ("www.a.example.com", "域名规则")])
        tap([x for x in kbd(kb) if x.startswith("conn:x:")][1], 41)

        def alive(s):
            s.settimeout(0.3)
            try:
                while True:
                    if not s.recv(65536):
                        return False
            except TimeoutError:
                return True
            except OSError:
                return False
        eq("真内核: 只断了点的那条", [alive(s) for s in C[:4]], [False, True, True, True])
        tap("conn:all!", 41)
        eq("真内核: 全部断开", [alive(s) for s in C[:4]], [False] * 4)
        eq("真内核: 日志到点停", wait(lambda: "已停止" in SCREEN[40][0], 9), True)
        log = SCREEN[40][0]
        eq("真内核: 日志里去向与规则都对", [w in log for w in ("www.a.example.com → grp(us) · 域名规则", "b.example.com → jp · 默认出口", "Telegram → us", "❌ c.example.com → 坏 节点 · 域名规则 · 连接被拒绝")], [True] * 4)
        eq("真内核: 日志与列表里都没有节点地址、密码", [w for w in ("127.0.0.1", "s3cret", str(dead)) if any(w in x[0] for x in SCREEN.values())], [])
        eq("真内核: 没让内核自己多写日志", any("-->" in x and "using" in x for x in open(TMP + "/k.log", encoding="utf-8")), False)
        p.terminate(); p.wait()
        eq("真内核停了: 两页都照实说", (tap("conn", 41)[0].startswith("无法连接内核"), (tap("klog", 42), wait(lambda: SCREEN[42][0].startswith("与内核的连接已断开")))[1]), (True, True))
    finally:
        p.kill(); p.wait()

print(f"\n通过 {PASS[0]}, 失败 {FAIL[0]}")
sys.stdout.flush()
os._exit(1 if FAIL[0] else 0)
