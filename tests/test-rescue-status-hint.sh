#!/usr/bin/env bash
# `pdg rescue status` 对从没部署过救援页的机器说的话, 必须与更新时 migrate_rescue_plane 的真实行为一致。
# 以前一律写「下次 pdg update 会按默认启用」, 而定不出监听地址的机器更新时并不启用。
# 状态页与迁移都是生产函数原样抽取(只放在变量里, 不落临时文件); 取址 / systemd / 写配置用替身, 不碰本机。
# 退出码 0 = 全过。
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
pass=0; nfail=0
ok(){ echo "[OK]   $1"; pass=$((pass+1)); }
bad(){ echo "[FAIL] $1"; nfail=$((nfail+1)); }

SRC="$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")"
FNS="$(for f in _rescue_status migrate_rescue_plane; do sed -n "/^$f(){/,/^}/p" "$SRC"; done)"
# 迁移要先看运行模块在不在(/opt/pdg-bot/rescue.py): 这里当作在
FNS="${FNS//'[[ -f /opt/pdg-bot/rescue.py ]]'/true}"
STUBS='
c_g(){ :; }; c_y(){ :; }; systemctl(){ return 1; }; ss(){ :; }; nft(){ :; }; openssl(){ :; }; curl(){ return 1; }
PDG_RESCUE_SOCKET_UNIT=x.socket; PDG_RESCUE_SERVICE_UNIT=x.service; PDG_RESCUE_PORT=1; RESCUE_BIND_KEY=PDG_RESCUE_BIND
_rescue_load(){ :; }; _rescue_intent(){ echo "$INTENT"; }; _rescue_intent_migrate(){ :; }; _rescue_intent_set(){ :; }
_rescue_socket_present(){ return 1; }; _rescue_nft_has(){ return 1; }; _rescue_refresh_units(){ :; }
_rescue_bind_candidates(){ :; }; _profile_set(){ :; }; _rescue_bind_addr(){ [[ -n "$B" ]] && echo "$B"; }
_rescue_bind_from_cidr(){ [[ -n "$A" ]] && echo "$A"; }; pdg_rescue_bind_valid(){ [[ "$1" == 10.* ]]; }
EN=0; _rescue_enable(){ EN=1; }
'
if [[ "$FNS" == *'_rescue_status(){'* && "$FNS" == *'migrate_rescue_plane(){'* && "$FNS" != *'/opt/pdg-bot/rescue.py'* ]] \
   && bash -n <<<"$STUBS$FNS"; then
  ok "生产函数抽到了"
else
  bad "生产函数没抽全 —— 后面的断言都不算数"; echo "通过 $pass, 失败 $nfail"; exit 1
fi

# one <名字> <意图> <监听地址> <按来源段定出的地址> <更新时会不会启用 1/0> <状态页应含的字样>
one(){
  local name="$1" say en w="不会"
  [[ "$5" == 1 ]] && w="会"
  say="$(INTENT="$2" B="$3" A="$4" bash -c "$STUBS$FNS"$'\n_rescue_status' 2>/dev/null)"
  say="$(grep 用户意图 <<<"$say")"
  en="$(INTENT="$2" B="$3" A="$4" bash -c "$STUBS$FNS"$'\nmigrate_rescue_plane >/dev/null; echo "$EN"' 2>/dev/null)"
  if [[ "$en" == "$5" ]]; then ok "$name: 更新时${w}启用"; else bad "$name: 更新时的行为变了(启用=$en, 应为 $5)"; fi
  if [[ "$say" == *"$6"* ]]; then ok "$name: 状态页说的一致"; else bad "$name: 状态页说的是「${say}」, 应含「$6」"; fi
}
one "有监听地址"               "" 10.0.0.5 ""       1 "会按默认启用"
one "来源段内恰有一个本机地址" "" ""       10.0.0.6 1 "会按默认启用"
one "定不出监听地址"           "" ""       ""       0 "不会启用它"
one "定出来的地址不合规"       "" ""       bad      0 "不会启用它"
one "主动停用过"               0  10.0.0.5 ""       0 "升级不会开回来"
echo "通过 $pass, 失败 $nfail"
[[ "$nfail" == 0 ]]
