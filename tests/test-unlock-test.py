#!/usr/bin/env python3
"""「解锁测试」回归。

要守住:
  · 只认看得懂的回应: 说不支持要有依据, 没见过的内容一律「无法判断」;
  · 每个出口的结果真的是从那个出口来的(真内核 + 两个假出口, 各回各的地区);
  · 一个出口慢或不通, 不拖累别的; 测完不留进程、不留临时目录; 节点密码不落盘;
  · 每个服务一个图标; 没测成要说没测成, 不能写成「无法连接」。
"""
import gzip
import importlib.util
import json
import os
import re
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
import mihomobin
import tmpguard

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "bot"))
TMP = tmpguard.mkdtemp(prefix="pdgunlock.")
import unlocktest as ut      # noqa: E402
PASS, FAIL = [0], [0]


def eq(name, got, want):
    good = got == want
    (PASS if good else FAIL)[0] += 1
    print(f"[OK]   {name}" if good else f"[FAIL] {name}: 实得 {got!r}, 应为 {want!r}")


# ══ 1. 判断表: 真页面里截下来的样子 + 不支持 / 认不出的样子 ═════════════════════════
P = ut.Page
REAL_GET = ut._get


def judge(key, pages):
    """pages: {网址里的一段: Page 或 OSError}; 没列出的网址当成连不上。"""
    def get(port, url, hops=3):
        for k, v in pages.items():
            if k in url:
                if isinstance(v, Exception):
                    raise v
                return v
        raise OSError("没列")
    ut._get = get
    try:
        return ut._one({s[0]: s[4] for s in ut.SITES}[key], 0)
    finally:
        ut._get = REAL_GET


def pg(status, text="", url="https://x/"):
    return P(status, url, text)


TW, HK = pg(200, "h=x\nloc=TW\ncolo=TPE\n"), pg(200, "h=x\nloc=HK\ncolo=HKG\n")
CF = pg(403, "<title>Just a moment...</title>")
NF = "https://www.netflix.com/%stitle/81280792"
for name, key, pages, want in (
    ("ChatGPT 支持", "chatgpt", {"cookie_requirements": pg(200, '{"cookie_consent_required": false}'), "trace": TW}, ("支持", "TW")),
    ("ChatGPT 不支持", "chatgpt", {"cookie_requirements": pg(403, '{"error":{"code":"unsupported_country_region_territory"}}'), "trace": HK}, ("不支持", "HK")),
    ("ChatGPT 被要求人机验证: 无法判断", "chatgpt", {"cookie_requirements": CF, "trace": TW}, ("无法判断", "TW")),
    ("ChatGPT 问不到地区: 结论照给", "chatgpt", {"cookie_requirements": pg(200, '{"cookie_consent_required": true}')}, ("支持", "")),
    ("ChatGPT 接口没挡、地区不在官方名单里: 不支持", "chatgpt", {"cookie_requirements": pg(200, '{"cookie_consent_required": false}'), "trace": HK}, ("不支持", "HK")),
    ("Claude 接口没挡、地区不在官方名单里: 不支持", "claude", {"v1/models": pg(401, '{"error":{"type":"authentication_error"}}'), "trace": HK}, ("不支持", "HK")),
    ("Claude 支持", "claude", {"v1/models": pg(401, '{"error":{"type":"authentication_error"}}'), "trace": TW}, ("支持", "TW")),
    ("Claude 不支持", "claude", {"v1/models": pg(403, '{"error":{"type":"forbidden","message":"Request not allowed"}}'), "trace": HK}, ("不支持", "HK")),
    ("Claude 被要求人机验证: 无法判断", "claude", {"v1/models": CF, "trace": TW}, ("无法判断", "TW")),
    ("Gemini 支持", "gemini", {"gemini": pg(200, 'x,2,1,200,"HKG",y')}, ("支持", "HKG")),
    ("Gemini 不支持", "gemini", {"gemini": pg(200, 'x,2,1,200,"CHN",y')}, ("不支持", "CHN")),
    ("Gemini 页面里没有地区: 无法判断", "gemini", {"gemini": pg(200, "<title>Gemini</title>")}, ("无法判断", "")),
    ("YouTube Premium 支持", "youtube", {"premium": pg(200, '"INNERTUBE_CONTEXT_GL":"HK" Ad-free')}, ("支持", "HK")),
    ("YouTube Premium 不支持", "youtube", {"premium": pg(200, '"GL":"CN" YouTube Premium is not available in your country ad-free')}, ("不支持", "CN")),
    ("YouTube Premium 认不出: 无法判断", "youtube", {"premium": pg(200, '"GL":"HK" 同意 cookie')}, ("无法判断", "HK")),
    ("Netflix 支持", "netflix", {"81280792": pg(200, url=NF % "hk-en/")}, ("支持", "HK")),
    ("Netflix 第一部没有、第二部有: 支持", "netflix", {"81280792": pg(404, url=NF % "jp/"), "70143836": pg(200, url=NF % "jp/")}, ("支持", "JP")),
    ("Netflix 不带地区前缀 = 美区", "netflix", {"81280792": pg(200, url=NF % "")}, ("支持", "US")),
    ("Netflix 仅自制剧", "netflix", {"81280792": pg(404, url=NF % "sg/"), "70143836": pg(404, url=NF % "sg/")}, ("仅自制剧", "SG")),
    ("Netflix 不支持", "netflix", {"81280792": pg(403), "70143836": pg(403)}, ("不支持", "")),
    ("Netflix 出别的状态: 无法判断", "netflix", {"81280792": pg(500), "70143836": pg(404)}, ("无法判断", "")),
    ("Disney+ 支持", "disney", {"disneyplus": pg(200, '"location":"HK","pageId":"welcome"', "https://www.disneyplus.com/")}, ("支持", "HK")),
    ("Disney+ 不支持", "disney", {"disneyplus": pg(200, '"location":"VN","pageId":"unavailable"', "https://www.disneyplus.com/welcome/unavailable")}, ("不支持", "VN")),
    ("Disney+ 认不出: 无法判断", "disney", {"disneyplus": pg(200, "<html>", "https://www.disneyplus.com/")}, ("无法判断", "")),
    ("Prime Video 支持", "prime", {"primevideo": pg(200, '"currentTerritory":"HK"')}, ("支持", "HK")),
    ("Prime Video 不支持", "prime", {"primevideo": pg(200, '"isServiceRestricted":true,"currentTerritory":"CN"')}, ("不支持", "CN")),
    ("Prime Video 认不出: 无法判断", "prime", {"primevideo": pg(200, "<html>")}, ("无法判断", "")),
    ("Spotify 支持", "spotify", {"spclient": pg(200, '{"status":130,"country":"HK","is_country_launched":true}')}, ("支持", "HK")),
    ("Spotify 不支持", "spotify", {"spclient": pg(200, '{"status":120,"country":"CN","is_country_launched":false}')}, ("不支持", "CN")),
    ("Spotify 回的不是 JSON: 无法判断", "spotify", {"spclient": pg(502, "<html>")}, ("无法判断", "")),
    ("TikTok 支持", "tiktok", {"tiktok": pg(200, '"region":"JP"', "https://www.tiktok.com/")}, ("支持", "JP")),
    ("TikTok 不支持", "tiktok", {"tiktok": pg(200, '"region":"HK"', "https://www.tiktok.com/hk/notfound")}, ("不支持", "HK")),
    ("TikTok 认不出: 无法判断", "tiktok", {"tiktok": pg(200, "<html>", "https://www.tiktok.com/")}, ("无法判断", "")),
):
    eq(name, judge(key, pages), want)
eq("每个服务: 连不上就说连不上", {judge(s[0], {}) for s in ut.SITES}, {("无法连接", "")})

# ══ 2. 真内核 + 两个假出口: 结果真的来自那个出口 ═══════════════════════════════════
KERN = mihomobin.require(lambda m: eq(m, 1, 1), lambda m: eq(m, 0, 1), lambda m: print("[SKIP] " + m))
if KERN:
    B = os.path.join(TMP, "bin")
    os.makedirs(B)
    os.symlink(KERN, B + "/mihomo")
    os.environ["PATH"] = B + ":" + os.environ["PATH"]
    HOSTS = ["www.netflix.com", "api.anthropic.com", "claude.ai", "gemini.google.com", "www.tiktok.com"]

    def ossl(*a):
        subprocess.run(["openssl", *a], cwd=TMP, check=True, capture_output=True)

    ossl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt", "-days", "2", "-subj", "/CN=t",
         "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    ossl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "s.key", "-out", "s.csr", "-subj", "/CN=s")
    Path(TMP, "ext").write_text("subjectAltName=" + ",".join("DNS:" + h for h in HOSTS) + "\nbasicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
    ossl("x509", "-req", "-in", "s.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-days", "2", "-extfile", "ext", "-out", "s.crt")
    os.environ["SSL_CERT_FILE"] = TMP + "/ca.crt"
    SRV = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    SRV.load_cert_chain(TMP + "/s.crt", TMP + "/s.key")
    SEEN, DISK = [], []

    def answer(exit_name, host, path):
        """→ (状态, 头, 正文)。hk 与 us 两个出口对同一个服务回不同的东西。"""
        at = {"hk": "HK", "us": "US"}[exit_name]
        if host == "www.netflix.com":
            if exit_name == "hk" and not path.startswith("/hk-en/"):
                return 301, {"Location": "https://www.netflix.com/hk-en" + path}, b""
            return (200 if exit_name == "hk" else 404), {}, b"ok"
        if path == "/cdn-cgi/trace":
            return 200, {}, f"h=x\nloc={at}\n".encode()
        if host == "api.anthropic.com":
            return (401, {}, b'{"error":{"type":"authentication_error"}}') if exit_name == "us" else (403, {}, b'{"error":{"message":"Request not allowed"}}')
        if host == "gemini.google.com":          # 压缩过的大页面
            return 200, {"Content-Encoding": "gzip"}, gzip.compress(b"z" * 400000 + (',2,1,200,"%s"' % {"hk": "HKG", "us": "USA"}[exit_name]).encode())
        return 200, {}, b"?"

    class Exit(socketserver.StreamRequestHandler):
        """假出口: 要账号密码的 SOCKS5, 自己冒充目标网站。"""
        def handle(self):
            r = self.rfile.read
            n = r(2)[1]; r(n); self.wfile.write(b"\x05\x02")
            r(1); u = r(r(1)[0]); w = r(r(1)[0])
            self.wfile.write(b"\x01" + (b"\x00" if (u, w) == (b"u", b"s3cret-pw") else b"\x01"))
            h = r(4)
            host = r(r(1)[0]).decode() if h[3] == 3 else "按 IP:" + socket.inet_ntoa(r(4))
            r(2); self.wfile.write(b"\x05\x00\x00\x01\0\0\0\0\0\0")
            SEEN.append((self.server.name, host))
            try:
                t = SRV.wrap_socket(self.connection, server_side=True)
                req = t.recv(65536).decode("latin-1")
                if host == "www.tiktok.com" and self.server.name == "hk":     # 磨蹭 3 秒才跳转, 跳过去之后一直不回
                    if req.startswith("GET /x "):
                        time.sleep(20)
                    time.sleep(3)
                    t.sendall(b"HTTP/1.1 302 X\r\nLocation: /x\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"); t.close(); return
                if host == "www.tiktok.com":     # 每 0.2 秒吐一个字节: 单次读永远不超时
                    t.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 9999\r\n\r\n")
                    for _ in range(100):
                        t.sendall(b"x"); time.sleep(0.2)
                st, hd, body = answer(self.server.name, host, req.split(" ")[1])
                t.sendall((f"HTTP/1.1 {st} X\r\nContent-Length: {len(body)}\r\nConnection: close\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hd.items()) + "\r\n").encode() + body)
                t.close()
            except OSError:
                pass

    class S(socketserver.ThreadingTCPServer):
        daemon_threads = True

    proxies = []
    for x in ("hk", "us"):
        s = S(("127.0.0.1", 0), Exit)
        s.name = x
        threading.Thread(target=s.serve_forever, daemon=True).start()
        proxies.append({"name": x, "type": "socks5", "server": "127.0.0.1", "port": s.server_address[1], "username": "u", "password": "s3cret-pw"})
    proxies.append({"name": "dead", "type": "socks5", "server": "127.0.0.1", "port": 9})
    LIVE = {"proxies": proxies, "secret": "管理口密钥", "listeners": [{"name": "tg", "type": "mixed", "port": 1}]}
    work = os.path.join(TMP, "work")
    os.makedirs(work)
    ut.tempfile.tempdir = work
    ut.WAIT = 4
    real_popen, sent, pids = subprocess.Popen, [], []

    def popen(cmd, **k):
        p = real_popen(cmd, **k)
        pids.append(p.pid)
        w = p.stdin.write
        p.stdin = type("W", (), {"write": lambda self, b, w=w: (sent.append(b), w(b))[1], "close": lambda self, c=p.stdin.close: c()})()

        def look():                              # 跑着的时候看盘上有没有密码
            time.sleep(1)
            fs = [os.path.join(d, f) for d, _s, ff in os.walk(work) for f in ff]
            DISK.append((bool(os.listdir(work)), [f for f in fs if b"s3cret-pw" in Path(f).read_bytes()]))
        threading.Thread(target=look, daemon=True).start()
        return p
    ut.subprocess.Popen = popen
    t0 = time.monotonic()
    got = ut.run([(k, x) for k in ("netflix", "claude", "gemini", "tiktok") for x in ("hk", "us", "dead")], LIVE)
    took = time.monotonic() - t0
    ut.subprocess.Popen = real_popen
    eq("真内核: 同一个服务, 两个出口各是各的结果", {k: v for k, v in got.items() if k[1] != "dead" and k[0] != "tiktok"},
       {("netflix", "hk"): ("支持", "HK"), ("netflix", "us"): ("仅自制剧", "US"), ("claude", "hk"): ("不支持", "HK"),
        ("claude", "us"): ("支持", "US"), ("gemini", "hk"): ("支持", "HKG"), ("gemini", "us"): ("支持", "USA")})
    eq("真内核: 不通的出口写连不上", {v for k, v in got.items() if k[1] == "dead"}, {("无法连接", "")})
    eq("真内核: 磨蹭着跳转再不回的、一点一点慢吐的, 到时限算连不上", {got[("tiktok", x)] for x in ("hk", "us")}, {("无法连接", "")})
    eq("真内核: 慢的不拖累别的, 跳转也不重新计时, 总时长约一个时限", took < ut.WAIT + 2.5, True)
    eq("真内核: 域名原样交给出口去解析", [h for _x, h in SEEN if h.startswith("按 IP")], [])
    cfg = json.loads(sent[0])
    eq("临时内核: 只听本机、不带管理口和别的入口", ({x["listen"] for x in cfg["listeners"]}, sorted(cfg), cfg["allow-lan"]),
       ({"127.0.0.1"}, ["allow-lan", "listeners", "log-level", "mode", "proxies", "rules"], False))
    eq("临时内核: 节点密码没落盘", DISK, [(True, [])])
    sent.clear()
    ut.subprocess.Popen = popen
    dns = {"enable": True, "ipv6": True, "enhanced-mode": "normal", "nameserver": ["system"],
           "nameserver-policy": {"+.netflix.com": "udp://127.0.0.1:53"}}
    ut.run([("claude", "us")], {**LIVE, "dns": dns})
    ut.subprocess.Popen = real_popen
    eq("WDA 开着: 临时内核照正在用的内核那样解析", json.loads(sent[0]).get("dns"), dns)
    eq("测完: 临时目录收干净, 进程不在了", (os.listdir(work), os.path.exists(f"/proc/{pids[0]}")), ([], False))
    eq("内核里没有的出口: 无法判断, 不说成连不上; 别的照测", ut.run([("claude", "没有的"), ("claude", "us")], LIVE),
       {("claude", "没有的"): ("无法判断", ""), ("claude", "us"): ("支持", "US")})
    os.unlink(B + "/mihomo")
    Path(B, "mihomo").write_text("#!/bin/sh\ncat > /dev/null\nexit 1\n")      # 收完配置再退, 不然走的是「未接受配置」那条
    os.chmod(B + "/mihomo", 0o755)
    try:
        ut.run([("claude", "hk")], LIVE)
        r = "没报"
    except RuntimeError:
        r = "报了"
    eq("临时内核起不来: 报没测成, 不说成连不上; 不留目录", (r, os.listdir(work)), ("报了", []))

# ══ 3. Bot 页面 ══════════════════════════════════════════════════════════════════
os.environ.update(PDG_TX_FSROOT=TMP, PDG_LOCKFILE=TMP + "/pdg.lock")
spec = importlib.util.spec_from_file_location("pdg_bot", ROOT / "deploy/bot/pdg-bot.py")
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)
MODEL = {"outbounds": [{"tag": "jp", "type": "direct"}, {"tag": "hk", "type": "shadowsocks"}, {"tag": "us", "type": "shadowsocks"},
                       {"tag": "grp", "type": "urltest", "outbounds": ["hk", "us"]}], "route": {"rules": [], "final": "jp"}}
ROUTE = {"chatgpt.com": "us", "www.netflix.com": "grp"}
bot.load = lambda: MODEL
bot._singbox_route = lambda h: (ROUTE.get(h, "jp"), "x")
bot.clash_get = lambda p: {"now": "hk"} if p == "/proxies/grp" else {}
bot.MIHOMO_CFG = TMP + "/live.json"
Path(bot.MIHOMO_CFG).write_text(json.dumps({"proxies": [{"name": "hk"}, {"name": "us"}]}))
said, jobs = [], []
bot.edit = lambda chat, mid, text, kb=None: said.append((text, kb))
bot.run_bg = lambda chat, fn: fn()
ANS = {("netflix", "hk"): ("支持", "HK"), ("netflix", "us"): ("仅自制剧", "US"), ("netflix", "DIRECT"): ("无法连接", "")}


def fake(js, live):
    jobs.append(js)
    return {j: ANS.get(j, ("支持", "JP")) for j in js}


ut.run = fake


def tap(d):
    said.clear()
    jobs.clear()
    bot.handle_cb(1, 9, d)
    return said[-1]


text, kb = tap("ulk")
eq("打开页面: 全部待检测, 不自己开测", (text.count("待检测"), jobs), (len(ut.SITES), []))
eq("按钮: 测试全部 + 每个服务一个", [b["callback_data"] for r in kb["inline_keyboard"] for b in r][:1 + len(ut.SITES)], ["ulk:all"] + ["ulk:" + s[0] for s in ut.SITES])
text, kb = tap("ulk:all")
eq("测试全部: 每个服务只按现在走的出口测一次", jobs[0], [(s[0], {"chatgpt": "us", "netflix": "hk"}.get(s[0], "DIRECT")) for s in ut.SITES])
AT = re.compile(r" \d\d:\d\d$")
lines = [AT.sub(" 时刻", x) for x in text.split("\n")]
eq("测试全部: 写结果、地区、出口; 故障组写明此刻选中的成员",
   ("🤖 ChatGPT: 支持 · JP(us) 时刻" in lines, "🎬 Netflix: 支持 · HK(grp → hk) 时刻" in lines, "✴️ Claude: 支持 · JP(jp) 时刻" in lines, "待检测" in text), (True, True, True, False))
eq("再打开页面: 上次的结果还在", "Netflix: 支持 · HK(grp → hk)" in tap("ulk")[0], True)
text, kb = tap("ulk:netflix")
eq("单个服务: 每个出口测一次, 现在走的排第一", jobs[0], [("netflix", "hk"), ("netflix", "DIRECT"), ("netflix", "us")])
eq("单个服务: 并排写出来", text.split("\n")[1:4], ["hk: 支持 · HK(当前出口)", "jp: 无法连接", "us: 仅自制剧 · US"])
eq("单个服务: 能直接去选出口", [b["callback_data"] for r in kb["inline_keyboard"] for b in r], ["ulk:netflix", "appk:netflix", "ulk"])


def line(name):
    """重开列表页, 取这个服务那一行(时刻抹平)。"""
    return next(AT.sub(" 时刻", x.partition(" ")[2]) for x in tap("ulk")[0].split("\n") if x.partition(" ")[2].startswith(name))


ROUTE["www.netflix.com"] = "us"
eq("换了出口: 新出口测过, 列表直接显示新出口的结果", line("Netflix"), "Netflix: 仅自制剧 · US(us) 时刻")
ROUTE["chatgpt.com"] = "hk"
eq("换了出口: 新出口没测过就是待检测, 不拿旧出口的结果顶着", (line("ChatGPT"), jobs), ("ChatGPT: 待检测(hk)", []))
ROUTE["chatgpt.com"] = "us"
eq("换回来: 之前的结果还在", line("ChatGPT"), "ChatGPT: 支持 · JP(us) 时刻")
ROUTE["www.netflix.com"] = "grp"
bot.clash_get = lambda p: {"now": "us"}
eq("故障组自己换了成员: 跟着换", line("Netflix"), "Netflix: 仅自制剧 · US(grp → us) 时刻")
bot.clash_get = lambda p: (_ for _ in ()).throw(OSError("没在运行"))
eq("内核没在运行: 页面照样打开", line("Netflix"), "Netflix: 待检测(grp)")
bot.clash_get = lambda p: {"now": "hk"}
MODEL["outbounds"][1]["server"] = "192.0.2.9"
eq("同名出口换了节点: 不沿用旧节点的结果", line("Netflix"), "Netflix: 待检测(grp → hk)")
del MODEL["outbounds"][1]["server"]
real_wda = bot._wda_on
bot._wda_on = lambda c=None: True
eq("开了 WDA: 直出要重新测, 走别的出口的不受影响", (line("Claude"), line("ChatGPT")), ("Claude: 待检测(jp)", "ChatGPT: 支持 · JP(us) 时刻"))
bot._wda_on = real_wda
eq("关掉 WDA: 关着时测的结果还在", line("Claude"), "Claude: 支持 · JP(jp) 时刻")
real_now = bot.time.strftime
bot.time.strftime = lambda f, *a: "00-00" if f == "%m-%d" else real_now(f, *a)      # 假的「今天」要用日历上没有的日子, 写真日期那一天跑就会红
eq("隔天再看: 写日期, 不写时刻", re.sub(r"\d\d-\d\d$", "日期", tap("ulk")[0].split("\n")[1]), "🤖 ChatGPT: 支持 · JP(us) 日期")
bot.time.strftime = real_now
eq("没有对应应用的服务: 不给选出口按钮", [b["callback_data"] for r in tap("ulk:prime")[1]["inline_keyboard"] for b in r], ["ulk:prime", "ulk"])
eq("去选出口的按钮都对得上应用", {s[3] for s in ut.SITES if s[3]} <= {a[0] for a in bot.APPS}, True)
ICON = {s[0]: s[5] for s in ut.SITES}
eq("图标: 每个服务一个, 互不相同, 都是普通表情", (len(set(ICON.values())), [k for k, v in ICON.items() if not re.fullmatch("[\u2600-\u27bf\u25b6\U0001f000-\U0001faff]\ufe0f?", v)]), (len(ut.SITES), []))
text, kb = tap("ulk")
eq("列表: 每行以自己的图标开头", [s[0] for s in ut.SITES if f"\n{s[5]} {s[1]}: " not in text], [])
eq("按钮: 图标加名字, YouTube 写短名", [b["text"] for r in kb["inline_keyboard"] for b in r][1:1 + len(ut.SITES)],
   [f"{ICON[s[0]]} {'YouTube' if s[0] == 'youtube' else s[1]}" for s in ut.SITES])
eq("单个服务的页面: 标题带它的图标", tap("ulk:netflix")[0].startswith(ICON["netflix"] + " <b>Netflix</b>"), True)
eq("分流管理里的按钮带图标", [b["text"] for r in bot._nav("rule")[1]["inline_keyboard"] for b in r if b.get("callback_data") == "ulk"], ["🔓 解锁测试"])
ut.run = lambda js, live: (_ for _ in ()).throw(RuntimeError("s3cret"))
before = dict(bot._unlock_last)
text, _ = tap("ulk:all")
eq("没测成: 说没测成, 不带异常正文, 旧结果不动", (text.startswith("测试未完成"), "s3cret" in text, bot._unlock_last == before), (True, False, True))
eq("不认识的服务: 不测", (tap("ulk:没这个")[0][:5], jobs), ("服务不存在", []))

print(f"\n通过 {PASS[0]}, 失败 {FAIL[0]}")
sys.exit(1 if FAIL[0] else 0)
