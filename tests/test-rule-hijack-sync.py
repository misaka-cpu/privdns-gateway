#!/usr/bin/env python3
"""issue #1 回归: 在 bot 里把域名指到出口后, mosdns 必须一并劫持该域名。

用户现场: `ip.skk.moe jp` 回了"✅ 已把 ip.skk.moe → jp", 但再查仍是"🏠 国内直连
(mosdns 返回真实 IP)"; 手动把域名加进 geosite_gfw.txt / geosite_geolocation-!cn.txt
再重启 mosdns 才正确分流。

根因: add_rule 指到出口时**只改内核 route.rules, 完全不碰 mosdns**。而 mosdns 的
hijack_set 只装 geosite 的策展分类, 不在集内的域名走 remote_upstream 返真实 IP ——
手机直连, 流量根本不到网关, 内核里那条规则是死的。(指到 direct 反而会写
custom_direct.txt, 所以"设直连"一直是好的 —— 正是这个不对称暴露了问题。)

修复: 增设用户劫持表 custom_hijack.txt 并入 hijack_set; add_rule 指到出口时写入、
指到 direct / 删规则时移除, 并重启 mosdns 让 domain_set 重新加载。
"""
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys as _pdg_sys; _pdg_sys.path.insert(0, str(ROOT) + "/tests")  # noqa: E702
import pdg_source  # noqa: E402  共享 pdg.sh 源码入口(建议 4 第 0 步; 拆分后给出拼回的整份)
sys.path.insert(0, str(ROOT / "tests"))
from txbox import Box  # noqa: E402

pass_n = 0
def ok(m):
    global pass_n; print("[OK]  ", m); pass_n += 1

# 5.1 起, 规则与 mosdns 劫持表是**同一笔事务**落盘的 —— 所以这里不再打桩 apply_sb, 而是让
# 真事务跑在沙箱文件树上(镜像的 /etc 结构 + 假 systemctl), 断言的仍是"内核规则与劫持表是否
# 同步", 但顺带验证了它们确实一起提交、一起回滚。
BOX = Box()
for k, v in BOX.env.items():
    os.environ[k] = v
BOX.up("mosdns"); BOX.up("mihomo")
spec = importlib.util.spec_from_file_location("pdg_bot", ROOT / "deploy/bot/pdg-bot.py")
bot = importlib.util.module_from_spec(spec); spec.loader.exec_module(bot)
bot.MOSDNS_DIRECT = BOX.path("/etc/mosdns/rules/custom_direct.txt")
bot.MOSDNS_HIJACK = BOX.path("/etc/mosdns/rules/custom_hijack.txt")

CFG = {
    "outbounds": [{"type": "direct", "tag": "direct"}, {"type": "shadowsocks", "tag": "jp",
                  "server": "203.0.113.9", "server_port": 1}],
    "route": {"rules": [{"action": "reject", "ip_cidr": ["203.0.113.1/32"]}], "final": "direct"},
    "inbounds": [],
}
state = {"cfg": json.loads(json.dumps(CFG))}
bot.load = lambda: json.loads(json.dumps(state["cfg"]))
bot.exit_tags = lambda c=None: ["jp"]
# model 落盘后回读进 state(事务真的写了文件, 这里只是让后续断言看得到最新 model)
BOX.put("/etc/sing-box/config.json", json.dumps(CFG).encode())


def _sync_state():
    state["cfg"] = json.loads(BOX.read("/etc/sing-box/config.json").decode())


_orig_tx_apply = bot.tx_apply


def _tx_apply(op, **kw):
    r = _orig_tx_apply(op, **kw)
    _sync_state()
    return r


bot.tx_apply = _tx_apply
# mihomo 渲染在本用例里不是被测对象(出口是假的), 用最小合法配置代替渲染结果
bot._render_mihomo_bytes = lambda model, rs_meta=None, unlock=None: (b'{"proxies": [], "rules": []}', {})


def restarts_of(unit):
    try:
        return [l for l in open(BOX.calls) if "restart %s" % unit in l]
    except OSError:
        return []


def hijacked():
    return set(bot._read_hijack())


def main():
    # ── 指到出口 → 必须进劫持表, 且 mosdns 被重启(domain_set 只在启动时加载) ──
    okr, msg = bot.add_rule("ip.skk.moe", "jp")
    assert okr, msg
    assert "ip.skk.moe" in hijacked(), "指到出口后域名未进 mosdns 劫持表 → mosdns 仍返真实 IP"
    ok("指到出口: 域名写入 mosdns 劫持表")
    assert restarts_of("mosdns"), "改了 domain_set 文件却没重启 mosdns"
    ok("指到出口: 重启 mosdns 让 domain_set 重新加载")
    assert any("ip.skk.moe" in r.get("domain_suffix", []) for r in state["cfg"]["route"]["rules"]), "内核规则未写入"
    ok("指到出口: 内核 route 规则同时写入(原有行为不变)")

    # ── 改指到 direct → 必须移出劫持表(否则还会被劫持进代理) ──
    okr, msg = bot.add_rule("ip.skk.moe", "direct")
    assert okr, msg
    assert "ip.skk.moe" not in hijacked(), "改直连后仍留在劫持表 → 直连意图被劫持覆盖"
    ok("改指到 direct: 域名移出劫持表")
    assert "ip.skk.moe" in bot._read_direct()
    ok("改指到 direct: 仍写入 custom_direct(原有行为不变)")

    # ── 删规则 → 劫持表同步清掉 ──
    bot.add_rule("a.example", "jp"); bot.add_rule("b.example", "jp")
    assert {"a.example", "b.example"} <= hijacked()
    bot.del_rule("a.example")
    assert "a.example" not in hijacked(), "del_rule 未清劫持表"
    assert "b.example" in hijacked(), "del_rule 误删了别的域名"
    ok("del_rule: 只清掉被删域名的劫持项")

    bot.add_rule("c.example", "jp")
    okr, msg = bot.del_rules_bulk(["b.example", "c.example"])
    assert okr, msg
    assert not ({"b.example", "c.example"} & hijacked()), "批量删除未清劫持表"
    ok("del_rules_bulk: 批量删除同步清劫持表")

    # ── 手写的行原样留着: 在 Bot 里加减规则只动那一行 ──
    # 以前整份重写, full:a.example 会变成 domain:full:a.example, 从此匹配不上。
    HJ, DI = "/etc/mosdns/rules/custom_hijack.txt", "/etc/mosdns/rules/custom_direct.txt"
    HAND = ("# 我的注释\n\nfull:a.example\nkeyword:foo\n  regexp:^x[0-9]+\\.example$\nbare.example\n"
            "domain:old.example   # 公司用\ndomain:z.example\n")
    txt = lambda p: BOX.read(p).decode("utf-8")
    BOX.put(HJ, HAND.encode("utf-8")); BOX.put(DI, HAND.encode("utf-8"))
    assert bot._read_hijack() == bot._read_direct() == ["full:a.example", "keyword:foo", "regexp:^x[0-9]+\\.example$", "bare.example", "old.example", "z.example"], bot._read_hijack()
    assert bot.add_rule("new.example", "jp")[0] and txt(HJ) == HAND + "domain:new.example\n" and txt(DI) == HAND, txt(HJ)
    assert bot.add_rule("old.example", "jp")[0] and bot.add_rule("bare.example", "jp")[0] and txt(HJ) == HAND + "domain:new.example\n", txt(HJ)
    ok("加规则: 只多一行, 手写的写法、注释、空行一个字节不变; 名单里已有的(带行尾注释的、没写前缀的)不重复加")
    assert bot.del_rule("new.example")[0] and txt(HJ) == HAND and bot.del_rules_bulk(["old.example"])[0] and txt(HJ) == HAND.replace("domain:old.example   # 公司用\n", ""), txt(HJ)
    ok("删规则: 只少那一行(带行尾注释的也认得)")
    BOX.put(DI, HAND.encode("utf-8"))
    assert bot.add_rule("d.example", "direct")[0] and txt(DI) == HAND + "domain:d.example\n", txt(DI)
    assert bot.del_rules_bulk(["d.example", "full:a.example"])[0] and txt(DI) == HAND.replace("full:a.example\n", ""), txt(DI)
    assert "keyword:foo" in [d for d, _ in bot.deletable_domains()]
    ok("直连表同样; 手写的那几条仍列得出来、删得掉")
    BOX.put(HJ, b"no-newline.example"); assert bot.add_rule("n.example", "jp")[0] and txt(HJ) == "no-newline.example\ndomain:n.example\n", txt(HJ)
    BOX.put(HJ, b""); assert bot.add_rule("m.example", "jp")[0] and txt(HJ).startswith("# pdg-bot ") and txt(HJ).endswith(")\ndomain:m.example\n"), txt(HJ)
    ok("最后一行没有换行符、名单是空的, 也不会写坏")
    for bad in ("foo bar", "domain:a b", "domain:", "full: x # y", "说明 # y"):
        assert not bot._pdgtx()._v_mosdns_lines("x", ("domain:a.example  # 说明\n%s\n" % bad).encode("utf-8"), None)[0], bad
    ok("行尾注释放行了, 不成样子的行照样拒")
    for d in ("m.example", "n.example", "bare.example"): bot.del_rule(d)
    BOX.put(HJ, b""); BOX.put(DI, b"")

    # ── 以前已经被改坏的行: 不自动改, 但自检要说出来(以前哪里都不报) ──
    sys.path.insert(0, str(ROOT / "deploy/bot"))
    import checks
    checks.MOSDNS_RULES_DIR = BOX.path("/etc/mosdns/rules"); see = checks.check_list_lines
    BOX.put(HJ, HAND.encode("utf-8")); BOX.put(DI, HAND.encode("utf-8"))
    assert see() is None, see()
    BOX.put(HJ, (HAND + "# domain:full:note.example\ndomain:full:secret.example\n  domain:keyword:foo\n").encode("utf-8"))
    r = see(); assert r[:2] == ("warn", "手写名单") and "2 行写法有误" in r[2] and "custom_hijack.txt 第 10、11 行。文件在" in r[2] and "custom_direct" not in r[2], r
    assert "example" not in r[2] and "systemctl restart mosdns" in r[2], r
    BOX.put(DI, ("x.example\n" + "domain:regexp:^a$\n" * 7).encode("utf-8")); r = see()
    assert "9 行写法有误" in r[2] and "custom_direct.txt 第 2、3、4、5、6 行等" in r[2], r
    os.remove(BOX.path(HJ)); BOX.put(DI, b"\xff\xfe\n"); assert see() is None, "文件不在、内容读不成字, 都不该报"
    assert see in checks.ALL and see not in checks.ALERT and see not in checks.DEEP
    ok("自检: 被改坏的行报黄并给出行号(不报域名); 正常的手写行、注释、没有文件都不报")
    BOX.put(HJ, b""); BOX.put(DI, b"")

    # ── mosdns 模板: hijack_set 必须包含用户劫持表 ──
    tmpl = (ROOT / "deploy/mosdns/config.yaml").read_text(encoding="utf-8")
    seg = tmpl[tmpl.index("tag: hijack_set"):tmpl.index("tag: force_hijack")]
    assert "custom_hijack.txt" in seg, "mosdns 模板的 hijack_set 未纳入 custom_hijack.txt"
    ok("mosdns 模板: hijack_set 纳入 custom_hijack.txt")

    # ── install.sh 要保证这个文件存在 ──
    # 不按字符串找 "custom_hijack.txt": 装机那段现在是"存在就保留、不存在才建"的循环, 文件名
    # 由变量拼出来。真正要验的是**跑完之后文件在不在**, 所以把那段真跑一遍(路径指到沙盒)。
    inst = (ROOT / "install.sh").read_text(encoding="utf-8")
    i = inst.index("_kept_rules=(); _new_rules=()")
    j = inst.index("(( ${#_new_rules[@]} ))")
    j = inst.index("\n", j)
    blk = inst[i:j]
    import tempfile as _tf
    box = _tf.mkdtemp(prefix="ruleinit.")
    try:
        os.makedirs(os.path.join(box, "etc/mosdns/rules"), exist_ok=True)
        script = ("source %s/lib/preserve.sh\nc_g(){ :; }\n" % ROOT) + \
                 blk.replace("/etc/mosdns/rules", os.path.join(box, "etc/mosdns/rules"))
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        made = sorted(os.listdir(os.path.join(box, "etc/mosdns/rules")))
        assert r.returncode == 0, (r.returncode, r.stderr[:200])
        assert "custom_hijack.txt" in made, made
        ok("install.sh 跑完之后 custom_hijack.txt 确实存在(真跑那段, 不是找字符串)")
        # 已有内容的不许被清掉
        f = os.path.join(box, "etc/mosdns/rules/custom_hijack.txt")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("kept.example\n")
        subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        assert open(f, encoding="utf-8").read() == "kept.example\n", "重跑把用户域名清空了"
        ok("重跑装机不会清掉已有的劫持域名")
    finally:
        shutil.rmtree(box, ignore_errors=True)

    # ── 老装迁移: 把文件补进已有 config.yaml 的 hijack_set, 并回填已有出口域名 ──
    pdg = (pdg_source.path(ROOT)).read_text(encoding="utf-8")
    assert "migrate_custom_hijack" in pdg, "缺老装迁移 migrate_custom_hijack"
    assert "migrate_custom_hijack" in pdg[pdg.index("run_all_migrations(){"):], "迁移未接入 run_all_migrations"
    ok("pdg.sh: 老装迁移 migrate_custom_hijack 已接入")

    # ── 升级时的回填: 只收用户点名的域名, 不收 WDA 自动生成的那一批 ──
    # 开着 WDA 升级一次, 那几十个域名就被写进名单: 里面归国内的(爱奇艺)从直连变成走代理, 关掉 WDA 也不会消失。
    # 真跑迁移函数, 只把路径指到沙盒。
    fn = pdg_source.extract("migrate_custom_hijack", pdg)
    wda = list(bot.WDA_DOMAINS)

    raw = {}            # 最近一次回填之后的名单原文 / 提示 / 重启次数, 给下面几格细看

    def backfill(rules, unlock, have=(), repo=ROOT):
        """→ (名单里的域名, 有没有重启 mosdns, 再跑一遍有没有动)。unlock 为 None = 没有这个文件;
        rules 给字符串 = config.json 就写这几个字, None = 没有这个文件; have 给字符串 = 名单原文。"""
        d = _tf.mkdtemp(prefix="hjmig.")
        try:
            os.makedirs(d + "/etc/mosdns/rules"); os.makedirs(d + "/etc/sing-box"); os.makedirs(d + "/bin")
            put = lambda f, s: open(d + f, "w", encoding="utf-8").write(s)
            put("/etc/mosdns/config.yaml", tmpl.replace("/etc/mosdns/", d + "/etc/mosdns/"))
            if rules is not None:
                put("/etc/sing-box/config.json", rules if isinstance(rules, str) else json.dumps({"route": {"rules": rules}}))
            put("/etc/mosdns/rules/custom_hijack.txt", have if isinstance(have, str) else "".join("domain:%s\n" % x for x in have))
            if unlock is not None:
                put("/etc/mosdns/rules/unlock.txt", bot._unlock_text(unlock).decode())
            put("/bin/systemctl", '#!/bin/sh\necho "$*" >> "%s/calls"\n' % d); os.chmod(d + "/bin/systemctl", 0o755)
            sh = "set -u\nREPO_DIR=%s\nc_g(){ echo \"$*\"; }\nc_y(){ echo \"$*\" >&2; }\n" % shlex.quote(str(repo)) + fn.replace("/etc/mosdns/", d + "/etc/mosdns/") \
                .replace("/etc/sing-box/", d + "/etc/sing-box/") + "\nmigrate_custom_hijack\n"
            env = dict(os.environ, PATH=d + "/bin:" + os.environ["PATH"])
            seen = []; raw.clear()
            for _ in (1, 2):
                r = subprocess.run(["bash", "-c", sh], capture_output=True, text=True, env=env)
                assert r.returncode == 0 and not r.stderr, (r.returncode, r.stderr[:300])
                txt = open(d + "/etc/mosdns/rules/custom_hijack.txt", encoding="utf-8").read()
                n = len(open(d + "/calls").readlines()) if os.path.exists(d + "/calls") else 0
                seen.append((txt, n)); raw.setdefault("say", []).append(r.stdout)
            names = [x[7:] for x in seen[0][0].splitlines() if x.startswith("domain:")]
            assert len(names) == len(set(names)), names
            raw.update(txt=seen[0][0], n=seen[0][1])
            return set(names), seen[0][1] > 0, seen[0] != seen[1]
        finally:
            shutil.rmtree(d, ignore_errors=True)

    auto = {"domain_suffix": wda, "outbound": "jp"}
    pin = {"domain_suffix": ["ip.skk.moe", "netflix.com"], "outbound": "hk"}
    assert "netflix.com" in wda and "iqiyi.com" in wda and bot._unlock_text(wda).count(b"domain:") == len(wda)
    got = backfill([auto], wda, have=["ip.skk.moe"])
    assert got == ({"ip.skk.moe"}, False, False), got
    ok("回填: 只开着 WDA → 名单原样, 不重启 mosdns")
    got = backfill([pin, auto], wda)
    assert got == ({"ip.skk.moe", "netflix.com"}, True, False), got
    ok("回填: 用户自己也点名过的 WDA 域名照收, 其余 WDA 域名不收; 再跑一遍不动")
    got = backfill([{"domain": ["a.example"], "domain_suffix": ["b.example"], "outbound": "jp"}, auto], wda)
    assert got == ({"a.example", "b.example"}, True, False), got
    ok("回填: 用户点名到同一个出口(jp)的规则照收")
    old = ["old-only.example"] + wda[3:]
    got = backfill([{"domain_suffix": list(reversed(old)), "outbound": "jp"}], old)
    assert got == (set(), False, False), got
    ok("回填: 上一版的 WDA 清单(和现在这版不同, 顺序也不同)也认得出")
    got = backfill([{"domain_suffix": wda + ["mine.example"], "outbound": "jp"}], wda)
    assert got == (set(wda) | {"mine.example"}, True, False), got
    ok("回填: 和解锁清单对不上的规则当成用户的, 一个不漏")
    got = backfill([{"domain_suffix": wda, "outbound": "hk"}], wda)
    assert got == (set(wda), True, False), got
    ok("回填: 出口不是 jp 的同一批域名是用户点名的, 照收")
    for u in ([], None):
        got = backfill([{"domain_suffix": ["only.example"], "outbound": "jp"}, {"outbound": "jp", "domain_suffix": [], "domain": ["exact.example"]}], u)
        assert got == ({"only.example", "exact.example"}, True, False), (u, got)
    ok("回填: 没开 WDA(清单空着或没有这个文件)时和以前一样")

    # ── 以前升级已经写进去的 WDA 域名: 清掉, 但只清这一批 ──
    N = len(wda)
    for title, rules, u in (("开着 WDA", [pin, auto], wda), ("关掉 WDA 之后", [pin], []), ("没有解锁清单这个文件", [pin], None)):
        got = backfill(rules, u, have=wda + ["ip.skk.moe"])
        assert got == ({"ip.skk.moe", "netflix.com"}, True, False), (title, got)
        assert raw["n"] == 1 and "清掉 %d 个 WDA 域名" % (N - 1) in raw["say"][0] and "回填" not in raw["say"][0] and not raw["say"][1], (title, raw)
    ok("清理: 开着 / 关掉 WDA 都清得掉; 用户自己点名过的留着; 只重启一次, 说清几个, 再跑一遍不动")
    got = backfill([{"domain_suffix": old, "outbound": "jp"}], old, have=old)
    assert got == (set(), True, False), got
    ok("清理: 名单是上一版的 WDA 清单写进去的, 也认得出")
    got = backfill([], [], have=wda)
    assert got == (set(), True, False) and raw["txt"].startswith("# pdg-bot ") and raw["txt"].count("\n") == 1, (got, raw)
    ok("清理: 名单里只有这一批时只剩表头(文件留着, mosdns 要它)")
    body = "# 我的注释\n\nfull:netflix.com\n  domain:foo.netflix.com\ndomain:keep.example\nkeyword:youtube\n"
    got = backfill([], [], have=body.replace("domain:keep", "domain:netflix.com\ndomain:keep") + "domain:openai.com\n")
    assert raw["txt"] == body and raw["n"] == 1 and got[2] is False, raw
    ok("清理: 注释、空行、别的写法、子域名都原样留着, 一个字节不多不少")
    got = backfill([pin], [], have=body)
    assert raw["txt"] == body + "domain:ip.skk.moe\ndomain:netflix.com\n" and got[1] and not got[2], raw
    got = backfill([pin], [], have=body + "netflix.com\ndomain:ip.skk.moe # 自己写的\n")
    assert raw["txt"] == body + "netflix.com\ndomain:ip.skk.moe # 自己写的\n" and got[1:] == (False, False), raw
    ok("回填: 也只加缺的那几行, 手写的写法不变; 已有的(没写前缀的、带行尾注释的)不重复加")
    for title, rules in (("读不懂", "{坏的"), ("没有这个文件", None), ("少了规则那一段", '{"route": {}}'),
                         ("有一条规则不成样子", json.dumps({"route": {"rules": [pin, "?"]}})),
                         ("域名那一栏不是列表也不是字", json.dumps({"route": {"rules": [{"outbound": "hk", "domain": 5}]}}))):
        got = backfill(rules, [], have=wda + ["ip.skk.moe"])
        assert set(wda) <= got[0] and "清掉" not in raw["say"][0] and got[2] is False, (title, got, raw)
    got = backfill([{"domain_suffix": "netflix.com", "outbound": "hk"}], [], have=wda)
    assert got == ({"netflix.com"}, True, False), got
    ok("清理: 手写的规则里单个域名没套方括号, 也认得是用户点名的")
    ok("清理: 规则读不全就分不清是谁加的, 一个都不删, 也不重启")
    got = backfill([pin], [], have=wda + ["ip.skk.moe"], repo="/nonexistent")
    assert got == (set(wda) | {"ip.skk.moe"}, False, False), got
    ok("清理: 关掉 WDA 又读不到程序自带的清单 → 不猜, 不动")
    got = backfill([{"domain_suffix": wda + ["mine.example"], "outbound": "jp"}], wda, have=wda)
    assert got == (set(wda) | {"mine.example"}, True, False), got
    ok("清理: 和解锁清单对不上的规则当成用户的, 名单一个不删")
    got = backfill([{"domain": ["youtube.com"], "outbound": "hk"}, {"domain_suffix": ["new.example"], "outbound": "hk"}], [], have=wda)
    assert got == ({"youtube.com", "new.example"}, True, False) and raw["n"] == 1 and "回填" in raw["say"][0] and "清掉 %d 个" % (N - 1) in raw["say"][0], (got, raw)
    ok("清理: 同一次里又清又补, 两句都说, mosdns 仍只重启一次")

    # ── 备份/恢复要带上这个文件 ──
    # BACKUP_FILES/RESTORE_MAP 在 import 时按真实常量构建, 故按路径子串断言(测试改的是模块属性)
    assert any("custom_hijack" in x for x in bot.BACKUP_FILES), "备份未含用户劫持表"
    assert any("custom_hijack" in k for k in bot.RESTORE_MAP), "恢复映射未含用户劫持表"
    ok("备份/恢复: 含用户劫持表")

    # ── 恢复备份必须按本机平台净化 model ──
    # .200 现场: 在 bot 里恢复了一份清理**之前**的旧备份, GMS 入站被带回来, doctor 随即报残留。
    # 恢复不做这一步的话, 得等下一次 root 管理命令触发迁移才清掉。
    GMS = [{"tag": "in-https", "listen_port": 443},
           {"tag": "in-gms-5228", "listen_port": 5228},
           {"tag": "in-gms-5229", "listen_port": 5229},
           {"tag": "in-gms-5230", "listen_port": 5230}]
    _op = bot._platform
    try:
        bot._platform = lambda: "ios"
        c = {"inbounds": list(GMS)}
        assert bot._platform_sanitize_model(c) is True
        assert [i["tag"] for i in c["inbounds"]] == ["in-https"], c
        ok("恢复净化: iOS 上剥掉备份带来的 GMS 入站")
        assert bot._platform_sanitize_model(c) is False
        ok("恢复净化: 幂等(已干净则不改)")
        bot._platform = lambda: "android"
        c2 = {"inbounds": list(GMS)}
        assert bot._platform_sanitize_model(c2) is False
        assert len(c2["inbounds"]) == 4
        ok("恢复净化: Android 不动 GMS 入站(它需要 5228-5230)")
    finally:
        bot._platform = _op
    # 净化必须发生在**进候选**之前(校验与落盘都在那之后, 由事务负责)。
    # 端到端的行为覆盖在 test-restore-transaction.py: 备份里带 GMS 入站的 iOS 恢复, 落盘的
    # model 里不能有 5228-5230。这里守的是顺序本身。
    src = (ROOT / "deploy/bot/pdg-bot.py").read_text(encoding="utf-8")
    body = src[src.index("def _restore_commit("):]
    assert body.index("_platform_sanitize_model") < body.index('t.stage("model"'), "净化晚于入候选"
    ok("恢复净化: 排在候选 stage 之前(校验/落盘都在其后)")

    print(f"\n通过 {pass_n} 项断言")


if __name__ == "__main__":
    try:
        main()
    finally:
        # 沙箱目录有 tmpguard 兜底, 但探针线程和它占的三个端口只有 clean() 收得回来 ——
        # 断言中途失败时更要收(以前这里从头到尾就没调过)。
        BOX.clean()
