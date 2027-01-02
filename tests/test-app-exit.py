#!/usr/bin/env python3
"""「📱 按应用选出口」回归。

一个应用 = 一份固定地址的规则集。要守住三件事:
  · 先后: 单独加的域名 > 按应用 > WDA > 规则集 > 默认出口 —— 不管按什么顺序点出来的;
  · 换出口不重新下载, 改回默认不留东西, 下载失败什么都不变;
  · 页面上写的出口, 和真内核实际走的是同一个 —— 默认出口不通时也一样。
顺带守两处一起修的老问题: 新规则集不再盖住先点名的域名; 给 Telegram 单独选过出口之后,
往同一个出口加域名不再失败。

配置写入走**真事务**(沙箱目录); 去向由**钉死版 mihomo** 判, 清单由本机 HTTP 服务供给。
"""
import copy
import http.server
import importlib
import importlib.util
import itertools
import json
import os
import re
import socketserver
import sys
import threading
import time
import urllib.request
from pathlib import Path
import tmpguard          # 一次性临时目录: 建了就登记, 退出即清

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "bot"))
sys.path.insert(0, str(ROOT / "tests"))
TMP = tmpguard.mkdtemp(prefix="pdgapp.")
for d in ("/etc/sing-box/rs", "/etc/mihomo", "/etc/mosdns/rules", "/run", "/opt/pdg-bot",
          "/var/lib/privdns-gateway", "/etc/privdns-gateway"):
    os.makedirs(TMP + d, exist_ok=True)
os.environ.update(PDG_TX_FSROOT=TMP, PDG_TX_ROOT=TMP + "/var/lib/privdns-gateway/tx",
                  PDG_LOCKFILE=TMP + "/run/pdg.lock", PDG_STABLE_SAMPLES="1")


def load_mod(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


bot = load_mod("pdg_bot", "deploy/bot/pdg-bot.py")
prec = load_mod("rule_precedence", "tests/test-rule-precedence.py")      # 只借它的 Kernel
tx = importlib.import_module("pdgtx")
tx.svc_stable = lambda unit, **k: (True, "")
tx.health_snapshot = lambda services, relax_units=(): {"svc:" + u: True for u in services}
tx._svc_prop_ex = lambda unit, prop: (
    {"ActiveState": "active", "UnitFileState": "enabled", "NRestarts": "0"}.get(prop, ""), True)
tx._run = lambda cmd, timeout=60: (0, "")
tx.VALIDATORS["mihomo_check"] = lambda path, data, ctx: (True, "")

bot.SB = TMP + "/etc/sing-box/config.json"
bot.MIHOMO_DIR = TMP + "/etc/mihomo"
bot.MIHOMO_CFG = bot.MIHOMO_DIR + "/config.yaml"
bot.RS_DIR = TMP + "/etc/sing-box/rs"
bot.RS_META = TMP + "/opt/pdg-bot/rulesets.json"
RULES = TMP + "/etc/mosdns/rules/"
bot._platform = lambda: "android"
bot._wda_authorized = lambda: True
bot._unlock_precheck = lambda domains: (True, "")
bot._read_unlock_domains = lambda: [x.strip()[7:] for x in read(RULES + "unlock.txt").splitlines() if x.startswith("domain:")]
bot._read_hijack = lambda: [x.strip()[7:] for x in read(RULES + "custom_hijack.txt").splitlines() if x.startswith("domain:")]
bot._read_direct = lambda: []

PASS, FAIL = [0], [0]


def ok(m):
    PASS[0] += 1
    print("[OK]   " + m)


def bad(m):
    FAIL[0] += 1
    print("[FAIL] " + m)


def skip(m):
    print("[SKIP] " + m)


def eq(m, got, want):
    ok(m) if got == want else bad("%s: 实得 %r, 应为 %r" % (m, got, want))


def read(p):
    try:
        return open(p, encoding="utf-8").read()
    except OSError:
        return ""


# ── 清单: 真清单的样子(DOMAIN / DOMAIN-SUFFIX / 解析不了的 DOMAIN-REGEX 各有)────
BIG = "https://lists.example.test/big.list"           # 一份什么都有的大清单
LISTS = {bot.APP_LIST_URL % k: "DOMAIN,exact-%s.example\nDOMAIN-SUFFIX,%s\nDOMAIN-REGEX,^re-%s\\d+\\.example$\n"
         % (k, h[4:] if h.startswith("www.") else h, k) for k, _, h in bot.APPS}
LISTS[BIG] = "".join("DOMAIN-SUFFIX,%s\n" % h for _, _, h in bot.APPS) + "DOMAIN-SUFFIX,pinned.example\nDOMAIN-SUFFIX,only-big.example\n"
FETCHED = []


class Resp:
    def __init__(self, body): self.body = body
    def read(self, *a): return self.body
    def __iter__(self): return iter(self.body.splitlines(True))
    def __enter__(self): return self
    def __exit__(self, *e): return False


REAL_OPEN = urllib.request.urlopen


def fake_open(req, *a, **k):
    url = getattr(req, "full_url", req)
    if url.startswith("http://127.0.0.1:"):
        return REAL_OPEN(req, *a, **k)
    FETCHED.append(url)
    if LISTS.get(url) is None:
        raise OSError("下不动: " + url)
    return Resp(LISTS[url].encode())


urllib.request.urlopen = fake_open


def ss(tag):
    return {"type": "shadowsocks", "tag": tag, "server": "198.51.100.7", "server_port": 8388,
            "method": "aes-128-gcm", "password": "x"}


def reset(rules=(), final="jp"):
    model = {"inbounds": [{"type": "mixed", "tag": "tg-proxy", "listen": "0.0.0.0", "listen_port": 8445}],
             "outbounds": [{"type": "direct", "tag": "jp"}, ss("hk"), ss("us"), ss("sg")],
             "route": {"rules": [{"action": "reject", "ip_cidr": ["203.0.113.1/32"]}] + copy.deepcopy(list(rules)),
                       "rule_set": [], "final": final}}
    json.dump(model, open(bot.SB, "w"))
    json.dump({}, open(bot.RS_META, "w"))
    for f in ("unlock.txt", "custom_hijack.txt", "ruleset_hijack.txt"):
        open(RULES + f, "w").close()
    for f in os.listdir(bot.RS_DIR):
        os.unlink(os.path.join(bot.RS_DIR, f))
    del FETCHED[:]


def must(what, res):
    if not res[0]:
        bad("%s 没成功: %s" % (what, res[1]))
    return res[1]


def state():
    """落盘的全部状态 —— 失败时应逐字节不变。"""
    out = {}
    for d in ("/etc/sing-box", "/etc/mihomo", "/etc/mosdns/rules", "/opt/pdg-bot"):
        for r, _, fs in os.walk(TMP + d):
            for f in fs:
                out[os.path.join(r, f)] = open(os.path.join(r, f), "rb").read()
    return out


def route(host):
    return bot._singbox_route(host)[0]


# ══ 1. 先后次序: 五步操作的全部排列, 结果都一样 ═══════════════════════════════
STEPS = {"点名": lambda: bot.add_rule("pinned.example", "hk"),
         "应用": lambda: bot.set_app_exit("netflix", "us"),
         "WDA": lambda: bot.set_wda_mode(True),
         "大清单": lambda: bot.add_ruleset(BIG, "sg", "大清单"),
         "点名应用域名": lambda: bot.add_rule("www.disneyplus.com", "hk")}
WANT = {"pinned.example": "hk", "www.netflix.com": "us", "www.disneyplus.com": "hk",
        "chatgpt.com": "jp", "only-big.example": "sg"}      # chatgpt.com 在 WDA 表里, 没单独选过
bad_perm = []
for perm in itertools.permutations(STEPS):
    reset()
    for s in perm:
        must(s, STEPS[s]())
    got = {h: route(h) for h in WANT}
    if got != WANT:
        bad_perm.append((perm, got))
if bad_perm:
    bad("%d / 120 种点法的先后不对, 例: %r" % (len(bad_perm), bad_perm[0]))
else:
    ok("五步操作的 120 种点法: 单独加的域名 > 按应用 > WDA > 规则集 > 默认")
CFG_ALL = json.loads(read(bot.MIHOMO_CFG))

# ══ 2. 增 / 换 / 删 / 失败 ═══════════════════════════════════════════════════
reset()
before = state()
must("选", bot.set_app_exit("openai", "us"))
name = bot._ruleset_name(bot.APP_LIST_URL % "openai")
eq("选好: chatgpt.com 走 us", route("chatgpt.com"), "us")
eq("元数据里是应用名", bot._rs_meta()[name]["label"], "ChatGPT")
hj = read(RULES + "ruleset_hijack.txt").splitlines()
if "domain:chatgpt.com" in hj and "full:exact-openai.example" in hj:
    ok("域名进了 DNS 劫持表(gfw 模式也生效)")
else:
    bad("域名没进劫持表: %r" % hj)
n = len(FETCHED)
must("换", bot.set_app_exit("openai", "hk"))
eq("换出口: chatgpt.com 走 hk", route("chatgpt.com"), "hk")
eq("换出口不重新下载", len(FETCHED), n)
eq("元数据跟着换", bot._rs_meta()[name]["outbound"], "hk")
s1 = state()
eq("选同一个: 说无需更改", "无需更改" in must("重复选", bot.set_app_exit("openai", "hk")), True)
eq("选同一个: 一个字节没写", state(), s1)
must("改名", bot.rename_exit("hk", "hk9"))
eq("出口改名后跟着走", route("chatgpt.com"), "hk9")
must("刷新", (bot.refresh_rulesets()[0] == 1, "刷新数不对"))
eq("每日刷新之后不变", route("chatgpt.com"), "hk9")
s1 = state()
r = bot.set_app_exit("openai", "没这个出口")
eq("换到不存在的出口: 报失败、一个字节没写", (r[0], "不存在" in r[1], state() == s1), (False, True, True))
must("默认", bot.set_app_exit("openai", ""))
eq("改回默认: 走默认出口", route("chatgpt.com"), "jp")
eq("改回默认: 规则集文件不留", os.listdir(bot.RS_DIR), [])
eq("改回默认: 劫持表不留", [x for x in read(RULES + "ruleset_hijack.txt").splitlines() if not x.startswith("#")], [])
eq("改回默认: 元数据不留", bot._rs_meta(), {})

reset()
bot.apply_sb(lambda c: None)
s0 = state()
url = bot.APP_LIST_URL % "spotify"
keep, LISTS[url] = LISTS[url], None
r = bot.set_app_exit("spotify", "us")
eq("下载失败: 报失败", r[0], False)
eq("下载失败: 一个字节没写", state(), s0)
LISTS[url] = keep
for k, t in (("nope", "us"), ("spotify", "没这个出口")):
    eq("乱传(%s, %s): 报失败" % (k, t), bot.set_app_exit(k, t)[0], False)
eq("乱传: 一个字节没写", state(), s0)

# rule_set 写成列表的规则(恢复 / 手改来的)不能让页面崩
reset([{"rule_set": ["a", "b"], "outbound": "us"}])
json.dump({"b": {"label": "乙", "count": 3}}, open(bot.RS_META, "w"))
for what, fn, want in (("应用列表", lambda: bot._app_page()[0][:1], "📱"),
                       ("规则", lambda: bot.rules_text().splitlines()[1], "→ <b>us</b>: [规则集 a · ?条, 乙 · 3条]"),
                       ("改出口", lambda: bot.editable_rules(bot.load()), [(1, "us: 规则集 a, 乙")]),
                       ("测域名", lambda: route("x.example"), "jp")):
    try:
        eq("rule_set 是列表时「%s」照开" % what, fn(), want)
    except Exception as e:  # noqa: BLE001
        bad("rule_set 是列表时「%s」崩了: %r" % (what, e))

# 手改出来的"整份清单拒绝"没有出口: 不算选过, 页面照开
reset([{"rule_set": bot._ruleset_name(bot.APP_LIST_URL % "netflix"), "action": "reject"}])
try:
    eq("应用清单被手改成拒绝: 不算选过", bot._app_page()[1]["inline_keyboard"][0][1]["text"], "Netflix · 默认(jp)")
except Exception as e:  # noqa: BLE001
    bad("应用清单被手改成拒绝时页面崩了: %r" % e)

# ══ 3. 页面: 走真的回调 ═══════════════════════════════════════════════════════
SCREEN = []
bot.edit = lambda chat, mid, text, kb=None: SCREEN.append((text, kb))


def tap(data):
    bot._handle_cb_inner(1, 2, data)
    return SCREEN[-1]


def btn(kb):
    return {b["callback_data"]: b["text"] for row in kb["inline_keyboard"] for b in row}


reset()
long = "x" * 40
bot.apply_sb(lambda c: c["outbounds"].append(ss(long)))
eq("分流管理里有入口", "appx" in btn(tap("nav:rule")[1]), True)
page = btn(tap("appx")[1])
eq("列表页 12 个应用都在", sum(k.startswith("appk:") for k in page), 12)
eq("没选过的写「默认(出口)」、不打勾", page["appk:youtube"], "YouTube · 默认(jp)")
too_long = [d for k, _, _ in bot.APPS for d in btn(tap("appk:" + k)[1]) if len(d.encode()) > 64]
eq("40 字的出口名, 按钮数据也不超 64 字节", too_long, [])
text, _ = tap("appx:youtube:us")
eq("点选: 说成功", text.startswith("✅ YouTube → <b>us</b>") and "⚠️" not in text, True)
eq("列表页打勾", btn(tap("appx")[1])["appk:youtube"], "✓ YouTube · us")
eq("选择页勾在 us", btn(tap("appk:youtube")[1])["appx:youtube:us"], "✓ us")
import unlocktest  # noqa: E402
can = {s[3]: "ulk:" + s[0] for s in unlocktest.SITES if s[3]}
got = {k: [d for d in btn(tap("appk:" + k)[1]) if d.startswith("ulk")] for k, _, _ in bot.APPS}
eq("能测解锁的应用: 选择页有「解锁测试」, 直达那个服务; 测不了的没有", got, {k: [can[k]] if k in can else [] for k, _, _ in bot.APPS})
eq("两边都真的有(对照不是空对空)", (len(can) >= 5, set(can) <= {k for k, _, _ in bot.APPS}, sum(not v for v in got.values()) >= 1), (True, True, True))
eq("按钮叫「解锁测试」", btn(tap("appk:youtube")[1])["ulk:youtube"], "🔓 解锁测试")
_ut, sys.modules["unlocktest"] = sys.modules["unlocktest"], None      # None = import 时抛 ImportError
eq("缺了解锁测试模块: 选择页照常, 只是没有那个按钮", [d for d in btn(tap("appk:youtube")[1]) if d.startswith("ulk")] + [btn(tap("appk:youtube")[1])["appx:youtube:us"]], ["✓ us"])
sys.modules["unlocktest"] = _ut
must("点名", bot.add_rule("youtube.com", "hk"))
eq("被单独加的域名挡住: 列表页标 ⚠️、写实际出口", btn(tap("appx")[1])["appk:youtube"], "⚠️ YouTube · hk")
text, _ = tap("appx:youtube:sg")
eq("被挡住时再选: 说清楚实际走哪", "⚠️" in text and "实际出口为 <b>hk</b>" in text, True)
text, _ = tap("appx:youtube:")
eq("改回默认: 报的是实际出口", "跟随默认，当前出口 <b>hk</b>" in text, True)
eq("没选、被单独加的域名带走: 列表页写「规则(出口)」", btn(tap("appx")[1])["appk:youtube"], "YouTube · 规则(hk)")

# 选的出口正好就是默认出口: 「选了它」和「跟随默认」走的一样, 列表页要看得出是哪一种
reset()
seen = [btn(tap("appx")[1])["appk:youtube"]]
for data in ("appx:youtube:jp", "appx:youtube:"):
    tap(data)
    seen.append(btn(tap("appx")[1])["appk:youtube"])
eq("选默认出口、再改回跟随默认: 列表页看得出改了", seen, ["YouTube · 默认(jp)", "✓ YouTube · jp", "YouTube · 默认(jp)"])
must("点到默认出口", bot.add_rule("youtube.com", "jp"))
eq("规则指的正好是默认出口: 仍写「规则」, 不说成默认", btn(tap("appx")[1])["appk:youtube"], "YouTube · 规则(jp)")
head = tap("appx")[0]
eq("页面说明里两种写法都解释了", "默认(…)" in head and "规则(…)" in head, True)

# ══ 3b. 删出口: 选了它的应用回到「跟随默认」, 默认出口也删得掉 ═════════════════════
def dangling():
    c = bot.load()
    return [r["outbound"] for r in c["route"]["rules"] if r.get("outbound") and r["outbound"] not in bot.exit_tags(c)]


def pick_and_pin():
    must("应用", bot.set_app_exit("openai", "hk"))
    must("另一个应用", bot.set_app_exit("netflix", "us"))
    must("点名", bot.add_rule("pinned.example", "hk"))


reset()
pick_and_pin()
must("大清单", bot.add_ruleset(BIG, "hk", "大清单"))
text, _ = tap("delx:hk")
eq("删出口: 点名是哪个应用受影响, 不提没关系的", (text.startswith("✅ 已删除 hk"), "ChatGPT" in text, "Netflix" in text, "默认出口" in text),
   (True, True, False, False))
eq("删出口: 选了它的应用不再算单独选过, 别的应用不动", bot._app_picked(bot.load()), {"netflix": "us"})
eq("删出口: 单独加的域名改走默认出口", (route("pinned.example"), dangling()), ("jp", []))
eq("删出口: 普通规则集改走默认出口, 元数据跟着改", (route("only-big.example"), bot._rs_meta()[bot._ruleset_name(BIG)]["outbound"]), ("jp", "jp"))
eq("删出口: 只删那个应用的清单", sorted(os.listdir(bot.RS_DIR)),
   sorted(bot._ruleset_name(u) + ".json" for u in (BIG, bot.APP_LIST_URL % "netflix")))
eq("删出口: 劫持表里不留那个应用独有的域名", "full:exact-openai.example" in read(RULES + "ruleset_hijack.txt"), False)
must("删大清单", bot.del_ruleset(bot._ruleset_name(BIG)))
tap("fin:us")
eq("之后换默认出口: 那个应用跟着走", (route("chatgpt.com"), btn(tap("appx")[1])["appk:openai"]), ("us", "ChatGPT · 默认(us)"))

reset(final="hk")
pick_and_pin()
text, _ = tap("delx:hk")
eq("默认出口正是它、又有规则指着它: 也删得掉, 没有悬空规则", (text.startswith("✅ 已删除 hk"), "hk" in bot.exit_tags(bot.load()), dangling()),
   (True, False, []))
eq("默认出口换成了哪个, 当场说", ("原默认出口已删除，现已切换为 <b>jp</b>" in text, bot.load()["route"]["final"]), (True, "jp"))
eq("指着它的都改走新的默认出口", (route("pinned.example"), route("chatgpt.com"), route("www.netflix.com")), ("jp", "jp", "us"))

reset()
bot.apply_sb(lambda c: c["outbounds"].append({"type": "urltest", "tag": "grp", "outbounds": ["hk"]}))
must("应用选故障组", bot.set_app_exit("openai", "grp"))
text, _ = tap("delx:hk")
eq("组里最后一个成员删掉、组跟着没了: 选了组的应用也改回默认",
   ("ChatGPT" in text, "grp" in bot.exit_tags(bot.load()), bot._app_picked(bot.load()), dangling()), (True, False, {}, []))

TG_RULE = {"inbound": ["tg-proxy"], "outbound": "hk"}
for what, final, prep in (("普通出口", "jp", lambda: None), ("默认出口正是它", "hk", lambda: None),
                          ("还有应用也选了它", "jp", lambda: must("应用", bot.set_app_exit("openai", "hk")))):
    reset(final=final)
    prep()
    must("Telegram", bot.set_tg_exit("hk"))
    must("点名", bot.add_rule("pinned.example", "hk"))
    eq("先确认 Telegram 单独选了它(%s)" % what, TG_RULE in bot.load()["route"]["rules"], True)
    text, _ = tap("delx:hk")
    line = [x for x in text.splitlines() if "已恢复跟随默认" in x]
    eq("删掉 Telegram 单独选的出口(%s): Telegram 回到跟随默认, 当场说" % what,
       (text.startswith("✅ 已删除 hk"), bot._tg_exit(bot.load()), len(line), "Telegram" in "".join(line), "ChatGPT" in "".join(line)),
       (True, None, 1, True, "应用" in what))
    eq("  没有留下 Telegram 的规则, 单独加的域名照旧改走默认出口",
       ([r for r in bot.load()["route"]["rules"] if r.get("inbound")], route("pinned.example"), dangling()), ([], "jp", []))
    tap("fin:us")
    eq("  之后换默认出口: Telegram 跟着走", (bot._tg_exit(bot.load()), bot.load()["route"]["final"]), (None, "us"))

reset()
must("Telegram", bot.set_tg_exit("us"))
text, _ = tap("delx:hk")
eq("删的不是 Telegram 选的那个: Telegram 不动, 也不提它", ("Telegram" in text, bot._tg_exit(bot.load())), (False, "us"))

reset()
bot.apply_sb(lambda c: c["outbounds"].append({"type": "urltest", "tag": "grp", "outbounds": ["hk"]}))
must("Telegram 选故障组", bot.set_tg_exit("grp"))
text, _ = tap("delx:hk")
eq("Telegram 选的组跟着最后一个成员没了: 同样回到跟随默认", ("Telegram" in text, bot._tg_exit(bot.load()), dangling()), (True, None, []))

reset()
pick_and_pin()
s1 = state()
old_check, tx.VALIDATORS["mihomo_check"] = tx.VALIDATORS["mihomo_check"], lambda path, data, ctx: (False, "内核不收")
text, _ = tap("delx:hk")
tx.VALIDATORS["mihomo_check"] = old_check
eq("删出口失败: 报失败、一个字节没变", (text[:1], state() == s1), ("❌", True))
eq("删不存在的 / 本机直连出口: 报失败、一个字节没变",
   ([tap("delx:" + t)[0][:1] for t in ("没这个出口", "jp")], state() == s1), (["❌", "❌"], True))

# ══ 4. 一起修的两处老问题 ═════════════════════════════════════════════════════
reset()
must("Telegram", bot.set_tg_exit("hk"))
must("Telegram 出口上加域名", bot.add_rule("a.example", "hk"))
eq("a.example 走 hk", route("a.example"), "hk")
eq("Telegram 那条规则原样", {"inbound": ["tg-proxy"], "outbound": "hk"} in bot.load()["route"]["rules"], True)
CFG_TG = json.loads(read(bot.MIHOMO_CFG))
reset()
must("点名", bot.add_rule("pinned.example", "hk"))
must("大清单", bot.add_ruleset(BIG, "sg", "大清单"))
eq("后加的规则集不盖住先点名的域名", route("pinned.example"), "hk")

# 以前写下的配置里没有「直连下载」这一项: 每天的定时刷新会重写内核配置, 那时就补上
reset()
must("netflix", bot.set_app_exit("netflix", "us"))
old = json.loads(read(bot.MIHOMO_CFG))
for p in old["rule-providers"].values():
    p.pop("proxy", None)
json.dump(old, open(bot.MIHOMO_CFG, "w"))
bot.refresh_rulesets()
eq("老配置在下一次定时刷新时改为直连下载清单",
   [p.get("proxy") for p in json.loads(read(bot.MIHOMO_CFG))["rule-providers"].values() if p["type"] == "http"], ["DIRECT"])

# ══ 5. 真内核 ═════════════════════════════════════════════════════════════════
class Serve(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = PATHS.get(self.path, "").encode()
        self.send_response(200 if body else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class DeadExit(socketserver.StreamRequestHandler):
    """不通的出口(SOCKS5): 记下内核托它连哪里, 然后一律挂断。"""

    def handle(self):
        try:
            self.rfile.read(self.rfile.read(2)[1])
            self.wfile.write(b"\x05\x00")
            kind = self.rfile.read(4)[3]
            size = {1: 4, 4: 16}.get(kind) or self.rfile.read(1)[0]
            host = self.rfile.read(size)
        except (IndexError, OSError):
            return
        ASKED.append(host.decode() if kind == 3 else ".".join(map(str, host)))


PATHS, ASKED = {}, []


def kernel(exe, cfg, want, title):
    """真内核对每个域名的判定必须等于 want。清单地址换成本机服务, 规则表一个字不改。"""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Serve)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cfg = copy.deepcopy(cfg)
    http_ps = [p for p in cfg["rule-providers"].values() if p["type"] == "http"]
    for i, p in enumerate(http_ps):
        PATHS["/%d" % i] = LISTS[p["url"]]
        p["url"] = "http://127.0.0.1:%d/%d" % (srv.server_port, i)
    try:
        with prec.Kernel(exe, cfg) as k:
            for _ in range(40):
                ps = json.load(REAL_OPEN(k._url("/providers/rules"), timeout=5))["providers"]
                if all(p["ruleCount"] for p in ps.values() if p["vehicleType"] == "HTTP"):
                    break
                time.sleep(0.25)
            got = {h: k.route_of(h)[1] for h in want}
    finally:
        srv.shutdown()
    want = {h: "DIRECT" if t == "jp" else t for h, t in want.items()}
    ok("真内核: %s" % title) if got == want else bad("真内核: %s: 实得 %r, 应为 %r" % (title, got, want))


import mihomobin  # noqa: E402
exe = mihomobin.require(ok, bad, skip)
if exe:
    kernel(exe, CFG_ALL, dict(WANT, **{"exact-netflix.example": "us", "re-netflix7.example": "us"}),
           "五样都有时的去向, 与 Bot 说的一致")
    kernel(exe, CFG_TG, {"a.example": "hk", "other.example": "jp"}, "Telegram 单独选出口后加的域名")
    reset()
    for i, (key, _, _) in enumerate(bot.APPS):
        must(key, bot.set_app_exit(key, ("hk", "us", "sg")[i % 3]))
    kernel(exe, json.loads(read(bot.MIHOMO_CFG)),
           {h: ("hk", "us", "sg")[i % 3] for i, (_, _, h) in enumerate(bot.APPS)}, "12 个应用各走各的")

    # 默认出口不通: 清单照样要装得进来, 选好的出口照样生效(清单由本机直连下载, 不走默认出口)
    reset(final="hk")
    must("netflix", bot.set_app_exit("netflix", "us"))
    must("大清单", bot.add_ruleset(BIG, "sg", "大清单"))
    cfg = json.loads(read(bot.MIHOMO_CFG))
    dead = socketserver.ThreadingTCPServer(("127.0.0.1", 0), DeadExit)
    dead.daemon_threads = True
    threading.Thread(target=dead.serve_forever, daemon=True).start()
    cfg["proxies"] = [{"name": "hk", "type": "socks5", "server": "127.0.0.1", "port": dead.server_address[1]}
                      if p["name"] == "hk" else p for p in cfg["proxies"]]
    kernel(exe, cfg, {"www.netflix.com": "us", "only-big.example": "sg", "other.example": "hk"},
           "默认出口不通时, 应用与规则集仍走各自选的出口")
    dead.shutdown()
    eq("真内核: 默认出口只见到该走它的那个域名, 没被托去下载清单", sorted(set(ASKED)), ["other.example"])

print("\n通过 %d, 失败 %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
