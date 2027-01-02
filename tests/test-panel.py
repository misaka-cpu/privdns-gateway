#!/usr/bin/env python3
"""网页观测面板(zashboard)退役后的收尾: 旧版留下的开启态要收干净, 自定义的不许碰。"""
import importlib.util
import copy
import io
import json
import os
import sys
import tarfile
import tempfile
from pathlib import Path
import tmpguard          # 一次性临时目录: 建了就登记, 退出即清

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("pdg_bot", ROOT / "deploy/bot/pdg-bot.py")
bot = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(bot)

# ── clash_get: 有 secret 带 Bearer, 无 secret 不带 ──────────────────────────
cap = {}
def fake_urlopen(req, timeout=None):
    cap["auth"] = req.get_header("Authorization")
    class R:
        def __enter__(s): return s
        def __exit__(s, *a): pass
        def read(s): return b'{"v":1}'
    return R()
bot.urllib.request.urlopen = fake_urlopen

bot.load = lambda: {"experimental": {"clash_api": {"external_controller": "127.0.0.1:9090"}}}
bot.clash_get("/version")
assert cap["auth"] is None, "无 secret 不该带 Authorization"
bot.load = lambda: {"experimental": {"clash_api": {"secret": "S3CR3T"}}}
bot.clash_get("/version")
assert cap["auth"] == "Bearer S3CR3T", ("有 secret 应带 Bearer", cap["auth"])
print("[OK]   clash_get 按 secret 带/不带 Bearer")

# ── 三种归属: 关闭 / 本项目开启 / 用户自定义 ─────────────────────────────────
ZIP = "https://github.com/Zephyruso/zashboard/releases/download/v3.15.0/dist-no-fonts.zip"
def on_cfg(url=ZIP):
    api = {"external_controller": "0.0.0.0:9090", "secret": "S3", "external_ui": bot.UI_DIST}
    if url:
        api["external_ui_download_url"] = url
    return {"experimental": {"clash_api": api}}
OFF = {"experimental": {"clash_api": {"external_controller": "127.0.0.1:9090"}}}
custom_start = {"experimental": {"clash_api": {
    "external_controller": "0.0.0.0:9999", "secret": "KEEP", "external_ui": "/srv/ui"}}}
assert bot._panel_state(OFF) == "off" and bot._panel_state(custom_start) == "custom"
assert bot._panel_state(on_cfg()) == "on" and bot._panel_state(on_cfg("")) == "on", "更早的版本没写下载地址, 也算本项目的"
assert bot._panel_state(on_cfg(ZIP.replace("v3.15.0", "v3.10.0"))) == "on", "旧版本号写出来的也要能收回"
assert bot._panel_state(on_cfg("https://example.com/ui.zip")) == "custom"
print("[OK]   认得出本项目写的开启态(含更早的形态), 别的一律算自定义")

class _R:
    def __init__(self, out="", rc=0, err=""):
        self.stdout, self.returncode, self.stderr = out, rc, err

# ── 启动收尾 ────────────────────────────────────────────────────────────────
class FakeTimer:
    made = []
    def __init__(self, interval, function, args=()):
        self.interval, self.function, self.args, self.started = interval, function, args, False
        FakeTimer.made.append(self)
    def start(self): self.started = True
bot.threading.Timer = FakeTimer
box = tmpguard.mkdtemp()
bot.UI_DIR = os.path.join(box, "ui"); bot.UI_DIST = os.path.join(bot.UI_DIR, "dist")
bot.UI_META = os.path.join(bot.UI_DIR, ".pdg-zashboard.json"); bot.MIHOMO_CFG = os.path.join(box, "config.yaml")
RULE = 'ip saddr 172.22.0.0/16 tcp dport 9090 accept comment "pdg-panel" # handle %d'
OTHER = 'ip saddr 172.22.0.0/16 tcp dport { 443, 853 } accept # handle 7'
fw = {"rules": [], "del_rc": 0, "list_rc": 0, "cmds": []}
def fake_nft(cmd):
    fw["cmds"].append(cmd)
    if "delete" in cmd:
        if fw["del_rc"] == 0:
            fw["rules"] = [r for r in fw["rules"] if not r.endswith("handle " + cmd[-1])]
        return _R("", fw["del_rc"], "nope" if fw["del_rc"] else "")
    return _R("\n".join(fw["rules"]), fw["list_rc"], "no table" if fw["list_rc"] else "")
bot.sh = fake_nft
def put_ui():
    os.makedirs(os.path.join(bot.UI_DIST, "assets"), exist_ok=True)
    for rel, body in (("index.html", "<html>"), ("assets/a.js", "x=1")):
        Path(bot.UI_DIST, rel).write_text(body, encoding="utf-8")
    Path(bot.UI_META).write_text(json.dumps({"version": "v3.15.0", "tree_sha256": bot._ui_fingerprint(bot.UI_DIST)}), encoding="utf-8")
def scene(cfg, rules=(), yaml="external-controller: 127.0.0.1:9090\n", apply_ok=True):
    st = {"cfg": copy.deepcopy(cfg), "applied": 0}
    def apply(mod):
        st["applied"] += 1
        if not st["ok"]:
            return False, "内核没起来"
        mod(st["cfg"])
        Path(bot.MIHOMO_CFG).write_text("external-controller: 127.0.0.1:9090\n", encoding="utf-8")
        return True, ""
    st["ok"] = apply_ok
    bot.load = lambda: st["cfg"]; bot.apply_sb = apply
    Path(bot.MIHOMO_CFG).write_text(yaml, encoding="utf-8")
    fw.update(rules=list(rules), del_rc=0, list_rc=0, cmds=[]); FakeTimer.made.clear()
    return st

put_ui()
st = scene(on_cfg(), [OTHER, RULE % 15, RULE % 16], "external-controller: 0.0.0.0:9090\nsecret: S3\n")
assert bot._panel_retire() is True and st["applied"] == 1 and st["cfg"] == OFF, st
assert fw["rules"] == [OTHER], "只删 pdg-panel 那几条, 别的放行不能动"
assert not os.path.exists(bot.UI_DIR) and not FakeTimer.made
print("[OK]   升级时面板还开着 → 收回本机 + 撤放行 + 删网页文件")

st = scene(OFF, [OTHER])
assert bot._panel_retire() is True and st["applied"] == 0 and len(fw["cmds"]) == 1 and fw["rules"] == [OTHER]
print("[OK]   没开过面板的机器: 什么都不改, 不重启内核")

st = scene(OFF, [OTHER], "external-controller: 0.0.0.0:9090\nsecret: S3\nexternal-ui: /etc/sing-box/ui/dist\n")
assert bot._panel_retire() is True and st["applied"] == 1 and "0.0.0.0" not in Path(bot.MIHOMO_CFG).read_text()
print("[OK]   模型是关的、内核那份还开着(旧快照回滚回来的) → 重渲收回")

put_ui(); st = scene(custom_start, [OTHER, RULE % 15], "external-controller: 0.0.0.0:9090\n")
assert bot._panel_retire() is True and st["applied"] == 0 and st["cfg"] == custom_start
assert not fw["cmds"] and os.path.isfile(os.path.join(bot.UI_DIST, "index.html")) and not FakeTimer.made
print("[OK]   自定义 clash_api: 配置、防火墙、文件都不碰")

# 读模型时还是本项目的, 到真正改的时候已经被人改成自定义 → 锁内那次复核必须拦下
try:
    bot._panel_close_config(copy.deepcopy(custom_start)); raise AssertionError("应当中止")
except bot._PanelOwnershipError:
    print("[OK]   锁内复核归属, 不覆盖刚被改成自定义的配置")

put_ui(); st = scene(on_cfg(), [RULE % 15], apply_ok=False)
assert bot._panel_retire() is False and fw["rules"] == [RULE % 15] and os.path.exists(bot.UI_DIST)
t = FakeTimer.made[-1]
assert t.started and t.daemon and t.interval == bot.PANEL_RETRY_SECONDS and len(FakeTimer.made) == 1
st["ok"] = True; fw["del_rc"] = 1; t.function(*t.args)
assert st["cfg"] == OFF and len(FakeTimer.made) == 2, "配置收回了、放行没撤掉 → 还得再试"
def nft_boom(cmd): raise TimeoutError("nft")
bot.sh = nft_boom; t = FakeTimer.made[-1]; t.function(*t.args)
assert len(FakeTimer.made) == 3, "nft 直接抛异常也算没收成, 照样再试"
bot.sh = fake_nft; fw["del_rc"] = 0; t = FakeTimer.made[-1]; t.function(*t.args)
assert not fw["rules"] and not os.path.exists(bot.UI_DIR) and len(FakeTimer.made) == 3, "收干净了就不再排"
print("[OK]   没收成 → 每 60 秒再试, 收干净就停")

scene(OFF); fw["list_rc"] = 1
assert bot._panel_retire() is False and not FakeTimer.made
def boom(): raise ValueError("bad json")
scene(OFF); bot.load = boom
assert bot._panel_retire() is False and not FakeTimer.made
print("[OK]   没开过面板的机器读不到防火墙 / 配置: 记一行日志, 不反复重试, 不拦 bot 启动")

put_ui(); Path(bot.UI_DIST, "index.html").write_text("mine", encoding="utf-8"); scene(OFF)
assert bot._panel_retire() is True and Path(bot.UI_DIST, "index.html").read_text() == "mine"
put_ui(); Path(bot.UI_DIR, "note").write_text("x", encoding="utf-8"); scene(OFF)
assert bot._panel_retire() is True and os.listdir(bot.UI_DIR) == ["note"]
os.unlink(os.path.join(bot.UI_DIR, "note")); put_ui(); scene(on_cfg()); real_rm = bot.shutil.rmtree
def rm_boom(*a, **k): raise PermissionError("ro")
bot.shutil.rmtree = rm_boom
assert bot._panel_retire() is True and not FakeTimer.made, "几个静态文件删不掉, 不为它每分钟重试"
bot.shutil.rmtree = real_rm
print("[OK]   网页文件被换过就留着; 目录里有别的东西就只删自己的")

# ── 备份/恢复净化项目临时面板状态；自定义配置保持原样 ───────────────────────
managed = {"experimental": {"clash_api": {
    "external_controller": "0.0.0.0:9090", "secret": "TEMP",
    "external_ui": bot.UI_DIST, "external_ui_download_url": ZIP}},
    "route": {"rules": []}}
san = copy.deepcopy(managed)
assert bot._panel_sanitize_config(san) is True
assert san["experimental"]["clash_api"] == {"external_controller": "127.0.0.1:9090"}
custom_san = copy.deepcopy(custom_start); custom_before = copy.deepcopy(custom_san)
assert bot._panel_sanitize_config(custom_san) is False and custom_san == custom_before

with tempfile.TemporaryDirectory() as td:
    sb = os.path.join(td, "config.json")
    Path(sb).write_text(json.dumps(managed), encoding="utf-8")
    bot.SB = sb; bot.BACKUP_FILES = [sb]; bot.RS_DIR = os.path.join(td, "missing-rs")
    blob = bot.backup_blob()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        backed = json.load(tar.extractfile(sb.lstrip("/")))
    assert backed["experimental"]["clash_api"] == {"external_controller": "127.0.0.1:9090"}

with tempfile.TemporaryDirectory() as td:
    # 恢复现在是一笔 pdgtx 事务, 目标是**镜像的 /etc 结构**(根可换, 结构不可换) —— 按镜像树铺路,
    # 并把事务根/锁指进沙箱。测的仍是"恢复会不会把受管面板配置搬过来"。
    for d in ("/etc/sing-box", "/etc/mihomo", "/etc/mosdns/rules", "/opt/pdg-bot",
              "/run", "/var/lib/privdns-gateway"):
        os.makedirs(td + d, exist_ok=True)
    os.environ["PDG_TX_FSROOT"] = td
    os.environ["PDG_TX_ROOT"] = td + "/var/lib/privdns-gateway/tx"
    os.environ["PDG_LOCKFILE"] = td + "/run/pdg.lock"
    os.environ["PDG_STABLE_SAMPLES"] = "1"
    for m in list(sys.modules):
        if m.startswith("pdgtx"):
            del sys.modules[m]
    sb = td + "/etc/sing-box/config.json"
    mos = td + "/etc/mosdns/config.yaml"
    Path(sb).write_text(json.dumps({"experimental": {"clash_api": {
        "external_controller": "127.0.0.1:9090"}}, "route": {"rules": []},
        "outbounds": [{"type": "direct", "tag": "direct"}]}), encoding="utf-8")
    Path(mos).write_text("log: {level: info}\n", encoding="utf-8")
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        # 备份里的 model 现在要过事务的 json_model 校验(缺 outbounds/route 直接判不是本项目
        # 的数据模型), 所以补上最小骨架 —— 本用例关心的仍是 clash_api 那一段。
        data = json.dumps({**managed, "outbounds": [{"type": "direct", "tag": "direct"}],
                           "route": {"rules": [], "final": "direct"}}).encode()
        info = tarfile.TarInfo("etc/sing-box/config.json"); info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    bot.SB = sb; bot.MOSDNS_CONF = mos; bot.RS_DIR = td + "/etc/sing-box/rs"
    bot.RS_META = td + "/opt/pdg-bot/rulesets.json"
    bot.LOCKFILE = os.environ["PDG_LOCKFILE"]
    bot.MIHOMO_DIR = td + "/etc/mihomo"; bot.MIHOMO_CFG = bot.MIHOMO_DIR + "/config.yaml"
    bot.sh = lambda cmd: _R()
    bot._svc_active = lambda *a, **k: True
    # 沙箱里没有真 systemd: 给事务一个假的 systemctl(它是直接 subprocess 调的, 换 bot.sh 没用)
    _bin = td + "/bin"
    os.makedirs(_bin, exist_ok=True)
    with open(_bin + "/systemctl", "w") as f:
        f.write("#!/bin/sh\ncase \"$1\" in is-active) echo active;; show) echo 0;; esac\nexit 0\n")
    os.chmod(_bin + "/systemctl", 0o755)
    os.environ["PATH"] = _bin + os.pathsep + os.environ["PATH"]
    _tx = bot._pdgtx()
    _tx.svc_stable = lambda unit, **k: (True, "")            # 沙箱里没有真 systemd
    _tx.health_snapshot = lambda services, relax_units=(): {"svc:" + u: True for u in services}
    # before-image 现在会带返回码去问 systemd(ActiveState/UnitFileState/NRestarts)。
    # 这些用例本来就不测 systemd, 沙箱里也没有真 unit —— 给它一份确定的应答, 免得"查不到"
    # 触发 fail-closed(那条判据本身由 test-config-transaction-faults.py 专门验)。
    _tx._svc_prop_ex = lambda unit, prop: (
        {"ActiveState": "active", "UnitFileState": "enabled", "NRestarts": "0"}.get(prop, ""), True)
    _tx.VALIDATORS["mihomo_check"] = lambda path, data, ctx: (True, "")
    _tx.VALIDATORS["mosdns_probe"] = lambda path, data, ctx: (True, "")
    ok, err = bot.restore_from(raw.getvalue())
    assert ok, err
    restored = json.loads(Path(sb).read_text(encoding="utf-8"))
    assert restored["experimental"]["clash_api"] == {"external_controller": "127.0.0.1:9090"}
print("[OK]   备份与恢复均净化受管面板；自定义配置不动")

# ── 菜单 / 旧按钮 ────────────────────────────────────────────────────────────
src = (ROOT / "deploy/bot/pdg-bot.py").read_text(encoding="utf-8")
ops = json.dumps(bot._nav("ops")[1], ensure_ascii=False)
assert "观测面板" not in ops and '"panel' not in ops, "运维菜单里不该再有这个入口"
assert '"krn"' in ops and '"plat"' in ops, "同一行的内核 / 手机平台不能跟着丢"
pages = []
bot.edit = lambda chat, mid, text, kb=None: pages.append((text, json.dumps(kb, ensure_ascii=False)))
bot.apply_sb = lambda mod: (_ for _ in ()).throw(AssertionError("点旧按钮不能动配置"))
for data in ("panel", "panel:on:10", "panel:on:30", "panel:on:0", "panel:off"):
    pages.clear(); bot.handle_cb(1, 2, data)
    assert len(pages) == 1 and "已移除" in pages[0][0], (data, pages)
    assert '"conn"' in pages[0][1] and '"klog"' in pages[0][1], "要给出新的去处"
print("[OK]   菜单入口已撤; 旧消息里的五种按钮都答复去哪看, 不动配置")

body = src.split("\ndef main():", 1)[1]
assert body.index("_panel_retire()") < body.index('post("getUpdates"'), "收尾要在开始收消息之前"
for gone in ("_ensure_zashboard", "ZASH_SHA", "dist-no-fonts.zip\"", "def set_panel", '"insert", "rule", "inet", "pdg", "input", "ip"'):
    assert gone not in src, "开面板那条路没拆干净: " + gone
assert "zashboard" not in (ROOT / "lib/versions.sh").read_text(encoding="utf-8").lower(), "版本清单里还钉着它"
print("[OK]   启动先收尾; 下载 / 开启 / 放行的代码与版本钉值都没了")

# ── test_exits: mihomo 下 direct 出口(jp)映射到内建 DIRECT 查延迟(修 "❌ jp 超时/不通") ──
_qpaths = []
bot.clash_up = lambda: True
bot.clash_get = lambda path: (_qpaths.append(path) or {"delay": 9})
bot.load = lambda: {"outbounds": [{"tag": "jp", "type": "direct"},
                                  {"tag": "hk", "type": "shadowsocks", "server": "1.1.1.1", "server_port": 8388}]}
out = bot.test_exits()
assert "/proxies/DIRECT/delay" in " ".join(_qpaths), "mihomo 下 direct 出口(jp)应查内建 DIRECT"
assert "/proxies/hk/delay" in " ".join(_qpaths), "代理出口名不变"
assert "<b>jp</b>" in out and "<b>hk</b>" in out, "显示仍用原出口名"
print("[OK]   测出口: mihomo direct→DIRECT 映射")

print("panel regression OK")
