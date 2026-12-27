# shellcheck shell=bash
UNIT_DIR="${PDG_UNIT_DIR:-/etc/systemd/system}"

_rescue_write_units(){
  local bind="$1" src="$REPO_DIR/deploy/rescue"
  [[ -d "$src" ]] || src=/opt/pdg-bot        # 仓库不在时用装好的那份(10a-1 已装 rescue.py 等)
  [[ -f "$src/pdg-rescue.socket" ]] || return 1
  sed -e "s|__RESCUE_BIND__|$bind|g" -e "s|__RESCUE_PORT__|$PDG_RESCUE_PORT|g" \
      "$src/pdg-rescue.socket" > "$UNIT_DIR/$PDG_RESCUE_SOCKET_UNIT" || return 1
  sed -e "s|__RESCUE_BIND__|$bind|g" -e "s|__RESCUE_PORT__|$PDG_RESCUE_PORT|g" \
      "$src/pdg-rescue.service" > "$UNIT_DIR/$PDG_RESCUE_SERVICE_UNIT" || return 1
  chmod 644 "$UNIT_DIR/$PDG_RESCUE_SOCKET_UNIT" "$UNIT_DIR/$PDG_RESCUE_SERVICE_UNIT"
}

# 配置里有没有**我们自己注入的**救援放行。判据交给 rescue_nft.py(它认自己的独立表),
# 不在这里按端口猜 —— 按端口猜会把用户自己写的同端口规则也算成我们的。
_rescue_nft_has(){
  [[ -f /etc/nftables.conf ]] || return 1
  local bind; bind="$(_rescue_bind_addr || true)"
  python3 - /etc/nftables.conf "$PDG_RESCUE_PORT" "${bind:-}" <<'PYH'
import sys
sys.path.insert(0, "/opt/pdg-bot")
import rescue_nft
txt = open(sys.argv[1], encoding="utf-8", errors="surrogateescape").read()
sys.exit(0 if rescue_nft.has_rescue_rule(txt, int(sys.argv[2]), sys.argv[3] or None) else 1)
PYH
}

# 内核里有没有(数的是我们标记过的那条, 不是"含救援端口的任意行")
_rescue_nft_has_kernel(){
  local bind tbl hit; bind="$(_rescue_bind_addr || true)"
  [[ -n "$bind" ]] || return 1
  # 先收进变量再判, 不能 `nft list table … | grep -q`: nft 列表是分好几次写的, grep -q 一命中
  # 就退, nft 后面的写挨 SIGPIPE(141), pipefail 下整条判假 —— 实测(nft 1.0.6, 默认规则不到
  # 1KB)300 次里 296 次。
  tbl="$(nft list table inet pdg 2>/dev/null)" || return 1
  hit="$(grep "comment \"pdg-rescue\"" <<<"$tbl")" || return 1
  grep -q "$bind" <<<"$hit"
}

# 我们的规则在磁盘/内核里各有几条(盯"恰好一条")
_rescue_nft_count_disk(){
  python3 - /etc/nftables.conf "$PDG_RESCUE_PORT" <<'PYC'
import sys
sys.path.insert(0, "/opt/pdg-bot")
import rescue_nft
print(rescue_nft.count_rules(open(sys.argv[1], encoding="utf-8", errors="surrogateescape").read(),
                             int(sys.argv[2])))
PYC
}
_rescue_nft_count_kernel(){
  # grep -c 计数为 0 时退出码是 1 —— 调用处若写了 `|| echo ?`, 就会在数字后面再打一个 "?",
  # 事故现场读到 "0 ?" 只会更慌。这里把退出码吞掉, 只输出数字。
  local n; n="$(nft list table inet pdg 2>/dev/null | grep -c 'comment "pdg-rescue"' || true)"
  printf '%s' "${n:-0}"
}

# 旧版独立表 inet pdgrescue 的清理(幂等)。0=没有或已清掉; 1=同名但形态不是我们生成的 → 不动它。
# 为什么必须清: 它挂在 input hook 上, doctor 会判成冲突, 于是启用救援平面的机器每次
# pdg update 的更新后自检都失败并整次回滚(.200 实机实测)。而它本来也不起作用 ——
# 同一 hook 上多条基链挨个走, 它的 accept 盖不过 inet pdg 的 policy drop。
_rescue_nft_drop_legacy(){
  local rc=0
  if [[ -f /etc/nftables.conf ]]; then
    python3 /opt/pdg-bot/rescue_nft.py --legacy-check < /etc/nftables.conf >/dev/null 2>&1
    rc=$?
    if (( rc == 2 )); then
      c_y "  ⚠️ 配置里有一张 inet pdgrescue, 但形态与本项目生成的不一致 —— 不擅自删除, 请自行确认。"
      return 1
    fi
  fi
  nft list tables 2>/dev/null | grep -q "inet pdgrescue" && nft delete table inet pdgrescue 2>/dev/null
  return 0
}

# 放行: 只往项目自己的 inet pdg input 链首插一条带标记的规则, 候选先过 nft -c 再整份应用。
# 整份应用(模板里带 `delete table inet pdg` 再重建)保证**磁盘与内核一致** —— 增量 nft -f
# 删不掉已经不在文件里的东西, 那正是旧实现留下孤儿表的原因。
_rescue_nft_open(){
  local cidr bind cand
  cidr="$(pdg_internal_cidr 2>/dev/null || true)"; [[ -n "$cidr" ]] || return 1
  bind="$(_rescue_bind_addr || true)";            [[ -n "$bind" ]] || return 1
  _rescue_nft_drop_legacy || return 1
  cand="$(_pdg_mktemp_dir)/nft.cand" || return 1
  python3 /opt/pdg-bot/rescue_nft.py "$cidr" "$PDG_RESCUE_PORT" "$bind" \
    < /etc/nftables.conf > "$cand" 2>/dev/null || return 1
  nft -c -f "$cand" >/dev/null 2>&1 || return 1      # 候选先校验, 再动现网
  cp -a /etc/nftables.conf /etc/nftables.conf.pdg-rescue-bak 2>/dev/null || true
  mv -f "$cand" /etc/nftables.conf || return 1
  _nft_apply_main >/dev/null 2>&1 || {
    mv -f /etc/nftables.conf.pdg-rescue-bak /etc/nftables.conf 2>/dev/null
    _nft_apply_main >/dev/null 2>&1; return 1; }
  rm -f /etc/nftables.conf.pdg-rescue-bak
  # 磁盘与内核都必须**恰好一条**; 对不上就回滚, 不留"看着开了实际不通"或重复规则
  [[ "$(_rescue_nft_count_disk)" == 1 && "$(_rescue_nft_count_kernel)" == 1 ]] || return 1
  return 0
}

# 撤销: 精确摘掉带标记的那条(rescue_nft.py --strip), 再整份重新应用 —— 磁盘与内核同时干净。
# 绝不按端口去删行: 用户完全可能自己写过一条同端口放行, 那是他的规则。
_rescue_nft_close(){
  [[ -f /etc/nftables.conf ]] || return 0
  local cand bak; cand="$(_pdg_mktemp_dir)/nft.cand" || return 1
  bak=/etc/nftables.conf.pdg-rescue-bak
  python3 /opt/pdg-bot/rescue_nft.py --strip < /etc/nftables.conf > "$cand" || return 1
  nft -c -f "$cand" >/dev/null 2>&1 || return 1
  cp -a /etc/nftables.conf "$bak" 2>/dev/null || true
  mv -f "$cand" /etc/nftables.conf || return 1
  _nft_apply_main >/dev/null 2>&1 || {
    mv -f "$bak" /etc/nftables.conf 2>/dev/null; _nft_apply_main >/dev/null 2>&1; return 1; }
  _rescue_nft_drop_legacy || true                  # 顺手带走旧独立表(内核对象)
  rm -f "$bak"
  [[ "$(_rescue_nft_count_disk)" == 0 && "$(_rescue_nft_count_kernel)" == 0 ]] || return 1
  return 0
}

# ── 救援平面的生命周期 ────────────────────────────────────────────────────
# 只有 enable / disable / status / fingerprint / rotate-token / rotate-cert 六个动作 ——
# 都是既有设计里就有的, 不自行加新命令。
_rescue_load(){
  # shellcheck source=lib/rescue.sh
  source "$REPO_DIR/lib/rescue.sh" 2>/dev/null || source /opt/pdg-bot/rescue.sh 2>/dev/null \
    || { echo "❌ 读不到救援常量(lib/rescue.sh)"; return 1; }
}

# 本机上落在内网卡段内的地址。找不到返回空 —— 绝不退回 0.0.0.0: 把恢复入口开到公网上,
# 等于把"换默认出口""完整恢复"这些按钮交给任何人。
# 监听地址 = profile.env 里的 PDG_RESCUE_BIND, **不再从来源段推导**。
# 那个假设在真实网关上不成立: 来源段是客户端所在的运营商内网, 而网关自己的地址在另一张网上,
# 于是"在来源段里找一个本机地址"什么也找不到, 救援平面在它唯一被需要的拓扑上根本起不来
# (.200 实机实测)。读不到就返回 1, 由调用方给出配置指引 —— 绝不回落到 0.0.0.0。
_rescue_bind_addr(){
  local v; v="$(pdg_rescue_bind 2>/dev/null || true)"
  [[ -n "$v" ]] || return 1
  pdg_rescue_bind_valid "$v" || return 1
  printf '%s\n' "$v"
}

# 本机所有 IPv4(供"没配 bind 时列给用户选"用; 绝不替用户选)
_rescue_bind_candidates(){
  ip -4 -o addr show scope global 2>/dev/null \
    | awk '{split($4,a,"/"); print $2, a[1]}'
}

# 来源段内恰好一个本机地址 → 沿用旧的安全路径并落盘(老机器平滑迁移)。
# 有零个或多个都返回非 0: 多个的时候猜错就是把恢复入口开在错误的网上。
_rescue_bind_from_cidr(){
  local cidr; cidr="$(pdg_internal_cidr 2>/dev/null || true)"
  [[ -n "$cidr" ]] || return 1
  python3 - "$cidr" <<'PYB'
import ipaddress, subprocess, sys
try:
    net = ipaddress.ip_network(sys.argv[1], strict=False)
except Exception:
    sys.exit(1)
out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                     capture_output=True, text=True).stdout
hits = []
for line in out.splitlines():
    parts = line.split()
    for i, tok in enumerate(parts):
        if tok == "inet" and i + 1 < len(parts):
            try:
                ip = ipaddress.ip_address(parts[i + 1].split("/")[0])
            except ValueError:
                continue
            if ip in net:
                hits.append(str(ip))
sys.exit(1) if len(hits) != 1 else print(hits[0])
PYB
}

# ── 启用意图的**单一真源**: profile.env 里的 PDG_RESCUE_ENABLED ──────────
# 为什么不能只看 systemctl is-active: 那分不清"用户关的"和"服务崩了"。前者升级时必须尊重,
# 后者升级时应当把它救回来 —— 判错任何一个方向都很糟(要么擅自打开用户关掉的入口, 要么让
# 一台本该有救援的机器一直没有)。所以意图单独记, 且用项目既有的 profile.env 原子 upsert。
#
# 四种状态:
#   (键不存在)  从未部署过 —— 首次部署按"默认启用"处理;
#   1           用户/装机明确启用;
#   0           **用户主动禁用** —— 普通更新与重复安装一律不得开回来;
#   运行态       socket 是否 active 由 systemctl 单独查, 与意图无关(服务崩了意图仍是 1)。
RESCUE_INTENT_KEY="PDG_RESCUE_ENABLED"
RESCUE_BIND_KEY="PDG_RESCUE_BIND"

_rescue_intent(){        # 回显 1 / 0 / 空(从未部署)
  [[ -f "$PROFILE_ENV" ]] || return 0
  sed -n "s/^[[:space:]]*${RESCUE_INTENT_KEY}=//p" "$PROFILE_ENV" | tail -1
}

_rescue_intent_set(){    # $1=1|0。原子写(_profile_set 走临时文件 + mv), 调用方已持锁。
  _profile_set "$RESCUE_INTENT_KEY" "$1"
}

# 兼容 10a-2 早期版本落下的标记文件: 读得到就当作"用户禁用", 并顺手迁进 profile.env。
_rescue_optout(){ echo "${PDG_RESCUE_DIR:-/etc/privdns-gateway/rescue}/disabled"; }
_rescue_intent_migrate(){
  [[ -e "$(_rescue_optout)" ]] || return 0
  [[ -z "$(_rescue_intent)" ]] && _rescue_intent_set 0
  rm -f "$(_rescue_optout)" 2>/dev/null
}

_rescue_socket_present(){ [[ -f "$UNIT_DIR/$PDG_RESCUE_SOCKET_UNIT" ]]; }

# 轮换凭据。**沿用 rescue_cred.py 既定的轮换范围**(token 只换 token, cert 连私钥一起重签),
# 这里只负责把它包成一次可回滚的受控操作: 先留 before-image, 换完验证, 出事按原样放回去。
# 换 token 会让所有已登录会话立即失效; 换证书会改指纹 —— 后者必须明确提示, 否则用户下次访问
# 看到"证书变了"会以为被中间人了。
_rescue_rotate(){
  local what="${1:-token}"
  case "$what" in token|cert) :;; *) echo "用法: pdg rescue rotate [token|cert]"; return 1;; esac
  _lock
  local bak; bak="$(_pdg_mktemp_dir)" || { echo "❌ 无法创建临时目录"; return 1; }
  chmod 700 "$bak"
  # before-image: 三个凭据一起留底 —— 只留被换的那个, 出事时另外两个与它的配对关系就断了
  local f
  for f in "$PDG_RESCUE_TOKEN" "$PDG_RESCUE_CERT" "$PDG_RESCUE_KEY"; do
    [[ -e "$f" ]] && { cp -a "$f" "$bak/$(basename "$f")" || { echo "❌ 备份失败, 未轮换。"
                       rm -rf "$bak"; return 1; }; }
  done
  local fp_old; fp_old="$(python3 /opt/pdg-bot/rescue_cred.py fingerprint 2>/dev/null || true)"
  local rc=0
  if [[ "$what" == token ]]; then
    python3 /opt/pdg-bot/rescue_cred.py rotate-token >/dev/null 2>&1 || rc=1
  else
    python3 /opt/pdg-bot/rescue_cred.py rotate-cert "$(_rescue_bind_addr || true)" >/dev/null 2>&1 || rc=1
  fi
  # 验证: 换完三个文件都得在、权限对、证书读得出指纹
  if (( rc == 0 )); then
    for f in "$PDG_RESCUE_TOKEN" "$PDG_RESCUE_CERT" "$PDG_RESCUE_KEY"; do
      [[ -s "$f" ]] || rc=1
    done
    [[ "$(stat -c %a "$PDG_RESCUE_KEY" 2>/dev/null)" == 600 ]] || rc=1
    [[ "$(stat -c %a "$PDG_RESCUE_TOKEN" 2>/dev/null)" == 600 ]] || rc=1
    python3 /opt/pdg-bot/rescue_cred.py fingerprint >/dev/null 2>&1 || rc=1
  fi
  if (( rc != 0 )); then
    for f in "$PDG_RESCUE_TOKEN" "$PDG_RESCUE_CERT" "$PDG_RESCUE_KEY"; do
      [[ -e "$bak/$(basename "$f")" ]] && cp -a "$bak/$(basename "$f")" "$f"
    done
    rm -rf "$bak"
    echo "❌ 轮换失败, 已恢复原凭据(指纹与 token 均未改变)。"
    return 1
  fi
  rm -rf "$bak"
  # 服务在跑就重启一次, 让新凭据生效并确认它还能起来
  if systemctl is-active "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1; then
    systemctl restart "$PDG_RESCUE_SERVICE_UNIT" >/dev/null 2>&1 || true
  fi
  local fp_new; fp_new="$(python3 /opt/pdg-bot/rescue_cred.py fingerprint 2>/dev/null || true)"
  if [[ "$what" == token ]]; then
    c_g "✅ 救援 Token 已轮换 —— 所有已登录会话立即失效, 请用 pdg rescue status 之外的渠道重新取。"
    [[ "$fp_new" == "$fp_old" ]] && echo "   证书指纹未变(仍是: $fp_new)"
  else
    c_g "✅ 救援证书已重签。"
    c_y "   ⚠️ 指纹已改变: $fp_old → $fp_new"
    c_y "   下次访问浏览器会提示证书变化 —— 那是预期的, 请按新指纹核对。"
  fi
}

cmd_rescue(){
  need_root rescue
  _rescue_load || return 1
  local act="${1:-status}"; shift 2>/dev/null || true
  set -- "$act" "${1:-}"
  case "$act" in
    enable)   _rescue_enable;;
    disable)  _rescue_disable;;
    status)   _rescue_status;;
    fingerprint) python3 /opt/pdg-bot/rescue_cred.py fingerprint;;
    rotate)       _rescue_rotate "${2:-token}";;
    rotate-token) _rescue_rotate token;;
    rotate-cert)  _rescue_rotate cert;;
    bind)         _rescue_set_bind "${2:-}";;
    *) echo "用法: pdg rescue <enable|disable|status|fingerprint|bind <IPv4>|rotate [token|cert]>"
       echo "  fingerprint  打印证书 SHA-256 指纹 —— 这是**独立渠道**, 手机上要拿它核对页面,"
       echo "               反过来用页面上的指纹核对页面没有意义。"
       echo "  rotate token 换 token, 已登录会话立即失效, 证书指纹不变"
       echo "  rotate cert  重签证书, 指纹一定改变, 需要重新核对(见 docs/rescue-plane-access.md)"
       return 1;;
  esac
}

_rescue_enable(){
  _lock
  local bind; bind="$(_rescue_bind_addr || true)"
  if [[ -z "$bind" ]]; then
    # 没配监听地址时先试老路径: 来源段内**恰好一个**本机地址 → 沿用并落盘(老机器平滑迁移)。
    # 有多个就不猜 —— 猜错等于把恢复入口开在错误的那张网上。
    local auto; auto="$(_rescue_bind_from_cidr 2>/dev/null || true)"
    if [[ -n "$auto" ]] && pdg_rescue_bind_valid "$auto"; then
      _profile_set "$RESCUE_BIND_KEY" "$auto" && bind="$auto"
      c_g "  已按来源段内唯一的本机地址确定监听地址: $bind(可用 pdg rescue bind 改)"
    fi
  fi
  if [[ -z "$bind" ]]; then
    echo "❌ 没有配置监听地址(PDG_RESCUE_BIND)—— 拒绝启用。"
    echo "   它与来源段是两件事: 来源段($(pdg_internal_cidr 2>/dev/null || echo 未设))管「谁可以连」,"
    echo "   监听地址管「绑在本机哪个地址上」; 真实网关上后者往往不在前者里。绝不回落 0.0.0.0。"
    echo "   本机可选地址:"; _rescue_bind_candidates | sed 's/^/     /'
    echo "   设置: sudo pdg rescue bind <IPv4>"
    return 1
  fi
  if pdg_rescue_bind_is_global "$bind"; then
    c_y "  ⚠️ 监听地址 $bind 是全局可路由地址 —— 端口会暴露在该地址上, 靠 nft 来源约束与"
    c_y "     应用层来源校验两层兜底。确认这是你要的。"
  fi
  # 回滚台账: 出错时把 unit / 启用状态 / 标记恢复回操作前
  local had_sock=0 was_enabled=0 had_optout=0 had_fw=0
  _rescue_socket_present && had_sock=1
  systemctl is-enabled "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1 && was_enabled=1
  [[ -e "$(_rescue_optout)" ]] && had_optout=1
  _rescue_nft_has && had_fw=1        # 操作前就有放行 → 回滚时别把它撤了(重复 enable 的情形)
  _rescue_rollback(){
    (( had_optout == 1 )) && : > "$(_rescue_optout)" || rm -f "$(_rescue_optout)" 2>/dev/null
    (( was_enabled == 0 )) && systemctl disable --now "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1
    (( had_sock == 0 )) && rm -f "$UNIT_DIR/$PDG_RESCUE_SOCKET_UNIT" "$UNIT_DIR/$PDG_RESCUE_SERVICE_UNIT"
    # 放行也要撤 —— 否则回滚完成后盘上留着一条孤儿 accept: 端口开着、后面没有任何监听,
    # 而 status/doctor 读配置会报"防火墙已放行", 与"服务不存在"自相矛盾, 下一个人无从判断
    # 到底哪一半是真的。操作前本来就有放行(重复 enable 的情形)则保持原样, 不误撤。
    (( had_fw == 0 )) && _rescue_nft_close >/dev/null 2>&1
    systemctl daemon-reload 2>/dev/null || true
  }
  # 运行模块得先齐 —— 缺一个的后果不是报错, 是救援页把整块能力标成"旧核心不支持"。
  # 装机由 10a-1 的清单负责, 这里只是在**开门之前**再确认一次。名单读 PDG_RESCUE_CLOSURE
  # (救援平面自身的模块闭包), 不在这里手写第二份。
  local _miss=""
  for _m in $PDG_RESCUE_CLOSURE; do
    [[ -f "/opt/pdg-bot/$_m" ]] || _miss="$_miss $_m"
  done
  if [[ -n "$_miss" ]]; then
    echo "❌ 运行模块不完整(缺:$_miss) —— 拒绝启用。"
    echo "   先跑 sudo pdg update 把模块补齐, 否则救援页开着也是半残的。"
    return 1
  fi
  python3 /opt/pdg-bot/rescue_cred.py ensure "$bind" >/dev/null 2>&1 \
    || { echo "❌ 凭据准备失败, 未改动任何状态。"; return 1; }
  _rescue_write_units "$bind" || { echo "❌ unit 渲染失败, 未启用。"; _rescue_rollback; return 1; }
  systemctl daemon-reload || { echo "❌ daemon-reload 失败"; _rescue_rollback; return 1; }
  _rescue_nft_open || { echo "❌ 防火墙放行失败(候选未通过 nft -c 或应用失败), 已回滚。"
                        _rescue_rollback; return 1; }
  # socket 已经在跑时 `enable --now` **不会**重新读 unit —— 换了监听地址却不重启, systemd
  # 仍绑在旧地址上, 而 nft 只放行新地址: 门就此不可达, 命令还报成功(.200 实机上正是如此)。
  systemctl is-active "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1 \
    && systemctl restart "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1
  if ! systemctl enable --now "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1; then
    echo "❌ socket 起不来, 回滚到操作前。"; _rescue_rollback; return 1
  fi
  _rescue_intent_set 1 || { echo "❌ 意图写入失败, 回滚。"; _rescue_rollback; return 1; }
  rm -f "$(_rescue_optout)" 2>/dev/null          # 清掉早期版本的标记文件
  # 收尾一致性核对: 意图 / unit / socket / 监听配置 / 项目 nft 规则必须彼此对得上。
  # 只要有一项对不上就当作没启用成功 —— "看着开了其实没开"比明确失败难查得多。
  local _bad=""
  [[ "$(_rescue_intent)" == 1 ]]                     || _bad="$_bad 意图"
  _rescue_socket_present                             || _bad="$_bad unit"
  systemctl is-enabled "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1 || _bad="$_bad socket-enabled"
  grep -q "ListenStream=$bind:$PDG_RESCUE_PORT" "$UNIT_DIR/$PDG_RESCUE_SOCKET_UNIT" 2>/dev/null \
                                                     || _bad="$_bad 监听配置"
  _rescue_nft_has                                    || _bad="$_bad 防火墙"
  if [[ -n "$_bad" ]]; then
    echo "❌ 启用后自检不一致(${_bad# }) → 回滚到操作前。"; _rescue_rollback; return 1
  fi
  c_g "✅ 救援平面已启用: https://$bind:$PDG_RESCUE_PORT/(仅内网卡可达)"
  echo "   证书指纹(首次访问请核对): $(python3 /opt/pdg-bot/rescue_cred.py fingerprint 2>/dev/null || echo '读取失败')"
  c_y "   ⚠️ 这串指纹要拿到**手机上**去比对浏览器里看到的证书 —— 那才是核对的意义所在。"
  c_y "      不要用页面自己显示的指纹核对页面; 浏览器看不到完整 SHA-256 时不要输 token。"
}

_rescue_disable(){
  _lock
  systemctl disable --now "$PDG_RESCUE_SERVICE_UNIT" >/dev/null 2>&1
  systemctl disable --now "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1
  systemctl reset-failed "$PDG_RESCUE_SOCKET_UNIT" "$PDG_RESCUE_SERVICE_UNIT" >/dev/null 2>&1
  _rescue_nft_close || c_y "  防火墙放行没能撤掉, 请 pdg rescue status 复查。"
  _rescue_intent_set 0 || { c_y "  ⚠️ 意图未能写入 profile.env —— 升级时可能被当成「从未部署」而重新开启, 请手工复查。"; }
  rm -f "$(_rescue_optout)" 2>/dev/null          # 早期版本的标记文件不再使用
  # 校验: 停用之后不该还有可用入口
  local _left=""
  systemctl is-active "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1 && _left="$_left socket仍active"
  _rescue_nft_has && _left="$_left 防火墙放行仍在"
  if [[ -n "$_left" ]]; then
    c_y "  ⚠️ 停用后仍有残留(${_left# }) —— 请 pdg rescue status 复查, 不要当成已停用。"
    return 1
  fi
  c_g "✅ 救援平面已停用(凭据保留; 再次 pdg rescue enable 即可恢复, 指纹不变)。"
}

# pdg rescue bind <IPv4> —— 设定救援 socket 真正绑的本机地址。
#
# 与来源段是两件事: 来源段管"谁可以连", 这里管"连到哪个地址"。真实网关上后者往往不在前者
# 里面(.200 就是), 所以必须显式配置, 不许从来源段猜。
# 已启用时这是**一笔可回滚的操作**: 渲染新 unit → 生成新候选 → 校验 → 重启 socket → 验证
# 新监听与来源约束, 任一步失败就把 bind / unit / socket / nft 全部退回操作前。
_rescue_set_bind(){
  _lock
  local newbind="${1:-}"
  if [[ -z "$newbind" ]]; then
    echo "用法: pdg rescue bind <IPv4>"
    echo "本机可选地址:"; _rescue_bind_candidates | sed 's/^/  /'
    echo "当前值: $(pdg_rescue_bind 2>/dev/null || echo '(未配置)')"
    return 1
  fi
  if ! pdg_rescue_bind_valid "$newbind"; then
    echo "❌ 不是合法的 IPv4 监听地址: $newbind"
    echo "   只收 IPv4 字面量; 主机名、0.0.0.0、广播与组播一律拒绝 —— 猜错就是把恢复入口开错地方。"
    return 1
  fi
  local old; old="$(pdg_rescue_bind 2>/dev/null || true)"
  if [[ "$old" == "$newbind" ]]; then
    echo "✅ 监听地址已是 $newbind(无变化)"; return 0
  fi
  if ! _rescue_bind_candidates | awk '{print $2}' | grep -qx "$newbind"; then
    c_y "  ⚠️ $newbind 目前不是本机地址 —— FreeBind 允许先绑上, 但地址不回来就没人连得进来。"
  fi
  pdg_rescue_bind_is_global "$newbind" && c_y "  ⚠️ $newbind 是全局可路由地址: 端口会暴露在该地址上, 只靠 nft 来源约束与应用层来源校验兜底。"

  local was_enabled=0
  systemctl is-enabled "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1 && was_enabled=1
  _profile_set "$RESCUE_BIND_KEY" "$newbind" || { echo "❌ 写入 profile.env 失败"; return 1; }

  if (( was_enabled == 0 )); then
    # 停用状态: 只更新配置与候选 unit, **不开端口**
    _rescue_write_units "$newbind" >/dev/null 2>&1 || true
    systemctl daemon-reload >/dev/null 2>&1 || true
    echo "✅ 监听地址已设为 $newbind(当前处于停用状态, 未开放端口; pdg rescue enable 生效)"
    return 0
  fi
  # 启用状态: 整体重做一次, 失败退回
  if _rescue_enable >/dev/null 2>&1 && [[ "$(_rescue_listen_addr)" == "$newbind:$PDG_RESCUE_PORT" ]]; then
    echo "✅ 监听地址已切到 $newbind, socket 正在该地址上监听。"
    return 0
  fi
  c_y "❌ 切换到 $newbind 失败, 回退到 ${old:-未配置}。"
  # 回退不只是把 profile 写回去: 失败之前 unit 与 nft 规则已经指向新地址了, 光改配置会留下
  # 一个"配置说 A、防火墙放行 B、socket 监听 B"的三方不一致 —— 而且 B 是个起不来的地址,
  # 等于把入口悄悄关掉。所以 unit 与防火墙都要按旧值重做一遍。
  if [[ -n "$old" ]]; then
    _profile_set "$RESCUE_BIND_KEY" "$old"
    _rescue_write_units "$old" >/dev/null 2>&1 || true
    systemctl daemon-reload >/dev/null 2>&1 || true
    _rescue_nft_close >/dev/null 2>&1 || true      # 先撤掉指向新地址的那条
    _rescue_nft_open  >/dev/null 2>&1 \
      || c_y "  ⚠️ 防火墙未能退回旧地址, 请跑 sudo pdg rescue status 复查。"
  else
    # 本来就没配过 → 把键抹掉(而不是留一个空值: 空值会被 pdg_rescue_bind 当成"配了"而后
    # 在校验处再失败一次, 报错位置离真正原因更远)
    sed -i "/^${RESCUE_BIND_KEY}=/d" "$PROFILE_ENV" 2>/dev/null || true
  fi
  _rescue_enable >/dev/null 2>&1 || true
  return 1
}

# 盘上的 unit 与当前模板渲染结果不一致时重写(内容相同则一个字节都不动)。
# 返回 0 = 有更新并已重启 socket; 1 = 无需更新/不适用。
_rescue_refresh_units(){
  local bind="${1:-}"; [[ -n "$bind" ]] || return 1
  _rescue_socket_present || return 1                 # 没装过就不是"刷新"的事
  local tmp; tmp="$(_pdg_mktemp_dir)" || return 1
  local dst="$UNIT_DIR" changed=0 u
  UNIT_DIR="$tmp" _rescue_write_units "$bind" >/dev/null 2>&1 || { rm -rf "$tmp"; return 1; }
  for u in "$PDG_RESCUE_SOCKET_UNIT" "$PDG_RESCUE_SERVICE_UNIT"; do
    if ! cmp -s "$tmp/$u" "$dst/$u" 2>/dev/null; then
      cp -f "$tmp/$u" "$dst/$u" && changed=1
    fi
  done
  rm -rf "$tmp"
  (( changed == 1 )) || return 1
  c_g "  救援 unit 已按新模板刷新(硬化项/停止期限等修复会在这里落到已装机器上)"
  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl is-active "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1 \
    && systemctl restart "$PDG_RESCUE_SOCKET_UNIT" >/dev/null 2>&1
  return 0
}

# **真实**在监听的地址(不是 unit 文件里写的那个)。核对切换是否生效必须看这个 ——
# 看文件只能证明"我们写对了", 证明不了"systemd 照做了"。
_rescue_listen_addr(){
  local a; a="$(ss -ltn 2>/dev/null | awk '{print $4}' | grep ":$PDG_RESCUE_PORT\$" | head -1)"
  [[ -n "$a" ]] && { printf '%s' "$a"; return 0; }
  sed -n 's/^ListenStream=//p' "$UNIT_DIR/$PDG_RESCUE_SOCKET_UNIT" 2>/dev/null | tail -1   # 没有 ss 时的兜底
}

_rescue_status(){
  local bind sock svc fp
  bind="$(_rescue_bind_addr || true)"
  sock="$(systemctl is-active "$PDG_RESCUE_SOCKET_UNIT" 2>/dev/null || true)"
  svc="$(systemctl is-active "$PDG_RESCUE_SERVICE_UNIT" 2>/dev/null || true)"
  echo "== 救援平面 =="
  local intent; intent="$(_rescue_intent)"
  case "$intent" in
    1) printf "  %-14s %s\n" "用户意图" "enabled";;
    0) printf "  %-14s %s\n" "用户意图" "disabled(主动停用; 升级不会开回来)";;
    *) # 与 migrate_rescue_plane 同一条判据: 有监听地址、或来源段内恰有一个本机地址, 更新时才会默认启用
       local auto=""; [[ -n "$bind" ]] || auto="$(_rescue_bind_from_cidr 2>/dev/null || true)"
       if [[ -n "$bind" ]] || { [[ -n "$auto" ]] && pdg_rescue_bind_valid "$auto"; }; then
         printf "  %-14s %s\n" "用户意图" "未记录(从未部署过 —— 下次 pdg update 会按默认启用)"
       else
         printf "  %-14s %s\n" "用户意图" "未记录(从未部署过; 定不出监听地址, pdg update 不会启用它)"
       fi;;
  esac
  printf "  %-14s %s\n" "socket unit"  "$(_rescue_socket_present && echo 已安装 || echo 缺失)"
  # is-enabled 失败时**自己也会打印** "disabled", 再 `|| echo disabled` 就成了两行 ——
  # 命令替换把换行原样带进 printf, status 里凭空多出一行孤零零的 disabled。
  local sock_en; sock_en="$(systemctl is-enabled "$PDG_RESCUE_SOCKET_UNIT" 2>/dev/null | head -1)"
  printf "  %-14s %s\n" "socket 状态"  "${sock:-unknown} / ${sock_en:-disabled}"
  # socket activation(Accept=no)下 service 平时就是 inactive: socket 在监听, 有请求才拉起
  # 它。把这种正常状态显示成"服务未运行", 会让人以为救援平面坏了而去反复重启 —— 真正该
  # 报的是 failed(起过并且失败了), 那和"闲着"完全是两回事, 必须分开说。
  case "$svc" in
    active)   printf "  %-14s %s\n" "service 状态" "active(正在服务请求)";;
    failed)   printf "  %-14s %s\n" "service 状态" "❌ failed(上次拉起失败 —— 需要处理; journalctl -u $PDG_RESCUE_SERVICE_UNIT 看原因)";;
    ""|inactive) printf "  %-14s %s\n" "service 状态" "inactive(正常: 待按需拉起, socket 收到连接才启动)";;
    *)        printf "  %-14s %s\n" "service 状态" "$svc";;
  esac
  local cidr_now; cidr_now="$(pdg_internal_cidr 2>/dev/null || echo '(未设)')"
  printf "  %-14s %s\n" "来源段"       "$cidr_now(允许连进来的客户端网段)"
  if [[ -n "$bind" ]]; then
    printf "  %-14s %s\n" "监听地址"   "$bind → https://$bind:$PDG_RESCUE_PORT/"
    if _rescue_bind_candidates | awk '{print $2}' | grep -qx "$bind"; then
      printf "  %-14s %s\n" "地址在本机" "是"
    else
      printf "  %-14s %s\n" "地址在本机" "⚠️ 否(FreeBind 能绑上, 但地址不回来就没人连得进)"
    fi
    if pdg_rescue_bind_is_global "$bind"; then
      printf "  %-14s %s\n" "地址属性"  "⚠️ 全局可路由 —— 端口暴露在该地址上, 靠 nft 来源约束 + 应用层来源校验两层兜底"
    else
      printf "  %-14s %s\n" "地址属性"  "私网/本地(不在公网上)"
    fi
    printf "  %-14s %s\n" "socket 监听" "$(ss -ltn 2>/dev/null | grep -q "$bind:$PDG_RESCUE_PORT" && echo "在 $bind:$PDG_RESCUE_PORT 上" || echo 无)"
  else
    printf "  %-14s %s\n" "监听地址"   "（未配置 —— 不能启用; sudo pdg rescue bind <IPv4>）"
  fi
  printf "  %-14s %s\n" "nft 磁盘规则" "$(_rescue_nft_count_disk 2>/dev/null || printf ?) 条(带 pdg-rescue 标记)"
  printf "  %-14s %s\n" "nft 内核规则" "$(_rescue_nft_count_kernel 2>/dev/null || printf ?) 条"
  printf "  %-14s %s\n" "应用层来源校验" "已启用(只认内核给的 peer 地址, 不看 X-Forwarded-For)"
  if nft list tables 2>/dev/null | grep -q "inet pdgrescue" \
     || grep -q "table inet pdgrescue" /etc/nftables.conf 2>/dev/null; then
    printf "  %-14s %s\n" "遗留独立表"  "⚠️ 检出 inet pdgrescue —— 旧设计残留, 会被 doctor 判冲突; 跑一次 pdg rescue enable/disable 清掉"
  else
    printf "  %-14s %s\n" "遗留独立表"  "无"
  fi
  # 凭据只报"齐不齐"与指纹, **绝不打印 token 或私钥**
  for f in "$PDG_RESCUE_TOKEN" "$PDG_RESCUE_CERT" "$PDG_RESCUE_KEY"; do
    printf "  %-14s %s\n" "$(basename "$f")" "$([[ -s "$f" ]] && echo "在($(stat -c %a "$f" 2>/dev/null))" || echo 缺失)"
  done
  fp="$(python3 /opt/pdg-bot/rescue_cred.py fingerprint 2>/dev/null || true)"
  printf "  %-14s %s\n" "证书指纹" "${fp:-读取失败}"
  printf "  %-14s %s\n" "指纹核对" "把上面这串带到手机上比对浏览器里的证书详情(见 docs/rescue-plane-access.md)"
  # 渲染出来的监听地址与当前内网段是否还对得上 —— detect-cidr 换过段之后它会过期
  local cidr rendered
  cidr="$(pdg_internal_cidr 2>/dev/null || true)"
  rendered="$(sed -n 's/^ListenStream=//p' "$UNIT_DIR/$PDG_RESCUE_SOCKET_UNIT" 2>/dev/null | tail -1)"
  printf "  %-14s %s\n" "渲染监听" "${rendered:-（unit 未安装）}"
  if [[ -n "$rendered" && -n "$bind" ]]; then
    [[ "$rendered" == "$bind:$PDG_RESCUE_PORT" ]] \
      && printf "  %-14s %s\n" "地址一致性" "与当前内网段($cidr)一致" \
      || printf "  %-14s %s\n" "地址一致性" "⚠️ 与当前内网段($cidr)不一致, 建议重跑 pdg rescue enable"
  fi
  if grep -qE 'ListenStream=(0\.0\.0\.0|\[?::\]?):' "$UNIT_DIR/$PDG_RESCUE_SOCKET_UNIT" 2>/dev/null; then
    printf "  %-14s %s\n" "通配监听" "⚠️ 检出通配地址 —— 这是严重问题, 请立刻 pdg rescue disable"
  else
    printf "  %-14s %s\n" "通配监听" "无(只绑内网地址)"
  fi
  # 运行模块是否完整: 缺一个救援页就会有整块能力标成"旧核心不支持"
  local _miss_mods=""
  for f in $PDG_RESCUE_CLOSURE; do
    [[ -f "/opt/pdg-bot/$f" ]] || _miss_mods="$_miss_mods $f"
  done
  printf "  %-14s %s\n" "运行模块" "$([[ -z "$_miss_mods" ]] && echo 完整 || echo "缺:$_miss_mods")"
  return 0
}
