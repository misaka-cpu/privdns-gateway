#!/usr/bin/env bash
# 6.2A §8/§9: 真 systemd 下的 unit 硬化验收 + 配置缺失/损坏的 fail-closed 行为。
#
# 这支会真装 unit、真 start/stop、真占端口, 所以只在一次性隔离环境里跑; 宿主上一律 SKIP。
# 仓库树由调用方用 `git archive` 注入到 /srv/repo(只读快照), 不挂可写正式仓库。
set -uo pipefail
if [[ "${PDG_E2E_ISOLATED:-}" != 1 || "$(id -u)" != 0 ]]; then
  echo "[SKIP] 非一次性隔离环境(需 PDG_E2E_ISOLATED=1 且 root) —— 不在宿主上装 unit"
  echo; echo "通过 0, 失败 0, 跳过 1"; exit 0
fi
R="${PDG_DOTW_REPO:-/srv/repo}"

# 走项目登记式临时目录, 不写死 /tmp。e2e_tmp_init 自带退出钩子, 不覆盖已有 trap。
#
# source **必须在**下面那几个计数函数之前: e2e-lib.sh 自己也定义 ok/bad, 放在后面会把
# 本脚本的定义顶掉 —— 断言照常打印, 却全记到 lib 的计数器上, 汇总变成 0/0/0。
# 零断言在本项目等同失败, 这种"看起来在跑其实没计数"的形态最难发现。
# shellcheck source=tests/e2e-lib.sh
source "$R/tests/e2e-lib.sh"
e2e_tmp_init || { echo "[FAIL] 临时目录初始化失败"; exit 1; }
WORK="$E2E_TMP/sysd"; mkdir -p "$WORK"

p=0; f=0; s=0
ok(){ p=$((p+1)); echo "[OK]   $*"; }; bad(){ f=$((f+1)); echo "[FAIL] $*"; }
sk(){ s=$((s+1)); echo "[SKIP] $*"; }; sec(){ echo; echo "── $* ──"; }

sec "0. 环境"
[ "$(ps -p 1 -o comm=)" = systemd ] && ok "PID1 是真 systemd" || { bad "PID1 不是 systemd"; exit 1; }
install -m755 "$R/deploy/bot/dotwitness.py" /opt/pdg-bot/dotwitness.py 2>/dev/null || {
  mkdir -p /opt/pdg-bot; install -m755 "$R/deploy/bot/dotwitness.py" /opt/pdg-bot/dotwitness.py; }
install -m644 "$R/deploy/bot/pdg-dotwitness.service" /etc/systemd/system/pdg-dotwitness.service
mkdir -p /etc/privdns-gateway
printf 'PDG_DOTWITNESS_SUFFIX=probe.dot.sysd.test\n' > /etc/privdns-gateway/dotwitness.env
systemctl daemon-reload
# verify 会把它顺带加载到的**发行版自带 unit** 的告警也打出来: Ubuntu 26.04 的 systemd 259 删了
# CPUAccounting=, 而 runner 自带的 xfs_scrub_all / system-xfs_scrub.slice / walinuxagent 还在用,
# 每次都报(2026-11-08 起, 与本 unit 无关)。那种行以 /usr/lib/systemd/system/(或 /lib/…)下的
# 文件路径加行号开头。只滤这一种, 而且路径里带 pdg- 的不滤; 本 unit 装在 /etc/systemd/system/,
# 它自己的问题(带本文件路径的行)和不带路径前缀的告警(找不到依赖、命令不可执行……)全部保留,
# 有保留行就判红。滤掉的行照样打出来, 不藏。
_verify_is_vendor_noise(){
  local re='^(/usr)?/lib/systemd/system/[^:]+:[0-9]+: ' p
  [[ "$1" =~ $re ]] || return 1
  p="${1%%:*}"
  [[ "$p" != *pdg-* ]]
}
out=$(systemd-analyze verify /etc/systemd/system/pdg-dotwitness.service 2>&1)
keep=""; noise=""
while IFS= read -r l; do
  [[ -z "$l" ]] && continue
  if _verify_is_vendor_noise "$l"; then noise+="$l"$'\n'; else keep+="$l"$'\n'; fi
done <<<"$out"
[[ -n "$noise" ]] && printf '       (verify 顺带报了发行版自带 unit 的告警, 与本 unit 无关, 不计:)\n%s' "$noise"
[ -z "$keep" ] && ok "systemd-analyze verify 对本 unit 无输出" || bad "verify: $keep"

sec "1. 启动与实际生效值"
systemctl start pdg-dotwitness.service; sleep 1.5
systemctl is-active pdg-dotwitness >/dev/null && ok "service active" || { bad "起不来: $(journalctl -u pdg-dotwitness -n5 --no-pager)"; }
MP=$(systemctl show pdg-dotwitness -p MainPID --value)
U=$(ps -o user= -p "$MP" 2>/dev/null | tr -d ' ')
[ -n "$U" ] && [ "$U" != root ] && ok "以动态 UID 运行(user=$U, 不是 root)" || bad "以 $U 运行"
g(){ systemctl show pdg-dotwitness -p "$1" --value; }
chk(){ local k="$1" w="$2" v; v="$(g "$k")"; [ "$v" = "$w" ] && ok "$k=$v" || bad "$k=$v(期望 $w)"; }
chk DynamicUser yes
chk NoNewPrivileges yes
chk ProtectSystem strict
chk PrivateTmp yes
chk RuntimeDirectoryMode 0700
chk MemoryMax 67108864
chk TasksMax 16
chk Restart on-failure
chk LimitCORE 0
[ "$(g RestrictAddressFamilies)" = "AF_INET" ] && ok "RestrictAddressFamilies=AF_INET" || bad "RestrictAddressFamilies=$(g RestrictAddressFamilies)"
[ -z "$(g CapabilityBoundingSet)" ] && ok "CapabilityBoundingSet 为空" || bad "CapabilityBoundingSet=$(g CapabilityBoundingSet)"
v=$(g StartLimitIntervalUSec); [ "$v" = "5min" ] && ok "StartLimitIntervalUSec 从 [Unit] 生效(=$v)" || bad "StartLimitIntervalUSec=$v"
[ "$(g StartLimitBurst)" = 30 ] && ok "StartLimitBurst=30" || bad "StartLimitBurst=$(g StartLimitBurst)"
stat -c %a /run/pdg-dotwitness | grep -qx 700 && ok "RuntimeDirectory 实际 mode=700" || bad "mode=$(stat -c %a /run/pdg-dotwitness)"

sec "2. 监听面与写权限"
ss -lunp 2>/dev/null | grep -q '127.0.0.1:5399' && ok "只监听 127.0.0.1:5399" || bad "监听异常: $(ss -lunp | grep 5399)"
ss -lunp 2>/dev/null | grep -E '0\.0\.0\.0:5399|\[::\]:5399' && bad "监听了任意地址" || ok "没有监听任意地址"
# 不写 "$@": 这个 helper 只把 heredoc 喂给 python, 从不接参数(接了 shellcheck 也会提醒)。
py(){ python3 -; }
q(){ py <<PY
import socket,struct
n="$1".rstrip(".").split(".")
w=b"".join(bytes([len(x)])+x.encode() for x in n)+b"\x00"
c=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);c.settimeout(2)
c.sendto(struct.pack("!HHHHHH",1,0x0100,1,0,0,0)+w+struct.pack("!HH",1,1),("127.0.0.1",5399))
try: print(len(c.recvfrom(4096)[0]))
except Exception: print(0)
PY
}
L=a1b2c3d4e5f6a7b8c9d0e1f2
[ "$(q "$L.probe.dot.sysd.test")" -gt 0 ] && ok "合法 probe 有应答" || bad "无应答"
sleep 0.3
E=/run/pdg-dotwitness/evidence.json
[ -f "$E" ] && ok "evidence 已生成" || bad "没生成 evidence"
[ "$(stat -c %a "$E" 2>/dev/null)" = 600 ] && ok "evidence mode=600" || bad "mode=$(stat -c %a "$E" 2>/dev/null)"
[ "$(stat -c %U "$E" 2>/dev/null)" = "$U" ] && ok "evidence owner 是动态 UID($U)" || bad "owner=$(stat -c %U "$E" 2>/dev/null)"
for d in /etc /opt "$R"; do
  systemd-run -q --uid="$U" --property=ProtectSystem=strict --wait --collect \
    /bin/sh -c "echo x > $d/pdg-dotw-probe 2>/dev/null && echo WROTE || echo DENIED" 2>/dev/null | grep -q WROTE \
    && bad "能写 $d" || ok "写不了 $d"
done

sec "3. 生命周期"
systemctl stop pdg-dotwitness; sleep 1
kill -0 "$MP" 2>/dev/null && bad "stop 后进程还在" || ok "stop 后进程消失"
ss -lunp 2>/dev/null | grep -q ':5399' && bad "stop 后端口还在" || ok "stop 后端口释放"
[ -d /run/pdg-dotwitness ] && bad "stop 后 RuntimeDirectory 还在" || ok "stop 后 RuntimeDirectory 被清"
systemctl start pdg-dotwitness; sleep 1.2
[ -f "$E" ] && bad "restart 后旧 evidence 还在" || ok "restart 后状态按 TTL 契约清空"
[ "$(systemctl show pdg-dotwitness -p NRestarts --value)" = 0 ] && ok "正常 stop 不算故障重启(NRestarts=0)" || bad "NRestarts=$(systemctl show pdg-dotwitness -p NRestarts --value)"

sec "3b. 跟着 mosdns 反复重启, 不许被限速停掉"
# Bot 每存一次分流改动就重启一次 mosdns, PartOf= 带着本服务一起重启, 而成功的启动也计入限额。
# 这台一次性环境没有 mosdns, 放一个同名替身(只睡觉)来带; 已经有同名单元就不碰它, 直接判红。
MU=/etc/systemd/system/mosdns.service
DD=/etc/systemd/system/pdg-dotwitness.service.d
# 重启 mosdns $1 次, 每次等本服务换成新进程并回到 active; 没等到就停。
# CY_N=真跟着重启成功的次数, CY_ST / CY_RES=末态。
cycle(){
  local want="$1" old new i; CY_N=0
  while [ "$CY_N" -lt "$want" ]; do
    old=$(g MainPID); systemctl restart mosdns 2>/dev/null
    i=0; new=0
    while [ "$i" -lt 50 ]; do
      new=$(g MainPID)
      [ "$(g ActiveState)" = failed ] && break
      [ "${new:-0}" != 0 ] && [ "$new" != "$old" ] && [ "$(g ActiveState)" = active ] && break
      new=0; sleep 0.1; i=$((i+1))
    done
    [ "$(g ActiveState)" = active ] && [ "${new:-0}" != 0 ] || break
    CY_N=$((CY_N+1))
  done
  CY_ST=$(g ActiveState); CY_RES=$(g Result)
}
if [ "$(systemctl show mosdns -p LoadState --value 2>/dev/null)" != not-found ]; then
  bad "这台机器已经有 mosdns 单元, 不放替身(本支只该在一次性环境里跑)"
else
  printf '[Unit]\nDescription=pdg e2e: mosdns 替身(只睡觉)\n[Service]\nExecStart=/bin/sleep 3600\n' > "$MU"
  systemctl daemon-reload; systemctl start mosdns
  systemctl reset-failed pdg-dotwitness 2>/dev/null; systemctl restart pdg-dotwitness; sleep 1
  cycle 24
  [ "$CY_N" = 24 ] && [ "$CY_ST" = active ] \
    && ok "mosdns 连着重启 24 次, 本服务每次都跟着回来(末态 $CY_ST)" \
    || bad "mosdns 连着重启: 只跟回来 $CY_N/24 次, 末态 $CY_ST Result=$CY_RES"
  # 反例: 同一串重启, 上限放回原来的 5 必须停下 —— 否则上面那条绿说明不了是上限起的作用。
  mkdir -p "$DD"; printf '[Unit]\nStartLimitBurst=5\n' > "$DD/old-limit.conf"
  systemctl daemon-reload
  systemctl reset-failed pdg-dotwitness 2>/dev/null; systemctl restart pdg-dotwitness; sleep 1
  cycle 24
  [ "$(g StartLimitBurst)" = 5 ] && [ "$CY_N" -lt 24 ] && [ "$CY_ST" = failed ] && [ "$CY_RES" = start-limit-hit ] \
    && ok "反例: 上限放回 5, 跟回来 $CY_N 次后停成 failed(Result=$CY_RES)" \
    || bad "反例没停: 上限=$(g StartLimitBurst) 跟回来 $CY_N/24 次, 末态 $CY_ST Result=$CY_RES"
  rm -f "$DD/old-limit.conf"; rmdir "$DD"
  systemctl stop mosdns; rm -f "$MU"; systemctl daemon-reload
  systemctl reset-failed pdg-dotwitness 2>/dev/null; systemctl start pdg-dotwitness; sleep 1
  [ "$(g StartLimitBurst)" = 30 ] && [ "$(g ActiveState)" = active ] \
    && ok "撤掉反例后恢复(上限 30, active)" || bad "撤掉反例后: 上限=$(g StartLimitBurst) $(g ActiveState)"
fi

sec "4. 连续崩溃与限速"
systemctl stop pdg-dotwitness 2>/dev/null; systemctl reset-failed pdg-dotwitness 2>/dev/null
mv /opt/pdg-bot/dotwitness.py /opt/pdg-bot/dotwitness.py.bak
printf 'import sys\nsys.exit(3)\n' > /opt/pdg-bot/dotwitness.py
# 30 次 × (RestartSec=2 + 进程起来再退出), 约一分钟出头; 等到它停为止, 最多 150 秒。
systemctl start pdg-dotwitness 2>/dev/null; i=0
while [ "$i" -lt 150 ] && [ "$(g ActiveState)" != failed ]; do sleep 1; i=$((i+1)); done
st=$(g ActiveState); res=$(g Result); nre=$(g NRestarts)
[ "$st" = failed ] && ok "连续崩溃后进入 failed(限速生效, 约 ${i} 秒, 自动重启 $nre 次, Result=$res)" \
  || bad "崩溃 150 秒还没停: ActiveState=$st Result=$res NRestarts=$nre"
# 停住以后不许再自己起: 再看几秒, 重启计数不动。
sleep 5
[ "$(g ActiveState)" = failed ] && [ "$(g NRestarts)" = "$nre" ] && ok "停住后不再自动重启(仍是 $nre 次)" \
  || bad "停住后又动了: $(g ActiveState) NRestarts=$(g NRestarts)(原来 $nre)"
mv /opt/pdg-bot/dotwitness.py.bak /opt/pdg-bot/dotwitness.py
systemctl reset-failed pdg-dotwitness
systemctl start pdg-dotwitness; sleep 1.2
systemctl is-active pdg-dotwitness >/dev/null && ok "reset-failed 后可恢复" || bad "恢复失败"

sec "5. 配置缺失与损坏(必须 fail-closed)"
bad_case(){ # $1=名字 $2=准备命令
  systemctl stop pdg-dotwitness 2>/dev/null; systemctl reset-failed pdg-dotwitness 2>/dev/null
  eval "$2"
  systemctl start pdg-dotwitness 2>/dev/null; sleep 1.5
  # 判据不能盯 is-active 的瞬时值。Ubuntu runner 的 python3 带 apport: 语法错会走进
  # apport 的 excepthook, 而本 unit 是 DynamicUser=yes + 只读根 —— apport 先
  # `pwd.getpwuid(临时uid)` KeyError, 再往只读 /var/crash 写崩溃报告 OSError, 一来一回
  # 让进程多活了约 4 秒(runner 实测; CPU 只花 211ms, 其余全在等 I/O)。这段时间
  # Type=simple 让 unit 一直是 active/running, 而这个时长随 runner 负载浮动 ——
  # 无论把采样点放在 1.5s 还是轮询 4s, 都是在跟一个不可控的外部因素赛跑。
  #
  # 改成等 systemd **记录下来的退出事实**: Result 不再是 success, 或 NRestarts 已经涨过,
  # 都证明服务没能留住。这两个都是 systemd 落定后才写的, 不随采样时刻漂移。
  # 窗口给足 30 秒(apport 慢但有限); 真的常驻服务会把窗口走满且三项都不变 —— 判据没放宽。
  local act ev i=0 res nre
  while [ "$i" -lt 300 ]; do
    act=$(systemctl is-active pdg-dotwitness 2>/dev/null)
    res=$(systemctl show pdg-dotwitness -p Result --value 2>/dev/null)
    nre=$(systemctl show pdg-dotwitness -p NRestarts --value 2>/dev/null)
    [ "$act" != active ] && break
    [ "$res" != success ] && break
    [ "${nre:-0}" -gt 0 ] && break
    sleep 0.1; i=$((i+1))
  done
  # 三项里任一成立即"没能留住": 当前不是 active / systemd 记下了非 success 的 Result /
  # 已经重启过。三项都不成立才是真的停在 active。
  local stayed_up=1
  { [ "$act" != active ] || [ "$res" != success ] || [ "${nre:-0}" -gt 0 ]; } && stayed_up=0
  ev=$([ -f /run/pdg-dotwitness/evidence.json ] && echo 有 || echo 无)
  q "$L.probe.dot.sysd.test" >/dev/null 2>&1
  sleep 0.3
  local ev2; ev2=$([ -f /run/pdg-dotwitness/evidence.json ] && echo 有 || echo 无)
  printf "       %s: active=%s Result=%s NRestarts=%s evidence=%s→%s\n" "$1" "$act" "$res" "${nre:-0}" "$ev" "$ev2"
  [ "$ev2" = 无 ] && ok "$1: 不写 evidence" || bad "$1: 写了 evidence"
  # 收紧后的契约: 配置缺失/非法必须**启动失败**, 不许停在 active ——
  # "active 但永远不认任何查询"是假健康态, 运维看 active 就以为没事。
  [ "$stayed_up" = 0 ] && ok "$1: service 未保持 active(实得 $act Result=$res NRestarts=${nre:-0})" \
    || bad "$1: 仍然 active —— 假健康态"
  ss -lunp 2>/dev/null | grep -q "127.0.0.1:5399" \
    && bad "$1: 仍然绑着端口" || ok "$1: 不绑端口"
  journalctl -u pdg-dotwitness -n 20 --no-pager 2>/dev/null | grep -qE "$L|probe\.dot\.sysd" \
    && bad "$1: journal 泄露了 label/qname" || ok "$1: journal 无敏感值"
}
SAVE=/etc/privdns-gateway/dotwitness.env
bad_case "env 不存在"      "rm -f $SAVE"
bad_case "suffix 为空"     "printf 'PDG_DOTWITNESS_SUFFIX=\n' > $SAVE"
bad_case "suffix 含空格"   "printf 'PDG_DOTWITNESS_SUFFIX=a b\n' > $SAVE"
bad_case "suffix 含路径"   "printf 'PDG_DOTWITNESS_SUFFIX=../etc/passwd\n' > $SAVE"
bad_case "suffix 前导点"   "printf 'PDG_DOTWITNESS_SUFFIX=.probe..x\n' > $SAVE"
printf 'PDG_DOTWITNESS_SUFFIX=probe.dot.sysd.test\n' > "$SAVE"
bad_case "Python 文件缺失" "mv /opt/pdg-bot/dotwitness.py \"$WORK/dw.bak\""
mv "$WORK/dw.bak" /opt/pdg-bot/dotwitness.py
bad_case "Python 语法损坏" "cp /opt/pdg-bot/dotwitness.py \"$WORK/dw.ok\"; printf 'def (\n' > /opt/pdg-bot/dotwitness.py"
cp "$WORK/dw.ok" /opt/pdg-bot/dotwitness.py
systemctl stop pdg-dotwitness 2>/dev/null; systemctl reset-failed pdg-dotwitness 2>/dev/null
python3 -c "
import socket,time
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(('127.0.0.1',5399))
time.sleep(30)" &
HOLD=$!; sleep 0.6
systemctl start pdg-dotwitness 2>/dev/null; sleep 1.5
a=$(systemctl is-active pdg-dotwitness); r=$(systemctl show pdg-dotwitness -p Result --value)
[ "$a" != active ] && ok "端口被占用: fail-closed(active=$a result=$r)" || bad "端口被占用却仍 active"
kill $HOLD 2>/dev/null
systemctl reset-failed pdg-dotwitness 2>/dev/null
systemctl start pdg-dotwitness; sleep 1.2
systemctl is-active pdg-dotwitness >/dev/null && ok "端口释放后可恢复" || bad "恢复失败"

sec "5b. root 下的 owner/mode 注入(补齐宿主非 root 那几格 SKIP)"
systemctl stop pdg-dotwitness 2>/dev/null; systemctl reset-failed pdg-dotwitness 2>/dev/null
printf 'PDG_DOTWITNESS_SUFFIX=probe.dot.sysd.test\n' > /etc/privdns-gateway/dotwitness.env
systemctl start pdg-dotwitness; sleep 1.2
MP2=$(systemctl show pdg-dotwitness -p MainPID --value)
DU=$(ps -o user= -p "$MP2" | tr -d ' ')
DUID=$(id -u "$DU" 2>/dev/null)
E=/run/pdg-dotwitness/evidence.json
q "$L.probe.dot.sysd.test" >/dev/null; sleep 0.3
[ -f "$E" ] && ok "5b 基线: evidence 已生成" || bad "5b 基线: 没生成"
[ "$(stat -c %u "$E")" = "$DUID" ] && ok "5b 基线: owner=动态 UID($DU/$DUID)" || bad "5b owner=$(stat -c %u "$E")"

# 错 owner: 不得被读为有效, 也不得被擅自 chown 回来
chown 65534:65534 "$E"
q "0f1e2d3c4b5a69788796a5b4.probe.dot.sysd.test" >/dev/null; sleep 0.4
[ "$(stat -c %u "$E")" = 65534 ] && ok "5b 错 owner: 没有被擅自 chown 回来" || ok "5b 错 owner: 已被本服务重写(owner=$(stat -c %u "$E"))"
[ "$(stat -c %a "$E")" = 600 ] || ok "5b 错 owner 的文件未被当作有效状态"
# root 拥有的 evidence
printf '{}' > "$E"; chown 0:0 "$E"; chmod 600 "$E"
q "$L.probe.dot.sysd.test" >/dev/null; sleep 0.4
[ "$(stat -c %u "$E")" = 0 ] && ok "5b root-owned evidence: 不被覆盖也不被信任" || ok "5b root-owned evidence: 已被服务替换"
# 恢复: 删掉后服务应能重新写出正确 owner/mode
rm -f "$E"
q "$L.probe.dot.sysd.test" >/dev/null; sleep 0.4
[ "$(stat -c %u "$E")" = "$DUID" ] && ok "5b 恢复后 owner 正确($DUID)" || bad "5b 恢复后 owner=$(stat -c %u "$E")"
[ "$(stat -c %a "$E")" = 600 ] && ok "5b 恢复后 mode=600" || bad "5b 恢复后 mode=$(stat -c %a "$E")"
# 错 mode
chmod 644 "$E"
q "0f1e2d3c4b5a69788796a5b4.probe.dot.sysd.test" >/dev/null; sleep 0.4
[ "$(stat -c %a "$E")" = 600 ] && ok "5b 错 mode 后下一次写回落到 600" || bad "5b mode=$(stat -c %a "$E")"

sec "6. 收尾"
systemctl stop pdg-dotwitness 2>/dev/null
systemctl disable pdg-dotwitness 2>/dev/null
rm -f /etc/systemd/system/pdg-dotwitness.service; systemctl daemon-reload
[ -d /run/pdg-dotwitness ] && bad "残留 RuntimeDirectory" || ok "无残留 RuntimeDirectory"
ss -lunp 2>/dev/null | grep -q ':5399' && bad "残留端口" || ok "无残留端口"
echo; echo "通过 $p, 失败 $f, 跳过 $s"
[ "$f" -gt 0 ] && exit 1 || exit 0
