#!/usr/bin/env python3
"""`pdg report --redact-ip` 不许带出「这台手机去过哪」, 也不许带出主机名、用户自己的域名和公网 IPv6。

以前它只盖公网 IP、内网段和 DoT 域名; 日志段里 mosdns 出错的行带着手机查的域名和手机地址,
mihomo 连不上的行带着「来源 --> 目标」, 都原样留着 —— 而提示语正是叫人加上它再贴公开 issue。

下面 mosdns / mihomo 的行形取自钉定版本真跑出来的日志, 只换了域名和地址。
自检段会点名用户的域名: 分流规则被抢先匹配时、内网面板与反代对不上时。文案照抄 checks.py。
"""
import ast
import importlib.util as u
import json
import os
import sys
import time
import types
from pathlib import Path
import tmpguard          # 一次性临时目录: 建了就登记, 退出即清

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy" / "bot"))
spec = u.spec_from_file_location("pdg_report", ROOT / "deploy/bot/report.py")
report = u.module_from_spec(spec)
spec.loader.exec_module(report)
P, F = [0], [0]


def t(name, cond, extra=""):
    (P if cond else F)[0] += 1
    print(("[OK]   " if cond else "[FAIL] ") + name + ("" if cond else "  << " + str(extra)[:400]))


H = "2026-12-29T19:01:20+0800 gw "
SECRET = ("secret-site", "nas-home", "10.9.8.7", "198.51.100.23", "2001:db8:5::9")
LINES = {
    "mosdns 单个上游没答": H + 'mosdns[11]: 2026-12-29T19:01:20.653+0800\tWARN\tlocal_upstream\tupstream error\t{"uqid": 1, "qname": "www.secret-site.example.", "qclass": 1, "qtype": 1, "upstream": "udp://223.5.5.5:53", "error": "context deadline exceeded"}',
    "mosdns 没解析出来": H + 'mosdns[11]: 2026-12-29T19:01:20.653+0800\tWARN\tudp_server\tentry err\t{"query": {"uqid": 1, "client": "10.9.8.7", "qname": "secret-site.example.", "qtype": 1, "qclass": 1, "elapsed": "5.0s"}, "error": "context deadline exceeded"}',
    "查的是不带点的名字": H + 'mosdns[11]: 2026-12-29T19:01:20.653+0800\tWARN\tremote_upstream\tupstream error\t{"uqid": 1, "qname": "nas-home.", "qclass": 1, "qtype": 1, "upstream": "udp://8.8.8.8:53", "error": "context deadline exceeded"}',
    "mihomo 按 IP 连不上": H + 'mihomo[12]: time="2026-12-29T19:01:20+08:00" level=warning msg="[TCP] dial DIRECT (match Match/) 10.9.8.7:40112 --> 198.51.100.23:443 error: dial tcp 198.51.100.23:443: connect: connection refused"',
    "mihomo 按域名连不上": H + 'mihomo[12]: time="2026-12-29T19:01:20+08:00" level=warning msg="[TCP] dial hk (match DomainSuffix/secret-site.example) 10.9.8.7:40112 --> img.secret-site.example:443 error: dns resolve failed: couldn\'t find ip"',
    "mihomo 目标是 IPv6": H + 'mihomo[12]: time="2026-12-29T19:01:20+08:00" level=warning msg="[UDP] dial hk (match GeoSite/youtube) 10.9.8.7:40112 --> [2001:db8:5::9]:443 error: dial udp [2001:db8:5::9]:443: i/o timeout"',
    "报错原文里的域名": H + 'mihomo[12]: level=warning msg="x509: certificate is valid for a.secret-site.example, not www.secret-site.example; lookup secret-site.example: no such host"',
    "中文挨着域名": H + "pdg-bot[13]: 域名secret-site.example不通, 已移除「nas-home.example.net」",
    "网址": H + "pdg-bot[13]: GET https://user.secret-site.example/path/config.yaml 失败",
    "路径里的域名": H + "pdg-bot[13]: 读不到 /root/.acme.sh/nas-home.example.net_ecc/fullchain.cer",
    "带前导点或通配的域名": H + "pdg-bot[13]: 规则 .secret-site.example 与 +.secret-site.example、*.nas-home.example.net 已加",
    "后缀像脚本的域名": H + "pdg-bot[13]: 规则 secret-site.sh 已加",
}
for name, ln in LINES.items():
    got = report.redact_log(ln)
    t("盖住: " + name, not [x for x in SECRET if x in got], got)

keep = {
    "级别、插件名、报错原因": (LINES["mosdns 单个上游没答"], ("WARN\tlocal_upstream\tupstream error", "context deadline exceeded", "udp://223.5.5.5:53")),
    "目标端口与出口名": (LINES["mihomo 按域名连不上"], ("[TCP] dial hk", ":443 error: dns resolve failed", '"2026-12-29T19:01:20+08:00"')),
    "单元名、文件名、脚本路径": (H + 'systemd[1]: pdg-bot.service: Failed; File "/opt/pdg-bot/bot.py", line 3; config.yaml; /etc/nftables.d/x.conf', ("pdg-bot.service", "/opt/pdg-bot/bot.py", "config.yaml", "/etc/nftables.d/x.conf")),
    "本机与通配地址、版本号": (H + "mosdns[1]: listen 127.0.0.1:5399 [::]:853 0.0.0.0:53 [::1]:9 v5.3.4 mihomo v1.19.36", ("127.0.0.1:5399", "[::]:853", "0.0.0.0:53", "[::1]:9", "v5.3.4", "v1.19.36")),
    "Telegram 接口名": (H + "pdg-bot[1]: api.telegram.org 超时", ("api.telegram.org 超时",)),
}
for name, (ln, want) in keep.items():
    got = report.redact_log(ln)
    t("留着(排障要看): " + name, all(w in got for w in want), got)

t0 = time.monotonic()
for junk in ("x" * 48000, "a." * 24000, "1:" * 24000, "a-" * 24000, "/" * 48000):
    report.redact_log(H + "pdg-bot[13]: " + junk)
t("一行特别长(48 KB, journald 单行上限)也很快", time.monotonic() - t0 < 5, "%.1f 秒" % (time.monotonic() - t0))

# 走一遍 main(): 只有 --redact-ip 盖日志段, 另外两种模式照旧; 别的段不受影响
TMP = tmpguard.mkdtemp()
report.os = types.SimpleNamespace(
    open=lambda p, *a, **k: os.open(os.path.join(TMP, os.path.basename(p)), *a, **k),
    fdopen=os.fdopen, O_WRONLY=os.O_WRONLY, O_CREAT=os.O_CREAT, O_TRUNC=os.O_TRUNC,
    path=os.path, listdir=lambda p: [])      # 只留最近几份另有 tests/test-report-backend.py, 这里让它没有旧的可清
DOCTOR = json.dumps([
    {"level": "warn", "check": "分流优先级", "detail": "2 条域名规则未生效，已被其他自定义规则优先匹配: "
     "secret-site.example 应使用 hk，实际使用 DIRECT；.nas-home.example.net 应使用 hk，实际使用 DIRECT。请删除其中一条。"},
    {"level": "fail", "check": "内网面板: 反代路由对账", "detail": "上游地址不一致: nas-home.example.net（反代为 http://192.168.100.10:80，面板表为 http://192.168.100.11:80）。请运行 sudo pdg lan render，然后重启 pdg-lan。"},
    {"level": "ok", "check": "国内解析", "detail": "www.qq.com → 203.0.113.80; 见 docs/design-lan-panels.md, lib/versions.sh, geosite_cn.txt"}],
    ensure_ascii=False, indent=2)


def fake_run(cmd, t=15):
    if cmd[0] == "journalctl":                       # 真的 journalctl 加了 --no-hostname 才不写主机名
        s = "\n".join(LINES.values())
        return s.replace("+0800 gw ", "+0800 ") if "--no-hostname" in cmd else s.replace("+0800 gw ", "+0800 my-gateway ")
    return {"hostname": "my-gateway"}.get(
        cmd[0], "监听 10.9.8.1:7893 [::]:853 [2001:db8:5::9]:41641 [fe80::1:2ff:fe03:4]%eth0:546 (stub)")


# 真 systemd 上自检会往标准错误写一行定时器状态(2026-12-30 的真报告里就有), 以前被拼在 JSON 后面
TIMER = "health-timer: sub=waiting next_mono=1d 13h 24min 33.239881s next_real="
ERR = [TIMER + "\nTraceback: secret-site.example 解析不了"]
sub_calls = []


def fake_sub(cmd, **kw):
    sub_calls.append((cmd, kw))
    return types.SimpleNamespace(stdout=DOCTOR + "\n", stderr=ERR[0] + "\n" if ERR[0] else "", returncode=1)


report.run = fake_run
report.subprocess = types.SimpleNamespace(run=fake_sub)
report.run_rc = lambda cmd, t=15: (0, "ip saddr 10.9.8.0/24 accept")
report.checks = types.SimpleNamespace(
    _cert_path=lambda: "/x/fullchain.pem", _dot_domain=lambda: "dot.example", _cert_cn=lambda: "dot.example",
    _internal_cidr=lambda: "10.9.8.0/24", _server_ip=lambda: "203.0.113.1", _platform=lambda: "android",
    expected_services=lambda: ["mosdns", "pdg-bot"])


def collect(*args):
    for f in os.listdir(TMP):
        os.unlink(os.path.join(TMP, f))
    sys.argv = ["report.py", *args]
    report.main()
    (one,) = os.listdir(TMP)
    return open(os.path.join(TMP, one), encoding="utf-8").read()


body = collect("--redact-ip")
t("整份报告(--redact-ip)里一处都没有", not [x for x in SECRET if x in body], [x for x in SECRET if x in body])
t("整份报告(--redact-ip): 监听端口那段照旧", "监听 10.9.8.1:7893" in body, body[:300])
t("整份报告(--redact-ip): 主机名一处都没有(开头与每行日志)", "my-gateway" not in body, [l for l in body.splitlines() if "my-gateway" in l][:2])
t("整份报告(--redact-ip): 公网与链路本地 IPv6 都盖住, [::] 照旧", "fe80" not in body and "[::]:853" in body, body[-400:])
t("自检段: 两类点名都盖住, 其余读得懂", all(w in body for w in (
    "[REDACTED_DOMAIN] 应使用 hk，实际使用 DIRECT", "[REDACTED_DOMAIN]（反代为 http://192.168.100.10:80，面板表为 http://192.168.100.11:80）", "分流优先级")), body[:900])
t("自检段: 探测目标与文件名照旧", all(w in body for w in ("www.qq.com →", "design-lan-panels.md", "versions.sh", "geosite_cn.txt")), body[:900])


def sec(text, title):
    """取一段的正文; 没有这一段就是 None。"""
    head = "===== %s =====\n" % title
    return text.split(head, 1)[1].split("\n\n=====", 1)[0].rstrip() if head in text else None


def items(text):
    """自检段里的各项名字; 解不开就是 None。"""
    try:
        return [x["check"] for x in json.loads(sec(text, J))]
    except (TypeError, ValueError):
        return None


J, E = "自检 doctor --json", "自检另外打出的(标准错误)"
t("自检段是一段完整的 JSON, 三项都在", items(body) == ["分流优先级", "内网面板: 反代路由对账", "国内解析"], sec(body, J))
t("定时器状态那行单列一段, 没有丢", TIMER in (sec(body, E) or "") and TIMER not in sec(body, J), sec(body, E))
t("单列的那段同样盖住域名", "secret-site" not in sec(body, E) and "[REDACTED_DOMAIN] 解析不了" in sec(body, E), sec(body, E))
t("自检照旧用 --json 跑, 15 秒封顶", sub_calls and sub_calls[-1][0] == ["python3", "/opt/pdg-bot/doctor.py", "--json"] and sub_calls[-1][1].get("timeout") == 15, sub_calls[-1:])
ERR[0] = ""
b = collect("--redact-ip")
t("没有多打东西时不出那一段", sec(b, E) is None and items(b), b[:300])
ERR[0] = TIMER
for args in ((), ("--full",)):
    b = collect(*args)
    t("%s: 也分成两段, JSON 解得开" % (" ".join(args) or "默认模式"), len(items(b) or ()) == 3 and sec(b, E) == TIMER, b[:300])


def boom(cmd, **kw):
    raise TimeoutError("timed out")


report.subprocess = types.SimpleNamespace(run=boom)
try:
    b = collect("--redact-ip")
except TimeoutError as e:
    b = "报告没出来: %s" % e
t("自检跑不起来 → 照旧写明执行失败, 报告照出", sec(b, J) == "(执行失败: timed out)", b[:300])
report.subprocess = types.SimpleNamespace(run=lambda cmd, **kw: types.SimpleNamespace(stdout="", stderr="Traceback: 坏了", returncode=1))
b = collect("--redact-ip")
t("自检自己崩了 → 报错留在报告里", sec(b, J) == "(无输出)" and sec(b, E) == "Traceback: 坏了", b[:300])
report.subprocess = types.SimpleNamespace(run=fake_sub)

NAMES = set()
tree = ast.parse((ROOT / "deploy/bot/checks.py").read_text(encoding="utf-8"))
docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef))
        and isinstance(n.body[0], ast.Expr)}
for n in ast.walk(tree):
    if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
        NAMES |= {m.group(0) for m in report._LOG_HOST.finditer(n.value)}
gone = sorted(x for x in NAMES if report.redact_doctor("见 " + x) != "见 " + x)
t("checks.py 里写死的 %d 个域名 / 文件名都看得到(新添的要加进 _DOCTOR_KEEP_HOST)" % len(NAMES), len(NAMES) > 20 and not gone, gone)


def G(s):
    return s.replace("+0800 gw ", "+0800 my-gateway ")


for name, args in (("默认模式", ()), ("--full", ("--full",)), ("--full 压过 --redact-ip(仅本机看)", ("--full", "--redact-ip"))):
    b = collect(*args)
    t(name + ": 日志段、自检段、主机名都照旧", G(LINES["mihomo 按域名连不上"]) in b and G(LINES["mosdns 没解析出来"]) in b
      and "主机: my-gateway" in b and "secret-site.example 应使用 hk" in b and "2001:db8:5::9" in b, b[:300])

print("────────────────────────────────────────")
print("通过 %d, 失败 %d" % (P[0], F[0]))
sys.exit(1 if F[0] else 0)
