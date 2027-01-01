#!/usr/bin/env python3
"""PrivDNS Gateway — Telegram 管理 bot v3 (纯标准库, long-poll)。

出口  : 列表 / 添加(ss/vmess/trojan/vless 链接) / 删除 / 改名(级联更新引用) / 设默认出口 / 故障切换组(urltest)
分流  : 规则列表 / 添加(域名→出口|direct) / 删除 / 添加规则集(Surge .list URL→出口) / 删除规则集
诊断  : 状态 / 端到端测出口延迟(clash_api) / 流量统计(clash_api)
运维  : 重启 / 更新规则库(geosite + 规则集) / iOS 描述文件下发 / 配置备份·恢复

UI 原地编辑消息(editMessageText), 不刷屏。改 sing-box 前备份, check 失败自动回滚。
环境变量: PDG_BOT_TOKEN, PDG_BOT_ALLOWED(逗号分隔的 user id)
注: 模块可被 import (供定时任务调用 refresh_rulesets), 此时无需 token。
"""
from __future__ import annotations
import base64, contextlib, datetime, fcntl, hashlib, html, http.client, io, json, os, re, shutil, signal, socket, subprocess, sys, syslog, tarfile, tempfile, threading, time, uuid
import concurrent.futures
import urllib.parse, urllib.request, urllib.error
from collections import Counter
# 保证能 import 同目录的 sb2mihomo —— 不管本模块是被当脚本跑, 还是被定时任务/健康检查/测试 import。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TOKEN = os.environ.get("PDG_BOT_TOKEN", "")
ALLOWED = {int(x) for x in os.environ.get("PDG_BOT_ALLOWED", "").replace(" ", "").split(",") if x}
SB = "/etc/sing-box/config.json"
RS_DIR = "/etc/sing-box/rs"
# ── 内核后端(原型: sing-box | mihomo)──────────────────────────────────────────
# model 始终以 SB(sing-box JSON)为唯一数据源; mihomo 模式下由 sb2mihomo 渲染成 YAML 再跑。
# 所有出口/规则/故障组管理代码不变(仍改 SB), 只有 apply 的"校验+重启核心"这层按后端分支。
MIHOMO_DIR = "/etc/mihomo"
MIHOMO_CFG = MIHOMO_DIR + "/config.yaml"
MIHOMO_BIN = "mihomo"
import mihomorender                              # 渲染链的共享实现(救援/恢复也用同一份)
MIHOMO_REDIR = mihomorender.MIHOMO_REDIR
# 内网面板表(方案 B)。渲染 mihomo 配置时要据它把面板域名指到本机反代 ——
# 与反代配置、出站白名单同一个真源。
LAN_TABLE_FILE = "/etc/privdns-gateway/lan-panels.json"
# mihomo 有路径安全限制: external-ui 等文件路径须在工作目录(-d)下或 SAFE_PATHS 白名单内。
# 观测面板 UI 在 /etc/sing-box/ui/dist(与 sing-box 共用), 不在 /etc/mihomo 下 → 用 SAFE_PATHS 放行,
# 使 mihomo 服务运行 + 本进程发起的所有 `mihomo -t` 校验都认这个 UI 路径。
os.environ.setdefault("SAFE_PATHS", "/etc/sing-box/ui/dist")
BACKEND_MARKER = "/etc/privdns-gateway/backend"   # 内容 mihomo / singbox; 读不到则默认 singbox
PROFILE_ENV = "/etc/privdns-gateway/profile.env"  # 持久化开关(PDG_LOWMEM / PDG_TFO 等)
MOSDNS_CONF = "/etc/mosdns/config.yaml"
MOSDNS_DIRECT = "/etc/mosdns/rules/custom_direct.txt"
MOSDNS_HIJACK = "/etc/mosdns/rules/custom_hijack.txt"   # 指到出口的域名: 必须劫持才进得了代理
RS_META = "/opt/pdg-bot/rulesets.json"
UPDATE_SCRIPT = "/opt/pdg-bot/update-rules.sh"
IOS_TMPL = "/opt/pdg-bot/pdg-dot.mobileconfig.tmpl"
CERT = os.environ.get("PDG_CERT", "/etc/mosdns/certs/fullchain.pem")
CERT_DIR = os.path.dirname(CERT)
CLASH = "http://127.0.0.1:9090"
DELAY_URL = "http://www.gstatic.com/generate_204"
API = "https://api.telegram.org/bot" + TOKEN
state: dict[int, str] = {}
del_sel: dict[int, set] = {}   # 删规则多选: chat -> 已勾选域名集合

# ── Telegram (每线程各复用一条 HTTPS 长连接) ──
# thread-local: 主循环 getUpdates(轮询)与后台任务发消息(API)各用自己的连接,
# 一条 HTTPS 连接不能被多线程并发复用(交错请求会串包), 故按线程隔离而非全局共享。
_tls = threading.local()

API_TIMEOUT = 70                 # socket **空闲**超时上限(主轮询 getUpdates 靠它)
API_READ_CHUNK = 65536           # 按块读响应, 每块之间重新核对绝对期限


class _ApiDeadline(Exception):
    """这次调用的绝对期限到了。与 socket 空闲超时是两回事: 后者管"多久没收到字节",
    前者管"这次操作总共可以花多久"。对端每 100ms 吐 4 个字节, 空闲超时永远不触发,
    绝对期限照样必须触发。"""


def _api_idle_timeout(deadline):
    """这一次传输的 socket 空闲超时 = 默认上限与剩余绝对预算的较小者。"""
    if deadline is None:
        return API_TIMEOUT
    return max(0.05, min(API_TIMEOUT, deadline - time.monotonic()))


class _ApiGuard:
    """到点就把这条 socket 的收发关掉, 让**任何**阶段正在阻塞的读立刻结束。

    为什么非要它: 一次响应的阻塞点不止"响应体"这一处 —— 沿 http.client 的调用栈数,
    至少有状态行(_read_status → fp.readline)、响应头(begin → parse_headers 的多次 readline)、
    分块头与尾部(_read_next_chunk_size / _read_and_discard_trailer 的 readline)、响应体
    (read1 → fp.read1)。前两处发生在 getresponse() **里面**, 中间两处发生在 read1()
    **里面** —— 调用方在循环里查期限, 一次也查不到它们。

    socket 超时也顶不上: 它管的是"多久没收到字节"(空闲), 每收到一个字节就重新计时。
    对端逐字节慢吐时它永远不触发, 整个响应可以远超绝对期限 —— 实测状态行慢吐让
    1.00s 预算的调用跑到 4.26s。

    还有一个更隐蔽的: `Connection: close` 时 getresponse() 会把 conn.sock 置空, 而响应流
    照样能继续读。此时"每轮 settimeout 到 conn.sock 上"这一手一次都不会执行。

    所以按**绝对时刻**在这条 socket 上 shutdown: 不是让外层返回了事, 是真的把本次网络
    工作结束掉, 不留后台线程继续读。用 shutdown 而不是 close —— 关掉别的线程正阻塞着的
    fd 是未定义行为, shutdown 则会让阻塞中的读立刻拿到 EOF/错误。
    """

    __slots__ = ("sock", "timer", "fired")

    def __init__(self, sock, deadline):
        self.sock, self.timer, self.fired = sock, None, False
        if sock is None or deadline is None:
            return
        self.timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._fire)
        self.timer.daemon = True
        self.timer.start()

    def _fire(self):
        self.fired = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def cancel(self):
        if self.timer is not None:
            self.timer.cancel()


def _api_read(sock, resp, deadline):
    """按绝对期限读完响应体。

    sock 是**请求发出时抓住的那条** socket, 不是 conn.sock: `Connection: close` 之后
    conn.sock 已经是 None, 而响应流还能继续读 —— 依赖 conn.sock 就等于这一路完全没有约束。

    必须用 read1 而不是 read: read(n) 底层是 BufferedReader.read(n), 它会**读满 n 或读到
    EOF 才返回** —— 于是"每块之间查期限"实际上要等整个响应读完才第一次执行, 等于没查。
    read1(n) 只返回当下这一次底层读到的那一段, 期限检查才真的落在读取**过程**里。

    这里的逐轮检查只是细粒度的第一道; 单次 read1 内部还可能有多个阻塞 readline(分块头、
    尾部), 那一层由 _ApiGuard 按绝对时刻兜底。
    """
    buf = bytearray()
    while True:
        if deadline is not None:
            if time.monotonic() >= deadline:
                raise _ApiDeadline()
            if sock is not None:
                try:
                    sock.settimeout(_api_idle_timeout(deadline))
                except OSError:
                    pass                 # 已被 guard 关掉 —— 下面的读会立刻结束
        b = resp.read1(API_READ_CHUNK)
        buf += b
        # 读完就跳出, 不再多绕一圈查期限: 响应已经完整拿到了, 却因为"下一轮开始时刚好
        # 超期"把它丢掉, 那是把成功判成失败。期限管的是还要不要**继续等**。
        if not b or resp.length == 0 or resp.isclosed():
            break
    # read() 读满 Content-Length 会自己收尾, read1() **不会** —— 不补这一下, 连接就停在
    # "Request-sent", 下一次调用撞 ResponseNotReady 后白白重连一次(keep-alive 名存实亡)。
    resp.close()
    return bytes(buf)


def _api_keepalive(sock):
    """让这条连接安静 15 秒就探一下对端。

    getUpdates 最多干等 50 秒, 期间一个字节都没有。路上任何一处把安静的连接忘掉(VPS 自带的
    nf_conntrack_tcp_timeout_established 有设成 30 秒的, 运营商的 NAT 也会), Telegram 之后送来的
    点击就进不来, 要等 70 秒的空闲超时才重连 —— 用户停一会儿再点, 最久等四十多秒。
    探测让沿途一直记得这条连接; 对端真断了, 也在 30 秒左右发现, 不必等满 70 秒。"""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
    except (OSError, AttributeError):
        pass                             # 设不上就和以前一样, 不影响收发


def post(method, params, deadline=None):
    """调一次 Telegram API。

    deadline(time.monotonic 的绝对时刻)给了就**真正约束**这一次调用, 三个位置缺一不可:

      · **建连**时 socket 空闲超时取剩余与默认值的较小者;
      · **复用**连接时同样按本次剩余重设(conn.timeout 只在建连时生效, 已连上的还要
        settimeout 到那条 socket 上) —— 否则 150s 预算跑掉 109s 之后, 最后一次传输
        还在用建连时的 70s; 反过来, 上一次更新任务留下的短超时也不会被 deadline=None
        的调用继承;
      · **整个响应**都在期限之内, 不只是"普通响应体":
          - 逐轮核对(见 _api_read)管响应体这一层;
          - 状态行、响应头在 getresponse() 里面, 分块头与尾部在 read1() 里面 —— 调用方
            的循环一次也查不到它们, 由 _ApiGuard 按绝对时刻 shutdown 那条 socket 兜底;
          - 读完之后再判一次: 逐轮检查通过、之后才到齐的完整 JSON, 内容是完整的, 但它是
            期限**之后**才到的 —— 按时到达和内容完整是两件事。

    剩余为 0 就直接放弃, 重试也要重新看剩余; 期限在响应途中到达则结束这次网络工作
    (shutdown + 关连接)、不重试, 不留后台线程继续读。
    调用方不传 deadline 时上限就是 API_TIMEOUT(只有空闲超时, 没有绝对期限), 行为与从前一致。

    **覆盖边界(不要读成"所有网络阶段都有硬上界")**: _ApiGuard 要先拿到 socket 才能武装,
    而 socket 是 conn.request() 之后才有的 —— 所以**建连(TCP connect + TLS 握手)与发送请求**
    这几段不在 guard 之内, 它们目前只受 socket 超时 _to = min(API_TIMEOUT, 剩余) 约束:
    单次阻塞不会越过期限, 但握手里的多次往返理论上仍可能累计超出。这一段尚未复现、
    也未验证, 按已登记的独立问题处理, 不在这里顺手改。
    """
    body = json.dumps(params).encode()
    path = "/bot" + TOKEN + "/" + method
    hdr = {"Content-Type": "application/json", "Connection": "keep-alive"}
    for attempt in (0, 1):                       # 连接断了就重连重试一次
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                print("api", method, "deadline-exceeded"); return {}
        try:
            _to = _api_idle_timeout(deadline)
            conn = getattr(_tls, "conn", None)
            if conn is None:
                conn = http.client.HTTPSConnection("api.telegram.org", timeout=_to)
                _tls.conn = conn
            else:
                # 复用的连接必须按**本次**的剩余预算重设 —— 否则 150s 预算里跑掉 109s 之后,
                # 最后那次传输还在用建连时的 70s。反过来, 上一次更新任务留下的短超时也不能
                # 被 deadline=None 的调用继承: 那会让一次本该有 70s 的调用在几秒后被误判超时。
                conn.timeout = _to
                if conn.sock is not None:
                    conn.sock.settimeout(_to)
            conn.request("POST", path, body, hdr)
            _api_keepalive(conn.sock)              # 每次都设: http.client 会自己悄悄重连, 那是条新 socket
            # 必须在 getresponse() **之前**抓住这条 socket: Connection: close 会在
            # getresponse() 里把 conn.sock 置空, 之后就再也拿不到正在读的那个资源了。
            sk = conn.sock
            guard = _ApiGuard(sk, deadline)
            try:
                resp = conn.getresponse()          # 状态行 + 响应头也在期限之内
                data = _api_read(sk, resp, deadline)
            finally:
                guard.cancel()
            if guard.fired:
                raise _ApiDeadline()
            if deadline is not None and time.monotonic() >= deadline:
                # 逐轮检查通过之后才读完的那一次: 内容是完整的, 但它是期限**之后**才到齐的。
                # 按时到达和内容完整是两件事, 不能拿后者冒充前者。
                raise _ApiDeadline()
            return json.loads(data) if data else {}
        except _ApiDeadline:
            # 期限到了: 本次实际网络工作到此为止 —— 关掉连接, 不留阻塞线程, 也不重试。
            try:
                c = getattr(_tls, "conn", None)
                if c:
                    c.close()
            except Exception:  # noqa: BLE001
                pass
            _tls.conn = None
            print("api", method, "deadline-exceeded-in-read"); return {}
        except Exception as e:  # noqa: BLE001
            try:
                c = getattr(_tls, "conn", None)
                if c:
                    c.close()
            except Exception:  # noqa: BLE001
                pass
            _tls.conn = None
            if attempt:
                print("api", method, type(e).__name__); return {}   # 不打印异常正文(可能含参数)

# ── 有界后台执行器 + per-chat BUSY 锁 + 配置写串行化 ──────────────────────────
# 慢操作(解析/校验/写配置/重启服务)放进有上限的线程池, 主 getUpdates 轮询不等它;
# 不每次操作新建线程。同一 chat 已有任务时拒绝再次触发(防重复点击/连发)。
_EXEC = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="pdg-bg")
_busy: dict[int, bool] = {}
_busy_lock = threading.Lock()
_cfg_lock = threading.Lock()                     # 进程内串行化"写 sing-box 配置"
LOCKFILE = os.environ.get("PDG_LOCKFILE", "/run/privdns-gateway.lock")   # 与 pdg update/rollback 共用
BUSY_MSG = "已有配置操作正在执行,请稍候再试。"   # apply_sb 拿不到锁(进程内或跨进程)时的安全返回
NOLOCK_MSG = ("⛔ 无法锁定配置文件，本次未执行。\n"
              "请在服务器上检查 /run 是否可写，然后重试。")
# 上一次取锁失败的原因: "" = 忙, 非空 = 锁不可用。**按线程存**: 进程级全局会被并发覆盖 ——
# A 线程刚记下"锁文件打不开"、还没来得及 busy_msg(), B 线程进 _cfg_guard() 就把它清空了,
# 于是 A 把环境故障说成"已有配置操作正在执行", 真正的 /run 坏掉被掩盖。
_cfg_lock_state = threading.local()


def _cfg_lock_error():
    return getattr(_cfg_lock_state, "err", "")

class _PanelOwnershipError(Exception):
    pass

def _acquire_busy(chat):
    with _busy_lock:
        if _busy.get(chat):
            return False
        _busy[chat] = True
        return True

def _release_busy(chat):
    with _busy_lock:
        _busy.pop(chat, None)

def run_bg(chat, fn):
    """提交后台任务; 同一 chat 已有任务则友好拒绝。fn 自行发消息。返回 Future(被拒=None)。"""
    if not _acquire_busy(chat):
        send_plain(chat, "正在处理上一项操作,请稍候")
        return None
    def wrap():
        try:
            fn()
        except Exception as e:  # noqa: BLE001  # 不打印异常正文(可能含节点凭据)
            print("bg task err", type(e).__name__, flush=True)
        finally:
            _release_busy(chat)
    try:
        return _EXEC.submit(wrap)
    except Exception:  # noqa: BLE001            # 执行器已关闭等 → 释放 BUSY, 不静默泄漏
        _release_busy(chat)
        send_plain(chat, "后台繁忙,请稍后再试")
        return None

@contextlib.contextmanager
def _cfg_guard():
    """进程内串行(_cfg_lock, 非阻塞)+ 跨进程 flock(与 pdg update/rollback 协调)。

    两把锁任一被占 → yield False(立即友好返回, 绝不阻塞主轮询);
    **锁文件不可用同样 yield False**(fail-closed), 并把原因记进本线程的 _cfg_lock_state
    供调用方区分 "有人正在改" 与 "锁坏了"。"""
    _cfg_lock_state.err = ""                     # 只清本线程的, 别踩别人正要读的那份
    if not _cfg_lock.acquire(blocking=False):    # 非阻塞: 本进程已有配置操作在跑 → 立刻让路, 不卡主循环
        yield False
        return
    try:
        try:
            f = open(LOCKFILE, "w")
        except OSError as e:
            # fail-closed: 打不开锁文件就**不写**。旧实现退化成"只做进程内串行"继续写 ——
            # 那时 CLI/定时任务照样能同时改同一份配置, 谁也拦不住。
            _cfg_lock_state.err = "%s: %s" % (LOCKFILE, type(e).__name__)
            yield False
            return
        locked = False
        try:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                yield False                      # pdg update/rollback 正持锁
                return
            yield True
        finally:
            if locked:                           # 只在确实拿到锁时解锁(避免误放别的持有者)
                try:
                    fcntl.flock(f, fcntl.LOCK_UN)
                except Exception:  # noqa: BLE001
                    pass
            f.close()
    finally:
        _cfg_lock.release()

def send_document(chat, filename, data, caption=""):
    """multipart/form-data 上传文件 (备份 / iOS 描述文件)。"""
    boundary = "----pdg" + uuid.uuid4().hex
    pre = []
    def fld(name, val):
        pre.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n").encode())
    fld("chat_id", str(chat))
    if caption:
        fld("caption", caption); fld("parse_mode", "HTML")
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; "
            f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    body = b"".join(pre) + head + data + b"\r\n" + (f"--{boundary}--\r\n").encode()
    req = urllib.request.Request(API + "/sendDocument", data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except Exception as e:  # noqa: BLE001
        print("senddoc", e); send_plain(chat, f"发送文件失败: {e}"); return {}

def tg_download(file_id):
    r = post("getFile", {"file_id": file_id})
    fp = r.get("result", {}).get("file_path")
    if not fp:
        raise ValueError("getFile 失败")
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{fp}", timeout=120) as resp:
        return resp.read()

# 一级菜单: 只放常用诊断 + 4 个分类入口 (展开二级, 避免一屏按钮看花眼)
MENU = {"inline_keyboard": [
    [{"text": "🔄 更新", "callback_data": "upd_check"}, {"text": "🩺 自检", "callback_data": "doctor"}],
    [{"text": "🚦 测出口", "callback_data": "test"}, {"text": "📈 流量", "callback_data": "traffic"}],
    [{"text": "📤 出口管理", "callback_data": "nav:exit"}, {"text": "📑 分流管理", "callback_data": "nav:rule"}],
    [{"text": "📱 客户端", "callback_data": "nav:client"}, {"text": "🛠 运维", "callback_data": "nav:ops"}],
    [{"text": "🛡 去广告", "callback_data": "adblock:menu"}],
]}
# 去广告二级菜单。**只有查看与用户规则**: 启用/停用与第三方表更新不在这里 —— 那两件事会
# 改变整台网关的解析行为并重启 mosdns, 属于要人坐在终端前确认的操作, 不该是手机上一次误触。
ADBLOCK_MENU = {"inline_keyboard": [
    [{"text": "📊 当前状态", "callback_data": "adblock:status"}],
    # 启用/停用与规则集管理以前只有 CLI 有。少了它们, Telegram 这边就是**半个功能**:
    # 用户能往一份永远不会被下载的表里加单条域名, 却没有任何一条路把新表用起来。
    [{"text": "🟢 启用", "callback_data": "adblock:enable"},
     {"text": "🔴 停用", "callback_data": "adblock:disable"}],
    [{"text": "➕ 添加阻断规则", "callback_data": "adblock:add"},
     {"text": "➖ 删除阻断规则", "callback_data": "adblock:del"}],
    [{"text": "🔎 查询域名", "callback_data": "adblock:check"}],
    [{"text": "📚 规则集(第三方源)", "callback_data": "adblock:src"}],
    [{"text": "↩️ 返回", "callback_data": "adblock:back"}],
]}
ADBLOCK_SRC_BACK = {"inline_keyboard": [
    [{"text": "⬅️ 返回规则集", "callback_data": "adblock:src"}],
    [{"text": "🛡 去广告菜单", "callback_data": "adblock:menu"}],
]}
ADBLOCK_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回去广告", "callback_data": "adblock:menu"}],
                                    [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
ADBLOCK_CANCEL = {"inline_keyboard": [[{"text": "✖️ 取消", "callback_data": "adblock:cancel"}]]}
BACK = {"inline_keyboard": [[{"text": "⬅️ 返回主菜单", "callback_data": "menu"}]]}
EXIT_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回出口管理", "callback_data": "nav:exit"}],
                                [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
APP_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回应用列表", "callback_data": "appx"}],
                                [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
RULE_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回分流管理", "callback_data": "nav:rule"}],
                                [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
OPS_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回运维", "callback_data": "nav:ops"}],
                               [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
DNS_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回 DNS 上游", "callback_data": "dnsup"}],
                               [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
# 旧 TG 消息里的 WLOC 按钮点下去会看到这一段。TG 消息不会自己消失, 所以这条路必须一直在。
# 文案要说清三件事, 缺一件用户就得来问: 功能没了、他手机上那份描述文件要怎么办、以及那张
# 已经被他手动信任过的根证书该怎么处理 —— 最后一件尤其不能省: 网关这边退役并不会让手机上
# 那张受信根证书消失, 而一张还被信任着、私钥又不知所踪的根证书, 是留给用户的真实风险。
WLOC_RETIRED_TEXT = (
    "🍏 <b>位置改写(WLOC)已退役</b>\n\n"
    "这个功能连同它专属的 MITM 执行能力已经从网关移除: 不再改写 Apple 网络定位响应, "
    "不再签发或下发根证书, 相关服务与流量接管也已撤除。\n\n"
    "<b>你需要完成两件事:</b>\n"
    "① 到「📱 客户端」<b>重新生成并安装 iOS 描述文件</b> —— 新的那份不含根证书。\n"
    "② 到 iPhone「设置 → 通用 → 关于本机 → 证书信任设置」，<b>关掉对 "
    "PrivDNS Gateway MITM CA 的信任</b>；再到「设置 → 通用 → VPN 与设备管理」把旧的描述"
    "文件删掉。网关退役不会自动取消手机上已经给出的信任。\n\n"
    "定位相关的其它功能不受影响，DNS、分流与代理照常。")

def _back_rows(kb):
    return [row[:] for row in kb["inline_keyboard"]]

def _nav(key):
    """二级子菜单 (标题, 键盘)。每个子菜单末尾自带「返回主菜单」。"""
    subs = {
        "exit": ("📤 <b>出口管理</b> — 选一项:", [
            [{"text": "📋 列表", "callback_data": "exit_list"}, {"text": "➕ 添加", "callback_data": "add_exit"},
             {"text": "🗑 删除", "callback_data": "del_exit"}],
            [{"text": "🎯 默认出口", "callback_data": "setfinal"}, {"text": "↕️ 出口排序", "callback_data": "order_exit"},
             {"text": "✏️ 重命名", "callback_data": "ren_exit"}],
            [{"text": "🔀 新建故障组", "callback_data": "add_grp"}, {"text": "✏️ 编辑故障组", "callback_data": "edit_grp"}]]),
        "rule": ("📑 <b>分流管理</b> — 选一项:", [
            [{"text": "📱 按应用选出口", "callback_data": "appx"}, {"text": "🔓 解锁测试", "callback_data": "ulk"}],
            [{"text": "📋 规则", "callback_data": "rules"}, {"text": "➕ 添加规则", "callback_data": "add_rule"},
             {"text": "🗑 删除规则", "callback_data": "del_rule"}],
            [{"text": "✏️ 修改出口", "callback_data": "edit_rule"}, {"text": "🔎 查询域名出口", "callback_data": "testdom"}],
            [{"text": "📚 添加规则集", "callback_data": "add_rs"}, {"text": "🗑 删除规则集", "callback_data": "del_rs"}],
            [{"text": "✏️ 重命名规则集", "callback_data": "edit_rs"}]]),
        # 客户端接入按平台分岔: Android 只给私密DNS 主机名; iOS 只给描述文件按钮。公共项(DoT 域名 / TG 出口)两平台都留。
        # 「手机链路测试」两平台都有: 它验的是"手机经内网卡到不到得了网关", 与 iOS 描述文件
        # 或 Android 私密 DNS 都无关 —— 哪个平台连不上都要能查。
        "client": ((f"📱 <b>客户端接入</b>\nDoT 域名：<code>{_dot_host()}</code>\n请生成并安装 iOS 描述文件。", [
            [{"text": "📱 iOS 描述文件", "callback_data": "ios"}],
            [{"text": "📡 手机链路测试", "callback_data": "linktest"}],
            [{"text": "🌐 DoT 自定义域名", "callback_data": "setdot"}],
            [{"text": "✈️ Telegram 出口", "callback_data": "tgexit"}]])
            if _platform() == "ios" else
            (f"📱 <b>客户端接入</b>\nAndroid 私密 DNS：<code>{_dot_host()}</code>", [
            [{"text": "📡 手机链路测试", "callback_data": "linktest"}],
            [{"text": "🌐 DoT 自定义域名", "callback_data": "setdot"}],
            [{"text": "✈️ Telegram 出口", "callback_data": "tgexit"}]])),
        "lan": ("🏠 <b>内网面板</b> — 在手机浏览器中打开家中设备的管理页面", [
            [{"text": "🔗 打开面板", "callback_data": "lan_open"}],
            [{"text": "📋 面板列表", "callback_data": "lan_list"},
             {"text": "🩺 状态", "callback_data": "lan_status"}],
            [{"text": "➕ 添加面板", "callback_data": "lan_add"},
             {"text": "🗑 删除面板", "callback_data": "lan_del"}],
            [{"text": "🔁 重新生成", "callback_data": "lan_sync"},
             {"text": "🔐 证书", "callback_data": "lan_cert"}]]),
        "ops": ("🛠 <b>运维</b> — 选一项:", [
            [{"text": "🔄 重启服务", "callback_data": "restart"}, {"text": "📦 更新规则库", "callback_data": "updgeo"}],
            [{"text": "💾 备份", "callback_data": "backup"}, {"text": "♻️ 恢复", "callback_data": "restore"}],
            [{"text": "🌐 DNS 上游", "callback_data": "dnsup"}, {"text": "🚀 TFO", "callback_data": "tfo"}],
            [{"text": "📊 观测面板", "callback_data": "panel"}, {"text": "🧬 内核", "callback_data": "krn"}],
            [{"text": "📱 手机平台", "callback_data": "plat"}]]),
    }
    if os.path.exists(LAN_TABLE_FILE):                # 配过内网面板才显示(没配的人不该多一个看不懂的按钮)
        subs["ops"][1].append([{"text": "🏠 内网面板", "callback_data": "nav:lan"}])
    title, rows = subs[key]
    return title, {"inline_keyboard": rows + [[{"text": "⬅️ 返回主菜单", "callback_data": "menu"}]]}

def send(chat, text, kb=None):
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML",
         "reply_markup": kb or MENU, "disable_web_page_preview": True}
    if not post("sendMessage", p).get("ok"):
        p.pop("parse_mode", None)   # HTML 解析失败(文本含 < & 等, 如 sing-box 报错)→ 退回纯文本, 保证消息+键盘送达
        post("sendMessage", p)

def send_plain(chat, text):
    """纯文本回复, 不挂任何键盘 (操作结果/确认用, 避免每次刷出整排菜单)。"""
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if post("sendMessage", p).get("ok"):
        return
    p.pop("parse_mode", None)
    post("sendMessage", p)

def send_tracked(chat, text, kb=None):
    """发一条消息并返回它的 message_id(失败返回 None) —— 之后还要原地编辑它时用。"""
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = kb
    r = post("sendMessage", p)
    if not r.get("ok"):
        p.pop("parse_mode", None)
        r = post("sendMessage", p)
    return (r.get("result") or {}).get("message_id") if r.get("ok") else None

# 每条消息最后一次**成功**写入的页面。只写不读地记一份, 供"后台任务抢在导航之后落地"时把
# 用户真正要看的那一页补回来(见 _upd_emit)。有界: 超过上限丢最旧的, 不让它无限长。
_last_page: dict = {}
_last_page_lock = threading.Lock()
_LAST_PAGE_MAX = 256
# 用户**意图版本**: 每次回调进来 +1。只有主轮询线程(handle_cb 里)写的页面才算"用户想看的",
# 后台任务/补绘写的不算 —— 靠一个 thread-local 区分, 不用改 137 处调用方。
_intent: dict = {}                 # (chat, mid) -> (ver, text, kb)
_intent_ver: dict = {}             # (chat, mid) -> ver
_last_write: dict = {}             # (chat, mid) -> 最近一次**成功**写入的文本
_intent_tls = threading.local()


def _bump_intent(chat, mid):
    with _last_page_lock:
        v = _intent_ver.get((chat, mid), 0) + 1
        _intent_ver[(chat, mid)] = v
        while len(_intent_ver) > _LAST_PAGE_MAX:
            _intent_ver.pop(next(iter(_intent_ver)))
        return v


def _intent_now(chat, mid):
    with _last_page_lock:
        return _intent_ver.get((chat, mid), 0), _intent.get((chat, mid)), _last_write.get((chat, mid))


def _remember_page(chat, mid, text, kb):
    """记一次成功写入。**带上写它的那一刻的用户意图版本** —— 只有主轮询线程有版本号,
    后台写入没有, 于是"用户想看哪一页"不会被后台的迟到写入冒名顶替。"""
    if mid is None:
        return
    ver = getattr(_intent_tls, "ver", None)
    with _last_page_lock:
        _last_write[(chat, mid)] = text
        if ver is not None:
            _intent[(chat, mid)] = (ver, text, kb)
        while len(_last_write) > _LAST_PAGE_MAX:
            _last_write.pop(next(iter(_last_write)))
        while len(_intent) > _LAST_PAGE_MAX:
            _intent.pop(next(iter(_intent)))


def _edited(r):
    """改成了, 或者消息本来就是这个样子(内容没变时点「刷新」, Telegram 回 400 not modified)。
    后一种不是 HTML 写错: 再用纯文本发一次, 页面上就会露出 <b> 这样的标签。"""
    return bool(r.get("ok")) or "message is not modified" in str(r.get("description") or "")


def edit(chat, mid, text, kb=None):
    p = {"chat_id": chat, "message_id": mid, "text": text, "parse_mode": "HTML",
         "reply_markup": kb or MENU, "disable_web_page_preview": True}
    if _edited(post("editMessageText", p)):
        _remember_page(chat, mid, text, kb); return
    p.pop("parse_mode", None)        # 先退回纯文本重试编辑(原地保留键盘)
    if _edited(post("editMessageText", p)):
        _remember_page(chat, mid, text, kb); return
    send(chat, text, kb)             # 仍不行(如消息已删)再发新消息

def edit_only(chat, mid, text, kb=None, deadline=None):
    """只尝试原地编辑, **绝不退化成发新消息**。成功 True, 失败 False。

    给后台监听这类"事后回报"用: 用户可能早就把那条消息删了, 这时普通 edit() 的 fallback
    会凭空发一条新消息弹到聊天里 —— 用户刚清掉的东西又冒出来。编辑不成就安静结束,
    只在日志里留一行(不含正文)。"""
    p = {"chat_id": chat, "message_id": mid, "text": text, "parse_mode": "HTML",
         "reply_markup": kb or MENU, "disable_web_page_preview": True}
    # 兼容: 没有期限时**按原样两参调用** —— 既有调用方(以及它们的测试替身)一个字都不用改。
    def _post(pp):
        return post("editMessageText", pp) if deadline is None else post("editMessageText", pp, deadline)

    r = _post(p)
    if _edited(r):
        _remember_page(chat, mid, text, kb); return True
    if deadline is not None and time.monotonic() >= deadline:
        print("edit_only give up: deadline"); return False   # 期限到了就不再回退重试
    p.pop("parse_mode", None)        # HTML 解析失败(文本含 < & 等)→ 退回纯文本再试一次
    r = _post(p)
    if _edited(r):
        _remember_page(chat, mid, text, kb); return True
    print("edit_only skipped", (r or {}).get("error_code"), flush=True)
    return False

def delete_message(chat, mid):
    """尽力删除一条消息(用于抹掉含节点凭据的原始链接消息)。失败返回 False, 不抛、不回显内容。"""
    if not mid:
        return False
    try:
        return bool(post("deleteMessage", {"chat_id": chat, "message_id": mid}).get("ok"))
    except Exception:  # noqa: BLE001
        return False

def delete_credential_async(chat, mid):
    """独立线程删除含凭据的原消息 —— 不经 BUSY/后台执行器, 保证 BUSY 拒绝或提交失败时凭据仍被清除。
    删不掉才提示手动删除, 不回显任何链接内容。"""
    if not mid:
        return
    def go():
        if not delete_message(chat, mid):
            send_plain(chat, "未能自动删除含凭据的上一条消息,请手动删除")
    threading.Thread(target=go, daemon=True).start()

_CB_REUSE = 50                      # 空了多久以内的连接还敢用: 主轮询那条平时就要空放 50 秒
_cb_conn: list = []                 # 停转圈上一次用完留下的连接, 最多一条: (连接, 用完的时刻)
_cb_conn_lock = threading.Lock()


def answer_cb_async(cb_id):
    """后台停掉按钮转圈(独立连接, 不占用主 keep-alive、不阻塞主循环)。
    主循环改完内容(edit)就能立刻回到 getUpdates → 连续点菜单不再为'停转圈'多等一个来回。
    连接用完留给下一次: 新建一条要多跑两三个来回, 连着点时转圈会明显停得晚。"""
    def go():
        with _cb_conn_lock:
            old = _cb_conn.pop() if _cb_conn else None
        if old and time.monotonic() - old[1] > _CB_REUSE:      # 空太久的可能早断了, 不等它超时
            old[0].close(); old = None
        _tls.conn = old and old[0]                             # post() 用本线程的这一条
        post("answerCallbackQuery", {"callback_query_id": cb_id}, time.monotonic() + 20)
        conn, _tls.conn = getattr(_tls, "conn", None), None
        with _cb_conn_lock:
            if conn is not None and not _cb_conn:
                _cb_conn.append((conn, time.monotonic())); conn = None
        if conn is not None:                                   # 同时点了几下: 只留一条
            conn.close()
    threading.Thread(target=go, daemon=True).start()

# ── 机读事件(docs/events.md): 与 pdg.sh 的 _pdg_event 同一格式、同一个 SYSLOG_IDENTIFIER(pdg-event)。
# bot 这一侧只记"放行用户点了 / 发了什么动作", 动作的结果由它调起的 pdg 命令自己记(kernel.switch 等)。
_EV_NAME = re.compile(r"^[a-z][a-z0-9_.]*$")
_EV_KEY = re.compile(r"^[a-z][a-z0-9_]*$")
_EV_WORD = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_EV_CMD = re.compile(r"^/([a-z][a-z0-9_]{0,31})(?:@\S+)?(?:\s|$)")


def _ev_val(v):
    v = "".join(ch for ch in re.sub(r"\s", "_", str(v)) if ch.isprintable())
    return (v[:200] + "…" if len(v) > 200 else v) or "-"


def pdg_event(event, /, **fields):
    """往 journal 打一行 `event=<名> 键=值 …`。写不进去就算了 —— 打日志失败不改变任何操作。
    事件名只收位置参数: 字段里本来就有叫 name 的(bot.text 的命令名)。"""
    try:
        parts = ["event=" + (event if _EV_NAME.match(event) else "unknown")]
        parts += ["%s=%s" % (k, _ev_val(v)) for k, v in fields.items() if _EV_KEY.match(k)]
        syslog.openlog("pdg-event", 0, syslog.LOG_USER)
        syslog.syslog(syslog.LOG_INFO, " ".join(parts))
    except Exception:  # noqa: BLE001
        pass


def bot_update_event(u):
    """放行用户的每次操作记一行; 只记动作名, 不记内容, 也不记用户 id / chat id:
    · 按钮: 只取 callback_data 第一个 ':' 之前那段, 且须是小写词形 —— 后半段可能带域名、面板名、序号;
    · 文字: 只记是不是 /命令、是哪条命令 —— 输入框里敲的可能是 token、密码、订阅地址;
    · 文件: 不记文件名。
    主循环里它排在处理之前: 这里出任何异常都吞掉, 不能让记一行日志挡住这次操作本身。"""
    try:
        if "callback_query" in u:
            head = str((u["callback_query"] or {}).get("data") or "").split(":", 1)[0]
            pdg_event("bot.callback", action=head if _EV_WORD.match(head) else "other")
        elif "message" in u:
            m = u["message"] or {}
            if "text" in m:
                c = _EV_CMD.match(m.get("text") or "")
                if c:
                    pdg_event("bot.text", kind="command", name=c.group(1))
                else:
                    pdg_event("bot.text", kind="input")
            elif "document" in m:
                pdg_event("bot.document")
    except Exception:  # noqa: BLE001
        pass


def sh(cmd, input=None):          # noqa: A002 —— 与 subprocess.run 同名, 刻意保持一致
    """跑一条命令。`input` 走 stdin —— 批量域名条数由用户决定, argv 有长度上限, 超了会得到
    E2BIG 这种跟内容毫无关系的报错。"""
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180, input=input)

# ── clash_api (sing-box experimental) ──
def _clash_secret():
    """观测面板开启时 clash_api 设了 secret; 本机调用也要带 Bearer, 否则 401。从 sing-box 配置现读现用。"""
    try:
        return (load().get("experimental", {}).get("clash_api", {}) or {}).get("secret") or ""
    except Exception:  # noqa: BLE001
        return ""

def clash_get(path):
    req = urllib.request.Request(CLASH + path)
    sec = _clash_secret()
    if sec:
        req.add_header("Authorization", "Bearer " + sec)
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.load(r)

def clash_del(path):
    req = urllib.request.Request(CLASH + path, method="DELETE")
    sec = _clash_secret()
    if sec:
        req.add_header("Authorization", "Bearer " + sec)
    urllib.request.urlopen(req, timeout=12).close()

def clash_up():
    try:
        clash_get("/version"); return True
    except Exception:  # noqa: BLE001
        return False

# ── sing-box ──
def load():
    return json.load(open(SB))

def _svc_active(unit, need=3, delay=0.6, max_polls=15):
    """确认服务"稳定" active: 要求连续 need 次观测都是 active。
    systemd 默认 Type=simple, restart 返 0 只代表 exec 成功; 起来又崩(flapping)时单看一次会误判 ——
    崩溃/重启间隙的 failed/activating 会打断连击, 故要求连续保持才算稳。"""
    streak = 0
    for _ in range(max_polls):
        if sh(["systemctl", "is-active", unit]).stdout.strip() == "active":
            streak += 1
            if streak >= need:
                return True
        else:
            streak = 0
        time.sleep(delay)
    return False

def _core_backend():
    """当前活动内核: v1.6.0 起恒 mihomo(彻底移除 sing-box 运行时; 旧 backend 标记里的 singbox
    由 pdg 的 migrate_drop_singbox 在 update 时迁移)。"""
    return "mihomo"

def _core_svc():
    """活动内核的 systemd 服务名(恒 mihomo)。"""
    return "mihomo"

def _platform():
    """手机平台标记: ios / android(读不到默认 android —— 不启用 iOS 专属的 MITM 等)。"""
    try:
        p = open("/etc/privdns-gateway/platform", encoding="utf-8").read().strip()
        if p in ("ios", "android"):
            return p
    except OSError:
        pass
    return "android"

def _platform_guessed():
    """平台标记是推测出来的(platform.guessed 在), 没人确认过。"""
    return os.path.exists("/etc/privdns-gateway/platform.guessed")

def _platform_unconfirmed():
    """平台标记是**推测**出来的(老装 v1.4.x 升上来且没有确凿证据)时的补充说明。
    推测态下不能断言"本机为 Android" —— 没人确认过。v1.4.2 的 iPhone 用户升级后落到这里,
    看到一句干巴巴的"仅 iOS 可用(本机为 Android)"会以为描述文件功能没了, 而其实只差一条确认命令。"""
    if _platform() != "ios" and os.path.exists("/etc/privdns-gateway/platform.guessed"):
        return ("\n⚠️ 当前平台 Android 由升级程序推测，尚未确认。"
                "\n如果使用的是 iPhone，请在「🛠 运维 → 📱 手机平台」中确认为 iOS，"
                "或在服务器上运行 sudo pdg platform ios。")
    return ""

def _ios_only(chat, mid=None):
    """iOS 专属功能的**后端硬门控**(不只隐藏按钮 —— 旧 TG 消息里的按钮/命令被点也会被拒)。
    iOS → True; 否则清 state + 回一条拒绝消息, 返回 False。callback 传 mid, 文本/命令不传。"""
    if _platform() == "ios":
        return True
    state.pop(chat, None)
    msg = "此功能仅 iOS 平台可用(本机为 Android)。" + _platform_unconfirmed()
    if mid is not None:
        edit(chat, mid, msg, MENU)
    else:
        send_plain(chat, msg)
    return False

def _panel_render_args(model):
    """把 model 的 experimental.clash_api(面板状态)透传给渲染器。实现在 mihomorender。"""
    return mihomorender.panel_args(model)

def _write_mihomo(cfg):
    os.makedirs(MIHOMO_DIR, exist_ok=True)
    t = MIHOMO_CFG + ".tmp"
    with open(t, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)   # mihomo 只吃 YAML; JSON 是 YAML 子集, 直接可解析
    os.chmod(t, 0o600)                                     # 含出口密码/uuid + 面板 secret, 收紧 600
    os.replace(t, MIHOMO_CFG)

def _mihomo_rulesets(meta=None):
    """从 RS_META 构造 mihomo rule-providers 入参。

    读盘留在 bot 侧(读的是 **bot 自己的 RS_META**, 测试 monkeypatch 的正是它); 分类与
    .mrs behavior 判定走 mihomorender 的共享实现, 免得 bot / 恢复 / 救援三条路各有一份。"""
    try:
        meta = _rs_meta() if meta is None else meta
    except Exception:  # noqa: BLE001
        return {}
    return mihomorender.rulesets_arg(meta)

def _render_mihomo_bytes(model, rs_meta=None, unlock=None):
    """从给定 model 渲染出 mihomo 配置的**字节**(不落盘)。返回 (bytes, meta)。

    事务在候选阶段用它: 内核配置是 model 的派生物, 必须和 model 在同一笔事务里一起校验、
    一起落盘 —— 否则"model 写进去了、渲染失败"就会留下两份不一致的配置。

    渲染本体在 mihomorender(与恢复/救援共用); 这里只负责把 bot 当前的环境读好传进去。"""
    return mihomorender.render_bytes(
        model, rulesets=_mihomo_rulesets(rs_meta),
        tls_ports=[443] if _platform() == "ios" else None,
        lan_domains=mihomorender.read_lan_domains(LAN_TABLE_FILE),
        unlock_domains=_read_unlock_domains() if unlock is None else unlock)


def _render_mihomo_file():
    """从当前 model(SB)渲染出 mihomo 配置并落盘。返回渲染 meta(dropped/unknown)。
    仍供 pdg.sh 的平台切换等 CLI 路径调用(那些路径由 CLI 侧事务覆盖)。"""
    import sb2mihomo
    model = load()
    # iOS: 嗅探端口不含 GMS 5228-5230(iOS 走 APNs); Android 用默认(含 GMS)。两平台 canonical/内核均无 GMS 残留。
    tls_ports = [443] if _platform() == "ios" else None
    cfg, meta = sb2mihomo.singbox_to_mihomo(
        model, redir_port=MIHOMO_REDIR, rulesets=_mihomo_rulesets(), tls_ports=tls_ports,
        # 这条路**直接调 sb2mihomo**, 不经 _render_mihomo_bytes —— 于是每加一个渲染入参
        # 都要在两处各写一遍。漏了一处的后果不是报错: 这条路渲染出来的配置会静默少掉那块
        # 能力(本轮就是面板路由全丢, 而事务那条路好好的)。
        # tests/test-render-shared.py 有一条守卫盯着两条路的产出必须逐字节相同。
        lan_domains=mihomorender.read_lan_domains(LAN_TABLE_FILE),
        unlock_domains=_read_unlock_domains(),
        **_panel_render_args(model))
    _write_mihomo(cfg)
    return meta

def _fmt_dropped(dropped):
    """把渲染器丢弃的规则说人话。实现在 mihomorender。"""
    return mihomorender.fmt_dropped(dropped)


def busy_msg():
    """区分"别人正在改"与"锁不可用" —— 后者是环境故障, 让用户知道该去看 /run。"""
    return NOLOCK_MSG if _cfg_lock_error() else BUSY_MSG

def _pdgtx():
    import pdgtx
    return pdgtx


def _model_bytes(c):
    return json.dumps(c, ensure_ascii=False, indent=2).encode("utf-8")


def _mihomo_derive(staged):
    """由**候选** model(+候选 rs_meta)派生 mihomo 配置。dropped / 无法转换的出口一律判失败。

    tx_apply 与恢复备份共用这一份 —— 判据只有一处, 免得两条路一个拦一个不拦。
    判废逻辑本体在 mihomorender.check_meta, 与配置恢复/救援侧同源。"""
    model = json.loads(staged["model"].decode("utf-8"))
    # 规则集元数据如果也在本次候选里, 渲染必须按**候选**来 —— 读现网旧文件会让新增的规则集
    # "翻译不了"被丢掉, 或者已删的又冒出来。
    staged_meta = staged.get("rs_meta")
    data, meta = _render_mihomo_bytes(
        model, rs_meta=json.loads(staged_meta.decode("utf-8")) if staged_meta else None,
        unlock=mihomorender.staged_unlock_domains(staged))   # 开 / 关 WDA 时按新清单渲染
    try:
        mihomorender.check_meta(meta)
    except mihomorender.RenderRefused as e:
        # 边界映射(bot 侧): 用 TxRefused 而不是让 RenderRefused 直接冒上去 —— 事务对普通异常
        # 只报类型名, 而这两条恰恰必须**点名**是哪个出口/哪条规则被丢了, 否则用户不知道该改
        # 什么。detail() 自己做完统一脱敏, 这里不需要(也无法)再传脱敏函数进去。
        raise _pdgtx().TxRefused(e.detail()) from None
    return data


def tx_apply(op, model_mod=None, files=None, services=(), tfo_intent=None, mode="normal",
             warnings=()):
    """Bot 侧所有生产写入的**唯一**入口: 一笔事务把 model、mosdns 规则、profile 等一起落盘。

    以前是"model 走 apply_sb(锁内), mosdns 文件在锁外再补一刀" —— 于是内核里有规则、DNS 侧
    没劫持这种半套状态没人拦得住。现在它们要么一起成功, 要么一起回到操作前。

    model_mod:  改 model 的回调(与旧 apply_sb 语义一致)
    files:      {逻辑目标名: bytes|None} 需要与 model 一起原子落盘的其它目标
    services:   额外要重启的服务(model 变更会自动带上 mihomo)
    tfo_intent: 指定本次 TFO 意图(set_tfo 用); None = 沿用 profile.env 里的当前意图
    返回 (ok, msg)
    """
    tx = _pdgtx()
    svc = set(services or ())
    try:
        t = tx.Tx(source="bot", op=op, mode=mode)
    except Exception as e:  # noqa: BLE001
        return False, "无法开始配置事务(%s)" % type(e).__name__
    for w in warnings or ():
        t.warn(w)
    try:
        if model_mod is not None:
            # 先记下"候选依据的是哪一份 model": 之后 stage 用它当前置条件。
            # 否则 load() 与 stage() 之间别人提交的修改会被当成前置条件, 最后被我们覆盖(丢更新)。
            t.read_for_update("model")
            c = load()
            intent = _tfo_intent(c) if tfo_intent is None else tfo_intent
            model_mod(c)
            _tfo_apply(c, intent)                 # 加/改出口不冲掉 TFO 状态(语义与旧实现一致)
            # 自动生成的 WDA 批量规则必须排在用户点名域名规则之后 —— 顺序就是优先级, 排在
            # 前面就等于把用户那条规则静默作废。放在这里(而不是只放在 set_wda_mode 里)是为了
            # 让现网已经是坏顺序的老机器在下一次写入时自愈, 不必让用户先知道要重开一次 WDA。
            _wda_rule_reorder(c)
            t.stage("model", _model_bytes(c))
            svc.add("mihomo")

            t.derive("mihomo_cfg", _mihomo_derive)
        for name, data in (files or {}).items():
            t.stage(name, data)
            s2 = tx.target_service(name)
            if s2:
                svc.add(s2)
        for u in sorted(svc):
            t.service("restart:" + u)
        if "sysctl_tfo" in (files or {}):
            t.service("sysctl:apply")
        res = t.commit()
    except _PanelOwnershipError:
        return False, "检测到自定义 clash_api 配置, 为避免覆盖已保持原样"
    except tx.TxBusy:
        # 直接用 BUSY_MSG, **不要**走 busy_msg(): 后者看的是本线程上一次 _cfg_guard() 的结果,
        # 而这里的失败来自 pdgtx 自己的锁。线程池会复用线程 —— 同一个工作线程先前若碰上过
        # "锁文件不可用"(比如另一笔配置事务), 那份状态还在, TxBusy 就会被错报成 NOLOCK。
        # pdgtx._Lock 已经把两件事分开了: 打不开锁文件 → TxRefused, 锁被占 → TxBusy。
        return False, BUSY_MSG
    except tx.TxRefused as e:
        return False, tx.redact(str(e))
    except tx.TxError as e:
        return False, "配置事务内部错误: %s" % tx.redact(str(e))
    except Exception as e:  # noqa: BLE001
        return False, "配置事务异常(%s)" % type(e).__name__
    finally:
        # 候选阶段 return / 抛异常时把这笔事务收尾成 ABORTED 并删掉候选材料 ——
        # 否则会留下 PREPARING 目录, 里面的候选 model 还带着出口凭据。已进入
        # APPLYING/OBSERVING 的不受影响(那是现网被动过的证据, 必须留给 recover)。
        t.abort_unstarted()
    if res["state"] == tx.COMMITTED:
        note = ("\n⚠️ " + "; ".join(res["warnings"])) if res["warnings"] else ""
        return True, "事务 %s 已提交%s" % (res["txid"], note)
    if res["state"] == tx.ROLLBACK_FAILED:
        return False, ("%s\n⚠️ 回滚未完成, 未恢复项: %s\n事务材料保留在 %s"
                       % (res["error"], "、".join(res["rollback_failed_items"]) or "(未知)",
                          res["dir"]))
    return False, "%s(已回滚到操作前, 事务 %s)" % (res["error"], res["txid"])


def apply_sb(modify):
    """兼容入口: 只改 model 的操作(加删出口/组/默认出口/改名/排序…)。"""
    ok, msg = tx_apply("apply_sb", model_mod=modify)
    return ok, ("" if ok else msg)

# 可作出口的代理协议(决定哪些出站算"出口": 可选默认/故障组成员/测出口/删除)。sing-box 支持的都列上。
PROXY_TYPES = ("shadowsocks", "vmess", "trojan", "vless", "hysteria", "hysteria2",
               "tuic", "anytls", "shadowtls", "socks", "http")

def proxy_outbounds(c):
    return [o for o in c["outbounds"] if o.get("type") in PROXY_TYPES]

def exit_tags(c):
    """可作分流目标/默认出口的全部出口 (含 direct 与 urltest 故障组)。实现在 mihomorender ——
    救援侧的紧急默认出口要按**同一套**判据列候选, 两边各写一份迟早漂移。"""
    return mihomorender.exit_tags(c)

def concrete_tags(c):
    """具体出口 (可作故障组成员; 排除 urltest 组自身, 防嵌套环)。"""
    return [o["tag"] for o in c["outbounds"] if o.get("type") in PROXY_TYPES + ("direct",)]

def deletable_tags(c):
    """可删除的出口/组 (代理出口 + urltest 组; 不含 jp direct)。"""
    return [o["tag"] for o in c["outbounds"] if o.get("type") in PROXY_TYPES + ("urltest",)]

def _tag(name, host, port):
    return re.sub(r"[^A-Za-z0-9_.-]", "-", (name or f"{host}:{port}"))[:40] or "exit"

# ── 链接解析 (ss/vmess/trojan/vless) ──
def parse_link(link):
    link = link.strip()
    if link.startswith("ss://"):
        return _parse_ss(link)
    if link.startswith("vmess://"):
        return _parse_vmess(link)
    if link.startswith("trojan://"):
        return _parse_trojan(link)
    if link.startswith("vless://"):
        return _parse_vless(link)                     # 含 reality/flow
    if link.startswith(("hysteria2://", "hy2://")):
        return _parse_hysteria2(link)
    if link.startswith("tuic://"):
        return _parse_tuic(link)
    if link.startswith("anytls://"):
        return _parse_anytls(link)
    if link.startswith(("socks://", "socks5://")):
        return _parse_socks(link)
    if link.startswith(("http://", "https://")):
        return _parse_http(link)
    if re.search(r"=\s*ss\s*,", link, re.I):          # Surge 代理行: 名字 = ss, 服务器, 端口, encrypt-method=…, password=…
        return _parse_surge(link)
    raise ValueError("支持: ss:// / vmess:// / trojan:// / vless://(含 reality)/ hysteria2:// / tuic:// / "
                     "anytls:// / socks5:// / http:// 链接, 或 Surge 的 ss 行(名字 = ss, …)")

def _b64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "ignore")

def _parse_ss(link):
    body = link[5:]; tag = ""
    if "#" in body:
        body, tag = body.split("#", 1); tag = urllib.parse.unquote(tag).strip()
    body = body.split("?", 1)[0]
    if "@" in body:
        ui, hp = body.rsplit("@", 1)
        try:
            method, pw = _b64(ui).split(":", 1)
        except Exception:
            method, pw = urllib.parse.unquote(ui).split(":", 1)
        host, port = hp.rsplit(":", 1)
    else:
        head, hp = _b64(body).rsplit("@", 1); method, pw = head.split(":", 1); host, port = hp.rsplit(":", 1)
    return {"type": "shadowsocks", "tag": _tag(tag, host.strip("[]"), port), "server": host.strip("[]"),
            "server_port": int(port.split("/")[0]), "method": method, "password": pw}

def _parse_surge(line):
    """Surge 代理行(目前支持 ss): 名字 = ss, 服务器, 端口, encrypt-method=…, password="…", tfo=true, udp-relay=true"""
    name, _, rest = line.partition("=")
    parts = [p.strip() for p in rest.split(",")]
    if not parts or parts[0].lower() != "ss":
        raise ValueError("Surge 行暂只支持 ss(其它类型请用 ss:// / vmess:// / trojan:// / vless:// 链接)")
    if len(parts) < 3:
        raise ValueError("Surge ss 行格式: 名字 = ss, 服务器, 端口, encrypt-method=…, password=…")
    server = parts[1].strip("[]"); port = int(parts[2].split("/")[0])
    kv = {}
    for p in parts[3:]:                               # key=value(password 里的 base64 可能含 = / +, 故只切第一个 =)
        if "=" in p:
            k, v = p.split("=", 1); kv[k.strip().lower()] = v.strip().strip('"').strip("'")
    method = kv.get("encrypt-method") or kv.get("method")
    pw = kv.get("password")
    if not method or not pw:
        raise ValueError("Surge ss 行缺 encrypt-method 或 password")
    out = {"type": "shadowsocks", "tag": _tag(name.strip(), server, str(port)),
           "server": server, "server_port": port, "method": method, "password": pw}
    if kv.get("tfo", "").lower() in ("true", "1"):    # udp-relay: sing-box ss 出站默认就支持 UDP, 无需额外字段
        out["tcp_fast_open"] = True
    return out

def _tls_block(server_name, insecure=False):
    b = {"enabled": True}
    if server_name:
        b["server_name"] = server_name
    if insecure:
        b["insecure"] = True
    return b

def _transport(net, host, path, service=None):
    if net in ("ws", "websocket"):
        t = {"type": "ws", "path": path or "/"}
        if host:
            t["headers"] = {"Host": host}
        return t
    if net == "grpc":                                 # 分享链接 grpc 服务名多在 serviceName=/service_name=, 不在 path
        return {"type": "grpc", "service_name": service or (path or "").lstrip("/")}
    return None

def _parse_vmess(link):
    j = json.loads(_b64(link[8:]))
    host, port = j["add"], int(j["port"])
    ob = {"type": "vmess", "tag": _tag(j.get("ps"), host, port), "server": host, "server_port": port,
          "uuid": j["id"], "alter_id": int(j.get("aid", 0) or 0), "security": j.get("scy") or "auto"}
    if str(j.get("tls", "")).lower() in ("tls", "true", "1"):
        ob["tls"] = _tls_block(j.get("sni") or j.get("host") or host)
    tr = _transport(j.get("net", "tcp"), j.get("host"), j.get("path"))
    if tr:
        ob["transport"] = tr
    return ob

def _qs(u):
    return {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}

def _parse_trojan(link):
    u = urllib.parse.urlparse(link); q = _qs(u)
    ob = {"type": "trojan", "tag": _tag(urllib.parse.unquote(u.fragment), u.hostname, u.port),
          "server": u.hostname, "server_port": u.port or 443, "password": urllib.parse.unquote(u.username or "")}
    ob["tls"] = _tls_block(q.get("sni") or q.get("peer") or u.hostname, q.get("allowInsecure") in ("1", "true"))
    tr = _transport(q.get("type", "tcp"), q.get("host"), q.get("path"),
                    q.get("serviceName") or q.get("service_name"))
    if tr:
        ob["transport"] = tr
    return ob

def _parse_vless(link):
    u = urllib.parse.urlparse(link); q = _qs(u)
    ob = {"type": "vless", "tag": _tag(urllib.parse.unquote(u.fragment), u.hostname, u.port),
          "server": u.hostname, "server_port": u.port or 443, "uuid": u.username, "flow": q.get("flow", "")}
    if not ob["flow"]:
        ob.pop("flow")
    sec = q.get("security")
    if sec in ("tls", "reality", "xtls"):
        ob["tls"] = _tls_block(q.get("sni") or u.hostname, q.get("allowInsecure") in ("1", "true"))
        if sec == "reality":                          # Reality: 公钥 pbk + short_id sid(+ 指纹 fp)
            ob["tls"]["reality"] = {"enabled": True, "public_key": q.get("pbk", ""), "short_id": q.get("sid", "")}
        if q.get("fp"):
            ob["tls"]["utls"] = {"enabled": True, "fingerprint": q["fp"]}
    tr = _transport(q.get("type", "tcp"), q.get("host"), q.get("path"),
                    q.get("serviceName") or q.get("service_name"))
    if tr:
        ob["transport"] = tr
    return ob

def _userinfo(u):
    """URI 用户信息整体取出(hysteria2/anytls 的 password 是单串, 但容错 user:pass 形式)。"""
    s = u.username or ""
    if u.password is not None:
        s += ":" + u.password
    return urllib.parse.unquote(s)

def _insec(q):
    return any(q.get(k) in ("1", "true") for k in ("insecure", "allowInsecure", "allow_insecure"))

def _parse_hysteria2(link):
    u = urllib.parse.urlparse(link); q = _qs(u)
    ob = {"type": "hysteria2", "tag": _tag(urllib.parse.unquote(u.fragment), u.hostname, u.port),
          "server": u.hostname, "server_port": u.port or 443, "password": _userinfo(u),
          "tls": _tls_block(q.get("sni") or q.get("peer") or u.hostname, _insec(q))}
    if q.get("obfs"):                                 # 通常是 salamander
        ob["obfs"] = {"type": q["obfs"], "password": q.get("obfs-password", "")}
    return ob

def _parse_tuic(link):
    u = urllib.parse.urlparse(link); q = _qs(u)
    ob = {"type": "tuic", "tag": _tag(urllib.parse.unquote(u.fragment), u.hostname, u.port),
          "server": u.hostname, "server_port": u.port or 443,
          "uuid": urllib.parse.unquote(u.username or ""), "password": urllib.parse.unquote(u.password or ""),
          "tls": _tls_block(q.get("sni") or u.hostname, _insec(q))}
    if q.get("alpn"):
        ob["tls"]["alpn"] = q["alpn"].split(",")
    if q.get("congestion_control"):
        ob["congestion_control"] = q["congestion_control"]
    if q.get("udp_relay_mode"):
        ob["udp_relay_mode"] = q["udp_relay_mode"]
    return ob

def _parse_anytls(link):
    u = urllib.parse.urlparse(link); q = _qs(u)
    return {"type": "anytls", "tag": _tag(urllib.parse.unquote(u.fragment), u.hostname, u.port),
            "server": u.hostname, "server_port": u.port or 443, "password": _userinfo(u),
            "tls": _tls_block(q.get("sni") or u.hostname, _insec(q))}

def _parse_socks(link):
    u = urllib.parse.urlparse(link)
    ob = {"type": "socks", "tag": _tag(urllib.parse.unquote(u.fragment), u.hostname, u.port),
          "server": u.hostname, "server_port": u.port or 1080, "version": "5"}
    user = urllib.parse.unquote(u.username) if u.username else None
    pw = urllib.parse.unquote(u.password) if u.password else None
    if user and pw is None and ":" not in user:       # socks5://base64(user:pass)@host:port 也常见
        try:
            d = _b64(user)
            if ":" in d:
                user, pw = d.split(":", 1)
        except Exception:  # noqa: BLE001
            pass
    if user:
        ob["username"] = user
    if pw:
        ob["password"] = pw
    return ob

def _parse_http(link):
    u = urllib.parse.urlparse(link)
    ob = {"type": "http", "tag": _tag(urllib.parse.unquote(u.fragment), u.hostname, u.port),
          "server": u.hostname, "server_port": u.port or (443 if u.scheme == "https" else 80)}
    if u.username:
        ob["username"] = urllib.parse.unquote(u.username)
    if u.password:
        ob["password"] = urllib.parse.unquote(u.password)
    if u.scheme == "https":
        ob["tls"] = _tls_block(u.hostname)
    return ob

# ── 故障切换组 (urltest) ──
def add_group(name, members):
    c = load(); cands = concrete_tags(c)
    members = [m for m in members if m]
    name = _tag(name, "", "")
    if name in cands:
        return False, f"组名 {name} 和现有出口冲突，请更换名称"
    bad = [m for m in members if m not in cands]
    if bad:
        return False, f"未知成员: {', '.join(bad)}\n只能用具体出口: {', '.join(cands)}"
    if len(members) < 2:
        return False, "故障切换组至少要 2 个出口"
    def mod(cc):
        for o in cc["outbounds"]:           # 已存在则原地改成员(保留在列表中的位置)
            if o.get("tag") == name and o.get("type") == "urltest":
                o["outbounds"] = members
                o.setdefault("url", DELAY_URL); o.setdefault("interval", "3m"); o.setdefault("tolerance", 50)
                return
        cc["outbounds"].append({"type": "urltest", "tag": name, "outbounds": members,
                                "url": DELAY_URL, "interval": "3m", "tolerance": 50})
    ok, msg = apply_sb(mod)
    return ok, (f"✅ 故障切换组 <b>{name}</b> = {' › '.join(members)}\n"
                "按探测延迟选择出口，并在出口不可用时切换。可在「🎯 默认出口」或分流规则里选择它。" if ok else msg)

# ── 直连表 / 劫持表 (mosdns 的 domain_set 文件, 一行一条) ──
def _list_entry(line):
    """一行 → 名单里的一条; 注释与空行 → None。「domain:」是默认写法, 去掉; 手写的 full: / keyword: / regexp: 原样。"""
    s = line.split("#", 1)[0].strip()
    return (s[len("domain:"):] if s.startswith("domain:") else s) or None

def _read_list(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [e for e in map(_list_entry, f) if e]

def _list_text(path, head, want):
    """名单改成 want 之后的完整内容(不落盘)。**只加减要动的那几行**, 别的原样留着: 以前是整份重写, 手写的
    full:a.example 会变成 domain:full:a.example, 从此匹配不上, 也没有任何提示; 注释也会丢。"""
    want, lines = set(want), []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    keep = [l for l in lines if _list_entry(l) is None or _list_entry(l) in want] or [head]
    return "".join(l + "\n" for l in keep + ["domain:" + d for d in sorted(want - {_list_entry(l) for l in keep})]).encode("utf-8")

def _read_direct():
    return _read_list(MOSDNS_DIRECT)

def _direct_text(domains):
    """直连表内容(不落盘)。落盘与 mosdns 重启由事务统一做 —— 以前这里自己写自己重启,
    连 mosdns 有没有起来都不查。"""
    return _list_text(MOSDNS_DIRECT, "# pdg-bot 自定义直连", domains)

def _read_hijack():
    """指到出口的域名劫持表。mosdns 的 hijack_set 只装 geosite 策展分类, 不含任意个人域名 ——
    不把这些域名劫持到网关, 手机会拿到真实 IP 直连, 内核里的出口规则永远不会被命中。"""
    return _read_list(MOSDNS_HIJACK)

def _hijack_text(domains):
    """出口域名劫持表内容(不落盘)。domain_set 只在 mosdns 启动时加载, 故事务里必带 restart。"""
    return _list_text(MOSDNS_HIJACK, "# pdg-bot 显式出口域名劫持表(指到出口的域名必须由 mosdns 劫持才会进代理)", domains)

# ── mosdns DNS 上游 (remote=国际 / local=国内; 用于接 DNS 解锁等自定义解析器) ──
def _upstreams(which):
    tag = which + "_upstream"
    try:
        lines = open(MOSDNS_CONF).read().splitlines()
    except Exception:  # noqa: BLE001
        return []
    for i, ln in enumerate(lines):
        if ln.strip() == f"- tag: {tag}":
            for j in range(i, min(i + 6, len(lines))):
                if "upstreams" in lines[j]:
                    return re.findall(r'addr:\s*"?([^",}\s]+)"?', lines[j])
    return []

def set_mosdns_upstream(which, addrs):
    if which not in ("remote", "local"):
        return False, "第一个词只能是 remote(国际) 或 local(国内)"
    addrs = [a.strip() for a in addrs if a.strip()]
    if not addrs:
        return False, "请至少填写一个 DNS 地址 (udp://1.2.3.4:53 / tcp://.. / https://x/dns-query / tls://..)"
    tag = which + "_upstream"
    # 走统一事务: 候选先过 mosdns 强校验(netns/高端口真起一次), 通过才原子落盘 + 重启观察。
    # 旧实现是"直接覆盖现网 → 重启 → 看 is-active", 坏配置要等 mosdns 起不来才发现。
    tx = _pdgtx()
    try:
        t = tx.Tx(source="bot", op="mosdns_upstream")
    except Exception as e:  # noqa: BLE001
        return False, "无法开始配置事务(%s)" % type(e).__name__
    cur, _sha = t.read_for_update("mosdns_conf")     # 候选基于这一份算, 前置条件也是它
    if cur is None:
        t.abort_unstarted("读 mosdns 配置失败: 文件不存在")
        return False, "读 mosdns 配置失败: 文件不存在"
    try:
        lines = cur.decode("utf-8").splitlines()
    except Exception as e:  # noqa: BLE001
        t.abort_unstarted("mosdns 配置不是 UTF-8")
        return False, f"读 mosdns 配置失败: {e}"
    items = ", ".join('{addr: "%s"}' % a for a in addrs)
    done = False
    for i, ln in enumerate(lines):
        if ln.strip() == f"- tag: {tag}":
            for j in range(i, min(i + 6, len(lines))):
                if "upstreams" in lines[j]:
                    indent = lines[j][:len(lines[j]) - len(lines[j].lstrip())]
                    # 单上游=1(否则 mosdns 会对同一台并发查两次); 多上游=2 才有真故障转移(默认 1 不转移)
                    conc = 1 if len(addrs) == 1 else 2
                    lines[j] = indent + "args: { concurrent: %d, upstreams: [ %s ] }" % (conc, items)
                    done = True
                    break
        if done:
            break
    if not done:
        t.abort_unstarted("mosdns 配置里没有 %s 块" % tag)
        return False, f"未在 mosdns 配置中找到 {tag} 块"
    t.stage("mosdns_conf", ("\n".join(lines) + "\n").encode("utf-8"))
    t.service("restart:mosdns")
    try:
        res = t.commit()
    except tx.TxBusy:
        return False, BUSY_MSG          # 同上: 锁被占是 pdgtx 报的, 与 _cfg_guard 的历史无关
    except tx.TxRefused as e:
        return False, tx.redact(str(e))
    except Exception as e:  # noqa: BLE001
        return False, "配置事务异常(%s)" % type(e).__name__
    finally:
        # 候选阶段 return / 抛异常时把这笔事务收尾成 ABORTED 并删掉候选材料 ——
        # 否则会留下 PREPARING 目录, 里面的候选 model 还带着出口凭据。已进入
        # APPLYING/OBSERVING 的不受影响(那是现网被动过的证据, 必须留给 recover)。
        t.abort_unstarted()
    if res["state"] == tx.COMMITTED:
        return True, f"✅ {which} 上游已设为: {', '.join(addrs)}"
    if res["state"] == tx.ROLLBACK_FAILED:
        return False, ("%s\n⚠️ 回滚未完成: %s\n事务材料: %s"
                       % (res["error"], "、".join(res["rollback_failed_items"]) or "(未知)",
                          res["dir"]))
    return False, "%s(已回滚到操作前, 事务 %s)" % (res["error"], res["txid"])

# ── 流媒体/服务解锁: 在「落地出口」与「WDA 解锁」之间整体切换 ──
# WDA 模式: 这些域名 → jp 直出 + 经 mosdns 用解锁 DNS(22.22.22.22)解析到中继(从本机授权 IP 出)。
# 落地模式: 不加规则, 这些域名回落到各自现有分流出口(hk/tw 等)。
# mosdns 侧的 unlock 支(unlock_upstream + geosite_unlock)是常驻的(install/迁移装好), 平时休眠;
# 本函数只在 WDA 模式把域名清单写进 mosdns 的 unlock.txt 与 model 内联域名规则。
MOSDNS_RULES = "/etc/mosdns/rules"
UNLOCK_DNS = "22.22.22.22"   # 解锁服务(WDA)的 DNS; 与 mosdns unlock_upstream 一致。换厂商需同步两处。
WDA_DOMAINS = [
    # 流媒体
    "netflix.com", "netflix.net", "nflxvideo.net", "nflximg.net", "nflxext.com", "nflxso.net",
    "disneyplus.com", "disney-plus.net", "dssott.com", "bamgrid.com", "disneyplus.disney.co.jp",
    "primevideo.com", "aiv-cdn.net", "aiv-delivery.net", "amazonvideo.com", "pv-cdn.net",
    "tv.apple.com", "uts-api.itunes.apple.com", "play-edge.itunes.apple.com", "np-edge.itunes.apple.com",
    "youtube.com", "googlevideo.com", "ytimg.com", "youtu.be", "youtubei.googleapis.com", "yt3.ggpht.com",
    "dazn.com", "dazn-api.com", "indazn.com", "daznplayer.com",
    "unext.jp", "nxtv.jp", "iq.com", "iqiyi.com", "qy.net",
    "tvbanywhere.com", "mytvsuper.com", "dmm.com", "dmm.co.jp", "dmmapis.com",
    # AI
    "openai.com", "chatgpt.com", "oaistatic.com", "oaiusercontent.com",
    "anthropic.com", "claude.ai", "gemini.google.com", "generativelanguage.googleapis.com",
    "aistudio.google.com", "meta.ai",
    # 其它(WDA JP 平台支持)
    "steampowered.com", "steamcommunity.com", "steamstatic.com", "play.google.com", "android.com",
]

def _read_unlock_domains():
    """现网 unlock.txt 是上一版 WDA 内联规则的精确清单, 用于跨版本替换旧规则; 渲染内核配置时也据它
    点名哪些域名只问本机 DNS。"""
    return mihomorender.read_unlock_domains(os.path.join(MOSDNS_RULES, "unlock.txt"))


def _is_wda_rule(rule, previous_domains=None):
    """识别当前/上一版内联 WDA 规则及老装遗留的 rule_set=unlock 规则。"""
    if rule.get("outbound") != "jp":
        return False
    if rule.get("rule_set") == "unlock":
        return True
    domains = rule.get("domain_suffix")
    if not isinstance(domains, list):
        return False
    candidates = [WDA_DOMAINS]
    if previous_domains:
        candidates.append(previous_domains)
    return any(len(domains) == len(expected) and set(domains) == set(expected)
               for expected in candidates)


def _wda_rule_pred():
    """返回一个"这条规则是 WDA 规则吗"的判据(unlock.txt 只读一次)。

    为什么单域名增删也要认它: WDA 规则改成内联 domain_suffix 之后, 它在 model 里就是一条
    普通的 `outbound=jp` 规则 —— add_rule 找"第一条 outbound 相同且没有 rule_set 的规则"
    就会正好找到它, 把用户的域名 append 进去; del_rule / 删规则键盘同理会把 WDA 域名当成
    用户自己加的规则去删。任何一次这样的改动都会让 WDA 规则不再等于 WDA_DOMAINS, 于是
    _is_wda_rule 认不出它: 面板显示"落地出口", 关 WDA 只清空 unlock.txt 而 55 个域名继续
    指向 jp —— 正是内联化本要消灭的半套状态。
    (旧实现里 WDA 规则带 rule_set=unlock, 被 add_rule 的 `"rule_set" not in r` 天然挡住,
     所以这几处以前不需要判。)"""
    previous_domains = _read_unlock_domains()
    return lambda r: _is_wda_rule(r, previous_domains)


def _wda_on(c=None):
    c = c or load()
    previous_domains = _read_unlock_domains()
    return any(_is_wda_rule(r, previous_domains)
               for r in c.get("route", {}).get("rules", []))


# 「按应用选出口」: 每个应用就是一份固定地址的普通规则集, 下载 / 刷新 / 劫持表 / 备份 / 删除
# 全走规则集那一套, 不另存状态 —— 名字由地址算出来, 认名字就知道是哪个应用。
# (键, 显示名, 代表域名)。键同时是清单文件名; 代表域名用来查"现在实际走哪个出口"。
# Telegram 不在这里: 它有自己的 SOCKS5 出口, App 直接连 IP。
APP_LIST_URL = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/meta/geo/geosite/classical/%s.list"
APPS = (("youtube", "YouTube", "www.youtube.com"), ("netflix", "Netflix", "www.netflix.com"),
        ("disney", "Disney+ / Hulu", "www.disneyplus.com"), ("spotify", "Spotify", "open.spotify.com"),
        ("tiktok", "TikTok", "www.tiktok.com"), ("openai", "ChatGPT", "chatgpt.com"),
        ("anthropic", "Claude", "claude.ai"), ("google-gemini", "Gemini", "gemini.google.com"),
        ("twitter", "X", "x.com"), ("instagram", "Instagram", "www.instagram.com"),
        ("facebook", "Facebook", "www.facebook.com"), ("discord", "Discord", "discord.com"))


def _ruleset_name(url):
    return "rs_" + hashlib.sha1(url.encode()).hexdigest()[:8]


_APP_RS = {_ruleset_name(APP_LIST_URL % a[0]): a[0] for a in APPS}


def _is_app_rule(r):
    """「按应用选出口」那几条规则。rule_set 也可能是列表(手改 / 恢复来的), 那种不算。"""
    rs = r.get("rule_set")
    return bool(r.get("outbound")) and isinstance(rs, str) and rs in _APP_RS


# ── 分流优先级: 点名规则 > 按应用 > 自动批量(WDA) > 规则集 / 默认出口 ──────────────────
# 内核自上而下第一条命中即止, 所以 route.rules 的**顺序就是优先级**。WDA 那 55 个域名是
# 自动生成的批量意图, 而用户在 bot 里一个个点名指到出口的规则是具体意图 —— 具体的必须排在
# 批量的前面, 否则用户那条规则永远轮不到, 而配置里两条都在、面板与「测域名」也都说得通,
# 只有把内核的求值顺序拉出来看才发现(.200 现场: netflix.com 明明指到 hkt, 实际走直连,
# 因为 WDA 的出口 jp 是 direct 型出站, 渲染出来是 DOMAIN-SUFFIX,netflix.com,DIRECT)。
def _is_pinned_domain_rule(r):
    """用户点名的域名规则: 有出口, 且靠域名(而不是规则集/入口/IP)匹配。

    规则集不算"点名": 那是成千上万个域名的批量清单, 和 WDA 同属批量意图, 让它继续排在
    WDA 之后(WDA 开了却因为某个大清单而整体失效, 是另一种同样难查的静默失败)。"""
    return bool(r.get("outbound")) and any(
        r.get(k) for k in ("domain", "domain_suffix", "domain_keyword"))


def _wda_insert_idx(rules):
    """WDA 自动规则该插在 route.rules 的哪个位置: **最后一条用户点名域名规则之后**
    (「按应用选出口」也是用户亲手选的, 同样排在 WDA 前面)。

    重排 WDA 时 rules 不能含 WDA 规则本身(否则它会把自己算成"用户点名规则")。
    新规则集也插在这里: 即使算进了 WDA 也没关系, 随后的 _wda_rule_reorder 会把 WDA 归位。
    一条点名规则都没有时退回原来的位置(reject 之后)—— 那时它前面本来也没有谁会被压过。"""
    idx = 1 if rules and rules[0].get("action") == "reject" else 0
    for i, r in enumerate(rules):
        if _is_pinned_domain_rule(r) or _is_app_rule(r):
            idx = i + 1
    return idx


def _wda_rule_reorder(c):
    """把 WDA 自动规则移到所有用户点名域名规则之后(幂等; 动过返回 True)。

    tx_apply 在每一次 model 写入时都会跑一遍 —— 于是现网已经是坏顺序的老机器(WDA 是在用户
    加规则之后开的)不需要用户知道要"重开一次 WDA", 下一次改任何配置就顺手修正了。
    只搬 WDA 那一条, 其余规则的相对顺序逐条不变。"""
    rules = (c.get("route") or {}).get("rules")
    if not isinstance(rules, list) or not rules:
        return False
    is_wda = _wda_rule_pred()
    wda = [r for r in rules if is_wda(r)]
    if not wda:
        return False
    rest = [r for r in rules if not is_wda(r)]
    idx = _wda_insert_idx(rest)
    new = rest[:idx] + wda + rest[idx:]
    if new == rules:
        return False
    c["route"]["rules"] = new
    return True


def _server_ip():
    """本机公网 IP(从 sing-box 的 reject 规则取); 用于提示去解锁服务后台授权哪个 IP。"""
    try:
        for r in load().get("route", {}).get("rules", []):
            if r.get("action") == "reject":
                for x in r.get("ip_cidr", []):
                    if x.endswith("/32") and not x.startswith("127."):
                        return x.split("/")[0]
    except Exception:  # noqa: BLE001
        pass
    return "本机公网IP"

def _wda_authorized():
    """探测本机 IP 是否已在解锁服务后台授权: 解锁 DNS 对 Netflix 判别域名返回"中继"
    (与解锁 DNS 同 /24 的 IP)即已授权。没订阅/没加白/DNS 不通 → False。"""
    net24 = UNLOCK_DNS.rsplit(".", 1)[0] + "."
    out = sh(["dig", "+short", "+time=3", "+tries=2", "@" + UNLOCK_DNS, "nflxso.net", "A"]).stdout
    return any(ln.strip().startswith(net24) for ln in out.splitlines())

def _unlock_text(domains):
    """WDA 解锁清单内容(不落盘)。空列表 = 落地模式(清空 → mosdns 解锁支休眠)。"""
    return "".join("domain:%s\n" % d for d in domains).encode("utf-8")


def _unlock_precheck(domains):
    """要写域名时, mosdns 必须已经有解锁支; 否则写了也不会生效。"""
    if not domains:
        return True, ""
    try:
        if "unlock_upstream" not in open(MOSDNS_CONF).read():
            return False, "当前配置尚不支持解锁切换，请先在服务器上运行 sudo pdg update，完成后重试。"
    except OSError as e:
        return False, "读 mosdns 配置失败: %s" % type(e).__name__
    return True, ""


def _wda_precedence_note():
    """WDA 与用户点名规则的实际关系, 说给用户听(读的是**渲染出来的内核规则表**)。

    为什么不在这里自己算一遍: 判据只有一处 —— checks.rule_precedence_scan 是 doctor 用的
    那一份, bot 面板再写一份迟早会出现"面板说没事、doctor 说有事"。取不到就什么都不说
    (自检模块缺席/老版本), 绝不让一句提示把 WDA 开关本身弄失败。"""
    try:
        import checks
        scan = checks.rule_precedence_scan()
    except Exception:  # noqa: BLE001
        return ""
    lines = []
    wda = scan.get("wda") or {}
    if wda.get("taken"):
        lines.append("• 其中 %d 个域名已有单独规则，按该规则选择出口: %s。如需使用 WDA，请删除这些规则。"
                     % (len(wda["taken"]),
                        "、".join("<code>%s</code>→%s" % (d, t) for d, t in wda["taken"][:5])
                        + ("…" if len(wda["taken"]) > 5 else "")))
    if wda.get("direct_list"):
        lines.append("• 另有 %d 个域名已设为直连，不经过网关，WDA 不生效: %s"
                     % (len(wda["direct_list"]),
                        "、".join("<code>%s</code>" % d for d in wda["direct_list"][:5])
                        + ("…" if len(wda["direct_list"]) > 5 else "")))
    if scan.get("auto"):
        lines.append("• ⚠️ %d 条自定义域名规则未生效，已被系统自动规则优先匹配: %s。"
                     "详情请运行 <code>sudo pdg doctor</code>，查看「分流优先级」。"
                     % (len(scan["auto"]),
                        "、".join("<code>%s</code>" % d for d, _w, _g, _b in scan["auto"][:5])
                        + ("…" if len(scan["auto"]) > 5 else "")))
    return ("\n" + "\n".join(lines)) if lines else ""


def set_wda_mode(on):
    """WDA 解锁 ↔ 落地出口。mosdns 解锁清单与 model 内联域名规则现在是**一笔事务**:
    以前三处分三步写, 任何一步失败都可能留下"内核撤了规则、mosdns 还在走解锁 DNS"的半套状态。"""
    if on and not _wda_authorized():             # 没授权就开 = 拿不到中继, 反而更糟 → 先拦住
        ip = _server_ip()
        return False, ("⚠️ 解锁 DNS（%s）未对本机生效，暂时无法开启 WDA。\n"
                       "可能的原因: 未订阅解锁服务；未在服务商后台授权本机公网 IP；DNS 无法连接。\n"
                       "请在服务商后台授权 IP <code>%s</code>，再点击 🔓。当前设置未改动，仍使用落地出口。"
                       % (UNLOCK_DNS, ip))
    domains = WDA_DOMAINS if on else []
    okp, errp = _unlock_precheck(domains)
    if not okp:
        return False, errp

    previous_domains = _read_unlock_domains()

    def mod(c):
        c["route"].setdefault("rule_set", [])
        c["route"]["rule_set"] = [r for r in c["route"]["rule_set"] if r.get("tag") != "unlock"]
        # 同时收掉老装的 rule_set=unlock 与新版内联规则, 让开/关/重复开启都幂等。
        c["route"]["rules"] = [
            r for r in c["route"]["rules"]
            if not _is_wda_rule(r, previous_domains)
        ]
        if on:
            # 插在**所有用户点名域名规则之后** —— 以前一律插在 reject 之后, 于是开一次 WDA
            # 就把用户先前配好的每一条点名规则整个盖住(内核第一条命中即止), 而两条规则在
            # 配置里都在, 谁也看不出问题。见 _wda_insert_idx。
            c["route"]["rules"].insert(
                _wda_insert_idx(c["route"]["rules"]),
                {"domain_suffix": list(WDA_DOMAINS), "outbound": "jp"})

    # 老机器上还躺着 v1.7.0 那份 /etc/sing-box/rs/unlock.json: model 已经不引用它, mihomo
    # 也不会加载, 但它是这次改动留下的孤儿。None = 这笔事务里把它删掉; 文件本来就不在的机器
    # 上是空操作(pdgtx 对 data=None 且 existed=False 什么都不做)。
    files = {"mosdns_rule:unlock.txt": _unlock_text(domains),
             "ruleset:unlock.json": None}
    ok, msg = tx_apply("wda_" + ("on" if on else "off"), model_mod=mod, files=files)
    if not ok:
        return False, msg
    if on:
        # 点名规则优先于 WDA 这批自动规则(见 _wda_insert_idx), 所以要在这里把"哪几个域名其实
        # 不走 WDA"说清楚 —— 否则用户看到"55 个域名走 WDA"就以为 netflix 也在里面。
        return True, ("✅ 已切换为 🔓 WDA 解锁，共 %d 个域名。\n"
                      "其余流量不受影响。如有服务无法使用，可切换回落地出口。"
                      % len(WDA_DOMAINS)) + _wda_precedence_note()
    return True, "✅ 已切换为 🛬 落地出口，解锁服务恢复使用各自的出口。"


# ── 持久化开关 (profile.env: PDG_LOWMEM / PDG_TFO …) ──
def _profile_get(key, default=""):
    try:
        for line in open(PROFILE_ENV, encoding="utf-8"):
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1]
    except OSError:
        pass
    return default

def _profile_text_with(key, val):
    """把 profile.env 改成"key=val"后的完整内容(不落盘)。"""
    try:
        lines = open(PROFILE_ENV, encoding="utf-8").read().splitlines()
    except OSError:
        lines = []
    out, found = [], False
    for line in lines:
        if line.strip().startswith(key + "="):
            out.append("%s=%s" % (key, val)); found = True
        else:
            out.append(line)
    if not found:
        out.append("%s=%s" % (key, val))
    return ("\n".join(out) + "\n").encode("utf-8")


def _tfo_intent(c=None):
    v = _profile_get("PDG_TFO")
    if v in ("0", "1"):
        return v == "1"
    # 老装未持久化: 回退到旧的"所有代理出口都带标志"判断(一次 apply 后即随出口固化)
    if c is None:
        try:
            c = load()
        except Exception:  # noqa: BLE001
            return False
    obs = [o for o in c.get("outbounds", []) if o.get("type") in PROXY_TYPES]
    return bool(obs) and all(o.get("tcp_fast_open") for o in obs)

def _tfo_apply(c, on):
    """把 TFO 意图同步到所有代理出口 + 入站(在 apply_sb 内每次调用)。"""
    for o in c.get("outbounds", []):
        if o.get("type") in PROXY_TYPES:
            if on:
                o["tcp_fast_open"] = True
            else:
                o.pop("tcp_fast_open", None)
    for i in c.get("inbounds", []):
        if on:
            i["tcp_fast_open"] = True
        else:
            i.pop("tcp_fast_open", None)

def _tfo_on(c=None):
    return _tfo_intent(c)

# TFO 的内核值在这里定死, 免得"开/关"各处理解不一:
#   开启 = 3(客户端 + 服务端都启用: 网关既往落地发起连接, 也接手机的连接)
#   关闭 = 1(Linux 的发行版默认值 —— **只**收回本项目额外打开的服务端那一半;
#           写 0 会把客户端 TFO 也一起关掉, 那是在替系统上别的程序做决定)
TFO_ON, TFO_OFF = 3, 1


def set_tfo(on):
    """TFO 开关。持久意图(profile.env)、出口/入口标志(model)、sysctl drop-in 与运行时值
    同属一笔事务。

    关闭时**写"关闭态"的 drop-in 并真的把运行时值改回去** —— 旧实现只改 profile.env 与
    model, 99-pdg-tfo.conf 原样留着、运行时 net.ipv4.tcp_fastopen 还是 3, 于是 Bot 显示
    "已关闭", 重启后又是开着的。"""
    prof = _profile_text_with("PDG_TFO", "1" if on else "0")
    files = {
        "profile_env": prof,
        "sysctl_tfo": ("net.ipv4.tcp_fastopen=%d\n" % (TFO_ON if on else TFO_OFF)).encode(),
    }
    ok, msg = tx_apply("tfo_" + ("on" if on else "off"),
                       model_mod=lambda c: None, files=files, tfo_intent=on)
    if not ok:
        return False, msg
    return True, (f"✅ TCP Fast Open 已{'开启' if on else '关闭'}，入口和出口均生效，新增的出口会自动应用。"
                  + ("\n落地服务器不支持时，按普通方式连接。" if on else ""))


# ── 临时观测/控制面板 (zashboard, 由 sing-box external_ui 托管) ──────────────
# 默认关闭=零暴露: clash_api 只绑 127.0.0.1、无 secret、防火墙不放行 9090。
# 开启=临时把 clash_api 绑 0.0.0.0 + 随机 secret + 固定来源 external_ui,
# 并放行"仅内网卡段"→9090。只接管本项目的精确配置形态, 不覆盖用户自定义 clash_api。
PANEL_PORT = 9090
PANEL_LOCAL = "127.0.0.1:%d" % PANEL_PORT
PANEL_LISTEN = "0.0.0.0:%d" % PANEL_PORT
UI_DIR = "/etc/sing-box/ui"
UI_DIST = os.path.join(UI_DIR, "dist")
UI_META = os.path.join(UI_DIR, ".pdg-zashboard.json")
VERSIONS_FILE = os.environ.get("PDG_VERSIONS_FILE", "/opt/privdns-gateway/lib/versions.sh")

def _load_zashboard_pin():
    """从项目版本清单读取 zashboard 版本与 SHA；缺失时失败关闭，不另设第二份常量。"""
    repo_versions = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "lib", "versions.sh"))
    for path in dict.fromkeys((VERSIONS_FILE, repo_versions)):
        try:
            text = open(path, encoding="utf-8").read()
        except OSError:
            continue
        ver = re.search(r'^ZASHBOARD_VER="([^"]+)"', text, re.M)
        sha = re.search(r'^\s*\[zashboard\]="([0-9a-f]{64})"', text, re.M)
        if ver and sha:
            return ver.group(1), sha.group(1)
    return "", ""

ZASHBOARD_VER, ZASH_SHA = _load_zashboard_pin()
ZASH_URL = ("https://github.com/Zephyruso/zashboard/releases/download/%s/dist-no-fonts.zip"
            % ZASHBOARD_VER) if ZASHBOARD_VER else ""

def _panel_state(c=None):
    """返回 off / on / custom；on 同时识别升级前未写 download_url 的受管形态。"""
    if c is None:
        c = load()
    api = c.get("experimental", {}).get("clash_api", {}) or {}
    if not isinstance(api, dict):
        return "custom"
    controller = api.get("external_controller", "")
    transient = ("secret", "external_ui", "external_ui_download_url")
    if controller == PANEL_LOCAL and not any(k in api for k in transient):
        return "off"
    download = api.get("external_ui_download_url")
    managed_download = (not download or re.fullmatch(
        r"https://github\.com/Zephyruso/zashboard/releases/download/[^/]+/dist-no-fonts\.zip", download))
    if (controller == PANEL_LISTEN and api.get("secret") and api.get("external_ui") == UI_DIST
            and managed_download):
        return "on"
    return "custom"

def _panel_on(c=None):
    return _panel_state(c) == "on"

def _panel_sanitize_config(c):
    """只把本项目受管开启态收回本地；自定义 clash_api 原样保留。"""
    if _panel_state(c) != "on":
        return False
    api = c["experimental"]["clash_api"]
    api["external_controller"] = PANEL_LOCAL
    api.pop("secret", None)
    api.pop("external_ui", None)
    api.pop("external_ui_download_url", None)
    return True

def _panel_close_config(c):
    """在 apply_sb 锁内复核归属；已关闭可幂等通过，自定义态立即中止。"""
    state_now = _panel_state(c)
    if state_now == "custom":
        raise _PanelOwnershipError
    if state_now == "on":
        _panel_sanitize_config(c)

def _panel_cidr():
    """从防火墙现有放行规则读内网卡段(和 853/443 同源门控)。"""
    out = sh(["nft", "list", "chain", "inet", "pdg", "input"]).stdout
    m = re.search(r"ip saddr ([0-9.]+/[0-9]+) tcp dport", out)
    return m.group(1) if m else ""

def _ui_fingerprint(root):
    """稳定计算 UI 目录内容指纹；路径也参与哈希，避免文件换名绕过。"""
    if not os.path.isdir(root) or os.path.islink(root):
        return ""
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(base, d)))
        for name in sorted(files):
            path = os.path.join(base, name)
            if os.path.islink(path):
                return ""
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            digest.update(rel.encode() + b"\0")
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    digest.update(chunk)
    return digest.hexdigest()

def _remove_path(path):
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)

def _zashboard_current():
    try:
        meta = json.load(open(UI_META, encoding="utf-8"))
        return (meta.get("version") == ZASHBOARD_VER
                and meta.get("archive_sha256") == ZASH_SHA
                and meta.get("tree_sha256") == _ui_fingerprint(UI_DIST)
                and os.path.isfile(os.path.join(UI_DIST, "index.html")))
    except Exception:  # noqa: BLE001
        return False

def _ensure_zashboard():
    """验证或原子安装固定版本 zashboard；内容被替换时自动恢复。"""
    if not ZASHBOARD_VER or not ZASH_SHA or not ZASH_URL:
        return False, "无法读取 zashboard 版本清单，拒绝开启"
    if _zashboard_current():
        return True, ""
    stage = old = None
    try:
        data = _fetch_bytes(ZASH_URL)
        if hashlib.sha256(data).hexdigest() != ZASH_SHA:
            return False, "zashboard 校验失败(SHA256 不符, 拒绝安装)"
        os.makedirs(UI_DIR, exist_ok=True)
        stage = tempfile.mkdtemp(prefix=".zashboard-", dir=UI_DIR)
        import zipfile
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/") or (info.external_attr >> 16) & 0o170000 == 0o120000:
                    return False, "zashboard 压缩包含不安全路径, 拒绝安装"
            z.extractall(stage)
        staged_dist = os.path.join(stage, "dist")
        if not os.path.isfile(os.path.join(staged_dist, "index.html")):
            return False, "解压后缺 index.html"
        tree_sha = _ui_fingerprint(staged_dist)
        if not tree_sha:
            return False, "zashboard 内容指纹生成失败"
        old = UI_DIST + ".pdg-old"
        _remove_path(old)
        if os.path.lexists(UI_DIST):
            os.replace(UI_DIST, old)
        try:
            os.replace(staged_dist, UI_DIST)
        except Exception:
            if os.path.lexists(old) and not os.path.lexists(UI_DIST):
                os.replace(old, UI_DIST)
            raise
        _remove_path(old)
        old = None
        meta_tmp = UI_META + ".tmp"
        with open(meta_tmp, "w", encoding="utf-8") as f:
            json.dump({"version": ZASHBOARD_VER, "archive_sha256": ZASH_SHA,
                       "tree_sha256": tree_sha}, f, ensure_ascii=False)
        os.replace(meta_tmp, UI_META)
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, "下载/解压失败: " + type(e).__name__
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)
        # 替换失败时保留 .pdg-old 供人工恢复；成功路径已在上面主动删除。

def _panel_firewall_apply(on, cidr):
    """放行/撤销 内网卡段 → 9090，并核验最终状态。返回 (ok, err)。"""
    listed = sh(["nft", "-a", "list", "chain", "inet", "pdg", "input"])
    if listed.returncode != 0:
        return False, "nft list 失败: " + (listed.stdout + listed.stderr)[-200:]
    out = listed.stdout
    for ln in out.splitlines():
        if "pdg-panel" in ln:
            m = re.search(r"handle (\d+)", ln)
            if m:
                r = sh(["nft", "delete", "rule", "inet", "pdg", "input", "handle", m.group(1)])
                if r.returncode != 0:
                    return False, "nft delete 失败: " + (r.stdout + r.stderr)[-200:]
    if on and cidr:
        r = sh(["nft", "insert", "rule", "inet", "pdg", "input", "ip", "saddr", cidr,
                "tcp", "dport", str(PANEL_PORT), "accept", "comment", "pdg-panel"])
        if r.returncode != 0:
            return False, "nft insert 失败: " + (r.stdout + r.stderr)[-200:]
    verified = sh(["nft", "-a", "list", "chain", "inet", "pdg", "input"])
    if verified.returncode != 0:
        return False, "nft verify 失败: " + (verified.stdout + verified.stderr)[-200:]
    managed = [ln for ln in verified.stdout.splitlines() if "pdg-panel" in ln]
    if on and not any(cidr in ln and str(PANEL_PORT) in ln for ln in managed):
        return False, "nft verify 失败: 未找到内网 9090 放行规则"
    if not on and managed:
        return False, "nft verify 失败: 9090 放行规则仍存在"
    return True, ""

def _panel_firewall(on, cidr):
    try:
        return _panel_firewall_apply(on, cidr)
    except Exception as e:  # noqa: BLE001
        return False, "nft 操作异常(%s)" % type(e).__name__

_panel_op_lock = threading.Lock()

def _set_panel(on):
    try:
        state_now = _panel_state()
    except Exception as e:  # noqa: BLE001
        return False, "读取 clash_api 配置失败: " + type(e).__name__
    if state_now == "custom":
        return False, "检测到自定义 clash_api 配置, 为避免覆盖已保持原样"
    if on:
        cidr = _panel_cidr()
        if not cidr:
            return False, "无法读取内网卡段(防火墙未就绪?)，暂不开启"
        ok, err = _ensure_zashboard()
        if not ok:
            return False, err
        secret = uuid.uuid4().hex
        def mod(c):
            if _panel_state(c) == "custom":
                raise _PanelOwnershipError
            api = c.setdefault("experimental", {}).setdefault("clash_api", {})
            api["external_controller"] = PANEL_LISTEN
            api["secret"] = secret
            api["external_ui"] = UI_DIST
            api["external_ui_download_url"] = ZASH_URL
        ok, msg = apply_sb(mod)
        if not ok:
            return False, msg
        fw_ok, fw_msg = _panel_firewall(True, cidr)
        if not fw_ok:
            rb_ok, rb_msg = apply_sb(_panel_close_config)
            clean_ok, clean_msg = _panel_firewall(False, cidr)
            detail = "防火墙开启失败: " + fw_msg
            if not rb_ok or not clean_ok:
                detail += "; 回滚不完整: " + (rb_msg if not rb_ok else clean_msg)
            return False, detail
        ip = _server_ip()
        link = "http://%s:%d/ui/#/setup?hostname=%s&port=%d&secret=%s" % (ip, PANEL_PORT, ip, PANEL_PORT, secret)
        secret = None
        return True, link
    if state_now == "on":
        ok, msg = apply_sb(_panel_close_config)
        if not ok:
            return False, msg
    fw_ok, fw_msg = _panel_firewall(False, _panel_cidr())
    if not fw_ok:
        return False, "clash_api 已收回本地, 但撤销防火墙失败: " + fw_msg
    return True, "✅ 观测面板已关闭(clash_api 收回 127.0.0.1、撤销内网 9090 放行)。"

def set_panel(on):
    with _panel_op_lock:
        try:
            return _set_panel(on)
        except Exception as e:  # noqa: BLE001
            return False, "面板操作异常(%s)" % type(e).__name__

# ── 面板定时自动关闭(会话代号隔离旧回调；关闭失败保留状态并重试) ──────────────
PANEL_RETRY_SECONDS = 60
_panel_timer = None            # threading.Timer 或 None
_panel_link = None             # (chat, message_id) 含密钥的链接消息
_panel_chat = None             # 无链接时也保留通知对象
_panel_generation = 0          # 每次重新开启/取消都递增，旧回调见到不一致即退出
_panel_state_lock = threading.Lock()

def _cancel_timer_obj(timer):
    if timer is not None:
        try:
            timer.cancel()
        except Exception:  # noqa: BLE001
            pass

def _panel_clear_state(generation=None):
    """成功关闭后的统一清理；generation 不匹配时绝不碰新会话。"""
    global _panel_timer, _panel_link, _panel_chat, _panel_generation
    with _panel_state_lock:
        if generation is not None and generation != _panel_generation:
            return False
        timer, link = _panel_timer, _panel_link
        _panel_timer = _panel_link = _panel_chat = None
        _panel_generation += 1
    _cancel_timer_obj(timer)
    if link:
        delete_message(*link)
    return True

def _panel_schedule_retry(chat=None, generation=None):
    """关闭失败时把当前计时器替换为短间隔重试，不重复堆积。"""
    global _panel_timer, _panel_chat, _panel_generation
    with _panel_state_lock:
        if generation is not None and generation != _panel_generation:
            return False
        old_timer = _panel_timer
        _panel_generation += 1                 # 让被替换但已启动的旧回调立即失效
        if chat is not None:
            _panel_chat = chat
        current = _panel_generation
        timer = threading.Timer(PANEL_RETRY_SECONDS, _panel_autoclose, args=(current,))
        timer.daemon = True
        _panel_timer = timer
    _cancel_timer_obj(old_timer)
    timer.start()
    return True

def _panel_autoclose(generation=None):
    """定时到期：只处理当前会话；失败保留链接并自动重试。"""
    global _panel_timer
    with _panel_state_lock:
        current = _panel_generation if generation is None else generation
        if current != _panel_generation:
            return
        _panel_timer = None
        chat = _panel_chat
    ok, msg = set_panel(False)
    if ok:
        if _panel_clear_state(current) and chat:
            send_plain(chat, "⏱ 观测面板已到时自动关闭,上面那条链接已失效。")
        return
    if _panel_schedule_retry(chat, current) and chat:
        send_plain(chat, "⏱ 自动关闭观测面板失败,将在 60 秒后重试: " + msg)

def _panel_arm(chat, link_mid, ttl):
    """记录新会话并按 ttl 排自动关闭；重新开启会删旧链接。ttl<=0 为常开。"""
    global _panel_timer, _panel_link, _panel_chat, _panel_generation
    with _panel_state_lock:
        old_timer, old_link = _panel_timer, _panel_link
        _panel_generation += 1
        current = _panel_generation
        new_link = (chat, link_mid) if link_mid else None
        _panel_link = new_link
        _panel_chat = chat
        timer = threading.Timer(ttl, _panel_autoclose, args=(current,)) if ttl > 0 else None
        if timer:
            timer.daemon = True
        _panel_timer = timer
    _cancel_timer_obj(old_timer)
    if old_link and old_link != new_link:
        delete_message(*old_link)
    if timer:
        timer.start()

def _panel_close(chat=None):
    """手动关闭：成功后才清理链接；失败时保留并补重试计时器。"""
    with _panel_state_lock:
        generation = _panel_generation
    ok, msg = set_panel(False)
    if ok:
        _panel_clear_state(generation)
    else:
        _panel_schedule_retry(chat, generation)
    return ok, msg

def _panel_publish(chat, link, ttl):
    """发送含密钥链接并开始计时；发送失败时立即收回面板。"""
    link_mid = send_get_mid(chat, "✅ 临时观测/控制面板已开启（链接含密钥，请勿转发）:\n" + link)
    if link_mid:
        _panel_arm(chat, link_mid, ttl)
        return True, ""
    closed, close_msg = set_panel(False)
    _panel_clear_state()
    if not closed:
        _panel_schedule_retry(chat)
        return False, "面板链接发送失败，且关闭失败，将自动重试: " + close_msg
    return False, "面板链接发送失败，已自动关闭面板"

def _panel_startup_cleanup():
    """bot 重启后只清理本项目受管状态；自定义 clash_api 不动。"""
    try:
        state_now = _panel_state()
    except Exception as e:  # noqa: BLE001
        return False, "读取 clash_api 配置失败: " + type(e).__name__
    if state_now == "custom":
        return False, "检测到自定义 clash_api 配置, 启动清理未改动"
    if state_now == "on":
        ok, msg = set_panel(False)
        if not ok:
            _panel_schedule_retry()
        return ok, msg
    ok, msg = _panel_firewall(False, _panel_cidr())
    return (True, "panel: 默认关闭态已确认") if ok else (False, msg)

def send_get_mid(chat, text):
    """发纯文本(不解析 HTML, 保链接可点)并返回 message_id, 供之后删除。"""
    r = post("sendMessage", {"chat_id": chat, "text": text, "disable_web_page_preview": True})
    return (r.get("result") or {}).get("message_id")

# ── 规则集 (Surge .list -> sing-box local rule_set) ──
def _rs_meta():
    if os.path.exists(RS_META):
        return json.load(open(RS_META))
    return {}

def _fetch_surge(url):
    req = urllib.request.Request(url, headers={"User-Agent": "pdg-bot"})
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode("utf-8", "ignore")
    dom, suf, kw, ip = [], [], [], []
    for line in text.splitlines():
        line = line.split("#", 1)[0].split("//", 1)[0].strip()
        if not line:
            continue
        # Clash/mihomo 的 YAML provider 形如:
        #     payload:
        #       - DOMAIN-SUFFIX,example.com
        #       - 'DOMAIN,api.example.com'
        # 去掉列表短横线与引号后, 剩下的与 Surge/Clash 文本行同形 —— 不这么处理的话
        # `p[0]` 会是 "- DOMAIN-SUFFIX", 一条都匹配不上, 整个 provider 被判成"没解析出规则"。
        if line == "payload:" or line.endswith(":"):
            continue
        if line.startswith("- "):
            line = line[2:].strip()
        elif line.startswith("-") and len(line) > 1 and not line[1].isdigit():
            line = line[1:].strip()
        if len(line) >= 2 and line[0] == line[-1] and line[0] in ("'", '"'):
            line = line[1:-1].strip()
        if not line:
            continue
        p = [x.strip() for x in line.split(",")]
        t = p[0].upper()
        if t == "DOMAIN" and len(p) > 1:
            dom.append(p[1])
        elif t == "DOMAIN-SUFFIX" and len(p) > 1:
            suf.append(p[1])
        elif t == "DOMAIN-KEYWORD" and len(p) > 1:
            kw.append(p[1])
        elif t in ("IP-CIDR", "IP-CIDR6") and len(p) > 1:
            ip.append(p[1])
    return dom, suf, kw, ip

def _fetch_bytes(url):
    req = urllib.request.Request(url, headers={"User-Agent": "pdg-bot"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()

def _build_source(url, path):
    """下载 Surge/Clash 文本 → 写 sing-box source rule_set。返回 (条数, 是否纯IP)。"""
    dom, suf, kw, ip = _fetch_surge(url)
    if not (dom or suf or kw or ip):
        raise ValueError("未解析到规则(支持 DOMAIN/-SUFFIX/-KEYWORD/IP-CIDR)")
    rule = {}
    if dom:
        rule["domain"] = dom
    if suf:
        rule["domain_suffix"] = suf
    if kw:
        rule["domain_keyword"] = kw
    if ip:
        rule["ip_cidr"] = ip
    json.dump({"version": 1, "rules": [rule]}, open(path, "w"), ensure_ascii=False)
    return len(dom) + len(suf) + len(kw) + len(ip), (len(dom) + len(suf) + len(kw) == 0)

# mihomo 的 .mrs 只有这两种 behavior —— classical 连它自己的 convert-ruleset 都会崩,
# 收下等于配出一份内核加载不了的规则集。
MRS_BEHAVIORS = mihomorender.MRS_BEHAVIORS


def _mrs_unreadable_hint():
    """认不出类型时的下一步。本机没 zstd 就直说 —— 装上它这类文件就能自动识别,
    否则用户只会以为"这个源就是要手填", 一直填下去。"""
    if shutil.which("zstd") or mihomorender._zstd_head_mod(b"", 1) != b"":
        return ""
    return ("\n提示: 本机没有 <code>zstd</code>, 较大的 .mrs 无法识别类型。"
            "装上即可自动识别: <code>sudo apt-get install -y zstd</code>")


def mrs_behavior(data):
    """从 .mrs 二进制里认出 behavior(domain/ipcidr); 认不出返回 None。实现在 mihomorender ——
    救援与恢复侧也要用同一份判据, 不能只长在 bot 里。"""
    return mihomorender.mrs_behavior(data)


def _mrs_behavior_of_file(path):
    """本地已下好的 .mrs 里认 behavior(读不到/认不出返回 None)。"""
    return mihomorender.mrs_behavior_of_file(path)


def add_ruleset(url, target, label="", behavior=""):
    c = load()
    if target not in exit_tags(c):
        return False, f"出口 {target} 不存在; 可选: {', '.join(exit_tags(c))}"
    low = url.lower().split("?", 1)[0]
    # .srs 是 sing-box 的二进制规则集, mihomo 消费不了 —— 收下它只会在渲染时被丢弃, 而用户
    # 以为分流已生效。入口就拒, 并指出可用的替代格式(不再"接受成功, 背地丢弃")。
    if low.endswith(".srs"):
        return False, "不支持 .srs 规则集。请改用 .list、.txt、.yaml 或 .mrs。"
    name = _ruleset_name(url)
    # 下载与解析全在**候选**阶段: 提交之前一个字节都不写进 RS_DIR。旧实现先落盘再 apply_sb,
    # 失败还要自己回退文件与元数据 —— 中间任何异常都会留下半截。
    try:
        if low.endswith(".mrs"):
            # mihomo 原生二进制规则集: 直接存盘, 由 rule-provider 按 mrs 格式加载。
            # behavior 先从文件二进制头**认**(文件就是事实), 认不出才要求用户显式声明 ——
            # 一律按 domain 猜, 猜错就是"规则看着加了却永不命中"。
            path = os.path.join(RS_DIR, name + ".mrs"); fmt = "mrs"
            data = _fetch_bytes(url)
            if not data:
                raise ValueError("下载的 .mrs 文件为空，请检查链接后重试")
            sniffed = mrs_behavior(data)
            warn = ""
            if sniffed and behavior and behavior != sniffed:
                warn = f"\n（填写的类型 {behavior} 与文件实际类型 {sniffed} 不符，已按文件处理）"
            if sniffed:
                behavior = sniffed
            elif behavior not in MRS_BEHAVIORS:
                return False, ("无法识别这个 .mrs 文件的规则类型。\n"
                               "请在末尾补充类型: " + " / ".join(MRS_BEHAVIORS) + "\n"
                               "例: <code>https://.../geo.mrs hk 名称 domain</code>"
                               + _mrs_unreadable_hint())
            count = None
        else:
            path = os.path.join(RS_DIR, name + ".json"); fmt = "source"
            _tmpd = tempfile.mkdtemp(prefix="pdgrs-add.")
            try:
                _tmp = os.path.join(_tmpd, name + ".json")
                count, ip_only = _build_source(url, _tmp)
                try:
                    with open(_tmp, "rb") as _f:
                        data = _f.read()
                except OSError:
                    # _build_source 没写出文件(异常形态/被打桩)→ 用它解析出的计数信息也不可信,
                    # 但仍要给候选一个**合法的空规则集**, 由内核校验门去判要不要收
                    data = json.dumps({"version": 1, "rules": []}, ensure_ascii=False).encode()
            finally:
                shutil.rmtree(_tmpd, ignore_errors=True)
            warn = ("\n⚠️ 这个规则集只有 IP 规则。网关按域名分流，这类规则基本不会生效。" if ip_only else "")
    except Exception as e:  # noqa: BLE001
        return False, f"下载/解析失败: {e}"

    def mod(cc):
        cc["route"].setdefault("rule_set", [])
        cc["route"]["rule_set"] = [r for r in cc["route"]["rule_set"] if r.get("tag") != name]
        cc["route"]["rule_set"].append({"tag": name, "type": "local", "format": fmt, "path": path})
        cc["route"]["rules"] = [r for r in cc["route"]["rules"] if r.get("rule_set") != name]
        # 排在用户点名的域名规则之后: 插在最前面的话, 大清单会盖住先前一条条点名的规则。
        cc["route"]["rules"].insert(_wda_insert_idx(cc["route"]["rules"]),
                                    {"rule_set": name, "outbound": target})

    # 元数据必须**先**落地: mihomo 的 rule-providers 是从 RS_META 生成的, 后写就意味着本次
    # 渲染看不到这个规则集 —— 规则会被当成"翻译不了"丢掉, 而用户已经收到"已添加"。
    # 失败则把元数据与下载的文件一并回退, 不留半截。
    m = dict(_rs_meta())
    m[name] = {"url": url, "outbound": target, "format": fmt, "path": path, "count": count}
    if behavior in MRS_BEHAVIORS:
        m[name]["behavior"] = behavior
    if label.strip():
        m[name]["label"] = label.strip()[:40]
    # model / 规则集文件 / 元数据 一次提交: 渲染派生时读的是**这份 staged 元数据**, 所以
    # 不再需要"元数据必须先落地"那种取巧, 也不会出现"文件在、元数据不在"的中间态。
    rs_files = {"ruleset:" + os.path.basename(path): data,
                "rs_meta": json.dumps(m, ensure_ascii=False, indent=2).encode("utf-8")}
    # 派生的劫持表必须和规则集**同一笔事务**: 分两步写, 中间失败就会留下"规则集在、DNS 侧
    # 不劫持"的半套 —— 那正是这个功能要消灭的状态。派生读的是候选文件, 所以先把它写到临时
    # 位置再算(下面 _staged_meta_path 负责)。
    hj, undrivable = _ruleset_hijack_file(m, {name: data})
    rs_files.update(hj)
    ok, msg = tx_apply("ruleset_add", model_mod=mod, files=rs_files)
    if ok:
        cntdesc = f"{count} 条" if count is not None else "mihomo .mrs"
        return True, (f"规则集已添加 → {target}（{cntdesc}，{label.strip() or name}）" + warn
                      + _undrivable_note(undrivable))
    return False, msg

def set_ruleset_label(name, label):
    """给规则集设个看得懂的显示名(备注), 只改 bot 显示, 不动 sing-box 内部 tag/文件。"""
    m = _rs_meta()
    if name not in m:
        return False, "规则集不存在(可能已删除)，请重新打开列表"
    label = label.strip()[:40]
    if label:
        m[name]["label"] = label
    else:
        m[name].pop("label", None)
    ok, msg = tx_apply("ruleset_label", files={
        "rs_meta": json.dumps(m, ensure_ascii=False, indent=2).encode("utf-8")})
    return (True, f"✅ 规则集名称已设为「{label or name}」") if ok else (False, msg)

def _rs_items():
    """[(name, 显示文字)] 供选择键盘用。"""
    return [(n, (i.get("label") or n) + f" · {i.get('count', '?')}条") for n, i in _rs_meta().items()]

def _drop_rulesets(meta, names):
    """从元数据里去掉这几份规则集。返回 (新元数据, 给事务用的 files: 删文件 + 元数据 + 劫持表)。"""
    files = {}; left = dict(meta)
    for name in names:
        path = left.pop(name, {}).get("path")
        for p_ in {path, os.path.join(RS_DIR, name + ".json"), os.path.join(RS_DIR, name + ".mrs")}:
            if p_ and os.path.dirname(p_) == RS_DIR and os.path.exists(p_):
                files["ruleset:" + os.path.basename(p_)] = None      # None = 本次要删掉它
    files["rs_meta"] = json.dumps(left, ensure_ascii=False, indent=2).encode("utf-8")
    files.update(_ruleset_hijack_file(left)[0])      # 删掉之后重算, 不留死域名
    return left, files


def del_ruleset(name):
    """删规则集: model 规则、规则集文件、元数据**一笔事务**。

    旧实现是 apply_sb 成功之后才去删文件与元数据 —— 中间失败就会留下"内核已经不引用它了,
    文件和元数据还在"的残留, 下次渲染又把它算进来。"""
    m = _rs_meta()
    label = m.get(name, {}).get("label") or name   # 删前取显示名(删完 meta 就没了)

    def mod(cc):
        cc["route"]["rule_set"] = [r for r in cc["route"].get("rule_set", []) if r.get("tag") != name]
        cc["route"]["rules"] = [r for r in cc["route"]["rules"] if r.get("rule_set") != name]

    ok, msg = tx_apply("ruleset_del", model_mod=mod, files=_drop_rulesets(m, [name])[1])
    return (True, f"已删除规则集 {label}") if ok else (False, msg)


def _app_picked(c):
    """{应用键: 选定的出口}, 以 model 为准(单条改规则的出口时只动 model, 元数据可能是旧的)。"""
    return {_APP_RS[r["rule_set"]]: r["outbound"] for r in c["route"]["rules"] if _is_app_rule(r)}


def set_app_exit(key, target):
    """某个应用走某出口; target 空 = 跟随默认(删掉它的规则集)。"""
    app = next((a for a in APPS if a[0] == key), None)
    if not app:
        return False, "应用不存在，请重新打开列表"
    _, label, host = app
    url = APP_LIST_URL % key; name = _ruleset_name(url)
    c = load(); cur = _app_picked(c).get(key)
    if target and target not in exit_tags(c):
        return False, f"出口 {target} 不存在，请重新打开列表"
    if (target or None) == cur:
        return True, f"{label} 当前已{('使用 ' + cur) if cur else '跟随默认'}，无需更改"
    meta = _rs_meta()
    if not target:
        ok, msg = del_ruleset(name)
    elif cur and name in meta:                       # 清单已在: 只换出口, 不重新下载
        def mod(cc):
            for r in cc["route"]["rules"]:
                if r.get("rule_set") == name:
                    r["outbound"] = target
        meta[name]["outbound"] = target
        ok, msg = tx_apply("app_exit", model_mod=mod, files={
            "rs_meta": json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8")})
    else:
        ok, msg = add_ruleset(url, target, label)
    if not ok:
        return False, msg
    real, why = _singbox_route(host)
    out = f"{label} → <b>{target}</b>" if target else f"{label} 已恢复跟随默认，当前出口 <b>{real}</b>"
    if target and real != target:                    # 选了却没生效, 当场说清楚被谁挡住
        out += (f"\n⚠️ <code>{host}</code> 已被「{_esc(why)}」优先匹配，实际出口为 <b>{real}</b>。"
                "如需生效，请先删除或修改该规则。")
    return True, out + "\n已打开的 App 需重新启动后才会切换。"


def _app_page():
    """应用列表: 按钮上写**实际**走的出口(按现有规则推算), 选了却被别的规则挡住的标 ⚠️。

    没单独选过的写成「默认(出口)」或「规则(出口)」: 只写出口名的话, 选的出口正好是默认出口时,
    「选了它」与「跟随默认」只差一个 ✓, 改回默认之后看着像没改成。
    """
    c = load(); picked = _app_picked(c); btns = []
    for key, label, host in APPS:
        real, why = _singbox_route(host); want = picked.get(key)
        mark = "" if not want else ("✓ " if want == real else "⚠️ ")
        shown = real if want else f"{'默认' if why == FINAL_WHY else '规则'}({real})"
        btns.append({"text": f"{mark}{label} · {shown}", "callback_data": "appk:" + key})
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.extend(_back_rows(RULE_BACK))
    return ("📱 <b>按应用选出口</b> — 点击应用，为其指定出口。\n"
            "✓ = 已单独指定；⚠️ = 已指定，但被其他规则优先匹配。\n"
            "未指定的：默认(…) = 跟随默认出口，规则(…) = 由其他规则决定；括号内为当前出口。\n"
            "优先级：单独添加的域名 › 此处 › WDA 解锁 › 规则集 › 默认出口。", {"inline_keyboard": rows})


def _app_pick(key):
    app = next((a for a in APPS if a[0] == key), None)
    if not app:
        return "应用不存在，请重新打开列表", APP_BACK
    c = load(); cur = _app_picked(c).get(key)
    rows = [[{"text": ("✓ " if t == cur else "") + t, "callback_data": f"appx:{key}:{t}"}] for t in exit_tags(c)]
    rows.append([{"text": ("" if cur else "✓ ") + "跟随默认", "callback_data": f"appx:{key}:"}])
    rows.extend(_back_rows(APP_BACK))
    return f"📱 <b>{app[1]}</b> — 选择出口:", {"inline_keyboard": rows}


# ── 解锁测试(判断与临时内核在 unlocktest.py; 点到才 import, 缺了它 Bot 照常起) ──
_unlock_last = {}        # (服务键, 出口) → (结果, 地区, 日期, 时刻)。只在内存里, Bot 重启就回到「待检测」


def _unlock_exit(c, tag):
    """出口名 → (显示名, 内核里的名字)。故障组按它此刻选中的成员测: 临时内核里没有组, 组自己会换。"""
    if tag in urltest_groups(c):
        now = clash_get("/proxies/" + urllib.parse.quote(tag, safe=""))["now"]
        return f"{tag} → {now}", now
    direct = {o["tag"] for o in c["outbounds"] if o.get("type") == "direct"}
    return tag, "DIRECT" if tag in direct or tag == "direct" else tag


def _unlock_key(c, key, x):
    """结果记在哪个出口名下。带上节点内容: 删掉再加一个同名的, 不沿用旧节点的结果; 直出带上
    WDA 开没开: 它换掉的正是直出的解析, 开关前后不是一回事。"""
    how = _wda_on(c) if x == "DIRECT" else [o for o in c["outbounds"] if o["tag"] == x]
    return key, x, hash(json.dumps(how, sort_keys=True))


def _unlock_line(v):
    return v[0] + (f" · {v[1]}" if v[1] else "")


def _bj(fmt):
    """给人看的时刻一律按北京时间: 服务器多半是 UTC, 直接显示会差 8 小时。"""
    return time.strftime(fmt, time.gmtime(time.time() + 8 * 3600))


def _unlock_home():
    """每行都按服务**此刻**走的出口取结果: 换了出口就显示新出口的, 那个出口没测过就是「待检测」。"""
    import unlocktest as ut
    c = load(); today = _bj("%m-%d"); lines = []
    for s in ut.SITES:
        tag = _singbox_route(s[2])[0]
        try:
            shown, x = _unlock_exit(c, tag)
        except Exception:  # noqa: BLE001        # 内核没在运行, 问不到故障组选中了谁: 页面照样打开
            shown, x = tag, None
        v = _unlock_last.get(_unlock_key(c, s[0], x))
        lines.append(f"{s[5]} {s[1]}: {_unlock_line(v) if v else '待检测'}({shown})" + (f" {v[3] if v[2] == today else v[2]}" if v else ""))
    # 一行三个, 「YouTube Premium」带上图标放不下, 按钮上写短名
    btns = [{"text": f"{s[5]} {s[1].replace(' Premium', '')}", "callback_data": "ulk:" + s[0]} for s in ut.SITES]
    rows = [[{"text": "测试全部", "callback_data": "ulk:all"}]] + [btns[i:i + 3] for i in range(0, len(btns), 3)]
    rows.extend(_back_rows(RULE_BACK))
    return ("🔓 <b>解锁测试</b>\n" + "\n".join(lines) + "\n\n括号内为当前出口，末尾为测试时间。"
            "点击服务名称可查看各出口的结果。", {"inline_keyboard": rows})


def unlock_run(key):
    """key = "all": 每个服务按现在走的出口测; 否则: 这一个服务在每个出口上各测一次。返回 (正文, 键盘)。"""
    import unlocktest as ut
    c = load(); site = next((s for s in ut.SITES if s[0] == key), None)
    if key != "all" and not site:
        return "服务不存在，请重新打开列表", RULE_BACK
    try:
        with open(MIHOMO_CFG, encoding="utf-8") as f:
            live = json.load(f)
        now = {s[0]: _unlock_exit(c, _singbox_route(s[2])[0]) for s in ([site] if site else ut.SITES)}
        where = [(k, x) for k, (_t, x) in now.items()]
        if site:                         # 现在走的排第一; 组也算进来(它选中的那个成员), 其余出口随后
            where += [(key, x) for x in (_unlock_exit(c, t)[1] for t in concrete_tags(c)) if (key, x) not in where]
        got = ut.run(where, live)
    except Exception as e:  # noqa: BLE001        # 不打印异常正文: 可能带节点信息
        return f"测试未完成({type(e).__name__})：内核未运行，或临时内核无法启动。请先运行「自检」。", RULE_BACK
    at = (_bj("%m-%d"), _bj("%H:%M"))
    for (k, x), v in got.items():
        _unlock_last[_unlock_key(c, k, x)] = v + at
    if not site:
        return _unlock_home()
    name = {_unlock_exit(c, t)[1]: t for t in concrete_tags(c)}
    lines = [f"{name.get(x, x)}: {_unlock_line(got[(k, x)])}" + ("(当前出口)" if i == 0 else "")
             for i, (k, x) in enumerate(where)]
    rows = [[{"text": "重新测试", "callback_data": "ulk:" + key}]]
    if site[3]:
        rows[0].append({"text": "设置出口", "callback_data": "appk:" + site[3]})
    rows.append([{"text": "返回解锁测试", "callback_data": "ulk"}])
    return f"{site[5]} <b>{site[1]}</b> 在各出口上:\n" + "\n".join(lines) + f"\n\n测试时间 {at[1]}。", {"inline_keyboard": rows}


def refresh_rulesets():
    """重下全部规则集并**整批**原子提交。返回 (成功刷新数, 失败项列表)。

    语义(5.1 定死, 与用户可见行为一致):
      · 下载与解析发生在**候选阶段** —— 拿不到的源不进候选, 它的旧文件原样留着继续用;
      · 所有下载成功的规则集作为**一个集合**提交: 其中任一校验/落盘/内核应用失败, 整批回滚,
        一个都不换(不会出现"换了一半")；
      · 成功时事务状态就是 COMMITTED, 未更新的源写进 warnings 如实告知 —— 不新增
        "带警告的提交"这种中间状态;
      · **零成功不提交**: 一个源都没下来时直接返回, 不空跑一笔事务, 更不谎报"已更新"。
    """
    m = _rs_meta()
    if not m:
        return 0, []
    files, failed, n = {}, [], 0
    blobs = {}                 # 本批下下来的候选内容: 劫持表按它算, 不按磁盘上的旧档
    tmpd = tempfile.mkdtemp(prefix="pdgrs-cand.")
    try:
        for name, info in m.items():
            # 兼容早期缺 format/path 的旧条目(按 name 回填, 否则刷新会 KeyError)
            info.setdefault("format", "binary" if str(info.get("path", "")).endswith(".srs") else "source")
            info.setdefault("path", os.path.join(RS_DIR, name + (".srs" if info["format"] == "binary" else ".json")))
            leaf = os.path.basename(info["path"])
            if leaf.endswith(".srs"):
                # sing-box 二进制规则集: mihomo 读不了, 早已在入口被拒。老机器上残留的这种
                # 条目不刷新也不删 —— doctor 会点名让用户换掉。
                failed.append("%s（不支持 .srs，未更新）" % (info.get("label") or name))
                continue
            try:
                if info["format"] in ("binary", "mrs"):
                    data = _fetch_bytes(info["url"])
                    if not data:
                        raise ValueError("空响应")
                    if info["format"] == "mrs" and info.get("behavior") not in MRS_BEHAVIORS:
                        bh = mrs_behavior(data)
                        if bh:
                            info["behavior"] = bh
                else:
                    tmp = os.path.join(tmpd, leaf)
                    info["count"] = _build_source(info["url"], tmp)[0]
                    with open(tmp, "rb") as f:
                        data = f.read()
                files["ruleset:" + leaf] = data
                blobs[name] = data
                n += 1
            except Exception as e:  # noqa: BLE001
                failed.append("%s(%s: %s)" % (info.get("label") or name, type(e).__name__, e))
        if n == 0:
            return 0, failed
        files["rs_meta"] = json.dumps(m, ensure_ascii=False, indent=2).encode("utf-8")
        hj, undrivable = _ruleset_hijack_file(m, blobs)
        files.update(hj)                           # 派生劫持表与规则集同一笔提交
        # .mrs 派生不了要说, 但**不能算进 failed**: 那个列表的语义是"这些源没刷新成功",
        # 而它们其实刷新得好好的。混进去会让定时任务(scheduled-update.sh 按 failed 退出)
        # 在任何装了 .mrs 规则集的机器上**每次都报失败**。只进事务 warnings。
        warns = list(failed)
        if undrivable:
            warns.append("无法读取域名，未能生成劫持表(gfw 模式下不会命中): "
                         + "、".join(str(x) for x in undrivable[:4]))
        # model 不变, 但仍走一遍派生渲染: 规则集进不了 mihomo 运行配置(dropped)这类问题要在
        # **候选阶段**就被挡下, 与 _mihomo_derive 同一判据; 文件真坏则由重启观察期兜住。
        ok, msg = tx_apply("rulesets_refresh", model_mod=lambda c: None, files=files,
                           services=("mihomo",), warnings=warns)
        if not ok:
            return 0, failed + ["本次全部未更新，继续使用上一份有效文件: " + msg]
        return n, failed
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


# ── 测出口 (端到端延迟, clash_api; TCP 兜底) ──
def _test_exits_tcp(c):
    obs = proxy_outbounds(c)
    if not obs:
        return "(无代理出口)"
    lines = []
    for o in obs:
        host = o.get("server"); port = int(o.get("server_port", 0) or 0)
        try:
            t0 = time.monotonic()
            with socket.create_connection((host, port), timeout=5):
                ms = int((time.monotonic() - t0) * 1000)
            lines.append(f"✅ <b>{o['tag']}</b>  {ms}ms  ({o['type']} {host}:{port})")
        except Exception:  # noqa: BLE001
            lines.append(f"❌ <b>{o['tag']}</b>  不通  ({host}:{port})")
    return "各出口延迟（本机连接落地服务器）:\n" + "\n".join(lines)

def test_exits():
    c = load()
    if not clash_up():
        return _test_exits_tcp(c)
    tags = concrete_tags(c)   # 只测具体出口(代理+jp直出); urltest 组的 clash 延迟接口偶尔抽风, 不测它
    if not tags:
        return "(无出口)"
    # mihomo: direct 出口(如 jp)被 sb2mihomo 映射成内建 DIRECT, clash 里没有该 tag 名 → 查 DIRECT。
    direct_set = ({o["tag"] for o in c["outbounds"] if o.get("type") == "direct"}
                  if _core_backend() == "mihomo" else set())
    lines = []
    for t in tags:
        q = urllib.parse.quote("DIRECT" if t in direct_set else t, safe="")
        try:
            d = clash_get(f"/proxies/{q}/delay?timeout=5000&url=" + urllib.parse.quote(DELAY_URL))
            lines.append(f"✅ <b>{t}</b>  {d['delay']}ms")
        except urllib.error.HTTPError:
            lines.append(f"❌ <b>{t}</b>  超时/不通")
        except Exception:  # noqa: BLE001
            lines.append(f"❌ <b>{t}</b>  不通")
    return "各出口延迟（经该出口访问测试网站）:\n" + "\n".join(lines)

# ── 流量统计 (clash_api) ──
def _fmt_bytes(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return (f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}")
        n /= 1024
    return f"{n:.1f}PB"

def _vnstat():
    """网卡真实累计(vnstat, 重启/重启动不丢): 今日/本月/累计 ↓rx ↑tx。"""
    try:
        f = sh(["vnstat", "--oneline"]).stdout.strip().split(";")
        if len(f) >= 15:
            return (f"今日 ↓{f[3]} ↑{f[4]}\n本月 ↓{f[8]} ↑{f[9]}\n累计 ↓{f[12]} ↑{f[13]}")
    except Exception:  # noqa: BLE001
        pass
    return ""

def traffic_text():
    parts = []
    # 代理流量: clash_api —— 当前连接 + 内核启动以来经代理的流量, 内核重启后清零
    if clash_up():
        try:
            d = clash_get("/connections")
            conns = d.get("connections") or []
            cnt, up, dn = Counter(), Counter(), Counter()
            for cn in conns:
                tag = (cn.get("chains") or ["?"])[0]
                cnt[tag] += 1; up[tag] += cn.get("upload", 0); dn[tag] += cn.get("download", 0)
            lines = [f"• <b>{t}</b>: {cnt[t]}条 ↓{_fmt_bytes(dn[t])} ↑{_fmt_bytes(up[t])}"
                     for t, _ in cnt.most_common()]
            parts.append("📈 <b>代理流量(内核重启后清零)</b>\n"
                         f"累计 ↓{_fmt_bytes(d.get('downloadTotal'))} ↑{_fmt_bytes(d.get('uploadTotal'))}\n"
                         f"活跃连接 {len(conns)}" + ("\n" + "\n".join(lines) if lines else ""))
        except Exception as e:  # noqa: BLE001
            parts.append(f"代理流量读取失败: {e}")
    v = _vnstat()
    parts.append("📊 <b>整机流量(网卡统计)</b>\n" + v if v
                 else "📊 整机流量: 暂无统计数据")
    return "\n\n".join(parts)

# ── 现在连着什么 / 实时日志(都是现问本机的内核: 不落盘, 不改配置) ──
TRAFFIC_KB = {"inline_keyboard": [[{"text": "🔌 活跃连接", "callback_data": "conn"},
                                   {"text": "📜 实时日志", "callback_data": "klog"}]] + _back_rows(BACK)}
LIVE_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回流量", "callback_data": "traffic"}],
                                 [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
CONN_SHOW = 12                   # 一页最多列几个网站 / 几条连接
KLOG_SECS, KLOG_EVERY, KLOG_SHOW = 30, 5, 15
LIVE_HIDE = 600                  # 页面上有网站名: 这么久没人再点, 就把正文收起来
_SLD = {"com", "co", "net", "org", "gov", "edu", "ac", "ne", "or", "go"}
_RULE_KIND = {"Domain": "域名规则", "DomainSuffix": "域名规则", "DomainKeyword": "域名规则",
              "DomainRegex": "域名规则", "Match": "默认出口", "IPCIDR": "网段规则"}


def _site(host):
    """同一个网站的各个域名合成一行: 取最后两段, co.jp 这类后缀取三段。IP 原样。"""
    p = host.lower().rstrip(".").split(".")
    if ":" in host or p[-1].isdigit() or len(p) < 3:
        return ".".join(p)
    return ".".join(p[-3:] if len(p[-1]) == 2 and p[-2] in _SLD else p[-2:])


def _live_names():
    """(直出的显示名, {规则集: 显示名})。内核里直出一律叫 DIRECT, 页面上写回出口名。"""
    direct = [o["tag"] for o in load()["outbounds"] if o.get("type") == "direct"]
    names = {k: v.get("label") or k for k, v in _rs_meta().items()}
    names.update({k: next(a[1] for a in APPS if a[0] == v) for k, v in _APP_RS.items()})
    return direct[0] if len(direct) == 1 else "直出", names


def _live_via(chain, direct):
    """chain: 组在前、节点在后。写成 组(节点); 只有节点就写节点。"""
    n = [{"DIRECT": direct, "REJECT": "已拦截"}.get(x, x) for x in chain] or ["?"]
    return n[0] if len(n) == 1 else f"{n[0]}({n[-1]})"


def _live_rule(kind, payload, names):
    return names.get(payload, payload) if kind == "RuleSet" else _RULE_KIND.get(kind, kind or "默认出口")


def _live_hide_later(chat, mid):
    """用户看完直接关掉聊天的话, 网站名会一直留在记录里。到点没人再点过这条消息, 就收起来。"""
    ver = _intent_now(chat, mid)[0]

    def go():
        if _intent_now(chat, mid)[0] == ver:
            edit_only(chat, mid, "内容已收起，如需查看请重新打开。", TRAFFIC_KB)
    t = threading.Timer(LIVE_HIDE, go)
    t.daemon = True
    t.start()


def _conn_groups():
    """[((网站, 去向), [连接…])], 刚连上的在前。"""
    direct, _ = _live_names()
    g = {}
    for x in clash_get("/connections").get("connections") or []:
        m = x.get("metadata") or {}
        site = "Telegram" if m.get("inboundName") == TG_INBOUND else _site(m.get("host") or m.get("destinationIP") or "?")
        g.setdefault((site, _live_via((x.get("chains") or [])[::-1], direct)), []).append(x)
    for v in g.values():
        v.sort(key=lambda x: x.get("start") or "", reverse=True)
    return sorted(g.items(), key=lambda kv: kv[1][0].get("start") or "", reverse=True)


def _conn_key(k):
    """按钮里放不下长域名, 放摘要; 点的那一刻重新对现在的连接, 对不上就说没有了。"""
    return hashlib.sha256("|".join(k).encode()).hexdigest()[:12]


def _conn_down(v):
    return f"↓{_fmt_bytes(sum(x.get('download') or 0 for x in v))}"


def _conn_age(start):
    try:                                             # 小数秒的位数不固定, 去掉再解析
        s = time.time() - datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", start).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return ""
    return f"{int(s)} 秒" if s < 60 else f"{int(s / 60)} 分钟" if s < 3600 else f"{s / 3600:.0f} 小时"


def _conn_home(head=""):
    gs = _conn_groups()
    lines = [f"{html.escape(s)} → {html.escape(via)} · {len(v)} 条 · {_conn_down(v)}" for (s, via), v in gs[:CONN_SHOW]]
    if len(gs) > CONN_SHOW:
        lines.append(f"……另有 {len(gs) - CONN_SHOW} 个未列出")
    seen = Counter(k[0] for k, _ in gs)              # 同一个网站走两个出口时, 按钮上也写出口
    btns = [{"text": (k[0] if seen[k[0]] == 1 else f"{k[0]} · {k[1]}")[:40], "callback_data": "conn:s:" + _conn_key(k)}
            for k, _ in gs[:CONN_SHOW]]
    rows = [[{"text": "🔄 刷新", "callback_data": "conn"}] + ([{"text": "全部断开", "callback_data": "conn:all"}] if gs else [])]
    rows += [btns[i:i + 2] for i in range(0, len(btns), 2)] + _back_rows(LIVE_BACK)
    return (head + "🔌 <b>活跃连接</b>\n" + ("\n".join(lines) or "当前没有经过网关的连接。")
            + "\n\n按建立时间倒序排列，点击名称可查看明细或断开。\n国内网站由手机直连，不经过网关，不在此列出。", {"inline_keyboard": rows})


def _conn_site(key, head=""):
    hit = next(((k, v) for k, v in _conn_groups() if _conn_key(k) == key), None)
    if not hit:
        return _conn_home(head or "该目标当前没有连接。\n\n")
    (site, via), v = hit
    names = _live_names()[1]
    lines, cut = [], []
    for i, x in enumerate(v[:CONN_SHOW], 1):
        m = x.get("metadata") or {}
        rule = "" if site == "Telegram" else f" · {_live_rule(x.get('rule'), x.get('rulePayload'), names)}"
        lines.append(f"{i}. {html.escape((m.get('host') or m.get('destinationIP') or '?') + rule)} · {_conn_age(x.get('start'))} · {_conn_down([x])}")
        cut.append({"text": f"断开 {i}", "callback_data": "conn:x:" + x["id"]})
    if len(v) > CONN_SHOW:
        lines.append(f"……另有 {len(v) - CONN_SHOW} 条未列出")
    rows = [[{"text": f"断开全部 {len(v)} 条", "callback_data": "conn:k:" + key}, {"text": "🔄 刷新", "callback_data": "conn:s:" + key}]]
    rows += [cut[i:i + 4] for i in range(0, len(cut), 4)] if len(v) > 1 else []
    rows += [[{"text": "⬅️ 返回列表", "callback_data": "conn"}]] + _back_rows(LIVE_BACK)[1:]
    return (head + f"<b>{html.escape(site)}</b> → {html.escape(via)}\n" + "\n".join(lines)
            + "\n\n断开后 App 通常会自动重连，并按当前规则选择出口。", {"inline_keyboard": rows})


def conn_page(act=""):
    """act: "" 列表; s:键 一个网站; x:连接号 断一条; k:键 断一个网站; all / all! 全部断开的确认与执行。"""
    try:
        op, _, arg = act.partition(":")
        if op == "s":
            return _conn_site(arg)
        if op == "x":
            hit = next((k for k, v in _conn_groups() if any(x["id"] == arg for x in v)), None)
            if hit:
                clash_del("/connections/" + urllib.parse.quote(arg, safe=""))
            return _conn_site(_conn_key(hit) if hit else "", "✅ 已断开 1 条连接。\n\n" if hit else "该连接已结束。\n\n")
        if op == "k":
            k, v = next(((k, v) for k, v in _conn_groups() if _conn_key(k) == arg), (None, []))
            for x in v:
                clash_del("/connections/" + urllib.parse.quote(x["id"], safe=""))
            return _conn_home(f"✅ 已断开 {html.escape(k[0])} 的 {len(v)} 条连接。\n\n" if k else "该目标当前没有连接。\n\n")
        if op == "all":
            n = sum(len(v) for _, v in _conn_groups())
            return (f"当前有 {n} 条连接，是否全部断开？\nApp 通常会自动重连，正在进行的下载、视频和通话会短暂中断。",
                    {"inline_keyboard": [[{"text": "全部断开", "callback_data": "conn:all!"}, {"text": "取消", "callback_data": "conn"}]]
                     + _back_rows(LIVE_BACK)[1:]})
        if op == "all!":
            n = sum(len(v) for _, v in _conn_groups())
            clash_del("/connections")
            return _conn_home(f"✅ 已断开 {n} 条连接。\n\n")
        return _conn_home()
    except Exception as e:  # noqa: BLE001           # 不打印异常正文
        return f"无法连接内核({type(e).__name__})：可能未运行或正在重启，请先运行「自检」。", LIVE_BACK


_KLOG_OK = re.compile(r"^\[(?:TCP|UDP)\] .+? --> (\S+) (?:match (\w+)(?:\((.*)\))? |doesn't match any rule )?using (.+)$")
_KLOG_BAD = re.compile(r"^\[(?:TCP|UDP)\] dial (.+?)(?: \(match (\w+)/(.*?)\))? \S+(?:\(.*?\))? --> (\S+) error: (.*)$")
# 失败的原文里有节点的地址, 不能发到聊天里: 只认得出的原因写成人话, 认不出的只说「其它错误」
_KLOG_WHY = (("refused", "连接被拒绝"), ("timeout", "超时"), ("deadline exceeded", "超时"), ("find ip", "域名解析失败"),
             ("resolve", "域名解析失败"), ("reset", "被对端断开"), ("EOF", "被对端断开"), ("unreachable", "网络不通"), ("no route", "网络不通"))
_klog_run = {}                   # chat → 正在听的那一次; 换了就让上一次自己停


def _klog_add(buf, line, at, direct, names):
    """内核的一行 → 记进 buf。重试会把同一句刷很多遍, 同样的合成一行计数。"""
    try:
        s = json.loads(line)["payload"]
        ok, bad = _KLOG_OK.match(s), _KLOG_BAD.match(s)
    except (ValueError, KeyError, TypeError):    # 不是内核的日志行
        return
    if not (ok or bad):
        return
    if ok:
        dst, kind, payload, via = ok.groups()
        why = ""
    else:
        via, kind, payload, dst, err = bad.groups()
        why = next((t for k, t in _KLOG_WHY if k in err), "其它错误")
    g = re.match(r"^(.*)\[(.*)\]$", via)
    via = _live_via([g.group(1), g.group(2)] if ok and g else [via], direct)
    host = "Telegram" if kind == "InName" else dst.rpartition(":")[0].strip("[]")
    k = (host, via, "" if kind == "InName" else _live_rule(kind, payload, names), why)
    n = buf.pop(k, (0, 0))[1]
    buf[k] = (at, n + 1)                             # 重新放到最后: 最新的在下面
    while len(buf) > 200:
        buf.pop(next(iter(buf)))


def _klog_page(buf, left=None):
    lines = []
    for (host, via, rule, why), (at, n) in list(buf.items())[-KLOG_SHOW:]:
        lines.append(f"{at} {'❌ ' if why else ''}{html.escape(host)} → {html.escape(via)}" + (f" · {html.escape(rule)}" if rule else "")
                     + (f" · {why}" if why else "") + (f" ×{n}" if n > 1 else ""))
    if len(buf) > KLOG_SHOW:
        lines.insert(0, f"……较早的 {len(buf) - KLOG_SHOW} 项未列出")
    body = "\n".join(lines) or ("暂无新连接，请在手机上打开任意 App。" if left is not None else "期间没有新连接。")
    first = {"text": "⏹ 停止", "callback_data": "klog:stop"} if left is not None else {"text": f"继续 {KLOG_SECS} 秒", "callback_data": "klog"}
    return (f"📜 <b>实时日志</b> · {f'剩余 {left} 秒' if left is not None else '已停止'}\n" + body
            + "\n\n仅显示新建的连接，已有连接请查看「活跃连接」。时间为北京时间。", {"inline_keyboard": [[first]] + _back_rows(LIVE_BACK)})


def _klog_open():
    """内核的日志是一条不会结束的回应。用 HTTP/1.0 收: 不分块, 一行一条, 随时能停。"""
    u = urllib.parse.urlsplit(CLASH); sec = _clash_secret()
    s = socket.create_connection((u.hostname, u.port), timeout=5)
    s.sendall(("GET /logs?level=info HTTP/1.0\r\nHost: " + u.netloc + "\r\n"
               + (f"Authorization: Bearer {sec}\r\n" if sec else "") + "\r\n").encode())
    return s


def _klog_watch(chat, mid, ver, me):
    """听 KLOG_SECS 秒, 每 KLOG_EVERY 秒改一次消息。用户点了别的就停, 不把日志盖到他正看的页面上。"""
    def mine():
        return _klog_run.get(chat) is me and _intent_now(chat, mid)[0] == ver

    def show(page):
        if mine():
            edit_only(chat, mid, *page)
            if _intent_now(chat, mid)[0] != ver:     # 改的途中用户点了别的: 把他那页补回来
                _upd_repaint(chat, mid, time.monotonic() + 20)
    end = time.monotonic() + KLOG_SECS
    nxt = time.monotonic() + KLOG_EVERY
    try:
        direct, names = _live_names()
        with contextlib.closing(_klog_open()) as s:
            part, head = b"", True
            while mine() and time.monotonic() < end:
                s.settimeout(max(0.05, min(1, end - time.monotonic())))
                try:
                    d = s.recv(65536)
                    if not d:
                        raise ConnectionError("closed")
                except socket.timeout:       # 3.9 上它还不是 TimeoutError
                    d = b""
                part += d
                if head and b"\r\n\r\n" in part:
                    if b" 200 " not in part[:part.index(b"\r\n")]:
                        raise ConnectionError("refused")
                    part, head = part.split(b"\r\n\r\n", 1)[1], False
                if not head:
                    *full, part = part.split(b"\n")
                    for x in full:
                        _klog_add(me["buf"], x, _bj("%H:%M:%S"), direct, names)
                if time.monotonic() >= nxt and time.monotonic() < end - 1:
                    nxt += KLOG_EVERY
                    show(_klog_page(me["buf"], int(end - time.monotonic())))
        show(_klog_page(me["buf"]))
    except Exception as e:  # noqa: BLE001           # 不打印异常正文
        text, kb = _klog_page(me["buf"])
        show((f"与内核的连接已断开({type(e).__name__})：可能未运行或正在重启。\n\n" + text, kb))
    finally:
        if _klog_run.get(chat) is me:
            _klog_run.pop(chat, None)


def klog_start(chat, mid):
    me = {"buf": {}}
    _klog_run[chat] = me
    edit(chat, mid, *_klog_page(me["buf"], KLOG_SECS))
    _live_hide_later(chat, mid)
    _EXEC.submit(_klog_watch, chat, mid, _intent_now(chat, mid)[0], me)


def klog_stop(chat, mid):
    me = _klog_run.pop(chat, None) or {"buf": {}}
    edit(chat, mid, *_klog_page(me["buf"]))
    _live_hide_later(chat, mid)


def doctor_text():
    """跑共用检查库(checks.ALL), 和 `pdg doctor` 同一套, 在手机上一键自检。"""
    try:
        import checks
        results = checks.run()
    except Exception as e:  # noqa: BLE001
        return f"🩺 自检失败: {_esc(str(e))}"
    icon = {"ok": "🟢", "warn": "🟡", "fail": "🔴"}
    nf = sum(1 for l, _, _ in results if l == "fail")
    nw = sum(1 for l, _, _ in results if l == "warn")
    head = "🔴 有问题" if nf else ("🟡 有警告" if nw else "🟢 全部正常")
    # 说明是纯文本(命令行和告警也用同一份), 里面会有 <内网段>、<id> 这样的字样。不转义的话 Telegram 不认整页格式,
    # 退回纯文本后满屏都是 <b> 标记。
    lines = [f"{icon.get(l, '⚪️')} <b>{lb}</b>: {_esc(d)}" for l, lb, d in results]
    tip = "\n\n排查方法见 docs/TROUBLESHOOTING-PLAYBOOK.md" if (nf or nw) else ""
    return (f"🩺 <b>自检</b> — {head}  ({nf} 失败 / {nw} 警告 / 共 {len(results)})\n\n"
            + "\n".join(lines) + tip)

# ── 更新(检查 → 确认 → 后台执行)──
PDG_REPO = "/opt/privdns-gateway"

def _esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

# 一次检查的**总时限**。以前每个 git 步骤各自拿一份完整超时(fetch 120 + unshallow 180 +
# 后面若干个 60), 最坏情况能把一次"检查更新"拖到十分钟以上, 而用户只看到"检查更新中…"。
# 现在全链路共用一个截止时间, 后续步骤只拿**剩余**预算。
UPD_CHECK_BUDGET = 150.0
# fetch 是唯一可能真的很慢的一步, 给它一个上限, 免得它把后面几步的预算吃光而"卡在最后一格"。
UPD_FETCH_CAP = 90.0
# 整条消息的字符预算。Telegram 文本上限是 4096, 这里留出余量: 键盘、实体、以及极端情况下
# HTML 转义把 1 个字符变成 6 个(&quot;)。**预算覆盖整条消息**, 不是只覆盖提交列表那一段。
UPD_TG_LIMIT = 4096
UPD_MSG_BUDGET = 3500
# 单条提交标题的展示上限(按码点截, 截完再转义 —— 绝不切开 HTML 实体或标签)。
UPD_LINE_MAX = 110


class _UpdCheckTimeout(Exception):
    """整次检查超出总时限。单独成类, 好和"某一步 git 超时"区分开。"""


def _upd_left(deadline, cap=None):
    """还剩多少秒。已经超了就抛 —— 后续步骤不再重新获得完整等待时长。"""
    left = deadline - time.monotonic()
    if left <= 0:
        raise _UpdCheckTimeout()
    return min(left, cap) if cap else left


def _git(*args, t=60):
    """跑一条 git; 超时按**本次自己创建的进程组**收干净。

    为什么不能只 kill 父进程: `git fetch` 会派生 git-remote-https 这类助手, 父进程被杀之后
    助手还连着网络、还攥着我们这一端的管道 —— 于是 communicate() 继续等, "超时"并没有真正结束。
    start_new_session=True 让这一次调用独占一个进程组, killpg 打到的**只可能是本次启动的进程**;
    不按进程名做宽匹配, 不会碰到别的检查、真实升级或用户自己的 git。
    """
    p = subprocess.Popen(["git", "-C", PDG_REPO, *args],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, start_new_session=True)
    try:
        out, err = p.communicate(timeout=t)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            p.kill()
        try:
            out, err = p.communicate(timeout=10)     # 收尸并把管道读干净, 不留 FD
        except subprocess.TimeoutExpired:            # 连尸体都收不掉: 如实抛, 不假装收干净了
            out, err = "", ""
        raise subprocess.TimeoutExpired(cmd=["git", *args], timeout=t, output=out, stderr=err)
    return subprocess.CompletedProcess(p.args, p.returncode, out, err)


def _fetch_release_tags(deadline=None):
    """拉发布 tag。deadline 给了就按**剩余预算**分配, 不再每步重新计时。"""
    def _t(cap):
        return cap if deadline is None else _upd_left(deadline, cap)
    r = _git("fetch", "-q", "--tags", "origin", "main", t=_t(UPD_FETCH_CAP))
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "git fetch 失败").strip()
    # 这一步以前只看 stdout 是不是 "true": 非零返回、空输出、乱码一律被当成"非浅仓库"
    # 继续往下走, 于是浅仓库上 tag 不全, 却照样能报 🟢。按它自己的契约判: rc 必须为 0,
    # 输出必须恰好是 true/false, 否则判不出来 —— 判不出来就说判不出来。
    shallow = _git("rev-parse", "--is-shallow-repository", t=_t(20))
    _sv = shallow.stdout.strip()
    if shallow.returncode != 0 or _sv not in ("true", "false"):
        return False, "无法判定仓库是否为浅克隆(git rev-parse 返回 %d)" % shallow.returncode
    if _sv == "true":
        r = _git("fetch", "-q", "--unshallow", "--tags", "origin", "main", t=_t(UPD_FETCH_CAP))
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or "git fetch --unshallow 失败").strip()
    return True, ""


def _upd_repo_slug(deadline=None):
    """从 origin 推出 owner/repo, 只接受 github.com, 并**丢掉任何 userinfo**。

    远端 URL 里可能带 token(https://x-access-token:***@github.com/…), 那东西一个字都不能进
    用户消息。推不出来就不给链接 —— 少一个链接可以, 泄凭据不行。

    这是**可选信息**: 只花剩余预算里的一小段(不另拿一份独立超时), 拿不到就不给链接,
    绝不为了补一个链接把整次检查拖过期限。
    """
    try:
        cap = 5 if deadline is None else min(5, max(0.0, deadline - time.monotonic()))
        if cap <= 0:
            return None
        u = _git("config", "--get", "remote.origin.url", t=cap).stdout.strip()
    except Exception:  # noqa: BLE001
        return None
    m = re.match(r"^(?:https://|ssh://git@|git@)(?:[^@/]*@)?github\.com[:/]"
                 r"([A-Za-z0-9._-]{1,64})/([A-Za-z0-9._-]{1,64}?)(?:\.git)?$", u)
    return "%s/%s" % (m.group(1), m.group(2)) if m else None


def _upd_clip(line):
    """把一条提交标题裁到展示上限。**先裁明文再转义** —— 于是永远不会切出半个 HTML 实体。
    按码点裁: 中文/emoji 都算一个, 不会把一个字符劈成半个字节。"""
    line = line.replace("\r", "").strip()
    return line if len(line) <= UPD_LINE_MAX else line[:UPD_LINE_MAX - 1] + "…"


def _upd_render(cur, tgt, lines, slug):
    """在**整条消息**的字符预算内渲染。总数独立于展示条数: 截断的是展示, 不是计数。"""
    total = len(lines)
    head = ("🔄 有新发布 <b>%s</b>(当前 <code>%s</code>,共 <b>%d</b> 个提交):\n"
            % (_esc(tgt), _esc(cur), total))
    links = ""
    if slug:
        links = ('\n📄 <a href="https://github.com/%s/releases/tag/%s">%s 发布说明</a>'
                 ' · <a href="https://github.com/%s/compare/%s...%s">完整提交比较</a>\n'
                 % (slug, urllib.parse.quote(tgt, safe=""), _esc(tgt),
                    slug, urllib.parse.quote(cur, safe=""), urllib.parse.quote(tgt, safe="")))
    tail = ("确认后将在后台更新到 %s，约需 30–60 秒，期间 Bot 会自动重启。\n"
            "更新时会一并安装该版本指定的内核。" % _esc(tgt))

    def assemble(shown, omitted):
        body = ""
        if shown:
            note = ("\n… 另有 <b>%d</b> 条未在此显示(见上面的完整提交比较)" % omitted) if omitted else ""
            body = "<pre>%s</pre>%s\n" % ("\n".join(shown), note)
        return head + body + links + tail

    esc = [_esc(_upd_clip(x)) for x in lines]
    shown = []
    for i, e in enumerate(esc):
        cand = shown + [e]
        if len(assemble(cand, total - len(cand))) > UPD_MSG_BUDGET:
            break
        shown = cand
    msg = assemble(shown, total - len(shown))
    if len(msg) > UPD_MSG_BUDGET:            # 连零条提交都放不下(极端长的 tag/版本串)
        msg = head + links + tail
    return msg


def update_check(budget=None):
    """检查是否有更新的发布 tag(只跟 tag, 不拉 main 中间提交)。返回 (有更新?, 文本)。

    三条契约, 都是这一版补的:
      · **整条链路**都在 try 里 —— 以前只包到 `tag -l`, 后面的 rev-parse / merge-base / log
        一旦超时就把异常抛给调用方, 回调拿不到终态, 页面永远停在"检查更新中…";
      · **判不出来就说判不出来**。任何一步非零返回、输出为空、或超时, 一律 ❌, 不退回 🟢;
      · **不回显可能含凭据的东西**: git 的 stderr 里可能有远端 URL(带 token), 所以只报
        "第几步失败 + 返回码/异常类名", 不带命令行、不带环境、不带异常正文。
    """
    deadline = time.monotonic() + (UPD_CHECK_BUDGET if budget is None else budget)

    def g(*args, cap=30):
        return _git(*args, t=_upd_left(deadline, cap))

    try:
        ok, err = _fetch_release_tags(deadline)
        if not ok:
            # err 来自 git stderr, 可能含远端 URL → 只说哪一步坏了, 不带正文
            print("upd check fetch failed", (err or "")[:0], flush=True)
            return False, "❌ 检查更新失败: 无法获取版本列表，请稍后重试。"

        r = g("describe", "--tags", "--always")
        cur = r.stdout.strip()
        if r.returncode != 0 or not cur:
            return False, "❌ 检查更新失败: 无法读取当前版本(git describe 返回 %d)。" % r.returncode

        r = g("tag", "-l", "v*", "--sort=-v:refname")
        if r.returncode != 0:
            return False, "❌ 检查更新失败: 无法读取发布 tag 列表(git tag 返回 %d)。" % r.returncode
        tags = r.stdout.split()
        if not tags:
            # 一条发布 tag 都没读到 —— 那就**判不出**最新是哪一版。以前这里报 🟢, 但绿色
            # 读起来就是"你已经最新了", 而实际情况是我们根本不知道最新是什么。
            return False, "❌ 检查更新失败: 未读取到任何发布 tag(v*)，本次无法判断是否有新版本。"
        tgt = tags[0]

        r = g("rev-parse", "HEAD")
        head = r.stdout.strip()
        if r.returncode != 0 or not head:
            return False, "❌ 检查更新失败: 无法读取当前提交(git rev-parse 返回 %d)。" % r.returncode

        r = g("rev-parse", tgt + "^{commit}")
        tcommit = r.stdout.strip()
        if r.returncode != 0 or not tcommit:
            return False, ("❌ 检查更新失败: 无法读取 %s 对应的提交(git rev-parse 返回 %d)。"
                           % (_esc(tgt), r.returncode))
        if head == tcommit:
            return False, "🟢 已是最新发布 <b>%s</b>。" % _esc(tgt)

        # merge-base --is-ancestor 是**三态**: 0=HEAD 是 tgt 的祖先(确实有更新)、
        # 1=不是祖先(已是最新)、其它=git 自己出错。三者必须分开 —— 把"出错"并进"已是最新"
        # 就是拿故障冒充绿色。这三个分支有 tests/test-release-flow.sh 的静态守卫盯着。
        mb = g("merge-base", "--is-ancestor", "HEAD", tgt)
        if mb.returncode == 0:
            pass
        elif mb.returncode == 1:
            return False, ("🟢 已是最新(当前 <code>%s</code> 不落后于最新发布 %s)。"
                           % (_esc(cur), _esc(tgt)))
        else:
            return False, ("❌ 检查更新失败: 无法比较版本(git merge-base 返回 %d)，请稍后重试。"
                           % mb.returncode)

        r = g("log", "--oneline", "HEAD.." + tgt, cap=60)
        if r.returncode != 0:
            return False, "❌ 检查更新失败: 无法读取提交列表(git log 返回 %d)。" % r.returncode
        lines = [x for x in r.stdout.splitlines() if x.strip()]
        if not lines:
            # 前面已判定 HEAD 落后于 tgt, 这里却一条提交都没有 —— 自相矛盾, 不猜
            return False, "❌ 检查更新失败: 版本信息不一致，请稍后重试。"
        return True, _upd_render(cur, tgt, lines, _upd_repo_slug(deadline))
    except _UpdCheckTimeout:
        return False, ("❌ 检查更新超过 %d 秒仍未完成，请稍后重试。"
                       % int(UPD_CHECK_BUDGET if budget is None else budget))
    except subprocess.TimeoutExpired:
        return False, "❌ 检查更新失败: 操作超时，请稍后重试。"
    except Exception as e:  # noqa: BLE001   # 不带异常正文(可能含远端 URL/凭据)
        return False, "❌ 检查更新失败(%s)，请稍后重试。" % type(e).__name__

# ── 检查更新: 受理 → 排队 → 执行 → 投递, 全程有界、写入有序、归属可作废 ────────
# 六条来之不易的性质(每条都有确定性复现与撤销负控):
#   1. **投递也在期限内**。post/edit_only 接受 deadline: 每次传输的 socket 超时取剩余,
#      期限到了就不再回退重试。以前恒用 70s 且必重连一次 —— 两个 emit 能发 8 次传输、560 秒。
#   2. **排队过期不等空闲 worker**。一个共用的收割线程按期限裁决, 取消待执行的 Future、
#      释放名额; 迟到才启动的旧任务看到 cancelled 就直接返回, 不跑 git、不发进度。
#   3. **身份与写入权分开**。job 是稳定身份(清理按它匹配), write token 可被导航作废 ——
#      作废写入权不等于丢掉清理自己的资格。
#   4. **拒绝通知同样有归属与期限**: FULL / SUBMIT_FAIL 也建一条 notice 会话, 能被作废。
#   5. **反馈不新开线程**: 一个有界的通知执行器 + 按消息合并的待发表, 连点 20 次也只有
#      一份在途工作。主轮询不等网络、不等投递锁。
#   6. **补绘服从最新意图**: 用用户意图版本(只有主轮询线程的写入才算意图), 不再靠"最近两条
#      成功写入"猜; 补绘自己也受版本、归属与期限约束, 尝试次数有界。
UPD_PHASE = {"progress": 1, "busy": 2, "notice": 2, "final": 3, "repaint": 4}
UPD_MAX_INFLIGHT = 8               # 全局准入上限(独立于线程数)
UPD_MIN_RUN_BUDGET = 20.0          # worker 开跑时剩余不足这个数就直接给终态
UPD_DELIVER_BUDGET = 40.0          # 投递 + 补绘 + 收尾的固定预算
UPD_NOTICE_BUDGET = 20.0           # 拒绝/忙 通知自己的期限
UPD_REPAINT_MAX = 3                # 补绘尝试次数上限
UPD_REAP_TICK = 1.0                # 收割线程的轮询间隔

_upd_lock = threading.Lock()
_upd_sess: dict = {}       # (chat, mid) -> 会话
_upd_inflight: dict = {}   # chat -> job(稳定身份)
_upd_jobs: dict = {}       # job -> (chat, mid)
# 通知: 一个有界执行器 + 按消息合并的待发表 —— 连点多少次都只有一份在途工作。
_upd_notify_exec = concurrent.futures.ThreadPoolExecutor(max_workers=2,
                                                         thread_name_prefix="pdg-updnote")
_upd_notify_pending: dict = {}     # (chat, mid) -> (text, token, deadline, job)
# (chat, mid) 已有 go() 在跑 —— 排队中和投递在飞都算。待发表恒为它的子集:
# 待发项只会为已在这个集合里的键写入, go() 摘掉待发项时才把键从这里去掉(同一把锁)。
_upd_notify_live: set = set()
UPD_NOTICE_MAX = 32                # **在跑的通知**的全局上限(不是只限执行线程数)

UPD_CONFIRM_KB = {"inline_keyboard": [[{"text": "✅ 确认更新", "callback_data": "upd_apply"}],
                                      [{"text": "⬅️ 返回主菜单", "callback_data": "menu"}]]}

ACCEPT_OK, ACCEPT_BUSY, ACCEPT_FULL, ACCEPT_SUBMIT_FAIL = "ok", "busy", "full", "submit_fail"


def _upd_new_sess(chat, mid, deadline, kind="check"):
    """建一条会话。job = 稳定身份(清理按它匹配); token = 可被作废的写入权。

    同一条消息上换新会话时, 旧身份要一并从 _upd_jobs 里摘掉 —— 否则每换一次就漏一条,
    表随点击次数单调增长。_upd_inflight 不在这里动: 旧任务自己的 finally 会按身份释放,
    在这里抢着释放会把它还占着的名额提前让出去。"""
    old = _upd_sess.get((chat, mid))
    if old is not None:
        _upd_jobs.pop(old.get("job"), None)
    job = uuid.uuid4().hex
    _upd_sess[(chat, mid)] = {"job": job, "token": job, "phase": 0, "inflight": None,
                              "deadline": deadline, "send": threading.Lock(),
                              "kind": kind, "cancelled": False, "fut": None,
                              "started": False, "repaint": False, "mine": set()}
    _upd_jobs[job] = (chat, mid)
    return job


def _upd_drop_sess(chat, mid, job):
    """按**稳定身份**清理自己的记录 —— 写入权被作废也照样能清; 同一条消息上后来新建的
    会话 job 不同, 不会被误删。"""
    sess = _upd_sess.get((chat, mid))
    if sess is not None and sess.get("job") == job:
        _upd_sess.pop((chat, mid), None)
    _upd_jobs.pop(job, None)
    for c, j in list(_upd_inflight.items()):
        if j == job:
            _upd_inflight.pop(c, None)


def _upd_invalidate(chat, mid):
    """这条消息被新回调接管 → 作废写入权(身份不动, 清理资格保留)。"""
    with _upd_lock:
        sess = _upd_sess.get((chat, mid))
        if not sess:
            return False
        sess["token"] = None
        if sess.get("inflight"):
            sess["repaint"] = True
            return True
        return False


def _upd_emit(chat, mid, token, phase, text, kb):
    """这条消息的**唯一**写入口。阶段序管准入, per-message 投递锁管落地顺序,
    deadline 管每一次传输与重试。"""
    want = UPD_PHASE[phase]
    if token is None:
        # 空 token 不是写入权, 是"写入权已被撤销"。以前 None == None 让被导航作废的任务
        # 重新拿到写回权, 把旧结果盖到用户当前页面上。
        return False, "superseded"
    with _upd_lock:
        sess = _upd_sess.get((chat, mid))
        if not sess or sess.get("token") != token:
            return False, "superseded"
        send_lock, dl, job = sess["send"], sess["deadline"], sess["job"]
    with send_lock:
        with _upd_lock:
            sess = _upd_sess.get((chat, mid))
            if not sess or sess.get("token") is None or sess.get("token") != token:
                return False, "superseded"       # 等锁期间被撤销的也算撤销
            if sess.get("phase", 0) >= want:
                return False, "stale-phase"
            sess["phase"] = want
            sess["inflight"] = want
            sess["mine"].add(text)
        try:
            delivered = edit_only(chat, mid, text, kb, deadline=dl)
        finally:
            with _upd_lock:
                sess = _upd_sess.get((chat, mid))
                if sess is not None and sess.get("job") == job:
                    if sess.get("inflight") == want:
                        sess["inflight"] = None
                need_repaint = bool(sess and sess.get("repaint"))
        if need_repaint and delivered:
            _upd_repaint(chat, mid, dl)
            return False, "repainted"
    return delivered, ("ok" if delivered else "undelivered")


def _upd_repaint(chat, mid, deadline):
    """把用户**当前**想看的那一页补回去。

    不靠"最近两条成功写入"猜: 用意图版本。每写一次就重看一次版本, 版本又变了就照最新的再写,
    次数与期限双重有界。已经发出去的请求收不回来 —— 这里做的是收敛, 不是撤回。
    """
    for _ in range(UPD_REPAINT_MAX):
        if time.monotonic() >= deadline:
            print("upd repaint give up: deadline", flush=True)
            return
        ver, intent, last = _intent_now(chat, mid)
        if not intent or intent[0] != ver:
            return                      # 当前版本还没有对应的页面, 不猜
        if last == intent[1]:
            return                      # 屏幕上已经是用户要看的那页
        edit_only(chat, mid, intent[1], intent[2], deadline=deadline)
        ver2, _i2, _l2 = _intent_now(chat, mid)
        if ver2 == ver:
            return                      # 期间没有新动作 —— 收敛完成
    print("upd repaint give up: attempts", flush=True)


def _upd_notice_release(chat, mid, job):
    """结束一条**通知**自己的状态。必须在 _upd_lock 内调用。

    只认自己的稳定身份, 且**只碰 kind="notice"**: 忙提示传进来的就是正在跑的那次检查的
    身份(它复用检查会话把提示写到同一条消息上), 照着收就等于把在跑的检查一起干掉。
    同一条消息上后来新建的会话 job 不同, 也不会被误删。"""
    if job is None:
        return
    cur = _upd_sess.get((chat, mid))
    if cur is not None and cur.get("job") == job:
        if cur.get("kind") == "notice":
            _upd_drop_sess(chat, mid, job)
        return                       # 是检查会话的身份(忙提示复用的就是它) —— 不碰
    if _upd_jobs.get(job) == (chat, mid):
        _upd_jobs.pop(job, None)     # 会话已经换掉了, 只剩一条孤儿身份


def _upd_notify(chat, mid, text, token, deadline, job=None):
    """有界通知。

    三件事以前没做对:
      · **合并只覆盖排队阶段**。go() 把待发项 pop 走之后, 同一条消息再来一次通知会看到
        "没有待发", 于是又提交一份 go() —— 两份同时往同一条消息写。现在用 _upd_notify_live
        标记"这条消息已经有 go() 在跑", 排队中和投递在飞都算, 合并覆盖两个阶段。
      · **只限执行线程, 不限队列**。两个 worker 只是同时投递的上限; 不同 message_id 可以
        无界排进来(实测 300 次点击排出 298 条待发)。现在**在跑的通知**(排队中 + 在飞,
        待发表恒为它的子集)有全局上限, 满载就**拒绝**并把自己的会话收掉 ——
        不为了说一句"已满"再无界排一条新通知。
      · **投递完只清 pending, 会话和身份留在表里**。现在成功 / 失败 / 过期 / 被撤销
        都走同一个收尾: 按稳定身份精确释放自己那一份, 且只碰 kind="notice" 的会话 ——
        忙提示复用的是**检查**会话的身份, 收掉它等于把正在跑的检查一起干掉。
    """
    key = (chat, mid)
    with _upd_lock:
        if key in _upd_notify_pending or key in _upd_notify_live:
            _upd_notify_pending[key] = (text, token, deadline, job)   # 合并, 不新排
            return True
        if len(_upd_notify_live) >= UPD_NOTICE_MAX:
            _upd_notice_release(chat, mid, job)
            print("upd notify rejected: full", flush=True)
            return False
        _upd_notify_pending[key] = (text, token, deadline, job)
        _upd_notify_live.add(key)

    def go():
        try:
            while True:
                with _upd_lock:
                    item = _upd_notify_pending.pop(key, None)
                    if item is None:
                        _upd_notify_live.discard(key)   # 与 pop 同一把锁: 不留提交窗口
                        return
                txt, tok, dl, jb = item
                try:
                    if time.monotonic() < dl:
                        _upd_emit(chat, mid, tok, "notice", txt, BACK)
                finally:
                    with _upd_lock:
                        _upd_notice_release(chat, mid, jb)
        except BaseException:               # noqa: BLE001
            with _upd_lock:
                _upd_notify_pending.pop(key, None)
                _upd_notify_live.discard(key)
            raise

    try:
        _upd_notify_exec.submit(go)
        return True
    except Exception:  # noqa: BLE001
        with _upd_lock:
            item = _upd_notify_pending.pop(key, None)
            _upd_notify_live.discard(key)
            if item is not None:
                _upd_notice_release(chat, mid, item[3])
        return False


def _upd_reap():
    """收割线程: 按期限裁决排队过久的检查 —— **不等空闲 worker**。

    取消还没开跑的 Future、置 cancelled、释放名额, 并把终态通知交给有界通知器。
    """
    while True:
        time.sleep(UPD_REAP_TICK)
        now = time.monotonic()
        expired = []
        with _upd_lock:
            for (c, m), sess in list(_upd_sess.items()):
                if sess.get("kind") != "check" or sess.get("started") or sess.get("cancelled"):
                    continue
                if now >= sess["deadline"] - UPD_DELIVER_BUDGET:
                    sess["cancelled"] = True
                    expired.append((c, m, sess["job"], sess.get("fut")))
        for c, m, job, fut in expired:
            if fut is not None:
                fut.cancel()                    # 锁外 —— 这一段就是下面说的"窗口"
            ntok = njob = None
            with _upd_lock:
                # 快照与动作之间隔着一段没有锁的窗口(fut.cancel() 那一下)。用户可能正好在
                # 这段时间里返回菜单 —— 拿快照时的 revoked 裁决, 就会给一个**已经被撤销**的
                # 任务新建 notice/token, 等于把撤销掉的写回权又发回去, 过期提示盖掉菜单。
                # 所以身份和写回权都在锁内**重新读当前值**再裁决, 快照只用来找对象。
                cur = _upd_sess.get((c, m))
                mine = cur is not None and cur.get("job") == job
                revoked = mine and cur.get("token") is None
                _upd_drop_sess(c, m, job)
                if mine and not revoked:
                    njob = _upd_new_sess(c, m, now + UPD_NOTICE_BUDGET, kind="notice")
                    ntok = _upd_sess[(c, m)]["token"]
            print("upd check expired in queue revoked=%s mine=%s" % (revoked, mine), flush=True)
            if ntok is not None:
                _upd_notify(c, m, "❌ 等待时间过长，本次未检查更新，请稍后重试。",
                            ntok, now + UPD_NOTICE_BUDGET, njob)


_upd_reaper = threading.Thread(target=_upd_reap, daemon=True, name="pdg-updreap")
_upd_reaper.start()


def _upd_check_async(chat, mid):
    """受理一次检查。等待从**受理**这一刻计时。返回 (ACCEPT_*, token)。"""
    now = time.monotonic()
    with _upd_lock:
        if chat in _upd_inflight:
            job = _upd_inflight[chat]
            c_m = _upd_jobs.get(job)
            if c_m == (chat, mid):                  # 同一条消息重复点击: 写入权还回去
                sess = _upd_sess.get((chat, mid))
                if sess is not None:
                    sess["token"] = sess["job"]
                    return ACCEPT_BUSY, sess["job"]
            return ACCEPT_BUSY, None
        if len(_upd_inflight) >= UPD_MAX_INFLIGHT:
            job = _upd_new_sess(chat, mid, now + UPD_NOTICE_BUDGET, kind="notice")
            return ACCEPT_FULL, job
        job = _upd_new_sess(chat, mid, now + UPD_CHECK_BUDGET)
        _upd_inflight[chat] = job

    def go():
        try:
            with _upd_lock:
                sess = _upd_sess.get((chat, mid))
                if not sess or sess.get("job") != job or sess.get("cancelled"):
                    return                          # 已被收割: 不跑 git, 不发进度
                if sess.get("token") is None:
                    # 排在队里的时候用户已经翻走了。写回权是**撤销**了, 不是"变成空的":
                    # 空 token 曾经能和已撤销的空 token 相等, 于是这个任务重新拿到写回权,
                    # 跑完 git 再把结果盖到用户当前页面上。撤销就是撤销 —— 直接收尾。
                    print("upd check revoked before start", flush=True)
                    return
                sess["started"] = True
                dl, tok = sess["deadline"], sess.get("token")
            left = dl - time.monotonic()
            if left < UPD_MIN_RUN_BUDGET:
                _upd_emit(chat, mid, tok, "final",
                          "❌ 等待时间过长，本次未检查更新，请稍后重试。", BACK)
                return
            _upd_emit(chat, mid, tok, "progress",
                      "🔄 检查更新中…(结果会更新到这条消息)", BACK)
            try:
                has, txt = update_check(budget=max(0.0, dl - time.monotonic() - UPD_DELIVER_BUDGET))
            except BaseException as e:      # noqa: BLE001
                has, txt = False, ("❌ 检查更新失败(%s)，请稍后重试。"
                                   % type(e).__name__)
            delivered, why = _upd_emit(chat, mid, tok, "final", txt,
                                       UPD_CONFIRM_KB if has else BACK)
            print("upd check finished has=%s delivered=%s why=%s"
                  % (bool(has), bool(delivered), why), flush=True)
        finally:
            with _upd_lock:
                _upd_drop_sess(chat, mid, job)      # 按稳定身份清理, 与写入权无关

    try:
        fut = _EXEC.submit(go)
        with _upd_lock:
            sess = _upd_sess.get((chat, mid))
            if sess is not None and sess.get("job") == job:
                sess["fut"] = fut
        return ACCEPT_OK, job
    except Exception:  # noqa: BLE001
        with _upd_lock:
            _upd_drop_sess(chat, mid, job)
            njob = _upd_new_sess(chat, mid, now + UPD_NOTICE_BUDGET, kind="notice")
        return ACCEPT_SUBMIT_FAIL, njob


def start_update():
    """在独立的 systemd 瞬时单元里跑 pdg update, 不受 pdg-bot 自身重启影响。"""
    try:
        r = subprocess.run(["systemd-run", "--collect", "/usr/local/bin/pdg", "update"],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False

# ── 内核跟随(「🧬 内核」页): 只调 `pdg kernel`, 判定与记录都在 CLI / kernelfollow.py ──────────
# 回调是闭集: krn(页) / krn_up / krn_up_ok / krn_follow / krn_pin / krn_pin_ok / krn_auto_on /
# krn_auto_off。回调里**不带版本号** —— 换到哪一版由 CLI 在执行那一刻向上游现查, 不让一条旧消息
# 上的按钮决定装哪个二进制。"换回钉死版"只有一个入口(改回跟发布): 留在跟上游里换回钉死版,
# 开着的自动第二天就会把它换回上游最新, 那不是用户要的。
KRN_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回内核", "callback_data": "krn"}],
                                [{"text": "⬅️ 返回运维", "callback_data": "nav:ops"}]]}
KRN_MODE = {"pinned": "跟发布", "upstream": "跟上游"}
KRN_SRC = {"pin": "指定版本", "upstream": "官方版本", "unknown": "⚠️ 来源未知"}
KRN_RESULT = {"ok": "成功", "fail": "失败", "error": "未完成", "skip": "跳过"}
KRN_VERDICT = {"upgrade": "可更换", "same": "已是最新", "below_pin": "低于指定版本, 不换",
               "major": "跨大版本, 不换", "refuse": "不换", "error": "无法获取"}


def _kernel_kv(online=True):
    """`pdg kernel status --kv` → 字典。键只认小写字母与下划线, 别的行不收。"""
    r = sh([PDG_CLI, "kernel", "status", "--kv"] + (["--online"] if online else []))
    kv = {}
    for line in (r.stdout or "").splitlines():
        k, sep, v = line.partition("=")
        if sep and re.fullmatch(r"[a-z_]+", k):
            kv[k] = v
    return r.returncode, kv


def kernel_page():
    import checks
    rc, kv = _kernel_kv(online=True)
    if rc != 0 or "mode" not in kv:
        return "❌ 无法读取内核状态，请在服务器上执行 <code>sudo pdg kernel status</code> 查看。", OPS_BACK
    mode = kv.get("mode", "")
    lines = ["🧬 <b>内核</b>",
             "跟随: <b>%s</b>%s" % (KRN_MODE.get(mode, "⚠️ 无法读取记录"),
                                   ("(自动更换: %s)" % ("已开启" if kv.get("auto") == "on" else "已关闭"))
                                   if mode == "upstream" else ""),
             "已装: <code>%s</code>(%s)" % (_esc(kv.get("installed") or "?"),
                                             KRN_SRC.get(kv.get("source", ""), _esc(kv.get("source", "")))),
             "指定版本: <code>%s</code>" % _esc(kv.get("pin", ""))]
    if kv.get("latest"):
        # 发布时间只留北京时间的日期(2026-12-24T17:46:01Z → 2026-12-25)。不是这个写法就原样显示, 不猜。
        day = re.sub(r"^北京时间 (\d{4}-\d\d-\d\d) \d\d:\d\d$", r"\1", checks.bj(kv.get("latest_published", "")))
        lines.append("上游最新稳定版: <code>%s</code> (%s) → %s" % (
            _esc(kv["latest"]), _esc(day),
            KRN_VERDICT.get(kv.get("verdict", ""), _esc(kv.get("verdict", "")))))
    else:
        lines.append("上游最新稳定版: 无法获取(%s)" % _esc(kv.get("verdict_why", "")))
    if kv.get("last"):
        at, ver, res = (kv["last"].split(" ") + ["", ""])[:3]
        lines.append("上次尝试: %s%s" % (_esc("，".join(x for x in (checks.bj(at), ver, KRN_RESULT.get(res, res)) if x)),
                                         (" —— " + _esc(kv["last_why"])) if kv.get("last_why") else ""))
    if kv.get("state_error"):
        lines.append("⚠️ " + _esc(kv["state_error"]))
    lines.append("")
    if mode == "upstream":
        lines.append("跟上游: 直接使用 mihomo 官方最新稳定版，不等待本项目发布。\n"
                     "更换前会测试手机代理连接，未通过则不更换；更换后会自动自检，结果变差则恢复原内核。\n"
                     "新内核未经本项目完整测试，仅核对官方提供的文件摘要。")
    else:
        lines.append("跟发布: 内核随本项目版本更新，由「🔄 更新」安装指定版本（默认，最稳定）。")
    rows = []
    if mode == "upstream":
        if kv.get("verdict") == "upgrade":
            rows.append([{"text": "⬆️ 更换到 %s" % kv.get("latest", "上游最新"), "callback_data": "krn_up"}])
        if kv.get("auto") == "on":
            rows.append([{"text": "⏰ 自动更换: 已开启(点击关闭)", "callback_data": "krn_auto_off"}])
        else:
            rows.append([{"text": "⏰ 自动更换: 已关闭(点击开启)", "callback_data": "krn_auto_on"}])
        rows.append([{"text": "📌 改回跟发布(换回指定版本 %s)" % kv.get("pin", ""), "callback_data": "krn_pin"}])
    elif mode == "pinned":
        rows.append([{"text": "🧬 改成跟上游", "callback_data": "krn_follow"}])
    rows.append([{"text": "🔄 刷新", "callback_data": "krn"}, {"text": "⬅️ 返回运维", "callback_data": "nav:ops"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def start_kernel_job(*args):
    """换核 / 换回在独立的 systemd 瞬时单元里跑(同 start_update), 结果由 CLI 自己发 Telegram。"""
    try:
        r = subprocess.run(["systemd-run", "--collect", PDG_CLI, "kernel", *args, "--notify"],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _kernel_page_bg(chat, mid, note=""):
    """内核页要向上游现查一次(几秒), 放后台, 不堵主轮询。"""
    def go(chat=chat, mid=mid):
        text, kb = kernel_page()
        edit(chat, mid, (note + "\n\n" + text) if note else text, kb)
    edit(chat, mid, (note + "\n\n" if note else "") + "🧬 查询内核状态(含上游最新版, 几秒)…", OPS_BACK)
    run_bg(chat, go)

# ── 手机平台(「📱 手机平台」页): 只调 `pdg platform`, 切换本身全在 CLI ─────────────────────
# 快照、部署 / 清理平台组件、防火墙(GMS 5228–5230)、重渲内核、校验、失败整体还原, 都是 cmd_platform
# 那一份实现; bot 只出页面、二次确认, 然后用 systemd-run 在后台跑 `pdg platform <目标> --notify`,
# 结果由 CLI 自己发 Telegram(切换中 pdg-bot 可能被重启, 不能指望 bot 自己回报)。
# 回调是闭集: plat(页) / plat_ios / plat_android / plat_ios_ok / plat_android_ok。
# 目标平台写在回调名里(只有两个值, 不收任意参数)。点「确认」那一刻再读一次本机平台: 已经是目标平台
# (另一条消息或 CLI 刚切过)就不再切 —— 旧消息上的按钮不能让机器来回切。平台是推测出来的
# (platform.guessed)时例外: 那时按当前平台再确认一次, 正是要做的事。
PLAT_NAME = {"ios": "iOS", "android": "Android"}
PLAT_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回手机平台", "callback_data": "plat"}],
                                 [{"text": "⬅️ 返回运维", "callback_data": "nav:ops"}]]}


def platform_page():
    cur, guessed = _platform(), _platform_guessed()
    lines = ["📱 <b>手机平台</b>",
             "当前: <b>%s</b>%s" % (PLAT_NAME.get(cur, cur), "（⚠️ 由升级程序推测，尚未确认）" if guessed else ""),
             "",
             "iOS 通过描述文件接入；Android 通过私密 DNS 接入，并额外放行 GMS 推送端口 5228–5230。",
             "切换前会自动备份，失败时恢复原平台。切换期间代理会中断几秒到几十秒。"]
    if guessed:
        lines.append("请点击下方对应的平台进行确认。")
    rows = []
    if cur != "ios" or guessed:
        rows.append([{"text": "✅ 确认是 iOS" if cur == "ios" else "🔁 切换到 iOS", "callback_data": "plat_ios"}])
    if cur != "android" or guessed:
        rows.append([{"text": "✅ 确认是 Android" if cur == "android" else "🔁 切换到 Android",
                      "callback_data": "plat_android"}])
    rows.append([{"text": "⬅️ 返回运维", "callback_data": "nav:ops"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def _platform_stale(target):
    """点的那一刻本机已经是 target(且不是推测值)→ 这条消息上的按钮已过期, 不再切。"""
    return _platform() == target and not _platform_guessed()


def _platform_confirm(target):
    name = PLAT_NAME[target]
    if target == "ios":
        what = ("将安装 iOS 组件，并取消放行 GMS 端口 5228–5230。\n"
                "切换后，请在「📱 客户端 → 📱 iOS 描述文件」中生成描述文件，并安装到 iPhone。")
    else:
        what = ("将移除 iOS 组件，iOS 描述文件功能随之停用，并放行 GMS 端口 5228–5230。\n"
                "切换后，请在 Android 手机上将「私密 DNS」设为「📱 客户端」中显示的主机名。")
    text = ("🔁 <b>切换到 %s</b>\n\n将在后台运行 <code>sudo pdg platform %s</code>。\n%s\n\n"
            "切换前会自动备份，失败时恢复原平台。期间代理会中断几秒到几十秒，Bot 也可能短暂无响应。"
            "完成后会另发消息通知结果。" % (name, target, what))
    ok_cb = "plat_ios_ok" if target == "ios" else "plat_android_ok"
    return text, {"inline_keyboard": [[{"text": "✅ 确认切换", "callback_data": ok_cb}],
                                      [{"text": "⬅️ 取消", "callback_data": "plat"}]]}


def start_platform_job(target):
    """平台切换在独立的 systemd 瞬时单元里跑(同 start_kernel_job), 结果由 CLI 自己发 Telegram。"""
    try:
        r = subprocess.run(["systemd-run", "--collect", PDG_CLI, "platform", target, "--notify"],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False

# ── 规则集派生的劫持表 ────────────────────────────────────────────────────────
# 为什么需要它: 规则集只写 mihomo 那一侧(rule-providers + RULE-SET 规则), 而流量能不能到
# mihomo 由 mosdns 决定。all 模式下"不是国内就劫持"顺带把规则集的域名兜住了, 看不出问题;
# gfw 模式下劫持集只有被墙域名 —— 规则集里的域名拿到真实 IP, 手机直连, 那条 RULE-SET 规则
# 永远匹配不到。规则加了、UI 说成功了、doctor 也绿, 就是不生效。
#
# 文本/YAML 类规则集在本项目里落盘成 sing-box source JSON(domain / domain_suffix /
# domain_keyword / ip_cidr 四个数组), 域名清单是现成的, 直接派生即可:
#   domain          → full:x     (精确)
#   domain_suffix   → domain:x   (含子域)
#   domain_keyword  → keyword:x
#   ip_cidr         → 跳过        (DNS 这一层没法按 IP 劫持)
# .mrs 是 mihomo 的二进制格式, 域名清单在网关侧展不开 —— **派生不了**, 只能如实告诉用户。
RULESET_HIJACK_MAX = 200000        # 上限: 超了就截断并明说, 不静默丢

# mihomo 文本规则集的域名写法 → mosdns 域名集写法。
#   +.x.com  = x.com 及其子域            → domain:x.com
#   .x.com   = 同上(等价写法)             → domain:x.com
#   *.x.com  = 只匹配一级子域, mosdns 没有等价写法 → 放宽成 domain:x.com
#              放宽的方向是安全的: 多劫持一点只是让流量进 mihomo, 出口仍由 mihomo 的规则决定
#   x.com    = 精确匹配                   → full:x.com
def _mihomo_domain_to_mosdns(line):
    d = line.strip().lower()
    if not d or d.startswith("#"):
        return None
    if d.startswith("+."):
        d, pfx = d[2:], "domain:"
    elif d.startswith("*."):
        d, pfx = d[2:], "domain:"
    elif d.startswith("."):
        d, pfx = d[1:], "domain:"
    else:
        pfx = "full:"
    d = d.strip(".")
    if not d or not re.match(r"^[a-z0-9_.*-]+$", d):
        return None
    return pfx + d


def _mrs_domains(blob, behavior, timeout=60):
    """用 mihomo 自己把 .mrs 反向导出成域名清单。返回 (mosdns 行, 成不成)。

    .mrs 是 mihomo 的二进制规则集(succinct trie + zstd), 自己解析等于把内核的数据结构抄一遍;
    但内核带的 `convert-ruleset <behavior> mrs <in> <out>` 正好是反方向 —— 输入 .mrs, 输出
    文本域名清单(实测 8.9KB / 1042 条约 12ms)。用它就不必另写一套解码, 也不会跟内核版本漂移。

    behavior=ipcidr 的 .mrs 里本来就没有域名(导出的是 CIDR), 那不算"派生失败" —— 与文本
    规则集里的 ip_cidr 一样跳过就好, 否则会天天报一个永远修不好的告警。
    """
    exe = shutil.which(MIHOMO_BIN) or "/usr/local/bin/mihomo"
    if not os.access(exe, os.X_OK):
        return [], False
    d = tempfile.mkdtemp(prefix="pdgmrs.")
    try:
        src, dst = os.path.join(d, "in.mrs"), os.path.join(d, "out.txt")
        with open(src, "wb") as f:
            f.write(blob)
        r = subprocess.run([exe, "convert-ruleset", behavior, "mrs", src, dst],
                           capture_output=True, timeout=timeout)
        if r.returncode != 0 or not os.path.exists(dst):
            return [], False
        with open(dst, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:  # noqa: BLE001
        return [], False
    finally:
        shutil.rmtree(d, ignore_errors=True)
    if behavior != "domain":
        return [], True              # ipcidr: 没有域名可派生, 但这不是失败
    out = []
    for ln in text.splitlines():
        got = _mihomo_domain_to_mosdns(ln)
        if got:
            out.append(got)
    return out, True


def _ruleset_domain_lines(info, blob=None):
    """一个规则集条目 → mosdns 域名行列表。返回 (行, 能不能派生)。

    blob: 本次事务的**候选内容**。加规则集/刷新时文件还没落盘, 必须按候选算 —— 按磁盘上
    那份旧文件算出来的劫持表, 和同一笔事务里要落盘的规则集对不上。"""
    path = info.get("path") or ""
    if path.endswith(".srs"):
        return [], False             # sing-box 二进制, mihomo 读不了, 早已在入口被拒
    if str(info.get("format", "")) in ("mrs", "binary") or path.endswith(".mrs"):
        if blob is None:
            try:
                with open(path, "rb") as f:
                    blob = f.read()
            except OSError:
                return [], False
        bh = str(info.get("behavior") or "") or (mrs_behavior(blob) or "")
        if bh not in MRS_BEHAVIORS:
            return [], False         # 类型都认不出, 不猜
        return _mrs_domains(blob, bh)
    try:
        if blob is None:
            with open(path, "rb") as f:
                blob = f.read()
        src = json.loads(blob.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return [], False
    out = []
    for rule in src.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        for key, pfx in (("domain", "full:"), ("domain_suffix", "domain:"),
                         ("domain_keyword", "keyword:")):
            for d in rule.get(key) or []:
                d = str(d).strip().lstrip(".").lower()
                # 只收 mosdns 认得的形态; 认不出的宁可不写, 也不要让整份文件加载失败
                if d and re.match(r"^[a-z0-9_.*-]+$", d):
                    out.append(pfx + d)
    return out, True


def ruleset_hijack_text(meta, blobs=None):
    """启用中的规则集 → ruleset_hijack.txt 内容。返回 (bytes, 派生不了的规则集显示名列表)。

    blobs: {规则集名: 本次事务的候选内容}, 没给的按磁盘上那份算。
    纯函数(除了读规则集文件本身), 不落盘 —— 调用方把它放进同一笔事务。"""
    lines, undrivable = [], []
    for name, info in sorted((meta or {}).items()):
        got, ok = _ruleset_domain_lines(info or {}, (blobs or {}).get(name))
        if not ok:
            undrivable.append((info or {}).get("label") or name)
            continue
        lines += got
    lines = sorted(set(lines))
    note = ""
    if len(lines) > RULESET_HIJACK_MAX:
        note = "# 超过 %d 条, 已截断(其余域名在 gfw 模式下不会被劫持)\n" % RULESET_HIJACK_MAX
        lines = lines[:RULESET_HIJACK_MAX]
    head = ("# pdg 规则集派生劫持表 —— 由启用中的规则集自动生成, 手改会在下次刷新时被覆盖。\n"
            "# 作用: 让规则集里的域名在 gfw 模式下也能被劫持到网关, 否则那些 RULE-SET 规则\n"
            "# 永远匹配不到(all 模式下靠兜底劫持, 看不出差别)。\n") + note
    return (head + "".join(l + "\n" for l in lines)).encode("utf-8"), undrivable


def _ruleset_hijack_file(meta, blobs=None):
    """给事务用的 {目标: 内容} 片段。"""
    data, undrivable = ruleset_hijack_text(meta, blobs)
    return {"mosdns_rule:ruleset_hijack.txt": data}, undrivable


def _undrivable_note(undrivable):
    """读不出域名的规则集要如实说 —— 否则用户以为 gfw 模式下也自动生效了。

    正常的 .mrs 现在能靠 mihomo 自己反向导出(见 _mrs_domains), 所以进这个名单的只剩真出问题
    的: 文件坏了、behavior 认不出、或者机器上没有 mihomo 二进制。"""
    if not undrivable:
        return ""
    return ("\n⚠️ 以下规则集无法读取域名，可能是文件损坏或类型无法识别: " + "、".join(str(x) for x in undrivable[:4])
            + ("…" if len(undrivable) > 4 else "")
            + "\n在 gfw 模式下，这些规则集不会生效，all 模式不受影响。"
              "详情请运行 <code>sudo pdg doctor</code>，查看「规则集生效状态」。")


# ── 单条规则增删 ──
def add_rule(domain, target):
    domain = domain.strip().lstrip(".").lower()
    if not re.match(r"^[a-z0-9.-]+$", domain):
        return False, "域名格式不对"
    if target in ("direct", "直连"):
        files = {"mosdns_rule:custom_direct.txt": _direct_text(_read_direct() + [domain])}
        if domain in _read_hijack():                 # 改判直连: 必须同时撤掉劫持, 否则仍被劫进代理
            files["mosdns_rule:custom_hijack.txt"] = _hijack_text(
                [d for d in _read_hijack() if d != domain])
        ok, msg = tx_apply("rule_add_direct", files=files)
        return ok, (f"已把 {domain} 设为直连" if ok else msg)
    c = load()
    if target not in exit_tags(c):
        return False, f"出口 {target} 不存在; 可选: {', '.join(exit_tags(c))} 或 direct"

    is_wda = _wda_rule_pred()
    def mod(cc):
        for r in cc["route"]["rules"]:
            # 按入口匹配的规则(Telegram 专属出口)不能并: 域名塞进去就成了"入口 且 域名",
            # 内核配置表达不了, 整笔事务会被拒 —— 用户只看到加规则失败。
            if (r.get("outbound") == target and "rule_set" not in r and "inbound" not in r
                    and not is_wda(r)):
                r.setdefault("domain_suffix", [])
                if domain not in r["domain_suffix"]:
                    r["domain_suffix"].append(domain)
                return
        idx = 1 if cc["route"]["rules"] and cc["route"]["rules"][0].get("action") == "reject" else 0
        cc["route"]["rules"].insert(idx, {"domain_suffix": [domain], "outbound": target})
    # 内核规则与 mosdns 劫持表**同一笔事务**: 少了劫持这条规则就是死的, 分两步写迟早半套
    files = {}
    if domain not in _read_hijack():
        files["mosdns_rule:custom_hijack.txt"] = _hijack_text(_read_hijack() + [domain])
    ok, msg = tx_apply("rule_add", model_mod=mod, files=files)
    return ok, (f"已把 {domain} → {target}" if ok else msg)

def del_rule(domain):
    domain = domain.strip().lstrip(".").lower(); removed = []
    c = load()
    is_wda = _wda_rule_pred()
    if any(domain in r.get(k, []) for r in c["route"]["rules"] if not is_wda(r)
           for k in ("domain_suffix", "domain")):
        def mod(cc):
            for r in cc["route"]["rules"]:
                if is_wda(r):                     # WDA 规则整条由 set_wda_mode 管, 不在这里拆
                    continue
                for k in ("domain_suffix", "domain"):
                    if domain in r.get(k, []):
                        r[k] = [d for d in r[k] if d != domain]
            cc["route"]["rules"] = [r for r in cc["route"]["rules"]
                                    if r.get("action") or "outbound" not in r or r.get("rule_set")
                                    or r.get("domain_suffix") or r.get("domain")
                                    or r.get("domain_keyword") or r.get("ip_cidr")]
        files = {}
        if domain in _read_hijack():
            files["mosdns_rule:custom_hijack.txt"] = _hijack_text(
                [d for d in _read_hijack() if d != domain])
        if domain in _read_direct():
            files["mosdns_rule:custom_direct.txt"] = _direct_text(
                [d for d in _read_direct() if d != domain])
            removed.append("直连表")
        ok, msg = tx_apply("rule_del", model_mod=mod, files=files)
        if not ok:
            return False, msg
        removed.append("出口规则")
    elif domain in _read_direct():
        ok, msg = tx_apply("rule_del_direct", files={
            "mosdns_rule:custom_direct.txt": _direct_text(
                [d for d in _read_direct() if d != domain])})
        if not ok:
            return False, msg
        removed.append("直连表")
    return (bool(removed), f"已删除 {domain} ({'+'.join(removed)})" if removed else f"未找到含 {domain} 的规则")

def deletable_domains():
    """可删的单域名规则: [(域名, 显示文字)]。含各出口的 domain(_suffix) 与自定义直连表。"""
    c = load(); items = []
    is_wda = _wda_rule_pred()
    for r in c["route"]["rules"]:
        if "outbound" not in r or r.get("rule_set") or is_wda(r):
            continue
        for d in r.get("domain_suffix", []) + r.get("domain", []):
            items.append((d, f"{d} → {r['outbound']}"))
    for d in _read_direct():
        items.append((d, f"{d}(直连)"))
    return items

def del_rules_bulk(domains):
    """一次删除多个域名(出口规则 + 直连表), 只重启一次 sing-box。"""
    domains = {d.strip().lower() for d in domains if d.strip()}
    if not domains:
        return False, "未选择任何域名"
    is_wda = _wda_rule_pred()
    def mod(cc):
        for r in cc["route"]["rules"]:
            if is_wda(r):                         # 同 del_rule: 不从 WDA 规则里抠域名
                continue
            for k in ("domain_suffix", "domain"):
                if r.get(k):
                    r[k] = [d for d in r[k] if d not in domains]
        cc["route"]["rules"] = [r for r in cc["route"]["rules"]
                                if r.get("action") or "outbound" not in r or r.get("rule_set")
                                or r.get("domain_suffix") or r.get("domain")
                                or r.get("domain_keyword") or r.get("ip_cidr")]
    cur = _read_direct(); hit = [x for x in cur if x in domains]
    hj = _read_hijack()
    files = {}
    if hit:
        files["mosdns_rule:custom_direct.txt"] = _direct_text([x for x in cur if x not in domains])
    if any(x in domains for x in hj):
        files["mosdns_rule:custom_hijack.txt"] = _hijack_text([x for x in hj if x not in domains])
    ok, msg = tx_apply("rule_del_bulk", model_mod=mod, files=files)
    if not ok:
        return False, msg
    return True, f"✅ 已删除 {len(domains)} 个域名" + (f"(含直连 {len(hit)} 个)" if hit else "")

def del_rule_kb(chat, back=RULE_BACK):
    """删规则多选键盘: 勾选/取消, 底部确认删除(N)。"""
    items = deletable_domains()
    valid = {d for d, _ in items}
    sel = del_sel.setdefault(chat, set()) & valid
    del_sel[chat] = sel
    rows = []
    for d, lbl in items[:80]:
        if len(("dtog:" + d).encode()) > 64:
            continue
        rows.append([{"text": ("☑️ " if d in sel else "⬜️ ") + lbl, "callback_data": "dtog:" + d}])
    rows.append([{"text": f"✅ 确认删除 ({len(sel)})", "callback_data": "ddel"}])
    rows.extend(_back_rows(back))
    return items, {"inline_keyboard": rows}

# ── 改分流规则出口 / 出口排序 / 改故障组 ──
def editable_rules(c):
    """可改出口的规则: [(索引, 简短标签)]。含域名规则与规则集规则。"""
    out = []; meta = _rs_meta()
    for i, r in enumerate(c["route"]["rules"]):
        if "outbound" not in r:
            continue
        if r.get("rule_set"):
            name = ", ".join(_rs_label(n, meta) for n in _rs_names(r))
            out.append((i, f'{r["outbound"]}: 规则集 {name}'))
        else:
            doms = r.get("domain_suffix", []) + r.get("domain", [])
            if doms:
                out.append((i, f'{r["outbound"]}: ' + ", ".join(doms[:4]) + (" …" if len(doms) > 4 else "")))
    return out

def _merge_domain_rules(rules):
    """同一出口的多条域名规则合并为一条, 保持其余规则顺序。"""
    seen = {}; out = []
    for r in rules:
        if r.get("outbound") and "rule_set" not in r and (r.get("domain_suffix") or r.get("domain")):
            t = r["outbound"]
            if t in seen:
                base = seen[t]
                for k in ("domain_suffix", "domain"):
                    if r.get(k):
                        base.setdefault(k, [])
                        base[k] += [x for x in r[k] if x not in base[k]]
                continue
            seen[t] = r
        out.append(r)
    return out

def reassign_rule(idx, target):
    c = load(); rules = c["route"]["rules"]
    if idx < 0 or idx >= len(rules) or "outbound" not in rules[idx]:
        return False, "该规则已变动，请重新打开列表"
    if target not in exit_tags(c):
        return False, f"出口 {target} 不存在"
    old = rules[idx]["outbound"]
    if old == target:
        return True, f"当前出口已是 {target}，无需更改"
    def mod(cc):
        cc["route"]["rules"][idx]["outbound"] = target
        cc["route"]["rules"] = _merge_domain_rules(cc["route"]["rules"])
    ok, msg = apply_sb(mod)
    return ok, (f"✅ 该规则出口 {old} → {target}" if ok else msg)

def reorder_exits(order):
    c = load(); allt = [o["tag"] for o in c["outbounds"]]
    order = [t for t in order if t]
    if set(order) != set(allt):
        return False, f"请列出全部出口，不能遗漏或重复，用空格分隔: {', '.join(allt)}"
    def mod(cc):
        cc["outbounds"].sort(key=lambda o: order.index(o["tag"]))
    ok, msg = apply_sb(mod)
    return ok, (f"✅ 出口顺序已更新: {' › '.join(order)}" if ok else msg)

def rename_exit(old, new):
    """真改名: 改 outbound 的 tag, 并级联更新全部引用 —— 分流规则(含 TG 出口规则)、
    故障组成员、route.final、规则集元数据的 outbound 记录。direct(模板锚点, WDA 依赖其 tag)不可改。"""
    c = load()
    if old not in deletable_tags(c):
        return False, f"出口 {old} 不存在，或为内置出口，无法重命名"
    new = _tag(new.strip(), "", "")
    if not re.search(r"[A-Za-z0-9]", new):
        return False, "名称无效，只能使用字母、数字、_、.、-，最多 40 个字符"
    if new == old:
        return False, "新名称与原名称相同，无需修改"
    if new in ("direct", "直连", "block", "dns-out"):
        return False, f"{new} 是保留字，请更换名称"
    if new in [o["tag"] for o in c["outbounds"]]:
        return False, f"名称 {new} 已被使用"
    def mod(cc):
        for o in cc["outbounds"]:
            if o.get("tag") == old:
                o["tag"] = new
            if o.get("type") == "urltest":
                o["outbounds"] = [new if m == old else m for m in o.get("outbounds", [])]
        for r in cc["route"]["rules"]:
            if r.get("outbound") == old:
                r["outbound"] = new
        if cc["route"].get("final") == old:
            cc["route"]["final"] = new
    # 规则集元数据也记着目标出口 —— 与 model 同一笔事务改, 免得内核改完名、元数据还指着旧的
    rsm = _rs_meta(); dirty = False
    for k, v in rsm.items():
        if v.get("outbound") == old:
            v["outbound"] = new; dirty = True
    files = {}
    if dirty:
        files["rs_meta"] = json.dumps(rsm, ensure_ascii=False, indent=2).encode("utf-8")
    ok, msg = tx_apply("exit_rename", model_mod=mod, files=files)
    if not ok:
        return False, msg
    return True, f"✅ 出口 <b>{old}</b> 已重命名为 <b>{new}</b>，相关规则、故障组和默认出口已同步更新。"

def _cut_exit(c, tag):
    """在 model 上去掉一个出口, 连同因此变空的故障组。返回 (默认出口, 去掉的那些名字)。

    **先定默认出口, 再改规则**: 被删的正好是默认出口时, 先改规则等于把规则又指回它自己,
    内核校验不过, 整笔被拒 —— 用户只看到一段英文, 出口怎么都删不掉。
    Telegram 那条规则是删掉、不是改去向: 没有它就是「跟随默认」, 改去向会一直算单独选过。"""
    had = {o.get("tag") for o in c["outbounds"]}
    c["outbounds"] = [o for o in c["outbounds"] if o.get("tag") != tag]
    for o in c["outbounds"]:
        if o.get("type") == "urltest":
            o["outbounds"] = [m for m in o.get("outbounds", []) if m != tag]
    c["outbounds"] = [o for o in c["outbounds"] if not (o.get("type") == "urltest" and not o.get("outbounds"))]
    live = {o.get("tag") for o in c["outbounds"]}
    if c["route"].get("final") not in live:
        c["route"]["final"] = next(iter(exit_tags(c)), "direct")
    c["route"]["rules"] = [r for r in c["route"]["rules"]
                           if not (r.get("inbound") == [TG_INBOUND] and r.get("outbound") not in live)]
    for r in c["route"]["rules"]:
        if r.get("outbound") and r["outbound"] not in live:
            r["outbound"] = c["route"]["final"]
    return c["route"]["final"], had - live


def del_exit(tag):
    """删出口 / 故障组, 一笔事务。指着它的规则改走默认出口; 「按应用选出口」里选了它的应用、单独选了它的
    Telegram 改回「跟随默认」(应用还要删掉那份规则集) —— 只改去向的话, 它会一直算"单独选过", 以后换默认出口不跟着走。"""
    c = load()
    if tag not in deletable_tags(c):
        return False, f"出口 {tag} 不存在或不可删除，请重新打开列表"
    was = c["route"].get("final"); picked = _app_picked(c); tg = _tg_exit(c)
    final, gone = _cut_exit(c, tag)              # 只在内存里算, 盘上的下面那笔事务里改
    apps = [a for a in APPS if picked.get(a[0]) in gone]
    names = {_ruleset_name(APP_LIST_URL % a[0]) for a in apps}

    def mod(cc):
        cc["route"]["rule_set"] = [r for r in cc["route"].get("rule_set", []) if r.get("tag") not in names]
        cc["route"]["rules"] = [r for r in cc["route"]["rules"] if not (_is_app_rule(r) and r["rule_set"] in names)]
        _cut_exit(cc, tag)

    meta = _rs_meta(); stale = [k for k, v in meta.items() if v.get("outbound") in gone]
    for k in stale:                                  # 元数据也记着目标出口, 同一笔改
        meta[k]["outbound"] = final
    files = {}
    if names:
        files = _drop_rulesets(meta, names)[1]
    elif stale:
        files["rs_meta"] = json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8")
    ok, msg = tx_apply("exit_del", model_mod=mod, files=files)
    if not ok:
        return False, msg
    out = f"已删除 {tag}"
    if final != was:
        out += f"\n原默认出口已删除，现已切换为 <b>{final}</b>。"
    back = [a[1] for a in apps] + (["Telegram"] if tg in gone else [])
    if back:
        out += "\n以下应用原使用该出口，已恢复跟随默认: " + "、".join(back) + "。"
    return True, out


def urltest_groups(c):
    return [o["tag"] for o in c["outbounds"] if o.get("type") == "urltest"]

# ── Telegram 独立 SOCKS5(tg-proxy 入口)的出口选择 ──
TG_INBOUND = "tg-proxy"

def _tg_exit(c):
    """tg-proxy 入口被钉到的出口; 返回 None 表示跟随默认出口(final)。"""
    for r in c["route"]["rules"]:
        if r.get("inbound") == [TG_INBOUND]:
            return r.get("outbound")
    return None

def set_tg_exit(tag):
    """钉 Telegram(tg-proxy)走某出口; tag 空 = 跟随默认出口(删掉专属规则)。"""
    c = load()
    if tag and tag not in exit_tags(c):
        return False, f"出口 {tag} 不存在"
    def mod(cc):
        cc["route"]["rules"] = [r for r in cc["route"]["rules"] if r.get("inbound") != [TG_INBOUND]]
        if tag:  # 放在 reject 之后、域名/规则集规则之前, 确保优先按入口判定
            idx = 1 if cc["route"]["rules"] and cc["route"]["rules"][0].get("action") == "reject" else 0
            cc["route"]["rules"].insert(idx, {"inbound": [TG_INBOUND], "outbound": tag})
    ok, msg = apply_sb(mod)
    return ok, (f"✅ Telegram 出口 → {tag or '默认出口'}" if ok else msg)

# ── 测域名: 输入域名 → 直连 or 哪个出口(命中哪条规则/规则集) ──
def _internal_probe_ip():
    """从 mosdns npn_clients 段取一个探测地址(末位 .250), 用作内网卡来源查 mosdns。"""
    try:
        m = re.search(r'ips:\s*\[\s*"([^"/]+)', open(MOSDNS_CONF).read())
        if m:
            o = m.group(1).split(".")
            if len(o) == 4:
                o[3] = "250"; return ".".join(o)
    except Exception:  # noqa: BLE001
        pass
    return ""

def _rs_names(r):
    """一条规则引用的规则集名。rule_set 可以是字符串, 也可以是列表(恢复 / 导入来的配置)。"""
    rs = r.get("rule_set") or []
    return rs if isinstance(rs, list) else [rs]


def _rs_label(name, meta):
    """规则集的显示名: 改过名的用改过的, 没有才回退 rs_xxxx。"""
    return meta.get(name, {}).get("label") or name


def _match_ruleset(name, d, sufs):
    p = os.path.join(RS_DIR, name + ".json")
    if not os.path.exists(p):
        return False  # .srs 二进制无法解析
    try:
        rules = json.load(open(p)).get("rules", [])
    except Exception:  # noqa: BLE001
        return False
    for rule in rules:
        if d in rule.get("domain", []):
            return True
        if any(d == s or d.endswith("." + s) for s in rule.get("domain_suffix", [])):
            return True
        if any(k in d for k in rule.get("domain_keyword", [])):
            return True
    return False

FINAL_WHY = "默认出口"                  # _singbox_route: 没有规则命中, 走默认出口


def _singbox_route(d):
    sufs = [".".join(d.split(".")[i:]) for i in range(len(d.split(".")))]
    c = load()
    for r in c["route"]["rules"]:
        if "outbound" not in r:
            continue
        if d in r.get("domain", []) or any(d == s or d.endswith("." + s) for s in r.get("domain_suffix", [])):
            return r["outbound"], "域名规则"
        if any(k in d for k in r.get("domain_keyword", [])):
            return r["outbound"], "关键词规则"
        for one in _rs_names(r):
            if _match_ruleset(one, d, sufs):
                return r["outbound"], f"规则集 {_rs_label(one, _rs_meta())}"
    return c["route"].get("final"), FINAL_WHY

def test_domain(domain):
    d = domain.strip().lstrip(".").lower().split("/")[0]
    if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", d):
        return "域名格式不对, 例: <code>netflix.com</code>"
    sip = _server_ip(); probe = _internal_probe_ip(); real = []
    if probe:
        sh(["ip", "addr", "add", probe + "/32", "dev", "lo"])
        try:
            out = sh(["dig", "+short", "+time=2", "+tries=1", "@127.0.0.1", "-b", probe, d, "A"]).stdout
            real = [x for x in out.split() if re.match(r"^\d+\.\d+\.\d+\.\d+$", x)]
        finally:
            sh(["ip", "addr", "del", probe + "/32", "dev", "lo"])
    head = f"🔎 <b>{d}</b>\n"
    if real and sip not in real:
        return head + f"→ 🏠 <b>国内直连</b>(mosdns 返回真实 IP {real[0]})"
    tag, why = _singbox_route(d)
    res = head + f"→ 📤 出口 <b>{tag}</b>(命中: {why})"
    if not real:
        res += "\n<i>（未获取到 DNS 结果，以上仅按本机规则推算）</i>"
    return res

# ── 自定义 DoT 域名 (certbot standalone 签证书 → 换 mosdns DoT 证书) ──
def set_dot_domain(domain):
    domain = domain.strip().lower().rstrip(".")
    if not re.match(r"^(?=.{1,253}$)([a-z0-9-]+\.)+[a-z]{2,}$", domain):
        return False, "域名格式不对"
    sip = _server_ip()
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(domain, None, socket.AF_INET)}
    except Exception:  # noqa: BLE001
        addrs = set()
    if sip not in addrs:
        return False, (f"{domain} 当前解析到 {addrs or '(无法解析)'}，不是本机 {sip}。\n"
                       f"请先在 DNS 服务商将其 A 记录指向 {sip}(Cloudflare 选「灰云 DNS only」)，生效后重试。")
    try:
        r = subprocess.run(
            ["certbot", "certonly", "--standalone", "-d", domain,
             "--non-interactive", "--agree-tos", "--register-unsafely-without-email", "--keep-until-expiring",
             "--pre-hook", "/usr/local/bin/proxy-gateway-open-cert-http.sh",
             "--post-hook", "/usr/local/bin/proxy-gateway-restore-firewall.sh"],
            capture_output=True, text=True, timeout=300)
    except Exception as e:  # noqa: BLE001
        return False, f"certbot 执行异常: {e}"
    if r.returncode != 0:
        return False, "证书签发失败:\n" + (r.stdout + r.stderr)[-500:]
    # 签发是**外部动作**(ACME/CA 说了算, 不可回滚), 部署到生产才是本项目的事务:
    # 证书两个文件 + 活动域名标记 + mosdns 重启要么一起成, 要么一起回到旧证书 ——
    # 旧实现是逐个 copy 后直接 restart, 中途失败就可能留下"新证书配旧域名"甚至 DoT 直接不可用。
    live = f"/etc/letsencrypt/live/{domain}"
    try:
        with open(f"{live}/fullchain.pem", "rb") as f:
            chain = f.read()
        with open(f"{live}/privkey.pem", "rb") as f:
            key = f.read()
    except OSError as e:
        return False, "证书已签发，但无法读取(%s)，继续使用原证书。" % type(e).__name__
    ok, msg = tx_apply("dot_cert_deploy", files={
        "cert_fullchain": chain, "cert_privkey": key,
        "dot_marker": (domain + "\n").encode("utf-8")})
    if not ok:
        return False, ("证书已签发，但未能启用，继续使用原证书，手机连接不受影响。\n"
                       + msg)
    global _DOT_HOST
    _DOT_HOST = None  # 让 _dot_host() 重新读新证书 CN
    _renew = ("• iOS: 重新生成一次「📱 iOS 描述文件」即可(自动用新域名)" if _platform() == "ios"
              else "• Android: 私密 DNS 改成上面的新域名即可")
    return True, (f"✅ DoT 域名已设为 <b>{domain}</b>\n"
                  f"• 手机私密 DNS 改成: <code>{domain}</code>\n"
                  "• 证书已签发, certbot.timer 自动续期\n"
                  + _renew)

# ── iOS 描述文件 ──
# 生成实现在 iosprofile 里、生命周期在 iosstate 里 —— Bot 与 CLI(`pdg ios`)共用同一份。
# 以前两边各写一套, CLI 那套不支持 SSID 排除, 同一台网关走两条路拿到的
# 文件内容不一样。
#
# ⚠️ 这两个是**按平台安装**的 iOS 专属组件: Android 机器上 /opt/pdg-bot 里根本没有它们。
# 所以这里必须容错 —— 在模块顶层硬 import 会让 bot 在每一台 Android 网关上直接起不来
# (`_activate_mihomo_core` 里的 `import bot` 也会跟着炸, 表现为"迁移到 mihomo 失败")。
try:
    import iosprofile                                      # noqa: E402
    import iosstate                                        # noqa: E402
except ImportError:                                        # Android: 本机没装 iOS 组件
    iosprofile = iosstate = None


def _ios_mods():
    """用到 iOS 组件之前先确认它们在。平台门控之外的第二道: iOS 机器上组件被删/没装齐时,
    要给一句能照着做的话, 而不是让调用方吃一个 ModuleNotFoundError 堆栈。"""
    if iosprofile is None or iosstate is None:
        raise RuntimeError("缺少 iOS 组件(iosprofile / iosstate)—— 请先跑 sudo pdg update 补齐。")

def _ios_profile(ssids=(), ids=None):
    """**不碰生命周期状态**的渲染入口: 平台门控 + 本机数据源 + 可选身份 → 文件字节。

    受管生成走 _ios_generate(它会记 revision / current / previous)。这一个留给"只要文件、
    不该改状态"的调用方, 也是 Bot↔CLI 逐字节一致那条回归的 Bot 侧入口 —— 因为身份可以显式
    传入, 才谈得上"同样输入产出同样字节"。
    """
    if _platform() != "ios":         # 最底层门控: 即便某路径绕过按钮/回调, 也生成不了 iOS 描述文件
        raise RuntimeError("iOS 描述文件仅 iOS 平台可用(本机为 Android)。" + _platform_unconfirmed())
    _ios_ca()          # 仍然过一次: 它是"到底发不发根证书"的唯一那道口子
    return iosprofile.render(_dot_host(), _server_ip(), ssids, ids, IOS_TMPL)

# ── iOS 描述文件: 受管生命周期 ──
# 服务器**不知道**手机上此刻装的是什么 —— 本项目不是 MDM。所以下面所有文案只讲"我们生成/
# 发送了什么", 绝不出现"已安装""设备已是最新版""更新已在手机生效""已替换手机上的旧文件"。
IOS_UNKNOWN = "ℹ️ 服务器无法得知 iPhone 上实际安装的版本，以上仅为本机的生成和发送记录。"


def _ios_ca():
    """恒为 (False, b"") —— 描述文件不再携带任何根 CA。

    这个函数曾经的职责是"WLOC 开着就把网关自签的根 CA 塞进描述文件, 读不到就拒绝生成"。
    WLOC 位置改写连同它专属的 MITM 执行能力已退役: 没有东西再需要用户信任那张根证书, 于是
    **任何**新下发的描述文件都不该再带它。

    保留这个函数、而不是把调用点各自改掉, 是因为它是唯一那道口子 —— current、previous、
    repair、restore、"重新发送"这几条路全都经由它取 CA。收在一处, "退役后不再下发"才是一条
    盯得住的判据; 散到各调用点去判, 迟早漏掉一条, 而漏掉的表现是用户手机上又多了一张来历
    不明的受信根证书, 界面上什么都不会报。

    盘上**可能仍有**旧 CA 材料 —— 那是退役迁移按保留策略处置的事(mitm_ca.ca_material_readonly
    只读地报告它)。发不发由这里定, 与盘上有没有无关。"""
    _ios_mods()
    return False, b""


def _ios_generate(ssids=None, legacy=False):   # ssids=None ⇒ 沿用记录里的名单
    if _platform() != "ios":
        raise RuntimeError("iOS 描述文件仅 iOS 平台可用(本机为 Android)。" + _platform_unconfirmed())
    _ios_ca()
    return iosstate.generate(_dot_host(), _server_ip(), ssids, IOS_TMPL, legacy_seen=legacy)


def _ios_inputs(meta, ssids=None):
    _ios_ca()
    return iosstate.effective_inputs(meta, _dot_host(), _server_ip(), ssids, IOS_TMPL)


def _ios_status_text():
    """iOS 描述文件页的正文。没有元数据 = 还没启用受管生命周期。"""
    _ios_mods()
    meta = iosstate.load()
    if not meta or not meta.get("current"):
        return ("📱 <b>iOS 描述文件</b>\n\n"
                "尚未生成描述文件。以后每次更新都会替换 iPhone 上原有的描述文件，不会出现多份。\n\n" + IOS_UNKNOWN)
    cur = meta["current"]
    ssids = cur["inputs"].get("ssids") or []
    try:
        lv, why = iosstate.classify(meta, _ios_inputs(meta))
    except Exception as e:  # noqa: BLE001
        lv, why = iosstate.REQUIRED, ["读取当前网关配置失败: %s" % e]
    lines = ["📱 <b>iOS 描述文件</b>", "",
             "当前版本: <b>第 %d 版</b>，%s 生成" % (cur["revision"], _esc(iosstate.bj(cur["generated_at"]))),
             "上次发送: %s" % (_esc(iosstate.bj(cur["sent_at"])) if cur.get("sent_at") else "尚未通过本机发送过"),
             "DoT: <code>%s</code>" % cur["inputs"]["dot_host"]]
    if ssids:
        lines.append("强制直连 Wi-Fi: %s" % ", ".join(ssids))
    if meta.get("retired_revision") is not None:
        # 这台机器在 WLOC 退役迁移里丢弃过版本。意思与 iosstate.status_lines 那句相同。
        lines.append("⚠️ 第 %d 版及更早的描述文件包含已停用的根证书，已不再保留。"
                     "请到 iPhone「设置 → 通用 → 关于本机 → 证书信任设置」取消对 "
                     "PrivDNS Gateway MITM CA 的信任。" % meta["retired_revision"])
    lines += ["", "配置变化: <b>%s</b>" % iosstate.LEVEL_LABEL[lv]]
    lines += ["• " + r for r in why]
    if meta.get("previous"):
        lines.append("上一版: 第 %d 版（可对比或重新获取）" % meta["previous"]["revision"])
    # 服务端产物健康是**另一件事**: 上面那行说的是手机上那份要不要换, 这里说的是服务器上
    # 这个文件能不能发。混成一句会让用户去动手机, 而真正坏掉的服务端文件被温和地盖过去。
    health = iosstate.health_summary(meta, None)
    if health:
        lines.append("")
        for which, state, detail in health:
            lines.append("%s(%s)" % (iosstate.HEALTH_LABEL[state], _esc(detail)))
    lines += ["", IOS_UNKNOWN]
    return "\n".join(lines)


def _ios_kb():
    meta = None
    try:
        _ios_mods()
        meta = iosstate.load()
    except Exception:  # noqa: BLE001
        pass
    rows = [[{"text": "📄 生成 / 更新描述文件", "callback_data": "iosgen"}],
            [{"text": "📶 强制直连 Wi-Fi…", "callback_data": "ios_ssid"}]]
    if meta and meta.get("migration_pending"):
        rows.insert(0, [{"text": "✅ 旧描述文件已删除", "callback_data": "iosack"}])
    if meta and meta.get("previous"):
        rows.append([{"text": "🔍 与上一版对比", "callback_data": "iosdiff"},
                     {"text": "⏪ 取回上一版", "callback_data": "iosprev"}])
    rows += [[{"text": "⬅️ 返回客户端", "callback_data": "nav:client"}],
             [{"text": "🏠 主菜单", "callback_data": "menu"}]]
    return {"inline_keyboard": rows}


IOS_INSTALL_HOWTO = ("安装方法: 存储到「文件」App 并打开，然后前往「设置 → 通用 → VPN 与设备管理」，"
                     "选择已下载的描述文件并安装。\n"
                     "手机能连接到网关时自动启用私密 DNS，否则不启用。")

# 首次启用时收下的 SSID 名单, 等用户回答"以前装过吗"之后才用。放在这里而不是塞进 state:
# state 是"下一条文字给谁处理", 这个是"已经收到、还没能用上的输入", 两件事。
ios_first_ssids = {}


def _ios_first_time_ask():
    """首次启用受管描述文件之前必须问的那一句, 和它的按钮。

    服务器**没有任何渠道**知道这台机器以前有没有发过旧版(随机身份)描述文件 —— 本项目不是
    MDM。用户知道。所以问, 而不是猜: 猜"装过"会让用户白跑一趟去删一个不存在的东西, 猜
    "没装过"会让手机上悄悄多出一个永远不会被更新的描述文件, 而且哪一头都不会报错。
    """
    return ("📱 <b>首次生成描述文件</b>\n\n"
            "这部 iPhone 以前安装过本网关的描述文件吗？\n\n"
            "• 安装过: 请先在 iPhone 上删除旧的描述文件，否则新旧两份会同时存在。\n"
            "• 从未安装: 直接生成即可。\n\n" + IOS_UNKNOWN,
            {"inline_keyboard": [
                [{"text": "安装过，将先删除旧版", "callback_data": "iosgen:legacy"}],
                [{"text": "从未安装", "callback_data": "iosgen:fresh"}],
                [{"text": "❌ 取消(暂不生成)", "callback_data": "iosgen:cancel"}],
                [{"text": "⬅️ 返回", "callback_data": "ios"}]]})


def _ios_val(v):
    """差异里的取值展示。CA 只给指纹前缀 —— 证书正文不进任何输出。"""
    if isinstance(v, bool):
        return "是" if v else "否"
    if v in (None, "", []):
        return "(无)"
    if isinstance(v, (list, tuple)):
        return _esc(", ".join(str(x) for x in v))[:200]
    s = str(v)
    return _esc(s if len(s) <= 24 else s[:16] + "…")


def _ios_send(chat, ssids=None, legacy=False):
    """生成并发送, 返回给用户看的一段话。发送成功才记 sent_at —— 记的是"我们发了",
    不是"手机上装了"。"""
    meta, lv, why, data, changed = _ios_generate(ssids, legacy)
    # 发出去的必须是**盘上那一份并且校验通过**的字节, 不是 generate 手里的内存副本:
    # 两者理应相同, 而"理应相同"正是这类问题最爱藏身的地方。
    data = iosstate.verified_artifact(meta, "current")
    cur = meta["current"]
    cap = ["📱 iOS/iPadOS 私密DNS 描述文件(第 %d 版)" % cur["revision"],
           "DoT: %s" % cur["inputs"]["dot_host"]]
    if meta.get("migration_pending"):
        cap.append("⚠️ 安装前，请先在 iPhone 上删除旧的「PrivDNS Gateway」描述文件，否则新旧两份会同时存在。")
    cap.append(IOS_INSTALL_HOWTO)
    send_document(chat, "PrivDNS-Gateway.mobileconfig", data, "\n".join(cap))
    # 标记必须点名**刚发出去的那一版**。无条件给"此刻的 current"盖章的话, 发送期间别人生成了
    # 新版本, 章就盖到新版头上 —— 记录说它发过了, 而它其实从没出过门。
    note = ""
    try:
        st, _ = iosstate.mark_sent(cur["revision"], cur["sha256"])
        if st == iosstate.SENT_SUPERSEDED:
            note = "\nℹ️ 发送期间生成了更新的版本，本次发送的不是最新版，请重新点击「📄 生成 / 更新描述文件」。"
    except Exception:  # noqa: BLE001
        pass                      # 记不上发送时间不影响用户已经拿到文件, 不要因此报失败
    head = ("✅ 已生成第 %d 版并发送。" % cur["revision"] if changed
            else "✅ 已重新发送第 %d 版（配置没有变化，内容与上次相同）。" % cur["revision"])
    return head + note + "\n" + "\n".join("• " + r for r in why) + "\n\n" + IOS_UNKNOWN

# ── 配置备份 / 恢复 ──
IOS_META = "/etc/privdns-gateway/ios-profile.json"   # iOS 描述文件身份/修订记录(用户持久数据)
IOS_ART_DIR = "/var/lib/privdns-gateway/ios-profile"
IOS_CURRENT = IOS_ART_DIR + "/current.mobileconfig"
IOS_PREVIOUS = IOS_ART_DIR + "/previous.mobileconfig"
# 记录**和产物**一起进备份。只带记录是不够的: 恢复回来会变成"记录说第 2 版、盘上躺着第 3 版";
# 更要命的是 previous —— 那一版用的根证书只在产物里有正文, 元数据里只有指纹, 所以它丢了就
# 真的没了, 谁也重建不出来。文件不存在(Android / 还没启用)时 backup_blob 自动跳过。
BACKUP_FILES = [SB, MOSDNS_CONF, MOSDNS_DIRECT, MOSDNS_HIJACK, RS_META,
                IOS_META, IOS_CURRENT, IOS_PREVIOUS]
# 受管配置的解包/白名单/限额/成员映射搬进了 cfgrestore —— Bot(收 Telegram 备份包)与救援平面
# (从本机快照恢复)做的是同一件事, 两边各写一份的下场是: 白名单一处加了新目标另一处没加, 于是
# "恢复成功"的机器少一份配置。这里保留原来的模块级名字, 老调用与既有测试不受影响。
import cfgrestore                                        # noqa: E402

cfgrestore.reload_limits()      # 限额读环境, bot 每次以新环境重新导入时都要刷一遍

RESTORE_MAP = cfgrestore.RESTORE_MAP
RESTORE_RS_PREFIX = cfgrestore.RESTORE_RS_PREFIX
RESTORE_MAX_MEMBERS = cfgrestore.MAX_MEMBERS
RESTORE_MAX_FILE_BYTES = cfgrestore.MAX_FILE_BYTES
RESTORE_MAX_TOTAL_BYTES = cfgrestore.MAX_TOTAL_BYTES
_RS_LEAF_RE = cfgrestore._RS_LEAF_RE
_RS_DIR_CANON = cfgrestore._RS_DIR_CANON
_restore_member_allowed = cfgrestore.member_allowed
_safe_extract = cfgrestore.safe_extract


def _ios_backup_members():
    """iOS 三件套进不进包, 由**记录**说了算, 不是由盘上有没有文件说了算。

    "文件在就打包"会把一份孤儿 previous(回滚到旧快照留下的、记录里已经没有的那一版)一起
    装进去 —— 恢复到下一台机器上就是"记录说没有上一版、盘上却躺着一份"。同理, 一份与记录
    对不上的 current 打进备份, 等于把损坏状态固化成"备份里的样子"。

    所以这里 fail-closed 并说清是哪种状态: 备份是安全网, 递给用户一张破了洞的网、还正好
    在他觉得自己安全的那一刻, 比直接告诉他"先修" 要糟得多。想原样留档当前(含损坏)状态,
    `pdg snapshot` 就是干这个的 —— 它按字节打包, 不做任何判断。
    """
    if iosstate is None or not os.path.exists(IOS_META):
        return []                                # Android / 还没启用受管生命周期
    meta = iosstate.load(IOS_META)               # 记录坏了直接抛(既有措辞)
    if not meta:
        return []
    out = [IOS_META]
    for which, path, name in (("current", IOS_CURRENT, "当前版本"),
                              ("previous", IOS_PREVIOUS, "上一版")):
        if meta.get(which):
            try:
                iosstate.verified_artifact(meta, which, IOS_ART_DIR)
            except iosstate.StateError as e:
                raise RuntimeError(
                    "iOS 描述文件的%s与记录不一致，未生成备份，当前配置未改动。\n%s\n"
                    "请运行 <code>sudo pdg ios recover</code> 查看原因；"
                    "如需保留当前状态，请使用 <code>sudo pdg snapshot</code>。"
                    % (name, e))
            out.append(path)
        elif os.path.exists(path):
            raise RuntimeError(
                "iOS 描述文件记录中没有%s，但服务器上存在 %s，通常是回滚后的残留文件。\n"
                "未生成备份，当前配置未改动。请运行 <code>sudo pdg ios recover</code> 查看详情；"
                "如需保留当前状态，请使用 <code>sudo pdg snapshot</code>。" % (name, os.path.basename(path)))
    return out


def backup_blob():
    ios_trio = (IOS_META, IOS_CURRENT, IOS_PREVIOUS)
    ios = _ios_backup_members()                  # 先决定(会 fail-closed), 再开包
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in [x for x in BACKUP_FILES if x not in ios_trio] + ios:
            if os.path.exists(p):
                if p == SB:
                    cfg = json.load(open(p))
                    if _panel_sanitize_config(cfg):
                        raw = json.dumps(cfg, ensure_ascii=False, indent=2).encode()
                        info = tar.gettarinfo(p, arcname=p.lstrip("/"))
                        info.size = len(raw)
                        tar.addfile(info, io.BytesIO(raw))
                        continue
                tar.add(p, arcname=p.lstrip("/"))
        if os.path.isdir(RS_DIR):
            tar.add(RS_DIR, arcname=RS_DIR.lstrip("/"))
    return buf.getvalue()

def _machine_id(sb_path, mos_path):
    """取一对 sing-box/mosdns 配置**文件**里的「本机身份」(备份包那边用: 内容在盘上)。"""
    def _rd(p):
        try:
            with open(p, "rb") as f:
                return f.read()
        except OSError:
            return None
    return _machine_id_from(_rd(sb_path), _rd(mos_path))


def _machine_id_from(sb_data, mos_data):
    """同上, 但基于**内容字节**: (server_ip, internal_cidr, cert_dir)。

    事务里现网那一份必须走这个 —— 内容来自 read_for_update(带前置 sha), 再去读一次文件就等于
    绕过前置条件(读到的可能已经是别人改过的了)。"""
    ip = cidr = certdir = None
    try:
        c = json.loads((sb_data or b"").decode("utf-8"))
        for r in c.get("route", {}).get("rules", []):
            if r.get("action") == "reject":
                for x in r.get("ip_cidr", []):
                    if x.endswith("/32") and not x.startswith("127."):
                        ip = x.split("/")[0]
    except Exception:  # noqa: BLE001
        pass
    try:
        t = (mos_data or b"").decode("utf-8")
        m = re.search(r'ips:\s*\[\s*"([^"]+)"', t); cidr = m.group(1) if m else None
        m = re.search(r'cert:\s*"([^"]+)"', t); certdir = os.path.dirname(m.group(1)) if m else None
        if not ip:
            m = re.search(r'black_hole\s+([0-9.]+)', t); ip = m.group(1) if m else None
    except Exception:  # noqa: BLE001
        pass
    return ip, cidr, certdir

def _platform_sanitize_model(cfg):
    """把 model 按**本机平台**净化。备份可能来自另一平台, 或是本机平台清理**之前**的旧档 ——
    恢复不做这一步的话, iOS 机会被带回 GMS 5228-5230 入站(iOS 走 APNs, 根本用不到),
    而且要等下一次 root 管理命令触发迁移才清掉。返回是否改动。"""
    if _platform() != "ios":
        return False   # Android 缺 GMS 入站由 migrate_singbox_gms 补, 不在这里加
    ib = cfg.get("inbounds") or []
    keep = [i for i in ib if i.get("tag") not in ("in-gms-5228", "in-gms-5229", "in-gms-5230")]
    if len(keep) == len(ib):
        return False
    cfg["inbounds"] = keep
    return True


def _managed_rulesets(meta):
    """从 rs_meta 解析"受管规则集" → {规则集名: 文件名}。

    文件名只认 basename, 且只接受当前支持的 .json / .mrs —— 目录、绝对路径、../、重复
    basename、以及格式与扩展名对不上的一律抛错(调用方据此整包拒绝)。历史遗留的 .srs 属于
    sing-box 时代的二进制格式, mihomo 读不了, 这里明确拒绝而不做隐式转换。"""
    out, seen = {}, {}
    for name, info in sorted((meta or {}).items()):
        if not isinstance(info, dict):
            raise ValueError("规则集 %s 的元数据不是对象" % name)
        fmt = str(info.get("format") or "")
        leaf = os.path.basename(str(info.get("path") or ""))
        if not leaf:
            leaf = name + (".mrs" if fmt == "mrs" else ".json")
        raw = str(info.get("path") or "")
        # 备份里的路径是**那台机器**上的绝对路径, 不能拿本机 RS_DIR 直接比; 但形态必须干净:
        # 反斜杠、`..`、双斜杠、非规范化写法、以及不是"规则集目录 + 单个文件名"的一律拒。
        # 落盘用的永远是校验过的 basename + 本机固定目录, **绝不用归档给的路径**。
        if raw:
            if "\\" in raw:
                raise ValueError("规则集 %s 的路径含反斜杠, 拒绝" % name)
            if any(seg == ".." for seg in raw.split("/")):
                raise ValueError("规则集 %s 的路径含 .., 拒绝" % name)
            if "//" in raw or raw != os.path.normpath(raw):
                raise ValueError("规则集 %s 的路径不是规范化形态(%s), 拒绝" % (name, raw))
            # 目录部分必须**正好**是生产规范目录, 或本机 RS_DIR(测试/镜像沙箱把整棵树挪了根)。
            # 只用 endswith 会放过 /evil/etc/sing-box/rs/foo.json 这种"看起来像"的路径。
            d = os.path.dirname(raw)
            if d not in (_RS_DIR_CANON, RS_DIR.rstrip("/")) or os.path.basename(raw) != leaf:
                raise ValueError("规则集 %s 的路径不是「规则集目录 + 单个文件名」, 拒绝" % name)
        if not _RS_LEAF_RE.match(leaf):
            raise ValueError("规则集 %s 的文件 %s 不是当前支持的 .json/.mrs" % (name, leaf))
        want = "mrs" if leaf.endswith(".mrs") else "json"
        if want == "mrs" and fmt != "mrs":
            raise ValueError("规则集 %s: 扩展名是 .mrs 但格式记的是 %s" % (name, fmt or "空"))
        if want == "json" and fmt not in ("source", "classical", "text", ""):
            raise ValueError("规则集 %s: 扩展名是 .json 但格式记的是 %s" % (name, fmt))
        if leaf in seen:
            raise ValueError("规则集 %s 与 %s 用了同一个文件名 %s" % (name, seen[leaf], leaf))
        seen[leaf] = name
        out[name] = leaf
    return out


def _restore_ruleset_plan(tmp, cur_meta, bak_meta):
    """算出规则集的落盘计划: {文件名: bytes|None}(None = 删除), 外加给用户看的提示。

    受管集合 = 现网 rs_meta ∪ 备份 rs_meta:
      · 备份里有内容的 → 写入;
      · 只有现网元数据管着、备份的目标状态里没有的 → 删除(才叫"恢复到备份那一刻");
      · 两份元数据都不管的文件(用户自己丢进 rs/ 的)→ **不动**。
    整个 rs 目录不再 rmtree + copytree —— 那会连用户自己的文件一起毁掉, 也没法逐文件回滚。"""
    cur_files = _managed_rulesets(cur_meta)
    bak_files = _managed_rulesets(bak_meta)
    plan, notes = {}, []
    src_dir = os.path.join(tmp, RESTORE_RS_PREFIX.rstrip("/"))
    for name, leaf in sorted(bak_files.items()):
        src = os.path.join(src_dir, leaf)
        if not os.path.isfile(src) or os.path.islink(src):
            raise ValueError("备份的元数据里有规则集 %s, 但归档里没有对应文件 %s" % (name, leaf))
        with open(src, "rb") as f:
            plan[leaf] = f.read()
    for name, leaf in sorted(cur_files.items()):
        if leaf not in plan:
            plan[leaf] = None                     # 备份那一刻已经没有它了 → 删除
    if os.path.isdir(src_dir):
        extra = sorted(x for x in os.listdir(src_dir)
                       if x not in plan and os.path.isfile(os.path.join(src_dir, x)))
        if extra:
            notes.append("备份里有 %d 个不在元数据里的规则集文件, 已忽略(元数据与文件必须一致)"
                         % len(extra))
    return plan, notes


def restore_from(data):
    """从 Telegram 收到的备份包恢复配置。

    分两段:
      ① 锁外: 安全解包 + 白名单/限额/类型校验 + **组装候选**(含身份替换、面板与平台净化、
         规则集并集计划)。这一段一个生产文件都不碰, 任何问题都在动手之前退出;
      ② 一笔 pdgtx 事务(mode=repair): model / mosdns 配置 / direct·hijack / rs_meta /
         受管规则集 / 派生的 mihomo 配置一起校验、一起落盘, 再 restart mihomo + mosdns,
         失败整体回滚, 崩溃可 `pdg tx recover` 收尾。

    repair 模式的含义(本轮已收紧): 允许"操作前就坏的硬门"保持原状并告警 —— 恢复的典型场景
    正是现在坏着; 但**操作前好、操作后坏一律回滚**, 修复模式没有制造新故障的权力。"""
    try:
        tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except Exception:  # noqa: BLE001
        return False, "不是有效的 .tar.gz 备份文件"
    tmp = tempfile.mkdtemp(prefix="pdgrs")
    try:
        # 安全解包: 白名单内的普通文件才落地, 链接/设备/FIFO 一律不产生, 逐个 resolve 限定在
        # tmp 内, 并有体积/数量上限。备份包来自 Telegram(外部输入), 不能用不受限的 extract。
        try:
            _safe_extract(tar, tmp)
        except Exception as e:  # noqa: BLE001
            return False, "备份包不安全或已损坏, 拒绝恢复: %s" % e
        return _restore_commit(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



def _reapply_explicit_proxy(mos_bytes, cur_bytes):
    """恢复 v1.7.0 及更早的备份时, 把「明确代理优先于 geosite_cn」这层重新补回候选里。

    备份里的 mosdns 配置是**原样**写回去的。一份 v1.7.0 时代的备份没有 explicit_proxy,
    恢复之后用户点名指到出口的域名就又会被上游 geosite 抢先判成直连 —— 而恢复本身报的是
    "✅ 已恢复", 没有任何一处报错, 只有事后跑 doctor 才看得出来。这正是 v1.7.1 要消灭的
    那类静默退化, 不能在恢复这条路上又漏回去。

    补的动作复用 lib/mosdns.sh 里那一份编辑器(单一真源, 不在 Python 里另写一遍)。备份是
    自定义形态、编辑器认不出时**不猜着改**: 保留备份原样, 但把这件事写进恢复结果里告诉用户。
    返回 (候选内容, 给用户的提示或 None)。
    """
    if b"qname $explicit_proxy" in mos_bytes:
        return mos_bytes, None
    if cur_bytes and b"qname $explicit_proxy" not in cur_bytes:
        return mos_bytes, None          # 现网本来就没有 → 这次恢复没造成退化, 交给迁移/doctor
    sip = ""
    m = re.search(rb"black_hole ([0-9.]+)", mos_bytes)
    if m:
        sip = m.group(1).decode()
    d = tempfile.mkdtemp(prefix="pdgep")
    try:
        cand = os.path.join(d, "config.yaml")
        with open(cand, "wb") as f:
            f.write(mos_bytes)
        r = subprocess.run(
            ["bash", "-c",
             'set -uo pipefail; source "$1"/lib/mosdns.sh; _mosdns_explicit_proxy "$2" "$3"',
             "_", PDG_REPO, cand, sip],
            capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            return mos_bytes, ("⚠️ 备份中的 mosdns 配置经过自定义，未能自动补充「指定域名优先」设置。"
                               "指定了出口的域名可能仍会直连。\n"
                               "详情请运行 <code>sudo pdg doctor</code>，查看「指定域名优先级」。")
        with open(cand, "rb") as f:
            out = f.read()
        if out == mos_bytes:
            return mos_bytes, None
        return out, "ℹ️ 备份来自旧版本，已自动补充「指定域名优先」设置。"
    except Exception:  # noqa: BLE001
        return mos_bytes, ("⚠️ 未能检查备份中的分流优先级，未做改动。"
                           "详情请运行 <code>sudo pdg doctor</code>，查看「指定域名优先级」。")
    finally:
        shutil.rmtree(d, ignore_errors=True)



class _IosRestoreRefused(Exception):
    """备份里的 iOS 三件套没通过联合校验。整笔恢复就此打住(理由见 _stage_ios_profile)。"""


def _stage_ios_profile(t, tmp):
    """把备份里的 iOS 描述文件生命周期挂进这笔事务。返回 (恢复了什么, 提示或 None)。

    判据与"要把这一组变成什么样子"都在 iosstate(plan_from_tree / stage_plan)—— 救援平面
    和 CLI 回滚走的是**同一份**。这里只负责把结论翻译成给用户看的话。

    关键是"缺失也要表达成删除": 归档里没有 previous, 不等于"别动现网那份", 恰恰等于"备份
    那一刻没有上一版"。只 stage 归档里存在的文件, 会把一份 rev1 的备份恢复成"记录说 rev1、
    盘上还躺着 rev2 的 previous" —— 恢复完就是一个自相矛盾的状态, 而且不报错。

    不通过就抛 _IosRestoreRefused: **整笔恢复**失败, 而不是"跳过 iOS 那部分继续恢复"。
    理由是这三份和 config.json 来自同一个包 —— 这个包的 iOS 那一组要么自相矛盾、要么带着
    本项目不会生成的 payload, 那就没有理由单独相信它的网关配置部分; 而"成功了但少恢复了
    一样东西"留下的机器状态, 用户不会知道。

    旧格式备份(只有记录、没有产物)仍按既有口径处理: 认出来、如实说明, 不伪装成完整恢复。
    previous 那一版用的根证书只在产物里有正文, 元数据里只有指纹 —— 它丢了就真的没了。
    """
    # "这份包含不含这一组"由 iosstate.plan_restore 统一判(三件全无才算不含; 只有产物、没有
    # 记录 = 这一组坏了)。这里只负责先看看**有没有必要**把 iosstate 拉进来。
    if not any(os.path.isfile(os.path.join(tmp, q.lstrip("/")))
               for q in (IOS_META, IOS_CURRENT, IOS_PREVIOUS)):
        return None, None                       # 三件全无 → 不动现网的任何一份
    if iosstate is None:                        # Android: 根本没有这套模块
        raise _IosRestoreRefused(
            "备份中包含 iOS 描述文件，但本机为 Android 平台，无法校验。未恢复，当前配置未改动。")
    try:
        plan, note = iosstate.plan_from_tree(tmp)
    except iosstate.StateError as e:
        raise _IosRestoreRefused(str(e))
    except OSError as e:
        raise _IosRestoreRefused("无法读取备份中的 iOS 描述文件(%s)" % e.strerror)
    if plan is None:
        return None, None
    staged = iosstate.stage_plan(t, plan)
    if not staged:
        return None, note                       # 与现网完全一致, 一个字节都不用动
    return iosstate.plan_summary(plan), note


def _restore_commit(tmp):
    """把解包出来的内容组装成候选并提交一笔事务。返回 (ok, msg)。"""
    newsb = os.path.join(tmp, "etc/sing-box/config.json")
    newmos = os.path.join(tmp, "etc/mosdns/config.yaml")
    if not os.path.exists(newsb):
        return False, "备份里没有网关配置(config.json), 拒绝恢复"
    tx = _pdgtx()
    try:
        t = tx.Tx(source="bot", op="restore", mode="repair")
    except Exception as e:  # noqa: BLE001
        return False, "无法开始配置事务(%s)" % type(e).__name__
    notes = []
    try:
        cur_sb, sb_sha = t.read_for_update("model")
        cur_mos, mos_sha = t.read_for_update("mosdns_conf")
        cur_meta_raw, meta_sha = t.read_for_update("rs_meta")
        # 机器感知: 用「本机」身份覆盖备份带来的 server_ip / 内网卡段 / 证书路径。这样跨机导入
        # 只搬出口+分流+规则集, 不会把别人的 IP/证书路径搬来搞错位。现网那一份取自
        # read_for_update 的内容(带前置 sha), 不再单独读文件。
        cur_id = _machine_id_from(cur_sb, cur_mos)
        bak_id = _machine_id(newsb, newmos)
        subs = [(bak_id[i], cur_id[i]) for i in range(3)
                if bak_id[i] and cur_id[i] and bak_id[i] != cur_id[i]]
        kept = [cur_id[i] for i in range(3)
                if bak_id[i] and cur_id[i] and bak_id[i] != cur_id[i]]

        def _subbed(path):
            try:
                with open(path, "rb") as f:
                    txt = f.read().decode("utf-8")
            except OSError:
                return None
            for old, new in subs:
                txt = txt.replace(old, new)
            return txt.encode("utf-8")

        sb_new = _subbed(newsb)
        try:
            cfg = json.loads(sb_new.decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            return False, "备份里的网关配置不是合法 JSON(%s)" % type(e).__name__
        # 面板是临时运行态, 不随备份恢复; 平台净化要赶在校验/落盘之前
        _panel_sanitize_config(cfg)
        _platform_sanitize_model(cfg)
        t.stage("model", _model_bytes(cfg), expect=sb_sha)
        restored = ["config.json"]
        mos_new = _subbed(newmos) if os.path.exists(newmos) else None
        if mos_new is not None:
            mos_new, ep_note = _reapply_explicit_proxy(mos_new, cur_mos)
            if ep_note:
                notes.append(ep_note)
            t.stage("mosdns_conf", mos_new, expect=mos_sha)
            restored.append("mosdns/config.yaml")
        # 可选文件: **备份里有才恢复**, 缺了就保持现网(绝不擅自清空)
        for arc, target in (("etc/mosdns/rules/custom_direct.txt", "mosdns_rule:custom_direct.txt"),
                            ("etc/mosdns/rules/custom_hijack.txt", "mosdns_rule:custom_hijack.txt")):
            src = os.path.join(tmp, arc)
            if os.path.isfile(src):
                with open(src, "rb") as f:
                    t.stage(target, f.read())
                restored.append(os.path.basename(arc))
        bak_meta_path = os.path.join(tmp, "opt/pdg-bot/rulesets.json")
        if os.path.isfile(bak_meta_path):
            with open(bak_meta_path, "rb") as f:
                bak_meta_raw = f.read()
            try:
                bak_meta = json.loads(bak_meta_raw.decode("utf-8"))
                cur_meta = json.loads(cur_meta_raw.decode("utf-8")) if cur_meta_raw else {}
                plan, notes = _restore_ruleset_plan(tmp, cur_meta, bak_meta)
            except ValueError as e:
                return False, "备份里的规则集不能恢复: %s" % e
            except Exception as e:  # noqa: BLE001
                return False, "备份里的规则集元数据无法解析(%s)" % type(e).__name__
            t.stage("rs_meta", bak_meta_raw, expect=meta_sha)
            restored.append("rulesets.json")
            for leaf, blob in sorted(plan.items()):
                t.stage("ruleset:" + leaf, blob)
            n_del = sum(1 for v in plan.values() if v is None)
            restored.append("规则集 %d 个(删除 %d 个)" % (len(plan) - n_del, n_del))
            # 规则集换了, 派生的劫持表也得跟着重算 —— 否则恢复完 gfw 模式下那些 RULE-SET
            # 规则又变成死的。按**本次要落盘的候选**算, 不是磁盘上的旧档。
            rs_blobs = {}
            for nm, inf in (bak_meta or {}).items():
                leaf_ = os.path.basename(str((inf or {}).get("path") or ""))
                if leaf_ and plan.get(leaf_) is not None:
                    rs_blobs[nm] = plan[leaf_]
            hj_data, hj_undrivable = ruleset_hijack_text(bak_meta, rs_blobs)
            t.stage("mosdns_rule:ruleset_hijack.txt", hj_data)
            restored.append("ruleset_hijack.txt")
            if hj_undrivable:
                notes.append("ℹ️ .mrs 规则集无法派生劫持表, gfw 模式下不会命中: "
                             + "、".join(str(x) for x in hj_undrivable[:4]))
        # iOS 描述文件三件套(记录 + 两份产物)进**同一笔**事务: 要么整组换过去, 要么一个都
        # 不动。分开恢复会造出"记录说第 2 版、盘上躺着第 3 版"这种自相矛盾的状态, 而那之后
        # 每一次判定都建立在一个不成立的前提上 —— 界面上却什么都不会报错。
        ios_done, ios_note = _stage_ios_profile(t, tmp)
        if ios_done:
            restored.append(ios_done)
        if ios_note:
            notes.append(ios_note)
        t.derive("mihomo_cfg", _mihomo_derive)
        # 服务动作由**本次真正落盘的目标**推导, 与救援平面共用同一份映射(pdgtx.actions_for_targets)
        # —— 两处各写一套 if/else 迟早会漂移成"同样的恢复, 一边重启一边不重启"。
        # mihomo_cfg 是派生目标, 显式计入(derive 的产物不在 staged 列表里)。
        for _a in tx.actions_for_targets(list(t.targets) + ["mihomo_cfg"]):
            t.service(_a)
        res = t.commit()
    except _IosRestoreRefused as e:
        # 点名是哪一道门 —— 不通过时用户唯一能做的判断是"这份备份能不能用", 一句
        # "恢复失败" 帮不了他。现网一个字节都没被改(事务还没提交)。
        return False, ("⛔ 备份未通过检查，未恢复，当前配置未改动。\n%s"
                       % tx.redact(str(e)))
    except tx.TxBusy:
        return False, BUSY_MSG
    except tx.TxRefused as e:
        return False, tx.redact(str(e))
    except tx.TxError as e:
        return False, "配置事务内部错误: %s" % tx.redact(str(e))
    except Exception as e:  # noqa: BLE001
        return False, "恢复过程出错(%s), 未提交任何改动" % type(e).__name__
    finally:
        # 候选阶段 return / 抛异常时把这笔事务收尾成 ABORTED 并删掉候选材料 ——
        # 否则会留下 PREPARING 目录, 里面的候选 model 还带着出口凭据。已进入
        # APPLYING/OBSERVING 的不受影响(那是现网被动过的证据, 必须留给 recover)。
        t.abort_unstarted()
    tail = ("\n" + "\n".join(notes)) if notes else ""
    if res["state"] == tx.COMMITTED:
        msg = "已恢复: " + ", ".join(restored) + "\n已重启 " + _core_svc() + " + mosdns"
        if subs:
            msg += "\n（来自其他服务器的备份: 已保留本机的 " + "、".join(kept) + "，仅导入出口、分流和规则集）"
        if res.get("warnings"):
            msg += "\n⚠️ " + "; ".join(res["warnings"])
        return True, msg + tail
    if res["state"] == tx.ROLLBACK_FAILED:
        return False, ("恢复失败(%s)\n⚠️ 回滚未完成, 未恢复项: %s\n事务材料已保留, 请运行 "
                       "<code>sudo pdg tx recover %s</code>"
                       % (res.get("error", ""), "、".join(res.get("rollback_failed_items") or []) or "(未知)",
                          res["txid"])) + tail
    return False, ("恢复失败(%s)\n已恢复到操作前的配置和服务状态。"
                   % res.get("error", "")) + tail


# ── 文案 ──
_DOT_HOST = None

def _dot_host():
    """DoT 域名 —— 从**证书的 CN** 取, 证书路径复用 checks._cert_path()。

    以前这里只认写死的默认路径 /etc/mosdns/certs/fullchain.pem, 读不到就把结果吞成 "?"。
    两个毛病叠在一起:
      · 证书未必在那儿。`.153` 上它在 /etc/dnsdist/certs/(早期 dnsdist 时代留下的路径),
        mosdns 配置里明写着 `cert:` 指向哪 —— checks._cert_path() 正是从那里读的, doctor
        因此一直找得对, 只有 Bot 找不到。同一件事两份实现, 一份对一份错;
      · 找不到时给 "?"。用户照着 Bot 显示去配 Android 私密 DNS, 拿到的是一个问号 ——
        必然配不上, 而 Bot 那边看不出任何异常。宁可说"读不到", 不许编一个看起来像答案的东西。
    """
    global _DOT_HOST
    if _DOT_HOST is None:
        try:
            import checks
            cert = checks._cert_path()
        except Exception:  # noqa: BLE001
            cert = CERT
        try:
            out = sh(["openssl", "x509", "-in", cert, "-noout", "-subject"]).stdout
            m = re.search(r"CN\s*=\s*([A-Za-z0-9.*-]+)", out)
            _DOT_HOST = m.group(1) if m else None
        except Exception:  # noqa: BLE001
            _DOT_HOST = None
        if _DOT_HOST is None:
            # 明说读不到, 并给出查的是哪个路径 —— 用户据此能自己看一眼
            _DOT_HOST = "(无法读取 DoT 域名: 证书 %s 不可读)" % cert
    return _DOT_HOST

def _server_ip():
    try:
        for r in load()["route"]["rules"]:
            if r.get("action") == "reject":
                for cidr in r.get("ip_cidr", []):
                    if not cidr.startswith("127."):
                        return cidr.split("/")[0]
    except Exception:  # noqa: BLE001
        pass
    return "?"

def _groups_desc(c):
    g = [o for o in c["outbounds"] if o.get("type") == "urltest"]
    return "\n".join(f"🔀 故障组 <b>{o['tag']}</b>: {' › '.join(o.get('outbounds', []))}" for o in g)

def _adblock_line():
    """主状态页那一行。文案来自 CLI(`pdg adblock status-line`), Bot 不自己拼 ——
    两处措辞迟早有一处会把"表的大小"说成"命中次数", 而本项目没有命中统计。"""
    try:
        r = sh([PDG_CLI, "adblock", "status-line"])
        out = (r.stdout or "").strip().splitlines()
        return out[-1] if out and r.returncode == 0 else "(无法读取)"
    except Exception:                                        # noqa: BLE001
        return "(无法读取)"


def status_text():
    svc = _core_svc()
    _st = sh(["systemctl", "is-active", "mosdns", svc, "pdg-bot"]).stdout.split()
    _states = dict(zip(["mosdns", svc, "pdg-bot"], _st + ["?", "?", "?"]))
    def dot(s):
        return "🟢" if _states.get(s) == "active" else "🔴"
    c = load(); exits = exit_tags(c)
    g = _groups_desc(c)
    final = c["route"].get("final")
    nrules = sum(1 for r in c["route"]["rules"] if r.get("outbound"))
    split = "国内直连" + (f" / {nrules} 条分流规则" if nrules else "") + f"，其余使用 {final}"
    return ("🖥 <b>PrivDNS Gateway</b>\n\n"
            f"{dot('mosdns')} mosdns（DNS 分流, 带缓存）\n"
            f"{dot(svc)} {svc}（流量出口）\n"
            f"{dot('pdg-bot')} pdg-bot（管理）\n\n"
            f"📡 DoT: <code>{_dot_host()}:853</code>（{'iOS 描述文件' if _platform() == 'ios' else 'Android 私密 DNS'}）\n"
            f"🌐 IP: <code>{_server_ip()}</code>\n"
            f"📤 出口({len(exits)}): {', '.join(exits)}\n"
            + (g + "\n" if g else "")
            + f"🎯 默认出口: <b>{final}</b>\n"
            f"📚 规则集: {len(_rs_meta())} 个\n"
            f"🌏 分流: {split}\n"
            f"🛡 去广告: {_adblock_line()}")

def exits_text():
    c = load(); lines = []
    for o in proxy_outbounds(c):
        lines.append(f'• <b>{o["tag"]}</b>  {o["type"]}  {o.get("server")}:{o.get("server_port")}')
    for o in c["outbounds"]:
        if o.get("type") == "direct":
            lines.append(f'• <b>{o["tag"]}</b>  direct（本机直出）')
        elif o.get("type") == "urltest":
            lines.append(f'• <b>{o["tag"]}</b>  故障组 → {" › ".join(o.get("outbounds", []))}')
    return "出口:\n" + ("\n".join(lines) or "(无)")

def rules_text():
    c = load(); lines = []; m = _rs_meta()
    for r in c["route"]["rules"]:
        if "outbound" not in r:
            continue
        if r.get("rule_set"):
            sets = ", ".join(f'{_rs_label(n, m)} · {m.get(n, {}).get("count", "?")}条' for n in _rs_names(r))
            lines.append(f'→ <b>{r["outbound"]}</b>: [规则集 {sets}]')
        else:
            doms = r.get("domain_suffix", []) + r.get("domain", [])
            if doms:
                lines.append(f'→ <b>{r["outbound"]}</b>: ' + ", ".join(doms[:12]) + (" …" if len(doms) > 12 else ""))
    txt = "分流规则:\n" + ("\n".join(lines) or f"暂无分流规则，全部使用默认出口 {c['route'].get('final')}")
    d = _read_direct()
    if d:
        txt += "\n\n自定义直连: " + ", ".join(d[:20])
    return txt

# ── 内网面板(方案 B) ─────────────────────────────────────────────────────────
# bot 侧只做**外调**: 真正的判据(门一/门二/门三、证书 SAN、事务)全在 `pdg lan` 里。
# 在这里另写一份校验的话, CLI 与 bot 迟早给出不同的答案, 而不一致的方向是"一处拦一处不拦"。
LAN_CLI = "/usr/local/bin/pdg"
LAN_BACK = {"inline_keyboard": [[{"text": "⬅️ 返回内网面板", "callback_data": "nav:lan"}],
                                [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
# 友好词 → pdg lan add 的开关。用中文/短词是因为这几个开关的含义要在按钮说明里讲得清,
# 而 `--rewrite-location` 这种在手机上敲很烦。
_LAN_FLAGS = {
    "insecure": "--insecure", "不校验证书": "--insecure",
    "no-insecure": "--no-insecure", "校验证书": "--no-insecure",
    "location": "--rewrite-location", "跳转": "--rewrite-location",
    "referer": "--fix-referer", "来源": "--fix-referer",
    "oldtls": "--legacy-tls", "老tls": "--legacy-tls",
}


def _nocolor(text):
    """去掉命令行输出里的颜色码 —— Telegram 不认, 会露成乱码。要截断时先去再截, 免得截在码中间。"""
    return re.sub(r"\x1b\[[0-9;]*m", "", text or "")


def _lan(args, timeout=120):
    """跑 `pdg lan …`, 返回 (rc, 合并输出)。输出去掉颜色码 —— Telegram 里那些是乱码。"""
    try:
        p = subprocess.run([LAN_CLI, "lan"] + list(args),
                           capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return 1, "执行失败: %s" % e
    return p.returncode, _nocolor(out).strip()


def _lan_panels():
    """面板表里的 (name, host)。读不到返回空 —— 没配过这个功能时它本来就不存在。"""
    try:
        with open(LAN_TABLE_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    return [(p.get("name"), p.get("host")) for p in (d.get("panels") or [])
            if isinstance(p, dict) and p.get("name")]


LAN_CERT = "/etc/pdg-lan/certs/panel.crt"


def _lan_cert_sans():
    """现有证书覆盖的域名集合。读不出来返回 None(表示"不知道", 与"一个都没覆盖"要分开)。"""
    try:
        p = subprocess.run(["openssl", "x509", "-in", LAN_CERT, "-noout",
                            "-ext", "subjectAltName"], capture_output=True, text=True, timeout=8)
    except Exception:  # noqa: BLE001
        return None
    if p.returncode != 0:
        return None
    return {x.strip().replace("DNS:", "")
            for x in (p.stdout or "").replace("\n", ",").split(",") if "DNS:" in x}


def lan_open_kb():
    """面板的**直达按钮**: Telegram 的 url 按钮点一下就开浏览器, 省掉手输一长串地址。

    只放域名, 不放内网 IP —— 内网 IP 在手机上本来就打不开(那是家里的地址, 手机在外面),
    放上去只会让人点了之后一脸问号。要看上游地址在「📋 面板列表」里。

    **证书没覆盖到的面板要标出来。**所有面板共用一张 SAN 证书, 新加的面板在重签之前
    名字不在证书里 —— 按钮长得和能用的一模一样, 点下去却是证书错误。让人自己去猜
    "为什么这个打不开"是不对的, 按钮上就该写着。
    """
    ps = _lan_panels()
    sans = _lan_cert_sans()
    def _mark(n_, h_):
        if sans is not None and h_ not in sans:
            return "⚠️ %s (待重签)" % n_
        return "🔗 %s" % n_
    rows = [[{"text": _mark(n_, h_), "url": "https://%s" % h_}] for n_, h_ in ps if h_]
    # 两个一行, 面板多的时候不至于拉很长
    packed = []
    for i in range(0, len(rows), 2):
        packed.append([r[0] for r in rows[i:i + 2]])
    packed.extend(_back_rows(LAN_BACK))
    return {"inline_keyboard": packed}


def lan_list_text():
    rc, out = _lan(["list"])
    n = len(_lan_panels())
    if n == 0:
        return ("🏠 <b>内网面板</b>\n\n尚未添加面板。\n\n"
                "添加后，可在外出时用手机打开家中设备的管理页面（如路由器、NAS），手机无需安装 App。\n"
                "家中需要有一台保持开机的设备，运行 Tailscale 子网路由。")
    return "🏠 <b>内网面板</b>（%d 个）\n\n<pre>%s</pre>" % (n, _esc(out[:3000]))


def lan_status_text():
    rc, out = _lan(["status"])
    return "🏠 <b>内网面板状态</b>\n\n<pre>%s</pre>" % _esc(out[:3500])


def lan_add_line(line):
    """一行文本 → `pdg lan add …`。格式与 add_group 同风格(本项目的既有惯例是单行输入)。

        名字 域名 上游 [选项…]

    选项用友好词而不是 --long-flag: 手机上敲 `--rewrite-location` 太难受。
    **不在这里做校验** —— 门二在 `pdg lan add` 那侧, 它拒绝时的说明本来就写给人看。
    """
    p = line.split()
    if len(p) < 3:
        return False, ("格式: <b>名字 域名 上游 [选项…]</b>\n"
                       "例: <code>nas nas.example.com https://192.168.1.50 insecure 跳转 来源</code>\n\n"
                       "选项(可多选):\n"
                       "• <code>insecure</code> 上游是 https 且自签证书时必填(或 <code>校验证书</code>)\n"
                       "• <code>跳转</code>: 打开后会跳转到内网 IP 的设备使用\n"
                       "• <code>来源</code>: 会校验访问来源（Referer/Origin）的设备使用\n"
                       "• <code>老tls</code>: 加密方式较旧的设备使用（打开时报 502）")
    name, host, target = p[0], p[1], p[2]
    args = ["add", "--name", name, "--host", host, "--target", target]
    for w in p[3:]:
        f = _LAN_FLAGS.get(w.lower())
        if not f:
            if w.lower().startswith("magicpath=") or "=" in w:
                args += ["--entry-query", w]; continue
            return False, "无法识别的选项: <code>%s</code>\n可用: %s" % (
                _esc(w), ", ".join(sorted(set(_LAN_FLAGS))))
        args.append(f)
    rc, out = _lan(args)
    return rc == 0, "<pre>%s</pre>" % _esc(out[:3000])


def kb_pick(prefix, tags, back=BACK):
    rows = [[{"text": t, "callback_data": f"{prefix}:{t}"}] for t in tags]
    rows.extend(_back_rows(back))
    return {"inline_keyboard": rows}

def kb_pick_named(prefix, items, back=BACK):
    """items=[(value, 显示文字)]: 按钮显示文字, 回调用 value。"""
    rows = [[{"text": label, "callback_data": f"{prefix}:{value}"}] for value, label in items]
    rows.extend(_back_rows(back))
    return {"inline_keyboard": rows}

# ── 回调 (原地编辑) ──
# ── 📡 手机链路测试 (6.1C) ───────────────────────────────────────────────────
# 只把 6.1B 已经做完的东西接到手机能点的地方: 会话协议、来源判定、状态模型全部复用
# linksess / linkstat。这里**不**产生任何新的判据 —— 一旦 Bot 自己算一套, 它和 CLI 迟早
# 说不一样的话, 而用户只看得到 Bot 那一份。
#
# 能证明的只有两件事: 网关观察到本次会话的 HTTP 请求; 该请求来源在不在配置的内网卡段。
# 推不出 DoT / SIM/APN / 移动网络 / 整体联网 / 分流出口是否正常, 也不能断定请求一定来自
# 用户本人的手机(任何拿到那条链接的人都能打开它)。
LINK_INTRO = (
    "📡 <b>手机链路测试</b>\n\n"
    "这项测试只确认手机能否通过内网卡访问网关，以及请求来源是否位于配置的内网卡段。"
    "它不能证明 DoT、SIM/APN 或整体联网正常。")
LINK_START_HINT = ("请关闭普通 Wi-Fi，保留内网卡，然后打开测试页。"
                   "链接 5 分钟内有效，只能使用一次。")
LINK_WAITING = "尚未收到本次测试请求。"
LINK_INSIDE = ("✅ 网关已收到本次 HTTP 测试请求。\n"
               "请求来源位于配置的内网卡段。\n"
               "这只证明 HTTP 测试请求到达网关，不代表 DoT、SIM/APN 或整体联网正常。")
LINK_OUTSIDE = ("⚠️ 网关已收到请求，但来源不在配置的内网卡段。\n"
                "请确认已关闭普通 Wi-Fi，并使用项目对应的内网卡。")
LINK_EXPIRED = "⌛ 本次测试已过期，请重新开始。"
# 会话状态写不下去。给用户的话里不放 /run、不放问号猜测、也不承诺"DNS 与代理不受
# 影响"—— 写不了 /run 的机器上那句话根本没法保证, 而用户拿它当结论就不会去查。
# 具体路径留在服务器端日志里(见 linktest_start), 那儿才有人能据此排查。
LINK_UNWRITABLE = ("⛔ 无法保存本次测试状态，因此测试未启动。\n"
                   "请运行 sudo pdg doctor 检查网关状态。")
# 没启动的原因不止"状态写不下去"一种 —— 按原因说, 不然用户会去查一个没坏的地方。
LINK_NOT_STARTED = {
    "NO_SERVER_IP": ("⛔ 取不到这台服务器的地址，因此测试未启动。\n"
                     "请运行 sudo pdg doctor 检查网关状态。"),
    "NO_INTERNAL_CIDR": ("⛔ 没有可用的内网卡段，因此测试未启动。\n"
                         "请运行 sudo pdg detect-cidr 重新识别。"),
}

# 结果页的键盘。带 token 的 URL 按钮**只在等待中的那一屏**出现, 出结果/取消/过期后一律撤掉。
LINK_BACK = {"inline_keyboard": [
    [{"text": "🔄 查看结果", "callback_data": "linktest:check"}],
    [{"text": "⬅️ 返回客户端", "callback_data": "nav:client"}],
    [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
LINK_DONE_KB = {"inline_keyboard": [
    [{"text": "📡 重新测试", "callback_data": "linktest"}],
    [{"text": "⬅️ 返回客户端", "callback_data": "nav:client"}],
    [{"text": "🏠 主菜单", "callback_data": "menu"}]]}

_linktest_waiters: dict[int, float] = {}     # chat -> 该会话的 expires_at(有界, 防重复点击)
_linktest_lock = threading.Lock()


def linkstat_collect(platform="both"):
    """服务器准备状态。单独包一层是为了让测试能换掉它, 而不必去桩 linkstat 内部。"""
    import linkstat
    return linkstat.collect(platform=platform)


def _link_server_blockers():
    """服务器侧的 FAIL 项。有就不建会话 —— 让用户拿着一条注定失败的链接去手机上折腾,
    只会把"服务器没起来"误诊成"手机有问题"。"""
    try:
        fs = linkstat_collect(platform=_platform())
    except Exception:  # noqa: BLE001
        return []                      # 采集不了就不当成阻塞项(它自己会在自检里报)
    import linkstat
    return [f for f in fs
            if f.get("status") == linkstat.FAIL and not linkstat.is_phone_evidence(f)]


def linktest_result_text():
    """当前会话的结论。**自动等待与手动查看共用这一个函数** —— 两套写法迟早说不一样的话。

    返回 (文案, 是否已终结)。终结 = 出了结果/过期/没会话, 后台不必再等。
    """
    import linksess
    st = linksess.status()
    sess = st.get("session")
    reason = st.get("reason")
    if sess is None:
        if reason == linksess.R_STATE_CORRUPT:
            return ("⛔ 测试记录已损坏，无法继续，请重新开始测试。", True)
        if reason == linksess.R_STATE_UNWRITABLE:
            return (LINK_UNWRITABLE, True)
        return ("当前没有进行中的测试。点「📡 手机链路测试」重新开始。", True)
    if not st.get("active"):
        return (LINK_EXPIRED, True)
    if sess.get("state") == "rate_limited" or (
            sess.get("invalid_attempts", 0) >= sess.get("max_invalid_attempts", 3)):
        return ("⛔ 无效尝试次数过多，本次测试已停止接受请求。\n"
                "请重新开始一次测试。", True)
    if not sess.get("http_consumed"):
        left = sess.get("remaining_secs", 0)
        return ("%s\n\n链接约 %d 秒后失效。完成后请点击「🔄 查看结果」。"
                % (LINK_WAITING, left), False)
    src = sess.get("source") or {}
    inside = src.get("inside_internal_cidr")
    seg = src.get("ipv4_16") or "未记录"
    if inside is True:
        return ("%s\n\n（来源网段 %s）" % (LINK_INSIDE, seg), True)
    if inside is False:
        return ("%s\n\n（来源网段 %s）" % (LINK_OUTSIDE, seg), True)
    return ("✅ 网关已收到本次 HTTP 测试请求。\n"
            "服务器未配置内网卡段，无法判断请求是否来自内网卡。\n"
            "这只证明 HTTP 测试请求到达网关，不代表 DoT、SIM/APN 或整体联网正常。"
            "\n\n（来源网段 %s）" % seg, True)


def _linktest_watch(chat, mid, expires_at):
    """有界、非阻塞地等结果。Bot 重启后这个等待就没了 —— 用户仍可用「🔄 查看结果」从
    /run 里读未过期的会话, 所以这里不做任何持久化。"""
    import linksess
    try:
        while time.time() < expires_at + 1:
            txt, done = linktest_result_text()
            if done:
                edit_only(chat, mid, txt, LINK_DONE_KB)
                return
            time.sleep(2)
        edit_only(chat, mid, LINK_EXPIRED, LINK_DONE_KB)
    finally:
        with _linktest_lock:
            _linktest_waiters.pop(chat, None)


def linktest_start(chat, mid):
    import linksess
    blockers = _link_server_blockers()
    if blockers:
        lines = "\n".join("• %s：%s" % (f["title"], f["detail"]) for f in blockers[:5])
        edit(chat, mid,
             "⛔ 服务器存在以下问题，请处理后再测试:\n\n%s\n\n"
             "为避免误判为手机问题，本次未开始测试。"
             % lines, LINK_DONE_KB)
        return
    # 重复点击: 已有等待中的会话就直接给现状, 不再建一个把上一个顶掉
    with _linktest_lock:
        busy_until = _linktest_waiters.get(chat, 0)
    if busy_until > time.time():
        txt, _done = linktest_result_text()
        edit(chat, mid, "本次测试还在进行中。\n\n" + txt, LINK_BACK)
        return
    okk, payload = linksess.start_session()
    if not okk:
        # 技术细节(含具体路径)只进服务器端日志: 那里有人能据此排查, 而且不含 token ——
        # payload 里带 token 原文的只有 step1_url, 失败时根本没有它。
        print("linktest: 会话未建立:", payload.get("error", ""), flush=True)
        edit(chat, mid, LINK_NOT_STARTED.get(payload.get("reason"), LINK_UNWRITABLE), LINK_DONE_KB)
        return
    # token 原文**只**出现在这个一次性按钮的 url 里, 正文与 callback data 都不带它
    kb = {"inline_keyboard": [
        [{"text": "🌐 打开测试页", "url": payload["step1_url"]}],
        [{"text": "🔄 查看结果", "callback_data": "linktest:check"},
         {"text": "✖️ 取消测试", "callback_data": "linktest:cancel"}],
        [{"text": "⬅️ 返回客户端", "callback_data": "nav:client"}],
        [{"text": "🏠 主菜单", "callback_data": "menu"}]]}
    edit(chat, mid, "%s\n\n%s\n\n%s" % (LINK_INTRO, LINK_START_HINT, LINK_WAITING), kb)
    with _linktest_lock:
        _linktest_waiters[chat] = payload["expires_at"]
    try:
        _EXEC.submit(_linktest_watch, chat, mid, payload["expires_at"])
    except Exception:  # noqa: BLE001   执行器满/已关 → 撤掉占用, 用户仍可手动查看
        with _linktest_lock:
            _linktest_waiters.pop(chat, None)


def linktest_cancel(chat, mid):
    import linksess
    linksess.clear_state()
    with _linktest_lock:
        _linktest_waiters.pop(chat, None)
    edit(chat, mid, "已取消本次测试，测试链接立即失效。", LINK_DONE_KB)


PDG_CLI = "/usr/local/bin/pdg"
# 去广告结果码 → 给人看的话。**文案由结果码决定**, 不去猜 CLI 的自由输出:
# 那是"可信接口"这四个字的全部意义所在。
# 一次批量的域名上限。**从 adblock.py 读**, 不在这里再写一个数 —— 两处手写的数字必然
# 漂移, 而漂移的表现是 Bot 说"最多 100 个"而 CLI 在 50 个就拒了。
try:
    import adblock as _adblock_mod                           # noqa: E402
    BULK_MAX = _adblock_mod.LIMITS["max_bulk_domains"]
except Exception:                                            # noqa: BLE001
    BULK_MAX = 100

ADBLOCK_SAY = {
    "added": "✅ 已添加",
    "removed": "✅ 已删除",
    "already_exists": "ℹ️ 原本已存在，未改动",
    "not_found": "ℹ️ 原本不存在，未改动",
    "saved_inactive": "✅ 规则已保存，但去广告当前未启用，因此尚未生效。",
    "invalid_input": "❌ 不是一个合法域名，未做任何改动。",
    # 文件满了 ≠ 域名不合法。说成后者的话，用户会盯着一个完全合法的域名反复改，
    # 而真正要做的是删几条旧规则。这里必须说清是哪一件事，以及怎么脱身。
    "blocklist_full": "❌ 自定义规则已达上限，未添加。请先删除部分不再使用的规则。",
    "apply_failed_rolled_back": "❌ 应用失败，已回滚，规则未生效。",
    "rollback_incomplete": "⚠️ 应用失败且回滚未能完整完成 —— 需要在网关上人工核对。",
    # 抢不到全局锁。**一个字节都没动过**, 所以既不能说"失败并回滚"(那是在说改了又撤回),
    # 也不能说"已保存"。只说清是谁占着、以及可以重试。
    "ADBLOCK_BUSY": "⏳ 另一个 PDG 操作正在进行，本次没有修改任何规则，请稍后重试。",
}


def _adblock_cli(*args):
    """经**结构化 argv** 调可信 CLI, 取它最后一行 JSON。

    Bot 一个字节都不写规则文件, 也不解析中文文案 —— 只认闭集字段。解析不出 JSON 时
    fail-closed 当成失败, 不猜"大概成功了"。
    """
    r = sh([PDG_CLI, "adblock", *args])
    for line in reversed((r.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                d = json.loads(line)
            except Exception:  # noqa: BLE001
                break
            d["_rc"] = r.returncode
            return d
    return {"result": "apply_failed_rolled_back", "change": "none", "_rc": r.returncode or 1}


def _adblock_reply(d, act):
    """把闭集结果码翻成一句话。change 与 result 都要说到, 不能只说一半。"""
    res = d.get("result", "")
    parts = []
    if res in ("saved_inactive",) and d.get("change") in ("added", "removed"):
        parts.append("✅ 已" + ("添加" if d["change"] == "added" else "删除") + "。")
    parts.append(ADBLOCK_SAY.get(res, "❌ 操作失败，未做任何改动。"))
    if res == "applied":
        parts = ["✅ 已" + ("添加" if d.get("change") == "added" else "删除")
                 + ("，并已生效。" if d.get("restarted") else "，规则已生效（无需重启）。")]
    if d.get("overridden_by_allow"):
        parts.append("注意：该域名同时在你的放行名单里，放行优先，因此仍然不会被阻断。")
    return "\n".join(parts)


def _adblock_bulk(names):
    """批量加阻断规则。域名走 stdin(一行一个)—— 不走 argv, 条数由用户决定而 argv 有长度上限。"""
    try:
        r = sh([PDG_CLI, "adblock", "rule-add-many"], input="\n".join(names))
    except Exception:                                        # noqa: BLE001
        return {"result": "apply_failed_rolled_back", "results": [], "changed": 0}
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            return json.loads(line)
        except Exception:                                    # noqa: BLE001
            continue
    return {"result": "apply_failed_rolled_back", "results": [], "changed": 0}


def _adblock_bulk_reply(d):
    """批量结果 → 一条人话回执。

    逐条都要交代 —— 用户粘了 20 个域名, 只说"成功 18 个"等于让他自己去数是哪两个没进去。
    但也不能把 20 行全铺开: 成功的归成一个数, **没进去的逐条点名**, 那才是他要看的。
    """
    if d.get("result") in ADBLOCK_SAY:
        return ADBLOCK_SAY[d["result"]]
    if d.get("error") == "TOO_MANY":
        return ("❌ 一次最多 %d 个域名，未做任何改动。\n"
                "如需导入完整规则表，请使用「📚 规则集」添加链接。"
                % BULK_MAX)
    rs = d.get("results") or []
    if not rs:
        return "❌ 没有可处理的域名，未做任何改动。"
    added = [x for x in rs if x.get("change") == "added"]
    dup = [x for x in rs if x.get("change") == "none"]
    badr = [x for x in rs if x.get("error")]
    parts = []
    if added:
        parts.append("✅ 已添加 %d 个" % len(added))
    if dup:
        parts.append("ℹ️ %d 个原本已存在" % len(dup))
    for x in badr:
        why = ("已达上限" if x.get("error") == "BLOCKLIST_FULL" else "不是合法域名")
        parts.append("❌ <code>%s</code>：%s" % (html.escape(str(x.get("domain", "?"))[:80]), why))
    if not added and not dup and badr:
        parts.append("未做任何改动。")
    return "\n".join(parts)


def _adblock_sources():
    """当前生效的源与内置默认。读不到就返回两个空列表 —— 不编。"""
    r = sh([PDG_CLI, "adblock", "source", "list", "--json"])
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            d = json.loads(line)
        except Exception:                                # noqa: BLE001
            continue
        return (d.get("sources") or [], d.get("defaults") or [])
    return ([], [])


# 用的就是内置默认: 用户自己的列表是空的, 命令行那边删哪一条都会答"不在列表里"。
ADBLOCK_SRC_NONE = ("当前使用内置默认，没有可删除的自定义规则集。\n\n"
                    "如需更换，请点「➕ 添加规则集」；如需关闭去广告，请在去广告菜单点「🔴 停用」。")


def _adblock_src_menu_kb():
    return {"inline_keyboard": [
        [{"text": "➕ 添加规则集", "callback_data": "adblock:srcadd"},
         {"text": "➖ 删除规则集", "callback_data": "adblock:srcdel"}],
        [{"text": "↩️ 恢复内置默认", "callback_data": "adblock:srcreset"}],
        [{"text": "🔄 立即更新(下载并生效)", "callback_data": "adblock:srcupd"}],
        [{"text": "⬅️ 返回去广告", "callback_data": "adblock:menu"}],
    ]}


def _adblock_src_text():
    """子菜单正文顺带把当前源列出来 —— 不用再点一次才知道现在是什么。"""
    cur, dft = _adblock_sources()
    if not cur:
        return "📚 <b>规则集</b>\n\n(无法读取当前源列表)"
    same = cur == dft
    lines = ["📚 <b>规则集(第三方源)</b>", ""]
    lines.append("当前生效%s:" % ("(内置默认，未自定义)" if same else ""))
    lines += ["  • <code>%s</code>" % html.escape(u) for u in cur]
    if not same and dft:
        lines += ["", "内置默认(可用「恢复内置默认」回到这里):"]
        lines += ["  • <code>%s</code>" % html.escape(u) for u in dft]
    lines += ["", "修改后需点「🔄 立即更新」，下载完成后生效。"]
    return "\n".join(lines)


def _adblock_pending(chat, uid, kind):
    """建立待输入状态。值里带发起者 uid —— 状态本身是 chat 键(沿用既有约定),
    但**谁发起的就只有谁能完成**, 群里旁人发的下一条不算数。"""
    state[chat] = "adblock_%s:%s" % (kind, uid if uid is not None else "")


def handle_cb(chat, mid, data, uid=None):
    # 每次回调都推进这条消息的**用户意图版本**, 并作废还在飞的"检查更新"写入权。
    # thread-local 的版本号让 _remember_page 分得清"用户想看的页"与"后台迟到的写入" ——
    # 补绘据此收敛到最新意图, 而不是靠猜最近两条写入。
    _intent_tls.ver = _bump_intent(chat, mid)
    _upd_invalidate(chat, mid)
    try:
        return _handle_cb_inner(chat, mid, data, uid)
    finally:
        _intent_tls.ver = None


def _handle_cb_inner(chat, mid, data, uid=None):
    # ── 去广告(闭集 callback, 不接受任意动作名)────────────────────────────────
    if data.startswith("adblock:"):
        act = data.split(":", 1)[1]
        # 删除是"点按钮选一条", 按钮里放的是**下标** —— callback_data 只有 64 字节,
        # URL 放不下。下标在**点的那一刻**重新对照当前列表: 渲染与点击之间列表可能被另一条
        # 会话或 CLI 改过, 拿旧下标直接删等于删掉另一条。对不上就拒绝, 让用户重新进一次。
        if act.startswith("srcdel:"):
            state.pop(chat, None)
            cur, dft = _adblock_sources()
            raw = act.split(":", 1)[1]
            if cur and cur == dft:
                edit(chat, mid, ADBLOCK_SRC_NONE, ADBLOCK_SRC_BACK); return
            if not raw.isdigit() or int(raw) >= len(cur):
                edit(chat, mid, "列表已更新，请重新打开「删除规则集」。",
                     ADBLOCK_SRC_BACK); return
            url = cur[int(raw)]
            r = sh([PDG_CLI, "adblock", "source", "del", url])
            good = r.returncode == 0
            edit(chat, mid, ("✅ 已删除 <code>%s</code>\n\n请点击「🔄 立即更新」使改动生效。"
                             if good else "❌ 删除失败：<code>%s</code>")
                 % html.escape(url), ADBLOCK_SRC_BACK); return
        if act not in ("menu", "status", "add", "del", "check", "cancel", "back",
                       "enable", "disable", "src", "srcadd", "srcdel", "srcreset", "srcupd"):
            # 未知或过期的 adblock callback: fail-closed, 什么都不做, 也不留状态。
            state.pop(chat, None)
            edit(chat, mid, "这个操作已失效，请重新从菜单进入。", ADBLOCK_BACK); return
        if act in ("menu", "back", "cancel"):
            state.pop(chat, None)          # 进菜单/返回/取消 一律放弃进行中的输入
            if act == "back":
                edit(chat, mid, status_text(), MENU); return
            edit(chat, mid, "🛡 <b>DNS 去广告</b> — 选一项:", ADBLOCK_MENU); return
        if act in ("enable", "disable"):
            # 慢操作(要重编译, 可能重启 mosdns)—— 不能把 Bot 卡在这儿。
            def _task(act=act, chat=chat, mid=mid):
                r = sh([PDG_CLI, "adblock", act])
                out = _nocolor((r.stdout or "") + (r.stderr or "")).strip()[-500:] or "(没有输出)"
                edit(chat, mid, ("✅ 已%s。\n<pre>%s</pre>" if r.returncode == 0
                                 else "❌ %s失败：\n<pre>%s</pre>")
                     % ("启用" if act == "enable" else "停用", html.escape(out)), ADBLOCK_BACK)
            edit(chat, mid, "处理中…（可能重启 DNS，几秒）", ADBLOCK_BACK)
            run_bg(chat, _task); return
        if act == "src":
            state.pop(chat, None)
            edit(chat, mid, _adblock_src_text(), _adblock_src_menu_kb()); return
        if act == "srcadd":
            _adblock_pending(chat, uid, "srcadd")
            edit(chat, mid,
                 "请发送一个规则集 URL（只接受 https、默认 443 端口、主机名是合法域名）。\n"
                 "例：<code>https://gcore.jsdelivr.net/gh/…/adblockmosdns.txt</code>\n\n"
                 "注意：添加后会<b>替换</b>内置默认规则集。\n/cancel 或按下面的按钮取消。",
                 ADBLOCK_CANCEL); return
        if act == "srcdel":
            state.pop(chat, None)
            cur, dft = _adblock_sources()
            if not cur:
                edit(chat, mid, "无法读取当前源列表，未做任何改动。", ADBLOCK_SRC_BACK); return
            if cur == dft:
                edit(chat, mid, ADBLOCK_SRC_NONE, ADBLOCK_SRC_BACK); return
            rows = [[{"text": "➖ %s" % (u[:48] + ("…" if len(u) > 48 else "")),
                      "callback_data": "adblock:srcdel:%d" % i}] for i, u in enumerate(cur)]
            rows.append([{"text": "⬅️ 返回规则集", "callback_data": "adblock:src"}])
            edit(chat, mid, "选一个要删除的规则集：", {"inline_keyboard": rows}); return
        if act == "srcreset":
            r = sh([PDG_CLI, "adblock", "source", "reset"])
            edit(chat, mid, ("✅ 已恢复内置默认源。\n\n请点击「🔄 立即更新」使改动生效。"
                             if r.returncode == 0 else "❌ 恢复失败。"),
                 ADBLOCK_SRC_BACK); return
        if act == "srcupd":
            # 真下载 + 可能重启 mosdns, 是这一组里最慢的一步 —— 必须后台。
            def _upd(chat=chat, mid=mid):
                r = sh([PDG_CLI, "adblock", "update"])
                out = _nocolor((r.stdout or "") + (r.stderr or "")).strip()[-800:] or "(没有输出)"
                edit(chat, mid, ("✅ 规则表已更新。\n<pre>%s</pre>" if r.returncode == 0
                                 else "❌ 更新失败，继续使用上一份规则：\n<pre>%s</pre>")
                     % html.escape(out), ADBLOCK_SRC_BACK)
            edit(chat, mid, "正在下载并编译规则表…（几十秒，可能重启 DNS）", ADBLOCK_SRC_BACK)
            run_bg(chat, _upd); return
        if act == "status":
            r = sh([PDG_CLI, "adblock", "status"])
            out = _nocolor(r.stdout).strip() or "(无法读取状态)"
            edit(chat, mid, "📊 <b>去广告状态</b>\n<pre>" + html.escape(out) + "</pre>", ADBLOCK_BACK); return
        kind = {"add": "add", "del": "del", "check": "check"}[act]
        _adblock_pending(chat, uid, kind)
        tip = {"add": "请发送要<b>阻断</b>的域名，一次可以发多个（换行或空格分隔，最多 %d 个）。" % BULK_MAX,
               "del": "请发送一个要<b>删除</b>的阻断规则域名（仅能删除在此处添加的规则）。",
               "check": "请发送域名，查询当前是否会被阻断。"}[kind]
        edit(chat, mid, tip + "\n/cancel 或按下面的按钮取消。", ADBLOCK_CANCEL); return

    # 旧 TG 消息里的 WLOC 按钮: 先于一切门控答复。放在 iOS 平台门控**之前**是有意的 ——
    # 那道门对非 iOS 机器直接 return, 于是一台切过平台的机器上点旧按钮会毫无反应, 而"没反应"
    # 恰恰是这里最不该给的回答: 用户分不出是功能没了、消息过期了, 还是 bot 挂了。
    if data == "wloc" or data.startswith("wloc:"):
        edit(chat, mid, WLOC_RETIRED_TEXT, OPS_BACK); return
    # iOS 专属功能的统一后端门控(不只隐藏按钮): 旧 TG 消息里的 iOS 描述文件按钮被点也拒绝。
    if data in ("ios", "ios_ssid", "iosgen", "iosgen:legacy", "iosgen:fresh",
                "iosgen:cancel", "iosdiff", "iosprev", "iosack") \
       and not _ios_only(chat, mid):
        ios_first_ssids.pop(chat, None)   # 平台不对 ⇒ 这段流程作废, 别把输入留到下一次
        return
    if data in ("menu", "status") or data.startswith("nav:"):
        state.pop(chat, None); del_sel.pop(chat, None)   # 返回/切页 = 放弃进行中的输入流程和勾选, 免得下一条文字被旧状态误吃
        ios_first_ssids.pop(chat, None)                  # 首次流程收下的 SSID 一并作废
    if data in ("menu", "status"):
        edit(chat, mid, status_text(), MENU); return
    if data.startswith("nav:"):
        title, kb = _nav(data[4:]); edit(chat, mid, title, kb); return
    if data == "setdot":
        state[chat] = "set_dot"
        edit(chat, mid, "请发送你的自定义 DoT 域名(请先将其 A 记录指向本机, Cloudflare 用「灰云 DNS only」)。\n"
             f"本机 IP: <code>{_server_ip()}</code>\n例: <code>dot.example.com</code>\n"
             "之后自动签 Let's Encrypt 证书并切换(约 30 秒内代理短暂中断)。/cancel 取消。", BACK); return
    if data.startswith("dosetdot:"):
        domain = data[9:]
        edit(chat, mid, f"正在为 <code>{domain}</code> 校验 A 记录并签证书(约 30-60 秒, 代理短暂中断)…", BACK)
        ok, msg = set_dot_domain(domain); edit(chat, mid, (msg if ok else "❌ " + msg), MENU); return
    if data == "linktest":
        edit(chat, mid, LINK_INTRO, {"inline_keyboard": [
            [{"text": "▶️ 开始测试", "callback_data": "linktest:start"}],
            [{"text": "🔄 查看结果", "callback_data": "linktest:check"}],
            [{"text": "⬅️ 返回客户端", "callback_data": "nav:client"}],
            [{"text": "🏠 主菜单", "callback_data": "menu"}]]}); return
    if data == "linktest:start":
        linktest_start(chat, mid); return
    if data == "linktest:check":
        txt, done = linktest_result_text()
        edit(chat, mid, txt, LINK_DONE_KB if done else LINK_BACK); return
    if data == "linktest:cancel":
        linktest_cancel(chat, mid); return
    if data == "test":
        edit(chat, mid, "测试中…", BACK); edit(chat, mid, test_exits(), BACK); return
    if data == "doctor":
        edit(chat, mid, "🩺 自检中(几秒)…", BACK); edit(chat, mid, doctor_text(), BACK); return
    if data == "upd_check":
        # 主轮询在这里**一次网络调用都不做**: 受理只动内存表, 连"检查更新中…"这条进度
        # 也由后台任务自己发 —— 否则它既会阻塞 getUpdates, 又可能后于终态落地把结果盖掉。
        # 三种受理结果必须分开说: 忙 / 全局排满 / 提交失败, 互相冒充会把用户引到错的动作上。
        # 主轮询在这里**一次网络调用都不做, 也不等任何投递锁**: 受理只动内存表,
        # 反馈交给有界通知器。三种受理结果分开说 —— 忙 / 全局排满 / 提交失败互不冒充。
        _acc, _tok = _upd_check_async(chat, mid)
        _msg = None
        if _acc == ACCEPT_BUSY:
            _msg = "⏳ 正在检查更新，结果会显示在之前的消息中，请等待完成。"
        elif _acc == ACCEPT_FULL:
            _msg = "⏳ 检查更新的请求较多，请稍后重试。"
        elif _acc == ACCEPT_SUBMIT_FAIL:
            _msg = ("❌ 暂时无法检查更新，请稍后重试，"
                    "或在服务器上运行 <code>sudo pdg update</code>。")
        if _msg and _tok:
            # 身份照实传进去, 由 _upd_notice_release 自己判归属: FULL / SUBMIT_FAIL 拿到的
            # 是它**自己**那条 notice 会话, 该收; BUSY 拿到的是正在跑的那次**检查**的身份,
            # 收它等于把在跑的检查一起干掉 —— 那一处按 kind 拒绝, 不指望每个调用方都记得。
            _upd_notify(chat, mid, _msg, _tok, time.monotonic() + UPD_NOTICE_BUDGET, _tok)
        return
    if data == "upd_apply":
        ok = start_update()
        edit(chat, mid, ("🚀 正在后台更新，约需 30–60 秒，期间 Bot 可能短暂无响应。\n"
                         "完成后点「🩺 自检」确认。" if ok
                         else "❌ 无法开始更新，请在服务器上运行 sudo pdg update。"), BACK); return
    if data == "krn":
        _kernel_page_bg(chat, mid); return
    if data == "krn_up":
        edit(chat, mid, ("⬆️ <b>更换到上游最新稳定版</b>\n\n将更换到确认时的官方最新稳定版。"
                         "更换期间代理会中断几秒；更换后会自动自检，结果变差则恢复原内核。"
                         "完成后会另发消息通知结果。"),
             {"inline_keyboard": [[{"text": "✅ 确认更换", "callback_data": "krn_up_ok"}],
                                  [{"text": "⬅️ 取消", "callback_data": "krn"}]]}); return
    if data == "krn_up_ok":
        ok = start_kernel_job("upgrade")
        edit(chat, mid, ("🚀 正在后台更换内核，约需半分钟到两分钟，完成后会另发消息通知结果。" if ok
                         else "❌ 无法开始更换，请在服务器上运行 sudo pdg kernel upgrade。"), KRN_BACK); return
    if data == "krn_follow":
        r = sh([PDG_CLI, "kernel", "mode", "upstream"])
        _kernel_page_bg(chat, mid, "✅ 已改为跟上游，自动更换默认关闭。" if r.returncode == 0
                        else "❌ 设置失败: " + _esc(_nocolor((r.stdout or "") + (r.stderr or "")).strip()[-300:])); return
    if data == "krn_pin":
        edit(chat, mid, ("📌 <b>改回跟发布</b>\n\n自动更换会同时关闭。如果当前内核不是本项目指定的版本，"
                         "会在后台换回，期间代理会中断几秒。完成后会另发消息通知结果。"),
             {"inline_keyboard": [[{"text": "✅ 确认改回", "callback_data": "krn_pin_ok"}],
                                  [{"text": "⬅️ 取消", "callback_data": "krn"}]]}); return
    if data == "krn_pin_ok":
        # 改模式与换回都在 `pdg kernel revert` 里(先改回跟发布, 再换回钉死版), 后台跑, 结果它自己发。
        ok = start_kernel_job("revert")
        edit(chat, mid, ("🚀 正在后台改回跟发布，并换回指定版本，完成后会另发消息通知结果。" if ok
                         else "❌ 无法开始，请在服务器上运行 sudo pdg kernel revert。"), KRN_BACK); return
    if data in ("krn_auto_on", "krn_auto_off"):
        r = sh([PDG_CLI, "kernel", "auto", "on" if data == "krn_auto_on" else "off"])
        _kernel_page_bg(chat, mid, ("✅ 自动更换已" + ("开启。官方稳定版发布满 3 天后，会在每日定时任务中自动更换并通知。"
                                                       if data == "krn_auto_on" else "关闭。"))
                        if r.returncode == 0
                        else "❌ 设置失败: " + _esc(_nocolor((r.stdout or "") + (r.stderr or "")).strip()[-300:])); return
    if data == "plat":
        text, kb = platform_page(); edit(chat, mid, text, kb); return
    if data in ("plat_ios", "plat_android"):
        target = data[len("plat_"):]
        if _platform_stale(target):
            edit(chat, mid, "ℹ️ 当前已是 %s 平台，无需切换。" % PLAT_NAME[target], PLAT_BACK); return
        text, kb = _platform_confirm(target); edit(chat, mid, text, kb); return
    if data in ("plat_ios_ok", "plat_android_ok"):
        target = data[len("plat_"):-len("_ok")]
        if _platform_stale(target):
            edit(chat, mid, "ℹ️ 当前已是 %s 平台，本次未切换。" % PLAT_NAME[target], PLAT_BACK); return
        ok = start_platform_job(target)
        edit(chat, mid, ("🚀 正在后台切换到 %s，约需半分钟到两分钟，期间 Bot 可能短暂无响应，完成后会另发消息通知结果。"
                         % PLAT_NAME[target]) if ok
             else "❌ 无法开始切换，请在服务器上运行 sudo pdg platform %s。" % target, PLAT_BACK); return
    if data == "traffic":
        edit(chat, mid, traffic_text(), TRAFFIC_KB); return
    if data == "conn" or data.startswith("conn:"):
        edit(chat, mid, *conn_page(data[5:])); _live_hide_later(chat, mid); return
    if data == "klog":
        klog_start(chat, mid); return
    if data == "klog:stop":
        klog_stop(chat, mid); return
    if data == "lan_list":
        edit(chat, mid, lan_list_text(), LAN_BACK); return
    if data == "lan_open":
        ps = _lan_panels()
        if not ps:
            edit(chat, mid, "尚未添加面板。", LAN_BACK); return
        _sans = _lan_cert_sans()
        _bad = [h_ for _n, h_ in ps if h_ and _sans is not None and h_ not in _sans]
        _tip = ""
        if _bad:
            _tip = ("\n\n⚠️ 标有「待重签」的面板尚未包含在证书中，打开时会提示<b>证书错误</b>。"
                    "请在服务器上运行 <code>sudo pdg lan cert &lt;dns插件名&gt;</code>。")
        elif _sans is None:
            _tip = "\n\n（无法读取证书，不能标出哪些面板尚未覆盖，请查看「🩺 状态」）"
        edit(chat, mid,
             "🔗 <b>打开面板</b>（点击即可打开）\n\n"
             "⚠️ 请使用<b>蜂窝网络</b>打开，连接 Wi-Fi 时无法访问。" + _tip,
             lan_open_kb()); return
    if data == "lan_status":
        edit(chat, mid, lan_status_text(), LAN_BACK); return
    if data == "lan_add":
        state[chat] = "lan_add"
        edit(chat, mid,
             "请发送一行「<b>名字 域名 上游 [选项…]</b>」以添加面板。\n"
             "例: <code>nas nas.example.com https://192.168.1.50 insecure 跳转 来源</code>\n\n"
             "上游地址<b>必须填写 IP</b>，不能使用域名。\n\n"
             "选项: <code>insecure</code>/<code>校验证书</code>(https 上游二选一)、"
             "<code>跳转</code>、<code>来源</code>、<code>老tls</code>、<code>magicpath=xxx</code>\n"
             "/cancel 取消。", LAN_BACK); return
    if data == "lan_del":
        ps = _lan_panels()
        if not ps:
            edit(chat, mid, "尚未添加面板。", LAN_BACK); return
        edit(chat, mid, "请选择要删除的面板:",
             kb_pick_named("landel", [(n_, "%s  (%s)" % (n_, h_)) for n_, h_ in ps], LAN_BACK)); return
    if data.startswith("landel:"):
        nm = data.split(":", 1)[1]
        def task():
            rc, out = _lan(["rm", nm])
            send(chat, ("✅ 已删除 <b>%s</b>\n<pre>%s</pre>" % (_esc(nm), _esc(out[:2500]))) if rc == 0
                 else ("❌ 删除失败\n<pre>%s</pre>" % _esc(out[:2500])), LAN_BACK)
        edit(chat, mid, "删除中…", LAN_BACK); run_bg(chat, task); return
    if data == "lan_sync":
        def task():
            rc1, o1 = _lan(["render"]); rc2, o2 = _lan(["wire"])
            send(chat, "%s 重新生成\n<pre>%s</pre>" % ("✅" if rc1 == 0 and rc2 == 0 else "❌",
                                                    _esc((o1 + "\n" + o2)[:3000])), LAN_BACK)
        edit(chat, mid, "重新生成中…", LAN_BACK); run_bg(chat, task); return
    if data == "lan_cert":
        # **不在 bot 里跑签发**: 那要 DNS 服务商凭据、会打外网、acme.sh 可能跑上一两分钟,
        # 而且输出很长。放在 bot 里既容易超时, 出错时也只能回一坨看不懂的日志。
        # 这里只报状态 + 给出该敲的命令。
        rc, out = _lan(["status"])
        edit(chat, mid,
             "🔐 <b>面板证书</b>\n\n所有面板<b>共用一张 SAN 证书</b>, 添加面板后需重新签发,"
             "否则手机打开新面板会提示证书错误。\n\n签发需要 DNS 服务商凭据并访问外网, 可能耗时一两分钟, "
             "因此不在 Bot 中执行。请在网关上执行:\n<code>sudo pdg lan cert &lt;dns插件名&gt;</code>\n\n"
             "当前状态:\n<pre>%s</pre>" % _esc(out[:2200]), LAN_BACK); return
    if data == "exit_list":
        edit(chat, mid, exits_text(), EXIT_BACK); return
    if data == "rules":
        edit(chat, mid, rules_text(), RULE_BACK); return
    if data == "add_exit":
        state[chat] = "add_exit"
        edit(chat, mid, "请发送一条节点链接：<code>ss:// vmess:// trojan:// vless://(含 reality) hysteria2:// tuic:// anytls:// socks5:// http://</code>,或 Surge 的 <code>名字 = ss, …</code> 行\n/cancel 取消。", EXIT_BACK); return
    if data == "add_grp":
        state[chat] = "add_group"
        edit(chat, mid, "请发送「<b>组名 出口1 出口2 …</b>」，建立故障切换组(按探测延迟选择出口，不可用时切换)。\n"
             f"可选成员: {', '.join(concrete_tags(load()))}\n例: <code>main hk tw us</code>\n"
             "建好后可在「🎯 默认出口」或规则里选择它。/cancel 取消。", EXIT_BACK); return
    if data == "add_rule":
        state[chat] = "add_rule"
        edit(chat, mid, f"请发送「<b>域名 出口</b>」，出口: {', '.join(exit_tags(load()))} 或 <b>direct</b>\n例: <code>netflix.com hk</code> / <code>x.cn direct</code>\n/cancel 取消。", RULE_BACK); return
    if data == "edit_rule":
        rs = editable_rules(load())
        if not rs:
            edit(chat, mid, "暂无可改的分流规则", RULE_BACK); return
        rows = [[{"text": lbl, "callback_data": f"er:{i}"}] for i, lbl in rs]
        rows.extend(_back_rows(RULE_BACK))
        edit(chat, mid, "请选择要修改出口的规则:", {"inline_keyboard": rows}); return
    if data.startswith("er:"):
        idx = data[3:]
        rows = [[{"text": t, "callback_data": f"ero:{idx}:{t}"}] for t in exit_tags(load())]
        rows.extend(_back_rows(RULE_BACK))
        edit(chat, mid, "请选择新的出口:", {"inline_keyboard": rows}); return
    if data.startswith("ero:"):
        _, idx, target = data.split(":", 2)
        edit(chat, mid, "⏳ 正在设置…", RULE_BACK)
        ok, msg = reassign_rule(int(idx), target); edit(chat, mid, msg if ok else ("❌ " + msg), RULE_BACK); return
    if data == "appx":
        edit(chat, mid, *_app_page()); return
    if data == "ulk":
        edit(chat, mid, *_unlock_home()); return
    if data.startswith("ulk:"):
        edit(chat, mid, "测试中, 最多约 20 秒…", RULE_BACK)
        run_bg(chat, lambda: edit(chat, mid, *unlock_run(data[4:]))); return
    if data.startswith("appk:"):
        edit(chat, mid, *_app_pick(data[5:])); return
    if data.startswith("appx:"):
        _, key, target = data.split(":", 2)
        edit(chat, mid, "⏳ 正在设置…", APP_BACK)
        ok, msg = set_app_exit(key, target)
        edit(chat, mid, ("✅ " if ok else "❌ ") + msg, APP_BACK); return
    if data == "order_exit":
        state[chat] = "order_exit"
        cur = [o["tag"] for o in load()["outbounds"]]
        edit(chat, mid, "请发送新的出口顺序(空格分隔, 含全部出口)。\n"
             f"当前: <code>{' '.join(cur)}</code>\n例: <code>hk tw jp us auto</code>\n/cancel 取消。", EXIT_BACK); return
    if data == "edit_grp":
        gs = urltest_groups(load())
        if not gs:
            edit(chat, mid, "尚无故障组，请先用「🔀 新建故障组」创建。", EXIT_BACK); return
        edit(chat, mid, "请选择要编辑的故障组:", kb_pick("egrp", gs, EXIT_BACK)); return
    if data.startswith("egrp:"):
        name = data[5:]; state[chat] = "edit_grp:" + name
        cur = next((o.get("outbounds", []) for o in load()["outbounds"]
                    if o.get("tag") == name and o.get("type") == "urltest"), [])
        edit(chat, mid, f"请发送 <b>{name}</b> 组的新成员(空格分隔, 按顺序, 至少2个)。\n"
             f"当前: <code>{' '.join(cur) or '空'}</code>\n可选: {', '.join(concrete_tags(load()))}\n"
             f"例: <code>hk tw us</code>\n/cancel 取消。", EXIT_BACK); return
    if data == "del_rule":
        del_sel[chat] = set()
        items, kb = del_rule_kb(chat)
        if not items:
            edit(chat, mid, "暂无可删除的单域名规则(规则集请用「🗑 删除规则集」)。", RULE_BACK); return
        edit(chat, mid, "请选择要删除的域名(可多选)，选好后点「✅ 确认删除」:", kb); return
    if data.startswith("dtog:"):
        d = data[5:]; sel = del_sel.setdefault(chat, set())
        sel.discard(d) if d in sel else sel.add(d)
        _, kb = del_rule_kb(chat)
        edit(chat, mid, "请选择要删除的域名(可多选)，选好后点「✅ 确认删除」:", kb); return
    if data == "ddel":
        doms = list(del_sel.get(chat, set()))
        if not doms:
            _, kb = del_rule_kb(chat)
            edit(chat, mid, "尚未选择域名，请选择后点「✅ 确认删除」:", kb); return
        edit(chat, mid, f"⏳ 正在删除 {len(doms)} 个域名并重启 {_core_svc()}…", RULE_BACK)
        ok, msg = del_rules_bulk(doms); del_sel.pop(chat, None)
        edit(chat, mid, msg if ok else ("❌ " + msg), RULE_BACK); return
    if data == "testdom":
        state[chat] = "test_dom"
        edit(chat, mid, "请发送域名，查询其出口、命中规则或是否国内直连。\n例: <code>netflix.com</code>\n/cancel 取消。", RULE_BACK); return
    if data == "add_rs":
        state[chat] = "add_rs"
        edit(chat, mid, "请发送「<b>规则集URL 出口 [名称]</b>」(后缀 .list / .txt / .yaml / .mrs)。\n"
             f"出口: {', '.join(exit_tags(load()))}\n名称可留空(之后可用「✏️ 重命名规则集」修改)。\n"
             "例: <code>https://.../Binance.list tw 币安</code>\n"
             "· .mrs 一般会自动识别类型；无法识别时，请在末尾补充 domain、ipcidr 或 classical，"
             "例: <code>https://.../geo.mrs tw 名称 domain</code>\n"
             "/cancel 取消。", RULE_BACK); return
    if data == "del_rs":
        if not _rs_meta():
            edit(chat, mid, "没有已添加的规则集", RULE_BACK); return
        edit(chat, mid, "选择要删除的规则集：", kb_pick_named("delrs", _rs_items(), RULE_BACK)); return
    if data == "edit_rs":
        if not _rs_meta():
            edit(chat, mid, "没有已添加的规则集", RULE_BACK); return
        edit(chat, mid, "选择要重命名的规则集：", kb_pick_named("ers", _rs_items(), RULE_BACK)); return
    if data.startswith("ers:"):
        name = data[4:]; state[chat] = "rs_label:" + name
        cur = _rs_meta().get(name, {}).get("label") or name
        edit(chat, mid, f"请发送规则集 <code>{name}</code> 的新名称(显示用, 如 <b>币安</b> / <b>OpenAI</b>)。\n"
             f"当前: {cur}\n发送「-」可清除自定义名称。/cancel 取消。", RULE_BACK); return
    if data == "tgexit":
        c = load(); cur = _tg_exit(c)
        rows = [[{"text": ("✓ " if t == cur else "") + t, "callback_data": "tgx:" + t}] for t in exit_tags(c)]
        rows.append([{"text": ("✓ " if not cur else "") + "跟随默认出口", "callback_data": "tgx:"}])
        rows.append([{"text": "⬅️ 返回主菜单", "callback_data": "menu"}])
        edit(chat, mid, "✈️ Telegram(SOCKS5 :8445) — 选择出口:\n"
             f"当前: <b>{cur or '默认出口'}</b>\n手机里 Telegram→设置→数据和存储→代理 填 SOCKS5 <code>{_server_ip()}:8445</code>。",
             {"inline_keyboard": rows}); return
    if data.startswith("tgx:"):
        edit(chat, mid, "⏳ 正在设置…", MENU)
        ok, msg = set_tg_exit(data[4:])
        if ok:
            msg += ("\n\n在 Telegram → 设置 → 数据和存储 → 代理 → 加 <b>SOCKS5</b>:\n"
                    f"服务器 <code>{_server_ip()}</code>\n端口 <code>8445</code>\n(无需用户名/密码)")
        edit(chat, mid, msg if ok else ("❌ " + msg), MENU); return
    if data == "del_exit":
        tags = deletable_tags(load())
        edit(chat, mid, "选择要删除的出口/故障组：" if tags else "没有可删除的出口",
             kb_pick("delx", tags, EXIT_BACK) if tags else EXIT_BACK); return
    if data == "ren_exit":
        tags = deletable_tags(load())
        edit(chat, mid, "选择要重命名的出口/故障组：" if tags else "没有可重命名的出口",
             kb_pick("renx", tags, EXIT_BACK) if tags else EXIT_BACK); return
    if data.startswith("renx:"):
        old = data[5:]; state[chat] = "rename_exit:" + old
        edit(chat, mid, f"请发送出口 <b>{old}</b> 的新名称(字母/数字/_/./-, 40 字内)。\n"
             "相关规则、故障组和默认出口会同步更新。/cancel 取消。", EXIT_BACK); return
    if data == "setfinal":
        edit(chat, mid, "请选择默认出口:", kb_pick("fin", exit_tags(load()), EXIT_BACK)); return
    if data == "ios":
        state.pop(chat, None)
        ios_first_ssids.pop(chat, None)   # 退回这一页 = 放弃刚才那一轮首次流程
        try:
            edit(chat, mid, _ios_status_text(), _ios_kb())
        except Exception as e:  # noqa: BLE001
            edit(chat, mid, "读取描述文件记录失败: %s" % e, MENU)
        return
    if data == "ios_ssid":
        state[chat] = "ios_ssid"
        edit(chat, mid, "📶 <b>强制直连的 Wi-Fi</b>\n"
             "手机能连接到网关时自动启用私密 DNS，否则不启用。\n"
             "如需在某些 Wi-Fi 下始终不启用（如公司或酒店网络），请发送 Wi-Fi 名称，每行一个；"
             "发送「-」可清空名单。/cancel 取消。",
             {"inline_keyboard": [[{"text": "⬅️ 返回", "callback_data": "ios"}],
                                  [{"text": "🏠 主菜单", "callback_data": "menu"}]]}); return
    if data == "iosgen:cancel":
        # 取消 = 这一轮首次流程作废: 收下的 SSID 丢掉, 什么都不写(不建记录、不落产物、
        # 不占身份)。用户回到 iOS 页, 可以重新来一次。
        ios_first_ssids.pop(chat, None)
        state.pop(chat, None)
        try:
            edit(chat, mid, "已取消, 没有生成任何描述文件。\n\n" + _ios_status_text(), _ios_kb())
        except Exception as e:  # noqa: BLE001
            edit(chat, mid, "已取消, 没有生成任何描述文件。(%s)" % e, MENU)
        return
    if data in ("iosgen", "iosgen:legacy", "iosgen:fresh"):
        state.pop(chat, None)
        try:
            _ios_mods()
        except RuntimeError as e:
            edit(chat, mid, str(e), MENU); return
        # 第一次启用受管生命周期时必须问一句: 这台网关以前有没有发过旧版(随机身份)描述文件。
        # 服务器没有任何办法知道这件事, 而用户知道 —— 与其猜, 不如问。猜错的代价是用户手机上
        # 悄悄多出一个永远不会被更新的描述文件。
        if data == "iosgen" and not (iosstate.load() or {}).get("current"):
            edit(chat, mid, *_ios_first_time_ask()); return
        edit(chat, mid, "正在生成 iOS 描述文件…", BACK)
        try:
            # 首次流程里先收下的 SSID 名单在这里兑现(用完即弃)。没有暂存就传 None =
            # 沿用已配好的名单; 传 () 会被当成"用户要清空"。
            msg = _ios_send(chat, ios_first_ssids.pop(chat, None), data == "iosgen:legacy")
            edit(chat, mid, msg, _ios_kb())
        except Exception as e:  # noqa: BLE001
            edit(chat, mid, f"生成失败: {e}", MENU)
        return
    if data == "iosdiff":
        try:
            _ios_mods()
            meta = iosstate.load() or {}
            prev, cur = meta.get("previous"), meta.get("current")
            if not (prev and cur):
                edit(chat, mid, "尚无上一版可对比。", _ios_kb()); return
            for _w in ("current", "previous"):
                _st, _dt = iosstate.artifact_health(meta, _w, None)
                if _st != iosstate.HEALTHY:
                    edit(chat, mid, "%s\n%s" % (iosstate.HEALTH_LABEL[_st], _esc(_dt)),
                         _ios_kb()); return
            d = iosstate.diff_fields(prev["inputs"], cur["inputs"])
            lines = ["🔍 <b>第 %d 版 → 第 %d 版</b>" % (prev["revision"], cur["revision"]), ""]
            for k, lv, ov, nv in d:
                lines.append("• <b>%s</b>(%s)\n  %s → %s"
                             % (iosstate.FIELD_LABEL.get(k, k), iosstate.LEVEL_LABEL[lv],
                                _ios_val(ov), _ios_val(nv)))
            if not d:
                lines.append("两个版本的配置相同。")
            lines += ["", IOS_UNKNOWN]
            edit(chat, mid, "\n".join(lines), _ios_kb())
        except Exception as e:  # noqa: BLE001
            edit(chat, mid, "对比失败: %s" % e, MENU)
        return
    if data == "iosprev":
        try:
            _ios_mods()
            meta = iosstate.load() or {}
            if not meta.get("previous"):
                edit(chat, mid, "尚无上一版。", _ios_kb()); return
            blob = iosstate.verified_artifact(meta, "previous")
            send_document(chat, "PrivDNS-Gateway-prev.mobileconfig", blob,
                          "⏪ 上一版（第 %d 版）。仅重新发送文件，当前版本不变。\n%s" % (meta["previous"]["revision"], IOS_INSTALL_HOWTO))
            edit(chat, mid, "✅ 上一版已发送(见上一条)。\n\n" + IOS_UNKNOWN, _ios_kb())
        except Exception as e:  # noqa: BLE001
            edit(chat, mid, "取回失败: %s" % e, MENU)
        return
    if data == "iosack":
        try:
            _ios_mods()
            iosstate.ack_migration()
            edit(chat, mid, "✅ 已关闭迁移提示。\n\n"
                 "记录的是「你确认旧描述文件已删除」，服务器无法核实。\n\n"
                 + _ios_status_text(), _ios_kb())
        except Exception as e:  # noqa: BLE001
            edit(chat, mid, "操作失败: %s" % e, MENU)
        return
    if data == "backup":
        edit(chat, mid, "正在打包配置…", OPS_BACK)
        try:
            fn = "pdg-backup-" + time.strftime("%Y%m%d-%H%M") + ".tar.gz"
            send_document(chat, fn, backup_blob(),
                          "💾 配置备份(含出口密码/uuid, 请妥善保存)。\n恢复: 点「♻️ 恢复」后把此文件发回。")
            edit(chat, mid, "✅ 备份已发送(见上一条)。", MENU)
        except Exception as e:  # noqa: BLE001
            edit(chat, mid, f"备份失败: {e}", MENU)
        return
    if data == "restore":
        state[chat] = "restore"
        edit(chat, mid, "请将之前「💾 备份」得到的 <code>.tar.gz</code> 以文件形式发送，即可恢复"
             "(先校验配置, 失败自动回滚)。\n/cancel 取消。", BACK); return
    if data == "dnsup":
        state[chat] = "set_dns"
        rem = _upstreams("remote"); loc = _upstreams("local")
        mode = "🔓 WDA 解锁" if _wda_on() else "🛬 落地出口"
        edit(chat, mid, "🌐 <b>mosdns DNS 上游</b>\n"
             f"国际(remote): <code>{', '.join(rem) or '?'}</code>\n"
             f"国内(local): <code>{', '.join(loc) or '?'}</code>\n\n"
             f"<b>流媒体/服务解锁</b>: 当前 <b>{mode}</b>\n"
             "• 🛬 落地出口: 解锁服务使用各自的出口\n"
             "• 🔓 WDA: 支持的服务由本机直连，并使用解锁 DNS\n"
             f"  ⚠️ 开启 WDA 前，请先在解锁服务商后台授权本机 IP <code>{_server_ip()}</code>，未授权时无法开启。"
             + _wda_precedence_note() + "\n\n"
             "修改上游: 请发送「<b>remote 地址…</b>」或「<b>local 地址…</b>」(空格分隔多个)\n/cancel 取消。",
             {"inline_keyboard": [
                 [{"text": "🛬 解锁走落地出口", "callback_data": "wda:off"},
                 {"text": "🔓 解锁走 WDA", "callback_data": "wda:on"}],
                 [{"text": "⬅️ 返回运维", "callback_data": "nav:ops"}],
                 [{"text": "🏠 主菜单", "callback_data": "menu"}]]}); return
    if data in ("wda:on", "wda:off"):
        edit(chat, mid, "正在切换解锁模式…", DNS_BACK)
        ok, msg = set_wda_mode(data == "wda:on")
        edit(chat, mid, msg if ok else ("❌ " + msg), DNS_BACK); return
    if data == "tfo":
        on = _tfo_on(load())
        edit(chat, mid, f"🚀 <b>TCP Fast Open</b>\n当前: <b>{'开启' if on else '关闭'}</b>\n"
             "可缩短与落地服务器建立连接的时间。落地服务器不支持时，按普通方式连接。",
             {"inline_keyboard": [[{"text": "开启", "callback_data": "tfo:on"}, {"text": "关闭", "callback_data": "tfo:off"}],
                                  [{"text": "⬅️ 返回运维", "callback_data": "nav:ops"}],
                                  [{"text": "🏠 主菜单", "callback_data": "menu"}]]}); return
    if data in ("tfo:on", "tfo:off"):
        edit(chat, mid, "⏳ 正在设置…", OPS_BACK)
        ok, msg = set_tfo(data == "tfo:on"); edit(chat, mid, msg if ok else ("❌ " + msg), OPS_BACK); return
    if data == "panel":
        on = _panel_on()
        edit(chat, mid, "📊 <b>临时观测/控制面板 (zashboard)</b>\n"
             f"当前: <b>{'开启' if on else '关闭'}</b>\n"
             "可看连接/流量/延迟/日志、测速并断开连接；<b>持久配置仍走 bot/CLI</b>。\n"
             "开启 = clash_api 临时绑 0.0.0.0 + 随机密钥 + 放行<b>仅内网卡段</b>→9090, 发一键链接。\n"
             "选自动关闭时长: 到点自动关面板 + 删掉含密钥的链接(即使忘记关闭，暴露时间也有上限)。\n"
             "⚠️ HTTP 明文、链接含密钥(请勿转发)。",
             {"inline_keyboard": [[{"text": "⏱ 开10分", "callback_data": "panel:on:10"},
                                   {"text": "⏱ 开30分", "callback_data": "panel:on:30"},
                                   {"text": "🔓 常开", "callback_data": "panel:on:0"}],
                                  [{"text": "🔒 关闭", "callback_data": "panel:off"}],
                                  [{"text": "⬅️ 返回运维", "callback_data": "nav:ops"}],
                                  [{"text": "🏠 主菜单", "callback_data": "menu"}]]}); return
    if data.startswith("panel:on:"):
        mins = int(data.rsplit(":", 1)[1]) if data.rsplit(":", 1)[1].isdigit() else 10
        edit(chat, mid, "正在开启观测面板(首次会下载 zashboard、改 clash_api、放行内网 9090)…", OPS_BACK)
        ok, res = set_panel(True)
        if ok:
            published, publish_msg = _panel_publish(chat, res, mins * 60)
            if published:
                tip = (f"⏱ {mins} 分钟后自动关闭并删除上面的链接。" if mins > 0
                       else "🔓 常开模式: 不自动关闭，使用后请手动点「🔒 关闭」。")
                edit(chat, mid, "✅ 已开启，含密钥链接已单独发送。" + tip + "\n"
                                "⚠️ 链接含密钥，请勿转发。首次无法打开通常是手机未经内网卡访问 9090，请切换到内网卡/专线后重试。", OPS_BACK)
            else:
                edit(chat, mid, "❌ " + publish_msg, OPS_BACK)
        else:
            edit(chat, mid, "❌ 开启失败: " + res, OPS_BACK)
        return
    if data == "panel:off":
        edit(chat, mid, "⏳ 正在关闭…", OPS_BACK)
        ok, msg = _panel_close(chat)
        edit(chat, mid, msg if ok else ("❌ " + msg), OPS_BACK); return
    if data == "restart":
        # apply_sb 只管到内核那一半; mosdns 重启的结果以前直接丢掉 —— mosdns 起不来时
        # 用户照样收到"✅ 已重启", 而这台机器的 DNS 已经断了。两边都要核实。
        edit(chat, mid, "⏳ 正在重启…", OPS_BACK)
        ok, msg = apply_sb(lambda c: None)
        if not ok:
            edit(chat, mid, msg, OPS_BACK); return
        sh(["systemctl", "reset-failed", "mosdns"])
        r = sh(["systemctl", "restart", "mosdns"])
        if r.returncode != 0 or not _svc_active("mosdns"):
            edit(chat, mid, f"⚠️ {_core_svc()} 已重启，但 <b>mosdns 启动失败</b>，DNS 暂不可用。\n"
                            "请在服务器上运行 <code>journalctl -u mosdns -n 30</code> 查看原因。", OPS_BACK); return
        edit(chat, mid, f"✅ 已重启并确认运行: {_core_svc()} + mosdns", OPS_BACK); return
    if data == "updgeo":
        edit(chat, mid, "正在更新 geosite + 规则集…", OPS_BACK)
        r = sh(["/bin/bash", UPDATE_SCRIPT])
        # 死锁解开: mosdns 缺规则文件就起不来, 而"操作前组件坏了就别动它"那道门又因此拒绝写入
        # 规则文件 —— 越坏越修不了。用户点这个按钮就是在要求修, 那就按修复类操作重试一次
        # (repair 只放宽**基线**, "操作前好、操作后坏"照旧整笔回滚)。
        repaired = False
        if r.returncode != 0 and "操作前这些硬门就是坏的" in (r.stdout + r.stderr):
            env = dict(os.environ, PDG_TX_MODE="repair")
            r = subprocess.run(["/bin/bash", UPDATE_SCRIPT], capture_output=True,
                               text=True, timeout=180, env=env)
            repaired = r.returncode == 0
        n, rs_failed = refresh_rulesets()
        if r.returncode != 0:
            edit(chat, mid, "geosite 更新失败:\n" + (r.stdout + r.stderr)[-300:], OPS_BACK); return
        # 规则集刷新失败必须说出来 —— 否则用户以为规则库是新的, 实际有几条还停在旧版
        msg = f"✅ geosite 已更新; 规则集刷新 {n} 个"
        if repaired:
            msg = (f"✅ geosite 已更新; 规则集刷新 {n} 个\n"
                   "（更新前 mosdns 未运行，已按修复方式完成更新，建议运行一次「自检」）")
        if rs_failed:
            msg = (f"⚠️ geosite 已更新; 规则集刷新 {n} 个, 以下未刷新(继续使用上一份有效文件):\n· "
                   + "\n· ".join(str(x)[:120] for x in rs_failed[:5]))
        edit(chat, mid, msg, OPS_BACK); return
    if data.startswith("delx:"):
        edit(chat, mid, "⏳ 正在设置…", EXIT_BACK)
        ok, msg = del_exit(data[5:])
        edit(chat, mid, ("✅ " if ok else "❌ ") + msg, EXIT_BACK); return
    if data.startswith("fin:"):
        tag = data[4:]
        edit(chat, mid, "⏳ 正在设置…", EXIT_BACK)
        ok, msg = apply_sb(lambda c: c["route"].__setitem__("final", tag))
        edit(chat, mid, f"✅ 默认出口 → {tag}" if ok else msg, EXIT_BACK); return
    if data.startswith("delrs:"):
        edit(chat, mid, "⏳ 正在设置…", RULE_BACK)
        ok, msg = del_ruleset(data[6:]); edit(chat, mid, ("✅ " if ok else "") + msg, RULE_BACK); return

# ── 文本 ──
def handle_text(chat, text, mid=None, uid=None):
    text = text.strip()
    if text == "/cancel":
        # 首次流程收下的 SSID 一并作废 —— 取消之后再生成, 不该莫名其妙带上上次输的东西。
        state.pop(chat, None); ios_first_ssids.pop(chat, None)
        send_plain(chat, "已取消"); return
    if text in ("/start", "/menu", "/status"):
        state.pop(chat, None); ios_first_ssids.pop(chat, None)
        send(chat, status_text()); return
    if text.startswith("/"):
        cmd = text.split()[0]
        if cmd == "/test":
            send_plain(chat, "测试中…"); send_plain(chat, test_exits()); return
        if cmd == "/doctor":
            send_plain(chat, "🩺 自检中…"); send(chat, doctor_text(), BACK); return
        if cmd == "/traffic":
            send(chat, traffic_text(), TRAFFIC_KB); return
        if cmd == "/exits":
            send(chat, exits_text(), BACK); return
        if cmd == "/rules":
            send(chat, rules_text(), BACK); return
        if cmd == "/addexit":
            state[chat] = "add_exit"; send(chat, "请发送节点链接：<code>ss:// vmess:// trojan:// vless:// hysteria2:// tuic:// anytls:// socks5:// http://</code>,或 Surge 的 <code>名字 = ss, …</code> 行。/cancel 取消。", BACK); return
        if cmd == "/group":
            state[chat] = "add_group"; send(chat, "请发送「<b>组名 出口1 出口2 …</b>」，建立故障切换组。/cancel 取消。", BACK); return
        if cmd == "/addrule":
            state[chat] = "add_rule"; send(chat, f"请发送「<b>域名 出口</b>」，出口: {', '.join(exit_tags(load()))} 或 <b>direct</b>。/cancel 取消。", BACK); return
        if cmd == "/delrule":
            state[chat] = "del_rule"; send(chat, "请发送要删除的域名。/cancel 取消。", BACK); return
        if cmd == "/addrs":
            state[chat] = "add_rs"; send(chat, "请发送「<b>规则集URL 出口 [名称] [类型]</b>」（支持 .list / .txt / .yaml / .mrs；"
                       ".mrs 类型一般自动识别，无法识别时再补 domain/ipcidr）。/cancel 取消。", BACK); return
        if cmd == "/delexit":
            tags = deletable_tags(load())
            send(chat, "请选择要删除的出口/组：" if tags else "没有可删除的出口", kb_pick("delx", tags) if tags else BACK); return
        if cmd == "/setfinal":
            send(chat, "请选择默认出口:", kb_pick("fin", exit_tags(load()))); return
        if cmd == "/delrs":
            m = _rs_meta()
            send(chat, "请选择要删除的规则集：" if m else "没有规则集", kb_pick("delrs", list(m.keys())) if m else BACK); return
        if cmd == "/ios":
            if not _ios_only(chat):
                return
            try:
                send(chat, _ios_status_text(), _ios_kb())
            except Exception as e:  # noqa: BLE001
                send_plain(chat, f"读取描述文件记录失败: {e}")
            return
        if cmd == "/backup":
            # backup_blob 会在"记录与盘上对不上"时 fail-closed(见 _ios_backup_members),
            # 那条消息正是用户唯一能据以行动的东西, 不能让它变成一次静默失败。
            try:
                send_document(chat, "pdg-backup-" + time.strftime("%Y%m%d-%H%M") + ".tar.gz",
                              backup_blob(), "💾 配置备份")
            except Exception as e:  # noqa: BLE001
                send_plain(chat, "备份失败: %s" % e)
            return
        if cmd == "/restore":
            state[chat] = "restore"; send(chat, "请将备份 .tar.gz 以文件形式发送。/cancel 取消。", BACK); return
        if cmd == "/setdot":
            parts = text.split()
            if len(parts) >= 2:
                send_plain(chat, "正在校验+签证书(约 30-60 秒, 代理短暂中断)…")
                ok, msg = set_dot_domain(parts[1]); send_plain(chat, msg if ok else ("❌ " + msg)); return
            state[chat] = "set_dot"; send(chat, f"请发送自定义 DoT 域名(请先将其 A 记录指向本机 {_server_ip()})。/cancel 取消。", BACK); return
        if cmd == "/restart":
            send_plain(chat, "⏳ 正在重启…")
            ok, _ = apply_sb(lambda c: None); sh(["systemctl", "restart", "mosdns"]); send_plain(chat, "✅ 已重启" if ok else "重启失败"); return
        if cmd == "/update":
            send_plain(chat, "更新中…"); r = sh(["/bin/bash", UPDATE_SCRIPT]); n, rs_failed = refresh_rulesets()
            if r.returncode != 0:
                send_plain(chat, "更新失败"); return
            send_plain(chat, f"✅ 完成，规则集刷新 {n} 个" if not rs_failed
                       else f"⚠️ 完成，规则集刷新 {n} 个，{len(rs_failed)} 个未刷新(继续使用上一份有效文件)"); return
        send_plain(chat, "未识别命令，发 /start 打开菜单"); return
    act = state.pop(chat, None) or ""   # 无待输入时为 "", 避免下面 act.startswith(...) 在 None 上崩
    if act.startswith("adblock_"):
        kind, _, owner = act[len("adblock_"):].partition(":")
        # **谁发起的只有谁能完成。**群里旁人发的下一条不算数 —— 状态已经在上面 pop 掉了,
        # 所以这条路径不会留下可被重放的残留。
        if owner and uid is not None and str(uid) != owner:
            # 状态在上面已被 pop, 这里要**还回去** —— 否则群里旁人随便发一句就能把别人
            # 正在进行的操作取消掉, 那是一条白送的骚扰路径。
            state[chat] = act
            send_plain(chat, "这个输入不是你发起的，已忽略。"); return
        if kind == "check":
            r = sh([PDG_CLI, "adblock", "check", text])
            out = _nocolor(r.stdout).strip() or "(没有输出)"
            send(chat, "🔎 <pre>" + html.escape(out) + "</pre>", ADBLOCK_BACK); return
        if kind == "srcadd":
            r = sh([PDG_CLI, "adblock", "source", "add", text.strip()])
            out = _nocolor((r.stdout or "") + (r.stderr or "")).strip()[-400:]
            if r.returncode == 0:
                send(chat, "✅ 已添加规则集。\n请点击「🔄 立即更新」使改动生效。",
                     ADBLOCK_SRC_BACK)
            else:
                send(chat, "❌ 未能添加：\n<pre>%s</pre>" % html.escape(out or "(没有输出)"),
                     ADBLOCK_SRC_BACK)
            return
        if kind in ("add", "del"):
            # 一条消息里可以给多个域名(换行或空格分隔)。批量走 CLI 的 rule-add-many ——
            # **不在这里循环调 N 次 rule-add**: 那只是把 N 次 mosdns 重启从用户手里搬进
            # 代码, 一次都没少, 而且中间任何一次撞上 pdg update 就卡住。
            names = text.split()
            if kind == "add" and len(names) > 1:
                send(chat, _adblock_bulk_reply(_adblock_bulk(names)), ADBLOCK_BACK); return
            d = _adblock_cli("rule-" + kind, text)
            send(chat, _adblock_reply(d, kind), ADBLOCK_BACK); return
        return
    if act == "add_exit":
        # state 已在上面 state.pop 清除 → 紧接着发的下一条不会再被当 add_exit。
        # 关键: 先无条件删含凭据(密码/uuid/服务器)的原消息 —— 独立线程, 不受 BUSY/执行器影响,
        # 所以 BUSY 拒绝、提交失败等路径下凭据仍被清除。解析+校验+写配置+重启才放后台。
        delete_credential_async(chat, mid)
        link = text
        def task(link=link):
            try:
                ob = parse_link(link)
            except Exception:  # noqa: BLE001        # 不回显原始链接/异常正文(可能含凭据)
                send_plain(chat, "解析失败: 链接格式不支持或有误(内容已隐去,可重发正确链接)")
                return
            tag = ob.get("tag")
            send_plain(chat, "⏳ 正在设置…")
            def mod(c):
                c["outbounds"] = [o for o in c["outbounds"] if o.get("tag") != ob["tag"]]
                c["outbounds"].append(ob)
            ok, msg = apply_sb(mod)
            link = ob = None                         # 尽力减少凭据在内存驻留(非安全擦除, Python 无法保证)
            if ok:
                send_plain(chat, f"✅ 已添加出口 <b>{tag}</b>")
            elif msg in (BUSY_MSG, NOLOCK_MSG):       # 锁冲突/锁不可用: 原样回显(不是校验失败)
                send_plain(chat, "❌ " + msg)
            else:                                    # 校验/重启失败: 正文可能含凭据 → 通用提示
                send_plain(chat, "❌ 添加失败: 配置校验未过, 已回滚(详情见服务器日志, 未回显链接内容)")
        run_bg(chat, task)
        return
    if act == "lan_add":
        def task():
            ok_, msg = lan_add_line(text)
            send(chat, ("✅ " if ok_ else "❌ ") + msg, LAN_BACK)
        send_plain(chat, "处理中…"); run_bg(chat, task); return
    if act == "add_group":
        p = text.split()
        if len(p) < 3:
            send_plain(chat, "格式: 组名 出口1 出口2 …(至少2个出口)"); return
        send_plain(chat, "⏳ 正在设置…")
        ok, msg = add_group(p[0], p[1:]); send_plain(chat, msg if ok else ("❌ " + msg)); return
    if act == "order_exit":
        send_plain(chat, "⏳ 正在设置…")
        ok, msg = reorder_exits(text.replace(",", " ").split()); send_plain(chat, msg if ok else ("❌ " + msg)); return
    if act.startswith("edit_grp:"):
        send_plain(chat, "⏳ 正在设置…")
        ok, msg = add_group(act.split(":", 1)[1], text.replace(",", " ").split())
        send_plain(chat, msg if ok else ("❌ " + msg)); return
    if act.startswith("rename_exit:"):
        send_plain(chat, "⏳ 正在设置…")
        ok, msg = rename_exit(act.split(":", 1)[1], text)
        send_plain(chat, msg if ok else ("❌ " + msg)); return
    if act == "add_rule":
        p = text.split()
        if len(p) != 2:
            send_plain(chat, "格式: 域名 出口"); return
        send_plain(chat, "⏳ 正在设置…")
        ok, msg = add_rule(p[0], p[1]); send_plain(chat, ("✅ " if ok else "") + msg); return
    if act == "del_rule":
        send_plain(chat, "⏳ 正在设置…")
        ok, msg = del_rule(text); send_plain(chat, ("✅ " if ok else "") + msg); return
    if act == "test_dom":
        send_plain(chat, test_domain(text)); return
    if act == "add_rs":
        p = text.split()
        if len(p) < 2:
            send_plain(chat, "格式: 规则集URL 出口 [名称] [类型(仅 .mrs 且无法识别类型时需要)]"); return
        # .mrs 的类型一般从文件二进制头认出来; 末尾若显式写了 domain/ipcidr 就当类型, 其余算名称
        behavior = ""
        rest = p[2:]
        if rest and rest[-1].lower() in MRS_BEHAVIORS:
            behavior = rest[-1].lower(); rest = rest[:-1]
        send_plain(chat, "正在下载规则集…")
        ok, msg = add_ruleset(p[0], p[1], " ".join(rest), behavior)
        send_plain(chat, ("✅ " if ok else "") + msg); return
    if act.startswith("rs_label:"):
        name = act.split(":", 1)[1]
        send_plain(chat, "⏳ 正在设置…")
        ok, msg = set_ruleset_label(name, "" if text.strip() == "-" else text)
        send_plain(chat, msg if ok else ("❌ " + msg)); return
    if act == "ios_ssid":
        if _platform() != "ios":         # 已清 state(act 用 pop 取出); Android 直接拒绝, 不生成文件
            ios_first_ssids.pop(chat, None)
            send_plain(chat, "此功能仅 iOS 平台可用(本机为 Android)。" + _platform_unconfirmed()); return
        ssids = [] if text.strip() == "-" else [l.strip()[:32] for l in text.splitlines() if l.strip()][:8]
        try:
            _ios_mods()
            # 首次启用(记录里还没有 current)⇒ **先问再生成**。以前这里从"没有 current"直接
            # 推断成"以前装过"(legacy=True) —— 那是在猜一件服务器没有渠道知道的事:
            #   · 猜"装过"而其实没装 ⇒ 用户白跑一趟去删一个不存在的描述文件, 状态页还一直
            #     挂着迁移提示;
            #   · 猜"没装过"而其实装过 ⇒ 旧那份是随机身份, iOS 把新的当成**另一个**描述文件
            #     并存, 手机上悄悄多出一个永远不会被更新的配置。
            # 两头都不报错, 所以只能问。SSID 先收下暂存, 得到回答之前一个字节都不写。
            if not (iosstate.load() or {}).get("current"):
                ios_first_ssids[chat] = ssids
                txt, kb = _ios_first_time_ask()
                send(chat, ("已收到强制直连名单: %s\n\n" % (", ".join(ssids) if ssids else "(清空)"))
                     + txt, kb)
                return
            send_plain(chat, _ios_send(chat, ssids, False))
        except Exception as e:  # noqa: BLE001
            send_plain(chat, f"生成失败: {e}")
        return
    if act == "set_dns":
        p = text.split()
        if len(p) < 2:
            send_plain(chat, "格式: remote|local 地址1 [地址2 …]"); return
        ok, msg = set_mosdns_upstream(p[0].lower(), p[1:]); send_plain(chat, msg if ok else ("❌ " + msg)); return
    if act == "set_dot":
        send_plain(chat, "正在校验域名并签发证书(约 30-60 秒, 期间代理短暂中断)…")
        ok, msg = set_dot_domain(text); send_plain(chat, msg if ok else ("❌ " + msg)); return
    if act == "restore":
        send_plain(chat, "请将备份 <code>.tar.gz</code> 以文件形式发送，不要发送文字。/cancel 取消。"); state[chat] = "restore"; return
    # 裸发一个像域名的文本: 当作想设 DoT 域名, 给一键按钮 (省得先点菜单进状态)
    if re.match(r"^(?=.{1,253}$)([a-z0-9-]+\.)+[a-z]{2,}$", text.lower()):
        d = text.lower()
        send(chat, f"是否将 <code>{d}</code> 设为 DoT 域名？\n"
                   f"请先确认其 A 记录已指向本机 <code>{_server_ip()}</code>（Cloudflare 请选择「仅 DNS」）。",
             {"inline_keyboard": [[{"text": "🌐 签发证书并切换", "callback_data": "dosetdot:" + d}],
                                  [{"text": "取消", "callback_data": "menu"}]]})
        return
    send_plain(chat, "发 /start 打开菜单")

# ── 文件 (配置恢复) ──
def handle_document(chat, doc):
    if state.get(chat) != "restore":
        send_plain(chat, "如要恢复配置: 先点菜单「♻️ 恢复」再发备份文件。"); return
    state.pop(chat, None)
    send_plain(chat, "正在校验并恢复…")
    try:
        data = tg_download(doc["file_id"])
        ok, msg = restore_from(data)
    except Exception as e:  # noqa: BLE001
        ok, msg = False, f"恢复失败: {e}"
    send_plain(chat, ("✅ " if ok else "❌ ") + msg)

def main():
    if not TOKEN:
        print("PDG_BOT_TOKEN 未设置, 退出"); return
    post("deleteWebhook", {"drop_pending_updates": False})
    cmds = [
        {"command": "start", "description": "打开菜单 / 状态"},
        {"command": "cancel", "description": "取消当前输入"}]
    post("setMyCommands", {"commands": cmds})
    post("setMyCommands", {"commands": cmds, "scope": {"type": "all_private_chats"}})
    print("pdg-bot v3 started, allowed:", ALLOWED, flush=True)
    try:                                   # 兜底: bot 重启后核验并收回本项目遗留的临时面板
        panel_ok, panel_msg = _panel_startup_cleanup()
        print(panel_msg if panel_ok else ("panel startup close failed: " + panel_msg), flush=True)
    except Exception as e:  # noqa: BLE001
        print("panel startup close err", type(e).__name__, flush=True)
    off = 0
    while True:
        r = post("getUpdates", {"offset": off, "timeout": 50})
        if not r.get("ok"):          # 网络/API 出错 → 退避, 别紧打循环
            time.sleep(3); continue
        for u in r.get("result", []):
            off = u["update_id"] + 1
            try:
                if "message" in u:
                    m = u["message"]
                    if m["from"]["id"] not in ALLOWED:
                        continue
                    bot_update_event(u)
                    if "text" in m:
                        handle_text(m["chat"]["id"], m["text"], m.get("message_id"), m["from"]["id"])
                    elif "document" in m:
                        handle_document(m["chat"]["id"], m["document"])
                elif "callback_query" in u:
                    q = u["callback_query"]
                    # 先停按钮转圈, 再跑可能较慢的 handle_cb(检查更新/测出口/自检等)。
                    answer_cb_async(q["id"])
                    if q["from"]["id"] in ALLOWED:
                        bot_update_event(u)
                        handle_cb(q["message"]["chat"]["id"], q["message"]["message_id"], q["data"], q["from"]["id"])
            except Exception as e:  # noqa: BLE001
                print("handle err", e, flush=True)

if __name__ == "__main__":
    main()
