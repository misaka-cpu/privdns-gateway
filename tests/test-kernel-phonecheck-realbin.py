#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""换核前的「手机代理那种连接」检查 · 真内核 + 真命名空间(kernelfollow.py phonecheck)。

为什么要有这项检查: 跟上游的机器会自己换上本项目 CI 没跑过的内核; 上游哪天改了嗅探(强制嗅探不再绕开
失败计数, 或只匹配空域名的那条正则不再命中), `mihomo -t`、重启稳定、体检全都看不出来, 手机的代理连接却会
整片断掉。背景见 test-sniff-pure-ip-realbin.sh —— 那一支验「产品配置 + 钉死版」, 这一支验「检查本身分得出好坏」。

「改坏了的新内核」是一层壳: 把交给它的配置改掉一处, 再交给真内核 —— 效果等于上游改了那个行为。
每格只看退出码与说法: 0 通过 / 3 新内核的问题(现在这份过得了) / 1 没做成或分不清。凡是没做成的都不许是 0。

不碰宿主网络、不联网、不要 root(非 root 时检查自己多开一层用户命名空间)。
CI(PDG_TEST_STRICT=1)缺能力判失败; 本机缺能力记 [SKIP] 并说明缺什么。
"""
import concurrent.futures
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "deploy", "bot"))
import sb2mihomo  # noqa: E402
import tmpguard  # noqa: E402

KF = os.path.join(ROOT, "deploy", "bot", "kernelfollow.py")
REAL = os.environ.get("PDG_TEST_MIHOMO") or os.path.join(HERE, ".bin", "mihomo")
PASS, FAIL = [0], [0]


def check(cond, m):
    print("%s %s" % ("[OK]  " if cond else "[FAIL]", m), flush=True)
    (PASS if cond else FAIL)[0] += 1


def finish():
    print("-" * 62)
    print("test-kernel-phonecheck-realbin.py: 通过 %d, 失败 %d" % (PASS[0], FAIL[0]))
    sys.exit(1 if FAIL[0] else 0)


def lack(m):
    if os.environ.get("PDG_TEST_STRICT"):
        check(False, m + " —— 严格模式下这是失败, 不是跳过")
        finish()
    print("[SKIP] %s —— 这是未验, 不是通过" % m)
    sys.exit(0)


print("══ 换核前的「手机代理那种连接」检查 · 真内核 ══")
if not os.access(REAL, os.X_OK):
    lack("没有钉死版 mihomo(bash tests/prepare-mihomo.sh 可备好)")
UNS = ["unshare"] + (["-U", "-r"] if os.geteuid() else [])
try:
    p = subprocess.run(UNS + ["--net", "--pid", "--fork", "--kill-child", "--", "sh", "-c",
                              "PATH=/usr/sbin:/sbin:$PATH; ip link set lo up && nft list ruleset"],
                       capture_output=True, text=True, timeout=20)
    why = "" if p.returncode == 0 else p.stderr.strip()[-200:]
except (OSError, subprocess.SubprocessError) as e:
    why = type(e).__name__
if why:
    lack("建不出隔离的网络环境(unshare / ip / nft: %s)" % why)

WORK = tmpguard.mkdtemp(prefix="pdg-phonecheck.")
BIN, CFG = os.path.join(WORK, "bin"), os.path.join(WORK, "cfg")
os.makedirs(BIN)
os.makedirs(CFG)
# 检查的临时目录建在新内核旁边(产品里就是 pdg 自己的临时目录), 所以先把真内核复制进来 —— 不往 tests/.bin 里写。
shutil.copy(REAL, os.path.join(BIN, "real"))
REAL = os.path.join(BIN, "real")


def shell(name, body):
    path = os.path.join(BIN, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write("#!%s\nimport json, os, socket, subprocess, sys, threading, time\na = sys.argv[1:]\n%s" % (sys.executable, body))
    os.chmod(path, 0o755)
    return path


EXEC = "os.execv(%r, ['mihomo'] + a)\n" % REAL


def tampered(name, code):
    """真内核外面套一层: 先把配置改掉一处。"""
    return shell(name, "i = a.index('-f') + 1\nc = json.load(open(a[i]))\n%s\np = a[i] + '.m'\n"
                       "with open(p, 'w') as f:\n    json.dump(c, f)\na[i] = p\n%s" % (code, EXEC))


HOST = socket.create_server(("127.0.0.1", 0))          # 宿主回环上的一个监听: 命名空间里必须连不到它
SPY = os.path.join(WORK, "spy.json")
B = {
    "real": REAL,
    "force": tampered("force", "c['sniffer'].pop('force-domain')"),
    "regex": tampered("regex", "c['rule-providers']['pdg-pure-ip']['payload'] = ['DOMAIN-REGEX,^x$']"),
    "nosniff": tampered("nosniff", "c['sniffer']['enable'] = False"),
    "fixer": tampered("fixer", "c['sniffer']['force-domain'] = ['rule-set:z']\n"
                               "c['rule-providers']['z'] = {'type': 'inline', 'behavior': 'classical', 'payload': ['DOMAIN-REGEX,^$']}"),
    "exit": shell("exit", "print('level=fatal msg=\"<b>x</b> & y\"')\nsys.exit(1)\n"),
    # 正常访问答得上, 但不发数据的连接一直留着不关: 失败计数喂没喂到无从知道
    "keep": shell("keep", "s = socket.create_server(('0.0.0.0', 7893), backlog=64)\ndef f(c):\n    d = c.recv(9999)\n"
                          "    if d:\n        c.sendall(b'PDG-PROBE-OK')\n    c.close()\n"
                          "while True:\n    threading.Thread(target=f, args=(s.accept()[0],), daemon=True).start()\n"),
    "spy": shell("spy", "run = lambda *c: subprocess.run(c, capture_output=True, text=True).stdout\n"
                        "r = {'links': run('ip', '-o', 'link').count('\\n'), 'route': run('ip', 'route'), 'pid': os.getpid(),\n"
                        "     'cfg': open(a[a.index('-f') + 1]).read(), 'env': sorted(os.environ)}\n"
                        "try:\n    socket.create_connection(('127.0.0.1', %d), 2).close()\n    r['host'] = 'reached'\n"
                        "except OSError as e:\n    r['host'] = type(e).__name__\n"
                        "with open(%r, 'w') as f:\n    json.dump(r, f)\n%s" % (HOST.getsockname()[1], SPY, EXEC)),
    "gone": os.path.join(BIN, "gone"),
}

with open(os.path.join(ROOT, "deploy", "singbox", "config.json.tmpl"), encoding="utf-8") as fh:
    TMPL = fh.read().replace("__SERVER_IP__", "203.0.113.9")


def cfg(name, change=None, **kw):
    """产品渲染器原样渲出来的现网配置(再按需改一处)。"""
    c, _meta = sb2mihomo.singbox_to_mihomo(json.loads(TMPL), redir_port=7893, **kw)
    if change:
        change(c)
    with open(os.path.join(CFG, name), "w", encoding="utf-8") as f:
        json.dump(c, f)
    return os.path.join(CFG, name)


def secrets(c):
    c["secret"] = "S3CRET"
    c["proxies"].append({"name": "x", "type": "ss", "server": "198.51.100.7", "port": 1, "cipher": "aes-128-gcm", "password": "S3CRET"})
    c["rule-providers"]["rs_00000001"] = {"type": "http", "url": "https://u.test/?t=S3CRET", "behavior": "domain", "interval": 1}


C = {"android": cfg("android"), "ios": cfg("ios", tls_ports=[443]), "secret": cfg("secret", secrets),
     "nofix": cfg("nofix", lambda c: c["sniffer"].pop("force-domain"))}
NONET = ["unshare", "-U", "-r", "sh", "-c", 'echo 0 > /proc/sys/user/max_net_namespaces && exec "$@"', "x"]
ASROOT = ["unshare", "-U", "-r"]

#        前缀    新内核    现在这份  现网配置   退出码 说法里要有                 这一格说的是
CELLS = [
    ([], "real", "gone", "android", 0, "已通过", "钉死版 + 产品配置(Android)→ 通过, 而且用不着跑现在这份"),
    ([], "real", "gone", "ios", 0, "已通过", "钉死版 + 产品配置(iOS)→ 通过"),
    (ASROOT, "real", "gone", "android", 0, "已通过", "以 uid 0 跑(产品里就是)→ 通过"),
    ([], "force", "real", "android", 3, "连接中断", "新内核的强制嗅探失效 → 拦下, 算它的问题"),
    ([], "regex", "real", "android", 3, "连接中断", "新内核里那条正则不再匹配空域名 → 拦下"),
    ([], "nosniff", "real", "android", 3, "无法处理手机代理连接", "新内核不嗅探 → 拦下"),
    ([], "exit", "real", "android", 3, "无法启动", "新内核起不来 → 拦下"),
    ([], "keep", "real", "android", 3, "无法测试", "新内核不再关掉不发数据的连接 → 测不出, 不当成通过"),
    ([], "real", "real", "nofix", 1, "无法判断", "现网配置本来就没有修复: 新旧都不过 → 不算新内核的错, 也不当成通过"),
    ([], "real", "fixer", "nofix", 3, "没有这个问题", "同一份配置, 现在这份过得了 → 算新内核的问题"),
    (NONET, "real", "real", "android", 1, "无法创建测试环境", "建不出网络命名空间 → 没做成, 不当成通过"),
    ([], "spy", "real", "secret", 0, "已通过", "带节点与密钥的现网配置 → 照样能跑"),
]


def cmd(pre, new, old, conf):
    return pre + [sys.executable, "-B", KF, "phonecheck", "--new", B[new], "--old", B[old], "--cfg", C[conf]]


def run(cell):
    r = subprocess.run(cmd(*cell[:4]), capture_output=True, text=True, timeout=200, env=dict(os.environ, PDG_X="S3CRET"))
    return r.returncode, (r.stdout + r.stderr).strip()


with concurrent.futures.ThreadPoolExecutor(4) as ex:
    got = list(ex.map(run, CELLS))
for cell, (rc, out) in zip(CELLS, got):
    good = rc == cell[4] and cell[5] in out and "\n" not in out and not [x for x in "<>&" if x in out]
    check(good, "%s(rc=%d)" % (cell[6], rc) + ("" if good else " —— 应为 rc=%d 且含「%s」, 实际: %s" % (cell[4], cell[5], out[-300:])))

try:
    with open(SPY, encoding="utf-8") as fh:
        spy = json.load(fh)
except (OSError, ValueError):
    spy = {}
check(spy.get("links") == 1 and spy.get("route") == "" and spy.get("host") not in (None, "reached") and spy.get("pid", 999) < 50,
      "新内核跑在隔离环境里: 只有回环、没有路由、连不到宿主的回环、进程号也是独立的")
check(spy.get("cfg") and not [x for x in ("S3CRET", "u.test", "198.51.100.7", "203.0.113.9") if x in spy["cfg"]],
      "交给它的配置里没有节点 / 密钥 / 规则集网址 / 真网关地址")
check(spy.get("env") and "PDG_X" not in spy["env"], "调用方的环境变量没有传给它")
check(not [n for n in os.listdir(BIN) if n.startswith("phonecheck.")], "跑完不留临时目录")


def mine():
    ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
    return [x for x in ps.splitlines() if os.path.join(BIN, "phonecheck.") in x]


p = subprocess.Popen(cmd([], "real", "real", "android"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
end = time.monotonic() + 10
while time.monotonic() < end and len(mine()) < 2:
    time.sleep(0.05)
seen = len(mine())
p.send_signal(signal.SIGKILL)
p.wait()
end = time.monotonic() + 60
while time.monotonic() < end and mine():
    time.sleep(0.2)
check(seen >= 2 and not mine(), "外层中途被强杀: 里面的内核与探针自己收掉, 不留进程(当时 %d 个)" % seen)
finish()
