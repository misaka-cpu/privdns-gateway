#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# acme.sh 换版: 取件 → 核对 → 改写 lib/versions.sh 的 ACME_SH_VER 与 ACME_SH_COMMIT 两行。
#
#   tools/bump-kernel.sh acme.sh 3.1.8        (由它转过来; 每周检查 tools/kernel-watch.sh 也走这里)
#
# 它和 mihomo / caddy 不同: 上游是 git 仓库, 钉的是 commit, 没有按架构分的二进制。CI 也不会真的签发证书,
# 所以在换钉值**之前**用要换上的那一份真跑一次, 核三件 CI 看不见的事:
#   · 自报版本就是要的那一版;
#   · 它还接受我们签发用的密钥类型(3.1.8 起拒绝新签 ec-256, 只换版本号的话, 加面板后重签会失败);
#   · 去广告那张「DNS 服务商 → API 域名」的表在新脚本里仍然对得上(对不上时去广告会拒绝启用)。
# 任何一件不成立就停, 不改文件 —— 那时要先改产品代码, 再换版。只改钉值: 不提交、不推送。
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${PDG_BUMP_ROOT:-$(cd "$HERE/.." && pwd)}"     # 测试可指向沙箱副本
VERSIONS="$ROOT/lib/versions.sh"; URL=https://github.com/acmesh-official/acme.sh
die(){ echo "❌ $*" >&2; exit 1; }
say(){ echo "$*" >&2; }

VER="${1:-}"
[[ $# -eq 1 && "$VER" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "用法: tools/bump-kernel.sh acme.sh X.Y.Z(acme.sh 的版本号不带 v), 得到 '$*'"
CUR="$(sed -n 's/^ACME_SH_VER="\([^"]*\)".*/\1/p' "$VERSIONS" 2>/dev/null)"
[[ -n "$CUR" ]] || die "在 $VERSIONS 里找不到 ACME_SH_VER"
[[ "$CUR" != "$VER" ]] || die "ACME_SH_VER 已经是 $VER —— 无需改动"
KL="$(grep -v '^ *#' "$ROOT/lib/pdg/lan.sh" | grep -oE -- '--keylength [a-z0-9-]+' | sort -u | cut -d' ' -f2)"
[[ "$KL" =~ ^[a-z0-9-]+$ ]] || die "读不出签发用的密钥类型(lib/pdg/lan.sh 里应恰好一种, 得到 '$KL')"
say "== acme.sh: $CUR → $VER =="

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
git clone -q --depth 1 --branch "$VER" "$URL" "$WORK/a" 2>/dev/null || die "取不到 $URL 的 tag $VER"
COMMIT="$(git -C "$WORK/a" rev-parse HEAD)"
[[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || die "读不出 tag $VER 的 commit"
got="$(sed -n 's/^VER=//p' "$WORK/a/acme.sh" | head -1)"
[[ "$got" == "$VER" ]] || die "自报版本是 '$got', 不是 $VER"
say "  自报版本 ✓ $VER  commit $COMMIT"
HOME="$WORK/home" bash "$WORK/a/acme.sh" --home "$WORK/home" --create-domain-key -d example.invalid --keylength "$KL" > "$WORK/key.log" 2>&1 \
  || die "$VER 不接受签发用的密钥类型 $KL: $(tail -2 "$WORK/key.log" | tr '\n' ' ')
   先改 lib/pdg/lan.sh 里的 --keylength, 再换版"
say "  密钥类型 ✓ 仍接受 $KL"
python3 -I -B - "$ROOT/deploy/bot" "$WORK/a" <<'PY' || die "去广告的 DNS 服务商表与 $VER 的脚本对不上 —— 先改 deploy/bot/adblock.py 的 PROVIDER_API_HOSTS"
import sys
sys.path.insert(0, sys.argv[1])
import adblock
bad = {p: adblock.provider_api_hosts(p, sys.argv[2])[1] for p in adblock.PROVIDER_API_HOSTS}
bad = {p: why for p, why in bad.items() if why}
if bad or not adblock.PROVIDER_API_HOSTS:
    sys.exit("  对不上: %s" % bad)
PY
say "  DNS 服务商的 API 域名 ✓ 与脚本一致"

# 同目录暂存、验完再改名, 与 bump-kernel.sh 同一条理由: 不能停在"版本换了、commit 没换"
STAGE="$(mktemp "$VERSIONS.pdg-bump.XXXXXX")" || die "建不出暂存文件"
trap 'rm -f "$STAGE"; rm -rf "$WORK"' EXIT
sed -e "s/^ACME_SH_VER=\"[^\"]*\"/ACME_SH_VER=\"$VER\"/" -e "s/^ACME_SH_COMMIT=\"[^\"]*\"/ACME_SH_COMMIT=\"$COMMIT\"/" "$VERSIONS" > "$STAGE" || die "改写失败"
[[ "$(grep -cxF -e "ACME_SH_VER=\"$VER\"" -e "ACME_SH_COMMIT=\"$COMMIT\"" "$STAGE")" == 2 ]] || die "回读对不上 —— 正式文件未动"
[[ "$(diff "$VERSIONS" "$STAGE" | grep -c '^>')" == 2 ]] || die "改动不是恰好两行 —— 正式文件未动"
bash -n "$STAGE" || die "改写后语法坏了 —— 正式文件未动"
chmod --reference="$VERSIONS" "$STAGE" && mv -f "$STAGE" "$VERSIONS" || die "替换失败 —— 正式文件未动"
say "  已改写 lib/versions.sh 两行"
