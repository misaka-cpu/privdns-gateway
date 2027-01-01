#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ─────────────────────────────────────────────────────────────────────────────
# 「代理链路 / 代理出口」自检的负控: 每条只撤掉一处, 跑对应判据, 要求它转红, 而且红在**该红的那一条**上
# (FAIL 行里要有指定的字样)。0 条转红、或红在别处, 都判无效。
#
# 每条在自己的临时副本里改(deploy/、lib/ 与用到的几支测试), 不碰工作树, 所以可以同时跑, 也没有还原这一步。
# 先跑一遍没改过的副本(空测): 那一遍必须全绿, 否则后面的红说明不了什么。
# 用法: proxy-path-negative-controls.py [编号...]
# ─────────────────────────────────────────────────────────────────────────────
import concurrent.futures
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import tmpguard  # noqa: E402

BASE = tmpguard.mkdtemp(prefix="negctl-proxypath.")
CK, HC = "deploy/bot/checks.py", "deploy/bot/healthcheck.py"
TABLE, REALBIN, NOTIFY = "tests/test-proxy-path.py", "tests/test-proxy-path-realbin.py", "tests/test-healthcheck-notify.py"
CORE = os.environ.get("PDG_TEST_MIHOMO") or os.path.join(ROOT, "tests", ".bin", "mihomo")

NC = [
    ("不看对照: 不通就赖内核", CK, 'return "kernel" if all(seen) else "exit"', 'return "kernel"', TABLE, "全被关掉"),
    ("目标改成直接报域名(= 普通的节点测速)", CK, "if _px_try(entry, gw, PX_HOSTS[0]):", "if _px_try(entry, PX_HOSTS[0], PX_HOSTS[0]):", TABLE, "只发一条"),
    ("同上, 真内核上看: 整片断线时照样说通", CK, "if _px_try(entry, gw, PX_HOSTS[0]):", "if _px_try(entry, PX_HOSTS[0], PX_HOSTS[0]):", REALBIN, "整片断线"),
    ("只试一轮, 不重来", CK, "PX_WAIT, PX_ROUNDS, PX_GAP = 8, 3, 5", "PX_WAIT, PX_ROUNDS, PX_GAP = 8, 1, 5", TABLE, "第二轮好了"),
    ("同上, 真内核上看: 内核重启时误报", CK, "PX_WAIT, PX_ROUNDS, PX_GAP = 8, 3, 5", "PX_WAIT, PX_ROUNDS, PX_GAP = 8, 1, 5", REALBIN, "内核正停着"),
    ("只认第一个网站", CK, 'PX_HOSTS = ("www.gstatic.com", "www.cloudflare.com")', 'PX_HOSTS = ("www.gstatic.com",)', TABLE, "只有第一个网站不通"),
    ("平时也把加测全发一遍", CK, "    if _px_try(entry, gw, PX_HOSTS[0]):\n        return \"ok\"\n", "", TABLE, "只发一条"),
    ("只要有一轮报域名的通就赖内核", CK, "if all(seen) else", "if any(seen) else", TABLE, "分不清"),
    ("对端回什么都算通", CK, 'return rd(s, 1) in (b"\\x16", b"\\x15")', "return bool(rd(s, 1))", TABLE, "回的不是 TLS"),
    ("没测成报成 🟡(健康自检会当故障通知)", CK, '("info", NAME, "未测试:', '("warn", NAME, "未测试:', TABLE, "没有本机入口"),
    ("内核没在跑也照测", CK, '    if _run(["systemctl", "is-active", "mihomo"])[1].strip() != "active":\n        return None ', '    if False:\n        return None ', TABLE, "不说话"),
    ("本机入口没开时赖节点", CK, 'if r != "ok" and not _port_listening(entry[1]):', "if False:", TABLE, "本机入口没开"),
    ("不看手机走的那个口开没开", CK, "    if not _port_listening(port):", "    if False:", TABLE, "手机走的那个口没开"),
    ("放进普通 doctor(节点断了会让 pdg update 回滚)", CK, "check_transactions, check_install_manifest]", "check_transactions, check_install_manifest, check_proxy_path]", TABLE, "不在普通 doctor 里"),
    ("没放进健康自检", CK, "check_cert, check_redirect, check_proxy_path]", "check_cert, check_redirect]", TABLE, "每 10 分钟的健康自检"),
    ("转发规则没放进健康自检", CK, "check_cert, check_redirect, check_proxy_path]", "check_cert, check_proxy_path]", TABLE, "转发规则也在"),
    ("节点断当轮就通知", HC, 'TWICE = ("代理出口", "代理入口")', "TWICE = ()", NOTIFY, "一条都不发"),
    ("等第二轮时误说已恢复", HC, "elif not found and prev:", "elif not problems and prev:", NOTIFY, "中间不误说恢复"),
    ("忘了记上一轮: 节点真断也永远不通知", HC, '"seen": found}', '"seen": []}', NOTIFY, "第二轮才发"),
    ("等第二轮时把已通知的那份丢了: 恢复后不说", HC, "problems if problems or not found else prev", "problems", NOTIFY, "报过的故障要说恢复"),
    ("通知里指的还是普通 doctor", HC, "sudo pdg doctor --deep</code>", "sudo pdg doctor</code>", NOTIFY, "doctor --deep"),
    ("通知正文不转义", HC, 'html.escape("\\n".join(problems), quote=False)', '"\\n".join(problems)', NOTIFY, "转义过"),
]


def tree(name):
    d = os.path.join(BASE, name)
    for x in ("deploy", "lib"):
        shutil.copytree(os.path.join(ROOT, x), os.path.join(d, x), ignore=shutil.ignore_patterns("__pycache__"))
    os.makedirs(os.path.join(d, "tests"))
    for t in (TABLE, REALBIN, NOTIFY, "tests/tmpguard.py"):
        shutil.copy(os.path.join(ROOT, t), os.path.join(d, t))
    return d


def run(d, test):
    env = dict(os.environ, PDG_TEST_STRICT="1", PDG_TEST_MIHOMO=CORE, PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, test], cwd=d, capture_output=True, text=True, timeout=300, env=env)
    out = p.stdout + p.stderr
    return p.returncode, [x for x in out.splitlines() if x.startswith("[FAIL]")], "Traceback" in out


def one(i):
    title, f, old, new, test, want = NC[i]
    d = tree("nc%02d" % (i + 1))
    p = os.path.join(d, f)
    with open(p, encoding="utf-8") as fh:
        s = fh.read()
    if s.count(old) != 1:
        return "锚点命中 %d 次(应为 1)" % s.count(old), ""
    s = s.replace(old, new)
    try:
        compile(s, f, "exec")
    except SyntaxError as e:
        return "改坏后语法不对: %s" % e, ""
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(s)
    rc, red, tb = run(d, test)
    if tb:
        return "测试抛异常, 不算红", ""
    if not red or rc == 0:
        return "0 条转红", ""
    hit = [x for x in red if want in x]
    return ("" if hit else "红在别处: " + red[0][:120]), "转红 %d 条; %s" % (len(red), (hit or red)[0][7:110])


only = [int(a) - 1 for a in sys.argv[1:] if a.isdigit()] or list(range(len(NC)))
d0 = tree("nc00")
need = sorted({NC[i][4] for i in only})
with concurrent.futures.ThreadPoolExecutor(3) as ex:
    first = list(ex.map(lambda t: run(d0, t), need))
for t, (rc, red, tb) in zip(need, first):
    print("空测 %s: %s" % (t, "全绿" if rc == 0 and not red and not tb else "不绿 —— 后面的结果不作数"), flush=True)
    if rc or red or tb:
        print("\n".join(red))
        sys.exit(2)
bad = 0
with concurrent.futures.ThreadPoolExecutor(5) as ex:          # 真内核那两条大半时间在等, 排在前面先开跑
    order = sorted(only, key=lambda i: NC[i][4] != REALBIN)
    res = dict(zip(order, ex.map(one, order)))
for i in only:
    why, note = res[i]
    bad += bool(why)
    print("%s NC%02d %s —— %s" % ("[有效]" if not why else "[无效]", i + 1, NC[i][0], why or note))
print("负控 %d 条, 有效 %d, 无效 %d" % (len(only), len(only) - bad, bad))
sys.exit(1 if bad else 0)
