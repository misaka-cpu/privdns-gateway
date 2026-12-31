#!/usr/bin/env python3
"""iOS 描述文件生命周期的 Bot / CLI 交互 —— 行为验证。

两条硬要求贯穿全篇:
  1. **绝不声称设备状态**。服务器不知道 iPhone 上此刻装的是哪一版, 所以每一屏文案都不许
     出现"已安装""设备已是最新""更新已生效""已替换手机上的旧描述文件"这类断言;
  2. **Android 一律看不到也用不了**。不只是隐藏按钮 —— 旧消息里的按钮被点、命令被打,
     后端也要拒, 并且不产生任何文件、不写任何记录。
"""
import hashlib
import importlib.util as u
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path
import tmpguard          # 一次性临时目录: 建了就登记, 退出即清

ROOT = Path(__file__).resolve().parents[1]
import sys as _pdg_sys; _pdg_sys.path.insert(0, str(ROOT) + "/tests")  # noqa: E702
import pdg_source  # noqa: E402  共享 pdg.sh 源码入口(建议 4 第 0 步; 拆分后给出拼回的整份)
BOTDIR = str(ROOT / "deploy" / "bot")
TMPL = str(ROOT / "deploy/ios/pdg-dot-ondemand.mobileconfig.tmpl")

PASS = [0]
FAIL = [0]
TMPS = []


def ok(m):
    print("[OK]   " + m)
    PASS[0] += 1


def bad(m):
    print("[FAIL] " + m)
    FAIL[0] += 1


# 服务器无从知道、因而一句都不许说的话。
FORBIDDEN = ("已安装", "已经安装", "设备已是最新", "已是最新版", "更新已在手机生效",
             "已在手机生效", "已成功替换", "已替换手机上", "手机上已", "已生效在手机")


def check_wording(label, *texts):
    blob = "\n".join(t for t in texts if t)
    hit = [w for w in FORBIDDEN if w in blob]
    if hit:
        bad("%s 出现了服务器无法知道的设备状态断言: %s" % (label, ", ".join(hit)))
    return not hit


ROOTFS = tmpguard.mkdtemp(prefix="iosux-")
TMPS.append(ROOTFS)
os.makedirs(ROOTFS + "/etc/privdns-gateway", exist_ok=True)
os.makedirs(ROOTFS + "/run", exist_ok=True)
os.environ["PDG_TX_FSROOT"] = ROOTFS
os.environ["PDG_LOCKFILE"] = ROOTFS + "/run/privdns-gateway.lock"

sys.path.insert(0, BOTDIR)
spec = u.spec_from_file_location("pdg_bot", str(ROOT / "deploy/bot/pdg-bot.py"))
bot = u.module_from_spec(spec)
spec.loader.exec_module(bot)

META = ROOTFS + "/etc/privdns-gateway/ios-profile.json"
ART = ROOTFS + "/var/lib/privdns-gateway/ios-profile"
bot.iosstate.META = META
bot.iosstate.ART_DIR = ART

SENT = []
EDITS = []
PLAIN = []


def setup(platform="ios"):
    SENT.clear(); EDITS.clear(); PLAIN.clear()
    bot.send_document = lambda chat, name, data, cap="": SENT.append((name, data, cap))
    bot.edit = lambda chat, mid, text, kb=None: EDITS.append((text, kb))
    bot.send = lambda chat, text, kb=None: EDITS.append((text, kb))
    bot.send_plain = lambda chat, text: PLAIN.append(text)
    bot.answer_cb_async = lambda *a, **k: None
    bot.state = {}
    bot._platform = lambda: platform
    bot._dot_host = lambda: "dot.example.com"
    bot._server_ip = lambda: "203.0.113.10"
    bot._mitm_enabled_domains = lambda: []
    bot.IOS_TMPL = TMPL


def kb_cbs(kb):
    return [b.get("callback_data") for row in (kb or {}).get("inline_keyboard", []) for b in row]


def reset_state():
    for p in (META, os.path.join(ART, "current.mobileconfig"),
              os.path.join(ART, "previous.mobileconfig")):
        try:
            os.unlink(p)
        except OSError:
            pass


# ── 1. 首次生成: 先问"以前装过吗", 不擅自决定 ─────────────────────────────
setup()
reset_state()
bot.handle_cb(1, 2, "iosgen")
txt, kb = EDITS[-1]
if not SENT and "iosgen:legacy" in kb_cbs(kb) and "iosgen:fresh" in kb_cbs(kb):
    ok("首次生成先问「以前装过吗」, 此时还没有生成任何文件")
else:
    bad("首次生成没有问, 或者已经先斩后奏: sent=%d cbs=%r" % (len(SENT), kb_cbs(kb)))
check_wording("首次询问页", txt) and ok("首次询问页文案不声称设备状态")
if "另一个" in txt and "删" in txt:
    ok("询问页说清了后果: 不删旧的就会变成**另一个**描述文件")
else:
    bad("询问页没说清后果")

# 选"没装过" → 直接生成, 不显示迁移提示
setup()
reset_state()
bot.handle_cb(1, 2, "iosgen:fresh")
meta = json.load(open(META, encoding="utf-8"))
if SENT and SENT[0][0] == "PrivDNS-Gateway.mobileconfig" and not meta["migration_pending"]:
    ok("选「没装过」→ 直接生成并发送, 不提示迁移")
else:
    bad("没装过的路径不对: sent=%r pending=%s" % ([s[0] for s in SENT], meta.get("migration_pending")))
if meta["current"]["sent_at"]:
    ok("发送成功之后才记 sent_at(记的是「我们发了」, 不是「手机装了」)")
else:
    bad("sent_at 没记上")

# 选"装过" → 迁移提示 + 明确要求先删旧的
setup()
reset_state()
bot.handle_cb(1, 2, "iosgen:legacy")
meta = json.load(open(META, encoding="utf-8"))
cap = SENT[0][2] if SENT else ""
if meta["migration_pending"] and "删除旧的" in cap:
    ok("选「装过」→ 记为待迁移, 文件说明里要求先删除旧描述文件")
else:
    bad("迁移路径不对: pending=%s cap=%r" % (meta.get("migration_pending"), cap[:80]))
check_wording("迁移文件说明", cap) and ok("迁移文件说明不声称已替换旧文件")

# ── 2. 状态页 ──────────────────────────────────────────────────────────────
setup()
bot.handle_cb(1, 2, "ios")
txt, kb = EDITS[-1]
if "第 1 版" in txt and "无法确认" in txt:
    ok("状态页给出版本号并明说服务器无法确认设备上是什么")
else:
    bad("状态页内容不对: %r" % txt[:120])
if "iosack" in kb_cbs(kb):
    ok("待迁移时状态页有「旧描述文件已删除」按钮")
else:
    bad("缺少迁移确认按钮: %r" % kb_cbs(kb))
check_wording("状态页", txt) and ok("状态页文案不声称设备状态")

bot.handle_cb(1, 2, "iosack")
txt, kb = EDITS[-1]
meta = json.load(open(META, encoding="utf-8"))
if not meta["migration_pending"] and "服务器无法核实" in txt:
    ok("确认迁移只是记下用户的自述, 并明说服务器无从核实")
else:
    bad("迁移确认不对: pending=%s txt=%r" % (meta.get("migration_pending"), txt[:80]))

# ── 3. 重复生成不制造新版本 ───────────────────────────────────────────────
setup()
rev0 = json.load(open(META, encoding="utf-8"))["current"]["revision"]
bot.handle_cb(1, 2, "iosgen")
txt, kb = EDITS[-1]
meta = json.load(open(META, encoding="utf-8"))
if meta["current"]["revision"] == rev0 and "没有变化" in txt:
    ok("配置没变时再点一次: 重新发送同一版, 不产生新版本")
else:
    bad("重复生成造出了新版本: %d → %d" % (rev0, meta["current"]["revision"]))

# ── 4. 配置变了 → 新版本 + 差异 + 取回上一版 ──────────────────────────────
setup()
bot._dot_host = lambda: "dot.new.example"
bot.handle_cb(1, 2, "iosgen")
txt, kb = EDITS[-1]
meta = json.load(open(META, encoding="utf-8"))
if meta["current"]["revision"] == rev0 + 1 and "必须更新" not in txt:
    ok("DoT 域名变了 → 生成第 %d 版" % meta["current"]["revision"])
else:
    bad("换域名后的行为不对: rev=%d" % meta["current"]["revision"])
if "iosdiff" in kb_cbs(kb) and "iosprev" in kb_cbs(kb):
    ok("有上一版之后, 状态页出现「对比」和「取回上一版」")
else:
    bad("缺少对比/取回按钮: %r" % kb_cbs(kb))

bot.handle_cb(1, 2, "iosdiff")
txt, _ = EDITS[-1]
if "DoT 主机名" in txt and "dot.example.com" in txt and "dot.new.example" in txt:
    ok("差异是字段级的, 直接给出旧值 → 新值")
else:
    bad("差异输出不对: %r" % txt[:150])
check_wording("差异页", txt) and ok("差异页文案不声称设备状态")

setup()
bot.handle_cb(1, 2, "iosprev")
if SENT and SENT[0][0] == "PrivDNS-Gateway-prev.mobileconfig" and "不会因此回退" in SENT[0][2]:
    ok("取回上一版只是把旧文件再给一次, 并说明当前版本不会回退")
else:
    bad("取回上一版不对: %r" % ([s[0] for s in SENT],))
meta = json.load(open(META, encoding="utf-8"))
if meta["current"]["inputs"]["dot_host"] == "dot.new.example":
    ok("取回上一版之后, 服务器记录的当前版本没有变")
else:
    bad("取回上一版把当前版本改回去了")

# ── 4b. Bot 的「生成/更新」按钮不许清掉已配好的 SSID ──────────────────────
setup()
bot._dot_host = lambda: "dot.new.example"
bot.handle_cb(1, 2, "ios_ssid")            # 进入 SSID 输入流程(真的走回调)
bot.handle_text(1, "Home\nOffice")          # 再真的走文本处理
meta = json.load(open(META, encoding="utf-8"))
if meta["current"]["inputs"]["ssids"] == ["Home", "Office"]:
    ok("通过 Bot 文本流程配好强制直连名单: %s" % ", ".join(meta["current"]["inputs"]["ssids"]))
else:
    bad("SSID 没配上: %r" % meta["current"]["inputs"].get("ssids"))
rev_before = meta["current"]["revision"]
setup()
bot._dot_host = lambda: "dot.new.example"
bot.handle_cb(1, 2, "iosgen")               # 再点一次「生成/更新描述文件」
meta = json.load(open(META, encoding="utf-8"))
if meta["current"]["inputs"]["ssids"] == ["Home", "Office"] \
        and meta["current"]["revision"] == rev_before:
    ok("再点「生成/更新」→ 名单沿用, revision 不变(没有把用户配的东西悄悄抹掉)")
else:
    bad("按钮把 SSID 清掉了: ssids=%r rev=%s→%s"
        % (meta["current"]["inputs"].get("ssids"), rev_before, meta["current"]["revision"]))
setup()
bot._dot_host = lambda: "dot.new.example"
bot.handle_cb(1, 2, "ios")
txt, _ = EDITS[-1]
if "无需更新" in txt:
    ok("状态页也不再冒出幻影「建议更新」")
else:
    bad("状态页出现了谁也没做过的变化: %r" % txt[:160])

# ── 5. CA 只显示指纹 ──────────────────────────────────────────────────────
CA_DIR = tmpguard.mkdtemp(prefix="iosux-ca-")
TMPS.append(CA_DIR)
subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", CA_DIR + "/ca.key", "-out", CA_DIR + "/ca.crt", "-days", "1",
                "-subj", "/CN=PDG Test CA"], check=True,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
CA_PEM = open(CA_DIR + "/ca.crt", encoding="utf-8").read()
# 这两格原本是"状态页只显示根证书指纹前缀"与"WLOC 开着但 CA 读不到 → 报失败不发文件"。
# WLOC 位置改写已退役: 描述文件不再携带根证书, 两个场景都没有对象了。判据换成盯住退役
# 这一侧 —— 状态页里不该再出现任何根证书字样, 而且**任何**路径都发不出带根证书的文件。
setup()
bot._dot_host = lambda: "dot.new.example"
bot.handle_cb(1, 2, "iosgen")
bot.handle_cb(1, 2, "ios")
txt, _ = EDITS[-1]
if "含根证书" not in txt and "BEGIN CERTIFICATE" not in txt and "PRIVATE" not in txt:
    ok("状态页不再提根证书, 也没有证书正文/私钥")
else:
    bad("状态页仍在展示根证书: %r" % txt[:200])
if SENT and b"com.apple.security.root" not in SENT[-1][1]:
    ok("发出去的描述文件里没有根证书 payload")
else:
    bad("发出去的文件里仍有根证书 payload, 或压根没发出文件")

# ── 6. Android: 一个都不许露, 一个都不许动 ────────────────────────────────
before = open(META, "rb").read()
setup("android")
title, kb = bot._nav("client")
if "ios" not in kb_cbs(kb) and "描述文件" not in title:
    ok("Android 客户端菜单没有 iOS 描述文件入口")
else:
    bad("Android 菜单露出了 iOS 入口: %r" % kb_cbs(kb))
for data in ("ios", "ios_ssid", "iosgen", "iosgen:fresh", "iosgen:legacy",
             "iosdiff", "iosprev", "iosack"):
    SENT.clear()
    bot.handle_cb(1, 2, data)
    if SENT:
        bad("Android 上 %s 竟然发了文件" % data)
        break
else:
    ok("Android 上 8 个 iOS 回调全被后端门控拦下, 一个文件都没发")
if open(META, "rb").read() == before:
    ok("Android 上这些操作没有改动任何生命周期记录")
else:
    bad("Android 上竟然改了记录")

setup("android")
bot.handle_msg = getattr(bot, "handle_msg", None)
try:
    bot._ios_generate()
    bad("Android 上 _ios_generate 没有抛错")
except RuntimeError:
    ok("Android 上最底层的 _ios_generate 直接抛错(绕过按钮也没用)")

# ── 7. CLI 与 Bot 共用同一份记录和同一套措辞 ──────────────────────────────
ST = str(ROOT / "deploy/bot/iosstate.py")
env = dict(os.environ, PDG_TX_FSROOT=ROOTFS, PDG_LOCKFILE=ROOTFS + "/run/privdns-gateway.lock")
r = subprocess.run([sys.executable, ST, "status"], capture_output=True, text=True,
                   timeout=120, env=env)
if r.returncode == 0 and "第 " in r.stdout and "无法确认" in r.stdout:
    ok("CLI status 读的是同一份记录, 并同样声明服务器无法确认设备状态")
else:
    bad("CLI status 不对: rc=%d %r" % (r.returncode, r.stdout[:150]))
check_wording("CLI status", r.stdout) and ok("CLI status 文案不声称设备状态")

r = subprocess.run([sys.executable, ST, "diff"], capture_output=True, text=True,
                   timeout=120, env=env)
meta = json.load(open(META, encoding="utf-8"))
want = ["第 %d 版 → 第 %d 版" % (meta["previous"]["revision"], meta["current"]["revision"])]
want += [bot.iosstate.FIELD_LABEL[k]
         for k, _, _, _ in bot.iosstate.diff_fields(meta["previous"]["inputs"],
                                                    meta["current"]["inputs"])]
# 等级标签由**字段自己的分级**推出来, 不写死"必须更新" —— 写死的话, 分级表一改这条就
# 变成在验一个巧合。(退役前这里之所以恒是"必须更新", 是因为那两版之间换过根证书。)
_lv = [bot.iosstate.LEVEL_LABEL[bot.iosstate.FIELD_LEVELS.get(k, bot.iosstate.REQUIRED)]
       for k, _, _, _ in bot.iosstate.diff_fields(meta["previous"]["inputs"],
                                                  meta["current"]["inputs"])]
if r.returncode == 0 and all(w in r.stdout for w in want) and _lv \
        and all(x in r.stdout for x in _lv):
    ok("CLI diff 逐字段列出 %s, 并标了各自的更新等级(%s)"
       % ("、".join(want[1:]), "、".join(sorted(set(_lv)))))
else:
    bad("CLI diff 不对: rc=%d 缺 %r / 等级 %r\n%s"
        % (r.returncode, [w for w in want if w not in r.stdout],
           [x for x in _lv if x not in r.stdout], r.stdout[:200]))
if "BEGIN CERTIFICATE" not in r.stdout and "PRIVATE" not in r.stdout \
        and "wloc" not in r.stdout:
    ok("CLI diff 里没有证书正文、没有私钥, 也没有 WLOC 残留字段")
else:
    bad("CLI diff 输出了证书正文/私钥/WLOC 残留")

out = ROOTFS + "/prev.mobileconfig"
r = subprocess.run([sys.executable, ST, "previous", "--out", out], capture_output=True,
                   text=True, timeout=120, env=env)
if r.returncode == 0 and open(out, "rb").read() == \
        open(os.path.join(ART, "previous.mobileconfig"), "rb").read():
    ok("CLI previous 取出的就是那份上一版产物")
else:
    bad("CLI previous 不对: rc=%d" % r.returncode)

# CLI 生成一次 → Bot 立刻看得到同一版本(共用记录, 不是各记各的)
rev_before = json.load(open(META, encoding="utf-8"))["current"]["revision"]
r = subprocess.run([sys.executable, ST, "generate", "--dot-host", "dot.cli.example",
                    "--server-ip", "203.0.113.10", "--template", TMPL,
                    "--out", ROOTFS + "/cli.mobileconfig"],
                   capture_output=True, text=True, timeout=120, env=env)
setup()
bot._dot_host = lambda: "dot.cli.example"
bot.handle_cb(1, 2, "ios")
txt, _ = EDITS[-1]
meta = json.load(open(META, encoding="utf-8"))
if r.returncode == 0 and meta["current"]["revision"] == rev_before + 1 \
        and ("第 %d 版" % meta["current"]["revision"]) in txt:
    ok("CLI 生成的版本 Bot 立刻看得到(同一份记录, 不是各记各的)")
else:
    bad("CLI/Bot 记录不同源: rc=%d rev=%d txt=%r" % (r.returncode,
                                                    meta["current"]["revision"], txt[:100]))

# ── 8. CLI 的平台门控 ─────────────────────────────────────────────────────
sh = subprocess.run(
    ["bash", "-c",
     "set -e; sed -n '/^ic_gate()/,/^}/p' \"$(bash tests/pdg-source-lib.sh path .)\" > ${TMPDIR:-/tmp}/icg.$$;"
     " . ${TMPDIR:-/tmp}/icg.$$; _pdg_platform(){ echo android; };"
     " ic_gate && echo ALLOWED || echo REFUSED; rm -f ${TMPDIR:-/tmp}/icg.$$"],
    capture_output=True, text=True, cwd=str(ROOT), timeout=120)
if "REFUSED" in sh.stdout and "仅 iOS 平台可用" in sh.stdout:
    ok("CLI 的 iOS 门控在 android 上拒绝(真的跑了那个函数)")
else:
    bad("CLI 门控没生效: %r" % sh.stdout[:150])

sh = subprocess.run(
    ["bash", "-c",
     "set -e; sed -n '/^ic_gate()/,/^}/p' \"$(bash tests/pdg-source-lib.sh path .)\" > ${TMPDIR:-/tmp}/icg2.$$;"
     " . ${TMPDIR:-/tmp}/icg2.$$; _pdg_platform(){ echo ios; };"
     " ic_gate && echo ALLOWED || echo REFUSED; rm -f ${TMPDIR:-/tmp}/icg2.$$"],
    capture_output=True, text=True, cwd=str(ROOT), timeout=120)
if sh.stdout.strip() == "ALLOWED":
    ok("CLI 的 iOS 门控在 ios 上放行")
else:
    bad("iOS 上被误拒: %r" % sh.stdout[:150])

pdg = open(pdg_source.path(ROOT), encoding="utf-8").read()
if "ic_gate || return 1" in pdg and pdg.count("ic_gate || return 1") >= 2:
    ok("cmd_ios 与 cmd_ios_state 都在门控之后才做事")
else:
    bad("有 iOS 命令没走门控")

# ── 9. 每个子命令都必须落到它该去的那条路 ─────────────────────────────────
# 两个方向的错都很贵, 而且都不报错:
#   · 只读子命令掉进默认分支 = 生成 + 装 qrencode + 开临时 8443 + 起 HTTP 服务。用户以为在
#     修一个文件, 实际上在生产机上开了个下载口;
#   · `previous` 只把文件写到服务器上而**不开下载通道** = 手机根本拿不到它, 可命令还在说
#     "已取出上一版" —— 看起来能用, 实际上只有 Telegram Bot 那条路能取回上一版。
# 子命令清单从 iosstate.py 自己的 argparse 取 —— 写死一份就等于"以后新增的照样漏"。
_help = subprocess.run([sys.executable, str(ROOT / "deploy/bot/iosstate.py"), "--help"],
                       capture_output=True, text=True, timeout=120).stdout
_m = re.search(r"\{([a-z,\-]+)\}", _help)
ALL_SUBS = [x for x in (_m.group(1).split(",") if _m else []) if x]
# `pdg ios` **不**暴露的内部子命令: cmd_rollback 在覆盖生产文件之前直接调它并传 --tree,
# 不走 cmd_ios 的分派。列在这里而不是悄悄跳过 —— 下面那条守卫会确认它确实是这个身份。
INTERNAL_SUBS = {"verify-restore"}
SUBS = [x for x in ALL_SUBS if x != "generate" and x not in INTERNAL_SUBS]
if len(SUBS) >= 5:
    ok("从 iosstate.py 的 argparse 取到 %d 个 generate 之外的子命令: %s" % (len(SUBS), ", ".join(SUBS)))
else:
    bad("取不到子命令清单: %r" % _help[:200])
_pdgsrc = open(pdg_source.path(ROOT), encoding="utf-8").read()
_disp = re.search(r"^cmd_ios_state\(\)\{.*?^\}", _pdgsrc, re.S | re.M)
for _s in sorted(INTERNAL_SUBS):
    if _s not in ALL_SUBS:
        bad("内部子命令 %s 已经不存在了, 这份豁免清单该清理" % _s)
    elif _disp and _s in _disp.group(0):
        bad("%s 被 cmd_ios_state 分派了, 它不该被当成内部子命令豁免" % _s)
    elif _s not in _pdgsrc:
        bad("内部子命令 %s 在 pdg.sh 里根本没被调用 —— 它是死代码还是漏接了?" % _s)
    else:
        ok("内部子命令 %s 确实不走 `pdg ios` 分派, 由别处(cmd_rollback)直接调用" % _s)

# 真的把 cmd_ios / cmd_ios_previous / ic_gate 抽出来跑一遍, 只把它依赖的外部动作换成桩。
HARNESS = r"""
set -u
grep -E '^IOS_TMPL='                 "$(bash tests/pdg-source-lib.sh path .)" >  ${TMPDIR:-/tmp}/iosdisp.$$
sed -n '/^ic_gate()/,/^}/p'          "$(bash tests/pdg-source-lib.sh path .)" >> ${TMPDIR:-/tmp}/iosdisp.$$
sed -n '/^cmd_ios_state()/,/^}/p'    "$(bash tests/pdg-source-lib.sh path .)" >> ${TMPDIR:-/tmp}/iosdisp.$$
sed -n '/^cmd_ios_previous()/,/^}/p' "$(bash tests/pdg-source-lib.sh path .)" >> ${TMPDIR:-/tmp}/iosdisp.$$
sed -n '/^cmd_ios()/,/^}/p'          "$(bash tests/pdg-source-lib.sh path .)" >> ${TMPDIR:-/tmp}/iosdisp.$$
need_root(){ :; }
_pdg_platform(){ echo ios; }
_pdg_module(){ echo /nonexistent/$1; }
_ios_dot_host(){ echo dot.example.com; }
_ios_server_ip(){ echo 203.0.113.10; }
_ios_internal_cidr(){ echo 172.22.0.0/16; }
c_g(){ echo "$*"; }; c_y(){ echo "$*"; }
PDG_IOS_LEGACY=n                   # 首次生成的那句问话在非交互场景下显式给出, 不卡住
# 只读路径的落点: 换成一句可识别的输出, 于是"走到了哪条分支"是**可观察**的
python3(){ shift; echo "READONLY:${1:-none}"; }   # 调用形态是 python3 <模块> <子命令> …
# 临时下载通道的落点: 同样给一句可识别的输出 —— "有没有给手机开取件的路"因此也是可观察的
_ios_offer_download(){ echo "CHANNEL:$1"; }
# 调用方现在先开会话(取锁/收残留/建本轮唯一目录)。这一格只问"子命令有没有落对分支",
# 所以把会话开场与收尾一并顶掉 —— 不顶的话它们是未定义命令, 现场长得像分发错了。
_ios_offer_session_begin(){ _IOS_OFFER_WWW="$(mktemp -d)"; _IOS_OFFER_ACTIVE=1; return 0; }
_ios_offer_teardown(){ rm -rf "${_IOS_OFFER_WWW:-}"; return 0; }
# 调用方现在经 _ios_offer_gen_run 启动生成器(它关锁 fd 并在会话目录里留下生成者身份)。
# 这一格只问调用方的控制流, 所以顶掉它、直接跑命令 —— 不顶的话它是未定义命令,
# 现场长得像"调用方分发错了"。
_ios_offer_gen_run(){ "$@"; }

# 生成路径上那些会真动机器的动作: 一旦被走到就立刻暴露
apt-get(){ echo "DANGER:apt-get $*"; return 1; }
qrencode(){ echo "DANGER:qrencode"; return 1; }
nft(){ echo "DANGER:nft $*"; return 1; }
# `mktemp -d` 得**真把目录建出来**。只回显一个路径的桩从来就不忠实, 只是旧代码不查;
# 调用方开始检查 -d 之后, 它就变成了"注入一次 mktemp 失败", 与本格要测的东西无关。
# 这个 harness 的输出经 head 截断, 会提前收到 SIGPIPE, 收尾函数跑不到 —— 所以目录
# 的清理挂在 EXIT 上, 否则每跑一次就在 /tmp 留一个空壳。
trap 'rm -rf "${TMPDIR:-/tmp}/iosdisp-www.$$"' EXIT
mktemp(){ local d=${TMPDIR:-/tmp}/iosdisp-www.$$; mkdir -p "$d"; echo "$d"; }
# shellcheck source=/dev/null
. ${TMPDIR:-/tmp}/iosdisp.$$
rm -f ${TMPDIR:-/tmp}/iosdisp.$$
IOS_TMPL="$2"
cmd_ios ${1:+"$1"} 2>&1 | head -8
"""


def dispatch(sub=""):
    r = subprocess.run(["bash", "-c", HARNESS, "_", sub, TMPL], capture_output=True,
                       text=True, cwd=str(ROOT), timeout=120)
    return (r.stdout or "") + (r.stderr or "")


# 判据必须是**正向**的: "真的走到了只读分支"/"真的走到了下载通道"。第一版写成"没出现危险
# 标记"就假绿了 —— 没被分发的子命令在抽出的函数里因未定义变量提前退出, 同样不产生危险标记。
# previous 与其余五个的判据在这里是**反着的**: 它必须开通道, 它们必须不开。
_leaks = []
for sub in SUBS:
    out = dispatch(sub)
    want_channel = sub == "previous"
    if ("READONLY:" + sub) not in out or "DANGER:" in out \
            or (("CHANNEL:" in out) != want_channel):
        _leaks.append("%s → %s" % (sub, (out.strip().splitlines() or ["(无输出)"])[0][:70]))
if not _leaks:
    ok("%d 个子命令各就各位: previous 取到字节后开临时下载通道, 其余 %d 个只读且不开端口"
       % (len(SUBS), len(SUBS) - 1))
else:
    bad("这些子命令落错了地方(掉进默认分支, 或该开/不该开下载通道): %s" % "; ".join(_leaks))

# 手机取件只有一条路: `pdg ios`(当前版)与 `pdg ios previous`(上一版)必须是同一条。
_cur = dispatch("")
if "CHANNEL:" in _cur and "READONLY:generate" in _cur:
    ok("`pdg ios`(当前版)也走同一个 _ios_offer_download —— 两条路共用一处实现")
else:
    bad("当前版没走共用通道: %r" % _cur.strip()[:150])

_usage = re.search(r'echo "用法: pdg ios \{([^}]*)\}"', pdg)
_listed = set((_usage.group(1).split("|") if _usage else []))
if _listed == set(SUBS):
    ok("用法提示里列的子命令与实际支持的一致")
else:
    bad("用法提示与实际不符: 提示 %r 实际 %r" % (sorted(_listed), sorted(SUBS)))

# ── 10. 那条临时下载通道: 一处实现, 并且真的跑一遍 ─────────────────────────
# 复制一份的代价不是"多几行", 是**两份会分头长歪**: 加固(令牌、放行范围、超时)只改到一边,
# 另一边照旧, 而两边看起来都在正常工作。
_OFFER = re.search(r"^_ios_offer_download\(\)\{.*?^\}", pdg, re.S | re.M)
_OFFER = _OFFER.group(0) if _OFFER else ""
# 服务从 `python3 -m http.server` 换成了内置的精确路径 handler(它会列目录, 一次性 token
# 就白带了)。"一处实现"的标记随之改成那个常量的定义点。
_dup = [lbl for pat, lbl in (('python3 -c "$IOS_OFFER_SERVER"', "临时 HTTP"),
                             ("add rule inet pdg input", "临时 nft 放行"),
                             ("qrencode -t", "终端二维码"))
        if pdg.count(pat) != 1 or pat not in _OFFER]
if not _OFFER:
    bad("抽不到 _ios_offer_download —— 下载通道没有被收成一个函数")
elif _dup:
    bad("下载通道不是一处实现(这几样在别处还有一份, 或不在通道函数里): %s" % "、".join(_dup))
else:
    ok("临时 HTTP / nft 放行 / 二维码全仓各只有一处, 都在 _ios_offer_download 里")

# 真的把这个函数跑起来。会真动机器的三样(nft / qrencode / 起 HTTP 的 timeout)换成**真文件**
# 桩 —— 函数里是 `exec timeout …`, exec 只认可执行文件, shell 函数在这里换不掉它。
CH = tmpguard.mkdtemp(prefix="ioschan-")
TMPS.append(CH)
CHBIN = os.path.join(CH, "bin")
os.makedirs(CHBIN)
CHLOG = os.path.join(CH, "log")
CHREADY = os.path.join(CH, "ready")
CHSRC = os.path.join(CH, "prev.mobileconfig")
with open(CHSRC, "wb") as f:
    f.write(b"<?xml version=\"1.0\"?><plist><dict><key>prev</key></dict></plist>\n")
CHSHA = hashlib.sha256(open(CHSRC, "rb").read()).hexdigest()

for _name, _body in (
        # nft 要**有状态**: 产品加完放行会重新读链, 确认它确实在、且排在 tailscale0
        # 排除之后。只回显命令的桩会让那次复查读到空链, 于是通道判自己开失败 —— 现场
        # 长得像产品缺陷, 其实是桩太薄。
        ("nft", r"""#!/bin/bash
st="$CH_DIR/chain"
if [ ! -s "$st" ]; then cat > "$st" <<'BASE'
1|iif "lo" accept
2|ct state established,related accept
3|tcp dport 22 accept
4|iifname "tailscale0" return
BASE
fi
echo "nft $*" >> "$PDG_TEST_LOG"
next_handle(){ echo $(( $(cut -d'|' -f1 "$st" | sort -n | tail -1) + 1 )); }
render(){ local a out="" q=0
  for a in "$@"; do
    if [ "$q" = 1 ]; then out="$out \"$a\""; q=0
    else out="$out $a"; [ "$a" = comment ] && q=1; fi
  done; echo "${out# }"; }
# 产品现在用 `nft -j --echo --handle add rule …` 取回本轮规则的 handle。
# 形态取自 nftables v1.0.6 实测: {"nftables":[{"add":{"rule":{... "handle": N ...}}}]}
if [ "$1" = -j ] && [ "$2" = --echo ]; then
  [ "${PDG_TEST_NFT_FAIL:-}" = add ] && { echo "Error: could not add" >&2; exit 1; }
  # add 追加到链尾, insert 插到链首 —— 桩必须区分, 否则"改回 insert"这个变异
  # 在桩上看起来和 add 一模一样, 位置判据就成了摆设。
  shift 3; verb="$1"; shift 5
  nh=$(next_handle)
  if [ "$verb" = insert ]; then
    { echo "$nh|$(render "$@")"; cat "$st"; } > "$st.new"; mv "$st.new" "$st"
  else
    echo "$nh|$(render "$@")" >> "$st"
  fi
  if [ "${PDG_TEST_NO_HANDLE:-}" = 1 ]; then echo "{\"nftables\":[{\"add\":{\"rule\":{}}}]}"
  else printf "{\"nftables\":[{\"add\":{\"rule\":{\"handle\":%s}}}]}\n" "$nh"; fi
    exit 0
fi
case "$1" in
  -a) echo "table inet pdg {"; echo "	chain input {"
      while IFS='|' read -r h r; do [ -n "$h" ] && echo "		$r # handle $h"; done < "$st"
      echo "	}"; echo "}" ;;
  add) shift 5; nh=$(( $(cut -d'|' -f1 "$st" | sort -n | tail -1) + 1 ))
       echo "$nh|$(render "$@")" >> "$st" ;;
  delete) shift $(($# - 1)); grep -v "^$1|" "$st" > "$st.new" 2>/dev/null; mv "$st.new" "$st" ;;
esac
exit 0
"""),
        ("qrencode", '#!/bin/sh\necho "qrencode $*" >> "$PDG_TEST_LOG"\n'),
        # 产品去掉了外层 `timeout 600`(只保留服务脚本自带的 Timer), 所以桩挪到 python3,
        # 按被要求跑的东西分派。它记下自己被怎么调起来、服务目录里到底是什么, 然后变成那个
        # 可被 kill 的长命进程 —— "按回车即收"到底收没收干净, 靠它活着还是死了来判。
        ("python3", '#!/bin/bash\n'
                    'real=/usr/bin/python3\n'
                    'if [ "${1:-}" = -c ] && case "${2:-}" in *serve_forever*) true;; *) false;; esac; then\n'
                    '{ echo "srv-args=$(echo $*)"\n'
                    '  echo "serve-cwd=$PWD"\n'
                    '  echo "serve-files=$(ls)"\n'
                    '  echo "serve-sha=$(sha256sum -- *.mobileconfig | awk \'{print $1}\')"\n'
                    '  echo "serve-pid=$$"\n'
                    '} >> "$PDG_TEST_LOG"\n'
                    ': > "$PDG_TEST_READY"\n'
                    'args=(); for a in "$@"; do [ "$a" = 0.0.0.0 ] && a=127.0.0.1; args+=("$a"); done\n'
                    'exec "$real" "${args[@]}"\n'
                    'fi\n'
                    'exec "$real" "$@"\n')):
    _p = os.path.join(CHBIN, _name)
    with open(_p, "w", encoding="utf-8") as f:
        f.write(_body)
    os.chmod(_p, 0o755)

HARNESS_CH = r"""
set -u
sed -n '/^_ios_offer_download()/,/^}/p' "$(bash tests/pdg-source-lib.sh path .)" > "$CH_DIR/fn.sh"
# 收尾还原走 _nft_apply_main(它顺带把内网面板的白名单补回内核)。**抽取清单要跟着依赖走**
# —— 漏了它, 那次还原调到一个未定义的名字, nft 日志里就没有 `-f /etc/nftables.conf`,
# 断言看起来像"没还原防火墙"这个产品缺陷, 其实是夹具少抽了一个函数。
sed -n '/^_nft_apply_main()/,/^}/p'  "$(bash tests/pdg-source-lib.sh path .)" >> "$CH_DIR/fn.sh"
sed -n '/^_lan_nft_reapply()/,/^}/p' "$(bash tests/pdg-source-lib.sh path .)" >> "$CH_DIR/fn.sh"
# 收尾从"整表重载"改成"按标记精确删除"之后又多了三个依赖(见 tests/test-ios-offer-download-leak.py)。
# 漏抽任何一个, 现场都长成"产品没撤规则"的样子 —— 与真缺陷一模一样。
for _fn in _ios_offer_teardown _ios_offer_abort _ios_offer_nft_close \
           _ios_offer_session_begin _ios_offer_dir_ok \
           _ios_offer_chain _ios_offer_marks _ios_offer_rule_ok _ios_offer_ready \
           _ios_offer_lock_acquire _ios_offer_lock_release \
           _ios_offer_srv_alive _ios_offer_on_signal _ios_offer_reap_orphan _ios_offer_starttime _ios_offer_state_write \
           _ios_offer_root_ok _ios_offer_reap_dir _ios_offer_dir_pid \
          _ios_offer_proc_state _ios_offer_stop_pid _ios_offer_list _ios_offer_gen_run \
          _ios_offer_stop_child _ios_offer_proc_dead; do
  sed -n "/^$_fn()/,/^}/p" "$(bash tests/pdg-source-lib.sh path .)" >> "$CH_DIR/fn.sh"
done
# 常量也要跟着抽。`set -u` 下漏一个就是 unbound variable, 而那会让 _nft_apply_main 在
# 调 _lan_nft_reapply 时半途死掉 —— 表现同样是"没还原防火墙", 与漏抽函数一模一样。
# (_lan_nft_reapply 原先把这个路径写死在函数体里, 于是这里不抽也能跑; 路径收归常量之后
#  就不行了 —— 写死路径让夹具"碰巧能用", 那本身就是它该被改掉的理由之一。)
grep -E '^(LAN_NFT_CONF|IOS_OFFER_MARK|IOS_OFFER_LOCK|IOS_OFFER_STATE|IOS_OFFER_ROOT|IOS_OFFER_SENTINEL|IOS_OFFER_PIDFILE|IOS_OFFER_GENFILE)=' "$(bash tests/pdg-source-lib.sh path .)" >> "$CH_DIR/fn.sh"
# IOS_OFFER_PROBE 是多行常量, grep 抓不全 —— set -u 下就绪判据会当场炸。
sed -n "/^IOS_OFFER_PROBE='/,/^'$/p" "$(bash tests/pdg-source-lib.sh path .)" >> "$CH_DIR/fn.sh"
sed -n "/^IOS_OFFER_SERVER='/,/^'$/p" "$(bash tests/pdg-source-lib.sh path .)" >> "$CH_DIR/fn.sh"
grep -q 'IOS_OFFER_SERVER=' "$CH_DIR/fn.sh" || { echo "EXTRACT-FAIL"; exit 9; }
# 抽取自证: 函数**和常量**都要查。只查函数的话, 漏抽一个 IOS_OFFER_* 常量会变成 set -u 的
# 运行期报错, 现场长得像"服务永远不就绪"—— 本轮实测漏过一次(IOS_OFFER_STATE)。
missing=""
for fn in $(grep -oE '_ios_offer_[a-z_]+' "$CH_DIR/fn.sh" | sort -u); do
  grep -q "^$fn()" "$CH_DIR/fn.sh" || missing="$missing $fn"
done
for k in $(grep -oE '\bIOS_OFFER_[A-Z_]+' "$CH_DIR/fn.sh" | sort -u); do
  grep -qE "^$k=" "$CH_DIR/fn.sh" || missing="$missing \$$k"
done
[ -z "$missing" ] || { echo "EXTRACT-MISSING:$missing"; exit 9; }
c_g(){ echo "$*"; }; c_y(){ echo "$*"; }
# shellcheck source=/dev/null
. "$CH_DIR/fn.sh"
# 桩里的 HTTP 一起来就 touch ready, 这里的"回车"随之到达 —— 不靠 sleep 猜时序。
# 通道要求先开会话(取锁/收残留/建本轮唯一目录), 产物直接落进那个目录 —— 与真实调用方同序。
# `if ! cmd; then echo "$?"` 里的 $? 是取反之后的状态(恒 0), 所以先存再判。
_ios_offer_session_begin; _sb=$?
if [ "$_sb" -ne 0 ]; then echo "RC=$_sb"; exit "$_sb"; fi
cp "$CH_SRC" "$_IOS_OFFER_WWW/gen.mobileconfig"
# `exec 6>&-`: stdin 占位子进程在会话锁 fd 打开之后才 fork, 不关掉会一直攥着 flock。
_ios_offer_download "$_IOS_OFFER_WWW/gen.mobileconfig" 203.0.113.10 172.22.0.0/16 "这一份是**上一版**" \
  < <(exec 6>&-; n=0; while [ ! -e "$PDG_TEST_READY" ]; do sleep 0.05
        n=$((n+1)); [ "$n" -gt 200 ] && break; done)
echo "RC=$?"
"""
_chenv = dict(os.environ, PATH=CHBIN + os.pathsep + os.environ.get("PATH", ""),
              PDG_TEST_LOG=CHLOG, PDG_TEST_READY=CHREADY, CH_DIR=CH, CH_SRC=CHSRC,
              PDG_IOS_OFFER_LOCKFILE=os.path.join(CH, "offer.lock"),
              PDG_IOS_OFFER_STATEFILE=os.path.join(CH, "offer.state"),
              PDG_IOS_OFFER_ROOT=os.path.join(CH, "offerroot"), TMPDIR=CH)
_r = subprocess.run(["bash", "-c", HARNESS_CH], capture_output=True, text=True,
                    cwd=str(ROOT), timeout=180, env=_chenv)
_chout = (_r.stdout or "") + (_r.stderr or "")
_chlog = open(CHLOG, encoding="utf-8").read() if os.path.exists(CHLOG) else ""


def _lv(key):
    m = re.search(r"^%s=(.*)$" % re.escape(key), _chlog, re.M)
    return m.group(1).strip() if m else ""


# 命令行形态: `-c <精确路径 handler> 8443 /<tok>.mobileconfig <文件> 0.0.0.0`。
# 逐字比对整条太脆(脚本本身会随实现演进), 这里钉住不会变的三件: 端口、绑定地址、以及
# **不是** `-m http.server`(那正是被换掉的东西 —— 它会列目录)。
# 10 分钟超时改由服务脚本自带的 Timer 负责, 外层不再套 GNU timeout, 于是记录里的 PID 就是
# 真正听端口的那个进程, 身份核对与"停没停干净"不再分两层。
_ta = _lv("srv-args")
# 桩记的是**改写之前**的原样参数, 所以这里看到的绑定地址就是产品传的 0.0.0.0
# (访问范围由 nft 那条按源地址的放行来控, 这一点没有放宽)。
# 服务现在多收一个参数: 会话目录里的 pid 凭据路径 —— 服务自己把身份写进**已证明归属的
# 那个目录**, 于是"目录已建、运行期记录尚无"那段真空里也有据可查。所以绑定地址不再是
# 最后一个参数了。
if _ta.startswith("-c ") and " 8443 " in _ta and " 0.0.0.0 " in _ta \
        and _ta.endswith(".pdg-offer-pid") and "-m http.server" not in _ta:
    ok("下载通道起的是精确路径 handler(非 -m http.server), 绑 8443, 无外层 timeout 包装")
else:
    bad("HTTP 没按预期起: srv-args=%r\n%s" % (_lv("srv-args"), _chout[:300]))

_tok = re.match(r"^([0-9a-f]{12})\.mobileconfig$", _lv("serve-files"))
_url = "http://203.0.113.10:8443/%s.mobileconfig" % (_tok.group(1) if _tok else "?")
if _tok and _lv("serve-sha") == CHSHA and _url in _chout:
    ok("服务目录里只有那一份产物且逐字节相同, 路径是一次性随机名(同网段猜不到)")
else:
    bad("服务的内容/路径不对: files=%r sha=%r" % (_lv("serve-files"), _lv("serve-sha")))

_nft = re.findall(r"^nft (.*)$", _chlog, re.M)
# 放行改成**追加**(排在 tailscale0 排除之后)并带标记, 收尾按标记回查再精确删除 ——
# 三样的行为验证在 tests/test-ios-offer-download-leak.py, 这里只钉住"通道确实这么干了"。
_add = [i for i, x in enumerate(_nft)
        if x.endswith("add rule inet pdg input ip saddr 172.22.0.0/16 tcp dport 8443 "
                      "accept comment pdg-ios-offer")]
_close = [i for i, x in enumerate(_nft) if x == "-a list chain inet pdg input"]
if _add and _close and _close[-1] > _add[0]:
    ok("放行只对内网卡段开 8443 且带标记, 收尾时按标记回查并撤除")
else:
    bad("nft 动作不对: %r" % (_nft,))

if ("qrencode -o /opt/pdg-bot/ios-qr.png " + _url) in _chlog \
        and ("qrencode -t ANSIUTF8 " + _url) in _chlog:
    ok("二维码(终端 + PNG)指向的就是这一次的临时链接")
else:
    bad("二维码不对: %r" % [x for x in _chlog.splitlines() if x.startswith("qrencode")])

if _lv("serve-cwd") and not os.path.exists(_lv("serve-cwd")):
    ok("收尾时临时目录连同那份产物一起删掉了, 服务器上不留副本")
else:
    bad("临时目录还在: %r" % _lv("serve-cwd"))

_pid = int(_lv("serve-pid") or 0)
_alive = True
for _ in range(60):
    try:
        os.kill(_pid, 0)
    except OSError:
        _alive = False
        break
    except ValueError:
        break
    subprocess.run(["sleep", "0.05"], timeout=10)
if _pid and not _alive:
    ok("按回车即收: HTTP 进程当场就没了, 不是留着等 10 分钟超时")
else:
    bad("退出后 HTTP 进程还活着(pid=%s) —— 端口会一直开到超时" % _pid)
    if _pid:
        try:
            os.kill(_pid, 9)
        except OSError:
            pass

if "RC=0" in _chout and "这一份是**上一版**" in _chout:
    ok("通道把调用方给的附注原样带给用户, 正常收尾返回 0")
else:
    bad("通道收尾不对: %r" % _chout[-300:])

print("─" * 40)
print("通过 %d, 失败 %d" % (PASS[0], FAIL[0]))
for d in TMPS:
    shutil.rmtree(d, ignore_errors=True)
sys.exit(1 if FAIL[0] else 0)
