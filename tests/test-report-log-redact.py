#!/usr/bin/env python3
"""`pdg report --redact-ip` 的日志段不许带出「这台手机去过哪」。

以前它只盖公网 IP、内网段和 DoT 域名; 日志段里 mosdns 出错的行带着手机查的域名和手机地址,
mihomo 连不上的行带着「来源 --> 目标」, 都原样留着 —— 而提示语正是叫人加上它再贴公开 issue。

下面 mosdns / mihomo 的行形取自钉定版本真跑出来的日志, 只换了域名和地址。
"""
import importlib.util as u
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
    fdopen=os.fdopen, O_WRONLY=os.O_WRONLY, O_CREAT=os.O_CREAT, O_TRUNC=os.O_TRUNC)
report.run = lambda cmd, t=15: "\n".join(LINES.values()) if cmd[0] == "journalctl" else "监听 10.9.8.1:7893 (stub)"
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
t("默认模式不动日志段", LINES["mihomo 按域名连不上"] in collect())
t("--full 不动日志段", LINES["mosdns 没解析出来"] in collect("--full"))
t("--full 压过 --redact-ip(仅本机看)", LINES["mosdns 没解析出来"] in collect("--full", "--redact-ip"))

print("────────────────────────────────────────")
print("通过 %d, 失败 %d" % (P[0], F[0]))
sys.exit(1 if F[0] else 0)
