#!/usr/bin/env python3
"""tests/test-sniff-pure-ip-realbin.sh 的网络夹具(只用标准库)。三个子命令:

  dns   <监听地址> <名字> <A 记录>        最小 UDP DNS: 只答这一个名字的 A, 其余名字 NXDOMAIN
  tls   <监听地址> <端口> <证书> <私钥>     TLS 服务端: 握手成功后等对端关(最多 3 秒)
  probe --dst <网关> --sni <名字> --cafile <CA> --phases <A|S|G 组合> [--gname 名字] [--gport 8445]

probe 每个事件打一行 `ev=… k=v …`(不打地址), 判定在调用方:
  A  两次正常 TLS(带 SNI、校验证书)                          ev=probe ph=A i=1..2 res=OK|EOF|RST|…
  S  6 条连上就不发数据的连接, 逐条等对端关(最多 5 秒)       ev=silent ph=S i=1..6 by=peer|timeout dt=…
     之后 2 秒、4 秒各一次正常 TLS                            ev=probe ph=S i=1..2 …
  G  经混合入站 CONNECT <gname>:443, 再用 <sni> 做 TLS        ev=gprobe connect=<状态码> res=…
     (名字解析不到: 连不上说明没被改目标; 通了说明已带域名的连接被强制嗅探改成了 SNI 的目标)
"""
import argparse
import socket
import ssl
import struct
import sys
import threading
import time


def cmd_dns(addr, name, ip):
    name = name.lower().rstrip(".")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((addr, 53))
    print("dns ready", flush=True)
    while True:
        q, peer = s.recvfrom(2048)
        if len(q) < 12:
            continue
        qid = struct.unpack("!H", q[:2])[0]
        i, labels = 12, []
        while i < len(q) and q[i] != 0:
            n = q[i]
            labels.append(q[i + 1:i + 1 + n].decode("ascii", "replace"))
            i += 1 + n
        if i + 5 > len(q):
            continue
        qtype = struct.unpack("!H", q[i + 1:i + 3])[0]
        question = q[12:i + 5]
        if ".".join(labels).lower() == name:
            if qtype == 1:
                ans = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + socket.inet_aton(ip)
                r = struct.pack("!HHHHHH", qid, 0x8180, 1, 1, 0, 0) + question + ans
            else:
                r = struct.pack("!HHHHHH", qid, 0x8180, 1, 0, 0, 0) + question
        else:
            r = struct.pack("!HHHHHH", qid, 0x8183, 1, 0, 0, 0) + question
        s.sendto(r, peer)


def cmd_tls(addr, port, cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    ls = socket.socket()
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind((addr, int(port)))
    ls.listen(64)
    print("tls ready", flush=True)

    def one(c):
        try:
            c.settimeout(5)
            t = ctx.wrap_socket(c, server_side=True)
            t.settimeout(3)
            try:
                t.recv(1)
            except Exception:
                pass
            t.close()
        except Exception:
            c.close()

    while True:
        c, _ = ls.accept()
        threading.Thread(target=one, args=(c,), daemon=True).start()


def tls_over(sock, sni, cafile):
    """在已连上的 socket 上做一次客户端 TLS 握手。返回 (结果, 被关前收到的字节数)。"""
    ctx = ssl.create_default_context(cafile=cafile)
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT      # 3.13+ 的默认值; 显式打开, 各版本 Python 判得一样
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    obj = ctx.wrap_bio(inc, out, server_hostname=sni)
    got, deadline = 0, time.monotonic() + 8
    while True:
        try:
            obj.do_handshake()
            return "OK", got
        except ssl.SSLWantReadError:
            data = out.read()
            try:
                if data:
                    sock.sendall(data)
                sock.settimeout(max(0.01, deadline - time.monotonic()))
                chunk = sock.recv(65536)
            except socket.timeout:
                return "TIMEOUT", got
            except ConnectionResetError:
                return "RST", got
            except OSError as e:
                return "ERR:" + type(e).__name__, got
            if not chunk:
                return "EOF", got
            got += len(chunk)
            inc.write(chunk)
        except ssl.SSLCertVerificationError as e:   # 带上校验码, 只看类名分不出是哪一条没过
            return "TLSERR:cert-%s" % e.verify_code, got
        except ssl.SSLError as e:
            return "TLSERR:" + type(e).__name__, got


def cmd_probe(a):
    def connect(port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect((a.dst, port))
        return s

    def probe(ph, i):
        t0 = time.monotonic()
        try:
            s = connect(443)
        except OSError as e:
            print("ev=probe ph=%s i=%d res=CONNFAIL:%s got=0 dt=-" % (ph, i, type(e).__name__), flush=True)
            return
        res, got = tls_over(s, a.sni, a.cafile)
        s.close()
        print("ev=probe ph=%s i=%d res=%s got=%d dt=%.3f" % (ph, i, res, got, time.monotonic() - t0),
              flush=True)

    def silent(i):
        t0 = time.monotonic()
        try:
            s = connect(443)
        except OSError as e:
            print("ev=silent ph=S i=%d by=connfail:%s dt=-" % (i, type(e).__name__), flush=True)
            return
        s.settimeout(5)
        try:
            by = "peer" if s.recv(1) == b"" else "data"
        except socket.timeout:
            by = "timeout"
        except ConnectionResetError:
            by = "peer"
        except OSError as e:
            by = "err:" + type(e).__name__
        s.close()
        print("ev=silent ph=S i=%d by=%s dt=%.3f" % (i, by, time.monotonic() - t0), flush=True)

    for ph in a.phases:
        if ph == "A":
            for i in (1, 2):
                probe("A", i)
        elif ph == "S":
            for i in range(1, 7):
                silent(i)
            time.sleep(2)
            probe("S", 1)
            time.sleep(2)
            probe("S", 2)
        elif ph == "G":
            code, res, got = "-", "-", 0
            try:
                s = connect(a.gport)
                s.sendall(("CONNECT %s:443 HTTP/1.1\r\nHost: %s:443\r\n\r\n" % (a.gname, a.gname)).encode())
                head = b""
                while b"\r\n\r\n" not in head and len(head) < 4096:
                    c = s.recv(4096)
                    if not c:
                        break
                    head += c
                parts = head.split(b" ", 2)
                code = parts[1].decode("ascii", "replace") if len(parts) > 1 else "none"
                res, got = tls_over(s, a.sni, a.cafile) if code == "200" else ("NOCONNECT", 0)
                s.close()
            except OSError as e:
                res = "ERR:" + type(e).__name__
            print("ev=gprobe connect=%s res=%s got=%d" % (code, res, got), flush=True)
    print("ev=done", flush=True)


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "dns" and len(sys.argv) == 5:
        cmd_dns(*sys.argv[2:])
    elif len(sys.argv) >= 2 and sys.argv[1] == "tls" and len(sys.argv) == 6:
        cmd_tls(*sys.argv[2:])
    elif len(sys.argv) >= 2 and sys.argv[1] == "probe":
        ap = argparse.ArgumentParser(prog="sniff_pure_ip_net.py probe")
        ap.add_argument("--dst", required=True)
        ap.add_argument("--sni", required=True)
        ap.add_argument("--cafile", required=True)
        ap.add_argument("--phases", required=True)
        ap.add_argument("--gname", default="nx.pip.test")
        ap.add_argument("--gport", type=int, default=8445)
        a = ap.parse_args(sys.argv[2:])
        if any(c not in "ASG" for c in a.phases):
            print("ev=badphases", flush=True)
            sys.exit(2)
        cmd_probe(a)
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
