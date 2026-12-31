#!/usr/bin/env python3
"""开着 WDA 时, 解锁域名只问本机 DNS。

本机 mosdns 会把解锁清单里的域名拿去问解锁 DNS, 直出流量才拿得到中继地址。但内核没有 dns 段时, 是
**同时**问 resolv.conf 里的每一台、谁先答用谁 —— 后备那台通常更近, 于是 WDA 开了却多半不起作用。
所以 WDA 开着时渲染一段 dns: 清单里的域名点名只问本机, 其余照旧。要守住:
  · 没开 WDA 的机器, 内核配置逐字节不变;
  · 每一条渲染路径都带着它(Bot 事务、命令行重渲、恢复备份、救援、重装) —— 漏一条不会报错, 只是解锁悄悄失效;
  · 开 / 关那一下按**新**清单渲染, 不看盘上还没换掉的旧清单;
  · 升级不重写内核配置, 所以自检得认出"WDA 开着、配置还是旧的", 照它说的点一下就好;
  · 真内核照这份配置, 确实只向该问的那台问。
"""
import ast
import http.server
import importlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
import tmpguard

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "deploy" / "bot")]
import mihomobin  # noqa: E402

TMP = tmpguard.mkdtemp(prefix="pdgwdadns.")
for d in ("/etc/sing-box/rs", "/etc/mihomo", "/etc/mosdns/rules", "/run", "/opt/pdg-bot",
          "/var/lib/privdns-gateway", "/etc/privdns-gateway"):
    os.makedirs(TMP + d)
os.environ.update(PDG_TX_FSROOT=TMP, PDG_TX_ROOT=TMP + "/var/lib/privdns-gateway/tx",
                  PDG_LOCKFILE=TMP + "/run/pdg.lock", PDG_STABLE_SAMPLES="1")


def load_mod(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


bot = load_mod("pdg_bot", "deploy/bot/pdg-bot.py")
import checks  # noqa: E402
import mihomorender as M  # noqa: E402
import sb2mihomo as S  # noqa: E402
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
bot.LAN_TABLE_FILE = TMP + "/etc/privdns-gateway/lan-panels.json"
bot.MOSDNS_RULES = TMP + "/etc/mosdns/rules"
UNLOCK = bot.MOSDNS_RULES + "/unlock.txt"
checks.MIHOMO_CFG, checks.UNLOCK_FILE = bot.MIHOMO_CFG, UNLOCK
bot._platform = lambda: "android"
bot._wda_authorized = lambda: True
bot._unlock_precheck = lambda domains: (True, "")
bot._read_hijack = lambda: []
bot._read_direct = lambda: []

PASS, FAIL = [0], [0]


def eq(m, got, want):
    if got == want:
        PASS[0] += 1
        print("[OK]   " + m)
    else:
        FAIL[0] += 1
        print("[FAIL] %s: 实得 %.600r, 应为 %.600r" % (m, got, want))


def put(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


MODEL = {"inbounds": [], "outbounds": [{"type": "direct", "tag": "jp"},
                                       {"type": "shadowsocks", "tag": "hk", "server": "198.51.100.7",
                                        "server_port": 8388, "method": "aes-128-gcm", "password": "x"}],
         "route": {"rules": [{"action": "reject", "ip_cidr": ["203.0.113.1/32"]}], "rule_set": [], "final": "hk"}}
put(bot.SB, json.dumps(MODEL))
put(bot.RS_META, "{}")
put(UNLOCK, "")


def policy(names):
    return {"+." + d: "udp://127.0.0.1:53" for d in names}


def section(names):
    return {"enable": True, "ipv6": True, "enhanced-mode": "normal", "nameserver": ["system"],
            "nameserver-policy": policy(names)}


def live():
    return json.loads(Path(bot.MIHOMO_CFG).read_text())


# ══ 1. 渲染器 ═══════════════════════════════════════════════════════════════
plain = S.singbox_to_mihomo(MODEL, lan_domains=["panel.example"])[0]
eq("没开 WDA: 没有 dns 段, 与不传清单逐字节相同",
   ("dns" in plain, [json.dumps(S.singbox_to_mihomo(MODEL, lan_domains=["panel.example"], unlock_domains=x)[0])
                     == json.dumps(plain) for x in (None, [], ["坏 行", "nodot", "a..b", "x,y.example", "*"])]),
   (False, [True, True, True]))
got = S.singbox_to_mihomo(MODEL, lan_domains=["panel.example"], unlock_domains=["Netflix.com", "a..b", "netflix.com", "x.test"])[0]
eq("开着: 清单里的域名只问本机, 其余用系统那几台; 大小写与重复归一, 认不出的行跳过",
   got.pop("dns", None), section(["netflix.com", "x.test"]))
eq("开着: 除了 dns 段什么都没变(面板的 hosts 也在)", (got, "hosts" in got), (plain, True))
put(TMP + "/list", "# 注释\ndomain:a.example\n\n  domain:b.example  \nfull:c.example\ndomain:\n")
eq("清单: 只认 domain: 行; 读不到当没开", (M.read_unlock_domains(TMP + "/list"), M.read_unlock_domains(TMP + "/没有")),
   (["a.example", "b.example"], []))



def doctor():
    """自检里这一行: (级别, 说明); 不显示就是 None。走 run(), 没登记进清单的话这里看不到。"""
    rows = [r for r in checks.run([f for f in checks.ALL if f.__name__ == "check_wda_dns"])]
    return (rows[0][0], rows[0][2]) if rows else None


def old_config(edit=lambda c: c.pop("dns", None)):
    c = live()
    edit(c)
    put(bot.MIHOMO_CFG, json.dumps(c, ensure_ascii=False, indent=2))


# ══ 2. Bot: 开 → 做别的改动 → 关(真事务)══════════════════════════════════════
eq("先做一次普通改动", bot.apply_sb(lambda c: c["route"].__setitem__("final", "jp"))[0], True)
before = Path(bot.MIHOMO_CFG).read_bytes()
eq("没开 WDA 的机器没有 dns 段", "dns" in live(), False)
eq("自检: 没开 WDA 不显示", doctor(), None)
okp, msg = bot.set_wda_mode(True)
eq("打开 WDA: 事务成功, 当场就带上全部解锁域名", (okp, live().get("dns")), (True, section(bot.WDA_DOMAINS)))
wda = [r["domain_suffix"] for r in bot.load()["route"]["rules"] if r.get("outbound") == "jp" and "domain_suffix" in r]
eq("点名的正好是走直出的那一批", sorted("+." + d for d in wda[0]), sorted(live()["dns"]["nameserver-policy"]))
bot.apply_sb(lambda c: c["route"].__setitem__("final", "hk"))
eq("开着时做别的改动: 还在", live().get("dns"), section(bot.WDA_DOMAINS))
on_bytes = Path(bot.MIHOMO_CFG).read_bytes()
eq("两条渲染路径写出来的一样", (bot._render_mihomo_bytes(bot.load())[0] == on_bytes, bot._render_mihomo_file() is not None,
                      Path(bot.MIHOMO_CFG).read_bytes() == on_bytes), (True, True, True))

FINE = ("ok", "%d 个解锁域名只问本机 DNS" % len(bot.WDA_DOMAINS))
eq("自检: 开着、配置也是新的", doctor(), FINE)
for what, edit in (("老版本渲染的, 没有这一段", lambda c: c.pop("dns")),
                   ("少一个域名", lambda c: c["dns"]["nameserver-policy"].popitem()),
                   ("问的不是本机", lambda c: c["dns"]["nameserver-policy"].update({"+.netflix.com": "udp://1.1.1.1:53"}))):
    bot._render_mihomo_file()
    old_config(edit)
    row = doctor() or ("没显示", "")
    eq("自检: 配置是旧的(%s)→ 黄灯, 不是红灯, 说清点哪里" % what,
       (row[0], "解锁多半没起作用" in row[1], "再点一次「🔓 解锁走 WDA」" in row[1]), ("warn", True, True))
eq("照自检说的点一次 🔓(不先关): 配置重写, 自检转绿", (bot.set_wda_mode(True)[0], doctor(), Path(bot.MIHOMO_CFG).read_bytes() == on_bytes),
   (True, FINE, True))
src = (ROOT / "deploy/bot/pdg-bot.py").read_text(encoding="utf-8")
eq("自检说的那一页、那个按钮真有", ["「%s」" % t in row[1] and '"text": "%s", "callback_data": "%s"' % (t, d) in src
                      for t, d in (("🌐 DNS 上游", "dnsup"), ("🔓 解锁走 WDA", "wda:on"))], [True, True])
put(bot.MIHOMO_CFG, "{坏的")
eq("自检: 内核配置读不懂 → 不显示(别的项会报)", doctor(), None)
os.remove(bot.MIHOMO_CFG)
eq("自检: 内核配置不在 → 不显示", doctor(), None)
bot._render_mihomo_file()

# ══ 3. 不经 Bot 的几条路 ═════════════════════════════════════════════════════
paths = {"rs_meta_path": bot.RS_META, "platform_file": TMP + "/etc/privdns-gateway/platform",
         "lan_table_file": bot.LAN_TABLE_FILE, "unlock_file": UNLOCK}
staged = {"model": Path(bot.SB).read_bytes()}
derive = M.deriver_from_paths(**paths)
eq("恢复备份 / 救援: 渲染结果与 Bot 的一样", derive(staged) == on_bytes, True)
eq("恢复备份 / 救援: 事务自己带着清单时按事务里的",
   [json.loads(derive({**staged, M.UNLOCK_TARGET: b})).get("dns") for b in (b"domain:only.example\n", b"", None)],
   [section(["only.example"]), None, None])
want = set(inspect.signature(M.deriver_from_paths).parameters)
rescue = load_mod("pdg_rescue", "deploy/rescue/rescue.py")
rescue._fsroot = lambda: TMP
eq("救援页传的路径一个不少", (set(rescue._tx_paths()), rescue._tx_paths()["unlock_file"]), (want, UNLOCK))
calls = [n for n in ast.walk(ast.parse((ROOT / "deploy/bot/cfgrestore.py").read_text(encoding="utf-8")))
         if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "deriver_from_paths"]
eq("恢复备份传的路径一个不少", [{k.arg for k in c.keywords} for c in calls], [want])
eq("恢复备份读的是同一份清单", [ast.unparse(k.value) for c in calls for k in c.keywords if k.arg == "unlock_file"],
   ["pdgtx.FSROOT + '/etc/mosdns/rules/unlock.txt'"])

seg = re.findall(r"^install -d -m700 /etc/mihomo\npython3 - <<PY\n(.*?)\nPY$", (ROOT / "install.sh").read_text(encoding="utf-8"),
                 re.S | re.M)
eq("install.sh 里渲染内核配置的那一段找得到", len(seg), 1)
code = seg[0].replace("$REPO_DIR", str(ROOT)).replace('"/etc/', '"%s/etc/' % TMP)


def reinstall():
    r = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=60)
    return r.returncode, r.stderr[-300:], live().get("dns")


eq("重装: 保留下来的 WDA 还起作用", reinstall(), (0, "", section(bot.WDA_DOMAINS)))
saved = Path(UNLOCK).read_text()
put(UNLOCK, "")
eq("全新安装: 空清单, 没有 dns 段", reinstall(), (0, "", None))
put(UNLOCK, saved)
bot._render_mihomo_file()

# ══ 4. 真内核 ═══════════════════════════════════════════════════════════════
KERN = mihomobin.require(lambda m: eq(m, 1, 1), lambda m: eq(m, 0, 1), lambda m: print("[SKIP] " + m))
if KERN:
    work = TMP + "/k"
    os.makedirs(work)
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    r = subprocess.run([KERN, "-t", "-d", work, "-f", bot.MIHOMO_CFG], capture_output=True, text=True, timeout=60, env=env)
    eq("真内核: 收下这份配置", (r.returncode, "successful" in r.stdout), (0, True))

    ASKED = []

    def dns(name, ip, delay):
        """只会一件事的 DNS: A 一律答 ip, 别的答空。记下谁问过什么。"""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))

        def serve():
            while True:
                try:
                    q, peer = s.recvfrom(2048)
                except OSError:
                    return
                i, labels = 12, []
                while q[i]:
                    labels.append(q[i + 1:i + 1 + q[i]].decode())
                    i += q[i] + 1
                qtype = int.from_bytes(q[i + 1:i + 3], "big")
                ASKED.append((name, ".".join(labels).lower(), qtype))
                ans = b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04" + socket.inet_aton(ip) if qtype == 1 else b""
                time.sleep(delay)
                s.sendto(q[:2] + b"\x81\x80\x00\x01" + (b"\x00\x01" if ans else b"\x00\x00") + b"\x00\x00\x00\x00" + q[12:i + 5] + ans, peer)
        threading.Thread(target=serve, daemon=True).start()
        return s.getsockname()[1]

    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.server.server_address[0].encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    # 本机那台答 127.0.0.2(当成中继), 而且比另一台慢 —— 真机上就是这样, 靠抢是抢不过的
    local, other = dns("本机", "127.0.0.2", 0.1), dns("系统", "127.0.0.3", 0)
    site = http.server.ThreadingHTTPServer(("127.0.0.2", 0), Site)
    port = site.server_address[1]
    for srv in (site, http.server.ThreadingHTTPServer(("127.0.0.3", port), Site)):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        inp = s.getsockname()[1]
    cfg = json.loads(Path(bot.MIHOMO_CFG).read_text().replace("udp://127.0.0.1:53", "udp://127.0.0.1:%d" % local)
                     .replace('"system"', '"udp://127.0.0.1:%d"' % other))
    for k in ("redir-port", "external-controller"):
        cfg.pop(k, None)
    cfg.update({"mixed-port": inp, "allow-lan": False, "rules": [x for x in cfg["rules"] if not x.startswith("MATCH,")] + ["MATCH,DIRECT"]})
    put(work + "/config.yaml", json.dumps(cfg))
    p = subprocess.Popen([KERN, "-d", work], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    try:
        end = time.monotonic() + 20
        while time.monotonic() < end and p.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", inp), 0.3).close()
                break
            except OSError:
                time.sleep(0.05)

        def via(host):
            with socket.create_connection(("127.0.0.1", inp), 5) as c:
                c.settimeout(10)
                c.sendall(("GET http://%s:%d/ HTTP/1.1\r\nHost: %s:%d\r\nConnection: close\r\n\r\n" % (host, port, host, port)).encode())
                buf = b""
                while True:
                    d = c.recv(4096)
                    if not d:
                        return buf.rsplit(b"\r\n\r\n", 1)[-1].decode()
                    buf += d
        eq("真内核: 解锁域名(本身与子域名)连到本机 DNS 给的地址, 别的域名连到系统 DNS 给的地址",
           [via(h) for h in ("netflix.com", "www.netflix.com", "a.b.chatgpt.com", "plain.example", "notnetflix.com")],
           ["127.0.0.2"] * 3 + ["127.0.0.3"] * 2)
        eq("真内核: 解锁域名一次都没问过别的 DNS, 别的域名也没多问本机",
           {(n, h) for n, h, _t in ASKED},
           {("本机", "netflix.com"), ("本机", "www.netflix.com"), ("本机", "a.b.chatgpt.com"),
            ("系统", "plain.example"), ("系统", "notnetflix.com")})
        eq("真内核: 直出仍会查 IPv6 地址", ("系统", "plain.example", 28) in ASKED, True)
    finally:
        p.kill()
        p.wait()

# ══ 5. 关掉 ═════════════════════════════════════════════════════════════════
okp, msg = bot.set_wda_mode(False)
bot.apply_sb(lambda c: c["route"].__setitem__("final", "jp"))
eq("关掉 WDA: 内核配置与从没开过时逐字节相同", (okp, Path(bot.MIHOMO_CFG).read_bytes() == before), (True, True))

shutil.rmtree(TMP, ignore_errors=True)
print("test-wda-dns.py: 通过 %d, 失败 %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
