# shellcheck shell=bash
# iOS 生命周期的只读子命令。这几个**不开**临时下载端口 —— 它们只是看记录。
# (取回上一版要把文件送到手机上, 因此不在这里, 见 cmd_ios_previous。)
cmd_ios_state(){
  need_root ios
  ic_gate || return 1
  local st; st="$(_pdg_module iosstate.py)" || { echo "❌ 找不到 iosstate.py, 先跑 pdg update"; return 1; }
  local sub="${1:-status}"; shift || true
  case "$sub" in
    status)
      local HOST IP
      HOST="$(_ios_dot_host)"; IP="$(_ios_server_ip)"
      if [[ -n "$HOST" && -n "$IP" ]]; then
        python3 "$st" status --dot-host "$HOST" --server-ip "$IP" --template "$IOS_TMPL"
      else
        # 读不到当前网关配置就只报记录, 不硬猜一个判定结果。
        echo "⚠️ 读不到当前 DoT 主机名 / 网关地址, 只显示已生成的记录:"
        python3 "$st" status
      fi;;
    diff|ack|recover) python3 "$st" "$sub";;
    repair)
      # 按记录逐字节复原 current。以前这里要带上 WLOC 配置与 CA(那一版用的根证书指纹对不上
      # 就复原不了); WLOC 已退役, 描述文件不再携带根证书, 那两个参数也随之作废。
      python3 "$st" repair --template "$IOS_TMPL"
      ;;
    *) echo "用法: pdg ios {status|diff|previous|ack|recover|repair}"; return 2;;
  esac
}

IOS_TMPL=/opt/pdg-bot/pdg-dot.mobileconfig.tmpl

_ios_dot_host(){
  local CERT=/etc/mosdns/certs/fullchain.pem
  [[ -f /etc/dnsdist/certs/fullchain.pem ]] && CERT=/etc/dnsdist/certs/fullchain.pem
  openssl x509 -in "$CERT" -noout -subject 2>/dev/null \
    | grep -oE 'CN *= *[A-Za-z0-9.*-]+' | sed 's/.*= *//'
}

_ios_server_ip(){
  local ip
  ip=$(grep -oE '"[0-9.]+/32"' /etc/sing-box/config.json 2>/dev/null | tr -d '"' \
       | grep -v '^127' | head -1 | cut -d/ -f1)
  [[ -n "$ip" ]] || ip=$(curl -fsSL --max-time 6 https://api.ipify.org)
  printf '%s' "$ip"
}

_ios_internal_cidr(){
  grep -oE 'ip saddr [0-9./]+' /etc/nftables.conf 2>/dev/null | head -1 | awk '{print $3}'
}

# 临时放行的标记。与救援平面同一套口径: **认标记, 不认端口** —— 用户完全可能自己写过一条
# 同端口放行, 那是他的规则, 撤我们自己的东西不能把他的一起撤了。带标记还多一层好处:
# 上一次没收干净的残留, 下一次进来时能被认出来并顺手带走。
IOS_OFFER_MARK="pdg-ios-offer"

# 会话锁。这条通道最长活 600 秒, 期间**不能占着全局 _lock** —— 菜单进程可能还在跑, 拿全局
# 锁会把不相干的运维动作一起挡住十分钟。所以单开一把只保护这条通道的非阻塞锁。
# 它解决的是一个真问题: 标记与端口都是固定的, 没有锁的话第二次调用的入场清理会把第一条
# **正在服务**的规则删掉, 而第一条毫不知情, 继续对着一个已经不通的链接等回车。
IOS_OFFER_LOCK="${PDG_IOS_OFFER_LOCKFILE:-/run/privdns-gateway-ios-offer.lock}"

# 运行期所有权记录。SIGKILL 是唯一兜不住的路径 —— 收尾一行都不会跑, 端口和临时目录会被
# 孤儿一直占到 600 秒超时, 期间谁也开不了新通道, 而现场看不出任何原因。
# 留下**可核对身份**的凭据, 下一次会话才敢去收它。只记 PID 不行: PID 会被复用, 照着杀有
# 可能打死一个毫不相干的新进程。
IOS_OFFER_STATE="${PDG_IOS_OFFER_STATEFILE:-/run/privdns-gateway-ios-offer.state}"

# 会话目录的固定安全父目录。**不再用 mktemp -d 各自建一个**: 以前调用方有自己的 staging、
# 通道有自己的 WWW, 两个目录只有一个进了所有权记录 —— 被强杀之后, 后继会话按记录收掉了
# 一个, 另一个里那份同样带 DoT 主机名与根证书的描述文件没人认领, 而报告是 rc=0。
# 现在一轮只有一个目录, 归属由目录自身携带的凭据证明, 而不是靠"进程还活着"。
IOS_OFFER_ROOT="${PDG_IOS_OFFER_ROOT:-/run/privdns-gateway-ios}"
IOS_OFFER_SENTINEL=".pdg-offer-session"

# 服务进程把自己的身份写在**会话目录里**, 而不是只写进运行期记录。原因是记录要等 HTTP 起来
# 之后才落盘, 而目录在那之前很久就存在了 —— 强杀正好落在那段真空里的话, 盘上有一个带凭据的
# 目录、一个还在服务的进程, 却没有任何记录可依。凭据跟着目录走, 这段真空就没有了。
IOS_OFFER_PIDFILE=".pdg-offer-pid"

# 描述文件生成器的身份凭据。生成器由调用方启动、可能活得比一次回收更久 —— 它落笔时
# atomic_write 会把父目录一起重建, 于是"删完目录就报成功"会在盘上留下一个没有 sentinel
# 的目录, 下一次会话据此拒绝启动。凭据让后继会话能认出它并先停住它。
IOS_OFFER_GENFILE=".pdg-offer-gen"

# 目录归不归本功能所有 —— **不依赖任何进程还活着**。HTTP 自己的 600 秒超时一到, PID 就没了,
# 那时若还只认 PID, 目录就永远没人敢删。六条全过才算数:
#   在固定安全父目录之下 / 本身不是符号链接 / 是目录 / 属主是自己 / 权限恰好 0700 /
#   里面带着 mode 0600 的会话凭据且内容与记录里的 session id 逐字相等, 且除凭据外只有描述文件。
_ios_offer_dir_ok(){
  local dir="$1" sid="$2" real root_real ent
  [[ -n "$dir" && -n "$sid" ]] || return 1
  [[ -L "$dir" ]] && return 1
  [[ -d "$dir" ]] || return 1
  root_real="$(readlink -f "$IOS_OFFER_ROOT" 2>/dev/null)" || return 1
  real="$(readlink -f "$dir" 2>/dev/null)" || return 1
  [[ -n "$root_real" && "$real" == "$root_real"/* ]] || return 1
  [[ -O "$dir" ]] || return 1
  [[ "$(stat -c %a "$dir" 2>/dev/null)" == 700 ]] || return 1
  [[ -f "$dir/$IOS_OFFER_SENTINEL" && ! -L "$dir/$IOS_OFFER_SENTINEL" ]] || return 1
  [[ "$(stat -c %a "$dir/$IOS_OFFER_SENTINEL" 2>/dev/null)" == 600 ]] || return 1
  [[ "$(cat "$dir/$IOS_OFFER_SENTINEL" 2>/dev/null)" == "$sid" ]] || return 1
  # 允许内容集合: 两份凭据 + 描述文件。多出任何别的东西就不是我们建的那个目录。
  # 枚举不完整时返回 **2**(与"不是我们的"区分开)—— 没看全就不能说"里面没有别的东西"。
  local listing
  listing="$(_ios_offer_list "$dir")" || return 2
  if [[ -n "$listing" ]]; then
    while IFS= read -r ent; do
      [[ -z "$ent" ]] && continue
      ent="$(basename "$ent")"
      [[ "$ent" == "$IOS_OFFER_SENTINEL" ]] && continue
      [[ "$ent" == "$IOS_OFFER_PIDFILE" ]] && continue
      [[ "$ent" == "$IOS_OFFER_GENFILE" ]] && continue
      [[ "$ent" == *.mobileconfig ]] && continue
      return 1
    done <<<"$listing"
  fi
  return 0
}

# 枚举一个目录的直接子项, 并把**枚举是否完成**如实带回调用方。
# 以前两处扫描都是 `find … 2>/dev/null` 直接灌进 while: find 的退出码被丢掉, 循环跑完就
# 当扫描成功 —— 于是"不曾看到"等同于"不存在", 而据此删东西是最坏的一种。
# 约定: stdout 逐行给出路径; 返回 0 表示枚举完整, 非零表示不完整(此时可能已有部分条目)。
_ios_offer_list(){
  local out rc
  out="$(find "$1" -mindepth 1 -maxdepth 1 -print 2>/dev/null)"; rc=$?
  [[ -n "$out" ]] && printf '%s\n' "$out"
  return "$rc"
}

# 判定一份进程凭据此刻的状态。**"没认出来"不等于"已经退出"**: 记录损坏、读不出、
# starttime 读不到、cwd 不符 —— 没有一种能证明那个进程已经不在了, 而上一版把它们和
# "确实退出了"共用一个非零返回, 调用方据此照删。
# stdout 四选一: absent(没有凭据) / gone(确认已退出) / "alive <pid>" / "unknown <原因>"
# 第二个参数是期望的 cwd; 留空则不校验 cwd(生成器不在会话目录里跑, 它的身份靠 pid+starttime)。
_ios_offer_proc_state(){
  local f="$1" want_cwd="${2:-}" pid start now cwd
  [[ -e "$f" || -L "$f" ]] || { echo absent; return 0; }
  [[ -f "$f" && ! -L "$f" && -r "$f" ]] || { echo "unknown 凭据不是可读的普通文件"; return 0; }
  pid="$(sed -n 's/^pid=//p'     "$f" 2>/dev/null | head -1)"
  start="$(sed -n 's/^start=//p' "$f" 2>/dev/null | head -1)"
  if [[ ! "$pid" =~ ^[0-9]+$ || ! "$start" =~ ^[0-9]+$ ]]; then
    echo "unknown 凭据内容损坏或尚未登记"; return 0
  fi
  [[ -d "/proc/$pid" ]] || { echo gone; return 0; }
  now="$(_ios_offer_starttime "$pid")"
  [[ -n "$now" ]] || { echo "unknown 读不到 pid $pid 的 starttime"; return 0; }
  # starttime 对不上, 从外面看有两种可能: pid 被复用(原进程确已退出), 或者这份凭据本身
  # 就是错的/过期的。两者产生**完全相同的观测**, 分不开就不能当成"已经退出"去删东西 ——
  # 归到 unknown, 由人工确认。只有 /proc/<pid> 根本不在, 才是可证明的"已退出"。
  [[ "$now" == "$start" ]] || { echo "unknown pid $pid 的 starttime 与凭据不符"; return 0; }
  if [[ -n "$want_cwd" ]]; then
    cwd="$(readlink -f "/proc/$pid/cwd" 2>/dev/null)"
    [[ -n "$cwd" ]] || { echo "unknown 读不到 pid $pid 的 cwd"; return 0; }
    [[ "$cwd" == "$(readlink -f "$want_cwd" 2>/dev/null)" ]] \
      || { echo "unknown pid $pid 的 cwd 与会话目录不符"; return 0; }
  fi
  echo "alive $pid"
  return 0
}

# 进程是否已经不在: 不存在, 或者已经是僵尸(退出了、只等回收)。
# 单用 `kill -0` 判不出来 —— 它对僵尸仍然成功, 于是"停没停掉"永远得不到答案。
# 三态, 不是布尔: 0 = 确证已退出(/proc 不在, 或已成僵尸只等回收); 1 = 确证仍在; 2 = 读
# 不到, 判不了。**读失败不算已退出** —— 上一版 `cat … || return 0` 把"读不到"当成"走了",
# 调用方据此去 wait、去删目录, 而进程其实还在往会话目录里写。这与 _ios_offer_proc_state
# 那边"未知不得冒充确定"是同一条原则, 两处不能各执一词。
_ios_offer_proc_dead(){
  local st
  [[ -d "/proc/$1" ]] || return 0
  if ! st="$(cat "/proc/$1/stat" 2>/dev/null)"; then
    # 读失败之后 /proc/<pid> 也不见了 —— 那是读的过程中它真的退出了, 可以判成已退出;
    # 目录还在却读不到, 才是"不知道"。
    [[ -d "/proc/$1" ]] || return 0
    return 2
  fi
  st="${st##*) }"
  [[ "${st%% *}" == Z ]]
}

# 停一个**本 shell 的直接子进程**, 并把它回收掉。与 _ios_offer_stop_pid 的区别只在僵尸:
# 子进程退出后要经 wait 收尸才会从 /proc 消失, 中间那段时间 kill -0 照样成功。
# 返回 0 = 确证已停并已回收; 1 = TERM 与 KILL 都发过了它仍然活着; 2 = 状态读不到, 停没停
# 判不了。失败时把理由留在 _IOS_OFFER_STOP_WHY 里, 由调用方原样报出来。
#
# **只有确证退出才 wait。** 上一版无论停没停住都无条件 `wait "$pid"`: 对仍然存活的直接子
# 进程, 这一句是无界阻塞 —— 收尾卡在半路, 会话锁一直占着, 而"停不掉"这个结论永远送不到
# 调用方手里, 上层为它写好的"保留现场并返回非零"根本走不到。确证退出之后再 wait 才是有界
# 的: 僵尸立刻被收尸, 已被 shell 收过的立刻返回。
_ios_offer_stop_child(){
  local pid="$1" n=0
  _IOS_OFFER_STOP_WHY=""
  kill -TERM "$pid" 2>/dev/null
  while [[ "$n" -lt 30 ]] && ! _ios_offer_proc_dead "$pid"; do sleep 0.1; n=$((n + 1)); done
  if ! _ios_offer_proc_dead "$pid"; then
    kill -KILL "$pid" 2>/dev/null
    n=0
    while [[ "$n" -lt 20 ]] && ! _ios_offer_proc_dead "$pid"; do sleep 0.1; n=$((n + 1)); done
  fi
  _ios_offer_proc_dead "$pid"
  case "$?" in
    0) wait "$pid" 2>/dev/null; return 0 ;;
    2) _IOS_OFFER_STOP_WHY="读不到 pid $pid 的运行状态, 无法确认它已经退出"; return 2 ;;
    *) _IOS_OFFER_STOP_WHY="pid $pid 收过 TERM 与 KILL 之后仍然存活"; return 1 ;;
  esac
}

# 停一个**身份已确认**的进程并确认它真的停了。停不掉返回非零。
_ios_offer_stop_pid(){
  local pid="$1" n=0
  kill -TERM "$pid" 2>/dev/null
  while [[ "$n" -lt 30 ]] && kill -0 "$pid" 2>/dev/null; do sleep 0.1; n=$((n + 1)); done
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL "$pid" 2>/dev/null
    n=0
    while [[ "$n" -lt 20 ]] && kill -0 "$pid" 2>/dev/null; do sleep 0.1; n=$((n + 1)); done
  fi
  kill -0 "$pid" 2>/dev/null && return 1
  return 0
}

# 跑描述文件生成器, 并在会话目录里留下它的身份。
# 先落一个 pending 记号**再** fork: 从"生成者已经存在"到"身份登记完成"之间若被强杀,
# 下一次会话看到 pending 就知道"可能还有人在写, 但认不出是谁", 于是拒绝动这个目录 ——
# 而不是删掉它, 然后被那个人重建成一个没有 sentinel 的壳。
_ios_offer_gen_run(){
  local gf="$_IOS_OFFER_WWW/$IOS_OFFER_GENFILE" gpid gstart rc
  (umask 077 && printf 'pending\n' > "$gf") 2>/dev/null || return 1
  # 6>&-: 生成子进程不许继承会话锁。
  "$@" 6>&- &
  gpid=$!
  # 交给收尾: 普通信号进来时 teardown 要能停住它 —— 以前只有后继的孤儿回收会管生成者,
  # 于是本轮收尾删完目录, 它才落笔并把目录重建成一个没有 sentinel 的壳。
  _IOS_OFFER_GEN="$gpid"
  gstart="$(_ios_offer_starttime "$gpid")"
  if [[ -n "$gstart" ]]; then
    (umask 077 && printf 'pid=%s\nstart=%s\n' "$gpid" "$gstart" > "$gf") 2>/dev/null || true
  fi
  wait "$gpid"; rc=$?
  _IOS_OFFER_GEN=""
  rm -f "$gf" 2>/dev/null || true
  return "$rc"
}

# 从**已经证明归属的**会话目录里读出服务进程身份, 并核对它确实是那个进程。
# 判据三条: /proc/<pid> 还在、starttime 与记录逐字相等(排除 PID 复用)、cwd 正是这个目录。
# 任何一条不符就返回非零 —— 身份不明的进程一律不杀。
_ios_offer_dir_pid(){
  # 兼容包装: 只在"身份确认且存活"时给出 pid。判定本身在 _ios_offer_proc_state 里, 那里
  # 把 absent / gone / alive / unknown 分开 —— 单一非零推断不出"进程已退出"。
  local st
  st="$(_ios_offer_proc_state "$1/$IOS_OFFER_PIDFILE" "$1")"
  [[ "$st" == alive\ * ]] || return 1
  printf '%s' "${st#alive }"
  return 0
}

# 收掉一个**已经证明归属**的会话目录: 先停数据面, 再删目录。顺序不能反 —— 目录一删,
# 那个还在服务的进程就再也没有凭据可查了。
_ios_offer_reap_dir(){
  local dir="$1" st pid
  # **先看还有没有人往这个目录写。** 描述文件生成器由调用方启动, 完全可能活得比一次回收
  # 更久: 删掉目录之后它才落笔, 而 atomic_write 会把父目录一起重建 —— 盘上于是多出一个
  # 没有 sentinel 的壳, 下一次会话据此拒绝启动。关掉锁 fd 只解决了锁, 没解决写入者。
  st="$(_ios_offer_proc_state "$dir/$IOS_OFFER_GENFILE")"
  case "$st" in
    absent|gone) ;;
    "alive "*)
      pid="${st#alive }"
      if ! _ios_offer_stop_pid "$pid"; then
        echo "❌ 上一轮的描述文件生成器(pid $pid)停不掉 —— 不删目录, 本次拒绝开通道。"
        return 1
      fi
      c_y "回收了上一轮仍在运行的描述文件生成器(pid $pid)。" ;;
    *)
      echo "❌ 上一轮的描述文件生成器身份无法确认(${st#unknown }) —— 它可能仍在往 $dir 写入。"
      echo "   不杀、不删, 本次拒绝开通道; 请人工确认后处理。"
      return 1 ;;
  esac

  # 再看 HTTP。同样三分: 确认存活 → 停掉; 确认已退出 → 放行; 无法确认 → 一律不动。
  st="$(_ios_offer_proc_state "$dir/$IOS_OFFER_PIDFILE" "$dir")"
  case "$st" in
    absent|gone) ;;
    "alive "*)
      pid="${st#alive }"
      if ! _ios_offer_stop_pid "$pid"; then
        echo "❌ 上一轮留下的临时下载服务(pid $pid)停不掉 —— 端口可能仍被占着。"
        return 1
      fi
      c_y "回收了上一轮留下的临时下载服务(pid $pid)。" ;;
    *)
      echo "❌ 上一轮临时下载服务的身份无法确认(${st#unknown }) —— 不杀、不删, 本次拒绝开通道。"
      return 1 ;;
  esac

  rm -rf "$dir"
  [[ -e "$dir" ]] && { echo "❌ 删不掉上一轮的会话目录($dir)。"; return 1; }
  return 0
}

# 父目录可信判据。**一律不跟随符号链接**, 而且只描述"是不是可信", 不做任何修改 ——
# 上一版是 `mkdir -p` → `chmod 0700` → 再校验: 根目录若是一条指向别处的符号链接, chmod
# 先跟着它把**目标目录**的权限改掉了, 校验才在后面说"不可信"。退出码对, 副作用已经造成。
_ios_offer_root_ok(){
  [[ -L "$IOS_OFFER_ROOT" ]] && return 1
  [[ -d "$IOS_OFFER_ROOT" ]] || return 1
  [[ -O "$IOS_OFFER_ROOT" ]] || return 1
  return 0
}

# 会话开场: 取锁 → 收上一轮的残留(数据面在先) → 建本轮唯一的目录并写下会话凭据。
# 调用方在生成描述文件**之前**调它, 于是生成物一开始就落在这个目录里, 不存在第二个目录。
_ios_offer_session_begin(){
  _ios_offer_lock_acquire || return 1
  _IOS_OFFER_ACTIVE=1; _IOS_OFFER_SRV=""; _IOS_OFFER_WWW=""; _IOS_OFFER_HANDLE=""
  _IOS_OFFER_SID=""; _IOS_OFFER_STATE_OWNED=""; _IOS_OFFER_GEN=""
  trap '_ios_offer_teardown' EXIT
  trap '_ios_offer_on_signal HUP 1'   HUP
  trap '_ios_offer_on_signal INT 2'   INT
  trap '_ios_offer_on_signal TERM 15' TERM

  # 顺序是先关数据面、再撤访问面: 上一次被强杀的会话留下的 HTTP 还在对外服务, 那是更紧的
  # 一头; nft 链读不到不是跳过它的理由。两边都要试, 错误合并上报。
  local reap_rc=0 sweep_rc=0
  _ios_offer_reap_orphan || reap_rc=1
  _ios_offer_nft_close   || sweep_rc=1
  if [[ "$reap_rc" -ne 0 || "$sweep_rc" -ne 0 ]]; then
    _ios_offer_abort "入场清理未完成(孤儿回收 rc=$reap_rc, 残留放行清理 rc=$sweep_rc) —— 未开放任何临时端口。"
    return 1
  fi

  # 先验, 后改。路径已存在时必须先用不跟随符号链接的判据确认可信, 确认之后才允许纠正权限;
  # 不可信的路径一个字节都不碰(不 chmod、不写入、不建子项)。
  if [[ -e "$IOS_OFFER_ROOT" || -L "$IOS_OFFER_ROOT" ]]; then
    if ! _ios_offer_root_ok; then
      _ios_offer_abort "会话目录的父目录不可信($IOS_OFFER_ROOT: 需为自己拥有的真实目录, 不能是符号链接) —— 未开放任何临时端口, 也未改动该路径。"
      return 1
    fi
    if [[ "$(stat -c %a "$IOS_OFFER_ROOT" 2>/dev/null)" != 700 ]]; then
      chmod 0700 "$IOS_OFFER_ROOT" 2>/dev/null
    fi
  else
    (umask 077 && mkdir -p "$IOS_OFFER_ROOT") 2>/dev/null
  fi
  # 复核: 创建/纠正之后再确认一次类型、归属与权限。
  if ! _ios_offer_root_ok || [[ "$(stat -c %a "$IOS_OFFER_ROOT" 2>/dev/null)" != 700 ]]; then
    _ios_offer_abort "会话目录的父目录仍不可信($IOS_OFFER_ROOT) —— 未开放任何临时端口。"
    return 1
  fi
  _IOS_OFFER_SID="$(openssl rand -hex 8 2>/dev/null)" || _IOS_OFFER_SID=""
  if [[ ! "$_IOS_OFFER_SID" =~ ^[0-9a-f]{16}$ ]]; then
    _ios_offer_abort "生成会话标识失败(openssl) —— 未开放任何临时端口。"; return 1
  fi
  local dir="$IOS_OFFER_ROOT/s.$_IOS_OFFER_SID"
  if ! (umask 077 && mkdir "$dir") 2>/dev/null; then
    _ios_offer_abort "创建本轮会话目录失败($dir) —— 未开放任何临时端口。"; return 1
  fi
  if ! (umask 077 && printf '%s' "$_IOS_OFFER_SID" > "$dir/$IOS_OFFER_SENTINEL") 2>/dev/null; then
    rm -rf "$dir"
    _ios_offer_abort "写不下会话凭据 —— 未开放任何临时端口。"; return 1
  fi
  chmod 0600 "$dir/$IOS_OFFER_SENTINEL" 2>/dev/null
  _IOS_OFFER_WWW="$dir"
  # 目录一落盘就立刻记一笔 staging —— 不能等 HTTP 起来才第一次记录所有权。
  # staging 记录里没有 pid, 它说的只是"这个目录归本轮所有", 不是"运行期就绪"。
  if ! _ios_offer_state_write staging "$_IOS_OFFER_SID" "" "" "$dir"; then
    rm -rf "$dir"; _IOS_OFFER_WWW=""
    _ios_offer_abort "写不下会话所有权记录($IOS_OFFER_STATE) —— 未开放任何临时端口。"; return 1
  fi
  return 0
}


# 极小的**精确路径** HTTP 服务, 取代 `python3 -m http.server`。
# 换掉它的理由不是洁癖: 那个模块对 `/` 返回**目录清单**, 于是"文件名带一次性随机串, 同网段
# 猜不到"这句话不成立 —— nft 放行的正是那个网段, 里面任何设备请求一次根路径就把文件名拿走
# 了, 一次都不用猜。
# 这里只认本轮那一条路径(含查询串在内逐字相等), 其余一律 404: 不列目录、不重定向、不猜
# MIME。绑定地址由调用方给(生产是 0.0.0.0, 访问范围仍由 nft 那条按源地址的放行来控)。
IOS_OFFER_SERVER='
import http.server, os, socketserver, sys, threading
PORT = int(sys.argv[1]); WANT = sys.argv[2]; FILE = sys.argv[3]; BIND = sys.argv[4]
PIDF = sys.argv[5]
with open(FILE, "rb") as fh:
    BODY = fh.read()
# 把自己的 pid 与 starttime 写进会话目录, 权限 0600。下一次会话即使拿不到运行期记录, 也能
# 从**已经证明归属的那个目录**里找到该收谁; starttime 一起记, 用来排除 PID 复用。
with open("/proc/self/stat", "rb") as fh:
    _st = fh.read().rsplit(b") ", 1)[1].split()
_fd = os.open(PIDF, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(_fd, ("pid=%d\nstart=%s\n" % (os.getpid(), _st[19].decode())).encode())
os.close(_fd)

class H(http.server.BaseHTTPRequestHandler):
    server_version = "pdg"
    sys_version = ""

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path != WANT:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-apple-aspen-config")
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

class S(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

t = threading.Timer(600, lambda: os._exit(0))
t.daemon = True
t.start()
S((BIND, PORT), H).serve_forever()
'

# state 必须**可信落盘**: SIGKILL 之后的自愈完全依赖它。写不进去还继续开通道, 等于把"能
# 自愈"建立在一次没发生的写入上, 而现场看不出任何异常。
# 同目录候选文件 → 写满 → chmod 0600 → 原子 rename。任何一步失败都算失败, 且不留半截文件。
# 里面是 pid 与本机路径, 所以权限固定 0600, 不跟 umask 走。
_ios_offer_state_write(){
  local phase="$1" sid="$2" pid="$3" start="$4" www="$5" dir tmp
  # phase 明确区分两种记录: staging 只说"这个目录归本轮所有"(目录一落盘就写),
  # serving 才是"运行期就绪"(带 pid 与 starttime)。不完整的记录不许冒充完整的。
  case "$phase" in staging|serving) ;; *) return 1 ;; esac
  [[ "$sid" =~ ^[0-9a-f]{16}$ ]] || return 1
  if [[ "$phase" == serving ]]; then
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    [[ "$start" =~ ^[0-9]+$ ]] || return 1
  fi
  [[ -n "$www" && -d "$www" ]] || return 1
  dir="$(dirname "$IOS_OFFER_STATE")"
  [[ -d "$dir" && -w "$dir" ]] || return 1
  tmp="$(mktemp "$IOS_OFFER_STATE.XXXXXX" 2>/dev/null)" || return 1
  if ! printf 'phase=%s\nsid=%s\npid=%s\nstart=%s\nwww=%s\n' \
        "$phase" "$sid" "$pid" "$start" "$www" > "$tmp" 2>/dev/null; then
    rm -f "$tmp"; return 1
  fi
  chmod 0600 "$tmp" 2>/dev/null || { rm -f "$tmp"; return 1; }
  mv -f "$tmp" "$IOS_OFFER_STATE" 2>/dev/null || { rm -f "$tmp"; return 1; }
  _IOS_OFFER_STATE_OWNED=1     # 只有写成功才算这份记录归本轮所有, teardown 才可以删它
  return 0
}

# /proc/<pid>/stat 的 starttime(第 22 域)。不能直接 `awk '{print $22}'` —— 第二个域是
# `(comm)`, 里面可能有空格和括号, 域号会整体错位。先按最后一个 `)` 截断再数。
_ios_offer_starttime(){
  local st
  st="$(cat "/proc/$1/stat" 2>/dev/null)" || return 1
  st="${st##*) }"
  awk '{print $20}' <<<"$st"
}

# 回收上一次被强杀留下的孤儿服务与临时目录。**必须在拿到会话锁之后调用** —— 有锁作保证,
# 记录里那个进程不可能是另一条还活着的会话。
# 三重身份核对全过才动手: 记录里的 PID 存在、starttime 逐字对上(排除 PID 复用)、它的 cwd
# 正是我们当初建的那个目录。任何一条对不上就只清记录, 不碰任何进程。
_ios_offer_reap_orphan(){
  # **不再以运行期记录为门。** 记录是 HTTP 起来之后才落盘的, 而目录在那之前很久就存在了;
  # 以前第一行就是 `[[ -s "$IOS_OFFER_STATE" ]] || return 0`, 于是"目录已建、记录尚无"
  # 那段真空里的残留永远没人收。现在直接扫会话根目录 —— 有锁在手, 里面的东西一定来自
  # 已经结束的会话。
  local rc=0 ent base dir listing dok
  if [[ -d "$IOS_OFFER_ROOT" && ! -L "$IOS_OFFER_ROOT" ]]; then
    # 枚举不完整就**到此为止**: 没看全的列表不能拿来决定删什么, 也不能据此认为
    # "根目录里没有别的东西"。以前 find 的退出码被丢在 `2>/dev/null` 里, 循环跑完即成功。
    if ! listing="$(_ios_offer_list "$IOS_OFFER_ROOT")"; then
      echo "❌ 会话根目录枚举不完整($IOS_OFFER_ROOT) —— 拿不到完整清单就不动任何东西, 本次拒绝开通道。"
      return 1
    fi
    [[ -z "$listing" ]] && listing=""
    while IFS= read -r ent; do
      [[ -z "$ent" ]] && continue
      base="$(basename "$ent")"
      # 只处理**严格匹配**本功能命名的目录。名字对不上的一律不碰 —— 这个父目录里不该有
      # 别的东西, 但"不该有"不是动手的理由。
      [[ "$base" =~ ^s\.[0-9a-f]{16}$ ]] || continue
      dir="$IOS_OFFER_ROOT/$base"
      _ios_offer_dir_ok "$dir" "${base#s.}"; dok=$?
      if [[ "$dok" == 2 ]]; then
        echo "❌ 会话目录内容枚举不完整($dir) —— 没看全就不能说它是我们的, 也不能删, 本次拒绝开通道。"
        rc=1
        continue
      fi
      if [[ "$dok" != 0 ]]; then
        echo "❌ 会话根目录里有一个证不明归属的目录($dir) —— 不动它, 本次拒绝开通道。"
        echo "   判据: 非符号链接、自己拥有、权限 0700、带与目录名一致的会话凭据,"
        echo "   且目录内除凭据外只有描述文件。请人工确认后处理。"
        rc=1
        continue
      fi
      _ios_offer_reap_dir "$dir" || rc=1
    done <<<"$listing"
  fi
  # 记录本身也要清掉: 走到这里说明写下它的那条会话已经不在了(锁在我们手上)。
  # **但只在全都收干净的前提下清。** 上面若遇到证不明归属的目录, 记录要原样留着 ——
  # "不杀、不删、不覆盖" 是同一条规矩的三面, 少一面就等于替人工判断做了决定。
  if [[ "$rc" == 0 && -e "$IOS_OFFER_STATE" ]]; then
    if ! rm -f "$IOS_OFFER_STATE" 2>/dev/null || [[ -e "$IOS_OFFER_STATE" ]]; then
      echo "❌ 清不掉上一轮的运行期所有权记录($IOS_OFFER_STATE) —— 下一次会话会拿它做身份核对。"
      rc=1
    fi
  fi
  return "$rc"
}

# fd 6: 9 是全局锁、8 留给 BASH_XTRACEFD、7 是 _lock 里备份 stderr 用的, 都不能占。
# 刻意不学 _lock 那样把 `2>` 和 `9>` 写在同一句 exec 里 —— 那个顺序陷阱它自己的注释里写着。
_ios_offer_lock_acquire(){
  if ! exec 6>>"$IOS_OFFER_LOCK"; then
    echo "⛔ 会话锁文件不可用($IOS_OFFER_LOCK) —— 为避免两条通道互相拆台, 本次拒绝开通。"
    return 1
  fi
  if ! flock -n 6; then
    exec 6>&-
    echo "⛔ BUSY: 已有一条 iOS 临时下载通道在运行 —— 本次不开, 也不动它的任何东西。"
    echo "   等那一条按回车收尾(或 10 分钟自动收)之后再试。"
    return 1
  fi
  return 0
}

_ios_offer_lock_release(){
  [[ -e "/proc/$$/fd/6" ]] || return 0
  exec 6>&-
}

# 读一次 input 链, 并让"读失败"能被区分出来。上一版把它 `2>/dev/null` 吞掉, 于是
# **"链是空的"和"根本没读到"长得一模一样** —— 而后者被当成了"没有残留", 一句
# "已关闭临时下载服务" 就这么建立在一次从未发生的读取上。
_ios_offer_chain(){ nft -a list chain inet pdg input 2>&1; }

# 从链文本里挑出带标记的 handle(一行一个)。只认标记, 不认端口。
_ios_offer_marks(){
  awk -v m="comment \"$IOS_OFFER_MARK\"" \
      'index($0, m){ for(i=1;i<=NF;i++) if($i=="handle") print $(i+1) }'
}

# 撤掉带标记的临时放行, 并**证明**撤干净了。
# 判据是撤除后重新读回来的最终状态, 不是删除命令自己的返回码: 命令失败但规则确实已经不在
# 了(比如另一条路径先删了)算成功; 命令返回 0 而规则还在, 那是失败。
# 绝不退回 _nft_apply_main 整表重载 —— 那会把救援平面和别人的运行期规则一并冲掉, 这条
# 通道没有任何理由去动别人的规则。
_ios_offer_nft_close(){
  local txt h left
  # 有本轮的 handle 就先按它删。这条凭据在 `nft add` 那一刻就拿到了, **不依赖能不能读回链**
  # —— 上一版只有"读链找标记"一条路, 于是链读不了的那一刻, 自己刚加的规则就再也删不掉了。
  if [[ -n "${_IOS_OFFER_HANDLE:-}" ]]; then
    nft delete rule inet pdg input handle "$_IOS_OFFER_HANDLE" >/dev/null 2>&1 || true
  fi
  if ! txt="$(_ios_offer_chain)"; then
    echo "❌ 读不到 inet pdg input 链 —— 无法确认临时放行是否还在, 不当作已清理。"
    echo "   nft 给出的原因: $(printf '%s' "$txt" | head -1)"
    [[ -n "${_IOS_OFFER_HANDLE:-}" ]] \
      && echo "   已按本轮 handle ${_IOS_OFFER_HANDLE} 尝试过精确删除, 但复核不了 —— 不当作成功。"
    return 1
  fi
  for h in $(printf '%s\n' "$txt" | _ios_offer_marks); do
    nft delete rule inet pdg input handle "$h" >/dev/null 2>&1 || true
  done
  if ! txt="$(_ios_offer_chain)"; then
    echo "❌ 撤除后读不回 inet pdg input 链 —— 无法确认已清理。"
    echo "   nft 给出的原因: $(printf '%s' "$txt" | head -1)"
    return 1
  fi
  left="$(printf '%s\n' "$txt" | _ios_offer_marks | grep -c . || true)"
  [[ "$left" == 0 ]] && return 0
  echo "❌ 撤除后仍有 $left 条 $IOS_OFFER_MARK 临时放行 —— 请人工检查 inet pdg input。"
  return 1
}

# 加完之后复查: 规则真的在链里, 而且排在 `iifname "tailscale0" return` **之后**。
# 只有当排除规则确实存在时才校验顺序 —— 不在本项目模板上的机器不该被这一条拦住。
_ios_offer_rule_ok(){
  local txt="$1" ret mark
  mark="$(printf '%s\n' "$txt" | grep -n "comment \"$IOS_OFFER_MARK\"" | head -1 | cut -d: -f1)"
  [[ -n "$mark" ]] || return 1
  ret="$(printf '%s\n' "$txt" | grep -n 'iifname "tailscale0" return' | head -1 | cut -d: -f1)"
  [[ -n "$ret" ]] || return 0
  [[ "$mark" -gt "$ret" ]]
}

# 本轮的服务进程还活着吗。空 PID 一律判否 —— `kill -0 0` 打的是整个进程组, 永远成功,
# 拿它当"服务还在"会把"根本没起来"读成"活着"。
_ios_offer_srv_alive(){
  [[ -n "${_IOS_OFFER_SRV:-}" ]] || return 1
  kill -0 "$_IOS_OFFER_SRV" 2>/dev/null
}

# 就绪判据: 把**本轮要下发的那一份**从 127.0.0.1:8443 完整取回来, 逐字节对上才算数。
#
# 上一版问的是"能不能从 URL 读到一个字节", 那句话有三个洞, 每一个都能让别人的服务冒充我们:
#   · urllib 会跟随重定向 —— 8443 上的东西一句 302 就能把判据引到别处;
#   · urllib 会读 HTTP_PROXY / http_proxy / ALL_PROXY —— 判据的请求根本没到过 8443;
#   · 只读一个字节, 返回什么内容一概不问。
# 所以这里**不用 urllib**, 直接开裸 socket 说 HTTP/1.0: 结构上就没有代理和重定向可言。
# 判据是 200 + 体积上限 + 长度一致 + SHA256 一致 + 本轮服务进程仍存活, 缺一不可。
IOS_OFFER_PROBE='
import hashlib, os, socket, sys
CAP = 4 * 1024 * 1024
try:
    s = socket.create_connection(("127.0.0.1", int(os.environ["PDG_PORT"])), timeout=2)
    s.settimeout(2)
    s.sendall(("GET " + os.environ["PDG_PATH"] +
               " HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n").encode())
    buf = b""
    while len(buf) <= CAP:
        c = s.recv(65536)
        if not c:
            break
        buf += c
    s.close()
except Exception:
    sys.exit(1)
if len(buf) > CAP:
    sys.exit(1)
head, sep, body = buf.partition(b"\r\n\r\n")
if not sep:
    sys.exit(1)
line = head.split(b"\r\n", 1)[0].split()
if len(line) < 2 or not line[0].startswith(b"HTTP/1.") or line[1] != b"200":
    sys.exit(1)
if len(body) != int(os.environ["PDG_W_LEN"]):
    sys.exit(1)
if hashlib.sha256(body).hexdigest() != os.environ["PDG_W_SHA"]:
    sys.exit(1)
sys.exit(0)
'

_ios_offer_ready(){
  local path="$1" want_sha="$2" want_len="$3" n=0
  while [[ "$n" -lt 40 ]]; do
    if PDG_PORT="${PORT:-8443}" PDG_PATH="$path" PDG_W_SHA="$want_sha" PDG_W_LEN="$want_len" \
       python3 -c "$IOS_OFFER_PROBE" >/dev/null 2>&1; then
      _ios_offer_srv_alive || return 1   # 取到了文件, 但服务已经不是我们那个了
      return 0
    fi
    _ios_offer_srv_alive || return 1     # 进程已死, 不必再等满 4 秒
    sleep 0.1
    n=$((n + 1))
  done
  return 1
}

# 信号处理器: 收尾之后**必须终止进程**, 不能只是收尾然后返回。
# bash 的 trap 处理器跑完会回到被打断的地方接着执行 —— 通道此刻已经收干净了, 而 setup 的
# 后半截会在这个已经收干净的通道上原样重做一遍: 再起一个 HTTP、再加一条放行、把二维码打
# 出来。用户按了 Ctrl-C, 屏幕上却出现一个可用的下载链接, 而收尾早已过去、不会再来一次。
# 退出状态取 128+signum, 与被该信号杀死的进程一致, 调用方分得清是被打断还是自己失败。
_ios_offer_on_signal(){
  local name="$1" num="$2"
  trap - EXIT HUP INT TERM          # 先摘干净, 免得收尾期间再来一次变成递归
  if ! _ios_offer_teardown; then
    echo "❌ 被 SIG$name 打断, 且收尾未完成 —— 请人工检查 inet pdg input 与 $IOS_OFFER_LOCK。"
  fi
  exit $((128 + num))
}

# 收尾: 停服务 → 确认真的退了 → 精确撤放行 → 删目录 → 放锁 → 汇总。
# 三条信号路径与正常路径**共用这一处**, 收尾只写一次。必须幂等: EXIT 兜底会让它在正常
# 路径上再跑一次, 那一次必须是真 no-op, 而不是"再删一遍"或"把上一次的失败盖掉"。
_ios_offer_teardown(){
  [[ -n "${_IOS_OFFER_ACTIVE:-}" ]] || return 0
  _IOS_OFFER_ACTIVE=""
  # 收尾一旦开始就必须跑完。信号处理器进来时已经把 trap 摘干净, 此后第二个 HUP/INT/TERM
  # 会走**默认处置** = 直接杀掉 shell, 把收尾停在半路(端口撤了目录还在, 或 nft 撤了 state
  # 还在)。这里临时忽略它们 —— 忽略期间到达的信号会被丢弃, 不会排队等在后面。
  trap "" HUP INT TERM
  local rc=0 gen_unsafe="" srv_unsafe="" keep_scene="" gst
  # **本轮的描述文件生成器也归收尾管。** 以前只有后继的孤儿回收会处理它: 普通信号进来,
  # teardown 停 HTTP、撤 nft、删目录, 生成器却还在跑 —— 它随后落笔时 atomic_write 会把
  # 父目录一起重建, 盘上留下一个没有 sentinel 的壳, 下一次回收据此拒绝启动。那时退出码
  # 是对的(129/130/143), 现场却是脏的, 只看退出码什么也发现不了。
  # 身份与停止判据复用孤儿回收那一套, 不另起一份会各自漂移的状态机。
  if [[ -n "${_IOS_OFFER_GEN:-}" ]]; then
    if ! _ios_offer_proc_dead "$_IOS_OFFER_GEN"; then
      if _ios_offer_stop_child "$_IOS_OFFER_GEN"; then
        c_y "已停止本轮的描述文件生成器(pid $_IOS_OFFER_GEN)。"
      else
        echo "❌ 本轮的描述文件生成器停不掉(${_IOS_OFFER_STOP_WHY:-原因未记录}) —— 它可能仍在往会话目录写入。"
        gen_unsafe=1; rc=1
      fi
    else
      wait "$_IOS_OFFER_GEN" 2>/dev/null
    fi
    _IOS_OFFER_GEN=""
  elif [[ -n "${_IOS_OFFER_WWW:-}" ]]; then
    # 信号可能落在 fork 与登记之间, 那时本轮还没拿到 pid —— 回到目录里的凭据上判,
    # 与孤儿回收同一套判据: 认不出就不动, 而不是删掉线索。
    gst="$(_ios_offer_proc_state "$_IOS_OFFER_WWW/$IOS_OFFER_GENFILE")"
    case "$gst" in
      absent|gone) ;;
      "alive "*)
        if _ios_offer_stop_child "${gst#alive }"; then
          c_y "已停止本轮的描述文件生成器(pid ${gst#alive })。"
        else
          echo "❌ 本轮的描述文件生成器停不掉(${_IOS_OFFER_STOP_WHY:-原因未记录}) —— 它可能仍在往会话目录写入。"
          gen_unsafe=1; rc=1
        fi ;;
      *)
        echo "❌ 本轮生成者的身份无法确认(${gst#unknown }) —— 它可能仍在往会话目录写入。"
        gen_unsafe=1; rc=1 ;;
    esac
  fi
  # 顺序要紧: 先停服务再撤放行。反过来的话, 撤除失败时服务还在跑, 而我们已经以为收干净了。
  if [[ -n "${_IOS_OFFER_SRV:-}" ]]; then
    # 同一处病灶: 上一版 TERM 之后就无条件 wait, 既不升级到 KILL, 也会在服务不肯走时把
    # 收尾无界地卡在这里。走与生成器同一套停止流程 —— 有预算、会升级、停不住就返回。
    if ! _ios_offer_stop_child "$_IOS_OFFER_SRV"; then
      echo "❌ 临时 HTTP 进程没能退出(${_IOS_OFFER_STOP_WHY:-原因未记录}) —— 端口可能仍开着。"
      # **和生成者一样要保住现场。** 以前这里只记 rc=1, 随后照样删目录与运行期记录 ——
      # 而定位这个还活着的服务所需要的东西(会话目录里的 pid+starttime 凭据、目录本身的
      # 归属证明、记录里的 pid/start/www)恰恰都在被删的那几样里。删完之后端口还开着、
      # 服务还在发同一份描述文件, 下一次会话却扫不到任何线索, 回收一路返回 0 ——
      # "收干净了", 实际什么也没收。
      srv_unsafe=1; rc=1
    fi
  fi
  # 防火墙照撤: 服务停不掉不是不撤放行的理由, 撤不掉也不能反过来盖住服务没停这件事 ——
  # 两个失败各自计入 rc, 各自具名。
  _ios_offer_nft_close || rc=1
  # 生成者与 HTTP 任意一个还没确认安全结束, 恢复线索就一样也不能删。两个条件合成一个
  # 保留开关, 而不是各写一套 —— 少一处就是一条能悄悄把线索删掉的路。
  if [[ -n "$gen_unsafe" || -n "$srv_unsafe" ]]; then keep_scene=1; fi
  # 一轮只有一个目录 —— 调用方的生成物与 HTTP 服务的根是同一个, 所以这里收干净就没有
  # "另一个没人认领的目录"了。
  if [[ -n "${_IOS_OFFER_WWW:-}" ]]; then
    if [[ -n "$keep_scene" ]]; then
      # 确认不了"没人再写"就不能删: 删掉的是线索, 而写入者随后会把目录重建成一个空壳。
      # HTTP 那一侧同理 —— 删掉目录就等于删掉下一次会话据以停掉它的 pid/starttime 凭据。
      echo "   保留会话目录与所有权记录以便人工处理: $_IOS_OFFER_WWW"
      if [[ -n "$srv_unsafe" ]]; then
        echo "   下一次会话会凭这里的 $IOS_OFFER_PIDFILE 与目录归属继续回收它。"
      fi
    else
      rm -rf "$_IOS_OFFER_WWW"
      if [[ -e "$_IOS_OFFER_WWW" ]]; then
        echo "❌ 本轮会话目录没能删掉: $_IOS_OFFER_WWW"; rc=1
      fi
    fi
  fi
  # **只删本轮自己写下的那份 state**, 而且删不掉要**计入返回码**。入场时读到的旧孤儿记录
  # 不归这里处置(回收流程处理完才会删它); 而 `rm -f … || true` 那种吞法会让下一次会话拿着
  # 一份本该消失的记录去做身份核对。
  if [[ -z "$keep_scene" && -n "${_IOS_OFFER_STATE_OWNED:-}" ]]; then
    if ! rm -f "$IOS_OFFER_STATE" 2>/dev/null || [[ -e "$IOS_OFFER_STATE" ]]; then
      echo "❌ 清不掉本轮的运行期所有权记录($IOS_OFFER_STATE) —— 下一次会话会拿它做身份核对。"
      rc=1
    else
      _IOS_OFFER_STATE_OWNED=""
    fi
  fi
  _ios_offer_lock_release
  _IOS_OFFER_SRV=""; _IOS_OFFER_WWW=""; _IOS_OFFER_HANDLE=""; _IOS_OFFER_SID=""
  trap - HUP INT TERM
  return "$rc"
}

# setup 任何一步失败都走它: 把已经建起来的东西收掉、摘 trap, 由调用处 return 非零。
# 于是"半开的通道"这种状态不存在 —— 要么全好, 要么什么都没留下。
_ios_offer_abort(){
  echo "❌ $1"
  _ios_offer_teardown || true
  trap - EXIT HUP INT TERM
}

# 给一份**已经生成好**的描述文件开一条临时下载通道, 用完就收:
#   二维码 → 临时 HTTP :8443 → 只对内网卡段的临时 nft 放行 → 回车或 10 分钟后一起撤掉。
# 当前版(cmd_ios)和上一版(cmd_ios_previous)共用这一处 —— 手机取件只有这一条路, 于是加固
# (一次性路径、放行范围、超时、收尾)只有一个地方要改, 不存在"改了一边、另一边照旧"。
# 用法: _ios_offer_download <文件> <网关IP> <内网卡段> [附注行…]
_ios_offer_download(){
  local SRC="$1" IP="$2" CIDR="$3"; shift 3
  # 会话必须已经由 _ios_offer_session_begin 开好: 锁、入场清理、本轮目录都在那里完成,
  # 生成物一开始就落在这个目录里 —— 于是不存在"第二个没人认领的目录"。
  if [[ -z "${_IOS_OFFER_ACTIVE:-}" || -z "${_IOS_OFFER_WWW:-}" || -z "${_IOS_OFFER_SID:-}" ]]; then
    echo "❌ 内部错误: 临时下载通道未经会话开场就被调用。"; return 1
  fi
  [[ -s "$SRC" ]] || { _ios_offer_abort "没有可下发的文件, 未开放任何临时端口。"; return 1; }

  command -v qrencode >/dev/null || { c_g "装 qrencode…"; apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq qrencode; }

  local PORT=8443 TOK WWW URL note txt want_sha want_len addout
  WWW="$_IOS_OFFER_WWW"
  # token 必须真的生成出来且严格是 12 位十六进制。openssl 失败时文件名会退化成
  # `.mobileconfig` —— 那是一个固定的、谁都知道的路径。
  TOK="$(openssl rand -hex 6 2>/dev/null)" || TOK=""
  if [[ ! "$TOK" =~ ^[0-9a-f]{12}$ ]]; then
    _ios_offer_abort "生成一次性下载令牌失败(openssl) —— 未开放任何临时端口。"; return 1
  fi
  # 同目录内改名, 不做拷贝: 生成物本来就在会话目录里。
  if ! mv -f "$SRC" "$WWW/$TOK.mobileconfig" 2>/dev/null; then
    _ios_offer_abort "准备下发文件失败 —— 未开放任何临时端口。"; return 1
  fi
  chmod 0644 "$WWW/$TOK.mobileconfig" 2>/dev/null
  URL="http://$IP:$PORT/$TOK.mobileconfig"
  want_sha="$(sha256sum "$WWW/$TOK.mobileconfig" 2>/dev/null | awk '{print $1}')"
  want_len="$(stat -c %s "$WWW/$TOK.mobileconfig" 2>/dev/null)"
  if [[ ! "$want_sha" =~ ^[0-9a-f]{64}$ ]] || [[ ! "$want_len" =~ ^[0-9]+$ ]]; then
    _ios_offer_abort "算不出待下发文件的指纹 —— 无法证明服务的是我们这一份, 未开放任何临时端口。"; return 1
  fi

  # **只有一个 600 秒退出机制**: 服务脚本自带的 Timer。外层不再套 GNU timeout —— 套着的话
  # 记录下来的 PID 是 timeout 的、真正听端口的是它的子进程, 身份核对与"停没停干净"就分了两层。
  # 现在 `$!` 就是那个 HTTP 进程本身。
  # 6>&-: 子进程不许继承会话锁, 否则父进程被 SIGKILL 之后锁还被它攥着直到超时。
  ( cd "$WWW" && exec python3 -c "$IOS_OFFER_SERVER" \
        "$PORT" "/$TOK.mobileconfig" "$WWW/$TOK.mobileconfig" 0.0.0.0 \
        "$WWW/$IOS_OFFER_PIDFILE" >/dev/null 2>&1 ) 6>&- &
  _IOS_OFFER_SRV=$!
  if ! _ios_offer_state_write serving "$_IOS_OFFER_SID" "$_IOS_OFFER_SRV" \
        "$(_ios_offer_starttime "$_IOS_OFFER_SRV")" "$WWW"; then
    _ios_offer_abort "写不下运行期所有权记录($IOS_OFFER_STATE) —— 强杀之后将无法自愈, 本次不开通道。"; return 1
  fi
  if ! _ios_offer_ready "/$TOK.mobileconfig" "$want_sha" "$want_len"; then
    _ios_offer_abort "临时 HTTP 没能就绪 —— 端口 $PORT 上没有我们这一份文件(可能被别的服务占着), 未开放任何临时端口。"; return 1
  fi

  # **追加**(add)而不是插到链首: 链首在 `iifname "tailscale0" return` 之前, 在那里放一条
  # 按源地址的放行会踩中 Tailscale 入口隔离判据。
  if ! addout="$(nft -j --echo --handle add rule inet pdg input ip saddr "$CIDR" \
        tcp dport "$PORT" accept comment "$IOS_OFFER_MARK" 2>&1)"; then
    _ios_offer_abort "添加临时放行失败(nft add): $(printf '%s' "$addout" | head -1) —— 通道未开放。"; return 1
  fi
  _IOS_OFFER_HANDLE="$(printf '%s' "$addout" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(1)
for it in d.get("nftables", []):
    r = (it.get("add") or {}).get("rule")
    if isinstance(r, dict) and "handle" in r:
        print(r["handle"]); sys.exit(0)
sys.exit(1)
' 2>/dev/null)"
  if [[ ! "$_IOS_OFFER_HANDLE" =~ ^[0-9]+$ ]]; then
    _ios_offer_abort "nft add 没有回报本轮规则的 handle —— 拿不到撤除凭据, 已回收。"; return 1
  fi
  if ! txt="$(_ios_offer_chain)"; then
    _ios_offer_abort "加完放行后读不回 input 链 —— 无法确认通道状态, 已回收。"; return 1
  fi
  if ! _ios_offer_rule_ok "$txt"; then
    _ios_offer_abort "临时放行不在预期位置(应在 tailscale0 排除之后) —— 已回收。"; return 1
  fi

  qrencode -o /opt/pdg-bot/ios-qr.png "$URL" 2>/dev/null || true
  echo
  c_g "用手机(走【内网卡/蜂窝】, 关 WiFi)扫下面二维码 → Safari 打开 → 安装描述文件:"
  echo; qrencode -t ANSIUTF8 "$URL"; echo
  echo "  链接: $URL"
  for note in "$@"; do echo "  $note"; done
  echo "  (二维码 PNG 已存 /opt/pdg-bot/ios-qr.png)"
  c_y "装好后按回车收尾(10 分钟自动收)…"
  read -t 600 -r _ || true
  if _ios_offer_teardown; then
    trap - EXIT HUP INT TERM
    echo "已关闭临时下载服务。"
    return 0
  fi
  trap - EXIT HUP INT TERM
  echo "❌ 收尾未完成 —— 见上面的诊断; 在人工确认之前不要认为这条通道已经关闭。"
  return 1
}

# 取回上一版: 走的是与 `pdg ios` **同一条**临时下载通道。以前这里只把文件写到服务器上的
# /opt/pdg-bot/, 手机没有任何办法拿到它, 命令却照样说"已取出" —— 于是"取回上一版"实际上
# 只有 Telegram Bot 那条路能用, 而文档和输出都不像是这么回事。
cmd_ios_previous(){
  need_root ios
  ic_gate || return 1
  local st; st="$(_pdg_module iosstate.py)" || { echo "❌ 找不到 iosstate.py, 先跑 pdg update"; return 1; }
  local IP CIDR
  IP="$(_ios_server_ip)"
  CIDR="$(_ios_internal_cidr)"
  [[ -n "$IP" && -n "$CIDR" ]] || { echo "信息不全 (IP=$IP CIDR=$CIDR), 未开放任何临时端口。"; return 1; }
  local OUT rc
  # 会话开场在**生成之前**: 取锁、收上一轮残留、建本轮唯一目录。生成物直接落在那个目录里,
  # 所以不存在第二个只有一半进了所有权记录的 staging —— 强杀之后后继会话按记录就能一次收净。
  _ios_offer_session_begin || return 1
  OUT="$_IOS_OFFER_WWW/prev.mobileconfig"
  # 取字节这一步在 iosstate.py 里过 verified_artifact(): 与记录对不上就拿不到文件, 也就
  # 不会有端口被打开 —— 通道只服务于已经确认过的那一份产物, 和 Bot 那条路一样严。
  # 经 _ios_offer_gen_run 启动: 它关掉锁 fd, 并在会话目录里留下生成者身份 —— 强杀之后
  # 后继会话据此认出它、先停住它, 再删目录, 于是不会被它醒来后重建出的空壳挡住。
  if ! _ios_offer_gen_run python3 "$st" previous --out "$OUT"; then
    _ios_offer_teardown || true
    trap - EXIT HUP INT TERM
    echo "❌ 取不出上一版, 未开放任何临时端口。"; return 1
  fi
  _ios_offer_download "$OUT" "$IP" "$CIDR" \
    "这一份是**上一版**: 只是把旧文件再给你一次, 记录的当前版本不会回退。"
  rc=$?
  return $rc
}

cmd_ios(){
  need_root ios
  # 平台门控: Android 直接拒绝 —— 不装 qrencode、不临时改 nft、不开 8443。
  ic_gate || return 1
  # 子命令。只看记录的那几个不开端口; previous 要把文件送到手机上, 走与本函数同一条通道。
  # 无参数 = 生成并临时提供下载。
  case "${1:-}" in
    status|diff|ack|recover|repair) cmd_ios_state "$@"; return $?;;
    previous) shift; cmd_ios_previous "$@"; return $?;;
  esac
  local TMPL="$IOS_TMPL"
  [[ -f "$TMPL" ]] || { echo "缺少 $TMPL, 先装好 PrivDNS Gateway"; return 1; }
  # 取 DoT 主机名(证书 CN)/ 公网 IP / 内网卡段
  local HOST IP CIDR
  HOST="$(_ios_dot_host)"
  IP="$(_ios_server_ip)"
  CIDR="$(_ios_internal_cidr)"
  [[ -n "$HOST" && -n "$IP" && -n "$CIDR" ]] || { echo "信息不全 (HOST=$HOST IP=$IP CIDR=$CIDR)"; return 1; }

  # 生成走 iosstate.py(内部再调 iosprofile.py)—— 和 Bot 的「📱 iOS 描述文件」是同一份实现,
  # 同一份记录。以前这里是四个占位符的 sed 替换: 每次现取随机 UUID, WLOC 开着也不附根证书,
  # 不支持强制直连 SSID。于是"用命令行生成的"和"用 bot 生成的"内容不一样、身份也不一样,
  # 而两处都没提示过这件事 —— 用户手机上就这么一份一份堆起来。
  local ST; ST="$(_pdg_module iosstate.py)" || { echo "❌ 找不到 iosstate.py, 先跑 pdg update"; return 1; }
  local LEGACY=() ans=""
  if [[ ! -s /etc/privdns-gateway/ios-profile.json ]]; then
    # 服务器没有任何办法知道这台网关以前有没有发过旧版(随机身份)描述文件, 而用户知道。
    # 与其猜, 不如问 —— 猜错的代价是用户手机上悄悄多出一个永远不会被更新的描述文件。
    echo
    c_y "首次启用受管描述文件。以前在这台网关上装过 PrivDNS Gateway 的 iOS 描述文件吗?"
    echo "  装过 → 旧版每次都是随机身份, iOS 会把新的当成**另一个**描述文件, 需要先手工删掉旧的。"
    if [[ -n "${PDG_IOS_LEGACY:-}" ]]; then
      ans="$PDG_IOS_LEGACY"          # 非交互场景(装机脚本 / 测试)显式给出, 不在这里卡住
    else
      printf "装过请输入 y, 没装过按回车: "
      read -r -t 120 ans || ans=""
    fi
    [[ "$ans" == [yY]* ]] && LEGACY=(--legacy)
  fi
  local OUT rc
  # 会话开场在**生成之前**: 取锁、收上一轮残留、建本轮唯一目录。生成物直接落在那个目录里,
  # 所以不存在第二个只有一半进了所有权记录的 staging —— 强杀之后后继会话按记录就能一次收净。
  _ios_offer_session_begin || return 1
  OUT="$_IOS_OFFER_WWW/gen.mobileconfig"
  # 经 _ios_offer_gen_run 启动(理由同 cmd_ios_previous)。
  if ! _ios_offer_gen_run python3 "$ST" generate --dot-host "$HOST" --server-ip "$IP" \
        --template "$TMPL" --out "$OUT" "${LEGACY[@]}"; then
    _ios_offer_teardown || true
    trap - EXIT HUP INT TERM
    echo "❌ 生成描述文件失败, 未开放任何临时端口。"; return 1
  fi
  _ios_offer_download "$OUT" "$IP" "$CIDR" "DoT:  $HOST"
  rc=$?
  return $rc
}
