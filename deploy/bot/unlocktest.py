#!/usr/bin/env python3
"""解锁测试: 从某个出口去访问各服务的公开页面, 看这个地区能不能用。

出口怎么选到: 临时起一个 mihomo, 每个出口给一个只听本机的入口, 测完就关。配置从标准输入进去, 节点
密码不落盘; 正在跑的内核、它的配置和连接都不碰。直出那一项和正在用的内核一样由系统解析, 测到的
就是手机直出会碰到的。

判断只认**看得懂的回应**。网站改版、要人机验证、回了没见过的内容, 一律「说不准」, 不猜成不支持。
测的是出口所在的地区, 不是账号: 账号自己的地区限制这里看不出来。"""
import concurrent.futures as cf
import http.client
import json
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.parse
import zlib

YES, NO, PART, DOWN, UNSURE = "支持", "不支持", "仅自制剧", "无法连接", "无法判断"
WAIT = 10                    # 取一页最多等几秒(跳转、连接、整个响应都算在内)
LIMIT = 3 << 20              # 解压后最多看这么多字节
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")


class Page:
    def __init__(self, status, url, text):
        self.status, self.url, self.text = status, url, text

    def has(self, *words):
        low = self.text.lower()
        return any(w in low for w in words)

    def find(self, pat):
        m = re.search(pat, self.text)
        return m.group(1).upper() if m else ""


def _get(port, url, hops=3):
    """经本机入口取一页, 跟跳转(只跟 https)。连不上抛 OSError。"""
    end = time.monotonic() + WAIT
    while True:
        u = urllib.parse.urlsplit(url)
        c = http.client.HTTPSConnection("127.0.0.1", port, timeout=max(0.1, end - time.monotonic()),
                                        context=ssl.create_default_context())
        try:
            c.set_tunnel(u.hostname, 443)
            c.request("GET", (u.path or "/") + ("?" + u.query if u.query else ""), headers={
                "User-Agent": UA, "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "gzip"})
            r = c.getresponse()
            to = r.headers.get("location") or ""
            if r.status in (301, 302, 303, 307, 308) and to and hops:
                nxt = urllib.parse.urljoin(url, to)
                if urllib.parse.urlsplit(nxt).scheme != "https":
                    return Page(r.status, nxt, "")
                url, hops = nxt, hops - 1
                continue
            un = zlib.decompressobj(31) if r.headers.get("content-encoding") == "gzip" else None
            out = b""
            while len(out) < LIMIT:
                if time.monotonic() > end:
                    raise socket.timeout("超时")
                b = r.read1(65536)
                if not b:
                    break
                out += un.decompress(b, LIMIT) if un else b
            return Page(r.status, url, out.decode("utf-8", "replace"))
        except (http.client.HTTPException, zlib.error) as e:
            raise OSError(type(e).__name__) from e
        finally:
            c.close()


def _loc(port, host):
    """Cloudflare 自带的 /cdn-cgi/trace: 它看到的来访地区。"""
    try:
        return _get(port, f"https://{host}/cdn-cgi/trace").find(r"(?m)^loc=([A-Z]{2})$")
    except OSError:
        return ""


# ChatGPT 与 Claude 官方支持名单里都没有的地方。接口没挡、地区却在这里 —— 按名单算不支持, 免得误报能用
AI_NO = {"CN", "HK", "MO", "RU", "BY", "IR", "SY", "KP", "CU", "VE"}


def _chatgpt(port):
    p = _get(port, "https://api.openai.com/compliance/cookie_requirements")
    at = _loc(port, "chatgpt.com")
    v = (NO if p.has("unsupported_country") or at in AI_NO
         else YES if p.status == 200 and p.has("cookie_consent_required") else UNSURE)
    return v, at


def _claude(port):
    # 不带密钥问接口: 支持的地区回「没带密钥」, 不支持的地区先被地区限制挡掉
    p = _get(port, "https://api.anthropic.com/v1/models")
    at = _loc(port, "claude.ai")
    v = (NO if at in AI_NO or p.status == 403 and p.has("request not allowed", "forbidden")
         else YES if p.status == 401 and p.has("authentication_error") else UNSURE)
    return v, at


# 官方写明网页版到不了的地方; 名单外的都算支持(support.google.com/gemini/answer/13575153)
GEMINI_NO = {"CHN", "RUS", "BLR", "CUB", "IRN", "PRK", "SYR"}


def _gemini(port):
    p = _get(port, "https://gemini.google.com/")
    at = p.find(r',2,1,200,"([A-Z]{3})"')
    return (UNSURE if p.status != 200 or not at else NO if at in GEMINI_NO else YES), at


def _youtube(port):
    p = _get(port, "https://www.youtube.com/premium?hl=en")
    v = (NO if p.has("premium is not available in your country", "premium is not available in your region")
         else YES if p.status == 200 and p.has("ad-free") else UNSURE)
    return v, p.find(r'"(?:INNERTUBE_CONTEXT_GL|GL)":"([A-Z]{2})"')


def _netflix(port):
    # 两部都不是自制剧。有一部能打开 = 全部片库; 都是 404 = 这个地址只给看自制剧
    st = []
    for n in ("81280792", "70143836"):
        p = _get(port, "https://www.netflix.com/title/" + n)
        st.append(p.status)
        if p.status == 200:
            break
    m = re.match(r"/([a-z]{2})(?:-[a-z]{2})?/title/", urllib.parse.urlsplit(p.url).path)
    v = YES if 200 in st else PART if st == [404, 404] else NO if 403 in st else UNSURE
    return v, (m.group(1).upper() if m else "US") if v in (YES, PART) else ""


def _disney(port):
    p = _get(port, "https://www.disneyplus.com/")
    path = urllib.parse.urlsplit(p.url).path
    v = (NO if p.status == 403 or re.search(r"unavailable|preview|comingsoon", path)
         else YES if p.status == 200 and p.has('"pageid":"welcome"') else UNSURE)
    return v, p.find(r'"location":"([A-Z]{2})"')


def _prime(port):
    p = _get(port, "https://www.primevideo.com/")
    at = p.find(r'"currentTerritory":"([A-Z]{2})"')
    return (NO if p.has("isservicerestricted") else YES if p.status == 200 and at else UNSURE), at


def _spotify(port):
    p = _get(port, "https://spclient.wg.spotify.com/signup/public/v1/account?validate=1&email=")
    try:
        d = json.loads(p.text)
        return ({True: YES, False: NO}.get(d.get("is_country_launched"), UNSURE), str(d.get("country") or "")[:2])
    except (ValueError, AttributeError):
        return UNSURE, ""


def _tiktok(port):
    p = _get(port, "https://www.tiktok.com/")
    at = p.find(r'"region":"([A-Z]{2})"')
    v = (NO if p.has("not available in your region", "tiktok is not available") or "notfound" in p.url
         else YES if p.status == 200 and at else UNSURE)
    return v, at


# (键, 显示名, 拿哪个域名算它现在走哪个出口, 「按应用选出口」里对应的应用或空, 判断, 图标)
# 图标用普通表情: 公司标志是自定义表情, Bot 的主人没有 Telegram Premium 就显示不出来。
SITES = (("chatgpt", "ChatGPT", "chatgpt.com", "openai", _chatgpt, "🤖"),
         ("claude", "Claude", "claude.ai", "anthropic", _claude, "✴️"),
         ("gemini", "Gemini", "gemini.google.com", "google-gemini", _gemini, "✨"),
         ("youtube", "YouTube Premium", "www.youtube.com", "youtube", _youtube, "▶️"),
         ("netflix", "Netflix", "www.netflix.com", "netflix", _netflix, "🎬"),
         ("disney", "Disney+", "www.disneyplus.com", "disney", _disney, "🏰"),
         ("prime", "Prime Video", "www.primevideo.com", "", _prime, "📦"),
         ("spotify", "Spotify", "open.spotify.com", "spotify", _spotify, "🎧"),
         ("tiktok", "TikTok", "www.tiktok.com", "tiktok", _tiktok, "🎵"))


def _one(fn, port):
    try:
        return fn(port)
    except OSError:
        return DOWN, ""


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run(jobs, live):
    """jobs = [(服务键, 内核里的出口名)] → {(服务键, 出口名): (结果, 地区)}。live = 正在用的内核配置(dict)。

    临时内核起不来时抛 RuntimeError, 不把「没测成」说成「连不上」; 内核里没有的出口(配置还没生效)是「说不准」。"""
    fns = {s[0]: s[4] for s in SITES}
    known = {"DIRECT"} | {p.get("name") for p in live.get("proxies") or []}
    ports = {x: _free_port() for x in dict.fromkeys(j[1] for j in jobs) if x in known}
    cfg = {"mode": "rule", "log-level": "silent", "allow-lan": False,
           "proxies": [p for p in live.get("proxies") or [] if p.get("name") in ports],
           "listeners": [{"name": f"u{i}", "type": "mixed", "listen": "127.0.0.1", "port": n, "proxy": x}
                         for i, (x, n) in enumerate(ports.items())],
           "rules": ["MATCH,REJECT"]}
    if live.get("dns"):                  # WDA 开着: 解锁域名只问本机 DNS, 临时内核也得照样解析
        cfg["dns"] = live["dns"]
    exe = shutil.which("mihomo") or "/usr/local/bin/mihomo"
    work = tempfile.mkdtemp(prefix="pdg-unlock.")
    try:
        try:
            p = subprocess.Popen([exe, "-d", work, "-f", "-"], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            raise RuntimeError("无法启动临时内核") from e
        try:
            try:
                p.stdin.write(json.dumps(cfg).encode())
                p.stdin.close()
            except OSError as e:
                raise RuntimeError("临时内核未接受配置") from e
            end = time.monotonic() + 8
            for n in ports.values():
                while True:
                    try:
                        socket.create_connection(("127.0.0.1", n), 0.3).close()
                        break
                    except OSError:
                        if p.poll() is not None or time.monotonic() > end:
                            raise RuntimeError("临时内核启动失败") from None
                        time.sleep(0.05)
            with cf.ThreadPoolExecutor(12) as ex:
                got = {j: ex.submit(_one, fns[j[0]], ports[j[1]]) for j in jobs if j[1] in ports}
                return {j: got[j].result() if j in got else (UNSURE, "") for j in jobs}
        finally:
            p.kill()
            p.wait()
    finally:
        shutil.rmtree(work, ignore_errors=True)
