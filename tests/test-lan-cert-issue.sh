#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# `pdg lan cert`: 签没签成要说实话, 签不成不动正在用的证书, 修好之后重跑一次就能成。
#
# 由来: 加面板后重签, 碰上一次签发失败, 旧代码看库里那张旧证书"还没过期"就当成「这次不用续期」, 打出
# ✅ 证书已就位, 而新面板的域名根本不在证书里; 之后再跑, acme.sh 又当成「域名没变」跳过, 要等到下次
# 续期才好。换到 acme.sh 3.1.8 之后, 旧密钥是 ec-256 的机器加面板时必然走到这一步。
#
# acme.sh 是替身, 照真的 3.1.4 / 3.1.8 对着本机假 CA 跑出来的样子写: 域名列表在签成**之前**就记下;
# 列表没变且没带 --force 就跳过(非 0); 密钥类型变了而没带 --force 就报"密钥已存在"; 带了就先换密钥再签。
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PDG="$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")"
WORK="$(mktemp -d)"; W="$WORK/fx"; trap 'rm -rf "$WORK"' EXIT
pass=0; nfail=0
ok(){  echo "[OK]   $1"; pass=$((pass+1)); }
bad(){ echo "[FAIL] $1"; nfail=$((nfail+1)); }
finish(){ echo "─────────────────────────────────────────────"; echo "通过 $pass, 失败 $nfail"; [[ "$nfail" -eq 0 ]]; exit; }
is(){ [[ "$2" == "$3" ]] && ok "$1" || bad "$1: 实得 [$2], 应为 [$3]"; }
LAN_FX_SRC="$PDG"
# shellcheck source=tests/lan-fixture.sh
source "$ROOT/tests/lan-fixture.sh"
C="$WORK/closure.sh"
lan_fx_emit "$C" _lan_cert _lan_store_ok || { bad "抽不出被测函数"; finish; }
{ echo '_lan_install_acme(){ :; }'; echo '_lan_cert_timer_install(){ :; }'; echo 'chown(){ :; }'
  # 凭据文件必须属 root 那一条另有测试, 沙箱里属主是当前用户
  echo 'stat(){ [[ "$*" == *"%U"*dns.env* ]] && { echo root; return; }; command stat "$@"; }'
  # 造不出一张真的过期证书(各版 openssl 对负天数的态度不一), 让"还有没有效"这一问答否
  echo 'openssl(){ [[ -e "$FX_ROOT/state/expired" && "$*" == *-checkend* ]] && return 1; command openssl "$@"; }'; } >> "$C"
lan_fx_make_pem "$WORK/pem" && LAN_FX_PEM_DIR="$WORK/pem" lan_fx_sandbox "$W" || { bad "夹具沙箱建不起来"; finish; }
lan_fx_stubs "$W"; lan_fx_bind "$W" "$ROOT"; mkdir -p "$ACME_HOME"
cat > "$ACME_HOME/acme.sh" <<'STUB'
#!/usr/bin/env bash
echo "acme.sh $*" >> "$FX_CALLS"
data="$2"; shift 2; act="$1"; shift; doms=(); force=""; kl=""
while [[ $# -gt 0 ]]; do case "$1" in
  -d) doms+=("$2"); shift;; --keylength) kl="$2"; shift;; --force) force=1;;
  --fullchain-file) fc="$2"; shift;; --key-file) kf="$2"; shift;; --reloadcmd) rl="$2"; shift;; esac; shift; done
d="$data/${doms[0]}_ecc"; key="$d/${doms[0]}.key"; mkdir -p "$d"
case "$act" in
  --issue)
    if [[ -s "$d/fullchain.cer" && "$(cat "$d/doms" 2>/dev/null)" == "${doms[*]}" && -z "$force" ]]; then echo "Domains not changed. Skipping."; exit 2; fi
    echo "${doms[*]}" > "$d/doms"
    if [[ -s "$key" && "$(cat "$d/kl")" != "$kl" && -z "$force" ]]; then echo "Domain key exists, do you want to overwrite it?"; exit 1; fi
    if [[ ! -s "$key" || "$(cat "$d/kl")" != "$kl" ]]; then
      openssl ecparam -name "$([[ "$kl" == ec-384 ]] && echo secp384r1 || echo prime256v1)" -genkey -noout -out "$key" 2>/dev/null; echo "$kl" > "$d/kl"; fi
    [[ -e "$FX_ROOT/state/ca-down" ]] && { echo "CA is down"; exit 1; }
    printf -v san 'DNS:%s,' "${doms[@]}"
    openssl req -x509 -key "$key" -out "$d/fullchain.cer" -days 90 -subj /CN=t -addext "subjectAltName=${san%,}" 2>/dev/null
    echo issued >> "$FX_ROOT/issued";;
  # 照真的: 文件先装好, 再跑 reloadcmd; 它失败整条就失败
  --install-cert) cat "$d/fullchain.cer" > "$fc"; cat "$key" > "$kf"; [[ -z "${rl:-}" ]] || eval "$rl" || { echo "Reload error for: ${doms[0]}"; exit 1; };;
esac
STUB
chmod 755 "$ACME_HOME/acme.sh"
# 反代的三种现状: 还没有这个服务 / 停用着 / 启用着。没有的服务照真的答: is-enabled 非 0, restart 得 5
mv "$W/bin/systemctl" "$W/bin/systemctl.fx"
cat > "$W/bin/systemctl" <<'STUB'
#!/usr/bin/env bash
if [[ -e "$FX_ROOT/state/no-unit" || -e "$FX_ROOT/state/off" ]]; then
  [[ "$1" == is-enabled ]] && { echo "systemctl $*" >> "$FX_CALLS"; exit 1; }
  [[ -e "$FX_ROOT/state/no-unit" && "$1" == restart ]] && { echo "systemctl $*" >> "$FX_CALLS"; echo "Unit pdg-lan.service not found." >&2; exit 5; }
fi
exec "$(dirname "$0")/systemctl.fx" "$@"
STUB
chmod 755 "$W/bin/systemctl"
run(){ ( set +e
  # shellcheck source=/dev/null
  source "$C"; _lan_cert dns_cf ) > "$WORK/out" 2>&1; rc=$?; out="$(cat "$WORK/out")"; cat "$WORK/out" >> "$WORK/run.log"; }
panels(){ local a=() n; for n in "$@"; do a+=("p$n:$n.lan.test:192.168.50.10:80"); done; lan_fx_model "$LAN_TABLE_PATH" "${a[@]}"; }
sans(){ openssl x509 -in "$LAN_CERT_DIR/panel.crt" -noout -ext subjectAltName 2>/dev/null | grep -oE '[a-z]\.lan\.test' | tr '\n' ' '; }
pair(){ [[ "$(openssl x509 -in "$LAN_CERT_DIR/panel.crt" -noout -pubkey)" == "$(openssl pkey -in "$LAN_CERT_DIR/panel.key" -pubout 2>/dev/null)" ]] && echo 配对 || echo 不配对; }
inst(){ cat "$LAN_CERT_DIR"/panel.{crt,key} | sha256sum; }
calls(){ grep -cE -- "$1" "$FX_CALLS"; true; }
issued(){ grep -c . "$W/issued" 2>/dev/null; true; }
fresh(){ rm -rf "$ACME_HOME/data" "$W/issued" "$W/state/"*; cp "$WORK/pem/"panel.* "$LAN_CERT_DIR/"; : > "$FX_CALLS"; }
old256(){ # 旧机器的样子: 两个面板, 库里与装着的都是 ec-256
  fresh; panels a b; "$ACME_HOME/acme.sh" --home "$ACME_HOME/data" --issue --dns dns_cf -d a.lan.test -d b.lan.test --keylength ec-256
  "$ACME_HOME/acme.sh" --home "$ACME_HOME/data" --install-cert -d a.lan.test --ecc --fullchain-file "$LAN_CERT_DIR/panel.crt" --key-file "$LAN_CERT_DIR/panel.key"; : > "$FX_CALLS"; }

echo "══ 1. 第一次签发 ══"
fresh; panels a b; run
is "签成: rc / 域名 / 配对 / 不带 --force" "$rc $(sans)$(pair) $(calls '--issue.*--force')" "0 a.lan.test b.lan.test 配对 0"
is "反代启用着: 装好就重启它一次" "$(calls '^systemctl restart pdg-lan')" 1
fresh; panels a b; touch "$W/state/no-unit"; run
is "还没有反代服务(README 的次序: 先签证书再 enable): 照样签成装好, 不去重启" "$rc $(sans)$(pair) $(calls '^systemctl restart pdg-lan')" "0 a.lan.test b.lan.test 配对 0"
fresh; panels a b; touch "$W/state/off"; run
is "面板停用着: 证书装好, 不把反代拉起来" "$rc $(pair) $(calls '^systemctl restart pdg-lan')" "0 配对 0"
fresh; panels a b; touch "$W/state/restart-fails"; run
is "启用着而重启失败: rc 1" "$rc" 1
fresh; panels a; touch "$W/state/ca-down"; before="$(inst)"; run
is "签不成: rc 1, 不装、装着的不动" "$rc $(calls --install-cert) $([[ "$(inst)" == "$before" ]] && echo 没动)" "1 0 没动"

echo; echo "══ 2. 旧密钥是 ec-256, 加面板 ══"
old256; panels a b c; run
is "一次就成: 三个域名都在, 签发一次" "$rc $(sans)$(pair) $(issued)" "0 a.lan.test b.lan.test c.lan.test 配对 2"

echo; echo "══ 3. 加面板时签发失败, 修好再跑 ══"
old256; panels a b c; touch "$W/state/ca-down"; before="$(inst)"; : > "$FX_CALLS"; run
is "失败: rc 1, 不装、不重启反代、装着的不动" "$rc $(calls --install-cert) $(calls 'restart pdg-lan') $([[ "$(inst)" == "$before" ]] && echo 没动)" "1 0 0 没动"
[[ "$out" == *"❌ 签发失败, 正在使用的证书没有改动"* && "$out" != *"✅"* ]] && ok "明说失败, 不打 ✅" || bad "失败时说的是: $out"
rm "$W/state/ca-down"; run
is "修好再跑一次就成: 三个域名都在" "$rc $(sans)$(pair)" "0 a.lan.test b.lan.test c.lan.test 配对"

# 密钥已经是 ec-384: 失败时库里仍是一对没过期的旧证书, 只有"没盖住新面板"看得出来
panels a b c d; touch "$W/state/ca-down"; before="$(inst)"; : > "$FX_CALLS"; run; first="$rc $(calls --install-cert)"; run
is "密钥已是 ec-384, 加面板失败: 连着两次都是 rc 1, 不装、装着的不动" "$first / $rc $(calls --install-cert) $([[ "$(inst)" == "$before" ]] && echo 没动)" "1 0 / 1 0 没动"
rm "$W/state/ca-down"; run; is "修好再跑就成: 四个域名都在" "$rc $(sans)$(pair)" "0 a.lan.test b.lan.test c.lan.test d.lan.test 配对"

echo; echo "══ 4. 没有变化时不重复签发 ══"
n="$(issued)"; : > "$FX_CALLS"; run
is "再跑一次: 成功, 不带 --force, 没有再签" "$rc $(calls '--issue.*--force') $(( $(issued) - n ))" "0 0 0"
[[ "$out" == *"这次不用续期"* ]] && ok "说明这次不用续期" || bad "没说明: $out"
old256; run; is "旧密钥是 ec-256、面板没变: 不动它, 留给续期去换" "$rc $(issued) $(calls '--force')" "0 1 0"
old256; panels a; run; is "减了面板: 旧证书仍盖得住, 照常可用" "$rc $(pair)" "0 配对"

echo; echo "══ 5. 库里的证书不能用时不许当成功 ══"
old256; openssl ecparam -name secp384r1 -genkey -noout -out "$ACME_HOME/data/a.lan.test_ecc/a.lan.test.key" 2>/dev/null; before="$(inst)"; run
is "证书与密钥不是一对(强制签到一半失败留下的): rc 1, 不装" "$rc $(calls --install-cert) $([[ "$(inst)" == "$before" ]] && echo 没动)" "1 0 没动"
old256; run; first="$rc"; : > "$FX_CALLS"; touch "$W/state/expired"; run
is "库里那张已过期: rc 1, 不装(没过期时同一张是能装的)" "$first / $rc $(calls --install-cert)" "0 / 1 0"
lan_fx_guard127 "$WORK/run.log" || bad "闭包漏抽依赖"
finish
