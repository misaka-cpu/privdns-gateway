#!/usr/bin/env bash
# `pdg ssh-source tailnet` 放行的 UDP 端口必须**跟着 tailscaled 实际配置的端口走**。
#
# 41641 是 Tailscale 的官方默认值, 但它是可配的 —— Debian 12 上来自 /etc/default/tailscaled
# 的 `PORT=`, unit 经 EnvironmentFile 传给 `tailscaled --port=${PORT}`。项目里那个数字一直是
# 硬编码常量, 生成规则时从不读那份文件。
#
# 后果是**双向失效**, 而且从配置上完全看不出两者有关系:
#   · 41641 那条没有监听者, 成了永远不会有人应答的陈旧放行;
#   · 真正在用的端口被 input 链的 policy drop 挡掉。
# 于是 `pdg ssh-source tailnet` 当初要消除的冷启动窗口原样回来: 空闲几小时后出事想连进去,
# 第一次 SSH 必超时 —— 而这正是这条命令存在的全部理由。
#
# doctor 早就能看见这件事(check_tailnet_direct_port), 但它只会告诉你"本命令不会替你处理"。
# 这一支要的是让命令自己处理。
#
# 还有一处更隐蔽的: 切回 `any` 时删规则是**按端口号 41641 匹配**的。自定义端口下那条删不掉,
# 于是"已恢复对全网放行"说完, 机器上还留着一条没人知道的 UDP 放行。
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
pass=0; nfail=0
ok(){   echo "[OK]   $1"; pass=$((pass+1)); }
bad(){  echo "[FAIL] $1"; nfail=$((nfail+1)); }

# pdg.sh 的函数闭包。顶层常量整体注入(沙箱没给才用生产默认) —— 见 test-adblock-sources.sh
# 里那段说明: 只抽函数会漏掉顶层赋值, 而 pdg.sh 跑在 set -u 下, 漏一个就在某条分支上炸。
CLOSURE="$WORK/closure.sh"; : > "$CLOSURE"
extract(){
  local ln; ln="$(grep -n "^$1()" "$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")" | head -1 | cut -d: -f1)" || return 1
  [[ -n "$ln" ]] || return 1
  sed -n "${ln},/^}/p" "$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")"
}
for fn in _fw_tailnet_direct _ssh_source_rewrite _ssh_ts_probe _ssh_ts_port _ssh_ts_why _ssh_ts_accept; do
  extract "$fn" >> "$CLOSURE" 2>/dev/null || true      # 后两个是本支要新增的, 现在抽不到
  echo >> "$CLOSURE"
done
# `=(` 开头的是**多行数组**赋值(_PLAT_IOS_REQUIRED), 逐行改写会把它切碎, 整个闭包从那里
# 语法错、后面的定义全部丢失 —— 而表现是"函数没定义、输出全空", 看不出根因在这里。跳过它们。
grep -E '^[A-Z_][A-Z0-9_]*=' "$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")" \
  | grep -vE '^[A-Z_][A-Z0-9_]*=\(' \
  | sed -E 's/^([A-Z_][A-Z0-9_]*)=(.*)$/\1="${\1:-}"; [[ -z "${\1}" ]] \&\& \1=\2/' >> "$CLOSURE"
# 闭包必须**能整份解析**。上面那类切碎一旦再发生, 这里立刻判死 —— 否则后面每一格都在
# 空输出上打转, 而空输出恰好能骗过"不含 41641"之类的否定断言。
bash -n "$CLOSURE" || { bad "闭包语法坏了 —— 后面所有断言都不作数"; echo "通过 $pass, 失败 $nfail"; exit 1; }

# tailscaled 配置的假根。TAILSCALED_DEFAULTS 指到这里, 生产代码必须读它而不是写死。
mkdefaults(){ mkdir -p "$WORK/etc/default"; printf '%s\n' "$1" > "$WORK/etc/default/tailscaled"; }

run(){    # $1=要跑的 body; 在闭包里跑, 假根经环境变量传入
  ( set +e
    TAILSCALED_DEFAULTS="$WORK/etc/default/tailscaled"; export TAILSCALED_DEFAULTS
    PDG_REPO_ROOT="$ROOT"; export PDG_REPO_ROOT
    REPO_DIR="$ROOT"; export REPO_DIR
    # shellcheck source=/dev/null
    # shellcheck source=/dev/null
    source "$CLOSURE"
    eval "$1" )
}

echo "══ 1. 默认端口(没有 PORT= 赋值)仍是 41641 ══"
mkdefaults '# 空配置'
out="$(run '_fw_tailnet_direct x')"
{ [[ -n "$out" ]] && [[ "$out" == *'udp dport 41641 accept'* ]]; } \
  && ok "没配 PORT 时沿用官方默认 41641(实得: $out)" || bad "默认端口不对: ${out:-<空>}"

echo
echo "══ 2. 自定义端口必须被跟上 ══"
mkdefaults 'PORT="51820"'
out="$(run '_fw_tailnet_direct x')"
[[ "$out" == *'udp dport 51820 accept'* ]] \
  && ok "PORT=51820 时放行 51820" || bad "没跟上自定义端口, 实得: $out"
# 空输出也"不含 41641" —— 所以必须先要求它确实生成了一条放行, 否则这条是空断言。
{ [[ "$out" == *'udp dport'* ]] && [[ "$out" != *41641* ]]; } \
  && ok "不再同时留着 41641 那条陈旧放行" || bad "还带着 41641 或压根没出规则: ${out:-<空>}"

echo
echo "══ 3. PORT= 后面的赋值覆盖前面的(EnvironmentFile 语义)══"
mkdefaults 'PORT=1111
# 注释里的 PORT=2222 不算
PORT=3333'
out="$(run '_fw_tailnet_direct x')"
[[ "$out" == *'udp dport 3333 accept'* ]] \
  && ok "取最后一条赋值(3333), 不是第一条" || bad "覆盖语义不对, 实得: $out"

echo
echo "══ 4. 取不到合法端口时退回默认, 不能生成坏规则 ══"
for bad_val in 'PORT=abc' 'PORT=99999' 'PORT='; do
  mkdefaults "$bad_val"
  out="$(run '_fw_tailnet_direct x')"
  [[ "$out" == *'udp dport 41641 accept'* ]] \
    && ok "[$bad_val] 退回 41641" || bad "[$bad_val] 生成了坏规则: $out"
done

echo
echo "══ 5. 未收紧为 tailnet 时不放行任何端口 ══"
mkdefaults 'PORT=51820'
out="$(run '_fw_tailnet_direct ""')"
[[ "$out" != *'udp dport'* && "$out" == *'#'* ]] \
  && ok "空匹配 → 渲染成注释, 不放行" || bad "不该放行却放行了: $out"

echo
echo "══ 6. 切回 any 时, 自定义端口那条也必须被删掉 ══"
mkdefaults 'PORT=51820'
cat > "$WORK/nft.in" <<'NFT'
table inet pdg {
  chain input {
    iifname "tailscale0" tcp dport { 22 } accept
    udp dport 51820 accept comment "pdg-tailnet-direct"
  }
}
NFT
run '_ssh_source_rewrite any "'"$WORK"'/nft.in" "'"$WORK"'/nft.out"' >/dev/null 2>&1
if [[ -f "$WORK/nft.out" ]]; then
  grep -q 'pdg-tailnet-direct' "$WORK/nft.out" \
    && bad "切回 any 后仍残留一条无人知晓的 UDP 放行: $(grep 'pdg-tailnet-direct' "$WORK/nft.out")" \
    || ok "切回 any 时按 comment 删除, 自定义端口那条也清掉了"
  grep -qE '^[[:space:]]*tcp dport \{ 22 \} accept$' "$WORK/nft.out" \
    && ok "SSH 放行同时恢复成对全网" || bad "SSH 那行没恢复"
else
  bad "_ssh_source_rewrite 没产出文件(函数抽不到?)"
fi

echo
echo "══ 7. 状态显示与幂等判据也不许按端口号认 ══"
# 这两处不是文案问题, 是**判据**:
#   · _ssh_source_show 按 41641 找放行 —— 自定义端口下会报"41641 未放行, 跑一次 tailnet 修复",
#     而跑完还是这句, 用户被指向一个修不好的循环。
#   · `ssh-source tailnet` 的"已经是 tailnet"判据同样按 41641 找 —— 自定义端口下判成"还没收紧",
#     于是又走一遍 apply(幸好 rewrite 那边幂等), 并再次起自动回退定时器。
_pdgsh="$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")"
_show_body="$(sed -n '/^_ssh_source_show()/,/^}/p' "$_pdgsh")"
grep -qE 'udp dport 41641' <<<"$_show_body" \
  && bad "_ssh_source_show 仍按 41641 认放行" || ok "_ssh_source_show 不按端口号认"
grep -qE 'pdg-tailnet-direct' <<<"$_show_body" \
  && ok "_ssh_source_show 按 comment 认" || bad "_ssh_source_show 没有按 comment 认"

_tail_arm="$(sed -n '/^    tailnet)/,/^      _ssh_source_apply tailnet/p' "$_pdgsh")"
grep -qE 'udp dport 41641' <<<"$_tail_arm" \
  && bad "「已经是 tailnet」的幂等判据仍按 41641 认" || ok "幂等判据不按端口号认"

echo
echo "══ 8. 「按默认处理」的提示必须真的能触发 ══"
# `$(_ssh_ts_port)` 是**子 shell** —— 函数里给全局变量赋的值回不到父进程。第一版就是这么写的:
# 提示语句在, 条件永远为假, 于是端口取不到时用户什么也看不到, 而防火墙已经按 41641 放行了。
# 死代码比没有代码更坏: 读代码的人以为这件事被覆盖了。
mkdefaults 'PORT=abc'
why="$(run '_ssh_ts_why')"
[[ -n "$why" ]] && ok "取不到端口时给得出原因(实得: $why)" || bad "原因是空的 —— 提示永远不会触发"
mkdefaults 'PORT=51820'
why2="$(run '_ssh_ts_why')"
[[ -z "$why2" ]] && ok "端口取到时原因为空(不虚报)" || bad "端口明明取到了却报了原因: $why2"

echo
echo "══ 9. 端口解析只有一份实现(不许 shell 里再造一个)══"
# checks.py 的 _tailscaled_port 是唯一真源: EnvironmentFile 的覆盖语义、引号、范围校验
# 都在那儿写好了。shell 里再写一遍正则, 两份迟早对不上 —— 而对不上的表现是防火墙放行了
# 一个没人监听的端口, 不会有任何报错。
_probe_body="$(sed -n "/^_ssh_ts_probe()/,/^}/p" "$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")")"
grep -q '_tailscaled_port' <<<"$_probe_body" \
  && ok "_ssh_ts_probe 复用 checks.py 的 _tailscaled_port" \
  || bad "_ssh_ts_probe 没有复用 checks.py 的解析器(或函数不存在)"
# 端口派生这一处不许在 shell 里再造一份解析 —— 那就是漂移的起点。
# 范围只取 `_ssh_ts_*` 三个函数体: 全文扫会扫到 PDG_RESCUE_PORT 之类完全无关的行(第一版
# 就是这么误报的), 那种红灯除了让人学会忽略它以外没有别的作用。
_ts_bodies="$(sed -n '/^_ssh_ts_probe()/,/^}/p;/^_ssh_ts_port()/,/^}/p;/^_ssh_ts_why()/,/^}/p' \
              "$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")")"
[[ -n "$_ts_bodies" ]] && ok "抽得到 _ssh_ts_* 函数体" || bad "抽不到 _ssh_ts_* 函数体, 这一格不作数"
_shellparse="$(grep -nE '(grep|sed|awk|cut)[^#]*PORT' <<<"$_ts_bodies" | grep -vE '^[0-9]+:[[:space:]]*#' || true)"
[[ -z "$_shellparse" ]] \
  && ok "端口派生里没有 shell 版 PORT 解析" \
  || bad "端口派生里出现了 shell 版 PORT 解析 —— 两份判据迟早对不上: $_shellparse"

echo
echo "══ 10. 收紧之后端口又改了: 改写时只换那一行的端口 ══"
cat > "$WORK/p.in" <<'NFT'
table inet pdg {
  chain input {
    iifname "tailscale0" tcp dport { 22 } accept
    udp dport 41641 accept comment "pdg-tailnet-direct"
    udp dport 41641 accept comment "mine"
  }
}
NFT
mkdefaults 'PORT=51820'
run '_ssh_source_rewrite tailnet "'"$WORK"'/p.in" "'"$WORK"'/p.out"'
sed 's/udp dport 41641 accept comment "pdg-tailnet-direct"/udp dport 51820 accept comment "pdg-tailnet-direct"/' "$WORK/p.in" > "$WORK/p.want"
cmp -s "$WORK/p.out" "$WORK/p.want" \
  && ok "只有我们那一行换成 51820, 别的行(含用户自己的 41641)逐字节没动" \
  || bad "改写结果不对: $(diff "$WORK/p.want" "$WORK/p.out" | head -4 | tr '\n' ' ')"
# 取不到端口时默认值是猜的, 不能拿猜的去改一条可能还对的规则
mkdefaults 'PORT=abc'
sed 's/41641 accept comment "pdg-tailnet-direct"/51820 accept comment "pdg-tailnet-direct"/' "$WORK/p.in" > "$WORK/q.in"
run '_ssh_source_rewrite tailnet "'"$WORK"'/q.in" "'"$WORK"'/q.out"'
cmp -s "$WORK/q.in" "$WORK/q.out" && ok "端口取不到时一个字不动" || bad "端口取不到却改了规则"

echo
echo "══ 11. 再跑一次 pdg ssh-source tailnet 就能跟上 ══"
# 真跑命令的那一支: 配置文件换成临时的, 校验 / 加载 / 定时器用替身记下来。
ARM="$WORK/arm.sh"; cp "$CLOSURE" "$ARM"
for fn in _fw_ssh_match _ssh_source_apply _ssh_revert_path cmd_ssh_source; do extract "$fn" >> "$ARM"; echo >> "$ARM"; done
sed -i "s#/etc/nftables\.conf#$WORK/live.conf#g" "$ARM"
bash -n "$ARM" && grep -q "$WORK/live.conf" "$ARM" || bad "命令的闭包没搭起来"
arm(){     # $1=有没有没确认的收紧(0 有 / 3 没有); 输出命令说的话, 末行是 rc
  ( set +e
    export TAILSCALED_DEFAULTS="$WORK/etc/default/tailscaled" REPO_DIR="$ROOT" PENDING="$1"
    # shellcheck source=/dev/null
    source "$ARM"
    need_root(){ :; }; c_y(){ echo "$*"; }; c_g(){ echo "$*"; }
    _ssh_revert_path(){ echo "$WORK/before.conf"; }
    _ssh_via_tailnet(){ echo "问了会话" >> "$WORK/calls"; return 1; }
    _ssh_revert_arm(){ echo "起了回退" >> "$WORK/calls"; }
    systemctl(){ return "$PENDING"; }
    nft(){ case "$*" in "-c -f "*) return 0;; "-f "*) echo "加载" >> "$WORK/calls";; "list chain"*) cat "$WORK/live.conf";; esac; }
    cmd_ssh_source tailnet; echo "rc=$?" )
}
mkdefaults 'PORT=51820'; cp "$WORK/p.in" "$WORK/live.conf"; : > "$WORK/calls"
out="$(arm 3)"
{ cmp -s "$WORK/live.conf" "$WORK/p.want" && [[ "$out" == *"从 UDP 41641 改为 UDP 51820"*"rc=0" ]]; } \
  && ok "端口跟上了, 也说清了从哪个改到哪个" || bad "没跟上: $out / $(diff "$WORK/p.want" "$WORK/live.conf" | head -3 | tr '\n' ' ')"
[[ "$(cat "$WORK/calls")" == "加载" ]] \
  && ok "只加载了一次; SSH 来源没变, 不要求经 tailnet 连着, 也不起自动回退" || bad "多做了事: $(tr '\n' ' ' < "$WORK/calls")"
[[ ! -e "$WORK/before.conf" ]] && ok "改完不留「改动前」那份(它只给自动回退用)" || bad "留下了改动前的配置"
: > "$WORK/calls"; out="$(arm 3)"
{ [[ "$out" == *"无需改动"*"rc=0" ]] && [[ ! -s "$WORK/calls" ]]; } && ok "端口一致时再跑一次什么都不做" || bad "端口一致却又动了: $out"

echo
echo "══ 12. 不该动的两种情形 ══"
mkdefaults 'PORT=abc'; cp "$WORK/q.in" "$WORK/live.conf"; : > "$WORK/calls"; out="$(arm 3)"
{ [[ "$out" == *"无需改动"*"rc=0" ]] && cmp -s "$WORK/q.in" "$WORK/live.conf" && [[ ! -s "$WORK/calls" ]]; } \
  && ok "端口取不到 → 不动" || bad "端口取不到却动了: $out"
# 收紧还没确认时改端口, 会把自动回退要用的那份「收紧之前」盖成「收紧之后」, 到点回退就回不去了
mkdefaults 'PORT=51820'; cp "$WORK/p.in" "$WORK/live.conf"; echo 收紧之前 > "$WORK/before.conf"; : > "$WORK/calls"; out="$(arm 0)"
{ [[ "$out" == *"尚未确认"*"rc=1" ]] && cmp -s "$WORK/p.in" "$WORK/live.conf" && [[ "$(cat "$WORK/before.conf")" == 收紧之前 && ! -s "$WORK/calls" ]]; } \
  && ok "有没确认的收紧 → 拒绝, 自动回退要用的那份没被盖掉" || bad "没确认时却动了: $out / $(cat "$WORK/before.conf")"

echo "────────────────────────────────────────"
echo "通过 $pass, 失败 $nfail"
exit $(( nfail > 0 ? 1 : 0 ))
