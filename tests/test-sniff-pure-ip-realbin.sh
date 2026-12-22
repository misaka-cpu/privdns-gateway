#!/usr/bin/env bash
# ───────────────────────────────────────────────────────────────────────────
# 真内核回归: 纯 IP 连接的嗅探跳过表不能再把手机的代理整片关掉。
#
# 现场(v1.14.6 及以前; mihomo v1.19.34 / v1.19.35 都有): 手机经网关代理的连接是 DNS 劫持过来的,
# 目的全是网关自己的 IP:443 —— 只有一个。嗅探器按目的 IP:端口记失败, 超过 5 次就进跳过表、600 秒
# 内不再嗅探。几条连上就不发数据的连接(App 预连、保活)就能把它记满, 之后每一条代理连接都拿不到
# 域名、撞第一条防回环规则被 REJECT: 需要代理的 App 整片打不开约 10 分钟, 国内网站照常。
# 修法: sniffer.force-domain 指向只匹配空 Host 的内联规则集(sb2mihomo.PURE_IP_PROVIDER) ——
# 强制嗅探的连接既不查也不写跳过表。
#
# 这一支用**真二进制 + 产品渲染器渲出来的配置**跑三段:
#   A 正控: 两次正常 TLS 必须通(改道、嗅探、替身 DNS / TLS 都在工作, 否则后面的结论都不算数);
#   S 6 条连上就不发数据的连接(每条都要被 mihomo 在 1 秒嗅探超时后关掉)之后, 正常 TLS 仍必须通;
#   G 经 8445 混合入站 CONNECT 一个解析不到的名字, 再用能解析的 SNI 做 TLS: 必须不通 ——
#     已带域名的连接不被强制嗅探改目标(force-domain 只该管纯 IP 连接)。
# 然后是**负控**: 同一份配置只去掉 force-domain, 再跑 A + S, S 之后那次 TLS 必须失败。负控不红
# = 用例分不出修没修(或者上游改了跳过表的语义), 整支判失败。所以它也是换核(内核跟随 / 升钉值)
# 时的护栏: 上游哪天改了 forceSniffer 或跳过表, 这里会红, 要人去重新看一遍这个修法还成不成立。
#
# 环境: unshare -Urnm 里搭网关(dummy 网卡上的文档保留地址 + nft 改道 + 替身 DNS / TLS)与一个客户端
# netns(veth, 来源在 172.22.0.0/16, 与手机同段)。不碰宿主网络与文件, 不要 root。
# CI(PDG_TEST_STRICT=1)缺能力判失败; 本机缺能力记 [SKIP] 并说明缺什么。
# ───────────────────────────────────────────────────────────────────────────
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
SELF="$HERE/$(basename "${BASH_SOURCE[0]}")"
HELP="$HERE/helpers/sniff_pure_ip_net.py"
GW=192.0.2.10          # 网关地址(配置里第一条防回环规则就是它)
UP=198.51.100.20       # 替身「外面的服务器」(TLS)
NSIP=198.51.100.53     # 替身 DNS
SNI=pip.test           # 手机要访问的名字(替身 DNS 只答它)

# ══ 命名空间里的那一半 ══════════════════════════════════════════════════════
# $1=工作目录 $2=mihomo。搭好网关与客户端, 两份配置各起一次 mihomo(跳过表在进程内存里,
# 各起一次才互不影响), 探针输出写到 <工作目录>/<fix|neg>.probe。
inner(){
  local W="$1" BIN="$2" rt v P1 P2 P3 i
  export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C.UTF-8
  # resolv.conf 在宿主上常是指向 /run 的软链接: 先解析出目标, 再盖 tmpfs(之后就解析不到了)
  rt="$(readlink -f /etc/resolv.conf 2>/dev/null)"
  mount -t tmpfs none /run && mkdir -p /run/netns || { echo "inner: /run 盖不上 tmpfs"; return 5; }
  if [[ -L /etc/resolv.conf && -n "$rt" && "${rt#/run/}" != "$rt" ]]; then
    mkdir -p "$(dirname "$rt")" && printf 'nameserver %s\n' "$NSIP" > "$rt" || { echo "inner: resolv.conf"; return 5; }
  else
    printf 'nameserver %s\n' "$NSIP" > "$W/resolv.conf"
    mount --bind "$W/resolv.conf" /etc/resolv.conf || { echo "inner: resolv.conf"; return 5; }
  fi
  { ip link set lo up && ip link add dum0 type dummy && ip link set dum0 up; } || { echo "inner: dum0"; return 5; }
  for i in "$GW" "$UP" "$NSIP"; do ip addr add "$i/32" dev dum0 || { echo "inner: addr"; return 5; }; done
  nft -f "$W/nft.conf" || { echo "inner: nft"; return 5; }
  { ip netns add pcl && ip link add vh type veth peer name vc netns pcl \
    && ip addr add 172.22.255.1/30 dev vh && ip link set vh up \
    && ip -n pcl addr add 172.22.255.2/30 dev vc && ip -n pcl link set vc up && ip -n pcl link set lo up \
    && ip -n pcl route add default via 172.22.255.1; } || { echo "inner: 客户端 netns"; return 5; }
  python3 -I "$HELP" dns "$NSIP" "$SNI" "$UP" > "$W/dns.log" 2>&1 & P1=$!
  python3 -I "$HELP" tls "$UP" 443 "$W/srv.pem" "$W/srv.key" > "$W/tls.log" 2>&1 & P2=$!
  for ((i = 0; i < 50; i++)); do
    grep -q ready "$W/dns.log" && grep -q ready "$W/tls.log" && break; sleep 0.1
  done
  echo "inner: 替身 dns=$(grep -c ready "$W/dns.log") tls=$(grep -c ready "$W/tls.log")"
  for v in fix neg; do
    mkdir -p "$W/home-$v"
    "$BIN" -d "$W/home-$v" -f "$W/$v.yaml" > "$W/$v.mihomo.log" 2>&1 & P3=$!
    for ((i = 0; i < 80; i++)); do
      [[ -n "$(ss -ltnH 'sport = :7893')" && -n "$(ss -ltnH 'sport = :8445')" ]] && break; sleep 0.25
    done
    echo "inner: $v 7893 监听 $(ss -ltnH 'sport = :7893' | wc -l) 行, 8445 监听 $(ss -ltnH 'sport = :8445' | wc -l) 行"
    if [[ "$v" == fix ]]; then i=ASG; else i=AS; fi
    ip netns exec pcl python3 -I "$HELP" probe --dst "$GW" --sni "$SNI" --cafile "$W/ca.pem" \
      --phases "$i" > "$W/$v.probe" 2>&1
    echo "inner: $v 探针 rc=$?"
    kill "$P3" 2>/dev/null; wait "$P3" 2>/dev/null
  done
  kill "$P1" "$P2" 2>/dev/null; wait 2>/dev/null
  echo "inner: 收尾"
}
if [[ "${1:-}" == --inner ]]; then inner "$2" "$3"; exit $?; fi

# ══ 外面那一半: 备料、进命名空间、判定 ══════════════════════════════════════
pass=0; nfail=0
ok(){ echo "[OK]   $1"; pass=$((pass+1)); }
bad(){ echo "[FAIL] $1"; nfail=$((nfail+1)); }
# 缺能力: CI 严格模式判失败(SKIP 不许冒充通过), 本机记 SKIP。
lack(){
  if [[ -n "${PDG_TEST_STRICT:-}" ]]; then bad "$1"; echo "通过 $pass, 失败 $nfail"; exit 1; fi
  echo "[SKIP] $1"; echo "通过 0, 失败 0, 跳过 1"; exit 0
}
echo "══ 纯 IP 强制嗅探 · 真内核回归 ══"
for t in unshare ip nft ss openssl python3; do
  command -v "$t" >/dev/null 2>&1 || [[ -x "/usr/sbin/$t" || -x "/sbin/$t" ]] || lack "缺 $t"
done

# 钉死版 mihomo(只找, 不取件)。判据用生产那一个(pdg_mihomo_binary_ok): 自报版本对、内容不对的不认。
MARCH="$(dpkg --print-architecture 2>/dev/null)"; [[ "$MARCH" == arm64 ]] || MARCH=amd64
MIHOMO_SRC=""
for c in "${PDG_TEST_MIHOMO:-}" "$ROOT/tests/.bin/mihomo" /usr/local/bin/mihomo /opt/pdg-e2e-bin/mihomo; do
  [[ -n "$c" && -f "$c" ]] || continue
  # shellcheck source=/dev/null
  if ( . "$ROOT/lib/versions.sh" 2>/dev/null && pdg_mihomo_binary_ok "$MARCH" "$MIHOMO_VER" "$c" ) >/dev/null 2>&1; then
    MIHOMO_SRC="$c"; break
  fi
done
[[ -n "$MIHOMO_SRC" ]] || lack "拿不到钉死版 mihomo($MARCH)。CI 由「校验并安装钉定 mihomo」备好; 本机: bash tests/prepare-mihomo.sh 或 PDG_TEST_MIHOMO=<路径>"
unshare -Urnm --propagation private true 2>/dev/null \
  || lack "建不出用户 + 网络 + 挂载命名空间(unshare -Urnm)。CI 的 lint job 有「放开非特权用户命名空间」那一步"

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
install -m755 "$MIHOMO_SRC" "$WORK/mihomo" || { bad "复制 mihomo 失败"; echo "通过 $pass, 失败 $nfail"; exit 1; }

# 两份配置: 产品渲染器原样渲出来的(fix), 与只去掉 force-domain 的(neg)。模型照 install.sh:
# config.json.tmpl 的 __SERVER_IP__ 换成网关地址 → sb2mihomo.singbox_to_mihomo(redir_port=7893)。
if ! python3 -I -B - "$ROOT" "$WORK" "$GW" > "$WORK/render.out" 2>&1 <<'PY'
import copy, json, os, sys
root, work, gw = sys.argv[1:4]
sys.path.insert(0, os.path.join(root, "deploy", "bot"))
import sb2mihomo
tmpl = open(os.path.join(root, "deploy", "singbox", "config.json.tmpl"), encoding="utf-8").read()
assert tmpl.count("__SERVER_IP__") == 1, "模板里 __SERVER_IP__ 不是恰好一处"
cfg, _meta = sb2mihomo.singbox_to_mihomo(json.loads(tmpl.replace("__SERVER_IP__", gw)), redir_port=7893)
want = ["rule-set:" + sb2mihomo.PURE_IP_PROVIDER]
assert cfg["sniffer"].get("force-domain") == want, cfg["sniffer"]
assert cfg["rules"][0] == "IP-CIDR,%s/32,REJECT,no-resolve" % gw, cfg["rules"][0]
neg = copy.deepcopy(cfg)
del neg["sniffer"]["force-domain"]
for name, c in (("fix", cfg), ("neg", neg)):
    with open(os.path.join(work, name + ".yaml"), "x", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=2)
print("渲染: 第一条规则是防回环 REJECT; fix 有 force-domain, neg 没有")
PY
then
  bad "渲染配置失败: $(tail -3 "$WORK/render.out" | tr '\n' ' ')"; echo "通过 $pass, 失败 $nfail"; exit 1
fi
ok "$(tail -1 "$WORK/render.out")"
# 只留改道这一条(与产品同义: 内网段来源的 443 改道到 mihomo 7893)。防火墙本身由别的测试覆盖。
cat > "$WORK/nft.conf" <<NFT
table inet pdgpip {
  chain pre {
    type nat hook prerouting priority dstnat; policy accept;
    ip saddr 172.22.0.0/16 ip daddr $GW tcp dport 443 redirect to :7893
  }
}
NFT
# 证书扩展自己写全, 不靠发行版 openssl.cnf 的默认值: Python 3.13 起客户端默认开 VERIFY_X509_STRICT,
# CA 没有 keyUsage 就拒(CI 是 3.14, 开发机 3.11 不开)。探针里也显式打开它, 免得只在 CI 上红。
cat > "$WORK/pki.cnf" <<PKI
[req]
distinguished_name = dn
[dn]
[ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
[srv]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:$SNI
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
PKI
if ! ( cd "$WORK" \
  && openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout ca.key -out ca.pem \
       -days 2 -subj /CN=pip-test-ca -config pki.cnf -extensions ca \
  && openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout srv.key -out srv.csr \
       -subj "/CN=$SNI" -config pki.cnf \
  && openssl x509 -req -in srv.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 \
       -extfile pki.cnf -extensions srv -out srv.pem
) > "$WORK/openssl.out" 2>&1; then
  bad "造证书失败: $(tail -2 "$WORK/openssl.out" | tr '\n' ' ')"; echo "通过 $pass, 失败 $nfail"; exit 1
fi

timeout 240 unshare -Urnm --propagation private bash "$SELF" --inner "$WORK" "$WORK/mihomo" > "$WORK/inner.log" 2>&1
irc=$?
sed 's/^/        /' "$WORK/inner.log"
for v in fix neg; do
  [[ -f "$WORK/$v.probe" ]] && sed "s/^/        $v: /" "$WORK/$v.probe"
done

# ── 判定 ──
res(){ sed -n "s/^ev=probe ph=$2 i=$3 res=\([^ ]*\) .*/\1/p" "$WORK/$1.probe" 2>/dev/null; }
peer6(){ [[ "$(grep -c '^ev=silent ph=S i=[1-6] by=peer ' "$WORK/$1.probe" 2>/dev/null)" == 6 ]]; }
if [[ $irc -ne 0 ]] || ! grep -q '^ev=done' "$WORK/fix.probe" 2>/dev/null \
   || ! grep -q '^ev=done' "$WORK/neg.probe" 2>/dev/null; then
  bad "命名空间里没跑完(rc=$irc), 下面的判定不作数; 看上面 inner: 那几行"
  echo "通过 $pass, 失败 $nfail"; exit 1
fi
for v in fix neg; do
  [[ "$(res $v A 1)$(res $v A 2)" == OKOK ]] \
    && ok "$v 正控: 两次正常 TLS 都通(改道、嗅探、替身 DNS / TLS 都在工作)" \
    || bad "$v 正控不通(A: $(res $v A 1) / $(res $v A 2)) —— 环境没搭对, 这一份的结论不算数"
  peer6 "$v" && ok "$v 前提: 6 条不发数据的连接都被 mihomo 关掉(嗅探超时后撞防回环规则)" \
    || bad "$v 前提不成立: 6 条静默连接不全是被对端关掉的 —— 嗅探超时或规则的行为变了, 跳过表根本没被喂到"
done
[[ "$(res fix S 1)$(res fix S 2)" == OKOK ]] \
  && ok "修复: 6 条静默连接之后正常 TLS 仍通(2 秒、4 秒各一次)" \
  || bad "修复版配置下 6 条静默连接之后 TLS 不通(S: $(res fix S 1) / $(res fix S 2)) —— 跳过表又把代理关了"
g="$(sed -n 's/^ev=gprobe connect=\([^ ]*\) res=\([^ ]*\) .*/\1 \2/p' "$WORK/fix.probe")"
if [[ "${g%% *}" == 200 && "${g#* }" != OK ]]; then
  ok "已带域名的连接(8445 CONNECT 一个解析不到的名字)没被强制嗅探改成 SNI 的目标($g)"
else
  bad "8445 CONNECT 的结果不对($g): 200 + 不通才说明没被改目标"
fi
if [[ -n "$(res neg S 1)" && "$(res neg S 1)" != OK ]]; then
  ok "负控: 只去掉 force-domain, 同一用例转红(S 之后的 TLS: $(res neg S 1)) —— 用例分得出修没修"
else
  bad "负控没红(去掉 force-domain 后 S 之后的 TLS: $(res neg S 1)) —— 用例分不出修没修, 或上游改了跳过表"
fi
if grep -E 'level=(error|fatal)' "$WORK/fix.mihomo.log" >/dev/null; then
  bad "修复版配置下 mihomo 日志有 error / fatal: $(grep -E 'level=(error|fatal)' "$WORK/fix.mihomo.log" | head -2 | tr '\n' ' ')"
else
  ok "修复版配置下 mihomo 日志没有 error / fatal"
fi
echo "────"
echo "通过 $pass, 失败 $nfail"
(( nfail == 0 ))
