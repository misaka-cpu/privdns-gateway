#!/usr/bin/env python3
"""给人看的时刻一律是北京时间, 内部英文不上屏: 自检「配置事务」「DNS 去广告」「规则集」/ iOS 描述文件页与 pdg ios status /
pdg kernel status / pdg adblock status / 救援页。(「🧬 内核」页在 test-bot-kernel-page.py。)

机器读的那几份(--kv、meta.json、kernel.json)仍是 UTC 原样, 这里也钉住 —— 换算只发生在显示那一步。
"""
import importlib.util as u
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import tmpguard          # noqa: E402
PASS, FAIL = [0], [0]


def check(cond, m, got=None):
    (PASS if cond else FAIL)[0] += 1
    print(("[OK]   %s" if cond else "[FAIL] %s") % m + ("" if cond or got is None else "(实得 %r)" % (got,)))


W = tmpguard.mkdtemp(prefix="pdg-human-times.")
os.makedirs(os.path.join(W, "etc", "privdns-gateway")); os.makedirs(os.path.join(W, "run"))
PROFILE = os.path.join(W, "etc", "privdns-gateway", "profile.env")
Path(PROFILE).write_text("PDG_INTERNAL_CIDR=127.0.0.0/8\nPDG_SERVER_IP=127.0.0.1\n", encoding="utf-8")
os.environ.update(PDG_PROFILE_ENV=PROFILE, PDG_TX_FSROOT=W, PDG_LOCKFILE=os.path.join(W, "run", "l.lock"))
os.environ.setdefault("PDG_BOT_ALLOWED", "1")
sys.path.insert(0, str(ROOT / "deploy/bot"))
import checks            # noqa: E402
import iosstate          # noqa: E402
import kernelfollow      # noqa: E402
import pdgtx             # noqa: E402

UTC, CN = "2026-12-31T17:05:00Z", "北京时间 2027-01-01 01:05"      # 跨了一天、一月、一年

print("══ 1. 换算 ══")
for v, want in ((UTC, CN), (1798736700, CN), (1798736700.9, CN), ("昨天", "昨天"), ("2026-12-31 17:05", "2026-12-31 17:05"), ("", "")):
    check(checks.bj(v) == want, "%r → %r" % (v, want), checks.bj(v))
    check(iosstate.bj(v) == checks.bj(v), "iosstate.bj 与 checks.bj 一致: %r" % (v,), iosstate.bj(v))
r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import checks; sys.stdout.buffer.write(checks.bj(%r).encode())"
                    % (str(ROOT / "deploy/bot"), UTC)], capture_output=True, env={**os.environ, "LC_ALL": "C", "TZ": "America/New_York"})
check(r.stdout.decode() == CN, "换了时区与 C 语言环境也一样", r.stdout.decode() + r.stderr.decode()[-200:])

print("══ 2. 自检「配置事务」══")
pdgtx.pending_recovery = lambda *a, **k: []
pdgtx.leftover_materials = lambda *a, **k: []
for st, txt in (("COMMITTED", "已完成"), ("ROLLED_BACK", "未成功，已恢复原状"), ("ABORTED", "已取消"), ("PREPARING", "未执行")):
    pdgtx.list_tx = lambda *a, _s=st, **k: [{"op": "exit_del", "state": _s, "started_at": 1, "ended_at": 1798736700}]
    got = checks.check_transactions()
    check(got == ("ok", "配置事务", "没有未完成的操作，最近一次在%s，%s" % (CN, txt)), "%s → %s" % (st, txt), got)
pdgtx.list_tx = lambda *a, **k: [{"op": "x", "state": "PREPARING", "started_at": 1798736700, "ended_at": None}]
check(CN in checks.check_transactions()[2], "没有结束时刻就用开始时刻", checks.check_transactions())
pdgtx.list_tx = lambda *a, **k: []
check(checks.check_transactions() == ("ok", "配置事务", "没有未完成的操作，暂无记录"), "一次都没有", checks.check_transactions())

print("══ 2b. 自检「DNS 去广告」「规则集」══")
AD = os.path.join(W, "adblock"); os.makedirs(AD)
for n in ("effective_block.txt", "effective_list.txt", "infra_allow.txt", "ua.txt", "ub.txt"):
    Path(AD, n).write_text("domain:ads.example\n", encoding="utf-8")
Path(AD, "config.yaml").write_text(
    "  # >>> pdg-adblock managed block (plugins)\n  - tag: internal_sequence\n"
    "      # >>> pdg-adblock managed block (internal_sequence)\n      - exec: $adblock\n      - exec: $lazy_cache\n", encoding="utf-8")
checks.MOSDNS_CONF, checks.ADBLOCK_STATE_DIR = os.path.join(AD, "config.yaml"), AD
checks.ADBLOCK_USER_ALLOW, checks.ADBLOCK_USER_BLOCK = os.path.join(AD, "ua.txt"), os.path.join(AD, "ub.txt")
checks._adblock_intent = lambda: True
ab = checks._adblock_mod()
ab.infra_closure = lambda *a, **k: {"complete": True}
for stamp, want in ((UTC, CN), ("昨天", "昨天")):
    Path(AD, "meta.json").write_text(json.dumps({"count": 1, "updated": stamp}), encoding="utf-8")
    for old, level, txt in ((False, "ok", "已启用: 自定义 1 条，规则表 1 条，更新于%s"),
                            (True, "warn", "已启用（自定义 1 条，规则表 1 条），规则表更新于%s，已过期。请运行 sudo pdg adblock update。")):
        ab.list_is_stale = lambda *a, _o=old, **k: _o
        got = checks.check_adblock()
        check(got == (level, "DNS 去广告", txt % want), "去广告: %r, %s" % (stamp, "已过期" if old else "没过期"), got)
checks.RS_META, checks.MIHOMO_CFG = os.path.join(W, "rulesets.json"), os.path.join(W, "mihomo.json")
Path(checks.RS_META).write_text(json.dumps({"rs_a": {"label": "A", "url": "https://x.example/a.list"}}), encoding="utf-8")
Path(checks.MIHOMO_CFG).write_text("{}", encoding="utf-8")
# 内核给的时刻带小数秒, 时区跟着服务器走; 都要换算到同一个北京时间
for stamp, want in ((UTC, CN), ("2026-12-31T17:05:28.123456789Z", CN), ("2027-01-01T01:05:28.1+08:00", CN), ("2026-12-31T12:05:28-05:00", CN),
                    ("2026-12-31T17:05:28", "2026-12-31T17:05:28"), ("2026-13-40T17:05:28Z", "2026-13-40T17:05:28Z")):
    checks._clash_rule_providers = lambda _s=stamp: ({"rs_a": {"name": "rs_a", "ruleCount": 3, "updatedAt": _s}}, "")
    got = checks.check_rulesets()
    check(got == ("ok", "规则集", "共 1 个，均已加载，合计 3 条规则；最早更新于%s。" % want), "规则集: %s → %s" % (stamp, want), got)

print("══ 3. iOS 描述文件: 命令行与 Bot 页 ══")
CUR = {"revision": 2, "generated_at": UTC, "sent_at": UTC, "sha256": "0" * 64,
       "inputs": {"dot_host": "dot.example.net", "server_addresses": ["192.0.2.1"], "ssids": []}}
iosstate.classify = lambda *a, **k: (iosstate.REQUIRED, ["x"])
iosstate.health_summary = lambda *a, **k: []
spec = u.spec_from_file_location("pdg_bot", str(ROOT / "deploy/bot/pdg-bot.py"))
bot = u.module_from_spec(spec)
spec.loader.exec_module(bot)
bot._ios_mods = lambda: setattr(bot, "iosstate", iosstate)
bot._ios_inputs = lambda *a, **k: {}
for sent, want in ((UTC, CN), (None, "尚未通过本机发送过")):
    meta = {"current": dict(CUR, sent_at=sent), "previous": None}
    cli = iosstate.status_lines(meta)
    check("当前版本: 第 2 版，%s 生成" % CN in cli and "上次发送: %s" % want in cli, "pdg ios status(发送 = %s)" % sent, cli[:2])
    iosstate.load = lambda *a, _m=meta, **k: _m
    page = bot._ios_status_text().split("\n")
    check("当前版本: <b>第 2 版</b>，%s 生成" % CN in page and "上次发送: %s" % want in page, "Bot 页(发送 = %s)" % sent, page[:5])
    check("T17:05" not in "\n".join(cli + page), "两边都没有原样的 UTC 时刻")

print("══ 4. pdg kernel status: 人看的换算, --kv 原样 ══")
kernelfollow.STATE = os.path.join(W, "kernel.json")
REL = {"tag": "v1.19.37", "published_at": UTC}
kernelfollow.fetch_release = lambda *a, **k: REL
for res, txt in kernelfollow.RESULT_TXT.items():
    kernelfollow.load_state = lambda _r=res: {"mode": "upstream", "auto": False, "last": {"at": UTC, "version": "v1.19.37", "result": _r, "why": "因"}}
    got = kernelfollow.status("v1.19.36", "v1.19.36", "pin", online=True).split("\n")
    check("上次尝试: %s，v1.19.37，%s —— 因" % (CN, txt) in got, "上次尝试: %s → %s" % (res, txt), got)
check(any(x.startswith("上游最新稳定版: v1.19.37(%s 发布) → " % CN) for x in got), "上游发布时刻也换算", got)
kv = kernelfollow.status("v1.19.36", "v1.19.36", "pin", online=True, kv=True).split("\n")
check("last=%s v1.19.37 skip" % UTC in kv and "latest_published=%s" % UTC in kv, "--kv 仍是 UTC 原样, 结果仍是英文", kv)
check(set(kernelfollow.RESULT_TXT) == set(kernelfollow.RESULTS) == set(bot.KRN_RESULT) and kernelfollow.RESULT_TXT == bot.KRN_RESULT,
      "每种结果都有中文, Bot 与命令行用同一套")

print("══ 5. pdg adblock status ══")
pdg = subprocess.run(["bash", str(ROOT / "tests/pdg-source-lib.sh"), "path", str(ROOT)], capture_output=True, text=True).stdout.strip()
body = subprocess.run(["sed", "-n", "/^_adb_when()/,/^}/p", pdg], capture_output=True, text=True).stdout
check(body.count("\n") > 3, "抽得到 _adb_when")
for raw, want in ((json.dumps({"count": 5, "updated": UTC}), CN + " 更新"), ("{}", "没有更新记录"), ('{"updated": "昨天"}', "更新于 昨天"), ("坏的", "没有更新记录"), (None, "没有更新记录")):
    d = tmpguard.mkdtemp(prefix="pdg-human-times-adb.")
    if raw is not None:
        Path(d, "meta.json").write_text(raw, encoding="utf-8")
    got = subprocess.run(["bash", "-c", body + '\nADB_STATE_DIR="$1"; _adb_when', "_", d], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"}).stdout
    check(got == want + "\n", "meta.json = %s → %s" % (raw, want), got)
src = Path(pdg).read_text(encoding="utf-8")
check("更新于 $updated" not in src and src.count("$(_adb_when)") == 2, "状态页与「检查域名」都走这一个函数", src.count("$(_adb_when)"))

print("══ 6. 救援页 ══")
os.environ["TZ"] = "America/New_York"; time.tzset()          # 服务器设成什么时区都一样
T0 = 1798736700.0
SD = os.path.join(W, "snaps"); os.environ["PDG_SNAP_DIR"] = SD
os.makedirs(SD + "/20261231-170500"); Path(SD, "20261231-170500", "snap.tar.gz").write_bytes(b"x")
os.utime(SD + "/20261231-170500/snap.tar.gz", (T0, T0))
spec = u.spec_from_file_location("pdg_rescue", str(ROOT / "deploy/rescue/rescue.py"))
rescue = u.module_from_spec(spec)
spec.loader.exec_module(rescue)
for v, want in ((T0, CN), (str(int(T0)), CN), (None, "?"), (0, "?"), ("", "?"), ("昨天", "?"), ([1], "?"), (1e30, "?"), (float("nan"), "?")):
    check(rescue._bj(v) == want, "%r → %s" % (v, want), rescue._bj(v))
HT = lambda b: b.decode("utf-8") if isinstance(b, bytes) else b
rescue.svc_states = lambda: {"mosdns": "active"}
rescue.tx_overview = lambda: {"available": True, "pending": [], "recent": [], "leftover": []}
for ts, short in ((T0, "01-01 01:05"), ("坏的", "?"), (None, "?")):
    rescue.audit_tail = lambda n=30, _t=ts: [{"ts": _t, "op": rescue.OP_BREAKGLASS, "state": "ok", "source": "web", "pre_rescue_snapshot": "20261231-170500"}]
    check("<th>北京时间</th><th>操作</th>" in HT(rescue.audit_page()) and "<tr><td>%s</td>" % short in HT(rescue.audit_page()), "审计页: %r → %s" % (ts, short))
    check("%s · ok" % (CN if short != "?" else "?") in HT(rescue.status_page()), "状态页「上次完整恢复」: %r" % (ts,))
rescue._cfgrestore = lambda: None
pg = HT(rescue.snapshots_page())
check("<th>大小</th><th>北京时间</th>" in pg and "<td>2027-01-01 01:05</td>" in pg, "快照列表")
rescue._emergency = lambda: NS(candidates=lambda *a, **k: [])
rescue._emergency_status = lambda: {"current_final": "hk", "stale": False, "active": True, "original_final": "jp", "original_present": True, "original_available": True,
                                    "emergency_final": "hk", "enabled_at": T0, "candidates": []}
check(CN in HT(rescue.emergency_page("c", "n")), "紧急出口页「启用时间」")
api = NS(snapshot_ids=lambda: ["20261231-170500"], snapshot_path=lambda s: os.path.join(SD, s, "snap.tar.gz"), list_members=lambda s: ([], ""),
         classify=lambda m: ({}, [], []), snap_format=lambda m: "v1.6", snapshot_digest=lambda s: "d" * 64, MEMBER_TARGET={})
rescue._breakglass = lambda: NS(_protected_paths=lambda: [])
check(CN in HT(rescue.breakglass_confirm_page("20261231-170500", "c", "n", api=api, fmt="v1.6", digest="d" * 64)), "完整恢复确认页「创建时间」")
rescue._cfgrestore = lambda: api
check(CN in HT(rescue.snapshot_confirm_page("20261231-170500", "c", "n")), "配置恢复确认页「创建时间」")
rsrc = (ROOT / "deploy/rescue/rescue.py").read_text(encoding="utf-8")
check("localtime" not in rsrc and rsrc.count("strftime(") == 1, "救援页没有漏掉的时刻", rsrc.count("strftime("))

print("test-human-times.py: 通过 %d, 失败 %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
