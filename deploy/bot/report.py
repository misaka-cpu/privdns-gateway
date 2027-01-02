#!/usr/bin/env python3
"""pdg report —— 收集一份诊断快照, 方便排障。只读, 不改任何配置。
默认**脱敏**(隐藏 TG token / 代理密码 / uuid / server/user/id / 出口链接), 写到
/opt/pdg-bot/pdg-report-YYYYmmdd-HHMMSS.txt (权限 600)。
  pdg report               默认脱敏
  pdg report --redact-ip   额外隐藏公网 IP / 内网 CIDR / DoT 域名 / 主机名, 自检里点到的你自己的域名,
                           以及日志里手机查过的域名和来源地址(贴公开 issue 用)
  pdg report --full        不脱敏(仅本机查看, 含真实 IP/域名)"""
import os, re, sys, ipaddress, subprocess, datetime

sys.path.insert(0, "/opt/pdg-bot")
try:
    import checks  # 复用证书路径 / DoT 域名 / 本机 IP 推断
except Exception:  # noqa: BLE001
    checks = None

# ── 默认脱敏规则(在最终文本上统一过一遍) ──
_REDACTORS = [
    # Telegram bot token: 数字:长串 (含 URL 里的 .../bot<token>/...; 故不加前导 \b)
    (re.compile(r'\d{6,}:[A-Za-z0-9_-]{20,}'), '[REDACTED_TOKEN]'),
    # UUID(vmess/vless id)
    (re.compile(r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
                r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b'), '[REDACTED_UUID]'),
    # JSON 里的敏感字段(若有泄漏)
    (re.compile(r'("(?:password|uuid|user|username|id|server|method)"\s*:\s*)"[^"]*"'),
     r'\1"[REDACTED]"'),
    # 出口分享链接
    (re.compile(r'((?:ss|ssr|vmess|vless|trojan|hysteria2?|tuic)://)\S+', re.I),
     r'\1[REDACTED]'),
    # bot.env 行 / 启动日志里的 allowed id
    (re.compile(r'(?mi)^(PDG_BOT_TOKEN|PDG_BOT_ALLOWED)=.*$'), r'\1=[REDACTED]'),
    (re.compile(r'(allowed:\s*)[\{\[][^\}\]]*[\}\]]'), r'\1[REDACTED]'),
]
# --redact-ip 时保留的非敏感地址(公共 DNS / 本地), 不打码以保可读
_KEEP_IP = {"1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4", "223.5.5.5", "223.6.6.6",
            "9.9.9.9", "0.0.0.0"}

def redact(s):
    for rx, rep in _REDACTORS:
        s = rx.sub(rep, s)
    return s

def redact_ip(s):
    """额外隐藏公网 IP / 内网 CIDR / DoT 域名(精确匹配 + 公网 IPv4 兜底 + IPv6 除 :: 与 ::1 外全盖)。"""
    if checks:
        for v, lbl in [(checks._internal_cidr(), "[REDACTED_CIDR]"),
                       (checks._dot_domain(), "[REDACTED_DOMAIN]"),
                       (checks._cert_cn(), "[REDACTED_DOMAIN]"),
                       (checks._server_ip(), "[REDACTED_IP]")]:  # 本机公网 IP 显式兜底
            if v:
                s = s.replace(v, lbl)

    def _repl(m):
        ip = m.group(0)
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if a.is_private or a.is_loopback or a.is_unspecified or ip in _KEEP_IP:
            return ip
        return "[REDACTED_IP]"
    s = re.sub(r'\b\d{1,3}(?:\.\d{1,3}){3}\b', _repl, s)
    return _LOG_IP6.sub(_mask_ip, s)

# 日志段另有一层: mosdns 出错的行带着手机查的域名和手机地址, mihomo 连不上的行带着「来源 --> 目标」和命中的规则。
# 这些都是「这台手机去过哪」; 来源又是私网地址, 上面 redact_ip 有意留着私网地址, 盖不住。
# 所以日志段反过来: 凡是像域名、像 IP 的都盖掉, 只放过下面这些。
# 一律按 ASCII 认边界(re.A): 不然「域名example.com不通」这种中文挨着的认不出来, 就漏过去了。
_LOG_KEEP_HOST = {"api.telegram.org"}
_LOG_KEEP_SUFFIX = {"service", "timer", "socket", "yaml", "yml", "json", "txt", "conf", "pem", "log",
                    "go", "mmdb", "dat", "db", "lock", "env", "tmp"}
_PATH_KEEP_SUFFIX = {"py", "sh", "d"}               # 只在绝对路径里放过: 单独出现时它们也可能是域名后缀
_LOG_FIELD = re.compile(r'("(?:qname|client)"\s*:\s*)"[^"]*"')
_LOG_CONN = re.compile(r'(?<!\S)\S+(\s-->\s)(?:\[[^\]\s]*\]|[^\s:]+)')
_LOG_IP4 = re.compile(r'(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\.?\w)', re.A)
_LOG_IP6 = re.compile(r'(?<![\w:.])[0-9A-Fa-f]*:[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*(?![\w:])', re.A)
_LOG_HOST = re.compile(r'(?<![\w-])(?<!\w\.)(?:[A-Za-z0-9_](?:[\w-]*[A-Za-z0-9])?\.)+'
                       r'[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])(?![A-Za-z0-9-])', re.A)

def _mask_ip(m):
    try:
        a = ipaddress.ip_address(m.group(0))
    except ValueError:
        return m.group(0)
    return m.group(0) if a.is_loopback or a.is_unspecified or str(a) in _KEEP_IP else "[REDACTED_IP]"

def _mask_hosts(s, keep_host, keep_suffix):
    def _host(m):
        h = m.group(0)
        word = re.split(r'[\s"\'(\[=,]', m.string[:m.start()])[-1]       # 它所在那一串的开头
        keep = keep_suffix | (_PATH_KEEP_SUFFIX if word.startswith("/") else set())
        if h.lower() in keep_host or h.rsplit(".", 1)[1].lower() in keep:
            return h
        return "[REDACTED_DOMAIN]"
    return _LOG_HOST.sub(_host, s)

def redact_log(s):
    """盖掉日志段里的域名与地址(--redact-ip 才用)。认不准的按要盖处理。"""
    s = _LOG_FIELD.sub(r'\1"[REDACTED]"', s)
    s = _LOG_CONN.sub(r'[REDACTED]\1[REDACTED]', s)
    return _mask_hosts(_LOG_IP6.sub(_mask_ip, _LOG_IP4.sub(_mask_ip, s)), _LOG_KEEP_HOST, _LOG_KEEP_SUFFIX)

# 自检段会点名用户自己的域名: 被抢先匹配的分流规则、内网面板的网址。凡是像域名的都盖, 只放过产品自己写死的
# 探测目标与文件名。以后自检里新添一个写死的域名而忘了加进来, 结果是多盖一个, 不会漏。
_DOCTOR_KEEP_HOST = _LOG_KEEP_HOST | {
    "www.qq.com", "www.gstatic.com", "www.cloudflare.com", "example.com", "captive.apple.com", "push.apple.com",
    "connectivitycheck.gstatic.com", "mtalk.google.com", "android.clients.google.com", "gs-loc.apple.com",
    "gsp-ssl.ls.apple.com", "acme.sh", "versions.sh", "design-lan-panels.md"}
_DOCTOR_KEEP_SUFFIX = _LOG_KEEP_SUFFIX | {"crt", "note", "mrs", "src"}

def redact_doctor(s):
    """盖掉自检段里用户自己的域名(--redact-ip 才用)。私网地址照旧留着, 对账要看。"""
    return _mask_hosts(s, _DOCTOR_KEEP_HOST, _DOCTOR_KEEP_SUFFIX)

def run(cmd, t=15):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
        return (p.stdout + p.stderr).strip() or "(无输出)"
    except Exception as e:  # noqa: BLE001
        return f"(执行失败: {e})"

def run_rc(cmd, t=15):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
        return p.returncode, (p.stdout + p.stderr).strip() or "(无输出)"
    except Exception as e:  # noqa: BLE001
        return 1, f"(执行失败: {e})"

def run_doctor():
    """返回 (自检的 JSON, 它写到标准错误的话)。拼在一起的话, 读报告的脚本解不开那段 JSON。"""
    try:
        p = subprocess.run(["python3", "/opt/pdg-bot/doctor.py", "--json"], capture_output=True, text=True, timeout=15)
        return p.stdout.strip() or "(无输出)", p.stderr.strip()
    except Exception as e:  # noqa: BLE001
        return f"(执行失败: {e})", ""

def section(title, body):
    return f"\n===== {title} =====\n{body.rstrip()}\n"

def _bj_now():
    """报告里给人看的时刻一律按北京时间(服务器多半是 UTC); 日志段用的 short-iso 每行自带时区, 不换。"""
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)


KEEP_REPORTS = 5


def prune_reports(out):
    """只留最近 KEEP_REPORTS 份(含刚写好的这份), 返回删了几份。

    按修改时间排, 不按文件名: 早先的文件名是服务器时区, 现在是北京时间, 混着排会删错。
    只认自己写出来的那种文件名; 删不掉就留着, 不影响这次的报告。
    """
    home, old, gone = os.path.dirname(out), [], 0
    for n in os.listdir(home):
        p = os.path.join(home, n)
        if re.fullmatch(r"pdg-report-(full-)?\d{8}-\d{6}\.txt", n) and p != out and not os.path.islink(p):
            old.append((os.stat(p).st_mtime, p))
    for _t, p in sorted(old, reverse=True)[KEEP_REPORTS - 1:]:
        os.unlink(p)
        gone += 1
    return gone


def main():
    full = "--full" in sys.argv
    rip = "--redact-ip" in sys.argv
    mode = "未脱敏(仅本机)" if full else ("脱敏+隐藏IP/域名" if rip else "脱敏")

    cert = checks._cert_path() if checks else "/etc/mosdns/certs/fullchain.pem"
    dom = checks._dot_domain() if checks else ""
    sip = checks._server_ip() if checks else ""

    parts = [f"PrivDNS Gateway 诊断报告 ({mode})\n生成: 北京时间 {_bj_now():%Y-%m-%d %H:%M:%S}\n"
             f"主机: {'[REDACTED_HOST]' if rip and not full else run(['hostname'])}"]
    for title, doc in zip(("自检 doctor --json", "自检另外打出的(标准错误)"), run_doctor()):
        if doc:
            parts.append(section(title, redact_doctor(doc) if rip and not full else doc))
    # 服务列表按平台一致: iOS 才列 pdg-probe81/pdg-mitm(Android 不含); 内核按当前后端。
    if checks is not None:
        _svcs = list(checks.expected_services())
        if checks._platform() == "ios":
            _svcs.append("pdg-mitm")
    else:
        _svcs = ["mosdns", "mihomo", "pdg-bot"]
    _svcs += ["pdg-rules-update.timer", "pdg-health.timer", "vnstat"]
    parts.append(section("服务状态", "\n".join(
        f"  {s:<14}{run(['systemctl', 'is-active', s])}" for s in _svcs)))
    # 内核版本: v1.6.0 起恒 mihomo(已彻底移除 sing-box 运行时)。
    parts.append(section("mihomo 版本", run(["mihomo", "-v"])))
    parts.append(section("监听端口 (ss -lntu)", run(["ss", "-lntu"])))
    parts.append(section("证书 (CN / 有效期)",
                         run(["openssl", "x509", "-in", cert, "-noout", "-subject", "-enddate"])))
    parts.append(section(f"DoT A 记录 ({dom or '?'} @1.1.1.1, 本机应为 {sip or '?'})",
                         run(["dig", "+short", dom, "@1.1.1.1"]) if dom else "(未知 DoT 域名)"))
    fw_rc, fw = run_rc(["nft", "list", "chain", "inet", "pdg", "input"])
    if fw_rc != 0:
        fw = run(["nft", "list", "chain", "inet", "filter", "input"])
    parts.append(section("防火墙 input 链", fw))
    logs = run(["journalctl", "-u", "pdg-bot", "-u", "mosdns", "-u", "mihomo",
                "-n", "80", "--no-pager", "-o", "short-iso"]
               + (["--no-hostname"] if rip and not full else []), t=20)     # 每行开头那个主机名
    parts.append(section("最近日志 (pdg-bot / mosdns / mihomo, 80 行)",
                         redact_log(logs) if rip and not full else logs))

    text = "".join(parts)
    if not full:
        text = redact(text)
        if rip:
            text = redact_ip(text)

    ts = _bj_now().strftime("%Y%m%d-%H%M%S")
    out = f"/opt/pdg-bot/pdg-report-{'full-' if full else ''}{ts}.txt"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    print(f"✅ 已生成诊断报告(600, {mode}): {out}")
    try:
        gone = prune_reports(out)
    except OSError:          # 删不掉就留着: 报告已经写好, 不能因为清理没成说成没生成
        gone = 0
    if gone:
        print(f"   仅保留最近 {KEEP_REPORTS} 份，已删除较早的 {gone} 份。")
    if full:
        print("   ⚠️ 此文件含真实 IP/域名等, 仅供本机查看, 别直接外发。")
    else:
        print("   已隐藏 token/密码/uuid/出口链接。" +
              ("公网 IP/内网段/DoT 域名/主机名、自检里点到的你自己的域名, 日志里查过的域名和来源地址也已打码。" if rip
               else "贴公开 issue 前建议加 --redact-ip 连 IP/域名一起隐藏。"))

if __name__ == "__main__":
    main()
