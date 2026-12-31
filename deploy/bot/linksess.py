#!/usr/bin/env python3
"""PrivDNS Gateway 6.1B — 手机协助链路会话(一次性 token)。

这个模块被两个**不同身份**的进程共用:
  · root 的 `pdg link session ...` CLI —— 建会话、读状态、停会话;
  · DynamicUser 身份的 pdg-probe81 服务 —— 手机访问 :81 时消费 token。

所以文件所有权是这里最容易出错的地方, 单独说明:
  RuntimeDirectory=pdg-probe81 让 systemd 把 /run/pdg-probe81 建成 0700、属主是
  那个动态 UID。root 往里写没问题(root 绕过权限), 但**写出来的文件是 root:root
  0600** —— 动态 UID 读不到, 会话当场作废。所以 root 侧写完必须把文件 chown 成
  目录属主。反过来动态 UID 写时不 chown(它也没权限), 直接原子替换即可: 替换靠的
  是对**目录**的写权限, 而目录本来就是它的。
  绝不靠 0666/0777 或放宽 RuntimeDirectoryMode 绕过 —— 那等于把 token 摘要摊开
  给机器上任何一个本地用户。

隐私边界(6.1B 已拍板, 不得放宽):
  · 不存 token 原文, 只存 sha256;
  · 不存完整来源 IP, 只存 IPv4 /16 前缀与 inside_internal_cidr 布尔;
  · 不存 URL / Cookie / 请求体 / User-Agent / 普通查询域名。

会话状态**不进 pdgtx、不占全局配置写锁** —— 它是运行时数据, 跟受管配置无关。
"""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import time

# 2: 会话记录新增必填字段 internal_cidr(见 new_session 的说明)。旧状态没有这个字段,
# 而"缺了就从 profile.env 补"恰恰是这次要根除的东西 —— 所以升版号让 read_state 直接
# fail-closed。会话本来只有 300 秒寿命, 升级后最多让人重开一次测试。
# 3: 6.2B 新增 probe_label_sha256 与 observer。同样必填、同样 fail-closed ——
#    v2 记录里这两样都没有, 而"没有就当观察端一直可用"正是这轮要根除的误判来源。
#    不做原地伪升级(补几个默认值假装是 v3): 那等于凭空造出一个我们从未观测过的
#    observer 身份, 结算时会拿它去证明"全程可用"。
SCHEMA_VERSION = 3
RUNTIME_DIR = "/run/pdg-probe81"
STATE_NAME = "session.json"
STATE_MAX_BYTES = 4096

TTL_SECS = 300                 # 5 分钟
TOKEN_BYTES = 32               # secrets.token_urlsafe(32) → 256 bit
TOKEN_RE = re.compile(r"\A[A-Za-z0-9_-]{43}\Z")   # token_urlsafe(32) 的确定长度
MAX_INVALID_ATTEMPTS = 3

PROFILE_ENV = "/etc/privdns-gateway/profile.env"

# 稳定 reason code —— 对外契约, 改动等于破坏调用方
R_OK = "OK"
R_NO_SESSION = "NO_SESSION"
R_SESSION_EXPIRED = "SESSION_EXPIRED"
R_TOKEN_REUSED = "TOKEN_REUSED"
R_RATE_LIMITED = "RATE_LIMITED"
R_TOKEN_INVALID = "TOKEN_INVALID"
R_STATE_CORRUPT = "STATE_CORRUPT"
R_STATE_UNWRITABLE = "STATE_UNWRITABLE"
# 建会话前置条件不满足: profile.env 没有 PDG_INTERNAL_CIDR, 或它不是合法私网段。
# 不建半份会话 —— 没有判断基准的会话只会给出"无法判断", 白让人跑一趟手机。
R_NO_INTERNAL_CIDR = "NO_INTERNAL_CIDR"
R_NO_SERVER_IP = "NO_SERVER_IP"

REASONS = (R_OK, R_NO_SESSION, R_SESSION_EXPIRED, R_TOKEN_REUSED, R_RATE_LIMITED,
           R_TOKEN_INVALID, R_STATE_CORRUPT, R_STATE_UNWRITABLE, R_NO_INTERNAL_CIDR,
           R_NO_SERVER_IP)


def _runtime_dir():
    return os.environ.get("PDG_PROBE81_RUNTIME_DIR", RUNTIME_DIR)


def _state_path():
    return os.path.join(_runtime_dir(), STATE_NAME)


def _profile(key):
    """从 profile.env 读一个键(唯一真源)。读不到返回空串。"""
    try:
        with open(os.environ.get("PDG_PROFILE_ENV", PROFILE_ENV), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


# ── 隐私: 来源地址的处理 ──────────────────────────────────────────────────
def ipv4_16(addr):
    """只保留 IPv4 的 /16 前缀。IPv6 与非法输入一律返回 None ——
    宁可没有这条证据, 也不把一个没想清楚怎么脱敏的地址写进状态。"""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return None
    if ip.version != 4:
        return None
    a, b = str(ip).split(".")[:2]
    return "%s.%s.0.0/16" % (a, b)


def inside_internal_cidr(addr, cidr):
    """peer 地址在不在给定网段里。**cidr 必须由调用方给**, 这里不去读 profile.env。

    以前它在 cidr 为空时回落到 _profile("PDG_INTERNAL_CIDR")。真机上 probe81 以
    DynamicUser 跑, 读不到 0600 root:root 的 profile.env —— _profile() 把 PermissionError
    静默吞成空串, 于是这里恒返回 None, "来源在不在内网卡段"这条证据永远产不出来。
    判断基准现在由 root 侧在建会话时快照进会话记录(见 new_session)。"""
    if not cidr:
        return None
    try:
        return ipaddress.ip_address(addr) in ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None


# ── 状态读写 ─────────────────────────────────────────────────────────────
def _dir_owner():
    """RuntimeDirectory 的属主 —— 也就是 pdg-probe81 那个动态 UID。"""
    try:
        st = os.stat(_runtime_dir())
        return st.st_uid, st.st_gid
    except OSError:
        return None, None


def write_state(rec):
    """原子替换。root 写完 chown 给目录属主, 否则动态 UID 读不到。

    失败**不抛**, 返回 False —— 调用方(尤其 probe81)必须能在状态写不了的时候
    继续把普通探测的 200 返回出去。
    """
    d = _runtime_dir()
    blob = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(blob) > STATE_MAX_BYTES:
        return False
    tmp = os.path.join(d, ".%s.%d.tmp" % (STATE_NAME, os.getpid()))
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, blob)
            os.fsync(fd)
        finally:
            os.close(fd)
        uid, gid = _dir_owner()
        if uid is not None and os.geteuid() == 0 and uid != 0:
            # 只有 root 能 chown; 动态 UID 自己写时这一步跳过(它本来就是属主)。
            os.chown(tmp, uid, gid)
        os.replace(tmp, _state_path())
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def read_state():
    """返回 (rec, reason)。损坏一律 fail-closed —— 宁可当没有会话。"""
    p = _state_path()
    try:
        st = os.lstat(p)
    except OSError:
        return None, R_NO_SESSION
    # 必须是普通文件、单链接: 符号链接穿透或硬链接都可能把状态指到别处
    if not os.path.isfile(p) or os.path.islink(p) or st.st_nlink != 1:
        return None, R_STATE_CORRUPT
    if st.st_size > STATE_MAX_BYTES:
        return None, R_STATE_CORRUPT
    try:
        with open(p, encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None, R_STATE_CORRUPT
    if not isinstance(rec, dict) or rec.get("schema_version") != SCHEMA_VERSION:
        return None, R_STATE_CORRUPT
    # internal_cidr 与其它几个一样是必填。缺了不猜、不从 profile 补 —— 那正是 P0 的来源。
    for k in ("session_id", "token_sha256", "created_at", "expires_at", "state",
              "internal_cidr", "probe_label_sha256", "observer"):
        if k not in rec:
            return None, R_STATE_CORRUPT
    # 动态 UID 换过之后不许误读上一任留下的会话。RuntimeDirectory 停服即销毁, 正常
    # 情况下读不到旧文件; 这一层是兜底(比如目录被手工重建过)。
    uid, _g = _dir_owner()
    if rec.get("owner_uid") is not None and uid is not None and rec["owner_uid"] != uid:
        return None, R_STATE_CORRUPT
    return rec, R_OK


def clear_state():
    try:
        os.unlink(_state_path())
        return True
    except OSError:
        return False


# ── 会话生命周期 ─────────────────────────────────────────────────────────
def _now():
    return time.time()


def _expired(rec, now=None):
    return (now if now is not None else _now()) >= rec.get("expires_at", 0)


def new_probe_label():
    """本次 session 的 DoT 探测标识: 12 随机字节 → 24 位小写 hex(96 bit)。

    为什么**不复用** HTTP token: 两条链路证明的是不同的事(:81 证明来源在内网段,
    DoT 探测证明查询经过了 DoT 接收路径), 它们各自的暴露面也不同 —— token 会出现在
    用户点开的 URL 里、可能进浏览器历史; label 会出现在 DNS 查询名里、会被沿途的
    解析器看到。同一个值同时走两条路, 等于让其中一条的泄露把另一条也带塌。

    形状必须与 dotwitness.LABEL_RE 完全一致 —— 那边是 fail-closed 的白名单, 这边
    生成的东西不合它的形状就永远匹配不上, 而且是静默匹配不上。
    """
    return secrets.token_bytes(12).hex()


def observer_identity(unit="pdg-dotwitness.service"):
    """观察端的**启动身份**快照。返回 dict, 任何读不到的部分都留空而不是猜。

    为什么不能只看结算时的 is-active: 那只证明"现在活着", 不证明"整个窗口都活着"。
    窗口中崩一次再拉起来, is-active 照样是 active, 而那段时间里手机的查询根本没人接 ——
    据此说"没观测到"就是在撒谎。InvocationID 每次启动都换(实测: restart 变、
    kill -9 后自动重启也变、无事件时稳定), 拿它当"同一段运行"的身份正好。

    解析按 KEY=VALUE, **不按输出位置**: 实测请求 `-p SubState -p ActiveState` 得到的
    顺序是 ActiveState 在前, 位置取值必然错位。
    """
    out = {"unit": unit, "invocation_id": "", "active_state": "",
           "sub_state": "", "n_restarts": "", "installed": False}
    try:
        p = subprocess.run(
            ["systemctl", "show", unit, "--no-pager",
             "-p", "InvocationID", "-p", "ActiveState", "-p", "SubState",
             "-p", "NRestarts", "-p", "LoadState"],
            capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        return out
    kv = {}
    for line in (p.stdout or "").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            kv[k.strip()] = v.strip()
    out["invocation_id"] = kv.get("InvocationID", "")
    out["active_state"] = kv.get("ActiveState", "")
    out["sub_state"] = kv.get("SubState", "")
    out["n_restarts"] = kv.get("NRestarts", "")
    # 不存在的 unit: systemctl show 仍然 rc=0, 只是值全空(实测) —— 所以不能看 rc,
    # 要看 LoadState。loaded 之外(not-found / masked / error)一律当没装。
    out["installed"] = kv.get("LoadState", "") == "loaded"
    return out


def new_session(internal_cidr, probe_domain=None, metrics_baseline=None,
                probe_label=None):
    """建一次新会话。同时最多 1 个 —— 直接覆盖旧的, 旧 token 当场失效。

    `internal_cidr` 是**本次会话的判断基准快照**, 由 root 侧从 profile.env 读出并规范化后
    传进来(见 start_session)。为什么要快照而不是每次现读:
      · probe81 以 DynamicUser 跑, 根本读不到 0600 root:root 的 profile.env;
      · 快照还带来一条明确语义 —— 会话建立之后即使有人改了 profile.env, **本次**测试仍按
        建立时的网段判断; 想用新网段就重开一次测试。诊断过程中判据不该在脚下变。

    返回 (token, rec)。token **只在这里**以原文形式存在, 之后一律只留 sha256。

    `probe_label` 由调用方(start_session)生成并传入 —— 明文的持有者只能有一个, 让它
    留在最外层比在这里生成再传出去更难写错。不传就现生成一个: 记录里永远有摘要, 缺
    这个字段的会话在结算时会被判 UNAVAILABLE, 那不是"更安全"而是更难查。明文在这里
    **用完即弃**, 一个字节都不进记录。
    """
    token = secrets.token_urlsafe(TOKEN_BYTES)
    probe_label = probe_label or new_probe_label()
    now = _now()
    uid, _g = _dir_owner()
    rec = {
        "schema_version": SCHEMA_VERSION,
        "session_id": secrets.token_hex(4),
        "token_sha256": hashlib.sha256(token.encode("ascii")).hexdigest(),
        "created_at": now,
        "expires_at": now + TTL_SECS,
        "ttl_secs": TTL_SECS,
        "state": "waiting",
        "http_consumed_at": None,
        "invalid_attempts": 0,
        "max_invalid_attempts": MAX_INVALID_ATTEMPTS,
        "probe_domain": probe_domain,
        "internal_cidr": internal_cidr,     # 本次会话的判断基准(快照, 见上)
        "source": None,
        "metrics_baseline": metrics_baseline,
        "owner_uid": uid,
        # ── 6.2B: DoT 侧的关联与观察端身份 ──────────────────────────────
        # 只存摘要。明文 label 若落进这里, 任何能读到 session.json 的人(probe81 的
        # 动态 UID 就能)都可以自己发一条查询把证据造出来 —— 证据就不再证明任何事。
        "probe_label_sha256": hashlib.sha256(probe_label.encode("ascii")).hexdigest(),
        # 建会话时刻的观察端启动身份。结算时要求它没变过 —— 这是"观察端覆盖了完整
        # 窗口"的唯一证明。这里读不到就留 None, 结算时一律 UNAVAILABLE, 不猜。
        "observer": observer_identity(),
    }
    return token, rec


def consume(token, client_ip, now=None):
    """probe81 侧: 消费一次 token。返回 (accepted, reason, rec_or_None)。

    这是唯一会被外部输入驱动的入口, 判定顺序是刻意的:
      1) token 形状不合法 → 连读状态都不必, 也不计入尝试次数(挡扫描噪声);
      2) 没有会话 / 状态损坏 → fail-closed;
      3) 已过期 → SESSION_EXPIRED(不再接受, 但也不当成"尝试");
      4) 尝试次数已满 → RATE_LIMITED;
      5) 已消费过 → TOKEN_REUSED;
      6) 比对失败 → 计一次尝试, TOKEN_INVALID;
      7) 通过 → 记录成功事件。
    """
    now = now if now is not None else _now()
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        return False, R_TOKEN_INVALID, None
    rec, why = read_state()
    if rec is None:
        return False, why, None
    if _expired(rec, now):
        return False, R_SESSION_EXPIRED, rec
    if rec.get("invalid_attempts", 0) >= rec.get("max_invalid_attempts", MAX_INVALID_ATTEMPTS):
        return False, R_RATE_LIMITED, rec
    if rec.get("http_consumed_at") is not None:
        return False, R_TOKEN_REUSED, rec
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    if not hmac.compare_digest(digest, rec.get("token_sha256", "")):
        rec["invalid_attempts"] = rec.get("invalid_attempts", 0) + 1
        if rec["invalid_attempts"] >= rec.get("max_invalid_attempts", MAX_INVALID_ATTEMPTS):
            rec["state"] = "rate_limited"
        write_state(rec)
        return False, R_TOKEN_INVALID, rec
    # 成功。**不删整场会话** —— DNS 那半边还没观测完, 要留到 TTL 到期或显式 stop。
    rec["http_consumed_at"] = now
    rec["state"] = "http_seen"
    rec["source"] = {
        "ipv4_16": ipv4_16(client_ip),
        # 用**建会话时快照下来的**网段, 不现读 profile.env: 动态用户读不到它, 而且
        # 诊断过程中判据不该变。
        "inside_internal_cidr": inside_internal_cidr(client_ip, rec.get("internal_cidr")),
    }
    if not write_state(rec):
        # 状态写不下去: 会话功能降级, 但**不能**把这当成失败往上抛 ——
        # probe81 的调用方仍要返回 200, 否则 iOS OnDemand 会判定探测失败。
        return True, R_STATE_UNWRITABLE, rec
    return True, R_OK, rec


def status(now=None):
    """CLI 侧: 当前会话的稳定 schema。没有会话时 reason=NO_SESSION。"""
    now = now if now is not None else _now()
    rec, why = read_state()
    if rec is None:
        return {"schema_version": SCHEMA_VERSION, "active": False, "reason": why,
                "session": None}
    expired = _expired(rec, now)
    return {
        "schema_version": SCHEMA_VERSION,
        "active": not expired,
        "reason": R_SESSION_EXPIRED if expired else R_OK,
        "session": {
            "session_id": rec["session_id"],
            "state": "expired" if expired else rec.get("state"),
            "created_at": rec["created_at"],
            "expires_at": rec["expires_at"],
            "remaining_secs": max(0, int(rec["expires_at"] - now)),
            "http_consumed": rec.get("http_consumed_at") is not None,
            "http_consumed_at": rec.get("http_consumed_at"),
            "invalid_attempts": rec.get("invalid_attempts", 0),
            "max_invalid_attempts": rec.get("max_invalid_attempts", MAX_INVALID_ATTEMPTS),
            "probe_domain": rec.get("probe_domain"),
            "source": rec.get("source"),
            "metrics_baseline": rec.get("metrics_baseline"),
        },
    }


# ── CLI ──────────────────────────────────────────────────────────────────
# 这里可以 import checks(与 linkstat / doctor / report 同风格), 但**只在函数内**:
# 模块顶层保持纯标准库, 否则 pdg-probe81 那个 DynamicUser 进程也会被拖着一起加载。
def _dot_domain():
    try:
        import checks
        return checks._dot_file() or ""
    except Exception:  # noqa: BLE001
        return ""


def _server_ip():
    """网关地址。profile.env 里手工写了就用它; 安装器**不往那里写**这一项(它只是安装时的
    环境变量), 所以没写时取已生成配置里的那一个 —— 与自检、报告读的是同一处。"""
    ip = _profile("PDG_SERVER_IP")
    if ip:
        return ip
    try:
        import checks
        return checks._server_ip() or ""
    except Exception:  # noqa: BLE001
        return ""


def make_probe_domain():
    """`<随机>.probe.<DoT域名>` —— 随机前缀是为了**绕开本机与手机侧的 DNS 缓存**:
    固定域名第二次查就可能直接命中缓存, 根本不会产生到达 mosdns 的查询。"""
    dot = _dot_domain()
    if not dot:
        return None
    return "%s.probe.%s" % (secrets.token_hex(6), dot)


_TWO_STEP = """请在**手机上**依次做两步(用要诊断的那张 SIM 卡, 关掉 Wi-Fi):

  第 1 步 打开这个数字地址的链接 —— 让服务器观察到一次来自手机的 HTTP 请求:
      %s

  第 2 步 再打开这个随机子域 —— 触发一次不会命中缓存的 DNS 查询:
      %s

说明:
  · 第 1 步是本次唯一会被记录下来的证据; 做完回来看 `pdg link session status`。
    它只说明"服务器观察到本次会话的 HTTP 请求", 不代表 SIM/APN、DoT 或手机整体
    联网正常。
  · 第 2 步的网页**最终打不开是预期结果** —— 它要的是那一次 DNS 查询本身,
    不是网页内容。
  · **当前版本暂不采集第 2 步的证据**, 因此无法判断手机的 DoT 查询是否到达;
    这不代表正常, 也不代表故障。DNS 实时证据将在后续版本重新设计, 技术原因
    见项目路线图(docs/ROADMAP.md)。现在做第 2 步只是为了顺手排除缓存干扰,
    不会产生诊断结论。
  · 两步都没有证据, 不等于手机故障; 只说明这次没观察到。
  · 只有第 1 步有证据而第 2 步没有, 优先检查 Private DNS / 描述文件是否启用 ——
    但这不能断言它一定关着。

做完后回来跑: pdg link session status"""


def start_session():
    """建一次会话并给出第 1 步的 URL —— **CLI 与 Bot 唯一的入口**。

    以前这套动作(取 metrics 基线 → 造探测域名 → new_session → 落盘 → 拼 URL)散在 CLI 的
    main() 里, Bot 要用就得照抄一遍。照抄的代价不是重复代码, 是**两份会随时间分叉**:
    token 长度、TTL、URL 形状、写盘时机任何一处改了, 另一边不会跟着改, 而用户只看得到
    Bot 那一份 —— 到时候 CLI 说会话有效、Bot 说没有, 谁也说不清哪个对。

    返回 (ok, payload)。ok=False 时 payload["error"] 是给人看的原因。
    payload["step1_url"] 里带 token 原文 —— 这是**唯一**允许出现原文的地方, 调用方只准把
    它放进一次性的按钮, 不许写进正文、日志或状态。
    """
    # 判断基准: 从 profile.env 这个唯一真源读, 用 cidrgen 这个唯一校验器验, 再规范化。
    # 三样都不另起一套 —— 多一套解析器就是多一种"两边说法不一致"的可能。
    # cidrgen 只在这里(root 侧)导入: 模块顶层要保持纯标准库, 否则 DynamicUser 那个
    # probe81 进程也会被拖着一起加载。
    raw = _profile("PDG_INTERNAL_CIDR")
    if not raw:
        return False, {"error": "profile.env 里没有 PDG_INTERNAL_CIDR",
                       "reason": R_NO_INTERNAL_CIDR}
    try:
        import cidrgen
        okc, why = cidrgen.valid_cidr(raw)
    except Exception:  # noqa: BLE001
        return False, {"error": "读不到 CIDR 校验器(cidrgen)", "reason": R_NO_INTERNAL_CIDR}
    if not okc:
        return False, {"error": "PDG_INTERNAL_CIDR 不可用: %s" % why,
                       "reason": R_NO_INTERNAL_CIDR}
    cidr = str(ipaddress.ip_network(raw, strict=False))      # 规范化后再快照

    # 网关地址也是必需的**判断基准**, 与内网段同级: 第 1 步的链接就是
    # `http://<网关IP>:81/probe?t=…`, 没有它拼出来的东西必然点不通。
    # 这一步必须排在 new_session/write_state **之前** —— 否则用户拿到一个坏链接的同时
    # 还占着一笔已经写盘的会话, "再测一次"会撞上它。以前这里是
    # `ip = _server_ip() or "<网关IP>"`: 拿字面占位符顶上, 界面看不出任何异常。
    ip = _server_ip()
    if not ip:
        return False, {"error": "取不到网关 IP(profile.env 里没有 PDG_SERVER_IP, 分流配置里"
                               "也没有)—— 拼不出手机要打开的那个地址",
                       "reason": R_NO_SERVER_IP}

    baseline = None
    try:
        import linkmetrics
        baseline = linkmetrics.snapshot()
    except Exception:  # noqa: BLE001
        baseline = None
    domain = make_probe_domain()
    # 明文 probe label 的**唯一**持有者就是这一层。它进不了状态文件(那里只有摘要),
    # 也不进日志 —— 和 token 一样, 只允许出现在交给用户的那一次返回值里。
    probe_label = new_probe_label()
    token, rec = new_session(cidr, probe_domain=domain, metrics_baseline=baseline,
                             probe_label=probe_label)
    if not write_state(rec):
        return False, {"error": "会话状态写不下去(%s 不可写?)" % _runtime_dir(),
                       "reason": R_STATE_UNWRITABLE}
    return True, {
        "session_id": rec["session_id"],
        "expires_at": rec["expires_at"],
        "ttl_secs": rec["ttl_secs"],
        "probe_domain": domain,
        # 第 2 步要查的那个名字。label 在这里第一次也是最后一次以明文出现。
        "probe_label": probe_label,
        "probe_qname": ("%s.probe.%s" % (probe_label, domain)) if domain else None,
        "step1_url": "http://%s:81/probe?t=%s" % (ip, token),
        "step2_url": "http://%s/" % domain if domain else "(DoT 域名未配置, 第 2 步不可用)",
    }


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    sub = argv[0] if argv else "status"

    if sub == "start":
        okk, p = start_session()
        if not okk:
            # 这是**服务器上的技术输出**, 保留具体路径(有人能据此排查); 但不做
            # "DNS/代理不受影响"这种保证 —— 写不了运行目录的机器上没法保证它。
            print("%s —— 会话未建立。" % p["error"], file=sys.stderr)
            print("请运行 sudo pdg doctor 检查网关状态。", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": True,
                              "session_id": p["session_id"],
                              "expires_at": p["expires_at"],
                              "ttl_secs": p["ttl_secs"],
                              "step1_url": p["step1_url"], "step2_url": p["step2_url"],
                              "probe_domain": p["probe_domain"]},
                             ensure_ascii=False, indent=1))
        else:
            print("已建立链路诊断会话 %s(%d 秒内有效, 同时只允许一个)。\n"
                  % (p["session_id"], p["ttl_secs"]))
            print(_TWO_STEP % (p["step1_url"], p["step2_url"]))
        return 0

    if sub == "stop":
        had, _ = read_state()
        clear_state()
        if as_json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": True,
                              "stopped": had is not None}, ensure_ascii=False))
        else:
            print("会话已停止。" if had is not None else "当前没有会话。")
        return 0

    if sub in ("status", ""):
        st = status()
        if as_json:
            print(json.dumps(st, ensure_ascii=False, indent=1))
            return 0
        if st["session"] is None:
            print("当前没有链路诊断会话(%s)。用 `pdg link session start` 建一个。"
                  % st["reason"])
            return 0
        s = st["session"]
        print("会话 %s  状态=%s  剩余 %ds" % (s["session_id"], s["state"],
                                             s["remaining_secs"]))
        print("  HTTP 探测: %s" % ("已观察到" if s["http_consumed"] else "尚未观察到"))
        if s["source"]:
            print("    来源网段 %s, 命中内网卡段: %s"
                  % (s["source"].get("ipv4_16"), s["source"].get("inside_internal_cidr")))
        print("  无效尝试: %d/%d" % (s["invalid_attempts"], s["max_invalid_attempts"]))
        if s["probe_domain"]:
            print("  探测子域: %s" % s["probe_domain"])
        return 0

    print("用法: pdg link session <start|status|stop> [--json]", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
