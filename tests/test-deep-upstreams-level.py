#!/usr/bin/env python3
"""`pdg doctor --deep`「DNS 上游探测」什么时候变黄。

以前近 1 小时的日志里只要有一次 upstream error 就黄。可每次查询同时问两个上游, 一个没答、另一个答上了,
手机根本没感觉 —— 于是这条黄灯时不时亮一下, 亮了也没事可做。现在分开数:
查询真没解析出来(entry err), 或者同一组上游老出错, 才黄; 偶尔一次只写次数。

日志行的形状是钉定的 mosdns v5.3.4 真跑出来的(2026-12-29), 不是照着代码猜的。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "deploy/bot"))
import checks  # noqa: E402

P, F = [0], [0]


def t(name, cond, extra=""):
    (P if cond else F)[0] += 1
    print(("[OK]   " if cond else "[FAIL] ") + name + ("" if cond else "  << " + str(extra)[:300]))


TS = "2026-12-29T19:01:20.653+0800\tWARN\t"


def up(tag, addr="udp://192.0.2.53:53", err="context deadline exceeded"):
    return TS + tag + '\tupstream error\t{"uqid": 1, "qname": "secret-name.example.com.", "qclass": 1, "qtype": 1, "upstream": "%s", "error": "%s"}' % (addr, err)


def entry(err):
    return TS + 'udp_server\tentry err\t{"query": {"uqid": 1, "client": "10.9.8.7", "qname": "secret-name.example.com.", "qtype": 1, "qclass": 1, "elapsed": "5.0s"}, "error": "%s"}' % err


def run(lines, rc=0, dead=()):
    checks._upstreams_of = lambda tag: {"remote_upstream": ["r1", "r2"], "local_upstream": ["l1", "l2", "l3"]}[tag]
    checks._probe_upstream = lambda a: (a, None, "不可达/超时") if a in dead else (a, 12, "")
    checks._run = lambda cmd, t=10: (rc, "\n".join(lines), "")
    return checks.check_deep_upstreams()


# 数字写死在这里, 不跟着代码走: 改线要连这里一起改, 不能悄悄改。
UP, NO = 20, 3
t("线是 同一组上游 20 次 / 没解析出来 3 次", (checks._UPERR_WARN, checks._NOANS_WARN) == (UP, NO), (checks._UPERR_WARN, checks._NOANS_WARN))
lv, name, d = run([])
t("没有错误 → 绿, 不提错误", (lv, name) == ("ok", "DNS 上游探测") and "近1h" not in d, (lv, d))
lv, _, d = run([up("local_upstream")])
t("国内上游偶尔一次、另一个答上了 → 绿, 写明次数和哪一组", lv == "ok" and "近1h上游错误 1 次(国内 1)" in d and "没看到查询因此解析失败" in d, (lv, d))
lv, _, d = run([up("remote_upstream"), up("local_upstream"), up("local_upstream")])
t("国际、国内各有零星几次 → 绿, 分开写", lv == "ok" and "近1h上游错误 3 次(国内 2、国际 1)" in d, (lv, d))
lv, _, d = run([up("local_upstream")] * (UP - 1))
t("同一组差一次到线 → 仍绿", lv == "ok", (lv, d))
lv, _, d = run([up("local_upstream")] * UP)
t("同一组到线 → 黄", lv == "warn", (lv, d))
half = UP // 2 + 1
lv, _, d = run([up("local_upstream")] * half + [up("remote_upstream")] * half)
t("两组加起来过线、各自没过 → 绿(按组算)", lv == "ok", (lv, d))
bad = [up("local_upstream"), up("local_upstream"), entry("context deadline exceeded")]
lv, _, d = run(bad * (NO - 1))
t("没解析出来的差一次到线 → 绿, 但写出来", lv == "ok" and "近1h有 %d 次查询没解析出来" % (NO - 1) in d and "没看到查询" not in d, (lv, d))
lv, _, d = run(bad * NO)
t("没解析出来的到线 → 黄", lv == "warn" and "近1h有 %d 次查询没解析出来" % NO in d, (lv, d))
lv, _, d = run([entry("all upstream servers failed")] * NO)
t("另一种报错(上游都拒绝)同样算没解析出来", lv == "warn", (lv, d))
lv, _, d = run([entry("connection ctx canceled")] * 50)
t("手机自己先断开的不算 → 绿, 不提", lv == "ok" and "近1h" not in d, (lv, d))
lv, _, d = run(['{"level":"warn","logger":"local_upstream","msg":"upstream error"}'] * UP)
t("日志换了格式也照数(归到其它), 不会悄悄变成 0", lv == "warn" and "其它 %d" % UP in d, (lv, d))
lv, _, d = run([], rc=1)
t("日志没读到 → 黄, 说不知道, 不当成没出错", lv == "warn" and "没读到" in d, (lv, d))
lv, _, d = run([], dead=("l1",))
t("当场探不通一个上游 → 仍黄(原来的判据没动)", lv == "warn" and "挂:" in d, (lv, d))
lv, _, d = run([], dead=("r1", "r2"))
t("一组全探不通 → 仍红(原来的判据没动)", lv == "fail" and "0/2" in d, (lv, d))
lv, _, d = run(bad * 9)
t("输出里没有域名、没有手机地址", "secret-name" not in d and "10.9.8.7" not in d, d)

print("────────────────────────────────────────")
print("通过 %d, 失败 %d" % (P[0], F[0]))
sys.exit(1 if F[0] else 0)
