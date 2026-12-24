#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""健康自检「代理链路 / 代理出口」· 真内核 + 真防火墙规则 + 模拟的手机。

判定表那一半在 test-proxy-path.py(替身入口)。这一支要证的是替身证不了的那句话: 自检从内核的**本机入口**
发一条连接, 真能代表手机经防火墙改道进来的连接 —— 两种入口共用同一份嗅探失败计数。所以每一格都同时看两样:
自检判成什么, 以及「手机」(单独的网络命名空间, 连 网关地址:443, 走产品模板渲出来的 prerouting 改道, 做完整
TLS 握手)实际通不通。其中一格就是 v1.14.7 修掉的那种整片断线: 去掉 force-domain, 12 条连上不发数据的连接之后。

节点是本机的 SOCKS5 替身, 网站是本机的 TLS 服务。三组互不依赖, 各在自己的命名空间里同时跑。
不碰宿主网络、不联网、不要 root。CI(PDG_TEST_STRICT=1)缺能力判失败; 本机缺能力记 [SKIP] 并说明缺什么。
"""
import importlib.util as u
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "deploy", "bot"))
REAL = os.environ.get("PDG_TEST_MIHOMO") or os.path.join(HERE, ".bin", "mihomo")
GW, SITE, NODE = "192.0.2.10", "198.51.100.20", "198.51.100.30"
HOSTS = ("www.gstatic.com", "www.cloudflare.com")
MODE = sys.argv[1] if len(sys.argv) > 1 else ""


# ── 手机那一侧: 一行一条命令, 一行一个结果。与被测代码不共用任何一行 ──
def phone_main(der):
    want = open(der, "rb").read()

    def tls():
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE      # 直接比对端证书是不是那张, 不走 CA
        try:
            with socket.create_connection((GW, 443), 5) as s:
                s.settimeout(12)
                with ctx.wrap_socket(s, server_hostname=HOSTS[0]) as t:
                    return t.getpeercert(True) == want
        except OSError:
            return False

    def silent(res):
        try:
            with socket.create_connection((GW, 443), 5) as s:
                s.settimeout(6)
                res.append(s.recv(1) == b"")
        except socket.timeout:
            res.append(False)
        except OSError:
            res.append(True)
    print("ready", flush=True)
    for ln in sys.stdin:
        if ln.strip() == "tls":
            print(json.dumps(tls()), flush=True)
        else:
            res = []
            ts = [threading.Thread(target=silent, args=(res,)) for _ in range(12)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print(json.dumps(res == [True] * 12), flush=True)


# ── 网关那一侧: 在 unshare 出来的命名空间里 ──
def gateway_main(group, work):
    import rescue_const
    import sb2mihomo
    spec = u.spec_from_file_location("pdg_checks", os.path.join(ROOT, "deploy", "bot", "checks.py"))
    checks = u.module_from_spec(spec)
    spec.loader.exec_module(checks)

    def sh(*a):
        subprocess.run(a, check=True, stdout=subprocess.DEVNULL)

    def spawn(f, *a):
        threading.Thread(target=f, args=a, daemon=True).start()
    sh("ip", "link", "set", "lo", "up")
    for a in (GW, SITE, NODE):
        sh("ip", "addr", "add", a + "/32", "dev", "lo")
    key, pem, der = [os.path.join(work, x) for x in ("k.pem", "c.pem", "c.der")]
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                    "-keyout", key, "-out", pem, "-subj", "/CN=site.test"], check=True, stderr=subprocess.DEVNULL)
    sh("openssl", "x509", "-in", pem, "-outform", "DER", "-out", der)
    ph = subprocess.Popen(["unshare", "-n", sys.executable, "-B", os.path.abspath(__file__), "--phone", der],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert ph.stdout.readline() == "ready\n"
    sh("ip", "link", "add", "pxh", "type", "veth", "peer", "name", "pxp")
    sh("ip", "link", "set", "pxp", "netns", str(ph.pid))
    sh("ip", "addr", "add", "172.22.254.1/30", "dev", "pxh")
    sh("ip", "link", "set", "pxh", "up")
    for a in (["addr", "add", "172.22.254.2/30", "dev", "pxp"], ["link", "set", "pxp", "up"], ["route", "add", "default", "via", "172.22.254.1"]):
        sh("nsenter", "-t", str(ph.pid), "-n", "ip", *a)

    def phone(cmd):
        ph.stdin.write(cmd + "\n")
        ph.stdin.flush()
        return json.loads(ph.stdout.readline())

    # 防火墙: 产品模板原样渲(只去掉本机没有的那个 include 目录)
    with open(os.path.join(ROOT, "deploy", "firewall", "nftables-mihomo.conf"), encoding="utf-8") as f:
        nft = "".join(x for x in f if not (x.strip().startswith("include") and "nft-input.d" in x))
    for a, b in (("__INTERNAL_CIDR__", "172.22.0.0/16"), ("__SSH_PORT__", "22"), ("__SSH_MATCH__", ""),
                 ("__TAILNET_DIRECT__", "# -"), ("__RESCUE_PORT__", str(rescue_const.port()))):
        nft = nft.replace(a, b)

    def load_nft(text):
        p = os.path.join(work, "nft.conf")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        sh("nft", "flush", "ruleset")
        sh("nft", "-f", p)
        checks._nft_view_reset()
    checks.NFT_CONF, checks.PROFILE_ENV, checks.PLATFORM_FILE = [os.path.join(work, x) for x in ("nft.conf", "profile.env", "platform")]
    with open(checks.PROFILE_ENV, "w") as f:
        f.write("PDG_INTERNAL_CIDR=172.22.0.0/16\n")
    with open(checks.PLATFORM_FILE, "w") as f:
        f.write("android\n")
    load_nft(nft)

    # 网站与节点
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(pem, key)

    def serve(ls, f):
        while True:
            try:
                c = ls.accept()[0]
            except OSError:
                return
            spawn(f, c)

    def site(c):
        try:
            c.settimeout(5)
            t = sctx.wrap_socket(c, server_side=True)
            t.recv(1)
            t.close()
        except OSError:
            c.close()

    def node(c):
        def rd(n):
            b = b""
            while len(b) < n:
                x = c.recv(n - len(b))
                if not x:
                    raise OSError
                b += x
            return b

        def pipe(a, b):
            try:
                while True:
                    x = a.recv(65536)
                    if not x:
                        break
                    b.sendall(x)
            except OSError:
                pass
            for q in (a, b):
                try:
                    q.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        try:
            with c:
                c.settimeout(20)
                rd(rd(2)[1])
                c.sendall(b"\x05\x00")
                host = rd(rd(1)[0]).decode() if rd(4)[3] == 3 else ""
                rd(2)
                if host not in HOSTS:                       # 内核交过来的不是域名: 真节点也连不到
                    return
                up = socket.create_connection((SITE, 443), 5)
                c.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                spawn(pipe, up, c)
                pipe(c, up)
        except OSError:
            pass
    spawn(serve, socket.create_server((SITE, 443), backlog=64), site)
    NLS = [None]

    def node_up():
        NLS[0] = socket.create_server((NODE, 1080), backlog=64)
        spawn(serve, NLS[0], node)

    def node_down():
        NLS[0].shutdown(socket.SHUT_RDWR)
        NLS[0].close()
    node_up()

    with open(os.path.join(ROOT, "deploy", "singbox", "config.json.tmpl"), encoding="utf-8") as f:
        model = json.loads(f.read().replace("__SERVER_IP__", GW))
    model["outbounds"].insert(0, {"type": "socks", "tag": "node1", "server": NODE, "server_port": 1080})
    model["route"]["final"] = "node1"
    core = [None]
    checks.MIHOMO_CFG = os.path.join(work, "config.yaml")

    def start():
        with open(os.path.join(work, "core.log"), "ab") as lf:
            core[0] = subprocess.Popen([REAL, "-d", work, "-f", checks.MIHOMO_CFG], stdin=subprocess.DEVNULL, stdout=lf, stderr=lf)

    def stop():
        if core[0]:
            core[0].kill()
            core[0].wait()

    def up(change=None):
        stop()
        c, _meta = sb2mihomo.singbox_to_mihomo(model, redir_port=7893)
        if change:
            change(c)
        with open(checks.MIHOMO_CFG, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
        start()
        end = time.monotonic() + 20
        while time.monotonic() < end and not checks._port_listening(8445):
            time.sleep(0.05)
        time.sleep(0.5)
    real_run = checks._run                              # systemctl 用替身(命名空间里没有 systemd), nft 真跑
    checks._run = lambda cmd, t=10: (0, "active\n", "") if cmd[0] == "systemctl" else real_run(cmd, t)

    def cell(what, want, want_phone, f=checks.check_proxy_path):
        t = time.monotonic()
        r = f() or ("-", "-", "")
        t, p = time.monotonic() - t, phone("tls")
        good = r[:2] == want and p is want_phone
        print("%s %s: 自检 %s「%s」, 手机%s(%.1f 秒)%s" % ("[OK]  " if good else "[FAIL]", what, r[0], r[1], "通" if p else "不通", t,
              "" if good else " —— 应为 %s, 手机%s; 实际: %s" % (want, "通" if want_phone else "不通", r)), flush=True)
    OK, KER, EXI = ("ok", "代理链路"), ("fail", "代理链路"), ("fail", "代理出口")

    def silent():
        if not phone("silent"):
            print("[FAIL] 前提: 手机那 12 条不发数据的连接没有全被内核关掉, 后面说明不了什么", flush=True)
    if group == "kernel":
        up()
        cell("产品配置", OK, True)
        silent()
        cell("产品配置, 12 条不发数据的连接之后", OK, True)
        up(lambda c: c["sniffer"].pop("force-domain"))
        cell("去掉 force-domain, 还没触发", OK, True)
        silent()
        cell("去掉 force-domain, 触发之后 = 整片断线", KER, False)
        r = [x[:2] for x in (checks.check_redirect(),)]
        print("%s 同一时刻防火墙那项是好的(断在内核里, 不在改道上)" % ("[OK]  " if r == [("ok", "代理入口")] else "[FAIL]"), flush=True)
        stop()
        start()
        time.sleep(1.5)
        cell("照提示重启内核之后", OK, True)
    elif group == "node":
        up()
        node_down()
        cell("节点断了", EXI, False)
        node_up()
        cell("节点好了", OK, True)
    elif group == "misc":
        up()
        stop()
        threading.Timer(3, start).start()
        cell("开始测的时候内核正停着, 3 秒后才起来", OK, True)
        up(lambda c: c.pop("redir-port"))
        cell("内核没在听手机走的那个口", KER, False)
        up()
        load_nft("".join(x for x in nft.splitlines(True) if "redirect to" not in x or x.strip().startswith("#")))
        cell("转发规则整条没了(由「代理入口」那项报)", ("fail", "代理入口"), False, checks.check_redirect)
    stop()
    ph.stdin.close()
    ph.wait()


if MODE == "--phone":
    phone_main(sys.argv[2])
    sys.exit(0)
if MODE == "--gateway":
    gateway_main(sys.argv[2], sys.argv[3])
    sys.exit(0)

import tmpguard  # noqa: E402


def lack(m):
    if os.environ.get("PDG_TEST_STRICT"):
        print("[FAIL] %s —— 严格模式下这是失败, 不是跳过" % m)
        sys.exit(1)
    print("[SKIP] %s —— 这是未验, 不是通过" % m)
    sys.exit(0)


print("══ 代理链路自检 · 真内核 + 真防火墙规则 + 模拟的手机 ══")
if not os.access(REAL, os.X_OK):
    lack("没有钉死版 mihomo(bash tests/prepare-mihomo.sh 可备好)")
ENV = dict(os.environ, PATH="/usr/sbin:/sbin:" + os.environ.get("PATH", "/usr/bin:/bin"), PYTHONDONTWRITEBYTECODE="1")
UNS = ["unshare"] + (["-U", "-r"] if os.geteuid() else []) + ["--net", "--pid", "--fork", "--kill-child", "--mount-proc", "--"]
try:
    p = subprocess.run(UNS + ["sh", "-c", "ip link set lo up && nft list ruleset && ip link add name pxa type veth peer name pxb && openssl version && nsenter --version"],
                       capture_output=True, text=True, timeout=20, env=ENV)
    why = "" if p.returncode == 0 else p.stderr.strip()[-200:]
except (OSError, subprocess.SubprocessError) as e:
    why = type(e).__name__
if why:
    lack("建不出隔离的网络环境(unshare / ip / nft / veth / openssl / nsenter: %s)" % why)
WORK = tmpguard.mkdtemp(prefix="pdg-proxypath.")
GROUPS = {"kernel": 6, "node": 2, "misc": 3}              # 组 → 应有几条结论(少一条说明那组半路停了)
JOBS = {}
for g in GROUPS:
    os.makedirs(os.path.join(WORK, g))
    JOBS[g] = subprocess.Popen(UNS + [sys.executable, "-B", os.path.abspath(__file__), "--gateway", g, os.path.join(WORK, g)],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
npass = nfail = 0
for g, p in JOBS.items():
    try:
        out = p.communicate(timeout=180)[0]
    except subprocess.TimeoutExpired:
        p.kill()
        out = (p.communicate()[0] or "") + "\n[FAIL] 180 秒没跑完"
    print("── %s ──\n%s" % (g, out.rstrip()))
    a, b = out.count("[OK]  "), out.count("[FAIL]")
    npass, nfail = npass + a, nfail + b
    if p.returncode or a + b != GROUPS[g]:
        print("[FAIL] %s 组没跑完整: 退出码 %s, 结论 %d 条(应 %d)" % (g, p.returncode, a + b, GROUPS[g]))
        nfail += 1
print("-" * 62)
print("test-proxy-path-realbin.py: 通过 %d, 失败 %d" % (npass, nfail))
sys.exit(1 if nfail else 0)
