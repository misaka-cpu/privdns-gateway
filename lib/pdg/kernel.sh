# shellcheck shell=bash
# ── pdg kernel: mihomo 内核跟随上游(不随项目发版) ────────────────────────────
# 默认「跟发布」: 内核就是 lib/versions.sh 钉死的那一版, 与以前完全一样。切到「跟上游」之后,
# `pdg kernel upgrade`(bot 的「🧬 内核」页, 或开了自动之后的每日定时)直接从 MetaCubeX/mihomo
# 取最新稳定版换上 —— 换内核不用等项目发一个新版本。
#
# 信任模型比钉值弱, 不要读成比实际更强: 钉值是人看过、CI 跑过 E2E 的; 跟上游时信任锚只剩
# "GitHub Release API 给的 asset digest 与下载物一致", 新内核也没经过 E2E。所以换核这一步
# 补上本机能做的四道门: 版本护栏(稳定版 / 不低于钉值 / 不跨大版本)、取件核对(digest 必须
# 有且一致 / ELF 架构 / 自报版本精确相等)、换上之前在隔离网络里试一遍手机代理那种连接
# (过不了、或这项没做成都不换)、换核前后体检对照(变差就换回旧核)。
# 换回发布钉值(pdg update / revert)不跑第三道: 钉值在 CI 里用真内核验过同一件事, 退路上不多设一道坎。
# 判定与本机记录都在 kernelfollow.py —— doctor 与 pdg update 认的是同一份, 这里只编排。

_kf(){   # 跑 kernelfollow.py 的子命令。找不到模块 = 失败, 不当作"没开跟随"
  local m
  m="$(_pdg_module kernelfollow.py)" || { echo "❌ 找不到 kernelfollow.py(内核跟随模块缺失)"; return 1; }
  python3 "$m" "$@"
}

_kernel_arch(){ local a; a=$(dpkg --print-architecture 2>/dev/null); [[ "$a" == arm64 ]] || a=amd64; echo "$a"; }

# 已装的 mihomo 此刻"被认可"成哪个版本, 输出 "版本|来源":
#   等于发布钉值(内容 + 自报版本)→ 钉值版本|pin; 跟上游且就是本机记录那一份 → 记录版本|upstream;
#   都不是 → |unknown。内容对不上的文件不执行, 所以这时不拿它的自报版本当"已是某版"。
_kernel_installed(){
  local arch="$1" pin="$2" bin="$3" v
  if pdg_mihomo_binary_ok "$arch" "$pin" "$bin"; then echo "$pin|pin"; return 0; fi
  if v="$(_kf accept --pin "$pin" --bin "$bin" 2>/dev/null)"; then echo "$v|upstream"; return 0; fi
  echo "|unknown"
}

# _kernel_install <目标版本> <归档 URL> <上游归档 sha256>: 换上一个上游稳定版。
#   0 = 已换上、体检与换核前一致、记录已写; 1 = 没换成(现有内核没动, 或已还原)。
#   原因写进 KF_WHY; KF_KIND 分两类(给"失败过就不自动重试"用, 见 kernelfollow.note):
#     fail  = 这一版本身的问题(摘要不符 / 不是本机架构 / 自报版本不对 / 手机代理那种连接过不了 / 换核校验没过 / 体检变差 / 没有可对照的体检);
#     error = 这一次没做成、与版本无关(建不出临时目录 / 下载失败 / 手机代理那种连接的检查没做成 / 体检采不到 / 备份失败 / 记录没写成)。
#   KF_TOUCHED=1 = 现网内核已经动过(哪怕后来还原了), 这种每次都要通知, 不参加「同样的原因只说一次」。
KF_WHY=""; KF_KIND=""; KF_TOUCHED=0
_kernel_install(){
  local ver="$1" url="$2" asha="$3" arch bindir tmp crc out stash bak="" bsha="" i reg="" regressed=1 nsha
  arch="$(_kernel_arch)"; bindir="$(_core_bindir)"; KF_WHY=""; KF_KIND=error; KF_TOUCHED=0
  if ! tmp="$(_pdg_mktemp_dir)"; then
    KF_WHY="建不出临时目录"; c_y "  $KF_WHY → 未取件, 现有内核一字节未动"; return 1
  fi
  c_g "换 mihomo 内核 → $ver(上游稳定版)…"
  curl -fsSL --proto '=https' --connect-timeout "$PDG_CORE_CONNECT_TIMEOUT" --max-time "$PDG_CORE_MAX_TIME" \
    "$url" -o "$tmp/m.gz"
  crc=$?
  if [[ "$crc" != 0 ]]; then
    _core_dl_reason "$crc" "mihomo $ver ($arch)"; KF_WHY="下载失败(curl 退出码 $crc)"; rm -rf "$tmp"; return 1
  fi
  KF_KIND=fail
  if ! pdg_verify_sha256 "$tmp/m.gz" "$asha" "mihomo $ver 归档 ($arch)"; then
    KF_WHY="下载物与上游的归档摘要不符"; c_y "  $KF_WHY → 拒绝换核, 现有内核一字节未动"; rm -rf "$tmp"; return 1
  fi
  if ! gunzip -c "$tmp/m.gz" > "$tmp/mihomo" 2>/dev/null || [[ ! -s "$tmp/mihomo" ]]; then
    KF_WHY="解压失败或产物为空"; c_y "  $KF_WHY"; rm -rf "$tmp"; return 1
  fi
  chmod 755 "$tmp/mihomo" 2>/dev/null || true
  # 落盘之前先证内容: 上游那一版没有二进制钉值可比, 至少核对它是本机架构的 64 位 ELF。
  if ! out="$(_kf elf --arch "$arch" "$tmp/mihomo")"; then
    KF_WHY="解压产物不是 $arch 可执行文件($out)"; c_y "  $KF_WHY → 拒绝换核"; rm -rf "$tmp"; return 1
  fi
  # 内容核过之后才执行它读版本; 自报版本必须**精确**等于目标(不经管道取退出码)。
  if ! out="$("$tmp/mihomo" -v 2>/dev/null)"; then
    KF_WHY="新内核 -v 退出码非零"; c_y "  $KF_WHY → 拒绝换核"; rm -rf "$tmp"; return 1
  fi
  out="${out%%$'\n'*}"
  if ! [[ "$out" =~ v?([0-9]+\.[0-9]+\.[0-9]+) && "v${BASH_REMATCH[1]}" == "$ver" ]]; then
    KF_WHY="新内核自报的版本不是 $ver"; c_y "  $KF_WHY → 拒绝换核"; rm -rf "$tmp"; return 1
  fi
  # 手机代理那种连接: 换上之前先在隔离的网络里拿新内核跑一次(kernelfollow.phonecheck), 现网一点不碰。
  # 下面的 -t / 重启稳定 / 体检都不走「目标是网关自己、域名靠嗅探」这条路, 上游改了嗅探它们看不出来。
  # 没做成(建不出命名空间等)也不换 —— 没验过不等于没问题。
  echo "  先在隔离环境里试一遍手机代理那种连接(几秒)…"
  out="$(_kf phonecheck --new "$tmp/mihomo" --old "$bindir/mihomo" --cfg "${PDG_MIHOMO_CFG:-/etc/mihomo/config.yaml}")"; crc=$?
  case "$crc" in
    0) c_g "  $out";;
    3) KF_WHY="$out"; c_y "  $KF_WHY → 拒绝换核, 现有内核一字节未动"; rm -rf "$tmp"; return 1;;
    *) KF_KIND=error; KF_WHY="手机代理那种连接的检查没做成: ${out:-没有输出}"
       c_y "  $KF_WHY → 不换, 现有内核一字节未动"; rm -rf "$tmp"; return 1;;
  esac
  # 体检前像必须在换核**之前**采。换完再采, 采到的已经是新核的结果, 对照永远相等。
  if ! _kf health > "$tmp/h0.json" 2>/dev/null; then
    KF_KIND=error; KF_WHY="换核前的体检采不到"; c_y "  $KF_WHY → 不换(没有前像就无从判断换完是不是变差了)"; rm -rf "$tmp"; return 1
  fi
  # 前像里一项 ok 都没有, 对照就永远找不到退步 —— 那不是"体检通过", 是没体检。不换。
  if ! out="$(_kf baseline "$tmp/h0.json")"; then
    KF_WHY="$out"; c_y "  $KF_WHY → 不换(换上去也验不出它好不好)"; rm -rf "$tmp"; return 1
  fi
  # _core_swap_verify 负责备份 / 配置校验 / 重启 / 稳定 / 监听对照, 任一步不过就还原。它成功时会
  # 删掉自己那份备份, 而体检在它之后 —— 所以另备一份旧核, 体检不过时用它还原。
  if ! stash="$(_core_stash_kernel mihomo "$bindir")"; then
    KF_KIND=error; KF_WHY="备份现有内核失败"; c_y "  $KF_WHY → 中止换核(不在无法回退的前提下装新内核)"; rm -rf "$tmp"; return 1
  fi
  IFS='|' read -r bak bsha <<<"$stash"
  KF_TOUCHED=1
  if ! _core_swap_verify mihomo "$tmp/mihomo" "$bindir" "$ver"; then
    KF_WHY="换核校验没过(已还原旧核)"; [[ -n "$bak" ]] && rm -f "$bak"; rm -rf "$tmp"; return 1
  fi
  # 换核后体检: 有界重试。出口刚起来时头一两次延迟测试可能还没就绪, 一次就判"变差"会把好内核换回去。
  for ((i = 0; i < 4; i++)); do
    sleep 4
    _kf health > "$tmp/h1.json" 2>/dev/null || { reg="换核后的体检采不到"; continue; }
    if reg="$(_kf compare "$tmp/h0.json" "$tmp/h1.json")"; then regressed=0; break; fi
  done
  # 记下"现在装着的是哪一份"(带上游 asset digest)。没有这条记录, 这一份就不被任何人认 ——
  # doctor 报红、pdg update 换回钉值 —— 所以记不上就换回旧核。
  nsha="$(_pdg_sha "$bindir/mihomo")"
  if (( regressed == 0 )) \
     && ! _kf record --version "$ver" --sha "$nsha" --source upstream --archive-digest "sha256:$asha" >/dev/null; then
    regressed=1; reg="本机跟随记录没写成"; KF_KIND=error
  fi
  if (( regressed )); then
    KF_WHY="换核后不如换核前: ${reg:-体检采不到}"
    c_y "  $KF_WHY → 换回旧核"
    if ! _core_restore_prev mihomo "$bindir" "$bak" "$bsha"; then
      KF_WHY="$KF_WHY; ⚠️ 旧核回退未达标"; c_y "  ⚠️ 旧版内核回退未达标, 请立即 sudo pdg doctor"
    fi
    rm -rf "$tmp"; return 1
  fi
  [[ -n "$bak" ]] && rm -f "$bak"
  rm -rf "$tmp"
  KF_KIND=""
  c_g "  → mihomo $ver 已换上, 体检与换核前一致"
}

# 带 --notify 的后台任务(bot 点的、定时任务调的)只有 Telegram 这一个出口能告诉用户结果。
# 每条出口都经 _kernel_note 发一次; 没发出去就退出(拿不到锁时 _lock 直接 exit、或中途意外退出)
# 由 EXIT trap 补一条, 免得 bot 说了"结果会单独发消息"之后什么都等不到。
KF_NOTIFY=0; KF_NOTIFIED=0; KF_VIA=cli
_kernel_note(){   # $1=ok|fail|error|skip|- $2=版本 $3=原因 $4=给 Telegram 的话("-" = 不记 last)
  [[ "$1" != - ]] && { _kf note --result "$1" --version "$2" --why "${3:-}" >/dev/null 2>&1 || true; }
  if [[ "$KF_NOTIFY" == 1 && -n "${4:-}" ]]; then
    _kf notify "$4" >/dev/null 2>&1; KF_NOTIFIED=1
  fi
  return 0
}
# 每日自动「没做成」(error)明天还会再试, 所以一直做不成的机器天天走到这里。没碰过现网内核的,
# 同一版同一种原因只发一次(kernelfollow.note_tell)。模块没认这个子命令或记录写不进 → 照旧每次都发。
_kernel_note_auto_error(){   # $1=版本 $2=原因 $3=给 Telegram 的话
  local r
  if [[ "$KF_VIA" == auto && "$KF_NOTIFY" == 1 && "$KF_TOUCHED" == 0 ]] \
     && r="$(_kf note-tell --version "$1" --why "$2" "$3 每天会再试一次, 同样的原因不再通知; 一直换不上的话可以改回「跟发布」。" 2>/dev/null)"; then
    KF_NOTIFIED=1
    [[ "$r" != quiet ]] || echo "  同一版同样的原因已经通知过, 这次不再发 Telegram"
    return 0
  fi
  _kernel_note error "$1" "$2" "$3"
}
_kernel_exit_notify(){
  [[ "$KF_NOTIFY" == 1 && "$KF_NOTIFIED" != 1 ]] || return 0
  _kf notify "⚠️ <b>$(_kernel_host)</b> 内核任务没有做完: 已有别的 pdg 操作在运行, 或中途退出了 —— 内核没有动。稍后再试。" >/dev/null 2>&1
}

_kernel_host(){ hostname -s 2>/dev/null || echo 网关; }

# 内核那几条机读事件(kernel.switch / revert / tick / mode / auto, 见 docs/events.md), 统一带上 via:
#   cli = 不带 --notify 直接调的(终端里敲的, 也包括 bot 同步调的 mode / auto);
#   notify = 带 --notify 的后台任务(实际上只有 bot 这么起); auto = 每日定时 tick 换的。
_kernel_ev(){ local op="$1" res="$2"; shift 2; _pdg_event "kernel.$op" "result=$res" "via=${KF_VIA:-cli}" "$@"; }

# pdg kernel upgrade [vX.Y.Z] [--notify]: 跟上游模式下换到上游最新稳定版(或指定的那一版)。
_kernel_upgrade(){
  local want="" a mode arch pin bin inst rel tag url asha g grc prev h
  for a in "$@"; do
    case "$a" in
      --notify) KF_NOTIFY=1;;
      v[0-9]*)  want="$a";;
      *) echo "未知参数: $a"; return 2;;
    esac
  done
  h="<b>$(_kernel_host)</b>"
  mode="$(_kf state --get mode)" || {
    echo "$mode"; _kernel_ev switch error to="$want" why="内核跟随记录读不出:${mode#❌ }"
    _kernel_note - "" "" "❌ $h 内核跟随记录读不出: ${mode#❌ }"; return 1; }
  if [[ "$mode" != upstream ]]; then
    echo "现在是「跟发布」: 内核随项目发版走, 由 sudo pdg update 收敛到钉值。"
    echo "要直接跟上游, 先 sudo pdg kernel mode upstream"
    _kernel_ev switch skip to="$want" why="现在是跟发布"
    _kernel_note - "" "" "ℹ️ $h 现在是「跟发布」, 没有换内核。"; return 1
  fi
  # shellcheck source=/dev/null
  source "$REPO_DIR/lib/versions.sh" 2>/dev/null \
    || { echo "❌ 读不到 versions.sh, 无从确认发布钉值"; _kernel_ev switch error to="$want" why="读不到versions.sh"
         _kernel_note - "" "" "❌ $h 读不到 versions.sh, 没有换内核。"; return 1; }
  arch="$(_kernel_arch)"; pin="$MIHOMO_VER"; bin="$(_core_bindir)/mihomo"
  IFS='|' read -r inst _ <<<"$(_kernel_installed "$arch" "$pin" "$bin")"
  prev="${inst:-未知}"
  local targs=(release --arch "$arch"); [[ -n "$want" ]] && targs+=(--tag "$want")
  if ! rel="$(_kf "${targs[@]}")"; then
    # 查不到上游(网络 / API / 应答不合规)记 error: 与某一版好不好无关, 自动明天照样会再查。
    echo "$rel"; _kernel_ev switch error from="$prev" to="$want" why="${rel#❌ }"
    _kernel_note_auto_error "$want" "${rel#❌ }" "❌ $h 换 mihomo 内核没做成: ${rel#❌ }。"
    return 1
  fi
  IFS=$'\t' read -r tag _ url asha _ <<<"$rel"
  g="$(_kf guard --pin "$pin" --target "$tag" --installed "$inst")"; grc=$?
  case "$grc" in
    0) ;;
    3) echo "已是 $tag, 无需换核"; _kernel_ev switch noop from="$prev" to="$tag"
       _kernel_note - "" "" "ℹ️ $h mihomo 已是上游最新稳定版 $tag, 没有换。"; return 0;;
    *) echo "不换: $g"; _kernel_ev switch skip from="$prev" to="$tag" why="$g"
       _kernel_note skip "$tag" "$g" "ℹ️ $h 没换 mihomo 内核: $g"; return 1;;
  esac
  if _kernel_install "$tag" "$url" "$asha"; then
    _kernel_ev switch ok from="$prev" to="$tag"
    _kernel_note ok "$tag" "" "✅ $h mihomo 内核已换到 $tag(上一版 $prev), 体检与换核前一致。"
    return 0
  fi
  _kernel_ev switch "${KF_KIND:-fail}" from="$prev" to="$tag" why="$KF_WHY"
  local say="❌ $h 换 mihomo 内核到 $tag 没成: $KF_WHY。现在跑的仍是 $prev。"
  if [[ "$KF_KIND" == error ]]; then _kernel_note_auto_error "$tag" "$KF_WHY" "$say"
  else _kernel_note "${KF_KIND:-fail}" "$tag" "$KF_WHY" "$say"; fi
  return 1
}

# pdg kernel revert [--notify]: 改回「跟发布」并换回发布钉值那一版。
# 先改模式再换: 换回之后若还留在跟上游, 每日自动会在第二天把它换回上游最新 —— 用户明确要回钉死版,
# 自动就不该替他再换回去。换回本身走 _update_core_binary(与 pdg update 同一条钉值换核链)。
_kernel_revert(){
  local a h mode ok=0
  for a in "$@"; do
    case "$a" in --notify) KF_NOTIFY=1;; *) echo "未知参数: $a"; return 2;; esac
  done
  h="<b>$(_kernel_host)</b>"
  mode="$(_kf state --get mode)" || {
    echo "$mode"; _kernel_ev revert error why="内核跟随记录读不出:${mode#❌ }"
    _kernel_note - "" "" "❌ $h 内核跟随记录读不出: ${mode#❌ }"; return 1; }
  # 只在确实是跟上游时才改模式: 没用过这个功能的机器(没有 kernel.json)不因一次 revert 多出一份记录。
  if [[ "$mode" == upstream ]]; then
    if ! _kf set-mode pinned; then
      _kernel_ev revert error why="改回跟发布没成"
      _kernel_note - "" "" "❌ $h 改回「跟发布」没成(内核跟随记录写不进), 内核没有动。"; return 1
    fi
    echo "已改成「跟发布」(自动一并关闭)。"
  fi
  # shellcheck source=/dev/null
  source "$REPO_DIR/lib/versions.sh" 2>/dev/null \
    || { echo "❌ 读不到 versions.sh, 无从确认发布钉值"; _kernel_ev revert error why="读不到versions.sh"
         _kernel_note - "" "" "❌ $h 读不到 versions.sh, 没有换回钉死版。"; return 1; }
  if pdg_mihomo_binary_ok "$(_kernel_arch)" "$MIHOMO_VER" "$(_core_bindir)/mihomo"; then
    echo "已是发布钉值 $MIHOMO_VER, 无需换回"; _kernel_ev revert noop to="$MIHOMO_VER"
    _kernel_note ok "$MIHOMO_VER" "改回跟发布" "✅ $h 已改回「跟发布」, 内核本来就是发布钉值 $MIHOMO_VER。"; return 0
  fi
  _update_core_binary && ok=1
  if (( ok )); then
    _kernel_ev revert ok to="$MIHOMO_VER"
    _kernel_note ok "$MIHOMO_VER" "改回跟发布" "✅ $h 已改回「跟发布」, mihomo 内核换回发布钉值 $MIHOMO_VER。"; return 0
  fi
  _kernel_ev revert error to="$MIHOMO_VER" why="换回钉死版没成"
  _kernel_note error "$MIHOMO_VER" "换回钉死版没成" \
    "❌ $h 已改回「跟发布」, 但换回钉死版 $MIHOMO_VER 没成(见 sudo pdg kernel status)。下次 sudo pdg update 会再换。"
  return 1
}

# pdg kernel tick: 每日定时(scheduled-update.sh)调。只有「跟上游 + 自动」才动; 上游发布满
# AUTO_WAIT_DAYS 天才换; 同一版自动换失败过就不再自动重试(否则每天失败一次、通知一次)。
_kernel_tick(){
  local mode auto arch pin inst rel tag pub g grc
  KF_VIA=auto
  mode="$(_kf state --get mode 2>/dev/null)" || {
    echo "内核跟随记录读不出, 跳过自动检查: $mode"; _kernel_ev tick error why="内核跟随记录读不出"; return 1; }
  auto="$(_kf state --get auto 2>/dev/null)"
  [[ "$mode" == upstream && "$auto" == on ]] || { _kernel_ev tick off mode="$mode" auto="$auto"; return 0; }
  _lock
  # shellcheck source=/dev/null
  source "$REPO_DIR/lib/versions.sh" 2>/dev/null || { echo "❌ 读不到 versions.sh"; _kernel_ev tick error why="读不到versions.sh"; return 1; }
  arch="$(_kernel_arch)"; pin="$MIHOMO_VER"
  IFS='|' read -r inst _ <<<"$(_kernel_installed "$arch" "$pin" "$(_core_bindir)/mihomo")"
  rel="$(_kf release --arch "$arch")" || { echo "自动检查: $rel(明天再看)"; _kernel_ev tick error why="${rel#❌ }"; return 1; }
  IFS=$'\t' read -r tag _ _ _ pub <<<"$rel"
  g="$(_kf guard --pin "$pin" --target "$tag" --installed "$inst")"; grc=$?
  case "$grc" in
    0) ;;
    3) echo "自动检查: 已是上游最新稳定版 $tag"; _kernel_ev tick latest target="$tag"; return 0;;
    *) echo "自动检查: 不换 —— $g"; _kernel_ev tick skip target="$tag" why="$g"; return 0;;
  esac
  if ! _kf due --published-at "$pub" >/dev/null; then
    echo "自动检查: 上游 $tag 发布于 $pub, 还没满等待期, 之后再换"; _kernel_ev tick wait target="$tag" published="$pub"; return 0
  fi
  if _kf last-failed --version "$tag" >/dev/null; then
    echo "自动检查: 上次自动换 $tag 失败过, 不再自动重试(手动: sudo pdg kernel upgrade $tag)"
    _kernel_ev tick held target="$tag"; return 0
  fi
  _kernel_ev tick due target="$tag" published="$pub"
  _kernel_upgrade "$tag" --notify
}

_kernel_status(){
  local online=0 kv=0 a arch pin inst src
  for a in "$@"; do
    case "$a" in --online) online=1;; --kv) kv=1;; *) echo "未知参数: $a"; return 2;; esac
  done
  # shellcheck source=/dev/null
  source "$REPO_DIR/lib/versions.sh" 2>/dev/null || { echo "❌ 读不到 versions.sh"; return 1; }
  arch="$(_kernel_arch)"; pin="$MIHOMO_VER"
  IFS='|' read -r inst src <<<"$(_kernel_installed "$arch" "$pin" "$(_core_bindir)/mihomo")"
  local sargs=(status --pin "$pin" --installed "$inst" --source "$src")
  (( online )) && sargs+=(--online --arch "$arch")
  (( kv )) && sargs+=(--kv)
  _kf "${sargs[@]}"
}

cmd_kernel(){
  need_root kernel
  local sub="${1:-status}"
  shift || true
  case "$sub" in
    status)  _kernel_status "$@";;
    mode)
      _lock
      _kf set-mode "${1:-}" || { _kernel_ev mode fail to="${1:-}"; return 1; }
      _kernel_ev mode ok to="${1:-}"
      if [[ "${1:-}" == upstream ]]; then
        echo "已改成「跟上游」。sudo pdg kernel upgrade 换到上游最新稳定版; sudo pdg kernel auto on 打开每日自动。"
      else
        echo "已改成「跟发布」(自动一并关闭)。现在装着的若不是发布钉值, sudo pdg kernel revert 立刻换回,"
        echo "不换的话下次 sudo pdg update 也会把它收敛回钉值。"
      fi;;
    auto)
      _lock
      _kf set-auto "${1:-}" || { _kernel_ev auto fail to="${1:-}"; return 1; }
      _kernel_ev auto ok to="${1:-}"
      echo "自动换核: ${1:-}(上游稳定版发布满 3 天后, 由每日定时任务换上并发 Telegram 通知)";;
    upgrade|revert)
      # 后台任务(--notify)在取锁**之前**挂上补发: 拿不到锁时 _lock 直接 exit, 那一刻也要有一条消息。
      [[ " $* " == *" --notify "* ]] && { KF_NOTIFY=1; KF_VIA=notify; trap _kernel_exit_notify EXIT; }
      _lock
      if [[ "$sub" == upgrade ]]; then _kernel_upgrade "$@"; else _kernel_revert "$@"; fi;;
    tick)    _kernel_tick;;
    *) echo "用法: pdg kernel [status [--online] [--kv]|mode <pinned|upstream>|auto <on|off>|upgrade [vX.Y.Z] [--notify]|revert [--notify]|tick]"
       return 2;;
  esac
}
