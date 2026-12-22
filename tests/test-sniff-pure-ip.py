#!/usr/bin/env python3
"""渲染器: 纯 IP 连接强制嗅探(sb2mihomo.PURE_IP_PROVIDER)。

为什么有这一节: mihomo 的嗅探器按目的 IP:端口记嗅探失败, 超过 5 次就进跳过表、600 秒内不再嗅探。
手机经网关代理的连接目的全是网关自己的 IP:443, 几条连上不发数据的连接就能让它进跳过表, 之后
每一条代理连接都拿不到域名、撞第一条防回环规则被 REJECT。sniffer.force-domain 命中的连接既不查
也不写跳过表; 它按 Host 匹配, 纯 IP 连接的 Host 是空串, 所以用一条只匹配空串的内联规则集。

这里钉住渲染器的形态(真内核下的行为由 tests/test-sniff-pure-ip-realbin.sh 验):
  · 恒有: 不论有没有用户规则集、哪个平台, sniffer.force-domain 与保留 provider 都在;
  · 保留 provider 排在 rule-providers 最后(调用方有取"第一个 provider"的, 拿到的仍是用户的),
    内容固定(内联 classical, 只有 DOMAIN-REGEX,^$ 一条 —— 只匹配空 Host);
  · 规则里不引用它(它只给 sniffer 用; 进了规则就会把纯 IP 连接分流走);
  · 用户规则集撞上保留名 → 拒绝渲染(不静默覆盖用户的那一个)。bot 起的名字是 rs_<8 位十六进制>,
    带连字符的保留名撞不上它;
  · 用户规则集原样不动、顺序不变。
期望值一律写死字面量, 不取模块常量再比(那样永远绿)。
"""
import copy
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "deploy", "bot"))
import sb2mihomo  # noqa: E402

PASS = [0]
FAIL = [0]


def ok(m):
    print("[OK]   " + m)
    PASS[0] += 1


def bad(m):
    print("[FAIL] " + m)
    FAIL[0] += 1


def eq(label, got, want):
    if got == want:
        ok(label)
    else:
        bad("%s\n        实得: %r\n        期望: %r" % (label, got, want))


NAME = "pdg-pure-ip"
PROVIDER = {"type": "inline", "behavior": "classical", "payload": ["DOMAIN-REGEX,^$"]}
FORCE = ["rule-set:pdg-pure-ip"]

TMPL = open(os.path.join(ROOT, "deploy", "singbox", "config.json.tmpl"), encoding="utf-8").read()
MODEL = json.loads(TMPL.replace("__SERVER_IP__", "192.0.2.10"))
# 用户规则集: 形态照 bot 写进 RS_META 再由 _mihomo_rulesets 转出来的那样(名字 rs_<sha1 前 8 位>)
RULESETS = {
    "rs_0123abcd": {"url": "https://rules.example/a.yaml", "behavior": "domain", "format": "yaml"},
    "rs_89efcdab": {"url": "https://rules.example/b.list", "behavior": "classical", "format": "text"},
}
MODEL_RS = copy.deepcopy(MODEL)
MODEL_RS["route"]["rules"] = [{"rule_set": "rs_0123abcd", "outbound": "direct"}] + \
    (MODEL_RS["route"].get("rules") or [])

print("══ 纯 IP 强制嗅探 · 渲染器 ══")
eq("模块常量就是这个保留名(sb2mihomo.PURE_IP_PROVIDER)", sb2mihomo.PURE_IP_PROVIDER, NAME)

print("\n── 1. 没有用户规则集 ──")
cfg, meta = sb2mihomo.singbox_to_mihomo(copy.deepcopy(MODEL), redir_port=7893)
eq("sniffer.force-domain 只指向保留 provider", cfg["sniffer"].get("force-domain"), FORCE)
eq("rule-providers 只有保留 provider, 内容固定", cfg.get("rule-providers"), {NAME: PROVIDER})
eq("sniffer 其余开关不变(纯 IP 也嗅探、改写目标)",
   {k: cfg["sniffer"].get(k) for k in ("enable", "parse-pure-ip", "override-destination")},
   {"enable": True, "parse-pure-ip": True, "override-destination": True})
eq("规则里不引用保留 provider", [r for r in cfg["rules"] if NAME in r], [])
eq("第一条规则仍是防回环 REJECT(force-domain 不改规则)",
   cfg["rules"][0], "IP-CIDR,192.0.2.10/32,REJECT,no-resolve")

print("\n── 2. 有用户规则集 ──")
cfg2, meta2 = sb2mihomo.singbox_to_mihomo(copy.deepcopy(MODEL_RS), redir_port=7893,
                                          rulesets=copy.deepcopy(RULESETS))
rp = cfg2.get("rule-providers") or {}
eq("用户规则集在前、顺序不变, 保留 provider 排最后", list(rp), ["rs_0123abcd", "rs_89efcdab", NAME])
eq("保留 provider 内容固定", rp.get(NAME), PROVIDER)
eq("用户规则集的 behavior / format 不变",
   {k: (rp[k].get("behavior"), rp[k].get("format")) for k in RULESETS},
   {"rs_0123abcd": ("domain", "yaml"), "rs_89efcdab": ("classical", "text")})
eq("force-domain 不随用户规则集变化", cfg2["sniffer"].get("force-domain"), FORCE)
eq("规则里引用的是用户规则集, 不是保留 provider",
   ([r for r in cfg2["rules"] if r.startswith("RULE-SET,rs_0123abcd,")] != [],
    [r for r in cfg2["rules"] if NAME in r]), (True, []))

print("\n── 3. 平台不影响它 ──")
for plat_ports in ([443], [443, 5228, 5229, 5230]):
    c, _m = sb2mihomo.singbox_to_mihomo(copy.deepcopy(MODEL), redir_port=7893, tls_ports=plat_ports)
    eq("tls_ports=%s: force-domain 与保留 provider 都在" % plat_ports,
       (c["sniffer"].get("force-domain"), (c.get("rule-providers") or {}).get(NAME)), (FORCE, PROVIDER))

print("\n── 4. 撞保留名 ──")
clash = copy.deepcopy(RULESETS)
clash[NAME] = {"url": "https://rules.example/c.yaml", "behavior": "domain", "format": "yaml"}
try:
    sb2mihomo.singbox_to_mihomo(copy.deepcopy(MODEL), redir_port=7893, rulesets=clash)
    bad("用户规则集叫 %s 竟然渲染通过了(会被保留 provider 静默覆盖)" % NAME)
except ValueError as e:
    if NAME in str(e):
        ok("用户规则集撞保留名 → ValueError 并点名(%s)" % str(e)[:60])
    else:
        bad("撞保留名拒绝了但没点名: %s" % str(e)[:120])
# bot 起名: "rs_" + sha1(url)[:8] —— 形状上就撞不上带连字符的保留名
eq("bot 规则集名的形状(rs_ + 8 位十六进制)匹配不到保留名",
   re.fullmatch(r"rs_[0-9a-f]{8}", NAME), None)

print("\n── 5. 渲染两次逐字节一致(没有随机 / 依赖顺序的东西) ──")
a = json.dumps(sb2mihomo.singbox_to_mihomo(copy.deepcopy(MODEL_RS), redir_port=7893,
                                           rulesets=copy.deepcopy(RULESETS))[0], ensure_ascii=False, indent=2)
b = json.dumps(sb2mihomo.singbox_to_mihomo(copy.deepcopy(MODEL_RS), redir_port=7893,
                                           rulesets=copy.deepcopy(RULESETS))[0], ensure_ascii=False, indent=2)
eq("同一输入两次渲染逐字节一致", a, b)
rs_in = copy.deepcopy(RULESETS)
sb2mihomo.singbox_to_mihomo(copy.deepcopy(MODEL_RS), redir_port=7893, rulesets=rs_in)
eq("传进去的 rulesets 渲染后原样(保留 provider 不会混进调用方的数据)", rs_in, RULESETS)

print("─" * 40)
print("通过 %d, 失败 %d" % (PASS[0], FAIL[0]))
sys.exit(1 if FAIL[0] else 0)
