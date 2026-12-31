#!/usr/bin/env bash
# ───────────────────────────────────────────────────────────────────────────
# 存量机器补上纯 IP 强制嗅探(migrate_mihomo_pure_ip_sniff)。
#
# 渲染器那一半由 tests/test-sniff-pure-ip.py 钉住、真内核下的效果由 test-sniff-pure-ip-realbin.sh 验。
# 这一支验"已装机器升级时真的换上了, 而且换不上时现网不坏":
#   · 真渲染器(沙箱里从安装清单复制出来的模块)真渲出带 force-domain 的配置; 替换是同目录原子的,
#     属性跟着旧的走; 除了这两处, 新旧配置逐字节相同(重渲不是把配置清空重来);
#   · 已有 → 一个字节不动、不重启、不调 mihomo -t(幂等: 很多命令都会跑一遍迁移链);
#   · 候选不合格(渲染失败 / 装着的渲染器是旧的 / mihomo -t 不过)→ 现网一字节不动、不重启、rc≠0;
#   · 换上后内核起不来 → 还原旧配置并再重启一次、rc≠0; 还原本身失败 → 备份留着, 不删;
#   · 内核本来没在跑 → 只换文件, 不替用户启动;
#   · 每条路径之后目录里不留候选 / 备份 / 错误输出;
#   · 迁移链里接在 migrate_drop_singbox 之后, 且失败传出(|| rc=1)。
# 被测函数全是产品原文(从 pdg.sh 抽); systemctl / mihomo 打桩(沙箱里没有 systemd; mihomo 这里只记
# -t 的入参并按需失败)。漏抽的函数不许静默变成 127: 任何 command not found 都记硬失败。
# ───────────────────────────────────────────────────────────────────────────
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
PDG="${PDG_UNDER_TEST:-$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")}"
# shellcheck source=tests/helpers/wloc-retire-sandbox.sh
source "$HERE/helpers/wloc-retire-sandbox.sh"

pass=0; nfail=0
ok(){ echo "[OK]   $1"; pass=$((pass+1)); }
bad(){ echo "[FAIL] $1"; nfail=$((nfail+1)); }
[[ -f "$PDG" ]] || { bad "找不到 $PDG"; echo "通过 0, 失败 1"; exit 1; }

NF_LOG="$(mktemp)"; trap 'rm -f "$NF_LOG"; sbox_rm' EXIT
command_not_found_handle(){ echo "$1" >> "$NF_LOG"; echo "command not found: $1" >&2; return 127; }

# 被测: 产品原文。颜色输出也从产品文件抽(生产缺哪个, 这里就缺哪个)。
for _f in c_g c_y c_r; do
  eval "$(grep -m1 -E "^$_f\(\)\{.*\}[[:space:]]*\$" "$PDG")"
done
for _fn in migrate_mihomo_pure_ip_sniff _pdg_pure_ip_sniff_on _pdg_pure_ip_cand_ok \
           _pdg_core_rerender _retire_reload_svc _core_kernel_stable; do
  eval "$(sed -n "/^$_fn(){/,/^}/p" "$PDG")"
  declare -F "$_fn" >/dev/null || bad "pdg.sh 里抽不出 $_fn"
done
unset _f _fn
_pdg_core_svc(){ echo mihomo; }
export PDG_STABLE_SAMPLES=1   # 稳定窗口取 1 秒(生产 3 秒); 判据本身不变

# systemctl: 记账。restart 照 systemd 的真实失败形态 —— 返回 0、服务却没起来 / 起来又崩:
#   BREAK_NEW=1  配置里有强制嗅探就起不来(旧配置起得来)
#   BREAK_ALL=1  什么配置都起不来
#   FLAP_NEW=1   配置里有强制嗅探时, 重启后第一次 is-active 还是 active, 之后就倒了(起来又崩)
SC_LOG=""
systemctl(){
  echo "$*" >> "$SC_LOG"
  local n
  case "$1" in
    is-active)
      if [[ -e "$SBOX/state/flap" ]]; then
        n="$(cat "$SBOX/state/flap")"
        if (( n > 0 )); then echo $((n - 1)) > "$SBOX/state/flap"
        else command rm -f "$SBOX/state/mihomo.active" "$SBOX/state/flap"; fi
      fi
      [[ -e "$SBOX/state/mihomo.active" ]] && { echo active; return 0; }
      echo inactive; return 3;;
    show) echo 0; return 0;;   # NRestarts: 这里的"起来又崩"由 is-active 演, 计数不变
    restart)
      command rm -f "$SBOX/state/flap"
      if [[ "${BREAK_ALL:-}" == 1 ]] \
         || { [[ "${BREAK_NEW:-}" == 1 ]] && grep -q 'rule-set:pdg-pure-ip' "$SBOX/etc/mihomo/config.yaml"; }; then
        command rm -f "$SBOX/state/mihomo.active"; return 0
      fi
      : > "$SBOX/state/mihomo.active"
      [[ "${FLAP_NEW:-}" == 1 ]] && grep -q 'rule-set:pdg-pure-ip' "$SBOX/etc/mihomo/config.yaml" \
        && echo 1 > "$SBOX/state/flap"
      return 0;;
    *) return 0;;
  esac
}
# mihomo: 只有 -t 会被调。记下入参, 并当场核候选在不在、是不是和现网同目录。
MH_LOG=""
mihomo(){
  local f="" d="" a
  echo "$*" >> "$MH_LOG"
  for a in "$@"; do case "$a" in -f) f=next;; -d) d=next;; *) [[ "$f" == next ]] && f="$a"; [[ "$d" == next ]] && d="$a";; esac; done
  [[ -s "$f" && "$(dirname "$f")" == "$d" ]] || echo "BADARGS f=$f d=$d" >> "$MH_LOG"
  return "${MIHOMO_T_RC:-0}"
}
# mv: 只在被要求时让"还原备份"这一步失败, 其余原样转给真的 mv。
mv(){
  if [[ "${MV_FAIL_BAK:-}" == 1 && "${*: -2:1}" == *.pre-pureip.* ]]; then return 1; fi
  command mv "$@"
}

# 造一台装着旧版渲染器产物的机器: 数据模型 + 平台 + 旧形态的 config.yaml(真渲染器渲出来、再去掉
# 纯 IP 那两处 —— 与旧渲染器的产物逐字节相同, 见 test-render-characterize.py 第 6 节)。
mk(){
  sbox_rm; sbox_new || { echo "[夹具] 沙箱建不出来"; exit 1; }
  export PDG_MIGRATE_ROOT="$SBOX"
  SC_LOG="$SBOX/sc.log"; MH_LOG="$SBOX/mh.log"; : > "$SC_LOG"; : > "$MH_LOG"
  echo android > "$SBOX/etc/privdns-gateway/platform"
  sed 's/__SERVER_IP__/192.0.2.10/' "$ROOT/deploy/singbox/config.json.tmpl" > "$SBOX/etc/sing-box/config.json"
  mkdir -p "$SBOX/etc/mosdns/rules"; : > "$SBOX/etc/mosdns/rules/unlock.txt"
  if [[ -n "${WDA:-}" ]]; then echo domain:netflix.com > "$SBOX/etc/mosdns/rules/unlock.txt"; fi
  sbox_py '
import json, os, sys
import bot
R = os.environ["SBOX"]
for n in ("SB", "MIHOMO_DIR", "MIHOMO_CFG", "LAN_TABLE_FILE", "RS_META", "MOSDNS_RULES", "MITM_CONFIG", "IOS_META", "IOS_ART_DIR"):
    v = getattr(bot, n, None)
    if isinstance(v, str) and v.startswith("/"):
        setattr(bot, n, R + v)
bot._platform = lambda: "android"
data, _m = bot._render_mihomo_bytes(bot.load())
c = json.loads(data.decode("utf-8"))
assert c["sniffer"].pop("force-domain") == ["rule-set:pdg-pure-ip"]
assert c["rule-providers"].pop("pdg-pure-ip")["type"] == "inline"
if not c["rule-providers"]:
    del c["rule-providers"]
open(os.path.join(R, "etc/mihomo/config.yaml.new-ref"), "wb").write(data)
open(os.path.join(R, "etc/mihomo/config.yaml"), "wb").write(
    json.dumps(c, ensure_ascii=False, indent=2).encode("utf-8"))
' || { echo "[夹具] 旧形态配置造不出来"; exit 1; }
  # 参照物放在目录外: 留在 /etc/mihomo 里会被"目录里不留杂物"那条判成残留
  mv "$SBOX/etc/mihomo/config.yaml.new-ref" "$SBOX/new-ref.yaml"
  chmod 640 "$SBOX/etc/mihomo/config.yaml"
  : > "$SBOX/state/mihomo.active"
  OLD_SHA="$(sha256sum < "$SBOX/etc/mihomo/config.yaml")"
}
cfg(){ printf '%s' "$SBOX/etc/mihomo/config.yaml"; }
sha_now(){ sha256sum < "$(cfg)"; }
restarts(){ grep -c '^restart mihomo$' "$SC_LOG"; }
clean_dir(){   # /etc/mihomo 里只该有 config.yaml(+ 指定的额外文件)
  local extra="${1:-}" left="" f
  for f in "$SBOX"/etc/mihomo/* "$SBOX"/etc/mihomo/.[!.]*; do
    [[ -e "$f" ]] || continue
    f="${f##*/}"
    [[ "$f" == config.yaml || ( -n "$extra" && "$f" == "$extra" ) ]] && continue
    left+="$f "
  done
  [[ -z "$left" ]] && ok "$2: /etc/mihomo 里没有留下候选 / 备份 / 错误输出" || bad "$2: 留下了: $left"
}
run(){ OUT="$(migrate_mihomo_pure_ip_sniff 2>&1)"; RC=$?; }

echo "══ 纯 IP 强制嗅探 · 存量机器迁移 ══"

echo; echo "── 1. 旧形态 + 内核在跑 → 重渲、原子替换、重启并确认 ──"
mk
_pdg_pure_ip_sniff_on "$(cfg)" && bad "夹具: 旧形态竟然被判成已有" || ok "夹具: 旧形态判为没有"
run
[[ $RC -eq 0 ]] && ok "返回 0" || bad "返回 $RC: $(tr '\n' ' ' <<<"$OUT" | cut -c1-200)"
_pdg_pure_ip_sniff_on "$(cfg)" && ok "换上的配置里有强制嗅探(force-domain + 保留 provider)" || bad "换上的配置里没有"
cmp -s "$(cfg)" "$SBOX/new-ref.yaml" && ok "换上的就是真渲染器对同一份数据模型的产出(逐字节)" \
  || bad "换上的配置与渲染器产出不一致"
[[ "$(stat -c %a "$(cfg)")" == 640 ]] && ok "属性跟着旧的走(640)" || bad "属性变了: $(stat -c %a "$(cfg)")"
[[ "$(restarts)" == 1 && -e "$SBOX/state/mihomo.active" ]] && ok "重启一次, 之后 is-active 确认在跑" \
  || bad "重启次数 $(restarts) / active=$([[ -e "$SBOX/state/mihomo.active" ]] && echo y || echo n)"
grep -q -- '-t -d' "$MH_LOG" && ! grep -q BADARGS "$MH_LOG" && ok "替换前对候选跑过 mihomo -t(候选与现网同目录)" \
  || bad "mihomo -t 没跑或入参不对: $(tr '\n' ' ' <<<"$(cat "$MH_LOG")")"
clean_dir "" "成功路径"
WDA=1 mk; run
[[ $RC -eq 0 ]] && cmp -s "$(cfg)" "$SBOX/new-ref.yaml" && grep -qF '"+.netflix.com": "udp://127.0.0.1:53"' "$(cfg)" \
  && ok "WDA 开着的机器: 重渲之后解锁域名仍点名问本机 DNS" || bad "WDA 开着的机器: rc=$RC, 重渲之后没有点名本机 DNS"
mk; run

echo; echo "── 2. 再跑一次 → 幂等 ──"
s1="$(sha_now)"; : > "$SC_LOG"; : > "$MH_LOG"
run
[[ $RC -eq 0 && "$(sha_now)" == "$s1" ]] && ok "返回 0, 配置一个字节没动" || bad "二跑 rc=$RC 或配置变了"
[[ ! -s "$SC_LOG" && ! -s "$MH_LOG" && -z "$OUT" ]] && ok "不重启、不调 mihomo -t、不出声" \
  || bad "二跑还动了东西: sc=[$(tr '\n' ' ' < "$SC_LOG")] mh=[$(tr '\n' ' ' < "$MH_LOG")] out=[$OUT]"

echo; echo "── 3. 没有内核配置 → 不适用 ──"
mk; command rm -f "$(cfg)"; : > "$SC_LOG"
run
[[ $RC -eq 0 && ! -e "$(cfg)" && ! -s "$SC_LOG" ]] && ok "返回 0, 不凭空造配置, 不碰服务" || bad "rc=$RC / 造了文件 / 碰了服务"

echo; echo "── 4. 内核本来没在跑 → 只换文件, 不替用户启动 ──"
mk; command rm -f "$SBOX/state/mihomo.active"
run
[[ $RC -eq 0 ]] && _pdg_pure_ip_sniff_on "$(cfg)" && ok "返回 0, 配置已换上" || bad "rc=$RC 或没换上"
[[ "$(restarts)" == 0 && ! -e "$SBOX/state/mihomo.active" ]] && ok "没有重启 / 启动它" || bad "替用户把内核起来了"
grep -q '不在运行' <<<"$OUT" && ok "说明了新配置下次启动时生效" || bad "没说明: $OUT"
clean_dir "" "没在跑"

echo; echo "── 5. 候选不合格 → 现网不动、不重启、rc≠0 ──"
# 5a 装着的渲染器是旧的(候选里没有强制嗅探): 把沙箱里那份渲染器的 force-domain 一行删掉
mk
python3 -I -B - "$SBOX/opt/pdg-bot/sb2mihomo.py" <<'PY' || bad "夹具: 造旧渲染器失败"
import sys
p = sys.argv[1]; s = open(p, encoding="utf-8").read()
a = '"force-domain": ["rule-set:" + PURE_IP_PROVIDER],'
assert s.count(a) == 1, "渲染器里找不到 force-domain 那一行"
open(p, "w", encoding="utf-8").write(s.replace(a, ""))
PY
run
[[ $RC -ne 0 && "$(sha_now)" == "$OLD_SHA" && "$(restarts)" == 0 ]] \
  && ok "旧渲染器: rc=$RC, 现网一字节没动, 没重启" || bad "旧渲染器: rc=$RC / 动了现网 / 重启 $(restarts) 次"
grep -q '没有纯 IP 强制嗅探' <<<"$OUT" && ok "旧渲染器: 说出了拒绝的原因" || bad "旧渲染器: 没说原因: $OUT"
[[ ! -s "$MH_LOG" ]] && ok "旧渲染器: 不合格的候选没送去 mihomo -t" || bad "不合格的候选也跑了 mihomo -t"
clean_dir "" "旧渲染器"
# 5b mihomo -t 不过
mk; MIHOMO_T_RC=1 run
[[ $RC -ne 0 && "$(sha_now)" == "$OLD_SHA" && "$(restarts)" == 0 ]] \
  && ok "mihomo -t 不过: rc=$RC, 现网一字节没动, 没重启" || bad "mihomo -t 不过: rc=$RC / 动了现网 / 重启 $(restarts) 次"
clean_dir "" "mihomo -t 不过"
# 5c 渲染失败(数据模型坏了)
mk; printf '{坏的' > "$SBOX/etc/sing-box/config.json"
run
[[ $RC -ne 0 && "$(sha_now)" == "$OLD_SHA" && "$(restarts)" == 0 ]] \
  && ok "渲染失败: rc=$RC, 现网一字节没动, 没重启" || bad "渲染失败: rc=$RC / 动了现网 / 重启 $(restarts) 次"
grep -q '渲染候选失败' <<<"$OUT" && ok "渲染失败: 带出了渲染器的报错" || bad "渲染失败: 没说原因: $OUT"
clean_dir "" "渲染失败"
# 5d 渲染器不在
mk; command rm -f "$SBOX/opt/pdg-bot/bot.py"
run
[[ $RC -ne 0 && "$(sha_now)" == "$OLD_SHA" && "$(restarts)" == 0 ]] \
  && ok "渲染器不在: rc=$RC, 现网一字节没动" || bad "渲染器不在: rc=$RC / 动了现网"

echo; echo "── 6. 换上后内核起不来 → 还原旧配置、再重启一次、rc≠0 ──"
mk; BREAK_NEW=1 run
[[ $RC -ne 0 ]] && ok "返回 $RC" || bad "内核起不来却返回 0"
[[ "$(sha_now)" == "$OLD_SHA" && "$(stat -c %a "$(cfg)")" == 640 ]] && ok "旧配置逐字节还原(属性 640)" \
  || bad "没还原成旧配置"
[[ "$(restarts)" == 2 && -e "$SBOX/state/mihomo.active" ]] && ok "还原后又重启一次, 内核用旧配置起来了" \
  || bad "重启 $(restarts) 次 / active=$([[ -e "$SBOX/state/mihomo.active" ]] && echo y || echo n)"
clean_dir "" "起不来后还原"
# 6a 起来又崩(重启后第一眼是 active, 稳定窗口里倒了): 同样还原
mk; FLAP_NEW=1 run
[[ $RC -ne 0 && "$(sha_now)" == "$OLD_SHA" ]] && ok "起来又崩: rc=$RC, 旧配置逐字节还原" || bad "起来又崩: rc=$RC / 没还原"
[[ "$(restarts)" == 2 && -e "$SBOX/state/mihomo.active" ]] && ok "起来又崩: 还原后内核用旧配置稳定在跑" \
  || bad "起来又崩: 重启 $(restarts) 次 / active=$([[ -e "$SBOX/state/mihomo.active" ]] && echo y || echo n)"
clean_dir "" "起来又崩后还原"
# 6b 旧配置也起不来: 仍还原, 并大声说
mk; BREAK_ALL=1 run
[[ $RC -ne 0 && "$(sha_now)" == "$OLD_SHA" ]] && ok "旧配置也起不来: rc=$RC, 旧配置仍已还原" || bad "rc=$RC / 没还原"
grep -q '仍没起来' <<<"$OUT" && ok "旧配置也起不来: 说清了内核现在没在跑" || bad "没说: $OUT"
# 6c 还原这一步本身失败: 备份是唯一的旧配置, 必须留着
mk; BREAK_NEW=1 MV_FAIL_BAK=1 run
bak=""
for f in "$SBOX"/etc/mihomo/config.yaml.pre-pureip.*; do [[ -e "$f" ]] && { bak="${f##*/}"; break; }; done
[[ $RC -ne 0 && -n "$bak" && "$(sha256sum < "$SBOX/etc/mihomo/$bak")" == "$OLD_SHA" ]] \
  && ok "还原失败: rc=$RC, 备份留着且就是旧配置($bak)" || bad "还原失败: rc=$RC / 备份没了或不对"
grep -q "$bak" <<<"$OUT" && ok "还原失败: 告诉了用户旧配置在哪" || bad "还原失败: 没说备份在哪: $OUT"
clean_dir "$bak" "还原失败(除备份外)"

echo; echo "── 7. 迁移链的接线 ──"
body="$(sed -n '/^run_all_migrations(){/,/^}/p' "$PDG")"
n_drop="$(grep -n '^[[:space:]]*migrate_drop_singbox || rc=1$' <<<"$body" | cut -d: -f1)"
n_me="$(grep -n '^[[:space:]]*migrate_mihomo_pure_ip_sniff || rc=1$' <<<"$body" | cut -d: -f1)"
[[ "$(grep -c 'migrate_mihomo_pure_ip_sniff' <<<"$body")" == 1 && -n "$n_me" ]] \
  && ok "run_all_migrations 调它恰好一次, 失败传出(|| rc=1)" || bad "接线不对: $(grep 'migrate_mihomo_pure_ip_sniff' <<<"$body")"
[[ -n "$n_drop" && -n "$n_me" ]] && (( n_me > n_drop )) && ok "排在 migrate_drop_singbox(内核迁移)之后" \
  || bad "顺序不对(drop_singbox 第 $n_drop 行, 本迁移第 $n_me 行)"
# 判据里的名字与渲染器的保留名是同一个(两处各写一份字面量, 这里核对)
pname="$(python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import sb2mihomo; print(sb2mihomo.PURE_IP_PROVIDER)' \
          "$ROOT/deploy/bot")"
fn="$(sed -n '/^_pdg_pure_ip_sniff_on(){/,/^}/p' "$PDG")"
[[ -n "$pname" ]] && grep -qF "\"rule-set:$pname\"" <<<"$fn" && grep -qF "\"$pname\" in" <<<"$fn" \
  && ok "判据里的名字与渲染器保留名一致($pname)" || bad "判据里的名字与渲染器保留名($pname)对不上"

echo
if [[ -s "$NF_LOG" ]]; then
  bad "执行中出现 command not found(漏抽 / 漏桩, 上面的结论不作数): $(sort -u "$NF_LOG" | tr '\n' ' ')"
else
  ok "全程没有 command not found"
fi
echo "────"
echo "通过 $pass, 失败 $nfail"
(( nfail == 0 ))
