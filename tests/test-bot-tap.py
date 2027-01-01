#!/usr/bin/env python3
"""点一下按钮之后: 少跑冤枉路, 不露标签, 时刻按北京时间。

要守住:
  · 内容没变时点「刷新」: 只发一次, 页面还是原样, 不露出 <b>, 也不冒出一条新消息;
  · 真的是 HTML 写错、消息被删掉时, 原来的退路都还在;
  · 停转圈接着用上一条连接; 空太久的、被对面关掉的不影响这一次; 一次卡住不拖住下一次;
  · 要等一两秒的设置, 点下去先说「正在设置」;
  · 日志和「测于」的时刻与服务器设的时区无关;
  · 停一会儿再点: 到 Telegram 的每条连接都开着保活, 路上不会把安静的连接忘掉。
"""
import contextlib
import html
import http.client
import http.server
import importlib.util
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
import tmpguard

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "bot"))
TMP = tmpguard.mkdtemp(prefix="pdgtap.")
PASS, FAIL = [0], [0]


def eq(name, got, want):
    good = got == want
    (PASS if good else FAIL)[0] += 1
    print(f"[OK]   {name}" if good else f"[FAIL] {name}: 实得 {got!r}, 应为 {want!r}")


def wait(f, sec=5):
    end = time.monotonic() + sec
    while time.monotonic() < end and not f():
        time.sleep(0.02)
    return bool(f())


os.environ.update(PDG_TX_FSROOT=TMP, PDG_LOCKFILE=TMP + "/pdg.lock", PDG_BOT_TOKEN="1:t")
spec = importlib.util.spec_from_file_location("pdg_bot", ROOT / "deploy/bot/pdg-bot.py")
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)

# ══ 假的 Telegram: 真的 HTTPS, 改消息的规矩照它的来 ═══════════════════════════
subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj", "/CN=t",
                "-keyout", TMP + "/k.pem", "-out", TMP + "/c.pem"], check=True, capture_output=True)
SCREEN, SEEN, CONNS, HOLD = {}, [], [], {}
KEY = {"inline_keyboard": [[{"text": "x", "callback_data": "x"}]]}


def answer(method, p):
    if method == "editMessageText":
        raw, mid = p["text"], p["message_id"]
        if mid not in SCREEN:
            return {"ok": False, "error_code": 400, "description": "Bad Request: message to edit not found"}
        if p.get("parse_mode") == "HTML":
            if re.search(r"<(?!/?(b|code)>)", raw):
                return {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities: Unsupported start tag"}
            raw, tags = html.unescape(re.sub(r"</?(b|code)>", "", raw)), re.findall(r"<(b|code)>", raw)
        else:
            tags = []
        new = (raw, tags, p["reply_markup"])
        if SCREEN[mid] == new:
            return {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified: specified new message content and reply markup "
                    "are exactly the same as a current content and reply markup of the message"}
        SCREEN[mid] = new
    return {"ok": True, "result": {"message_id": 99}}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        CONNS.append(self.request)

    def do_POST(self):
        p = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        m = self.path.rsplit("/", 1)[1]
        SEEN.append((m, p, CONNS.index(self.request)))
        if p.get("callback_query_id") in HOLD:
            HOLD[p["callback_query_id"]].wait(10)
        b = json.dumps(answer(m, p)).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        if m == "byeBye":                       # 对面答完就关: http.client 下次会自己重连
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
srv.handle_error = lambda *a: None
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(TMP + "/c.pem", TMP + "/k.pem")
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
threading.Thread(target=srv.serve_forever, daemon=True).start()
PLAIN = ssl._create_unverified_context()


def connect(self):                              # 名字照旧, 连到本机这一台
    self.sock = PLAIN.wrap_socket(socket.create_connection(srv.server_address, self.timeout), server_hostname="t")


http.client.HTTPSConnection.connect = connect
methods = lambda: [m for m, _, _ in SEEN]

# ══ 1. 内容没变 ═══════════════════════════════════════════════════════════════
SCREEN[5] = ("旧的", [], KEY)
bot.edit(1, 5, "🔌 <b>活跃连接</b>\n空的", KEY)
page = SCREEN[5]
SEEN.clear()
bot.edit(1, 5, "🔌 <b>活跃连接</b>\n空的", KEY)
eq("内容没变时刷新: 只发一次, 页面原样, 不露标签", (methods(), SCREEN[5] == page, "<b>" in page[0]), (["editMessageText"], True, False))
SEEN.clear()
eq("后台改消息, 内容没变: 算改成了, 也只发一次", (bot.edit_only(1, 5, "🔌 <b>活跃连接</b>\n空的", KEY), methods(), SCREEN[5] == page), (True, ["editMessageText"], True))
eq("内容没变也记得用户在看哪一页", bot._intent_now(1, 5)[2], "🔌 <b>活跃连接</b>\n空的")
SEEN.clear()
bot.edit(1, 5, "a < b <坏", KEY)
eq("HTML 真写错了: 还是退回纯文本", (methods(), SCREEN[5][0]), (["editMessageText"] * 2, "a < b <坏"))
SEEN.clear()
bot.edit(1, 5, "a < b <坏", KEY)
eq("写错的那页再刷新: 不另发一条新消息", (methods(), SCREEN[5][0]), (["editMessageText"] * 2, "a < b <坏"))
SEEN.clear()
bot.edit(1, 6, "x", KEY)
eq("消息被删了: 还是发一条新的", methods(), ["editMessageText"] * 2 + ["sendMessage"])
SEEN.clear()
eq("后台改消息, 消息被删了: 算没改成, 不发新的", (bot.edit_only(1, 6, "x", KEY), "sendMessage" in methods()), (False, False))

# ══ 2. 停转圈接着用上一条连接 ═════════════════════════════════════════════════
kept = lambda: getattr(bot, "_cb_conn", [])


def tap(*ids):
    n = len(SEEN)
    for i in ids:
        bot.answer_cb_async(i)
    ok = wait(lambda: len([1 for m, p, _ in SEEN[n:] if m == "answerCallbackQuery"]) >= len(ids))
    wait(lambda: len(kept()) == 1, 2)
    return ok, sorted(p["callback_query_id"] for _, p, _ in SEEN[n:]), len({c for _, _, c in SEEN[n:]})


def aged(sec):                                  # 留着的那条当作已经空了这么久
    if kept():
        kept()[0] = (kept()[0][0], time.monotonic() - sec)


SEEN.clear()
base = len(CONNS)
eq("连着点三下: 都停了转圈", [tap(i)[:2] for i in ("a1", "a2", "a3")], [(True, [i]) for i in ("a1", "a2", "a3")])
eq("连着点三下: 只建了一条连接", len(CONNS) - base, 1)
aged(51)
eq("空了 51 秒: 不敢用旧的, 新建一条, 照样停", (tap("b1")[:2], len(CONNS) - base), ((True, ["b1"]), 2))
aged(45)
eq("空了 45 秒: 还用旧的", (tap("b2")[:2], len(CONNS) - base), ((True, ["b2"]), 2))
with contextlib.suppress(OSError):
    CONNS[-1].shutdown(socket.SHUT_RDWR)
time.sleep(0.1)
eq("对面把空着的连接关了: 重连, 照样停", (tap("c1")[:2], len(CONNS) - base), ((True, ["c1"]), 3))
eq("同时点三下: 都停了, 各用各的连接, 只留一条", (tap("d1", "d2", "d3"), len(kept())), ((True, ["d1", "d2", "d3"], 3), 1))
HOLD["e1"] = threading.Event()
bot.answer_cb_async("e1")
wait(lambda: any(p.get("callback_query_id") == "e1" for _, p, _ in SEEN))
t = time.monotonic()
eq("上一次卡住了: 下一次不等它", (tap("e2")[:2], time.monotonic() - t < 2), ((True, ["e2"]), True))
HOLD["e1"].set()
main_conn = bot._tls.conn
eq("不碰主循环自己的连接", (tap("f1")[0], bot._tls.conn is main_conn), (True, True))

# ══ 3. 要等一两秒的设置: 先说「正在…」再动手 ═════════════════════════════════
def during(*a, **k):
    WHILE.append(SCREEN[7][0])
    return True, "好了"


WHILE = []
bot.apply_sb = bot.del_exit = bot.set_tg_exit = bot.reassign_rule = bot.set_tfo = bot.del_ruleset = during
bot._server_ip, bot._svc_active, bot.sh = lambda: "192.0.2.1", lambda u: True, lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")
for data in ("fin:jp", "delx:us", "tgx:jp", "ero:0:jp", "tfo:on", "delrs:x", "restart"):
    SCREEN[7] = ("上一页", [], KEY)
    WHILE.clear()
    bot.handle_cb(1, 7, data, 1)
    eq(f"{data.split(':')[0]}: 动手时已经说了正在做, 做完换成结果", ([w[:4] for w in WHILE], "正在" in SCREEN[7][0]), (["⏳ 正在"], False))

with contextlib.suppress(AttributeError):
    bot._panel_close = during
SCREEN[7] = ("上一页", [], KEY)
WHILE.clear()
bot.handle_cb(1, 7, "panel:off", 1)
eq("panel:off: 动手时已经说了正在做, 做完换成结果", ([w[:4] for w in WHILE], SCREEN[7][0]), (["⏳ 正在"], "好了"))

# 打字的那几样另发消息: 动手的那一刻, 最后发出去的一条得是「正在…」。
said = lambda: [p["text"] for m, p, _ in SEEN if m == "sendMessage"]


def typing(*a, **k):
    WHILE.append(said()[-1:])
    return True, "好了"


bot.add_rule = bot.del_rule = bot.add_group = bot.reorder_exits = bot.rename_exit = bot.set_ruleset_label = bot.apply_sb = typing
bot.delete_credential_async = lambda *a: None
LINK = "ss://YWVzLTEyOC1nY206cHc=@192.0.2.9:8388#new"
for act, text in (("add_rule", "a.example jp"), ("del_rule", "a.example"), ("add_group", "g a b"), ("edit_grp:g", "a b"),
                  ("order_exit", "a b"), ("rename_exit:a", "b"), ("rs_label:rs-x", "新名字"), ("add_exit", LINK), ("", "/restart")):
    SEEN.clear()
    WHILE.clear()
    bot.state[1] = act
    bot.handle_text(1, text, 3, 1)
    wait(lambda: len(said()) >= 2)
    eq(f"{act or text}: 动手时已经说了正在做, 随后出结果", ([w[0][:4] for w in WHILE if w], len(said()), "正在" in said()[-1]), (["⏳ 正在"], 2, False))
for act, text in (("add_rule", "只有域名"), ("add_group", "g a"), ("add_exit", "ss://坏的")):
    SEEN.clear()
    WHILE.clear()
    bot.state[1] = act
    bot.handle_text(1, text, 3, 1)
    wait(said)
    time.sleep(0.1)
    eq(f"{act}: 格式不对时直接说, 不先说正在做", (WHILE, len(said()), "正在" in said()[0]), ([], 1, False))

# ══ 4. 时刻按北京时间 ═════════════════════════════════════════════════════════
real_time = time.time
got = []
for tz in ("UTC", "Asia/Shanghai", "America/Los_Angeles"):
    os.environ["TZ"] = tz
    time.tzset()
    bot.time.time = lambda: 1798733498.0                # 2026-12-31 16:11:38 UTC
    got.append((bot._bj("%m-%d"), bot._bj("%H:%M:%S")))
    bot.time.time = real_time
eq("服务器设成什么时区都一样, 跨天也对", got, [("01-01", "00:11:38")] * 3)
src = (ROOT / "deploy/bot/pdg-bot.py").read_text(encoding="utf-8")
eq("给人看的时刻没有漏掉的(剩下两处是备份的文件名)", re.findall(r'.*time\.strftime\(.*', src),
   [x for x in re.findall(r'.*time\.strftime\(.*', src) if "pdg-backup-" in x or "return time.strftime(fmt, time.gmtime(" in x])

# ══ 5. 停一会儿再点 ═══════════════════════════════════════════════════════
# 有的 VPS 自带 nf_conntrack_tcp_timeout_established=30: 安静 30 秒, 连接就被忘掉, 点击进不来。
# 所以安静 20 秒之内就得探一次; 真断了, 也得在 50 秒的长轮询结束之前发现。
def alive(s):
    on, idle, every, cnt = (s.getsockopt(*o) for o in ((socket.SOL_SOCKET, socket.SO_KEEPALIVE), (socket.IPPROTO_TCP, socket.TCP_KEEPIDLE),
                                                       (socket.IPPROTO_TCP, socket.TCP_KEEPINTVL), (socket.IPPROTO_TCP, socket.TCP_KEEPCNT)))
    return bool(on) and 5 <= idle <= 20 and idle + every * cnt < 50


bot._tls.conn = None
bot.post("getUpdates", {"timeout": 50})
eq("等消息的那条连接开着保活", alive(bot._tls.conn.sock), True)
tap("g1")
eq("停转圈的那条连接也开着", [alive(c.sock) for c, _ in kept()], [True])
conn = bot._tls.conn
bot.post("byeBye", {})
gone = conn.sock is None
bot.post("getUpdates", {"timeout": 50})
eq("对面答完就关, 自己重连的那条也开着", (gone, bot._tls.conn is conn, alive(conn.sock)), (True, True, True))


class NoOpt:
    def setsockopt(self, *a):
        raise OSError("不支持")


eq("设不上保活: 不报错, 照常收发", [bot._api_keepalive(s) for s in (None, NoOpt())], [None, None])

print(f"\n通过 {PASS[0]}, 失败 {FAIL[0]}")
sys.stdout.flush()
os._exit(1 if FAIL[0] else 0)
