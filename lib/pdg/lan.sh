# shellcheck shell=bash
# ══ 内网面板(方案 B) ═════════════════════════════════════════════════════════
# 手机零 App 访问家里的内网面板: 手机 →(SIM)→ 网关 → tailnet → 家里的设备。
# 设计与三道门见 docs/design-lan-panels.md。这里是面板表的增删查与门一的判定入口;
# 反代与证书的生命周期另见 `pdg lan enable/disable`。
LAN_TABLE_PATH="${PDG_LAN_TABLE:-/etc/privdns-gateway/lan-panels.json}"

# 面板表的**当前内容**(不存在则给一张空表)。给空表而不是报错: 第一次 add 之前它本来
# 就不该存在, 让用户先手动建一个空 JSON 是没有道理的仪式。
_lan_cur(){
  if [[ -s "$LAN_TABLE_PATH" ]]; then cat "$LAN_TABLE_PATH"
  else printf '{\n  "panels": []\n}\n'; fi
}

# 一笔事务改面板表。骨架与 _pdg_cidr_transact 相同 —— 候选由 lanpanel.py 生成(不写盘),
# 落盘、校验、观察、回滚全交给 pdgtx。
#   $1 = 事务 op 名(进台账, 事后能看出这笔是谁发起的)
#   $2.. = 传给 lanpanel.py 的子命令与参数
_lan_transact(){
  local op="$1"; shift
  local mod txm wd txid sha rc=0
  mod="$(_pdg_module lanpanel.py)" || { c_y "❌ 找不到 lanpanel.py, 未改动任何文件。"; return 1; }
  txm="$(_pdg_module pdgtx.py)"    || { c_y "❌ 找不到 pdgtx.py(事务核心缺失), 未改动任何文件。"; return 1; }

  local pend; pend="$(python3 "$txm" pending 2>/dev/null)"
  if [[ -n "$pend" ]]; then
    c_y "⛔ 有未完成的配置事务, 本次拒绝执行(未改动任何文件):"
    printf '%s\n' "$pend" | sed 's/^/    /'
    c_y "   请先 sudo pdg tx show <id> 查看, 再 sudo pdg tx recover <id> 收尾。"
    return 1
  fi

  wd="$(mktemp -d)" || { c_y "❌ 无法创建临时目录"; return 1; }
  _lan_cur > "$wd/cur.json"

  # 先在候选上跑一遍, 不合法就在**碰事务之前**停下 —— 开了事务再失败要多一次 abort,
  # 而失败原因(表不合法)与事务毫无关系。
  # lanpanel.py 的契约是 `<子命令> <表路径> [选项...]` —— 表路径在**第二位**, 不是最后。
  # 拼在最后会让 --name 被当成表路径, 报出来的错是"读不了面板表 --name", 与真正的原因
  # 隔着一层。
  local sub="$1"; shift
  if ! python3 "$mod" "$sub" "$wd/cur.json" "$@" > "$wd/new.json" 2>"$wd/err"; then
    c_y "❌ 拒绝改动(未改动任何文件):"
    [[ -s "$wd/err" ]] && sed 's/^/    /' "$wd/err"
    [[ -s "$wd/new.json" ]] && sed 's/^/    /' "$wd/new.json"
    rm -rf "$wd"; return 1
  fi

  txid="$(python3 "$txm" new --source cli --op "$op" 2>"$wd/err")" || {
    c_y "❌ 无法开始配置事务: $(tr -d '\n' < "$wd/err")"; rm -rf "$wd"; return 1; }

  # 前置条件: 生成候选时表是什么样。不存在用 "-" 表示 —— 第一次 add 走的正是这条路。
  if [[ -s "$LAN_TABLE_PATH" ]]; then
    if ! python3 "$txm" read --target lan_panels > "$wd/raw" 2>"$wd/err"; then
      c_y "❌ 读不到面板表: $(tr -d '\n' < "$wd/err") → 未改动任何文件。"
      python3 "$txm" abort "$txid" >/dev/null 2>&1 || true; rm -rf "$wd"; return 1
    fi
    sha="$(head -1 "$wd/raw")"
  else
    sha="-"
  fi

  if ! python3 "$txm" stage --tx "$txid" --target lan_panels --file "$wd/new.json" --expect "$sha" 2>"$wd/err"; then
    c_y "❌ 暂存候选失败: $(tr -d '\n' < "$wd/err") → 未改动任何文件。"
    python3 "$txm" abort "$txid" >/dev/null 2>&1 || true; rm -rf "$wd"; return 1
  fi

  local out; out="$(python3 "$txm" apply --tx "$txid" 2>"$wd/err")"; rc=$?
  if [[ "$rc" == 0 ]]; then rm -rf "$wd"; return 0; fi
  case "$rc" in
    4) c_y "⛔ 已有配置操作在执行(锁被占用), 本次未改动任何文件。";;
    5) c_y "⛔ 拒绝执行(未改动任何文件):"; [[ -s "$wd/err" ]] && sed 's/^/    /' "$wd/err";;
    *) c_y "❌ 面板表变更失败, 已按 before-image 回滚:"
       [[ -s "$wd/err" ]] && sed 's/^/    /' "$wd/err"
       [[ -n "$out" ]] && printf '%s\n' "$out" | sed 's/^/    /';;
  esac
  rm -rf "$wd"; return 1
}

_lan_list(){
  local mod; mod="$(_pdg_module lanpanel.py)" || { echo "找不到 lanpanel.py"; return 1; }
  local t; t="$(mktemp)"; _lan_cur > "$t"
  python3 "$mod" list "$t"; local rc=$?; rm -f "$t"; return $rc
}

# 门一: 判一批网段能不能接受。判据全部来自本机现状 —— 内网卡来源段取 profile.env,
# 本机接口网段现读, 不让调用方传, 免得"传错一个参数"变成"判据看起来通过了"。
_lan_routes(){
  local mod; mod="$(_pdg_module lanroute.py)" || { echo "找不到 lanroute.py"; return 1; }
  [[ $# -gt 0 ]] || { echo "用法: pdg lan routes <网段>...  (判断家里通告的子网路由能不能接受)"; return 1; }
  local internal; internal="$(sed -n 's/^[[:space:]]*PDG_INTERNAL_CIDR=//p' "$PROFILE_ENV" 2>/dev/null | tail -1)"
  local -a args=(judge)
  if [[ -n "$internal" ]]; then
    args+=(--internal "$internal")
  else
    # 取不到内网卡来源段 = 门一里**最要紧的那条判据跑不了**。放行与拒绝两条路上都要说,
    # 而不是只在成功时轻描淡写提一句 —— 否则用户会拿着一个"✅ 可以接受"去接受一个
    # 其实会把分流打烂的网段, 而那正是这道门存在的全部理由。
    c_y "⚠️ 读不到 PDG_INTERNAL_CIDR($PROFILE_ENV) —— **与内网卡来源段相交**这条判据本次没跑。"
    c_y "   下面的结论只覆盖了默认路由、本机接口、tailnet 自身段、环回这四条。"
    echo
  fi
  local a
  while read -r a; do [[ -n "$a" ]] && args+=(--local "$a"); done < <(
    ip -o -4 addr show scope global 2>/dev/null | awk '{print $4}'
    ip -o -6 addr show scope global 2>/dev/null | awk '{print $4}')
  local out rc
  out="$(python3 "$mod" "${args[@]}" "$@" 2>&1)"; rc=$?
  case "$rc" in
    0) c_g "✅ 这些网段可以接受:"; printf '  %s\n' "$@"
       echo "   判据: 与内网卡来源段(${internal:-未配置})、本机接口网段、tailnet 自身段都不相交, 也不是默认路由。"
       return 0;;
    2) c_y "⛔ 有网段不能接受 —— 接受它们会让手机的分流数据面错乱, 而配置上看不出来:"
       printf '%s\n' "$out" | while IFS=$'\t' read -r tag why; do echo "   [$tag] $why"; done
       [[ -z "$internal" ]] && c_y "   (再说一遍: 与内网卡来源段相交那条**没跑**, 所以这份清单可能还不全)"
       echo
       echo "   家里那侧改小通告范围之后再来。别在本机 \`tailscale set --accept-routes\` 硬接 ——"
       echo "   那会让上面这些后果真的发生。"
       return 1;;
    *) c_y "❌ 判定没跑起来: $out"; return 1;;
  esac
}

# 风险②: 签面板证书的 DNS token 会不会顺带能签本项目自己的 DoT 域名。
#
# 这不是"多一个凭据"而是**权限升级**: token 按 zone 授权, 而面板域名与 DoT 域名通常在
# 同一个 zone 里 —— 一台被拿下的网关可以用它签发 DoT 域名的证书, 进而 MITM 用户自己的
# DNS。面板被看到是一回事, DNS 被劫持是另一回事。
#
# 只警告不阻断: 用户完全可以接受这个风险(自己家、自己用), 那是他的决定。但他必须**知道**
# 自己在决定什么 —— 这条不能只写在文档第 7 节里等人去读。
_lan_zone_warn(){
  local mod dot risks
  mod="$(_pdg_module lanpanel.py)" || return 0
  dot="$(cat /opt/pdg-bot/dot-domain 2>/dev/null)"
  [[ -n "$dot" ]] || return 0
  # 退出码要**逐个分辨**, 不能只分"成功/其他": 0=没风险, 2=有风险, 其余=判据没跑起来。
  # 写成 `... && return 0` 的话, 任何一种失败(模块旧、参数不认、python 挂了)都会被当成
  # "有风险", 而错误文本会被原样当成风险清单打出来 —— 一条本该提醒人的警告变成噪音,
  # 用户下次就不看它了。
  local rc
  risks="$(python3 "$mod" zone-risk "$LAN_TABLE_PATH" "$dot" 2>/dev/null)"; rc=$?
  case "$rc" in
    0) return 0;;
    2) : ;;                     # 有风险, 往下报
    *) c_y "  ⚠️ 同 zone 风险判据没跑起来(lanpanel.py zone-risk 退出码 $rc) —— 这一条本次没检查。"
       return 0;;
  esac
  [[ -n "$risks" ]] || return 0
  echo
  c_y "  ⚠️ 风险: 面板域名与本项目的 DoT 域名($dot)在同一个 zone 里"
  printf '%s\n' "$risks" | while IFS=$'\t' read -r h z; do echo "       $h  ←同 zone→  $dot   ($z)"
  done
  c_y "     签发面板证书要一个能改这个 zone 的 DNS token, 而那个 token **也能签发 $dot**。"
  c_y "     于是一台被拿下的网关可以给你的 DoT 域名签一张真证书, 反过来 MITM 你自己的 DNS ——"
  c_y "     面板被看到是一回事, DNS 被劫持是另一回事。"
  echo "     收窄的办法: 面板用单独的子域, 并把 _acme-challenge 用 CNAME 委派到一个**单独的 zone**,"
  echo "     让 token 只控制那一个 zone。"
}

_lan_status(){
  echo "内网面板(方案 B)"
  if [[ -s "$LAN_TABLE_PATH" ]]; then
    local n; n="$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1])).get("panels",[])))' "$LAN_TABLE_PATH" 2>/dev/null || echo '?')"
    echo "  面板表: $LAN_TABLE_PATH ($n 条)"
    local mod; mod="$(_pdg_module lanpanel.py)" || mod=""
    if [[ -n "$mod" ]]; then
      if python3 "$mod" check "$LAN_TABLE_PATH" >/dev/null 2>&1; then
        c_g "  门二(白名单映射): 通过"
      else
        c_y "  ⚠️ 门二: 面板表**没通过校验** —— 跑 pdg lan check 看具体哪条"
      fi
      _lan_zone_warn
    fi
  else
    echo "  面板表: 还没有(用 pdg lan add 加第一条)"
  fi
  if command -v tailscale >/dev/null 2>&1 && ip -o link show tailscale0 >/dev/null 2>&1; then
    local acc; acc="$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit()
r=(d.get("Self") or {}).get("AllowedIPs") or []
print(" ".join(x for x in r if not x.startswith(("100.","fd7a:"))))' 2>/dev/null)"
    echo "  Tailscale: 已连接${acc:+; 本机通告 $acc}"
  else
    c_y "  ⚠️ Tailscale 没在跑 —— 方案 B 的整条链路都要经它, 先把它装好并认证"
  fi
}

LAN_USER="pdg-lan"
# 反代以 pdg-lan 身份跑, 它要读的东西全放这里(750 root:pdg-lan)。
# **不放 /etc/privdns-gateway/** —— 那个目录是 700 root:root, 里面有 profile.env 与
# DNS API 凭据; 为了让反代读一份配置就把它开出去是不划算的交换。而且只给文件 640 也没用:
# 进不去父目录一样 permission denied, 而报错显示的是"读配置失败"。
LAN_ETC="/etc/pdg-lan"
LAN_CADDYFILE="$LAN_ETC/caddy.conf"
LAN_NFT_CONF="/etc/nftables-pdg-lan.conf"
LAN_CERT_DIR="$LAN_ETC/certs"
# DNS 服务商凭据。放 $LAN_ETC 下而不是 /etc/privdns-gateway/:
#   · 普通卸载会把 $LAN_ETC 整个删掉 —— 凭据因此跟着走。服务没了而能改你 DNS 记录的
#     token 还留在盘上, 比不卸载更糟。
#   · /etc/privdns-gateway 在普通卸载路径上**必须一个字节都不碰**(里面有 iOS 描述文件的
#     身份记录, 丢了手机上那份描述文件从此无法更新, 而界面什么都不报)。
#   · 目录是 750 root:pdg-lan, 但这个文件是 **600 root:root** —— 反代能穿越目录,
#     读不到文件。目录可穿越不等于文件可读。
LAN_DNS_ENV="$LAN_ETC/dns.env"
LAN_UNIT="/etc/systemd/system/pdg-lan.service"
LAN_STATE_DIR="/var/lib/pdg-lan"
ACME_HOME="/opt/pdg-acme"
LAN_CADDY_BIN="/usr/local/bin/caddy"
# 面板证书续期的定时器(生成函数在 lib/units.sh, 为什么要有它也写在那里)。
LAN_CERT_SVC="/etc/systemd/system/pdg-lan-cert.service"
LAN_CERT_TIMER="/etc/systemd/system/pdg-lan-cert.timer"
# 反代的监听地址: lanpanel.render_caddy 的默认 bind 加 443, 而 _lan_render 不传 --bind。
# 只用来**问反代此刻给出的是哪张证书**, 不用来配置它。
LAN_LISTEN="127.0.0.1:443"

_lan_arch(){ case "$(dpkg --print-architecture 2>/dev/null)" in amd64) echo amd64;; arm64) echo arm64;; *) return 1;; esac; }

# Caddy: 官方原版静态二进制, 钉版本 + 钉 SHA256。已经是指定版本就不动。
#
# 换版时正在用的那份到最后一步才动: 取件核对 → 用**新版**校验现有反代配置(不认就不换)→ 同目录改名
# 换上。反代在跑就重启, 并且要握手拿得到证书才算数; 起不来就换回旧的再启动。
_lan_caddy_ver(){ "$1" version 2>/dev/null | awk 'NR==1{print $1}'; }

_lan_install_caddy(){
  local arch t want cur new="$LAN_CADDY_BIN.new" old="$LAN_CADDY_BIN.old"
  arch="$(_lan_arch)" || { c_y "❌ 不支持的架构: $(dpkg --print-architecture 2>/dev/null)"; return 1; }
  # shellcheck source=lib/versions.sh
  source "$REPO_DIR/lib/versions.sh" 2>/dev/null || { c_y "❌ 读不到 lib/versions.sh"; return 1; }
  cur=""; [[ -x "$LAN_CADDY_BIN" ]] && cur="$(_lan_caddy_ver "$LAN_CADDY_BIN")"
  if [[ "$cur" == "$CADDY_VER" ]]; then
    echo "  Caddy 已是指定版本 $CADDY_VER"; return 0
  fi
  want="${PDG_SHA256[caddy-$arch]:-}"
  [[ -n "$want" ]] || { c_y "❌ lib/versions.sh 里没有 caddy-$arch 的钉死 SHA256, 拒绝安装。"; return 1; }
  t="$(mktemp -d)" || return 1
  c_g "下载 Caddy $CADDY_VER ($arch)…"
  if ! curl -fsSL --max-time 180 \
       "https://github.com/caddyserver/caddy/releases/download/${CADDY_VER}/caddy_${CADDY_VER#v}_linux_${arch}.tar.gz" \
       -o "$t/caddy.tgz"; then
    c_y "❌ 下载失败"; rm -rf "$t"; return 1
  fi
  pdg_verify_sha256 "$t/caddy.tgz" "$want" "caddy $CADDY_VER ($arch)" || { rm -rf "$t"; return 1; }
  tar -xzf "$t/caddy.tgz" -C "$t" caddy 2>/dev/null || { c_y "❌ 解包失败"; rm -rf "$t"; return 1; }
  install -m755 "$t/caddy" "$new" || { c_y "❌ 写不进 $(dirname "$LAN_CADDY_BIN")"; rm -rf "$t" "$new"; return 1; }
  rm -rf "$t"
  [[ "$(_lan_caddy_ver "$new")" == "$CADDY_VER" ]] \
    || { c_y "❌ 新的 Caddy 无法运行, 或版本不是 $CADDY_VER"; rm -f "$new"; return 1; }
  if [[ -s "$LAN_CADDYFILE" ]] && ! "$new" validate --config "$LAN_CADDYFILE" --adapter caddyfile >/dev/null 2>&1; then
    c_y "❌ 新的 Caddy 不接受现有的反代配置, 没有更换"; rm -f "$new"; return 1
  fi
  if [[ -n "$cur" ]] && ! cp -a "$LAN_CADDY_BIN" "$old"; then
    c_y "❌ 备份旧的 Caddy 失败, 没有更换"; rm -f "$new" "$old"; return 1
  fi
  mv -f "$new" "$LAN_CADDY_BIN" || { c_y "❌ 换不上新的 Caddy"; rm -f "$new" "$old"; return 1; }
  if systemctl is-active --quiet pdg-lan 2>/dev/null && ! { _lan_apply_proxy && _lan_proxy_up; }; then
    [[ -e "$old" ]] || { c_y "❌ 反代换上 $CADDY_VER 后无法启动"; return 1; }
    mv -f "$old" "$LAN_CADDY_BIN"
    # 这里不走 _lan_apply_proxy: 它只管"正在运行"的反代, 而此刻多半已经停在 failed。
    systemctl stop pdg-lan >/dev/null 2>&1; systemctl reset-failed pdg-lan >/dev/null 2>&1
    systemctl start pdg-lan >/dev/null 2>&1
    if _lan_proxy_up; then c_y "❌ 反代换上 $CADDY_VER 后无法启动, 已换回 $cur"
    else c_y "❌ 反代换上 $CADDY_VER 后无法启动, 换回 $cur 也没有启动, 请查看 journalctl -u pdg-lan"; fi
    return 1
  fi
  rm -f "$old"
  c_g "  Caddy $CADDY_VER 已安装"
}

# 反代真的在应答(握手拿得到证书), 最多等 10 秒。只看 is-active 不够: pdg-lan 是 simple 型 unit,
# restart 一返回就算 active, 起不来的那种要过一会儿才退出。
_lan_proxy_up(){
  local n
  for n in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    systemctl is-active --quiet pdg-lan 2>/dev/null && [[ -n "$(_lan_served_fp)" ]] && return 0
  done
  return 1
}

# acme.sh: 按 commit sha 钉, 逐字核对之后才放进工作目录 —— tag 可以被移动, commit sha 不能。
#
# **只换代码, 不动 data/**: 账户密钥与签过的证书都在 $ACME_HOME/data。以前换版是整个目录删掉重新
# clone, 那样下载一失败, 证书库也没了, 之后再也续不了。现在取不到或对不上, 旧的原样留着能用。
_lan_install_acme(){
  # shellcheck source=lib/versions.sh
  source "$REPO_DIR/lib/versions.sh" 2>/dev/null || return 1
  if [[ -x "$ACME_HOME/acme.sh" ]] && \
     [[ "$(git -C "$ACME_HOME" rev-parse HEAD 2>/dev/null)" == "$ACME_SH_COMMIT" ]]; then
    echo "  acme.sh 已是钉死 commit"; return 0
  fi
  c_g "获取 acme.sh $ACME_SH_VER…"
  [[ -d "$ACME_HOME/.git" ]] || git init -q "$ACME_HOME" 2>/dev/null || { c_y "❌ 建不出 $ACME_HOME"; return 1; }
  git -C "$ACME_HOME" fetch -q --depth 1 https://github.com/acmesh-official/acme.sh "refs/tags/$ACME_SH_VER" 2>/dev/null \
    || { c_y "❌ 下载 acme.sh $ACME_SH_VER 失败"; return 1; }
  local got; got="$(git -C "$ACME_HOME" rev-parse 'FETCH_HEAD^{commit}' 2>/dev/null)"
  if [[ "$got" != "$ACME_SH_COMMIT" ]]; then
    # 不是"警告后继续": 对不上就说明拿到的不是我们审过的那份代码, 而这份代码接下来
    # 要拿着你的 DNS API token 去改真实 DNS 记录。
    c_y "❌ acme.sh commit 对不上, 拒绝使用: 期望 $ACME_SH_COMMIT, 实际 ${got:-<读不出>}"
    return 1
  fi
  git -C "$ACME_HOME" checkout -q -f --detach "$ACME_SH_COMMIT" 2>/dev/null \
    || { c_y "❌ acme.sh $ACME_SH_VER 放不进 $ACME_HOME"; return 1; }
  chmod 755 "$ACME_HOME/acme.sh"
  c_g "  acme.sh 已就位(commit 逐字核对通过)"
}

# 让已经装着的 Caddy 与 acme.sh 跟上这一版指定的版本。每天那次证书检查先做这一步。
#
# 为什么不放进升级: 升级之后紧跟着 doctor 校验门, 那时重启反代可能正好被判成故障、整次回滚; 一次
# 下载失败也不该挡住升级。放在这里, 换不成时旧的照用, 第二天再试, 续期照常进行。
# 同一个原因只通知一次(记在 $LAN_ETC/follow-note, 换成了就删)。$1 = 1 时发通知。
_lan_follow(){
  local notify="$1" part bin from to out rc why msg="" bad="" note="$LAN_ETC/follow-note"
  for part in caddy acme; do
    if [[ "$part" == caddy ]]; then
      [[ -x "$LAN_CADDY_BIN" ]] || continue
      from="$(_lan_caddy_ver "$LAN_CADDY_BIN")"; rc=0; out="$(_lan_install_caddy 2>&1)" || rc=$?
      to="$(_lan_caddy_ver "$LAN_CADDY_BIN")"
    else
      [[ -x "$ACME_HOME/acme.sh" ]] || continue
      from="$(_lan_acme_ver)"; rc=0; out="$(_lan_install_acme 2>&1)" || rc=$?
      to="$(_lan_acme_ver)"
    fi
    [[ "$part" == caddy ]] && bin=Caddy || bin=acme.sh
    (( rc )) || [[ "$from" != "$to" ]] || continue
    printf '%s\n' "$out"
    if (( rc )); then
      # 颜色控制符去掉, 取最后一行: 那一行就是原因
      why="$(printf '%s\n' "$out" | sed 's/\x1b\[[0-9;]*m//g; s/^[[:space:]]*❌ *//' | awk 'NF{l=$0} END{print l}')"
      bad+="${bad:+$'\n'}❌ 内网面板的 $bin 未能更新(仍为 ${to:-未知版本}): ${why:-原因未知}。次日自动重试。"
      _pdg_event lan.follow part="$part" result=fail from="$from" to="$to" why="$why"
    else
      msg+="${msg:+$'\n'}✅ 内网面板的 $bin 已更新: ${from:-未知版本} → $to。"
      _pdg_event lan.follow part="$part" result=ok from="$from" to="$to"
    fi
  done
  if [[ -z "$bad" ]]; then rm -f "$note"
  elif [[ "$bad" == "$(cat "$note" 2>/dev/null)" ]]; then bad=""
  else printf '%s\n' "$bad" > "$note" 2>/dev/null; fi
  msg+="${msg:+${bad:+$'\n'}}$bad"
  [[ -n "$msg" ]] && (( notify )) && _kf notify "<b>$(_kernel_host)</b> $(_platform_html "$msg")" >/dev/null 2>&1
  return 0
}
_lan_acme_ver(){ sed -n 's/^VER=//p' "$ACME_HOME/acme.sh" 2>/dev/null | head -1; }

_lan_hosts(){
  python3 -c 'import json,sys
try: d=json.load(open(sys.argv[1]))
except Exception: sys.exit(0)
for p in d.get("panels",[]):
    if isinstance(p,dict) and p.get("host"): print(p["host"])' "$LAN_TABLE_PATH" 2>/dev/null
}

# 证书: DNS-01 签发。凭据放 600 文件, 由 acme.sh 从环境读 —— 不进命令行(ps 看得见),
# 不进日志。
_lan_cert(){
  local dnsapi="${1:-}" alias_zone="${2:-}"
  [[ -n "$dnsapi" ]] || { echo "用法: pdg lan cert <acme.sh 的 DNS 插件名, 如 dns_cf> [委派zone]"; 
    echo "  凭据写进 $LAN_DNS_ENV (600), 一行一个 KEY=值 —— 具体要哪些看 acme.sh 的 dnsapi 文档。"
    echo "  例(Cloudflare): CF_Token=...   然后 pdg lan cert dns_cf"
    echo
    echo "  [委派zone] 用来把 DNS token 的爆炸半径收窄, **强烈建议给**:"
    echo "    先在主域下给每个面板加一条 CNAME:"
    echo "      _acme-challenge.<面板域名>  CNAME  <面板域名>.<委派zone>"
    echo "    然后 token 只需要能改**委派 zone**, 不再需要能改主域 —— 于是一台被拿下的"
    echo "    网关**签不了你自己的 DoT 域名** —— 风险从权限升级降回只是多一个凭据。"
    echo "    例: pdg lan cert dns_cf acme-deleg.example.net"; return 1; }
  [[ -s "$LAN_DNS_ENV" ]] || { c_y "❌ 缺 $LAN_DNS_ENV —— DNS 服务商的凭据要先放好(600)。"; return 1; }
  local mode owner
  mode="$(stat -c %a "$LAN_DNS_ENV" 2>/dev/null)"; owner="$(stat -c %U "$LAN_DNS_ENV" 2>/dev/null)"
  [[ "$mode" == 600 ]] || { c_y "❌ $LAN_DNS_ENV 权限是 $mode, 应为 600 —— 里面是能改你 DNS 的凭据。"; return 1; }
  # 属主也要查: 目录对 pdg-lan 组可穿越, 文件若属主是 pdg-lan, 600 反而变成"只有反代能读"。
  [[ "$owner" == root ]] || { c_y "❌ $LAN_DNS_ENV 属主是 $owner, 应为 root。"; return 1; }
  _lan_install_acme || return 1
  local -a doms=(); local h
  while read -r h; do [[ -n "$h" ]] && doms+=(-d "$h"); done < <(_lan_hosts)
  [[ ${#doms[@]} -gt 0 ]] || { c_y "❌ 面板表里一个域名都没有, 没什么可签的。"; return 1; }
  local _issue_rc=0
  install -d -m750 -o root -g "$LAN_USER" "$LAN_ETC" 2>/dev/null || install -d -m750 "$LAN_ETC"
  install -d -m750 -o root -g "$LAN_USER" "$LAN_CERT_DIR" 2>/dev/null || install -d -m750 "$LAN_CERT_DIR"
  local primary store; primary="$(_lan_hosts | head -1)"
  [[ -n "$primary" ]] || { c_y "❌ 取不到主域名"; return 1; }
  # 一次 --issue 多个 -d 产出的是**一张** SAN 证书, 存在第一个域名的目录下。
  store="$ACME_HOME/data/${primary}_ecc"
  # 库里那张没盖住现在的面板 → 强制签。不强制有两处会卡死: ① 上次签失败过一回, acme.sh 已经记下新的域名
  # 列表, 之后每次都当成"域名没变"跳过; ② 旧密钥是 ec-256 时它不肯自己换掉, 报"密钥已存在"就停。
  local -a force=()
  [[ -s "$store/fullchain.cer" && -n "$(_lan_cert_missing "$store/fullchain.cer")" ]] && force=(--force)
  c_g "签发证书(DNS-01, 插件 $dnsapi)…"
  # set -a 让 EnvironmentFile 里的键成为环境变量; 用子 shell 圈住, 不污染当前进程。
  (
    set -a; # shellcheck disable=SC1090
    source "$LAN_DNS_ENV"; set +a
    # --challenge-alias: 把 _acme-challenge 的写入指到**委派 zone**。这不是便利选项 ——
    # 没有它, token 必须能改主域, 而主域里通常还有本项目自己的 DoT 域名(见 lanpanel.zone_risk)。
    local -a alias_arg=()
    [[ -n "$alias_zone" ]] && alias_arg=(--challenge-alias "$alias_zone")
    # ec-384: acme.sh 3.1.8 起不再接受新签 ec-256(Let's Encrypt 的建议), 旧证书续期时它自己换成 ec-384。
    "$ACME_HOME/acme.sh" --home "$ACME_HOME/data" --issue --dns "$dnsapi" \
      "${doms[@]}" "${alias_arg[@]+"${alias_arg[@]}"}" --server letsencrypt --keylength ec-384 \
      "${force[@]+"${force[@]}"}"
  ) || _issue_rc=$?
  # **非 0 不等于失败。**acme.sh 在"证书还有效、这次不用续"时也返回非 0(实测 1)。退出码与英文提示都会随
  # 上游变, 所以判据是**库里有没有一张能用的证书**: 没过期、盖住了每一个面板、与库里的密钥配得上。
  # 三条缺一不可: 只看没过期的话, 加了面板却没签成时, 会拿旧证书当成功, 新面板一直打不开;
  # 强制签会先换密钥, 签到一半失败时库里是新密钥配旧证书, 装上去反代就起不来。
  if ! _lan_store_ok "$store"; then
    c_y "❌ 签发失败, 正在使用的证书没有改动 —— 看上面 acme.sh 给的原因"
    c_y "   (多半是凭据权限不足、域名不在该 zone, 或委派 zone 写错)。修好后重跑一次即可。"
    return 1
  fi
  [[ "$_issue_rc" == 0 ]] || echo "  (acme.sh 说这次不用续期 —— 库里那张还有效, 继续装到位)"
  # 装**一次**, 用主域名: 按域名逐个 --install-cert 会对除第一个之外的全部失败(它们没有各自的证书
  # 目录) —— 真机上踩过, 7 个面板只装上 1 个, 而命令还报"证书已就位"。
  # 重启反代只在它启用着的时候做: 第一次签发排在 enable 之前, 那时还没有这个服务, 一律重启就必然失败,
  # 整条命令跟着报"装不到"; 停用着的则会被这一句重新拉起来 —— 续期时跑的也是这里记下的这一句。
  if ! "$ACME_HOME/acme.sh" --home "$ACME_HOME/data" --install-cert -d "$primary" --ecc \
        --fullchain-file "$LAN_CERT_DIR/panel.crt" --key-file "$LAN_CERT_DIR/panel.key" \
        --reloadcmd "! systemctl is-enabled --quiet pdg-lan 2>/dev/null || systemctl restart pdg-lan"; then
    c_y "❌ 证书装不到 $LAN_CERT_DIR/panel.* —— 上面是 acme.sh 给的原因。"
    return 1
  fi
  # 私钥给**组**读而不是 600: 反代不是 root, 它必须读得到。目录 750 root:pdg-lan 已经
  # 把范围限在这个用户上了, 再把文件锁成 600 只会让服务起不来。
  #
  # **失败不能吞**。原来这两句带 `|| true`: pdg-lan 用户是 enable 阶段才建的, 而按文档
  # 顺序 cert 跑在 enable 之前 —— 于是 chown 静默失败, 证书留成 root:root 640, 反代读不到
  # 私钥。症状是服务起不来而这里报"证书已就位", 两边都不指向真正的原因。
  # 所以这里自己把用户建出来(幂等), 并且 chown 失败就当场报。
  id "$LAN_USER" >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -d "$LAN_STATE_DIR" "$LAN_USER"
  if ! chown root:"$LAN_USER" "$LAN_CERT_DIR"/panel.crt "$LAN_CERT_DIR"/panel.key; then
    c_y "❌ 证书属主改不了 —— 反代(以 $LAN_USER 身份跑)将读不到私钥, 服务起不来。"
    return 1
  fi
  chmod 640 "$LAN_CERT_DIR"/panel.crt "$LAN_CERT_DIR"/panel.key || return 1
  c_g "✅ 证书已就位: $LAN_CERT_DIR"
  # 续期调度跟着签发走: 签过一次, 就该有东西在到期前去续。以前这里什么都不装(见 lib/units.sh
  # 里 pdg_unit_lan_cert_service 上方的说明), 于是每张面板证书都是 90 天后一起过期。
  if _lan_cert_timer_install; then
    echo "   续期: pdg-lan-cert.timer 每天看一次, 到 acme.sh 记的续期时刻自动续, 续完让反代用上新证书。"
  else
    c_y "⚠️ 证书装好了, 但续期定时器没装上 —— 到期前不会自动续。修好上面的原因后重跑一次 pdg lan cert。"
    return 1
  fi
}

# 证书库里这一份($1 = acme.sh 的证书目录)能不能装: 没过期、盖住每个面板、证书与密钥是一对。
_lan_store_ok(){
  local crt="$1/fullchain.cer" key a b
  key="$1/$(basename "$1" _ecc).key"
  openssl x509 -in "$crt" -checkend 0 -noout >/dev/null 2>&1 || return 1
  [[ -z "$(_lan_cert_missing "$crt")" ]] || return 1
  a="$(openssl x509 -in "$crt" -noout -pubkey 2>/dev/null)"; b="$(openssl pkey -in "$key" -pubout 2>/dev/null)"
  [[ -n "$a" && "$a" == "$b" ]]
}

# 证书文件里第一张(叶子)证书的 SHA-256 指纹。读不出来打印空串。
_lan_cert_fp(){ openssl x509 -in "$1" -noout -fingerprint -sha256 2>/dev/null | sed 's/^[^=]*=//'; }

# 反代**此刻给出的**证书的指纹(向 $LAN_LISTEN 握手, SNI 取面板表第一个域名)。拿不到打印空串。
# 只看叶子证书是哪一张, 不做链校验 —— 要回答的是"进程用的是不是盘上那张", 不是"这张可不可信"。
_lan_served_fp(){
  local h; h="$(_lan_hosts | head -1)"
  [[ -n "$h" ]] || return 0
  timeout 10 openssl s_client -connect "$LAN_LISTEN" -servername "$h" < /dev/null 2>/dev/null \
    | openssl x509 -noout -fingerprint -sha256 2>/dev/null | sed 's/^[^=]*=//'
}

# 装 / 刷新面板证书的续期定时器(幂等: 内容没变就一个字节都不写, 只在状态不对时纠正)。
# 判据是**排不排得出下一次触发**, 与 migrate_health_timer 同一条理由: `enable --now` 对一个已经
# active 的 timer 什么都不做, 换了文件不重新 arm 的话, 盘上是新调度、跑着的还是旧的。
_lan_cert_timer_install(){
  local T changed=0
  T="$(basename "$LAN_CERT_TIMER")"
  # shellcheck source=lib/units.sh
  source "$REPO_DIR/lib/units.sh" 2>/dev/null \
    || { c_y "  读不到 lib/units.sh, 续期定时器没装"; return 1; }
  if ! cmp -s <(pdg_unit_lan_cert_service 2>/dev/null) "$LAN_CERT_SVC"; then
    pdg_write_unit pdg_unit_lan_cert_service "$LAN_CERT_SVC" \
      || { c_y "  写不了 $LAN_CERT_SVC, 续期定时器没装"; return 1; }
    changed=1
  fi
  if ! cmp -s <(pdg_unit_lan_cert_timer 2>/dev/null) "$LAN_CERT_TIMER"; then
    pdg_write_unit pdg_unit_lan_cert_timer "$LAN_CERT_TIMER" \
      || { c_y "  写不了 $LAN_CERT_TIMER, 续期定时器没装"; return 1; }
    changed=1
  fi
  if (( changed )); then
    systemctl daemon-reload >/dev/null 2>&1 || { c_y "  daemon-reload 失败, 续期定时器没生效"; return 1; }
  fi
  if [[ "$(systemctl is-enabled "$T" 2>/dev/null)" != enabled ]]; then
    systemctl enable "$T" >/dev/null 2>&1 || { c_y "  启用 $T 失败"; return 1; }
  fi
  if (( changed )) || [[ "$(systemctl is-active "$T" 2>/dev/null)" != active ]] || ! _pdg_timer_next_ok "$T"; then
    systemctl restart "$T" >/dev/null 2>&1 || { c_y "  启动 $T 失败"; return 1; }
  fi
  _pdg_timer_next_ok "$T" || { c_y "  $T 启动了, 但排不出下一次触发"; return 1; }
  return 0
}

# 拆掉续期定时器(purge 用)。本来就没有就什么都不做。
_lan_cert_timer_remove(){
  [[ -e "$LAN_CERT_TIMER" || -e "$LAN_CERT_SVC" ]] || return 0
  systemctl disable --now "$(basename "$LAN_CERT_TIMER")" >/dev/null 2>&1 || true
  rm -f "$LAN_CERT_TIMER" "$LAN_CERT_SVC"
  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl reset-failed "$(basename "$LAN_CERT_SVC")" >/dev/null 2>&1 || true
}

# pdg lan renew [--notify]: 到点续签面板证书, 并让反代真的用上盘上那张。
#
# pdg-lan-cert.timer 每天调一次(带 --notify: 有事才发 Telegram, 没到续期时刻不发)。手工跑也
# 安全 —— 续不续由 acme.sh 自己判, 没到它记的续期时刻就什么都不做。
#
# 收敛的判据是**反代此刻给出的证书 = 盘上那张**, 不是 acme.sh 打印的 "Reload successful"。
# acme.sh 续期时跑的是签发那天记进它记录里的 reloadcmd, 而旧版记的是 reload 加 `|| true`:
# admin off 下必败, 又被吞掉(见 tests/test-lan-proxy-reload-chokepoint.sh 开头)。那条记录只有
# 重跑一次 `pdg lan cert` 才会改写。这里不去改 acme.sh 的内部记录, 而是续完当场握手比一比,
# 不一样就走 _lan_apply_proxy(反代重启的唯一入口)。反代内存里留着旧证书的现场, 不管是怎么来的,
# 也都在这一步收敛。
_lan_renew(){
  local notify=0 a
  for a in "$@"; do
    case "$a" in
      --supported) return 0;;          # 给 unit 的 ExecCondition 用: 认得这个子命令(见 lib/units.sh)
      --notify) notify=1;;
      *) echo "未知参数: $a"; return 2;;
    esac
  done
  need_root lan
  local crt="$LAN_CERT_DIR/panel.crt" via=cli
  (( notify )) && via=notify               # 带 --notify 的是 pdg-lan-cert.timer 那一次
  _lan_follow "$notify"
  if [[ ! -x "$ACME_HOME/acme.sh" ]]; then
    echo "本机的面板证书不是本项目签的(没有 $ACME_HOME), 不归这里续。"
    _pdg_event lan.cert.renew result=skip via="$via" why="不是本项目签的"; return 0
  fi
  if [[ ! -s "$crt" ]]; then
    echo "还没有 $crt —— 先 sudo pdg lan cert <dns插件名> 签发。"
    _pdg_event lan.cert.renew result=skip via="$via" why="还没有证书"; return 0
  fi
  local fp0 fp1 rc=0 renewed=0 conv=same n exp msg="" ret=0 served="" noans=0
  fp0="$(_lan_cert_fp "$crt")"
  # 凭据: dns.env 是 600 root 才读(与 _lan_cert 同一条要求), 否则交给 acme.sh 签发时存下的那份。
  # 读它是为了换过 token 的机器: acme.sh 的 DNS 插件先认环境变量, 再认它自己存的旧值。
  # 子 shell 圈住, 不污染当前进程。
  (
    if [[ -s "$LAN_DNS_ENV" && "$(stat -c '%a %U' "$LAN_DNS_ENV" 2>/dev/null)" == "600 root" ]]; then
      set -a; # shellcheck disable=SC1090
      source "$LAN_DNS_ENV"; set +a
    fi
    "$ACME_HOME/acme.sh" --home "$ACME_HOME/data" --cron
  ) || rc=$?
  fp1="$(_lan_cert_fp "$crt")"
  [[ -n "$fp1" && "$fp1" != "$fp0" ]] && renewed=1

  if [[ -z "$fp1" ]]; then
    conv=unreadable
  elif ! systemctl is-active --quiet pdg-lan 2>/dev/null; then
    conv=inactive                      # 反代没在跑: 没有"内存里那张", 下次启动读的就是盘上的
  else
    # 握手**没拿到证书**和**拿到的是另一张**不是一回事。pdg-lan 是 simple 型 unit: restart 一返回
    # 就算 active, Caddy 这时可能还没在听 443 —— acme.sh 续完刚按 reloadcmd 重启过它, 或者开机时
    # Persistent 补跑的这一次比反代先到。不等一等就会把"还没起来"当成"还拿着旧证书", 再重启一次,
    # 通知里还说它用的是旧证书(doctor 对这种情况也只报"本项无结论", 不判旧证书)。
    # 所以拿不到时先等它几秒; 一直拿不到(活着却不应答)才重启, 并照实说是"没有回应"。
    served="$(_lan_served_fp)"; n=0
    while [[ -z "$served" ]] && (( n < 10 )); do
      sleep 1; n=$((n + 1)); served="$(_lan_served_fp)"
    done
    [[ -z "$served" ]] && noans=1
  fi
  if [[ "$conv" == same && "$served" != "$fp1" ]]; then
    if _lan_apply_proxy; then
      conv=stale
      # 重启返回了不等于已经在听: 给它几秒, 以握手到的那张为准。
      n=0
      while (( n < 10 )); do
        sleep 1; n=$((n + 1))
        [[ "$(_lan_served_fp)" == "$fp1" ]] && { conv=restarted; break; }
      done
    else
      conv=restartfail
    fi
  fi
  exp="$(openssl x509 -in "$crt" -noout -enddate 2>/dev/null | cut -d= -f2)"

  if [[ "$rc" != 0 ]]; then
    msg="❌ 面板证书续期失败(acme.sh 返回 $rc)。现在这张 ${exp:-?} 到期 —— 原因看 journalctl -u pdg-lan-cert。"; ret=1
  elif (( renewed )); then
    msg="✅ 面板证书已续期, 新证书 ${exp:-?} 到期。"
  elif ! openssl x509 -in "$crt" -checkend $((14 * 86400)) -noout >/dev/null 2>&1; then
    # acme.sh 说没事、也没换证书, 可已经进了 14 天: 它记的续期时刻不对, 或者根本续不了。
    msg="⚠️ 面板证书 ${exp:-?} 到期(14 天内), 而 acme.sh 这次没有续 —— 手工重签: sudo pdg lan cert <dns插件名>。"; ret=1
  fi
  case "$conv" in
    restarted)   if (( noans )); then
                   msg="${msg:+$msg }反代在跑, 但握手等了 10 秒都没有回应, 已重启, 现在给出的就是盘上那张。"
                 else
                   msg="${msg:+$msg }反代原来还在用旧证书, 已重启, 现在给出的就是盘上那张。"
                 fi;;
    stale)       msg="${msg:+$msg }❌ 反代重启后给出的证书仍不是盘上那张 —— 面板可能还在用旧证书。"; ret=1;;
    restartfail) msg="${msg:+$msg }❌ 反代重启失败 —— 面板还在用旧证书。"; ret=1;;
    unreadable)  msg="${msg:+$msg }❌ 盘上的证书读不出来($crt)。"; ret=1;;
  esac
  # 机读事件: ok = 续上了且反代给的就是新证书; converged = 没续(不到时候), 但把还拿着旧证书的反代收敛了;
  # noop = 什么都不用做; fail = 上面任何一条 ret=1。not_after 是盘上那张的到期日(UTC)。
  local res=noop na
  if (( ret )); then res=fail; elif (( renewed )); then res=ok; elif [[ -n "$msg" ]]; then res=converged; fi
  na=""; [[ -n "$exp" ]] && { na="$(date -u -d "$exp" +%F 2>/dev/null)" || na=""; }   # 空串给 date -d 会得到"今天"
  _pdg_event lan.cert.renew result="$res" via="$via" renewed="$renewed" conv="$conv" acme_rc="$rc" not_after="$na"
  if [[ -z "$msg" ]]; then
    echo "面板证书还不到续期时间(${exp:-?} 到期)。$([[ "$conv" == inactive ]] && echo "反代没在跑, 没有比对。" || echo "反代给出的就是盘上这张。")"
    return 0
  fi
  echo "$msg"
  # 通知走 Telegram 的 HTML 模式: 正文要转义(同平台切换的通知, 用同一个 _platform_html)。
  # 不转义的话「<dns插件名>」这种字样会被当成不认识的标签, Telegram 整条拒收 —— 最该提醒的
  # "进 14 天还没续"那一条恰恰带着它。终端 / journal 里的那一行(上面的 echo)照旧是原文。
  (( notify )) && _kf notify "<b>$(_kernel_host)</b> $(_platform_html "$msg")" >/dev/null 2>&1
  return "$ret"
}

# 由面板表**派生**反代配置与出站白名单。两份都从同一张表来 —— 这是门三成立的前提:
# 白名单与反代实际会连的地址不可能不一致。
# 旧布局迁移: v1.10.7/v1.10.8 把证书按面板名装(<name>.crt), 新版共用一张 panel.crt。
#
# 能自动搬是因为那个 bug 的性质: acme.sh 一次签发多个域名产出的**本来就是一张 SAN 证书**,
# 只是被装到了第一个域名的名字下 —— 它的 SAN 已经覆盖全部面板。所以找一张 SAN 覆盖得全的
# 搬过来即可, 不用重签(重签要 DNS 凭据, 而升级路径上不该要那个)。
# 找不到覆盖得全的就什么都不做 —— 那种情况只能重签, doctor 会说。
_lan_migrate_certs(){
  [[ -d "$LAN_CERT_DIR" ]] || return 0
  [[ -s "$LAN_CERT_DIR/panel.crt" ]] && return 0
  local want c sans ok_all
  want="$(_lan_hosts)"
  [[ -n "$want" ]] || return 0
  for c in "$LAN_CERT_DIR"/*.crt; do
    [[ -e "$c" ]] || continue
    [[ -s "${c%.crt}.key" ]] || continue
    sans="$(openssl x509 -in "$c" -noout -ext subjectAltName 2>/dev/null \
            | tr ',' '\n' | sed 's/.*DNS://;s/ //g')"
    ok_all=1
    while read -r h; do
      [[ -n "$h" ]] || continue
      grep -qxF "$h" <<<"$sans" || { ok_all=0; break; }
    done <<<"$want"
    if [[ "$ok_all" == 1 ]]; then
      cp -a "$c" "$LAN_CERT_DIR/panel.crt" && cp -a "${c%.crt}.key" "$LAN_CERT_DIR/panel.key" || return 0
      chown root:"$LAN_USER" "$LAN_CERT_DIR/panel.crt" "$LAN_CERT_DIR/panel.key" 2>/dev/null || true
      chmod 640 "$LAN_CERT_DIR/panel.crt" "$LAN_CERT_DIR/panel.key" 2>/dev/null || true
      c_g "  旧布局的证书已搬到共用位置($(basename "$c") → panel.crt, SAN 覆盖全部面板)。"
      return 0
    fi
  done
  return 0
}

# 把面板表渲染成三个派生产物, **一笔局部事务**: 一起生成、一起校验、一起落盘,
# 任一步不成立就整笔退回本次调用的前像。
#
# 为什么必须是一笔: 三个产物是同一个模型的三个投影。落一半 = 反代、防火墙、systemd
# 各自看着不同版本的面板表, 而这种状态没有任何一条自检会报。旧实现有三个各自独立的
# 写点, 而且:
#   · `pdg_unit_lan_caddy … > "$LAN_UNIT"` —— 重定向**先截断正式文件**再执行, 生成失败
#     就留下一个空 unit, 失败本身又被 `&&` 短路吞掉;
#   · 函数最后一条是 `systemctl daemon-reload … || true` —— **恒为真**, 于是上面任何
#     一步失败, 整个函数照样返回 0。调用方据此打印"已生成并生效"。
#   · `install -m640 -o root -g "$LAN_USER" … || install -m644 …` —— 属组装不上就静默
#     降级成 644 root:root, 而那份配置里是面板拓扑。
#
# 边界: 只碰这三个产物。凭据(dns.env / 证书 / acme 账户密钥)一个字节都不读不写 ——
# 它们不是版本产物, 不随模型变化, 也不该出现在任何候选目录里。
_lan_render(){
  _lan_migrate_certs
  local mod stg pre legacy cbin f base rc=0
  mod="$(_pdg_module lanpanel.py)" || { c_y "❌ 找不到 lanpanel.py"; return 1; }
  stg="$(_pdg_mktemp_dir)" || { c_y "❌ 候选目录创建失败(未改动任何文件)"; return 1; }
  chmod 700 "$stg" 2>/dev/null || true      # 候选里是面板拓扑, 不给旁人看
  pre="$stg/pre"
  if ! mkdir -p "$pre"; then
    c_y "❌ 前像目录创建失败(未改动任何文件)"; rm -rf "$stg"; return 1
  fi

  # ── ① 三个候选一起生成 ────────────────────────────────────────────────────
  if ! python3 "$mod" render "$LAN_TABLE_PATH" --certs "$LAN_CERT_DIR" > "$stg/caddy.conf" 2>"$stg/err"; then
    c_y "❌ 生成反代配置失败:"; sed 's/^/    /' "$stg/err" 2>/dev/null | head -10
    rm -rf "$stg"; return 1
  fi
  if ! python3 "$mod" nft "$LAN_TABLE_PATH" --uid "$LAN_USER" > "$stg/lan.nft" 2>"$stg/err"; then
    c_y "❌ 生成出站白名单失败:"; sed 's/^/    /' "$stg/err" 2>/dev/null | head -10
    rm -rf "$stg"; return 1
  fi
  legacy="$(python3 -c 'import importlib.util,sys
spec=importlib.util.spec_from_file_location("lp",sys.argv[1]); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
import json; print("1" if m.legacy_tls_panels(json.load(open(sys.argv[2]))) else "")' "$mod" "$LAN_TABLE_PATH" 2>/dev/null)"
  # shellcheck source=lib/units.sh
  if ! source "$REPO_DIR/lib/units.sh" 2>/dev/null; then
    c_y "❌ 读不到 lib/units.sh(未改动任何文件)"; rm -rf "$stg"; return 1
  fi
  if ! pdg_unit_lan_caddy "$legacy" > "$stg/pdg-lan.service" || [[ ! -s "$stg/pdg-lan.service" ]]; then
    c_y "❌ 生成 pdg-lan.service 失败(未改动任何文件)"; rm -rf "$stg"; return 1
  fi

  # ── ② 落盘前校验 ──────────────────────────────────────────────────────────
  # 反代配置交给**真 Caddy**, 防火墙候选交给 nft -c。两者都只在工具可用时做 ——
  # 拿"工具不在"当判据就是假红(§9.10)。caddy 的取用顺序与 tests/test-lan-location-live.sh
  # 一致: 装好的那份优先, 否则 PATH。生产上 _lan_install_caddy 保证前者存在, 于是这条
  # 只可能让校验**多跑**, 不会让它少跑。
  cbin=""
  if [[ -x /usr/local/bin/caddy ]]; then cbin=/usr/local/bin/caddy
  elif command -v caddy >/dev/null 2>&1; then cbin="$(command -v caddy)"; fi
  if [[ -n "$cbin" ]] && ! "$cbin" validate --config "$stg/caddy.conf" --adapter caddyfile >/dev/null 2>&1; then
    c_y "❌ 生成出来的反代配置 caddy 自己判为不合法, 拒绝落盘(现有配置未动):"
    "$cbin" validate --config "$stg/caddy.conf" --adapter caddyfile 2>&1 | head -6 | sed 's/^/    /'
    rm -rf "$stg"; return 1
  fi
  if command -v nft >/dev/null 2>&1 && ! nft -c -f "$stg/lan.nft" >/dev/null 2>&1; then
    c_y "❌ 生成出来的出站白名单 nft 判为不合法, 拒绝落盘(现有配置未动):"
    nft -c -f "$stg/lan.nft" 2>&1 | head -6 | sed 's/^/    /'
    rm -rf "$stg"; return 1
  fi

  # ── ③ 留前像 ──────────────────────────────────────────────────────────────
  # 记下"本来存不存在": 本来没有的, 退回时要删掉而不是留一份新的。
  for f in "$LAN_CADDYFILE" "$LAN_NFT_CONF" "$LAN_UNIT"; do
    base="$(basename "$f")"
    if [[ -e "$f" ]]; then
      cp -a "$f" "$pre/$base" || { c_y "❌ 备份前像失败(未改动任何文件): $f"; rm -rf "$stg"; return 1; }
    else
      : > "$pre/$base.absent"
    fi
  done

  # ── ④ 落盘 ────────────────────────────────────────────────────────────────
  _lan_install_managed "$stg/caddy.conf"      "$LAN_CADDYFILE" 640 "$LAN_USER" || rc=1
  [[ "$rc" == 0 ]] && { _lan_install_managed "$stg/lan.nft"    "$LAN_NFT_CONF"  644 ""          || rc=1; }
  [[ "$rc" == 0 ]] && { _lan_install_managed "$stg/pdg-lan.service" "$LAN_UNIT" 644 ""          || rc=1; }
  # daemon-reload 属于这一笔: 新 unit 落了盘而 systemd 不知道, 等于没换。
  # 旧实现这里是 `|| true` —— 那是整个函数假成功的最后一环。
  [[ "$rc" == 0 ]] && { systemctl daemon-reload 2>/dev/null || rc=1; }

  if [[ "$rc" != 0 ]]; then
    c_y "❌ 派生产物落盘失败 → 整笔退回本次调用前的状态。"
    _lan_restore_pre "$pre"
    systemctl daemon-reload 2>/dev/null || true
    rm -rf "$stg"; return 1
  fi
  rm -rf "$stg"
  return 0
}

# 落一个受管产物。**没有静默降级的退路**: 属组/权限设不成就是失败。
# 旧实现的 `|| install -m644` 会把一份 640 root:pdg-lan 的配置悄悄变成 644 root:root。
# 属主设成 root 只在真的是 root 时做 —— 不是 root 就没有这个权力, 而生产上这个函数
# 只经 need_root 之后才可能被调到。
_lan_install_managed(){
  local src="$1" dst="$2" mode="$3" grp="${4:-}"
  install -m "$mode" "$src" "$dst" 2>/dev/null || { c_y "  落盘失败: $dst"; return 1; }
  if [[ -n "$grp" ]]; then
    chgrp "$grp" "$dst" 2>/dev/null || { c_y "  属组设不成 $grp(不静默降级): $dst"; return 1; }
    [[ $EUID -eq 0 ]] && { chown root "$dst" 2>/dev/null || { c_y "  属主设不成 root: $dst"; return 1; }; }
  fi
  return 0
}

# 把三个受管产物退回前像。本来不存在的删掉 —— 留一份"回滚前没有过"的新文件
# 同样是半套状态, 只是方向相反。
_lan_restore_pre(){
  local pre="$1" f base
  for f in "$LAN_CADDYFILE" "$LAN_NFT_CONF" "$LAN_UNIT"; do
    base="$(basename "$f")"
    if [[ -e "$pre/$base.absent" ]]; then
      rm -f "$f" 2>/dev/null || true
    elif [[ -e "$pre/$base" ]]; then
      cp -a "$pre/$base" "$f" 2>/dev/null || c_y "  ⚠️ 前像退回失败: $f"
    fi
  done
}

# 现有证书的 SAN 没覆盖到的面板(空 = 都覆盖了)。preflight 与 add/rm 共用这一份判据 ——
# 两处各写一遍迟早会不一致, 而不一致的方向是"一处拦一处不拦"。
_lan_cert_missing(){
  local crt="${1:-$LAN_CERT_DIR/panel.crt}"       # 缺省看装着的那张; 签发时拿它看证书库里那张
  [[ -s "$crt" ]] || { _lan_hosts | tr '\n' ' '; return 0; }
  local sans h out=""
  sans="$(openssl x509 -in "$crt" -noout -ext subjectAltName 2>/dev/null \
          | tr ',' '\n' | sed 's/.*DNS://;s/ //g')"
  while read -r h; do
    [[ -n "$h" ]] || continue
    grep -qxF "$h" <<<"$sans" || out="$out $h"
  done < <(_lan_hosts)
  printf '%s' "$out"
}

# 面板表变了之后把派生物跟上。
#
# 为什么要自动做: 面板表是**单一真源**, 反代配置/出站白名单/DNS 劫持集/mihomo 分流都由它
# 派生 —— 改了源却不重新派生, 等于让四份派生物停在旧状态, 而 `pdg lan add` 报的是成功。
# 这正是本项目反复要避免的那类问题: 一个操作说完成了, 而它其实没完成。
#
# 证书**不自动重签**: 那要 DNS 凭据、会打网络、有速率限制。但必须当场说 —— 不说的话新面板
# 在手机上是证书错误, 而用户手里拿着一句"✅ 已加入面板表"。
# 让反代真正用上刚生成的东西 —— **反代重载的唯一入口**。
#
# **必须 restart, 不能 reload。**两个原因叠在一起, 缺一都以为 reload 能用:
#   · 出站白名单(门三)是靠 unit 的 ExecStartPre 加载进内核的, 而 reload 只跑 ExecReload;
#   · 生成的 caddy.conf 里是 `admin off`(刻意的, 不该为了重载去开 2019 端口), 而
#     ExecReload 是 `caddy reload --config …` —— 那条命令走 admin API, 于是**必败**:
#         Post "http://localhost:2019/load": connect: connection refused
#
# 不重启的后果是"磁盘对了、进程没跟上", 而且没有任何提示。真机上撞过两次:
#   · 加面板后文件 5 条、内核 4 条 —— 那个面板 502;
#     删面板那个方向更危险: 内核里多一条, **反代仍能连到已经移除的设备**, 门三形同虚设;
#   · `pdg lan render` 重新生成了配置却不重启, pdg-lan 停在 9 小时前, 新规则没进内存。
#
# 没在跑就什么都不做 —— 那是"还没 enable", 不是故障。
# LAN 的三个派生产物的联合指纹。**三个都要算** —— 少算一个, 那个产物变了就不会重启, 而
# "配置变了进程没跟上"正是本项目反复出事的形态。文件缺失也要体现在指纹里(用一个占位标记),
# 否则"产物被删"会被当成"没变"而跳过重启, 可那时反代恰恰该被拉起来。
_lan_artifacts_digest(){
  local f h out=""
  for f in "$LAN_CADDYFILE" "$LAN_NFT_CONF" "$LAN_UNIT"; do
    if [[ -f "$f" ]]; then
      h="$(sha256sum "$f" 2>/dev/null | cut -d" " -f1)"
      # **算不出来就整个作废**(打印空串)。文件在但读不到时 sha256sum 只吐一个空串, 那会让
      # 两份**内容不同**的产物得到同一个指纹 —— 于是"没变"成立、重启被跳过, 而磁盘上其实
      # 已经换了一份。指纹的用途只有一个: 判断"能不能安全地不重启"; 算不出来时唯一安全的
      # 答案是"不知道", 而"不知道"必须落到重启那一边。
      [[ -n "$h" ]] || { printf ''; return 1; }
      out+="$h"$'\n'
    else
      out+="ABSENT:$f"$'\n'      # 缺文件与空文件是两回事, 不能都算成"没内容"
    fi
  done
  printf '%s' "$out" | sha256sum | cut -d" " -f1
}

# $1(可选)= 改动**之前**取的产物指纹。给了就先比一比: 一个字节都没变就不重启。
#
# 为什么值得: LAN 的派生产物在产物层已经是逐字节幂等的, 于是每一次 pdg update、每一次面板
# 同步都会为一份没变的配置重启一次反代 —— 重启期间反代是断的, 手机上开着的面板会掉一次,
# 而这类重启没有任何事情能从中获益。本项目在别处早就守着同一条规矩(去广告是"产物真变才
# 重启", 恢复是"动作从这次内容确实变了的目标推出来"), 这里是唯一的例外。
#
# 但跳过重启**不能只是不做事**: 出站白名单是靠 unit 的 ExecStartPre 进内核的, 跳过重启就
# 跳过了那一步。所以那条路上仍要走一遍 _lan_nft_reapply(它自己幂等, 且只在反代确实在跑时
# 动手)—— 否则"少一次重启"换来的是一个反代能连内网任意地址的窗口。
#
# **不传参数时保持原行为(无条件重启)**: 老调用点的语义是"我不知道变没变", 那时默认值只能
# 偏保守 —— 静默地少一次重启, 比多一次重启危险得多。
_lan_apply_proxy(){
  local before="${1:-}"
  # 回滚模式(开关见 _lan_nft_reapply 上方): 入口判断、指纹比较、补回或重启与下面原文逐一相同,
  # 一个动作都不多做; 只把"为什么跳过 / 进了哪条分支 / 重启的结果与推断依据"逐条记下来。
  # 入口要分清"确认不在运行"与"状态没取到" —— 原文的 is-active --quiet 把两者都当成跳过。
  # 重启那条路上白名单由 unit 的 ExecStartPre 加载, 这里**不独立观测**, 只按 systemd 实际生效的
  # unit 配置推断: NeedDaemonReload=no(加载的就是盘上那一份)、ExecStartPre 里有一条不忽略失败的
  # `…/nft -f <白名单文件>`、重启时文件非空、重启返回 0 且随后确认在运行。缺一项就记"未确认"。
  if [[ "${_pdg_rb_fw:-}" == 1 ]]; then
    local _q _v _c _ls=- _svc=unk _x _nd=QUERY-FAILED _esp=unk _fs=unk _seg _post=-
    local _err _rc _prop _seen _valid
    local -a _fields=()
    _pdg_rb_fwrec+=("P:begin n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-}")
    # FD 3 把 stdout 送到外层, 内层只收 stderr; 分隔符在命令退出后追加,
    # 保留末尾换行以拒绝多行读数。不借用会截行/去空白的 _pdg_svc_q。
    _q="$( { _err="$( _rc=0; systemctl is-active pdg-lan 2>&1 1>&3 || _rc=$?; printf '\036%s' "$_rc" )"; printf '\037%s' "$_err"; } 3>&1 )"
    _c="${_q##*$'\036'}"; _q="${_q%$'\036'*}"
    _err="${_q##*$'\037'}"; _v="${_q%$'\037'*}"; _v="${_v%$'\n'}"
    if [[ -n "$_err" || ! "$_c" =~ ^[0-9]+$ ]] || ! _pdg_svc_known is-active "$_v"; then _v=QUERY-FAILED; fi
    if [[ "$_v/$_c" == active/0 ]]; then _svc=run
    elif [[ "$_v/$_c" == inactive/3 || "$_v/$_c" == failed/3 ]]; then _svc=stop
    elif [[ "$_v" == not-found ]] || [[ "$_c" != 0 && ( "$_v" == inactive || "$_v" == failed ) ]]; then
      _q="$( { _err="$( _rc=0; systemctl show -p LoadState --value pdg-lan 2>&1 1>&3 || _rc=$?; printf '\036%s' "$_rc" )"; printf '\037%s' "$_err"; } 3>&1 )"
      _rc="${_q##*$'\036'}"; _q="${_q%$'\036'*}"
      _err="${_q##*$'\037'}"; _x="${_q%$'\037'*}"; _x="${_x%$'\n'}"
      if [[ "$_rc" == 0 && -z "$_err" && "$_x" =~ ^[a-z-]+$ ]]; then _ls="$_x"; else _ls=QUERY-FAILED; fi
      [[ "$_ls" == not-found ]] && _svc=stop
    fi
    if [[ "$_c" != 0 ]]; then
      if [[ "$_svc" == stop ]]; then _x=skipstop; else _x=skipunk; fi
      _pdg_rb_fwrec+=("P:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} svc=$_svc q=$_v/$_c ls=$_ls res=$_x dg=-")
      return 0
    fi
    if [[ -n "$before" && "$before" == "$(_lan_artifacts_digest)" ]]; then
      _pdg_rb_fwrec+=("P:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} svc=$_svc q=$_v/$_c ls=$_ls res=enter dg=same")
      _lan_nft_reapply
      return 0
    fi
    _pdg_rb_fwrec+=("P:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} svc=$_svc q=$_v/$_c ls=$_ls res=enter dg=diff")
    _pdg_rb_fwrec+=("S:begin n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-}")
    for _prop in NeedDaemonReload ExecStartPre; do
      _q="$( { _err="$( _rc=0; systemctl show -p "$_prop" --value pdg-lan 2>&1 1>&3 || _rc=$?; printf '\036%s' "$_rc" )"; printf '\037%s' "$_err"; } 3>&1 )"
      _rc="${_q##*$'\036'}"; _q="${_q%$'\036'*}"
      _err="${_q##*$'\037'}"; _x="${_q%$'\037'*}"; _x="${_x%$'\n'}"
      [[ "$_rc" == 0 && -z "$_err" && -n "$_x" && "$_x" != *$'\n'* ]] || continue
      if [[ "$_prop" == NeedDaemonReload ]]; then
        case "$_x" in yes|no) _nd="$_x";; esac
        continue
      fi
      _esp=bad
      # 只接受一个命令块。实际可执行文件、完整 argv 和失败策略都必须各出现一次且精确相等。
      [[ "$_x" =~ ^\{[^{}]*\}$ ]] || continue
      IFS=';' read -r -a _fields <<< "${_x:1:${#_x}-2}"
      _seen=""; _valid=1
      for _seg in "${_fields[@]}"; do
        _seg="${_seg#"${_seg%%[![:space:]]*}"}"; _seg="${_seg%"${_seg##*[![:space:]]}"}"
        case "$_seg" in
          path=*) [[ "$_seen" != *p* && "$_seg" == path=/usr/sbin/nft ]] || { _valid=0; break; }; _seen+=p;;
          argv\[\]=*) [[ "$_seen" != *a* && "$_seg" == "argv[]=/usr/sbin/nft -f $LAN_NFT_CONF" ]] || { _valid=0; break; }; _seen+=a;;
          ignore_errors=*) [[ "$_seen" != *i* && "$_seg" == ignore_errors=no ]] || { _valid=0; break; }; _seen+=i;;
          *) continue;;
        esac
      done
      # 验证整个列表, 包括关键字段之后的重复项; 不能在凑齐三项时提前放行。
      [[ "$_valid" == 1 && "${#_seen}" == 3 ]] && _esp=ok
    done
    if [[ -s "$LAN_NFT_CONF" ]]; then _fs=nonempty
    elif [[ -e "$LAN_NFT_CONF" ]]; then _fs=empty
    elif [[ ! -L "$LAN_NFT_CONF" && -d "${LAN_NFT_CONF%/*}" && -x "${LAN_NFT_CONF%/*}" ]]; then _fs=absent
    fi
    if systemctl restart pdg-lan >/dev/null 2>&1; then
      _q="$( { _err="$( _rc=0; systemctl is-active pdg-lan 2>&1 1>&3 || _rc=$?; printf '\036%s' "$_rc" )"; printf '\037%s' "$_err"; } 3>&1 )"
      _c="${_q##*$'\036'}"; _q="${_q%$'\036'*}"
      _err="${_q##*$'\037'}"; _v="${_q%$'\037'*}"; _v="${_v%$'\n'}"
      if [[ -n "$_err" || ! "$_c" =~ ^[0-9]+$ ]] || ! _pdg_svc_known is-active "$_v"; then _v=QUERY-FAILED; fi
      _post="$_v/$_c"
      if [[ "$_nd" == no && "$_esp" == ok && "$_fs" == nonempty && "$_post" == active/0 ]]; then _x=restarted; else _x=restartunk; fi
      _pdg_rb_fwrec+=("S:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} nd=$_nd esp=$_esp file=$_fs rs=ok post=$_post res=$_x")
      return 0
    fi
    _pdg_rb_fwrec+=("S:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} nd=$_nd esp=$_esp file=$_fs rs=fail post=- res=restartfail")
    c_y "⚠️ pdg-lan 重启失败 —— 新的反代配置与出站白名单都还没生效。"
    return 1
  fi
  systemctl is-active --quiet pdg-lan 2>/dev/null || return 0
  if [[ -n "$before" && "$before" == "$(_lan_artifacts_digest)" ]]; then
    _lan_nft_reapply
    return 0
  fi
  systemctl restart pdg-lan >/dev/null 2>&1 && return 0
  c_y "⚠️ pdg-lan 重启失败 —— 新的反代配置与出站白名单都还没生效。"
  return 1
}

# 回滚收尾: 让三个派生产物跟上**刚恢复的**模型。
#
# 现场是这样出现的: /etc/privdns-gateway/{lan-panels.json, profile.env} 在全局快照内,
# 回滚把它们带回去了; 而 caddy.conf / nftables-pdg-lan.conf / pdg-lan.service 都在快照
# 之外, 回滚一个字节都不碰。于是模型是旧的、产物是新的 —— 白名单那半有 doctor 逐条对账,
# 反代那半在门四之前根本没人看。
#
# ⚠️ 调用点必须在 **git reset 之后**: _lan_render 会 source "$REPO_DIR/lib/units.sh"
# 并经 _pdg_module 取 lanpanel.py, 而仓库在 cmd_rollback 的最后一步才复位。插在它之前
# 等于拿**新版**生成器去渲**旧版**模型, 那正是要消除的那类半新半旧。
#
# 边界(三条都不许放宽):
#   · 只碰那三个派生产物。凭据(dns.env / 证书 / acme 账户密钥)不读不写;
#   · 绝不签证书、不下载、不读 tailnet —— 回滚是把现场退回去, 不是重建一遍;
#   · **不碰 mosdns 劫持集与 mihomo 分流**: /etc/mosdns 与 /etc/mihomo 本来就在快照里,
#     已经跟着回滚了。在这里再 _lan_wire 一次, 等于拿当前状态覆盖掉刚恢复的那一份。
_lan_rollback_converge(){
  local intent active=0
  intent="$(_lan_intent)"
  systemctl is-active --quiet pdg-lan 2>/dev/null && active=1
  # 回滚模式(开关见 _lan_nft_reapply 上方)下只多记两条分支标记: 开始(意图)与结束(走了哪条分支、
  # 是否进了反代入口、本函数返回什么)。cmd_rollback 拿它们核对 ② ③ 那几条该不该有 ——
  # 完整性不靠记录自己说自己全不全。动作与返回值一律不变。
  local _lan_rb=0 _lan_ci=off _lan_dis=none
  [[ "${_pdg_rb_fw:-}" == 1 ]] && _lan_rb=1
  [[ "$intent" == 1 ]] && _lan_ci=on
  (( _lan_rb )) && _pdg_rb_fwrec+=("C:begin n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} intent=$_lan_ci")

  if [[ "$intent" == 1 ]]; then
    # 渲染**之前**取指纹: 回滚收敛在绝大多数机器上会渲出一份与现网逐字节相同的产物
    # (面板表没变过), 那时不该为它断一次反代。
    local _lan_d0; _lan_d0="$(_lan_artifacts_digest)"
    if ! _lan_render; then
      c_y "⚠️ LAN 回滚不完整: 派生产物没能按恢复出来的面板表重新生成(第一失败点: 渲染/落盘)。"
      c_y "   面板表与 profile 已经回滚到位; 反代仍在用回滚前的配置。手工补: sudo pdg lan render"
      (( _lan_rb )) && _pdg_rb_fwrec+=("C:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} br=renderfail dis=- rc=1")
      return 1
    fi
    if ! _lan_apply_proxy "$_lan_d0"; then
      c_y "⚠️ LAN 回滚不完整: 产物已按面板表更新, 但反代没能重启(第一失败点: 重启 pdg-lan)。"
      c_y "   此刻磁盘是新的、进程还用着旧的。手工补: sudo systemctl restart pdg-lan"
      (( _lan_rb )) && _pdg_rb_fwrec+=("C:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} br=apply dis=- rc=1")
      return 1
    fi
    (( _lan_rb )) && _pdg_rb_fwrec+=("C:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} br=apply dis=- rc=0")
    return 0
  fi

  # 意图是"停用"。**只有确实还有东西在跑或在盘上时**才收敛: 从未启用过面板的机器上
  # _lan_disable 会往 profile.env 写一个快照里根本没有的 PDG_LAN_ENABLED=0 ——
  # 那是在改写刚刚恢复出来的状态, 方向虽小, 性质与漂移相同。
  if (( active == 1 )) || [[ -e "$LAN_UNIT" || -s "$LAN_NFT_CONF" ]]; then
    if ! _lan_disable >/dev/null; then
      c_y "⚠️ LAN 回滚不完整: 面板已回到停用态, 但反代没能停下来(第一失败点: 停用 pdg-lan)。"
      (( _lan_rb )) && _pdg_rb_fwrec+=("C:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} br=off dis=fail rc=1")
      return 1
    fi
    _lan_dis=ok
  fi
  (( _lan_rb )) && _pdg_rb_fwrec+=("C:end n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} br=off dis=$_lan_dis rc=0")
  return 0
}

_lan_sync_after_change(){
  local on active
  on="$(_lan_intent)"; active=0
  systemctl is-active --quiet pdg-lan 2>/dev/null && active=1
  if [[ "$on" != 1 && "$active" != 1 ]]; then
    echo "   (内网面板还没启用, 派生物等 pdg lan enable 时一起生成。)"
    return 0
  fi
  local _lan_d0; _lan_d0="$(_lan_artifacts_digest)"     # 渲染前, 用来判断产物到底变没变
  _lan_render || { c_y "⚠️ 反代配置/白名单没能重新生成 —— 新面板还不会生效。"; return 1; }
  _lan_wire   || { c_y "⚠️ DNS 劫持集/分流没能同步 —— 新面板还不会生效。"; return 1; }
  # 失败必须向上传播: 这里曾是 `|| true` —— 反代没重启起来, 而调用方照旧打印"已同步"。
  # "磁盘对了、进程没跟上"是本项目反复出事的那个形态, 不能由一句成功文案盖过去。
  _lan_apply_proxy "$_lan_d0" || return 1
  c_g "✅ 反代配置、出站白名单、DNS 劫持集与分流已同步。"
  local miss; miss="$(_lan_cert_missing)"
  if [[ -n "$miss" ]]; then
    c_y "⚠️ 但现有证书的 SAN 里没有:$miss"
    c_y "   手机上访问这些面板会是**证书错误**。重签一次(所有面板共用一张证书):"
    c_y "     sudo pdg lan cert <dns插件名>"
  fi
}

# profile.env 里的启用意图(读不到 = 空 = 没启用)
_lan_intent(){ sed -n 's/^[[:space:]]*PDG_LAN_ENABLED=//p' "$PROFILE_ENV" 2>/dev/null | tail -1; }

_lan_preflight(){
  local rc=0 h missing=""
  [[ -s "$LAN_TABLE_PATH" ]] || { c_y "⛔ 面板表是空的 —— 先 pdg lan add 加至少一条。"; return 1; }
  local mod; mod="$(_pdg_module lanpanel.py)" || return 1
  python3 "$mod" check "$LAN_TABLE_PATH" || { c_y "⛔ 面板表没通过门二校验(见上), 拒绝启用。"; return 1; }
  # Tailscale 是整条链路的必经之处。没有它, 反代起来了也连不到家里 —— 那种"服务 active
  # 但什么都打不开"的状态最难查, 不如在这里就停下。
  if ! command -v tailscale >/dev/null 2>&1 || ! ip -o link show tailscale0 >/dev/null 2>&1; then
    c_y "⛔ Tailscale 没在跑 —— 方案 B 的整条链路都要经它。先装好并认证, 再回来。"
    rc=1
  fi
  # 共用一张 SAN 证书 —— 判据是"这张证书在, 而且它的 SAN 覆盖了每个面板"。只看文件在不在
  # 不够: 加了面板却没重签时文件照样在, 而新面板的名字不在 SAN 里, 手机上会是证书错误。
  if [[ ! -s "$LAN_CERT_DIR/panel.crt" || ! -s "$LAN_CERT_DIR/panel.key" ]]; then
    c_y "⛔ 还没有证书($LAN_CERT_DIR/panel.crt)"
    c_y "   先跑 pdg lan cert <dns插件名> 签发。反代读的是落盘的证书, 它自己不去要。"
    rc=1
  else
    missing="$(_lan_cert_missing)"
    if [[ -n "$missing" ]]; then
      c_y "⛔ 证书的 SAN 里没有这些面板:$missing"
      c_y "   加过面板就要重签(所有面板共用一张证书): pdg lan cert <dns插件名>"
      rc=1
    fi
  fi
  _lan_zone_warn
  return $rc
}

_lan_enable(){
  need_root lan
  _lan_install_caddy || return 1
  id "$LAN_USER" >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -d "$LAN_STATE_DIR" "$LAN_USER"
  install -d -m750 -o "$LAN_USER" -g "$LAN_USER" "$LAN_STATE_DIR"
  install -d -m750 -o root -g "$LAN_USER" "$LAN_ETC"
  install -d -m750 -o root -g "$LAN_USER" "$LAN_CERT_DIR"
  # 迁移要排在**预检之前**: 旧布局(一板一张)的机器预检会直接拒(找不到 panel.crt), 于是
  # 放在 _lan_render 里的迁移永远走不到。迁移是**前提**, 不是渲染的一步。
  _lan_migrate_certs
  _lan_preflight || return 1
  _lan_render || return 1
  systemctl enable --now pdg-lan >/dev/null 2>&1
  sleep 2
  if systemctl is-active --quiet pdg-lan; then
    _profile_set PDG_LAN_ENABLED 1 || c_y "⚠️ profile.env 写入失败, 启用意图未持久化。"
    c_g "✅ 内网面板已启用。反代监听 127.0.0.1:443, 出站白名单已按面板表加载。"
    _lan_wire && c_g "   DNS 劫持集与 mihomo 分流已同步 —— 手机侧现在应该能打开了。"
  else
    c_y "❌ pdg-lan 没起来。最近的日志:"
    journalctl -u pdg-lan -n 15 --no-pager 2>/dev/null | sed 's/^/    /'
    c_y "   ExecStartPre 会先加载出站白名单 —— 那一步失败也会让服务起不来(这是有意的:"
    c_y "   白名单加载不上就不该让反代跑起来)。"
    return 1
  fi
}

_lan_disable(){
  need_root lan
  systemctl disable --now pdg-lan >/dev/null 2>&1 || true
  nft delete table inet pdglan 2>/dev/null || true
  _profile_set PDG_LAN_ENABLED 0 || true
  c_g "✅ 内网面板已停用(反代已停、出站白名单已撤)。"
  echo "   保留: 面板表、证书、Caddy 二进制 —— 重新 enable 就能用。"
  # 续期定时器**不停**: 停用只是先停一停, 证书照样到期前续上, 重新 enable 时才不会拿到一张过期的。
  [[ -e "$LAN_CERT_TIMER" ]] && echo "   证书续期定时器照常跑(到期前自动续)。"
  echo "   要连这些一起清干净: pdg lan purge"
}

# 连配置与凭据一起清干净。与 disable 的分界: disable 是"先停一停", purge 是"不用了"。
#
# 要点名说清楚删了什么, 尤其是 DNS API 凭据与 acme 账户密钥 —— 那两样删掉之后
# 证书续期就断了, 而用户可能只是想"清理一下"。
_lan_purge(){
  need_root lan
  local keep_table="${1:-}"
  _lan_disable >/dev/null 2>&1 || true
  systemctl disable --now pdg-lan >/dev/null 2>&1 || true
  rm -f "$LAN_UNIT"; systemctl daemon-reload 2>/dev/null || true
  rm -f "$LAN_NFT_CONF"
  nft delete table inet pdglan 2>/dev/null || true
  local removed="" had_creds=""
  # 续期定时器先拆: 它要调的 acme.sh 与证书下面就删了, 留着它只会每天空跑一次。
  [[ -e "$LAN_CERT_TIMER" || -e "$LAN_CERT_SVC" ]] && { _lan_cert_timer_remove; removed="$removed 证书续期定时器"; }
  [[ -e "$LAN_DNS_ENV" || -e "$ACME_HOME" ]] && had_creds=1
  [[ -e "$LAN_ETC" ]] && { rm -rf "$LAN_ETC"; removed="$removed 反代配置与证书($LAN_ETC)"; }
  [[ -e "$LAN_STATE_DIR" ]] && { rm -rf "$LAN_STATE_DIR"; removed="$removed 运行态($LAN_STATE_DIR)"; }
  [[ -e "$LAN_DNS_ENV" ]] && { rm -f "$LAN_DNS_ENV"; removed="$removed DNS-API凭据"; }
  [[ -e "$ACME_HOME" ]] && { rm -rf "$ACME_HOME"; removed="$removed acme.sh与账户密钥"; }
  [[ -x /usr/local/bin/caddy ]] && { rm -f /usr/local/bin/caddy; removed="$removed caddy二进制"; }
  if [[ "$keep_table" != "--keep-table" && -e "$LAN_TABLE_PATH" ]]; then
    rm -f "$LAN_TABLE_PATH"; removed="$removed 面板表"
  fi
  id "$LAN_USER" >/dev/null 2>&1 && { userdel "$LAN_USER" 2>/dev/null || true; removed="$removed 用户$LAN_USER"; }
  _profile_set PDG_LAN_ENABLED 0 >/dev/null 2>&1 || true
  c_g "✅ 内网面板已清除。"
  [[ -n "$removed" ]] && echo "   删掉了:$removed"
  # 只在**确实存在过**的时候才说删了它们。声称删掉一个本来就不在的东西, 会让人以为
  # 自己曾经配过 DNS 凭据 —— 而下一步他会去找一个不存在的备份。
  if [[ -n "$had_creds" ]]; then
    c_y "   注意: DNS API 凭据与 acme 账户密钥都删了 —— 证书续期从此不再进行。"
    c_y "   已经签出去的证书到期就失效, 重新用要再跑一遍 pdg lan cert。"
  else
    echo "   (本机上没有 DNS 凭据与 acme 账户, 所以没有可删的; 证书也从未由本项目签发过。)"
  fi
  [[ "$keep_table" == "--keep-table" ]] && echo "   面板表按你的要求留下了: $LAN_TABLE_PATH"
  return 0
}

# ── mosdns 侧: 让手机把面板域名解析到网关 ─────────────────────────────────────
# 少了这一段, 手机查面板域名拿到的是 NXDOMAIN(那些域名没有公网 A 记录), 前面整条链路
# 一次都不会被触发 —— 反代跑得好好的, 面板就是打不开, 而哪里都不报错。
LAN_HIJACK_FILE="/etc/mosdns/rules/lan_hijack.txt"

# 一次性迁移: 把 lan_hijack.txt 挂进现有的**明确代理集**。
#
# 为什么复用 explicit_proxy 而不是另起一条序列: 面板域名的 DNS 行为与"明确指到出口的
# 域名"完全一样 —— 抑制 AAAA/HTTPS、A 记录劫持到网关, 剩下的交给 mihomo 按 SNI 分流。
# 另造一条一模一样的序列只会多一处要同步的地方。
#
# 生成器改了、而磁盘上还是旧版渲染出来的 caddy.conf → 重渲一次。
#
# 为什么需要它: `pdg update` 只刷新代码, 不碰 /etc/pdg-lan/caddy.conf —— 那是**持久配置**,
# 由 lanpanel.py 在"加/删面板"时生成。于是生成器修好了 bug, 存量机器却继续用着旧规则,
# 而且**一切自检都是绿的**(面板表、白名单、证书都对, 错的只是反代的一条改写规则)。
# v1.10.13 修 Location 端口那次就是这样: 两台线上是我手工跑 `pdg lan render` 才生效的,
# 按发布包正常升级的机器一个都没修上。
#
# 判据取"**生成物里有没有新形态**", 不取版本号 —— 版本号判据下次改生成器就过期, 而且
# 会漏掉"降级又升级"这类路径。这里认的是 Location 改写那条规则的边界写法。
#
# 只在面板已启用、且 caddy.conf 确实存在时动。重渲走 _lan_render(它自带 caddy validate,
# 不合法就拒绝落盘、现网不动), 之后必须 _lan_apply_proxy —— 只生成不重启等于没改。
migrate_lan_caddy_reender(){
  [[ -f "$LAN_CADDYFILE" ]] || return 0                  # 没启用过面板 → 不适用
  [[ -s "$LAN_TABLE_PATH" ]] || return 0                 # 面板表空 → 没什么可渲
  # 新形态: Location 改写的边界是 (/|\?|#|$) 四选一。旧版只有一个 `/`。
  grep -q 'header_down Location "\^https?://.*(/|\\?|#|\$)"' "$LAN_CADDYFILE" && return 0
  c_g "  [面板迁移] 反代配置是旧版生成器渲染的, 重新生成…"
  if ! _lan_render; then
    c_y "  [面板迁移] 重渲失败 —— 现网配置未动, 面板仍可用但 Location 改写还是旧规则。"
    c_y "             手工补救: sudo pdg lan render"
    return 0                                             # 不拖垮整次更新: 旧规则只影响个别上游
  fi
  if ! _lan_apply_proxy; then
    c_y "  [面板迁移] 配置已重新生成, 但反代没能重启 —— 进程仍用着旧规则。"
    return 1                                   # 调用侧(cmd_update)自带 `|| true`, 不拖垮整次更新
  fi
  c_g "  [面板迁移] 已重新生成并生效。"
}

# 存量机器补上面板证书的续期定时器(以前签完证书从来没装过任何续期调度, 见 lib/units.sh)。
# 条件 = 本项目签过面板证书(acme.sh 在、panel.crt 在)。**不看面板启用着没有**: 停用只是先停
# 一停, 证书照样该续, 不然重新 enable 时拿到的是一张过期的。
# 失败不拖垮更新(调用侧 `|| true`): 面板证书出问题只是面板打不开, 与 doctor 证书项一律不判 fail
# 是同一条理由; doctor 会接着报"没有续期调度"。
# **不在这里顺手续一次**: 迁移之后紧跟着更新后的 doctor 校验门, 此时去重启反代, 白名单那一项
# 可能正好撞在重启窗口里判成 fail, 把整次更新拖去回滚。第一次续期检查交给定时器。
migrate_lan_cert_timer(){
  [[ -x "$ACME_HOME/acme.sh" && -s "$LAN_CERT_DIR/panel.crt" ]] || return 0
  command -v systemctl >/dev/null 2>&1 || return 0
  local had=0; [[ -e "$LAN_CERT_TIMER" ]] && had=1
  if _lan_cert_timer_install; then
    (( had )) || c_g "  [面板迁移] 补上了面板证书的续期定时器(pdg-lan-cert.timer, 每天检查一次)"
    return 0
  fi
  c_y "  [面板迁移] 面板证书的续期定时器没装上 —— 到期前不会自动续(doctor 会接着报)。"
  return 1
}

# 幂等; 只认本项目的标准形态; 备份 → 生成 → 校验 → 失败还原。$1 可指定文件(供测试)。
# shellcheck disable=SC2120
migrate_mosdns_lan(){
  local f="${1:-/etc/mosdns/config.yaml}"
  [[ -f "$f" ]] || return 0
  grep -q 'lan_hijack.txt' "$f" && return 0                      # 已挂 → 幂等退出
  grep -q 'tag: explicit_proxy' "$f" || return 0                 # 非标准形态 → 不动(交 doctor)
  local rdir; rdir="$(grep -oE '"/[^"]*/custom_hijack\.txt"' "$f" | head -1 | tr -d '"')"
  rdir="$(dirname "$rdir" 2>/dev/null)"; [[ -n "$rdir" && "$rdir" != "." ]] || rdir="/etc/mosdns/rules"
  install -d -m755 "$rdir" 2>/dev/null || true
  [[ -e "$rdir/lan_hijack.txt" ]] || : > "$rdir/lan_hijack.txt"  # 空集 = 休眠, 零影响
  local bak; bak="$f.prelan.$(date +%s)"
  if ! cp -a "$f" "$bak" 2>/dev/null || ! cmp -s "$f" "$bak"; then
    c_y "  [面板迁移] 备份失败(磁盘满?), 中止、不动现网。"; rm -f "$bak" 2>/dev/null; return 0
  fi
  if ! python3 - "$f" "$rdir" <<'PY'
import re, sys
f, rdir = sys.argv[1], sys.argv[2]
s = open(f, encoding="utf-8").read()
# 只改 explicit_proxy 那一条 domain_set 的 files 列表。按 tag 定位再在其后找最近的 files,
# 不用全局正则 —— 配置里有好几个 domain_set, 改错一个的后果是把面板域名塞进 CN 直连集。
i = s.find("- tag: explicit_proxy")
assert i >= 0, "找不到 explicit_proxy"
m = re.compile(r"args:\s*\{\s*files:\s*\[(.*?)\]\s*\}").search(s, i)
assert m, "explicit_proxy 之后找不到 files 列表"
inner = m.group(1)
assert "lan_hijack.txt" not in inner, "已经在里面了"
new = inner.rstrip() + ',"%s/lan_hijack.txt"' % rdir
out = s[:m.start(1)] + new + s[m.end(1):]
open(f, "w", encoding="utf-8").write(out)
PY
  then
    c_y "  [面板迁移] 注入失败, 已还原。"; cp -a "$bak" "$f"; rm -f "$bak"; return 0
  fi
  if command -v mosdns >/dev/null 2>&1 && ! mosdns start -d "$(dirname "$f")" -c "$f" --test 2>/dev/null; then
    : # mosdns 没有 --test 子命令时跳过静态校验, 下面的重启才是真判据
  fi
  if systemctl is-active --quiet mosdns 2>/dev/null; then
    systemctl restart mosdns 2>/dev/null
    sleep 1
    if ! systemctl is-active --quiet mosdns; then
      c_y "  [面板迁移] mosdns 重启失败 → 已还原配置并重启。"
      cp -a "$bak" "$f"; systemctl restart mosdns 2>/dev/null; rm -f "$bak"; return 1
    fi
  fi
  rm -f "$bak"
  c_g "  mosdns 已挂上面板劫持集(空文件 = 休眠, 零影响)。"
}

# 把面板域名写进劫持集 —— 走事务(mosdns_rule:lan_hijack.txt 是现成的动态目标, 自带
# restart:mosdns), 于是"写了一半 mosdns 起不来"这种状态不存在。
_lan_write_hijack(){
  local txm wd txid sha rc=0
  txm="$(_pdg_module pdgtx.py)" || { c_y "❌ 找不到 pdgtx.py"; return 1; }
  wd="$(mktemp -d)" || return 1
  # 内容: 一行一个域名。mosdns 的 domain_set 默认按域名后缀匹配, 与 custom_hijack.txt 同形。
  _lan_hosts > "$wd/new.txt"
  # 判据是**存在与否**, 不是"非空"。迁移那一步会先建一个空文件(休眠), `-s` 对它为假,
  # 于是会传出"文件不存在"的 `-` —— 而事务读到的是一个存在的空文件, 前置条件当场不符,
  # 报出来的是 PRECONDITION_FAILED, 与真正的原因(判据用错)隔着一层。
  if [[ -e "$LAN_HIJACK_FILE" ]]; then
    if python3 "$txm" read --target "mosdns_rule:lan_hijack.txt" > "$wd/raw" 2>"$wd/err"; then
      sha="$(head -1 "$wd/raw")"
    else
      c_y "❌ 读不到劫持集: $(tr -d '\n' < "$wd/err")"; rm -rf "$wd"; return 1
    fi
  else
    sha="-"
  fi
  txid="$(python3 "$txm" new --source cli --op lan-hijack 2>"$wd/err")" || {
    c_y "❌ 无法开始事务: $(tr -d '\n' < "$wd/err")"; rm -rf "$wd"; return 1; }
  if ! python3 "$txm" stage --tx "$txid" --target "mosdns_rule:lan_hijack.txt" \
        --file "$wd/new.txt" --expect "$sha" 2>"$wd/err"; then
    c_y "❌ 暂存劫持集失败: $(tr -d '\n' < "$wd/err")"
    python3 "$txm" abort "$txid" >/dev/null 2>&1 || true; rm -rf "$wd"; return 1
  fi
  python3 "$txm" apply --tx "$txid" >/dev/null 2>"$wd/err"; rc=$?
  if [[ "$rc" != 0 ]]; then
    c_y "❌ 劫持集落盘失败(已回滚): $(tr -d '\n' < "$wd/err")"; rm -rf "$wd"; return 1
  fi
  rm -rf "$wd"
}

# 重渲 mihomo 配置 —— 面板域名变了, 分流规则与 hosts: 段都要跟着变。
_lan_rerender_mihomo(){
  if ! ( cd /opt/pdg-bot && python3 -c 'import sys;sys.path.insert(0,"/opt/pdg-bot");import bot; bot._render_mihomo_file()' ) >/dev/null 2>&1; then
    c_y "⚠️ mihomo 配置重渲失败 —— 面板域名还没进分流规则, 手机侧仍打不开。"
    c_y "   跑 sudo pdg doctor 看 mihomo 配置那一项。"
    return 1
  fi
  systemctl restart mihomo 2>/dev/null || true
}

# 手机侧那一整段: 迁移(一次性)→ 写劫持集 → 重渲分流。三步任一失败都要说清楚卡在哪 ——
# 半通的状态(DNS 劫持了但 mihomo 不认路由, 或反过来)从表面上看都是"面板打不开"。
_lan_wire(){
  migrate_mosdns_lan || return 1
  _lan_write_hijack || { c_y "   卡在: 写 DNS 劫持集。手机会拿到 NXDOMAIN, 整条链路不会被触发。"; return 1; }
  _lan_rerender_mihomo || { c_y "   卡在: 重渲 mihomo 分流。DNS 已劫持到网关, 但 mihomo 不认这些域名 —— 手机会连上网关然后被按默认规则处理。"; return 1; }
  return 0
}
