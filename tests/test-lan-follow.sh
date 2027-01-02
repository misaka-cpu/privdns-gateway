#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# 内网面板的 Caddy 与 acme.sh 跟上发布指定的版本: 每天那次 `pdg lan renew` 先做这一步。
#
# 要守住:
#   · 已经在用内网面板的机器也会换(以前只有 `pdg lan enable` 才装, 升级之后一直是旧版);
#   · 换不成时旧的照用: 下载失败 / 摘要不符 / 新版不认现有配置 → 一个字节都不动、不重启;
#   · 新版起不来 → 换回旧的并重新应答, 不能把面板留在坏的状态;
#   · acme.sh 换版**不碰 data/**(账户密钥、签过的证书)。以前是整个目录删掉重下, 下载一失败证书库就没了;
#   · 换版没成不影响当天的续期; 同一个原因只通知一次。
#
# 反代是真的 TLS 服务端(openssl s_server), 由被测的那个 Caddy 文件自己拉起: 换了文件不重启、重启了
# 起不来, 握手时都看得出来。下载走 curl 替身, acme.sh 的上游是本地一个真的 git 仓库。
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PDG="$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")"
WORK="$(mktemp -d)"; W="$WORK/fx"
cleanup(){ [[ -s "$W/state/pid" ]] && kill "$(cat "$W/state/pid")" 2>/dev/null; rm -rf "$WORK"; }
trap cleanup EXIT
pass=0; nfail=0
ok(){  echo "[OK]   $1"; pass=$((pass+1)); }
bad(){ echo "[FAIL] $1"; nfail=$((nfail+1)); }
finish(){ echo "─────────────────────────────────────────────"; echo "通过 $pass, 失败 $nfail"; [[ "$nfail" -eq 0 ]]; exit; }
# is 名字 实得 应为
is(){ [[ "$2" == "$3" ]] && ok "$1" || bad "$1: 实得 [$2], 应为 [$3]"; }
# shellcheck source=tests/repoguard.sh
source "$ROOT/tests/repoguard.sh"

# ── 闭包与沙箱 ───────────────────────────────────────────────────────────────
LAN_FX_SRC="$PDG"
# shellcheck source=tests/lan-fixture.sh
source "$ROOT/tests/lan-fixture.sh"
C="$WORK/closure.sh"
lan_fx_emit "$C" _pdg_timer_next_ok _kernel_host _platform_html _pdg_event _lan_arch \
  _lan_caddy_ver _lan_install_caddy _lan_proxy_up _lan_install_acme _lan_acme_ver _lan_follow \
  _lan_cert_fp _lan_served_fp _lan_renew || { bad "抽不出被测函数"; finish; }
{ echo '_kf(){ printf "%s\n" "$*" >> "$FX_ROOT/notify.log"; }'
  echo 'logger(){ printf "%s\n" "${*: -1}" >> "$FX_ROOT/event.log"; }'
  echo 'sleep(){ command sleep 0.1; }'; } >> "$C"          # 等"起来没有"的那 10 秒按 1 秒走
lan_fx_make_pem "$WORK/pem" || { bad "造不出测试证书"; finish; }
LAN_FX_PEM_DIR="$WORK/pem" lan_fx_sandbox "$W" || { bad "夹具沙箱建不起来"; finish; }
lan_fx_model "$W/etc/privdns-gateway/lan-panels.json" "pa:a.lan.test:192.168.50.10:80"
PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
mkdir -p "$W/usr/local/bin" "$W/dl"

# 假 Caddy: version / validate / run。run 拉起真的 TLS 服务端; 三种坏法: 不认配置 / 起不来 / 自报版本不对。
mkcaddy(){   # $1=文件 $2=自报版本 $3=ok|reject|crash
  cat > "$1" <<STUB
#!/usr/bin/env bash
case "\$1" in
  version)  echo "$2 h1:fake";;
  validate) [[ "$3" != reject ]];;
  run)      [[ "$3" != crash ]] || exit 1
            exec openssl s_server -quiet -www -accept 127.0.0.1:$PORT -cert "$W/etc/pdg-lan/certs/panel.crt" -key "$W/etc/pdg-lan/certs/panel.key" < /dev/null > /dev/null 2>&1;;
esac
STUB
  chmod 755 "$1"; }
# 发布包: 归档里就是上面那个文件; 摘要写进影子仓库的 versions.sh
NEWV=v9.9.1; OLDV=v9.9.10                # 装着的版本号里含着指定的那个: 按子串比会误认成"已是指定版本"(回退到旧版发布时就是这样)
mkdir -p "$WORK/repo"; cp -r "$ROOT/lib" "$ROOT/deploy" "$WORK/repo/"
publish(){   # $1=ok|reject|crash $2=自报版本(缺省 = 钉的版本)
  mkcaddy "$W/dl/caddy" "${2:-$NEWV}" "$1"; tar -czf "$W/dl/caddy.tgz" -C "$W/dl" caddy
  local s; s="$(sha256sum "$W/dl/caddy.tgz" | cut -d' ' -f1)"
  sed -E -e "s/^CADDY_VER=.*/CADDY_VER=\"$NEWV\"/" -e "s/^(  \[caddy-(amd64|arm64)\]=).*/\1\"$s\"/" \
      -e "s/^ACME_SH_VER=.*/ACME_SH_VER=\"$ANEW\"/" -e "s/^ACME_SH_COMMIT=.*/ACME_SH_COMMIT=\"$APIN\"/" \
      "$ROOT/lib/versions.sh" > "$WORK/repo/lib/versions.sh"; }

# acme.sh 的上游: 本地一个真仓库, 两个 tag
ANEW=9.2.0; AOLD=9.1.0; UP="$WORK/acme-upstream"
git init -q -b master "$UP" >/dev/null 2>&1
g(){ e2e_git "$UP" -c user.name=t -c user.email=t@t -c commit.gpgsign=false -c tag.gpgsign=false "$@" >/dev/null 2>&1; }
acmev(){ printf '#!/usr/bin/env sh\nVER=%s\necho "acme.sh $*" >> "$FX_ROOT/calls.log"\n' "$1" > "$UP/acme.sh"; chmod 755 "$UP/acme.sh"; }
acmev $AOLD; g add -A; g commit -qm old; g tag -a $AOLD -m $AOLD
acmev $ANEW; g add -A; g commit -qm new; g tag -a $ANEW -m $ANEW
APIN="$(git -C "$UP" rev-parse "$ANEW^{commit}")"; AOLDC="$(git -C "$UP" rev-parse "$AOLD^{commit}")"
[[ -n "$APIN" && "$APIN" != "$AOLDC" ]] || { bad "acme.sh 的假上游没建成"; finish; }
printf '[url "file://%s"]\n\tinsteadOf = https://github.com/acmesh-official/acme.sh\n' "$UP" > "$WORK/gitconfig"
printf '[url "file:///nonexistent"]\n\tinsteadOf = https://github.com/acmesh-official/acme.sh\n' > "$WORK/gitconfig-down"

lan_fx_bind "$W" "$WORK/repo"
LAN_CADDY_BIN="$W/usr/local/bin/caddy"; LAN_LISTEN="127.0.0.1:$PORT"
export LAN_CADDY_BIN LAN_LISTEN GIT_CONFIG_GLOBAL="$WORK/gitconfig" GIT_CONFIG_NOSYSTEM=1

cat > "$W/bin/curl" <<'STUB'
#!/usr/bin/env bash
echo "curl $*" >> "$FX_CALLS"
[[ -e "$FX_ROOT/state/curl-fails" ]] && exit 22
while [[ $# -gt 0 ]]; do [[ "$1" == -o ]] && out="$2"; shift; done
cp "$FX_ROOT/dl/caddy.tgz" "$out"
STUB
# pdg-lan 在不在跑 = 那个进程活没活着; 启动就是按**盘上此刻那个** Caddy 文件拉起
cat > "$W/bin/systemctl" <<'STUB'
#!/usr/bin/env bash
echo "systemctl $*" >> "$FX_CALLS"
P="$FX_ROOT/state/pid"
alive(){ [[ -s "$P" ]] && kill -0 "$(cat "$P")" 2>/dev/null; }
halt(){ alive && { kill "$(cat "$P")"; while alive; do sleep 0.02; done; }; rm -f "$P"; true; }
boot(){ setsid "$LAN_CADDY_BIN" run < /dev/null > /dev/null 2>&1 & echo $! > "$P"; }
case "$1" in
  is-active) alive && { echo active; exit 0; }; echo inactive; exit 3;;
  restart|start) [[ "$2" == pdg-lan ]] || exit 0; halt; boot; exit 0;;
  stop) halt; exit 0;;
esac; exit 0
STUB
chmod 755 "$W/bin/curl" "$W/bin/systemctl"

run(){ local f="$WORK/last.out" rc
  ( set +e
    # shellcheck source=/dev/null
    source "$C"; "$@" ) > "$f" 2>&1; rc=$?
  cat "$f" >> "$WORK/run.log"; cat "$f"; return "$rc"; }
calls(){ grep -cE -- "$1" "$FX_CALLS" 2>/dev/null; true; }
ver(){ "$LAN_CADDY_BIN" version 2>/dev/null | cut -d' ' -f1; }
served(){ timeout 5 openssl s_client -connect "127.0.0.1:$PORT" -servername a.lan.test < /dev/null 2>/dev/null | grep -c 'BEGIN CERTIFICATE'; }
wait_up(){ for _ in $(seq 50); do [[ "$(served)" != 0 ]] && return 0; command sleep 0.1; done; return 1; }
left(){ local f; for f in "$W/usr/local/bin/"*; do [[ ! -e "$f" || "${f##*/}" == caddy ]] || printf '%s ' "${f##*/}"; done; }
data_sum(){ (cd "$ACME_HOME/data" && find . -type f -print0 | sort -z | xargs -0 sha256sum; stat -c '%a %n' ca/account.key); }
reset_case(){   # 每一格从同一个前像开始: 旧 Caddy 在跑、旧 acme.sh、库里有账户与证书
  systemctl stop pdg-lan; rm -f "$W/state/"* "$W/notify.log" "$W/event.log" "$LAN_ETC/follow-note" "$W/usr/local/bin/"*
  export GIT_CONFIG_GLOBAL="$WORK/gitconfig"
  echo '# caddy conf' > "$LAN_CADDYFILE"; publish ok; mkcaddy "$LAN_CADDY_BIN" $OLDV ok
  rm -rf "$ACME_HOME"; git clone -q --branch $AOLD https://github.com/acmesh-official/acme.sh "$ACME_HOME" >/dev/null 2>&1
  mkdir -p "$ACME_HOME/data/ca" "$ACME_HOME/data/a.lan.test_ecc"; echo key > "$ACME_HOME/data/ca/account.key"; chmod 600 "$ACME_HOME/data/ca/account.key"
  echo cert > "$ACME_HOME/data/a.lan.test_ecc/fullchain.cer"; DATA0="$(data_sum)"
  systemctl start pdg-lan; wait_up || { bad "反代起不来(端口 $PORT)"; finish; }
  PID0="$(cat "$W/state/pid")"; : > "$FX_CALLS"; }
same_old(){   # 旧的一点没动: 版本、进程、应答、没有残留
  is "$1: 仍是旧版, 没重启, 照常应答, 不留半成品" "$(ver) $([[ "$(cat "$W/state/pid")" == "$PID0" ]] && echo 同一进程) $(served) [$(left)]" "$OLDV 同一进程 1 []"; }

echo "══ 1. Caddy 换版 ══"
reset_case; out="$(run _lan_install_caddy)"; rc=$?
is "换上新版: rc / 版本 / 残留" "$rc $(ver) [$(left)]" "0 $NEWV []"
is "反代重启过, 握手有应答" "$([[ "$(cat "$W/state/pid")" != "$PID0" ]] && echo 新进程) $(served)" "新进程 1"
: > "$FX_CALLS"; run _lan_install_caddy >/dev/null; is "已是指定版本: 不下载、不重启" "$? $(calls '^curl') $(calls '(restart|stop|start) pdg-lan')" "0 0 0"

reset_case; touch "$W/state/curl-fails"; out="$(run _lan_install_caddy)"; is "下载失败 → rc 1" "$?" 1; same_old "下载失败"
reset_case; echo x >> "$W/dl/caddy.tgz"; out="$(run _lan_install_caddy)"; is "摘要不符 → rc 1" "$?" 1; same_old "摘要不符"
reset_case; publish reject; out="$(run _lan_install_caddy)"; is "新版不认现有配置 → rc 1" "$?" 1; same_old "新版不认配置"
reset_case; publish ok v1.2.3; out="$(run _lan_install_caddy)"; is "自报版本不对 → rc 1" "$?" 1; same_old "自报版本不对"

reset_case; publish crash; out="$(run _lan_install_caddy)"; rc=$?
is "新版起不来 → rc 1, 换回旧版, 不留半成品" "$rc $(ver) [$(left)]" "1 $OLDV []"
wait_up; is "换回之后反代重新应答" "$(systemctl is-active pdg-lan) $(served)" "active 1"
[[ "$out" == *"已换回 $OLDV"* ]] && ok "说清已换回哪一版" || bad "没说已换回: $out"

reset_case; systemctl stop pdg-lan; : > "$FX_CALLS"; run _lan_install_caddy >/dev/null
is "面板停用着: 只换文件, 不把反代拉起来" "$? $(ver) $(calls '(restart|start) pdg-lan') $(systemctl is-active pdg-lan)" "0 $NEWV 0 inactive"
reset_case; systemctl stop pdg-lan; rm -f "$LAN_CADDY_BIN" "$LAN_CADDYFILE"; run _lan_install_caddy >/dev/null
is "第一次安装(还没有 Caddy 与配置)" "$? $(ver) [$(left)]" "0 $NEWV []"

echo; echo "══ 2. acme.sh 换版, 不碰证书库 ══"
aver(){ sed -n 's/^VER=//p' "$ACME_HOME/acme.sh"; }; ahead(){ git -C "$ACME_HOME" rev-parse HEAD; }
reset_case; run _lan_install_acme >/dev/null
is "换上新版: rc / 版本 / commit" "$? $(aver) $(ahead)" "0 $ANEW $APIN"; is "data/ 一个字节没变(含权限)" "$(data_sum)" "$DATA0"
[[ -x "$ACME_HOME/acme.sh" ]] && ok "acme.sh 可执行" || bad "acme.sh 没有可执行位"
reset_case; export GIT_CONFIG_GLOBAL="$WORK/gitconfig-down"; run _lan_install_acme >/dev/null
is "取不到 → rc 1, 旧版原样可用" "$? $(aver) $(ahead)" "1 $AOLD $AOLDC"; is "取不到: data/ 没变" "$(data_sum)" "$DATA0"
reset_case; sed -i "s/^ACME_SH_COMMIT=.*/ACME_SH_COMMIT=\"$(printf '0%.0s' $(seq 40))\"/" "$WORK/repo/lib/versions.sh"; out="$(run _lan_install_acme)"
is "commit 对不上(tag 被移动) → rc 1, 新代码不进目录" "$? $(aver) $(ahead)" "1 $AOLD $AOLDC"; is "commit 对不上: data/ 没变" "$(data_sum)" "$DATA0"
[[ "$out" == *"commit 对不上, 拒绝使用"* ]] && ok "说清是 commit 对不上, 不说成下载失败" || bad "没说清原因: $out"
reset_case; rm -rf "$ACME_HOME"; run _lan_install_acme >/dev/null; is "第一次安装" "$? $(aver) $(ahead)" "0 $ANEW $APIN"

echo; echo "══ 3. 每天那次检查里跟上 ══"
note(){ cat "$W/notify.log" 2>/dev/null; }; nnote(){ [[ -s "$W/notify.log" ]] && grep -c '^notify ' "$W/notify.log" || echo 0; }
reset_case; run _lan_follow 1 >/dev/null
is "两样都换: 只发一条通知, 两样都写上" "$? $(nnote) $(note | grep -c "Caddy 已更新: $OLDV → $NEWV。") $(note | grep -c "acme.sh 已更新: $AOLD → $ANEW。")" "0 1 1 1"
is "两样都换: 记两行事件" "$(grep -cE '^event=lan.follow part=(caddy|acme) result=ok from=\S+ to=\S+$' "$W/event.log")" 2
rm -f "$W/notify.log" "$W/event.log"; : > "$FX_CALLS"; out="$(run _lan_follow 1)"
is "都是指定版本: 不出声、不通知、不记事件、不下载" "$? [$out] $(nnote) $(test -e "$W/event.log" && echo 有) $(calls '^curl')" "0 [] 0  0"

reset_case; touch "$W/state/curl-fails"; run _lan_follow 1 >/dev/null
is "Caddy 下载失败: 通知一次, 说明仍是旧版" "$? $(nnote) $(note | grep -c "Caddy 未能更新(仍为 $OLDV): 下载失败。次日自动重试。")" "0 1 1"
is "失败事件" "$(grep -c "^event=lan.follow part=caddy result=fail from=$OLDV to=$OLDV why=下载失败$" "$W/event.log")" 1
rm -f "$W/notify.log"; run _lan_follow 1 >/dev/null; is "第二天同一个原因: 不再通知" "$(nnote)" 0
rm -f "$W/state/curl-fails"; echo x >> "$W/dl/caddy.tgz"; run _lan_follow 1 >/dev/null; is "换了原因: 再通知一次" "$(nnote)" 1
publish ok; rm -f "$W/notify.log"; run _lan_follow 1 >/dev/null
is "后来换成了: 通知, 并清掉记录" "$(note | grep -c "Caddy 已更新: $OLDV → $NEWV。") $(test -e "$LAN_ETC/follow-note" && echo 还在)" "1 "
reset_case; run _lan_follow 0 >/dev/null; is "手工运行(不带 --notify): 照换, 不发通知" "$(ver) $(nnote)" "$NEWV 0"
reset_case; systemctl stop pdg-lan; rm -rf "$LAN_CADDY_BIN" "$ACME_HOME"; : > "$FX_CALLS"; out="$(run _lan_follow 1)"
is "两样都没装(没用内网面板): 什么都不做" "$? [$out] $(calls '^curl') $(test -e "$ACME_HOME" && echo 建了) $(test -e "$LAN_CADDY_BIN" && echo 装了)" "0 [] 0  "

reset_case; touch "$W/state/curl-fails"; out="$(run _lan_renew --notify)"
is "换版失败不挡续期: acme.sh --cron 照常跑" "$(calls "^acme.sh --home $ACME_HOME/data --cron$")" 1
first="$(grep -nE '^curl|^acme.sh ' "$FX_CALLS" | head -1)"; [[ "$first" == *curl* ]] && ok "先跟版本, 再续期" || bad "次序不对: $first"

echo; echo "══ 4. 写死的几处 ══"
body="$(sed -n '/^_lan_cert()/,/^}/p' "$PDG")"; [[ "$body" == *'--keylength ec-384'* ]] && ok "签发用 ec-384(指定的 acme.sh 不接受新签 ec-256)" || bad "签发的密钥类型不是 ec-384"
body="$(sed -n '/^_lan_install_acme()/,/^}/p' "$PDG" | grep -v '^ *#')"; [[ -n "$body" ]] || bad "抽不到 _lan_install_acme"
[[ "$body" == *'rm -rf'* ]] && bad "_lan_install_acme 又在删目录 —— 证书库就在里面" || ok "_lan_install_acme 不删目录"
lan_fx_guard127 "$WORK/run.log" || bad "闭包漏抽依赖"
finish
