#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# pdg kernel(内核跟随上游)的编排: 真的 _kernel_* / _core_swap_verify / _update_core_binary,
# 真的 kernelfollow.py 判定, 真的钉死版 mihomo(tests/.bin/mihomo)做配置校验。
#
# 打桩的只有三样外部世界, 都在测试这一侧, 生产代码里没有任何测试开关:
#   · 取件: curl 桩从本地目录喂文件(喂的是**真** mihomo 重新 gzip 的下载物);
#   · 上游 API / 换核体检 / Telegram: kernelfollow.py 换成一个薄壳, 载入真模块后只替换
#     _http_get、health、notify 三个函数(分别读夹具文件 / 按序列返回体检结果 / 记日志);
#   · systemd: systemctl 桩(与 test-mihomo-real-swap.sh 同一套);
#   · journal: logger 桩, 把 _pdg_event 打出的机读事件(docs/events.md)逐行记进 event.log。
#
# 换上之前的「手机代理那种连接」检查(kernelfollow.phonecheck)**不打桩**: 真内核在真的隔离网络里跑,
# 现网配置用产品渲染器渲出来的那份(PDG_MIHOMO_CFG)。检查本身分不分得出好坏见 test-kernel-phonecheck-realbin.py。
#
# 断言的是落盘结果, 不是输出文案: 内核文件的摘要、本机记录的字段、通知日志、取件次数。
# 每一格先确认夹具真的执行过(函数抽得到、shim 真被调用), 再谈"没动"。
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/pdg-kfcli.XXXXXX")"
[[ -n "${PDG_KEEP_TMP:-}" ]] || trap 'rm -rf "$WORK"' EXIT
pass=0; nfail=0
ok(){ echo "[OK]   $1"; pass=$((pass+1)); }
bad(){ echo "[FAIL] $1"; nfail=$((nfail+1)); }
finish(){ echo "通过 $pass, 失败 $nfail"; [[ "$nfail" == 0 ]]; exit $?; }
# shellcheck source=lib/versions.sh
source "$ROOT/lib/versions.sh"

REAL="${PDG_TEST_MIHOMO:-$ROOT/tests/.bin/mihomo}"
if [[ ! -x "$REAL" ]]; then
  if [[ -n "${PDG_TEST_STRICT:-}${CI:-}" ]]; then
    bad "拿不到钉死版 mihomo —— 严格模式下这是失败, 不是跳过。备一份: bash tests/prepare-mihomo.sh"; finish
  fi
  echo "[SKIP] 没有钉死版 mihomo(bash tests/prepare-mihomo.sh 可备好) —— 这是未验, 不是通过"; exit 0
fi
MARCH=amd64
[[ "$(dpkg --print-architecture 2>/dev/null || echo amd64)" == amd64 ]] \
  || { echo "[SKIP] 本支只在 amd64 上跑(夹具用的是 amd64 真内核)"; exit 0; }
if ! unshare -U -r --net --pid --fork --kill-child -- true 2>/dev/null; then
  if [[ -n "${PDG_TEST_STRICT:-}${CI:-}" ]]; then
    bad "建不出用户 + 网络命名空间(换核前的检查要用) —— 严格模式下这是失败, 不是跳过"; finish
  fi
  echo "[SKIP] 建不出用户 + 网络命名空间(换核前的检查要用) —— 这是未验, 不是通过"; exit 0
fi
PIN="$MIHOMO_VER"; PIN_BIN="${PDG_SHA256[mihomo-bin-$MARCH]:-}"
[[ "$(sha256sum "$REAL" | cut -d' ' -f1)" == "$PIN_BIN" ]] \
  && ok "前提: tests/.bin/mihomo 就是钉死版 $PIN" \
  || { bad "tests/.bin/mihomo 与钉值不符 —— 夹具不可信"; finish; }

# ── 抽取生产函数 ──────────────────────────────────────────────────────────────
# 单行函数(`f(){ …; }`)只取那一行: 按 /^f(){/,/^}/ 取会读穿到下一个函数的结尾, 把别的函数一起带进来。
xt(){
  awk -v f="$1(){" '
    index($0, f) == 1 { print; if ($0 ~ /; *}[[:space:]]*$/) exit; on = 1; next }
    on { print; if ($0 ~ /^}/) exit }' "$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")"
}
FNS=(_core_bindir _pdg_sha _core_stash_kernel _core_restore_prev _core_kernel_stable _core_restart_clean
     _core_listeners _core_swap_verify _pdg_mktemp_dir _core_dl_reason _update_core_binary _pdg_module
     _kf _kernel_arch _kernel_installed _kernel_install _kernel_note _kernel_note_auto_error _kernel_exit_notify _kernel_host _kernel_upgrade
     _kernel_revert _kernel_tick _kernel_status cmd_kernel _pdg_event _kernel_ev)
: > "$WORK/h.sh"
miss=""
for f in "${FNS[@]}"; do
  body="$(xt "$f")"
  [[ -n "$body" ]] || miss="$miss $f"
  printf '%s\n' "$body" >> "$WORK/h.sh"
done
[[ -z "$miss" ]] && ok "生产函数全部抽到(${#FNS[@]} 个)" || bad "抽不到:$miss"
BIN="$WORK/bin"; CFG="$WORK/etc-mihomo"; ETC="$WORK/etc"; SRV="$WORK/serve"
mkdir -p "$BIN" "$CFG" "$ETC" "$SRV" "$WORK/repo/lib" "$WORK/repo/deploy/bot"
{
  grep -E '^PDG_CORE_(CONNECT_TIMEOUT|MAX_TIME)=' "$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")"
  grep -E '^KF_[A-Z]+=' "$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")"      # 全局状态行原样取自生产文件
  echo 'c_g(){ echo "$*"; }; c_y(){ echo "$*"; }; sleep(){ :; }; need_root(){ :; }; _lock(){ :; }'
  echo 'hostname(){ echo testgw; }; dpkg(){ echo amd64; }; ss(){ :; }'
  # logger 桩: 记下标识 / 级别 / 正文, 好核对 _pdg_event 的调用形状, 而不只是正文
  echo "logger(){ local t='' p=''; while [[ \$# -gt 0 ]]; do case \"\$1\" in -t) t=\"\$2\"; shift;; -p) p=\"\$2\"; shift;; --) shift; break;; esac; shift; done"
  echo "          printf '%s\\n' \"[\$t|\$p] \$*\" >> '$WORK/event.log'; }"
  # 取件桩: 记下 URL, 按 URL 的文件名从本地目录喂; 没有这个文件 → curl 的 22(HTTP 错误)
  echo "curl(){ local o='' u=''; while [[ \$# -gt 0 ]]; do case \"\$1\" in -o) o=\"\$2\"; shift;; https://*) u=\"\$1\";; esac; shift; done"
  echo "        echo \"\$u\" >> '$WORK/curl.log'; [[ -f '$SRV/'\"\${u##*/}\" ]] || return 22; cp '$SRV/'\"\${u##*/}\" \"\$o\"; }"
  echo "_core_config_check(){ \"\$2/mihomo\" -t -d '$CFG' -f '$CFG/config.yaml' > '$WORK/cfgchk.log' 2>&1; }"
  echo 'systemctl(){ case "$1" in is-active) echo active;; reset-failed) return 1;; show) echo 0;; esac; return 0; }'
  echo 'HARNESS_OK=1'
} >> "$WORK/h.sh"
bash -n "$WORK/h.sh" 2>/dev/null && ok "夹具可解析" || { bad "夹具语法错 —— 后面的断言都不算数"; finish; }

cat > "$CFG/config.yaml" <<'Y'
mixed-port: 17898
mode: rule
log-level: silent
external-controller: ''
rules:
  - MATCH,DIRECT
Y

# 现网配置: 产品渲染器原样渲出来的(good), 与只去掉 force-domain 的(nofix)。
python3 -I -B - "$ROOT" "$WORK" <<'PY' && ok "前提: 现网配置由产品渲染器渲出(good / nofix 各一份)" || { bad "渲不出现网配置"; finish; }
import json, os, sys
root, work = sys.argv[1:3]
sys.path.insert(0, os.path.join(root, "deploy", "bot"))
import sb2mihomo
with open(os.path.join(root, "deploy", "singbox", "config.json.tmpl"), encoding="utf-8") as f:
    c, _meta = sb2mihomo.singbox_to_mihomo(json.loads(f.read().replace("__SERVER_IP__", "203.0.113.9")), redir_port=7893)
for name in ("good", "nofix"):
    with open(os.path.join(work, name + ".json"), "x", encoding="utf-8") as f:
        json.dump(c, f)
    c["sniffer"].pop("force-domain", None)
PY
LIVE="$WORK/good.json"

# 下载物: 真 mihomo 重新 gzip。钉值那一格的归档摘要随之算出, 注入夹具 versions.sh; 二进制钉值用真的。
gzip -nc "$REAL" > "$SRV/mihomo-linux-amd64-$PIN.gz"
GZ_SHA="$(sha256sum "$SRV/mihomo-linux-amd64-$PIN.gz" | cut -d' ' -f1)"
{ echo "MIHOMO_VER=\"$PIN\""
  echo "declare -A PDG_SHA256=( [mihomo-$MARCH]=\"$GZ_SHA\" [mihomo-bin-$MARCH]=\"$PIN_BIN\" )"
  for f in pdg_mihomo_version pdg_mihomo_is_version pdg_mihomo_binary_ok pdg_verify_sha256; do
    sed -n "/^$f(){/,/^}/p" "$ROOT/lib/versions.sh"
  done
} > "$WORK/repo/lib/versions.sh"

# kernelfollow.py 的测试壳: 真模块 + 三个替换(上游 API / 体检 / 通知)。生产文件一个字节都不改。
cat > "$WORK/repo/deploy/bot/kernelfollow.py" <<PY
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("kernelfollow", "$ROOT/deploy/bot/kernelfollow.py")
kf = importlib.util.module_from_spec(spec); spec.loader.exec_module(kf)
kf.STATE = "$ETC/kernel.json"
def _bump(name):
    p = "$WORK/" + name + ".n"
    n = int(open(p).read()) if os.path.exists(p) else 0
    open(p, "w").write(str(n + 1)); return n
def _http_get(url):
    _bump("api"); open("$WORK/api.log", "a").write(url + "\n")
    return open("$WORK/release.json", "rb").read()
def health():
    n = _bump("health")
    seq = [l for l in open("$WORK/health.seq").read().splitlines() if l.strip()]
    return json.loads(seq[min(n, len(seq) - 1)])
def notify(text):
    if os.path.exists("$WORK/notify.fail"): return False
    open("$WORK/notify.log", "a").write(text + "\n"); return True
kf._http_get, kf.health, kf.notify = _http_get, health, notify
sys.exit(kf.main(sys.argv[1:]))
PY

OLDV=v1.19.29
mkold(){ printf '#!/bin/sh\n# OLD-%s\ncase "$1" in -v) echo "Mihomo Meta %s linux amd64";; esac\nexit 0\n' "$OLDV" "$OLDV" \
           > "$BIN/mihomo"; chmod 755 "$BIN/mihomo"; sha256sum "$BIN/mihomo" | cut -d' ' -f1; }
# 一个"上游新版"的桩: 只用于"已装着、被不被认"那几格(不经取件, 所以不需要是 ELF)
mknext(){ printf '#!/bin/sh\n# NEXT-%s\ncase "$1" in -v) echo "Mihomo Meta %s linux amd64";; esac\nexit 0\n' "$1" "$1" \
            > "$BIN/mihomo"; chmod 755 "$BIN/mihomo"; sha256sum "$BIN/mihomo" | cut -d' ' -f1; }
release(){ # $1=tag $2=归档摘要 [$3=prerelease] [$4=发布时刻]
  printf '{"tag_name":"%s","prerelease":%s,"draft":false,"published_at":"%s","assets":[{"name":"mihomo-linux-amd64-%s.gz","digest":"sha256:%s"}]}' \
    "$1" "${3:-false}" "${4:-2026-10-01T00:00:00Z}" "$1" "$2" > "$WORK/release.json"; }
health_seq(){ printf '%s\n' "$@" > "$WORK/health.seq"; }
HOK='{"ctrl":"ok","dns":"ok","out:DIRECT":"ok","out:jp":"ok"}'
HBAD='{"ctrl":"ok","dns":"ok","out:DIRECT":"ok","out:jp":"fail"}'
state(){ # $1=mode $2=auto [$3=current json]
  printf '{"schema":1,"mode":"%s","auto":%s,"current":%s,"previous":null,"last":null}\n' "$1" "$2" "${3:-null}" > "$ETC/kernel.json"; }
cur_json(){ printf '{"version":"%s","sha256":"%s","source":"upstream","archive_digest":"sha256:%s","at":"2026-11-01T00:00:00Z"}' "$1" "$2" "${3:-$GZ_SHA}"; }
field(){ python3 -c 'import json,sys; d=json.load(open(sys.argv[1]));
for k in sys.argv[2].split("."): d = (d or {}).get(k) if isinstance(d, dict) else None
print("" if d is None else d)' "$ETC/kernel.json" "$1" 2>/dev/null; }
fresh(){ rm -f "$WORK"/*.n "$WORK/curl.log" "$WORK/api.log" "$WORK/notify.log" "$WORK/event.log" "$ETC/kernel.json"; }
# has_ev 词…: event.log 里有一行同时含这些**整词**(前后是空格或行首尾), 不是子串 —— to=v1.19.3 不算 to=v1.19.34
has_ev(){ local l t hit; [[ -f "$WORK/event.log" ]] || return 1
  while IFS= read -r l; do hit=1; for t in "$@"; do [[ " $l " == *" $t "* ]] || { hit=0; break; }; done
    (( hit )) && return 0; done < "$WORK/event.log"; return 1; }
n_ev(){ grep -c -F -- "$1" "$WORK/event.log" 2>/dev/null || true; }
run(){ env REPO_DIR="$WORK/repo" PDG_CORE_BINDIR="$BIN" PDG_MIHOMO_CFG="$LIVE" ${PRE:-} bash -c "source '$WORK/h.sh'; [[ \$HARNESS_OK == 1 ]] || exit 99; $*" \
         > "$WORK/out" 2>&1; echo $?; }
n_of(){ cat "$WORK/$1.n" 2>/dev/null || echo 0; }
binsha(){ sha256sum "$BIN/mihomo" | cut -d' ' -f1; }

echo
echo "══ 1. 跟发布时 upgrade 拒绝, 一样东西都不碰 ══"
fresh; OLD="$(mkold)"; release "$PIN" "$GZ_SHA"; health_seq "$HOK"
rc="$(run _kernel_upgrade)"
[[ "$rc" == 1 ]] && grep -q 跟发布 "$WORK/out" && ok "没有记录(跟发布)→ 拒绝并说明" || bad "跟发布下 upgrade 应当拒绝(rc=$rc)"
[[ "$(binsha)" == "$OLD" && "$(n_of api)" == 0 && ! -e "$WORK/curl.log" && ! -e "$ETC/kernel.json" ]] \
  && ok "内核未动、没查上游、没取件、没建记录" || bad "跟发布下 upgrade 有了副作用"
has_ev '[pdg-event|user.info]' event=kernel.switch result=skip via=cli && ok "事件: kernel.switch result=skip(标识 pdg-event)" \
  || bad "跟发布下的拒绝没有事件: $(cat "$WORK/event.log" 2>/dev/null)"

echo
echo "══ 2. 跟上游: 取件 → 核对 → 换核 → 体检一致 → 记录 ══"
fresh; OLD="$(mkold)"; state upstream false; release "$PIN" "$GZ_SHA"; health_seq "$HOK" "$HOK"
rc="$(run _kernel_upgrade --notify)"
[[ "$rc" == 0 ]] && ok "upgrade rc=0" || { bad "upgrade 应当成功(rc=$rc)"; sed -n '1,40p' "$WORK/out"; }
[[ "$(binsha)" == "$PIN_BIN" ]] && ok "落盘内核就是下载物解出来的那一份" || bad "内核没换上"
[[ "$(field current.version)" == "$PIN" && "$(field current.source)" == upstream \
   && "$(field current.sha256)" == "$PIN_BIN" && "$(field current.archive_digest)" == "sha256:$GZ_SHA" ]] \
  && ok "记录: 版本 / 来源 upstream / 二进制摘要 / 上游 digest 都对" || bad "记录不对: $(cat "$ETC/kernel.json")"
[[ "$(field last.result)" == ok ]] && ok "最近一次尝试记为 ok" || bad "last 没记成 ok"
[[ "$(n_of health)" -ge 2 ]] && ok "体检前后都采了($(n_of health) 次)" || bad "体检没采够"
grep -q "https://github.com/MetaCubeX/mihomo/releases/download/$PIN/mihomo-linux-amd64-$PIN.gz" "$WORK/curl.log" \
  && ok "取件 URL 由 tag 拼出, 指向官方 Release" || bad "取件 URL 不对: $(cat "$WORK/curl.log" 2>/dev/null)"
grep -q '✅' "$WORK/notify.log" 2>/dev/null && ok "--notify 发了成功通知" || bad "没发成功通知"
ls "$BIN"/.mihomo.pdg-prev.* >/dev/null 2>&1 && bad "旧核备份没清掉" || ok "成功后旧核备份已清"
grep -q "新内核已通过手机代理连接测试" "$WORK/out" && ok "换上之前试过手机代理那种连接, 过了才换" || bad "没跑手机代理那种连接的检查"
[[ "$(n_ev event=kernel.switch)" == 1 ]] && has_ev event=kernel.switch result=ok via=cli "to=$PIN" \
  && ok "事件: 恰好一行 kernel.switch result=ok to=$PIN" || bad "换核成功的事件不对: $(cat "$WORK/event.log" 2>/dev/null)"

echo
echo "══ 3. 已是目标版本 → 什么都不做 ══"
rm -f "$WORK"/*.n "$WORK/curl.log"
rc="$(run _kernel_upgrade)"
[[ "$rc" == 0 && "$(n_of health)" == 0 && ! -e "$WORK/curl.log" ]] && grep -q 已是 "$WORK/out" \
  && ok "上游最新 = 已装且被认 → 不取件、不体检" || bad "已是最新时不该再换(rc=$rc)"
has_ev event=kernel.switch result=noop "to=$PIN" && ok "事件: result=noop" || bad "已是最新没有 noop 事件"

echo
echo "══ 4. 下载物与上游 digest 不符 → 拒绝, 内核与记录都不动 ══"
fresh; OLD="$(mkold)"; state upstream false; release "$PIN" "$(printf 'f%.0s' {1..64})"; health_seq "$HOK"
rc="$(run _kernel_upgrade --notify)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && -z "$(field current.version)" && "$(n_of health)" == 0 ]] \
  && ok "digest 不符 → rc=1、旧核原样、没有记录、没走到体检" || bad "digest 不符时有副作用(rc=$rc)"
[[ "$(field last.result)" == fail ]] && grep -q '❌' "$WORK/notify.log" 2>/dev/null \
  && ok "失败记进 last 并通知" || bad "失败没留痕"
has_ev event=kernel.switch result=fail "to=$PIN" why=下载的文件与官方摘要不一致 \
  && ok "事件: result=fail, why 是整理成一个词的原因" || bad "digest 不符的事件不对: $(cat "$WORK/event.log" 2>/dev/null)"

echo
echo "══ 4b. 下载失败(与版本无关)记 error, 自动第二天照样再试 ══"
fresh; OLD="$(mkold)"; state upstream true; release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"; health_seq "$HOK" "$HOK"
mv "$SRV/mihomo-linux-amd64-$PIN.gz" "$SRV/hidden.gz"
rc="$(run _kernel_upgrade "$PIN" --notify)"
mv "$SRV/hidden.gz" "$SRV/mihomo-linux-amd64-$PIN.gz"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && "$(field last.result)" == error ]] \
  && ok "下载失败 → rc=1、旧核原样、记为 error(不是 fail)" || bad "下载失败的记法不对(rc=$rc, last=$(field last.result))"
has_ev event=kernel.switch result=error && ok "事件: result=error" || bad "下载失败没有 error 事件"
rm -f "$WORK/curl.log" "$WORK/event.log"
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" ]] && grep -q "$PIN" "$WORK/curl.log" 2>/dev/null \
  && ok "上次只是下载失败 → 下一次自动照常重试并换上" || bad "一次下载失败把自动卡住了(rc=$rc)"
has_ev event=kernel.tick result=due via=auto "target=$PIN" && has_ev event=kernel.switch result=ok via=auto "to=$PIN" \
  && ok "事件: tick result=due, 随后 switch result=ok via=auto" || bad "自动换核的事件不对: $(cat "$WORK/event.log" 2>/dev/null)"

echo
echo "══ 4c. 换核前体检一项 ok 都没有 → 不换(没有可对照的前像) ══"
fresh; OLD="$(mkold)"; state upstream false; release "$PIN" "$GZ_SHA"
health_seq '{"ctrl":"na","dns":"fail"}'
rc="$(run _kernel_upgrade)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && -z "$(field current.version)" ]] && grep -q 无法比较 "$WORK/out" \
  && ok "前像全不 ok → 不换、说明无从对照" || bad "没有前像也换了(rc=$rc)"
[[ "$(field last.result)" == fail ]] && ok "记为 fail(这一版换上去也验不出好坏, 自动不重复试)" || bad "无前像不该记成 $(field last.result)"

echo
echo "══ 5. 换核后体检持续变差 → 换回旧核 ══"
fresh; OLD="$(mkold)"; state upstream false; release "$PIN" "$GZ_SHA"; health_seq "$HOK" "$HBAD"
rc="$(run _kernel_upgrade --notify)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" ]] && ok "体检变差 → rc=1, 旧核逐字节换回" || bad "体检变差却没换回(rc=$rc, sha=$(binsha))"
[[ -z "$(field current.version)" ]] && ok "记录没写(没换成就不记)" || bad "没换成却写了记录"
grep -q 'out:jp' "$WORK/out" && ok "原因里点名了变差的那一项(out:jp)" || bad "原因没点名退步项"
[[ "$(n_of health)" -ge 5 ]] && ok "后像有界重试过($(( $(n_of health) - 1 )) 次)再判" || bad "后像没重试就判了"
ls "$BIN"/.mihomo.pdg-prev.* >/dev/null 2>&1 && bad "还原后残留备份" || ok "还原后不留备份文件"
has_ev event=kernel.switch result=fail && grep -q 'why=更换后自检结果变差' "$WORK/event.log" \
  && ok "事件: 体检变差 → result=fail" || bad "体检变差的事件不对: $(cat "$WORK/event.log" 2>/dev/null)"

echo
echo "══ 5b. 新内核过不了手机代理那种连接、现在这份过得了 → 不换, 记 fail, 自动不再试 ══"
# 现在这份 = 真内核外面套一层, 自己把 force-domain 补上; 现网配置用没有修复的那份 → 新的不过、旧的过
fresh; LIVE="$WORK/nofix.json"; state upstream true; health_seq "$HOK" "$HOK"
release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
cat > "$BIN/mihomo" <<PY
#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a[:1] == ["-v"]:
    print("Mihomo Meta $OLDV linux amd64"); sys.exit(0)
i = a.index("-f") + 1
c = json.load(open(a[i]))
c["sniffer"]["force-domain"] = ["rule-set:z"]
c["rule-providers"] = {"z": {"type": "inline", "behavior": "classical", "payload": ["DOMAIN-REGEX,^\$"]}}
a[i] += ".m"
with open(a[i], "w") as f:
    json.dump(c, f)
os.execv("$REAL", ["mihomo"] + a)
PY
chmod 755 "$BIN/mihomo"; OLD="$(binsha)"; rm -f "$WORK/cfgchk.log"
rc="$(run _kernel_upgrade "$PIN" --notify)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && -z "$(field current.version)" ]] && ok "不换: rc=1, 现有内核逐字节不变, 没有记录" \
  || { bad "过不了却换了, 或 rc 不对(rc=$rc)"; sed -n '1,20p' "$WORK/out"; }
[[ "$(n_of health)" == 0 && ! -e "$WORK/cfgchk.log" ]] && ok "停在碰现网之前(体检、配置校验、重启都没走到)" || bad "过不了却继续往下走了"
[[ "$(field last.result)" == fail ]] && ok "记为 fail(这一版的问题)" || bad "last 记成了 $(field last.result)"
grep -q '❌.*条空闲连接后，手机代理连接中断' "$WORK/notify.log" 2>/dev/null && ok "通知里说清了原因" || bad "通知不对: $(cat "$WORK/notify.log" 2>/dev/null)"
has_ev event=kernel.switch result=fail "to=$PIN" && ok "事件: result=fail" || bad "事件不对: $(cat "$WORK/event.log" 2>/dev/null)"
rm -f "$WORK/curl.log"
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && ! -e "$WORK/curl.log" ]] && has_ev event=kernel.tick result=held && ok "第二天的自动检查 → held, 不再取件" || bad "过不了的版本又被自动试了"

echo
echo "══ 5c. 这项检查没做成 / 分不清是谁的问题 → 不换, 记 error, 不当成通过 ══"
fresh; OLD="$(mkold)"; state upstream true; health_seq "$HOK" "$HOK"
release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
rc="$(run _kernel_upgrade "$PIN" --notify)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && "$(field last.result)" == error && "$(n_of health)" == 0 ]] && grep -q 无法判断是否为新版本的问题 "$WORK/out" \
  && ok "新旧都过不了 → 不换, 记为 error" || bad "新旧都过不了时处理不对(rc=$rc, last=$(field last.result))"
grep -q '❌.*未能测试手机代理连接' "$WORK/notify.log" 2>/dev/null && ok "通知说的是检查没做成" || bad "通知不对: $(cat "$WORK/notify.log" 2>/dev/null)"
has_ev event=kernel.switch result=error && ok "事件: result=error" || bad "没有 error 事件"
LIVE="$WORK/good.json"
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" ]] && ok "现网配置好了之后, 下一次自动照常换上(没被一次 error 卡住)" || bad "被一次 error 卡住了(rc=$rc)"
fresh; OLD="$(mkold)"; state upstream false; release "$PIN" "$GZ_SHA"; health_seq "$HOK" "$HOK"
printf '#!/bin/sh\necho 0 > /proc/sys/user/max_net_namespaces || exit 98\nexec "$@"\n' > "$WORK/nonet"; chmod 755 "$WORK/nonet"
rc="$(PRE="unshare -U -r $WORK/nonet"; run _kernel_upgrade)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && "$(field last.result)" == error ]] && grep -q '未能测试手机代理连接: 无法创建测试环境' "$WORK/out" \
  && ok "建不出隔离环境 → 不换, 记为 error" || { bad "建不出隔离环境时处理不对(rc=$rc, last=$(field last.result))"; sed -n '1,20p' "$WORK/out"; }
fresh; OLD="$(mkold)"; state upstream false; release "$PIN" "$GZ_SHA"; health_seq "$HOK" "$HOK"
rc="$(LIVE="$WORK/nope.json"; run _kernel_upgrade)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && "$(field last.result)" == error ]] && ok "现网配置读不出 → 不换, 记为 error" || bad "现网配置读不出却继续了(rc=$rc)"

echo
echo "══ 6. 换核后头一次体检没就绪、重试后一致 → 不误判 ══"
fresh; OLD="$(mkold)"; state upstream false; release "$PIN" "$GZ_SHA"; health_seq "$HOK" "$HBAD" "$HOK"
rc="$(run _kernel_upgrade)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" ]] && ok "重试内恢复 → 保留新核" || bad "一次没就绪就把新核换回了(rc=$rc)"

echo
echo "══ 7. 护栏: 低于钉值 / 预发布 ══"
fresh; OLD="$(mkold)"; state upstream false; health_seq "$HOK"
release v1.19.20 "$GZ_SHA"
rc="$(run _kernel_upgrade)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && ! -e "$WORK/curl.log" ]] && grep -q 低于指定版本 "$WORK/out" \
  && ok "上游低于钉值 → 不换、不取件" || bad "低于钉值时不该换(rc=$rc)"
[[ "$(field last.result)" == skip ]] && ok "记为 skip" || bad "last 不是 skip"
has_ev event=kernel.switch result=skip to=v1.19.20 && ok "事件: 护栏拒绝 → result=skip" || bad "护栏拒绝没有 skip 事件"
release "$PIN" "$GZ_SHA" true
rc="$(run _kernel_upgrade)"
[[ "$rc" == 1 && "$(binsha)" == "$OLD" && ! -e "$WORK/curl.log" ]] && ok "预发布 → 不换、不取件" || bad "预发布不该换(rc=$rc)"

echo
echo "══ 8. pdg update 的保留判据 ══"
fresh; NX="v${PIN#v}"; NX="${NX%.*}.$(( ${PIN##*.} + 1 ))"
NSHA="$(mknext "$NX")"; state upstream false "$(cur_json "$NX" "$NSHA")"
rc="$(run _update_core_binary)"
[[ "$rc" == 0 && "$(binsha)" == "$NSHA" && ! -e "$WORK/curl.log" ]] && grep -q "保留 $NX" "$WORK/out" \
  && ok "跟上游且被认的 $NX → 保留, 不降级、不取件" || bad "pdg update 把被认的上游内核换掉了(rc=$rc)"
state pinned false "$(cur_json "$NX" "$NSHA")"
rc="$(run _update_core_binary)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" ]] && ok "改回跟发布 → pdg update 换回钉值" || bad "跟发布下没换回钉值(rc=$rc)"
[[ "$(field current.source)" == pin && "$(field current.version)" == "$PIN" && "$(field previous.version)" == "$NX" ]] \
  && ok "有记录的机器: 换回钉值后记录跟着改成 pin, 上一份挪进 previous" || bad "换回钉值后记录没跟上: $(cat "$ETC/kernel.json")"
fresh; mknext "$NX" >/dev/null
state upstream false "$(cur_json "$NX" "$(printf '0%.0s' {1..64})")"
rc="$(run _update_core_binary)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" ]] && ok "记录摘要与文件不符 → 不认, 换回钉值" || bad "摘要不符却被保留(rc=$rc)"
fresh; mkold >/dev/null
rc="$(run _update_core_binary)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" && ! -e "$ETC/kernel.json" ]] \
  && ok "没有记录的机器: 行为与以前一样(换成钉值), 也不新建记录" || bad "没有记录的机器上行为变了(rc=$rc)"

fresh; mkold >/dev/null; LIVE="$WORK/nofix.json"
rc="$(run _update_core_binary)"; LIVE="$WORK/good.json"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" ]] && ! grep -q 手机代理 "$WORK/out" \
  && ok "换成钉值这条路不跑手机代理那项检查(钉值在 CI 里验过, 退路上不多设一道坎)" || bad "换钉值的路上多了一道检查(rc=$rc)"

echo
echo "══ 9. revert: 改回跟发布(自动一并关)并换回发布钉值 ══"
fresh; NSHA="$(mknext "$NX")"; state upstream true "$(cur_json "$NX" "$NSHA")"; health_seq "$HOK"
rc="$(run _kernel_revert --notify)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" ]] && ok "revert → 内核等于钉值" || bad "revert 没换回(rc=$rc)"
[[ "$(field mode)" == pinned && "$(field auto)" == False ]] \
  && ok "模式改成 pinned、自动关掉(不会第二天被自动换回上游)" || bad "revert 后模式不对: $(field mode)/$(field auto)"
[[ "$(field current.source)" == pin && "$(field previous.version)" == "$NX" ]] \
  && ok "记录改成 pin, 上游那份挪进 previous" || bad "revert 后记录不对"
grep -q '✅' "$WORK/notify.log" 2>/dev/null && ok "--notify 发了结果" || bad "revert 没发结果"
has_ev event=kernel.revert result=ok "to=$PIN" && ok "事件: kernel.revert result=ok" || bad "revert 没有 ok 事件"
release "$NX" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"; rm -f "$WORK/curl.log" "$WORK/api.n"
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" && "$(n_of api)" == 0 ]] && ok "revert 之后的定时检查不动内核" || bad "revert 之后被自动换回上游了"
rc="$(run _kernel_revert)"
[[ "$rc" == 0 && ! -e "$WORK/curl.log" ]] && grep -q 已是 "$WORK/out" && ok "已是钉值时 revert 什么都不做" || bad "已是钉值时不该取件"
fresh; mkold >/dev/null
rc="$(run _kernel_revert)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" && ! -e "$ETC/kernel.json" ]] \
  && ok "没用过跟随的机器: revert 换回钉值, 不多出一份记录" || bad "没有记录的机器上 revert 建了记录或没换回(rc=$rc)"

echo
echo "══ 10. tick: 只有跟上游 + 自动才动; 等待期; 失败过不重试 ══"
fresh; OLD="$(mkold)"; health_seq "$HOK"
release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(n_of api)" == 0 && "$(binsha)" == "$OLD" ]] && ok "没有记录 → tick 安静返回, 不查上游" || bad "跟发布的机器上 tick 有动作"
has_ev event=kernel.tick result=off via=auto && ok "事件: 没开跟随也记一行 tick result=off(证明定时走到了 tick)" \
  || bad "tick off 没有事件: $(cat "$WORK/event.log" 2>/dev/null)"
state upstream false
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(n_of api)" == 0 ]] && ok "跟上游但自动关 → 不查上游" || bad "自动关时 tick 查了上游"
state upstream true
release "$PIN" "$GZ_SHA" false "$(date -u -d '-1 days' +%FT%TZ)"
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(binsha)" == "$OLD" && ! -e "$WORK/curl.log" ]] && grep -q 等待期 "$WORK/out" \
  && ok "上游发布不满 3 天 → 不换" || bad "等待期内换了(rc=$rc)"
has_ev event=kernel.tick result=wait "target=$PIN" && ok "事件: tick result=wait" || bad "等待期没有 wait 事件"
release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
python3 - "$ETC/kernel.json" "$PIN" <<'P'
import json, sys
d = json.load(open(sys.argv[1])); d["last"] = {"at": "x", "result": "fail", "version": sys.argv[2], "why": "t"}
json.dump(d, open(sys.argv[1], "w"))
P
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(binsha)" == "$OLD" && ! -e "$WORK/curl.log" ]] && grep -q 失败过 "$WORK/out" \
  && ok "同一版自动换失败过 → 不再自动重试" || bad "失败过的版本被自动重试了"
has_ev event=kernel.tick result=held "target=$PIN" && ok "事件: tick result=held" || bad "失败过不重试没有 held 事件"
state upstream true
rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(binsha)" == "$PIN_BIN" ]] && grep -q '✅' "$WORK/notify.log" 2>/dev/null \
  && ok "满 3 天、没失败过 → 自动换上并通知" || bad "该自动换的时候没换(rc=$rc)"

echo
echo "══ 10b. 一直做不成的机器: 同一版同一种原因只通知一次(每次 run 当作一天) ══"
told(){ grep -c . "$WORK/notify.log" 2>/dev/null || true; }
nonet_tick()( PRE="unshare -U -r $WORK/nonet"; run _kernel_tick )     # 子壳: PRE 不许漏到后面的格子
LIVE="$WORK/good.json"
fresh; rm -f "$WORK/notify.fail"; OLD="$(mkold)"; state upstream true; health_seq "$HOK"
release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
rc="$(nonet_tick)"
[[ "$rc" == 1 && "$(told)" == 1 && "$(binsha)" == "$OLD" ]] && grep -q '无法创建测试环境.*每天会重试一次，相同原因不再通知' "$WORK/notify.log" \
  && ok "第 1 天: 通知, 并说清以后不再重复" || bad "第 1 天不对(rc=$rc, $(told) 条): $(cat "$WORK/notify.log" 2>/dev/null)"
nonet_tick >/dev/null; rc="$(nonet_tick)"
[[ "$rc" == 1 && "$(told)" == 1 && "$(field last.result)" == error ]] && grep -q '已经通知过' "$WORK/out" \
  && ok "第 2、3 天: 照样再试、照样记下, 不再发" || bad "又发了(共 $(told) 条, rc=$rc)"
[[ "$(n_ev 'event=kernel.switch')" == 3 ]] && ok "事件每天都有(不发通知 ≠ 没有记录)" || bad "事件只有 $(n_ev 'event=kernel.switch') 行"
mv "$SRV/mihomo-linux-amd64-$PIN.gz" "$WORK/asset.gz"
run _kernel_tick >/dev/null
[[ "$(told)" == 2 ]] && grep -q 下载失败 "$WORK/notify.log" && ok "换了一种原因(下载失败)→ 再通知一次" || bad "换了原因却没通知(共 $(told) 条)"
mv "$WORK/asset.gz" "$SRV/mihomo-linux-amd64-$PIN.gz"
nonet_tick >/dev/null
[[ "$(told)" == 2 ]] && ok "两种原因来回出现也不重复发" || bad "来回出现时又发了(共 $(told) 条)"
rc="$(PRE="unshare -U -r $WORK/nonet"; run _kernel_upgrade --notify)"
[[ "$rc" == 1 && "$(told)" == 3 ]] && ok "手动点的每次都给结果" || bad "手动的没有结果通知(共 $(told) 条)"
nonet_tick >/dev/null
[[ "$(told)" == 3 ]] && ok "手动试过之后, 自动那边仍记得通知过" || bad "手动试一次就把通知过的记录清了(共 $(told) 条)"
release v1.19.99 "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
run _kernel_tick >/dev/null
[[ "$(told)" == 4 ]] && ok "上游又出了新版 → 重新通知" || bad "新版没有通知(共 $(told) 条)"
fresh; OLD="$(mkold)"; state upstream true; release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
: > "$WORK/notify.fail"; nonet_tick >/dev/null; rm -f "$WORK/notify.fail"; nonet_tick >/dev/null; nonet_tick >/dev/null
[[ "$(told)" == 1 ]] && ok "第一次没发出去 → 第二天补发, 之后才不再发" || bad "没发出去也算通知过了(共 $(told) 条)"
fresh; OLD="$(mkold)"; state upstream true; health_seq "$HOK"; release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
norec='eval "$(declare -f _kf | sed "1s/_kf/_kf0/")"; _kf(){ [[ "$1" == record ]] && return 1; _kf0 "$@"; }; _kernel_tick'
run "$norec" >/dev/null; run "$norec" >/dev/null
[[ "$(told)" == 2 && "$(binsha)" == "$OLD" ]] && ok "现网内核动过又换回的(记录写不成)→ 每次都通知" || bad "动过现网内核却没每次通知(共 $(told) 条)"
fresh; OLD="$(mkold)"; state upstream true; health_seq "$HOK" "$HOK"; release "$PIN" "$GZ_SHA" false "$(date -u -d '-5 days' +%FT%TZ)"
nonet_tick >/dev/null; rc="$(run _kernel_tick)"
[[ "$rc" == 0 && "$(told)" == 2 && "$(binsha)" == "$PIN_BIN" ]] && grep -q '✅' "$WORK/notify.log" && ok "后来做成了 → 照样通知换上了" || bad "做成了却没通知(rc=$rc, $(told) 条)"

echo
echo "══ 11. cmd_kernel: 模式 / 自动 / 用法 ══"
fresh
rc="$(run cmd_kernel auto on)"
[[ "$rc" != 0 ]] && ok "跟发布下开自动 → 拒绝" || bad "跟发布下开自动应当拒绝"
has_ev event=kernel.auto result=fail to=on && ok "事件: kernel.auto result=fail" || bad "开自动被拒没有事件"
rc="$(run cmd_kernel mode upstream)"
[[ "$rc" == 0 && "$(field mode)" == upstream ]] && ok "mode upstream 写进记录" || bad "mode upstream 失败(rc=$rc)"
has_ev event=kernel.mode result=ok to=upstream && ok "事件: kernel.mode result=ok to=upstream" || bad "改模式没有事件"
rc="$(run cmd_kernel auto on)"
[[ "$rc" == 0 && "$(field auto)" == True ]] && ok "auto on" || bad "auto on 失败(rc=$rc, auto=$(field auto))"
rc="$(run cmd_kernel mode pinned)"
[[ "$rc" == 0 && "$(field mode)" == pinned && "$(field auto)" == False ]] && ok "mode pinned 一并关自动" || bad "mode pinned 不对"
rc="$(run cmd_kernel mode latest)"
[[ "$rc" != 0 && "$(field mode)" == pinned ]] && ok "不认识的模式 → 拒绝, 记录不变" || bad "不认识的模式被接受了"
fresh; mkold >/dev/null; state upstream false; release "$PIN" "$GZ_SHA"; health_seq "$HOK"
rc="$(run '_lock(){ echo "⛔ 已有 pdg 操作在运行"; exit 1; }; cmd_kernel upgrade --notify')"
[[ "$rc" == 1 ]] && grep -q 内核更换未完成 "$WORK/notify.log" 2>/dev/null \
  && ok "后台任务拿不到锁 → 仍补发一条通知(不让 bot 那边干等)" || bad "拿不到锁时没有通知(rc=$rc)"
rm -f "$WORK/notify.log"
rc="$(run '_lock(){ exit 1; }; cmd_kernel upgrade')"
[[ ! -e "$WORK/notify.log" ]] && ok "不带 --notify 时不发通知(终端里本来就看得到)" || bad "没要通知却发了"
state upstream false "$(cur_json "$PIN" "$PIN_BIN")"; cp "$REAL" "$BIN/mihomo"
rc="$(run cmd_kernel upgrade --notify)"
[[ "$rc" == 0 && "$(grep -c . "$WORK/notify.log" 2>/dev/null)" == 1 ]] && grep -q 已是 "$WORK/notify.log" \
  && ok "已是最新 → 恰好一条「没有换」的通知(不重复补发)" || bad "已是最新时通知不对: $(cat "$WORK/notify.log" 2>/dev/null)"
has_ev event=kernel.switch result=noop via=notify && ok "事件: cmd_kernel … --notify → via=notify" || bad "后台任务的 via 不对: $(cat "$WORK/event.log" 2>/dev/null)"
rc="$(run cmd_kernel frobnicate)"
[[ "$rc" == 2 ]] && grep -q '用法: pdg kernel' "$WORK/out" && ok "未知子命令 → 用法, rc=2" || bad "未知子命令处理不对(rc=$rc)"
rc="$(run cmd_kernel status)"
[[ "$rc" == 0 ]] && grep -q '内核跟随: 跟上游' "$WORK/out" && grep -q "已装: $PIN(指定版本)" "$WORK/out" \
  && ok "status 可读, 模式与已装来源对得上" || bad "status 不对(rc=$rc): $(head -3 "$WORK/out")"

echo
echo "══ 12. _pdg_event 本身: 一个值一个词、空值写 -、字符截断、写不进去也返回 0 ══"
fresh
long="$(printf '换%.0s' {1..230})"
rc="$(run "_pdg_event kernel.test a='x y' b=\$'p\\tq\\nr' c= Bad=1 d=\$'\\e[1;32mok\\e[0m' e='$long'")"
line="$(cat "$WORK/event.log" 2>/dev/null)"
[[ "$rc" == 0 && "$(grep -c . "$WORK/event.log" 2>/dev/null)" == 1 ]] && ok "一次调用恰好一行" || bad "行数不对(rc=$rc): $line"
[[ "$line" == "[pdg-event|user.info] event=kernel.test a=x_y b=p_q_r c=- d=[1;32mok[0m e="* ]] \
  && ok "空白 → _、空值 → -、非法键(Bad)丢掉、ESC 删掉" || bad "整理不对: $line"
e="${line##* e=}"
[[ "$(LC_ALL=C.UTF-8 bash -c 'v="$1"; echo ${#v}' _ "$e")" == 201 && "$e" == *… ]] \
  && ok "超长值按字符截到 200 个再加 …" || bad "截断不对(长度 $(LC_ALL=C.UTF-8 bash -c 'v="$1"; echo ${#v}' _ "$e"))"
python3 -c 'import sys; open(sys.argv[1], "rb").read().decode("utf-8")' "$WORK/event.log" 2>/dev/null \
  && ok "截断后整行仍是合法 UTF-8(没截到半个汉字)" || bad "截断产生了非法 UTF-8"
rc="$(run "LC_ALL=C _pdg_event kernel.test e='$long'")"
python3 -c 'import sys; open(sys.argv[1], "rb").read().decode("utf-8")' "$WORK/event.log" 2>/dev/null \
  && ok "调用方在 C 区域下也按字符截" || bad "C 区域下截出了非法 UTF-8"
rm -f "$WORK/event.log"
rc="$(run "_pdg_event 'Bad Name' a=1")"
has_ev event=unknown a=1 && ok "事件名不合词形 → event=unknown(不把任意文本当名字)" || bad "非法事件名: $(cat "$WORK/event.log" 2>/dev/null)"
rc="$(run 'unset -f logger; PATH=/nonexistent; _pdg_event kernel.test a=1; echo "after rc=$?"')"
[[ "$rc" == 0 && "$(cat "$WORK/out")" == "after rc=0" ]] && ok "没有 logger → 静默返回 0, 不打任何东西" || bad "没有 logger 时: rc=$rc out=$(cat "$WORK/out")"

echo
finish
