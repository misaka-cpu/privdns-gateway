#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# 平台切换: **退役件已经撤除之后**才失败, 善后到底把东西还回来了没有。
#
# 为什么单独一支: cmd_platform 现在会存快照与服务前像, 但"存下来"不等于"失败时会用"。
# 原来的 _plat_rollback 只认四个 iOS 文件, 名单里**没有** pdg-mitm.service、mitm_server.py、
# mitm_wloc.py —— 而那三样正是 _plat_purge_retired / migrate_android_cleanup 删掉的。
# 于是"有快照、有前像、门放行"三件事凑在一起, 也不等于这个调用方具备可靠恢复能力。
#
# 跑的是**真实** cmd_platform → 真实清理 → 真实失败善后 → 真实 cmd_rollback, 不是单独调清理。
# 隔离: unshare 私有挂载, /etc /opt /usr/local/bin 绑到一次性目录; 宿主一动不动。
# 建不出隔离就报"未执行"并非 0 退出, 不靠权限失败兜底。
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

# ── 隔离入口 ────────────────────────────────────────────────────────────────
# 三段式: 未进隔离(变量空) → 进了 unshare(=1) → 进了 bwrap(=2)。
# 最外层判据必须是"变量为空", 不能写成 `!= 1` —— bwrap 那条回退路径会把变量设成 2,
# 用 `!= 1` 判就会**再进一次初始化分支**, 变成递归入口。
# 自有根一建出来就先挂上清理; 交接给 exec 出去的进程时再撤掉(那边有自己的清理)。
if [[ -z "${PDG_PLAT_NS:-}" ]]; then
  HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  FAKE="$(mktemp -d)" || { echo "[未执行] 建不出自有根"; exit 1; }
  trap 'rm -rf "$FAKE"' EXIT          # 这一段里任何退出路径都归它清
  mkdir -p "$FAKE/etc/privdns-gateway" "$FAKE/etc/systemd/system" "$FAKE/etc/mosdns/rules" \
           "$FAKE/etc/mihomo" "$FAKE/opt/pdg-bot" "$FAKE/usr/local/bin" "$FAKE/run" \
    || { echo "[未执行] 自有根建不全"; exit 1; }
  # /etc 整个被换掉会让走 /etc/alternatives 的命令(awk)消失, 先把必需的几样放进去。
  cp -a /etc/alternatives "$FAKE/etc/" 2>/dev/null
  for _f in passwd group nsswitch.conf localtime hosts resolv.conf; do cp -a "/etc/$_f" "$FAKE/etc/" 2>/dev/null; done
  export FAKE
  if unshare --map-root-user --mount --propagation private true 2>/dev/null; then
    export PDG_PLAT_NS=1; trap - EXIT      # 所有权交给下面 exec 出去的那个进程
    exec unshare --map-root-user --mount --propagation private bash "$HERE/$(basename "${BASH_SOURCE[0]}")" "$@"
  elif bwrap --version >/dev/null 2>&1; then   # 看它**能不能用**, 不只是 PATH 里有
    export PDG_PLAT_NS=2; trap - EXIT
    exec bwrap --dev-bind / / --bind "$FAKE/etc" /etc --bind "$FAKE/opt" /opt \
               --bind "$FAKE/usr/local/bin" /usr/local/bin --bind "$FAKE/run" /run \
               -- bash "$HERE/$(basename "${BASH_SOURCE[0]}")" "$@"
  fi
  echo "[未执行] 建不出挂载隔离(没有可用的 unshare/bwrap)。"
  echo "         这一支会让真实 cmd_platform 会往 /etc /opt /usr/local/bin 落盘, 没有自有根就不能跑 ——"
  echo "         不靠权限失败兜底, 也不冒充通过。"
  exit 1
fi
# 进到这里说明已经在隔离里。先把清理挂上, 再做挂载 —— 挂载失败也有人负责清。
trap 'rm -rf "${WORK:-}" "$FAKE"' EXIT
if [[ "${PDG_PLAT_NS}" == 1 ]]; then
  mount --bind "$FAKE/etc" /etc || { echo "[未执行] 绑定 /etc 失败"; exit 1; }
  mount --bind "$FAKE/opt" /opt || { echo "[未执行] 绑定 /opt 失败"; exit 1; }
  mount --bind "$FAKE/usr/local/bin" /usr/local/bin || { echo "[未执行] 绑定 /usr/local/bin 失败"; exit 1; }
  mount --bind "$FAKE/run" /run || { echo "[未执行] 绑定 /run 失败"; exit 1; }
fi
# 隔离自检: **只读**核实归属 —— 比 /etc 与自有根里那一份的 dev:inode 是不是同一个。
# 不往宿主路径写探针: 真要没隔离住, 那一笔就落到宿主上了, 判据本身成了事故。
for _m in etc opt usr/local/bin run; do
  if [[ "$(stat -c '%d:%i' "/$_m" 2>/dev/null)" != "$(stat -c '%d:%i' "$FAKE/$_m" 2>/dev/null)" ]]; then
    echo "[未执行] 隔离自检失败: /$_m 不是自有根里的那一份(只读核实, 未做任何写入)"
    exit 1
  fi
done
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
PDG="${PDG_UNDER_TEST:-$(bash "$ROOT/tests/pdg-source-lib.sh" path "$ROOT")}"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK" "$FAKE"' EXIT
pass=0; nfail=0
ok(){ echo "[OK]   $1"; pass=$((pass+1)); }
bad(){ echo "[FAIL] $1"; nfail=$((nfail+1)); }
[[ -f "$PDG" ]] || { bad "找不到 $PDG"; echo "通过 0, 失败 1"; exit 1; }

_fn1(){ grep -m1 -E "^$2\(\)\{.*\}[[:space:]]*\$" "$1"; }
_fnN(){ sed -n "/^$2(){/,/^}/p" "$1"; }
_arr(){ sed -n "/^$2=(/,/^)/p" "$1"; }

U_ALL="pdg-mitm pdg-bot pdg-probe81 mosdns mihomo pdg-dotwitness pdg-health.timer pdg-rules-update.timer"
SC="$WORK/sc"; mkdir -p "$SC"
set_u(){ echo "$2" > "$SC/$1.en"; echo "$3" > "$SC/$1.ac"; echo running > "$SC/$1.sub"; echo "INV-$1-orig" > "$SC/$1.inv"; }

STUB='
systemctl(){
  echo "$*" >> "$SC_LOG"
  local u="${*: -1}" act="$1" now
  case "$act" in
    daemon-reload|reset-failed) return 0;;
    is-enabled) local v; v="$(cat "$SC_DIR/$u.en" 2>/dev/null)" || { echo not-found; return 1; }
                echo "$v"; case "$v" in enabled|enabled-runtime|static|indirect|generated|alias) return 0;; *) return 1;; esac;;
    is-active)  local a; a="$(cat "$SC_DIR/$u.ac" 2>/dev/null)" || { echo inactive; return 3; }
                echo "$a"; [[ "$a" == active ]] && return 0 || return 3;;
    show) case "$3" in
            LoadState)    [[ -e "$SC_DIR/$u.en" ]] && echo loaded || echo not-found;;
            SubState)     cat "$SC_DIR/$u.sub" 2>/dev/null || echo dead;;
            InvocationID) cat "$SC_DIR/$u.inv" 2>/dev/null || echo "";;
            *) echo "";;
          esac; return 0;;
  esac
  # 动作层的两个钩子: .fail_<动作> 返回 1 且不改状态; .lie_<动作> 返回 0 但也不改状态。
  # 有了它们才构造得出"动作失败 / 动作说成功但没生效"这两格 —— 缺一格就分不清是哪种失败。
  [[ -e "$SC_DIR/$u.fail_$act" ]] && return 1
  [[ -e "$SC_DIR/$u.lie_$act"  ]] && return 0
  case "$act" in
    enable)  if [[ "$2" == --runtime ]]; then now=enabled-runtime; else now=enabled; fi
             _chg "$u" en "$now"
             if [[ "${2:-}" == --now || "${3:-}" == --now ]]; then _chg "$u" ac active; echo "INV-$u-$RANDOM$RANDOM" > "$SC_DIR/$u.inv"; fi;;
    disable) _chg "$u" en disabled; [[ "${2:-}" == --now ]] && _chg "$u" ac inactive;;
    start|restart) _chg "$u" ac active; echo "INV-$u-$RANDOM$RANDOM" > "$SC_DIR/$u.inv";;
    stop)    _chg "$u" ac inactive;;
  esac
  return 0
}
_chg(){ local cur; cur="$(cat "$SC_DIR/$1.$2" 2>/dev/null)"
  [[ "$cur" == "$3" ]] && return 0
  echo "$3" > "$SC_DIR/$1.$2"; echo "$1 $2 $cur -> $3" >> "$SC_CHG"; }
nft(){ return 0; }'

# 造一台"还留着退役件"的老机器
seed_machine(){   # $1=当前平台
  rm -rf /etc/privdns-gateway /etc/systemd/system /etc/mosdns /etc/mihomo /opt/pdg-bot
  mkdir -p /etc/privdns-gateway /etc/systemd/system /etc/mosdns/rules /etc/mihomo /opt/pdg-bot
  printf '%s\n' "$1" > /etc/privdns-gateway/platform
  printf 'PROFILE-ORIG\n' > /etc/privdns-gateway/profile.env; chmod 640 /etc/privdns-gateway/profile.env
  printf '{"wloc": {"enabled": true, "lat": 1}}\n' > /etc/privdns-gateway/mitm.json
  # 劫持表里放**真正属于 WLOC** 的那条(gs-loc.apple.com)。放别的域名会被退役迁移按
  # "归属不清"合法拒绝 —— 那是它该有的行为, 不是本支要测的东西。
  printf 'full:gs-loc.apple.com\n' > /etc/mosdns/rules/mitm_hijack.txt
  printf 'MIHOMO-ORIG\n' > /etc/mihomo/config.yaml
  printf '[Unit]\nDescription=pdg-mitm ORIG\n' > /etc/systemd/system/pdg-mitm.service; chmod 644 /etc/systemd/system/pdg-mitm.service
  local f
  for f in mitm_ca.py mitm_server.py mitm_wloc.py iosprofile.py iosstate.py pdg-dot.mobileconfig.tmpl pdg-mitm.mobileconfig.tmpl; do
    printf 'ORIG-%s\n' "$f" > "/opt/pdg-bot/$f"; chmod 755 "/opt/pdg-bot/$f"
  done
  write_fake_bot
  # iosstate.py 依赖同目录的 pdgtx.py(真机上它们本来就一起部署)。用仓库里的真文件。
  cp -a "$ROOT/deploy/bot/pdgtx.py" /opt/pdg-bot/pdgtx.py
  rm -f "$SC"/*
  for f in $U_ALL; do set_u "$f" enabled active; done
}
mkrepo(){   # REPO_DIR: iOS 专属件用**仓库里的真文件**, 否则装上去的 iosstate.py 一 import 就炸,
            # 后面的记录格式迁移等于没测。
  local r="$WORK/repo"; [[ -d "$r" ]] && { echo "$r"; return; }
  mkdir -p "$r/deploy/ios" "$r/deploy/bot"
  cp -a "$ROOT/deploy/ios/pdg-dot-ondemand.mobileconfig.tmpl" "$r/deploy/ios/" 2>/dev/null \
    || printf 'TMPL\n' > "$r/deploy/ios/pdg-dot-ondemand.mobileconfig.tmpl"
  local m
  for m in iosprofile.py iosstate.py mitm_ca.py; do cp -a "$ROOT/deploy/bot/$m" "$r/deploy/bot/$m"; done
  echo "$r"
}

# 渲染器: 内核配置渲染是外部边界(真 bot.py 依赖整台机器的数据模型)。这里放一个**最小但真**
# 的 bot.py, 让产品原文的 _retire_rerender_core 能跑完它自己那一串检查(空产出? 还有 MITM-OUT?
# mihomo -t 过不过? 属性跟随? 原子替换? 重启后 is-active?), 而不是把整个函数换成成功。
write_fake_bot(){
  cat > /opt/pdg-bot/bot.py <<'BOT'
import os
SB = "/etc/sing-box/config.json"
MIHOMO_DIR = "/etc/mihomo"
MIHOMO_CFG = "/etc/mihomo/config.yaml"
LAN_TABLE_FILE = "/etc/privdns-gateway/lan.json"
RS_META = "/etc/privdns-gateway/rulesets.json"
MITM_CONFIG = "/etc/privdns-gateway/mitm.json"
IOS_META = "/etc/privdns-gateway/ios-profile.json"
IOS_ART_DIR = "/var/lib/privdns-gateway/ios-profile"


def _platform(p="/etc/privdns-gateway/platform"):
    return open(p).read().strip() if os.path.exists(p) else "android"


def load():
    return {}


def _render_mihomo_bytes(_m):
    return (b"mixed-port: 7890\nproxies: []\nrules:\n  - MATCH,DIRECT\n", {})


def _render_mihomo_file():
    data, _ = _render_mihomo_bytes(load())
    os.makedirs(MIHOMO_DIR, exist_ok=True)
    with open(MIHOMO_CFG, "wb") as f:
        f.write(data)
BOT
  chmod 755 /opt/pdg-bot/bot.py
}

# 真实 cmd_platform 的运行壳。只对外部系统边界与本轮不涉及的编排打桩。
run_platform(){   # $1=目标平台 $2=fail|nofail $3=场景目录 [$4=被测 pdg.sh]
  local tgt="$1" mode="$2" d="$3" src="${4:-$PDG}"
  mkdir -p "$d/snaps"
  { echo 'set -uo pipefail'
    echo "SC_DIR=\"$SC\"; SC_LOG=\"$d/sc.log\"; SC_CHG=\"$d/sc.chg\"; MIG_LOG=\"$d/mig.log\""
    echo ': > "$SC_LOG"; : > "$SC_CHG"; : > "$MIG_LOG"'
    echo "$STUB"
    _fn1 "$src" c_g; _fn1 "$src" c_y; _fn1 "$src" c_r
    echo 'need_root(){ :; }; _lock(){ :; }'
    # ── 迁移链: 先把**所有** migrate_* 定成空转, 再把本轮关心的那几支换成产品原文。
    # 顺序有讲究: 空转在前, 原文在后, 后者覆盖前者。
    # 这样 cmd_platform 末尾那句 `run_all_migrations || true` 才是真的在跑, 而不是
    # 撞上一个未定义函数(command not found + 127)被 `|| true` 吞掉。
    grep -oE '^migrate_[a-z0-9_]+\(\)\{' "$src" | sed 's/(){$//' | sort -u | while read -r _m; do
      [[ "$_m" == migrate_wloc_retire ]] && continue
      printf '%s(){ echo "MIGRATE-NOOP %s" >> "$MIG_LOG"; return 0; }\n' "$_m" "$_m"
    done
    echo "SNAP_DIR=\"$d/snaps\"; REPO_DIR=\"$(mkrepo)\"; LOCK=\"$d/lock\""
    echo '_pdg_core(){ echo mihomo; }; _pdg_core_svc(){ echo mihomo; }; _pdg_mktemp_dir(){ mktemp -d; }'
    echo '_sb_panel_managed_on(){ return 1; }'
    echo 'pdg_write_unit(){ printf "[Unit]\n" > "$2"; return 0; }; pdg_unit_mihomo(){ echo "[Unit]"; }'
    echo '_pdg_drop_singbox_files(){ :; }; _pdg_singbox_is_ours(){ return 1; }'
    # 防火墙本身由定向测试覆盖; 成功替身也必须提供真实回滚结算要求的过程记录。
    echo '_lan_rollback_converge(){ [[ "${_pdg_rb_fw:-}" == 1 ]] && _pdg_rb_fwrec+=("C:begin n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-} intent=off" "C:end n=$(( ${#_pdg_rb_fwrec[@]} + 2 )) t=${EPOCHREALTIME:-} br=off dis=none rc=0"); return 0; }'
    echo '_nft_apply_main(){ [[ "${_pdg_rb_fw:-}" == 1 ]] && _pdg_rb_fwrec+=("R:begin n=$(( ${#_pdg_rb_fwrec[@]} + 1 )) t=${EPOCHREALTIME:-}" "R:end n=$(( ${#_pdg_rb_fwrec[@]} + 2 )) t=${EPOCHREALTIME:-} svc=stop q=inactive/3 ls=- file=absent load=none res=notneeded"); return 0; }'
    echo '_snap_meta_commit(){ echo ""; }'
    echo '_pdg_ios_verify_tree(){ return 0; }'
    echo '_plat_write_profile(){ printf "PROFILE-%s\n" "$1" > /etc/privdns-gateway/profile.env; return 0; }'
    echo 'migrate_probe81_public(){ return 0; }'
    echo '_pdg_nft_bin(){ echo /bin/true; }; _pdg_required_svcs(){ echo mosdns; }'
    echo 'migrate_ios_gms_cleanup(){ return 0; }; _plat_verify(){ return 0; }'
    echo '_pdg_bot_cred(){ echo ready; }; _core_kernel_stable(){ return 0; }'
    echo '_pdg_svc_stable(){ return 0; }; _pdg_nft_ok(){ return 0; }'
    echo 'doctor(){ return 0; }'
    # cmd_snapshot: 本轮不涉及它的实现, 但**材料必须是真的** —— 真打一份 tar。
    echo "cmd_snapshot(){ local s=\"$d/snaps/\$(date +%s%N)\"; mkdir -p \"\$s\""
    echo '  tar czf "$s/snap.tar.gz" -C / etc/privdns-gateway etc/systemd/system etc/mosdns etc/mihomo opt/pdg-bot 2>/dev/null'
    echo '  chmod 600 "$s/snap.tar.gz"'
      # 方案1: 前像由 cmd_snapshot 在打包之后保存 —— 调的是**抽进来的产品真函数**,
      # 存不下就让快照失败(与产品同形)。SNAPSAVE_RC 可把它喂成失败, 不补恒真前像;
      # 失败时像真身那样把原因打到标准输出(七之二核它有没有转给用户)。
      echo '  if [[ "${SNAPSAVE_RC:-0}" != 0 ]]; then echo "❌ 注入: 服务前像保存失败(SNAPSAVE_RC=$SNAPSAVE_RC)"; return "$SNAPSAVE_RC"; fi'
      echo '  _pdg_save_svcstate "$s" >/dev/null 2>&1 || return 1'
      echo '  _PDG_SNAP_CREATED="$s"; return 0; }'
    # 失败注入点: 退役件已经撤除之后、切换宣布成功之前的第一处可失败步骤。
    if [[ "$mode" == fail-delete ]]; then
      # 退役件已经撤除、平台件已经装上之后失败; 同时把**本次新增**的一件变成非空目录 ——
      # 后面 `rm -f` 对它必然 EISDIR, 这就是"恢复动作自身失败"的确定性反例。
      echo "_switchcore_nft(){ rm -f /opt/pdg-bot/pdg-dot.mobileconfig.tmpl; mkdir -p /opt/pdg-bot/pdg-dot.mobileconfig.tmpl"
      echo "  : > /opt/pdg-bot/pdg-dot.mobileconfig.tmpl/keep"
      echo "  printf 'unit=%s server=%s wloc=%s\n' \\"
      echo "    \"\$( [[ -e /etc/systemd/system/pdg-mitm.service ]] && echo present || echo gone )\" \\"
      echo "    \"\$( [[ -e /opt/pdg-bot/mitm_server.py ]] && echo present || echo gone )\" \\"
      echo "    \"\$( [[ -e /opt/pdg-bot/mitm_wloc.py ]] && echo present || echo gone )\" > \"$d/stage-proof\"; return 1; }"
    elif [[ "$mode" == fail-early ]]; then
      # **退役件一件都还没撤**就失败(profile.env 写入失败那一格, 排在 _plat_deploy_ios /
      # migrate_android_cleanup 之前)。此时 _PDG_RETIRE_DONE=0, 失败善后走**局部还原**
      # _plat_rollback —— 这一支正是要验它的失败传播。
      echo '_plat_write_profile(){ [[ -n "${1:-}" ]] && printf "PROFILE-%s\n" "$1" > /etc/privdns-gateway/profile.env; return 1; }'
    elif [[ "$mode" == fail-early-nft ]]; then
      # 同 fail-early(走局部还原), 外加: 局部还原里重新加载防火墙主规则失败(nft 返回 3)。
      # 每次加载记一行, 用来核"只在局部还原里加载过一次"这个前提。
      echo '_plat_write_profile(){ [[ -n "${1:-}" ]] && printf "PROFILE-%s\n" "$1" > /etc/privdns-gateway/profile.env; return 1; }'
      echo '_nft_apply_main(){ echo "NFT-APPLY rc=3 conf=$(cat /etc/nftables.conf 2>/dev/null)" >> "$MIG_LOG"; return 3; }'
    elif [[ "$mode" == fail-early-enrc ]]; then
      # 同上, 外加: 让**自启恢复动作**返回非零, 而此刻的自启值**恰好就等于目标**。
      echo "_plat_write_profile(){ : > \"\$SC_DIR/pdg-mitm.fail_enable\"; return 1; }"
    elif [[ "$mode" == fail-early-lie ]]; then
      # 同上, 外加: 自启值被改掉, 而恢复动作**返回 0 却不生效** —— 后置不符那一格。
      echo "_plat_write_profile(){ echo disabled > \"\$SC_DIR/pdg-mitm.en\"; : > \"\$SC_DIR/pdg-mitm.lie_enable\"; return 1; }"
    elif [[ "$mode" == fail ]]; then
      echo "_switchcore_nft(){ printf 'unit=%s server=%s wloc=%s\n' \\"
      echo "  \"\$( [[ -e /etc/systemd/system/pdg-mitm.service ]] && echo present || echo gone )\" \\"
      echo "  \"\$( [[ -e /opt/pdg-bot/mitm_server.py ]] && echo present || echo gone )\" \\"
      echo "  \"\$( [[ -e /opt/pdg-bot/mitm_wloc.py ]] && echo present || echo gone )\" > \"$d/stage-proof\"; return 1; }"
    else
      echo '_switchcore_nft(){ return 0; }'
    fi
    # python3 **不打桩** —— 记录格式迁移与渲染都要真跑。mihomo 是外部二进制, 打桩。
    echo 'mihomo(){ return 0; }'
    # 产品原文: 本轮涉及的全部编排
    grep -m1 '^_PDG_IOS_STATE_REL=' "$src"; grep -m1 '^_PDG_IOS_ART_REL=' "$src"
    grep -m1 '^_PDG_RETIRE_OK=' "$src"; grep -m1 '^_PDG_RETIRE_DONE=' "$src"
    _arr "$src" _PLAT_RETIRED; _arr "$src" _PLAT_IOS_REQUIRED
    _fnN "$src" _pdg_apply_snapshot_tree; _fnN "$src" _pdg_ios_group_in_members
    _fnN "$src" _core_kernel_activate
    grep -q '^_pdg_kernel_converge(){' "$src" && _fnN "$src" _pdg_kernel_converge
    _fnN "$src" _pdg_svcstate_units; _fnN "$src" _pdg_svc_known; _fnN "$src" _pdg_svc_q
    _fnN "$src" _pdg_save_svcstate; _fnN "$src" _pdg_svcstate_valid
    grep -m1 '^declare -A _PDG_WANT_EN' "$src"
    grep -m1 '^_PDG_SVC_MODE=' "$src"; grep -m1 '^_PDG_SVC_WHY=' "$src"; grep -m1 '^_PDG_SVC_SRC=' "$src"
    _fnN "$src" _pdg_svcstate_plan; _fn1 "$src" _pdg_now_ac; _fn1 "$src" _pdg_now_en
    # 自启恢复现在由 _pdg_set_enable_state 一处负责(持久/运行时两层要分别撤) —— 抽真身, 不补替代实现。
    _fnN "$src" _pdg_set_enable_state
    _fnN "$src" _pdg_restore_svcstate; _fnN "$src" cmd_rollback
    _fnN "$src" _retire_caller_gate; _fnN "$src" _retire_allowed
    _fnN "$src" _retire_android_pending; _fnN "$src" _retire_plat_pending
    # _retire_work_pending 按"标记迁移将会定出的平台"判 Android 分支, 要用 _pdg_platform_plan —— 抽真身, 不补替代实现。
    _fnN "$src" _pdg_platform_plan
    _fnN "$src" _pdg_lock_proof
    echo "_pdg_module(){ printf '%s\\n' \"$ROOT/deploy/bot/\$1\"; }"
    echo '_pdg_platform(){ cat /etc/privdns-gateway/platform 2>/dev/null; }'
    # WLOC 退役那一整条: 全部产品原文。**不**用恒成功的桩代替 —— 那样 schema 那一步等于没测。
    grep -m1 '^_RETIRE_UNDO=' "$src"; grep -m1 '^_RETIRE_TMP=' "$src"
    grep -oE '^_retire_[a-z0-9_]+\(\)\{' "$src" | sed 's/(){$//' | sort -u | while read -r _rf; do
      _fnN "$src" "$_rf"
    done
    _fnN "$src" _retire_svc_stopped; _fnN "$src" _retire_core_has_mitm
    # _retire_rerender_core 的共用部分(候选先行 + mihomo -t + 同目录原子替换)拆在这里, 不带 _retire_ 前缀。
    _fnN "$src" _pdg_core_rerender
    _fnN "$src" migrate_wloc_retire
    _fnN "$src" run_all_migrations
    _fnN "$src" _plat_purge_retired; _fnN "$src" _plat_deploy_ios; _fnN "$src" migrate_android_cleanup
    _fnN "$src" cmd_platform
    echo "exec 9>\"$d/lock\"; flock -n 9"
    echo "cmd_platform $tgt"
    echo 'echo "PLAT_RC=$?"'
    local u
    for u in $U_ALL; do
      echo "printf 'FINAL\t$u\t%s\t%s\n' \"\$(cat \"$SC/$u.en\" 2>/dev/null)\" \"\$(cat \"$SC/$u.ac\" 2>/dev/null)\""
    done
  } > "$d/run.sh"
  bash "$d/run.sh" 2>&1
}
plain(){ sed 's/\x1b\[[0-9;]*m//g' <<<"$1"; }
# 执行有效性: 壳里少装了函数(command not found)、或脚本异常中断, 都不是产品行为判据 ——
# 这种运行整个作废, 必须当场点出来, 不能拿它的"表现"去给产品定性。
exec_valid(){   # $1=输出 $2=标签
  local bad_lines
  bad_lines="$(plain "$1" | grep -nE 'command not found|未找到命令|syntax error|unbound variable' | head -3)"
  if [[ -n "$bad_lines" ]]; then
    bad "$2: **执行无效** —— 壳里有未定义/异常, 这次运行不作为产品判据:"
    sed 's/^/        /' <<<"$bad_lines"
    return 1
  fi
  ok "$2: 执行有效(无未定义调用、无异常中断)"
}
# 一份**故意不合格**的 schema-1 记录: 真实代码会按字段白名单拒掉它。
mkschema1_bad(){
  python3 - "$1" <<'PYREC'
import json, sys, uuid, datetime
now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
json.dump({"schema": 1, "instance_id": str(uuid.uuid4()), "created_at": now,
           "current": {"revision": 3, "created_at": now,
                       "inputs": {"wloc_enabled": False, "ssids": ["home"]}},
           "previous": None, "migration_pending": False},
          open(sys.argv[1], "w"), ensure_ascii=False, indent=2)
PYREC
}
fin(){ grep -P "^FINAL\t$2\t" <<<"$1" | cut -f3,4 | tr '\t' '/'; }

check_dir(){   # 四维核验, $1=输出 $2=场景目录 $3=方向名
  local o="$1" d="$2" n="$3"
  [[ -f "$d/stage-proof" ]] && grep -q 'unit=gone' "$d/stage-proof" \
    && ok "$n: 失败确实注入在**退役件已经撤除之后**($(cat "$d/stage-proof"))" \
    || bad "$n: 没命中那个阶段($(cat "$d/stage-proof" 2>/dev/null || echo 未生成))"
  # ① 文件: 内容 + 存在性 + 属性
  [[ "$(cat /etc/systemd/system/pdg-mitm.service 2>/dev/null | tail -1)" == "Description=pdg-mitm ORIG" ]] \
    && ok "$n: pdg-mitm.service 回来了且内容是原来的" || bad "$n: unit 没回来/内容不对"
  [[ "$(stat -c %a /etc/systemd/system/pdg-mitm.service 2>/dev/null)" == 644 ]] \
    && ok "$n: 且权限位也是原来的 644" || bad "$n: 权限位 $(stat -c %a /etc/systemd/system/pdg-mitm.service 2>/dev/null)"
  [[ "$(cat /opt/pdg-bot/mitm_server.py 2>/dev/null)" == ORIG-mitm_server.py ]] \
    && ok "$n: mitm_server.py 回来了" || bad "$n: mitm_server.py 没回来"
  [[ "$(cat /opt/pdg-bot/mitm_wloc.py 2>/dev/null)" == ORIG-mitm_wloc.py ]] \
    && ok "$n: mitm_wloc.py 回来了" || bad "$n: mitm_wloc.py 没回来"
  [[ "$(cat /etc/privdns-gateway/platform)" == "$4" ]] && ok "$n: 平台标记回到 $4" || bad "$n: 平台标记是 $(cat /etc/privdns-gateway/platform)"
  # ② 运行态 ③ 自启态
  [[ "$(fin "$o" pdg-mitm)" == "enabled/active" ]] && ok "$n: pdg-mitm 的自启与运行态都回到切换前" || bad "$n: 实得 $(fin "$o" pdg-mitm)"
  # ④ 已加载配置: 配置消费者的进程被换过(InvocationID 变了)
  [[ "$(cat "$SC/mosdns.inv")" != "INV-mosdns-orig" ]] && ok "$n: mosdns 的进程被换过(恢复出来的配置有被重新读)" || bad "$n: mosdns 仍是原进程"
  # ⑤ 报告与退出码
  grep -q 'PLAT_RC=0' <<<"$(plain "$o")" && bad "$n: 切换失败却返回 0" || ok "$n: 返回非 0"
  grep -q '按本次快照恢复到切换前' <<<"$(plain "$o")" && ok "$n: 报告说明了走的是快照整体恢复" || bad "$n: 报告没说清"
}

echo "══ 一. iOS ← Android 方向: 退役件撤除之后失败 ══"
seed_machine android; d="$WORK/ios"; mkdir -p "$d"
o="$(run_platform ios fail "$d")"
exec_valid "$o" "A"
check_dir "$o" "$d" "A" android

echo
echo "══ 二. Android ← iOS 方向: 退役件撤除之后失败 ══"
seed_machine ios; d="$WORK/android"; mkdir -p "$d"
o="$(run_platform android fail "$d")"
exec_valid "$o" "B"
check_dir "$o" "$d" "B" ios

echo
echo "══ 三. 正常切换 / 干净机器 / 幂等 ══"
seed_machine android; d="$WORK/okios"; mkdir -p "$d"
o="$(run_platform ios nofail "$d")"; p="$(plain "$o")"
exec_valid "$o" "C"
grep -q 'PLAT_RC=0' <<<"$p" && ok "C1: 正常切换仍然成功" || { bad "C1: $(grep -o 'PLAT_RC=.*' <<<"$p")"; grep -vE '^FINAL' <<<"$p" | head -20 | sed 's/^/      /'; }
[[ "$(cat /etc/privdns-gateway/platform)" == ios ]] && ok "C2: 平台标记确实切到了 ios" || bad "C2"
d="$WORK/okios2"; mkdir -p "$d"
o="$(run_platform ios nofail "$d")"; grep -q 'PLAT_RC=0' <<<"$(plain "$o")" && ok "C3: 同方向再切一次(幂等)仍然成功" || bad "C3"
# 干净机器: 没有任何退役件
rm -f /etc/systemd/system/pdg-mitm.service /opt/pdg-bot/mitm_server.py /opt/pdg-bot/mitm_wloc.py
printf '{"wloc": {"enabled": false}}\n' > /etc/privdns-gateway/mitm.json
d="$WORK/clean"; mkdir -p "$d"
o="$(run_platform android nofail "$d")"; grep -q 'PLAT_RC=0' <<<"$(plain "$o")" && ok "C4: 已经清干净的机器切换照常成功" || bad "C4"

echo
echo "══ 四. 撤销对照: 失败善后退回只用局部还原 ══"
REV="$WORK/pdg-rev-plat.sh"
awk '/^  _plat_fail_restore\(\)\{/{print "  _plat_fail_restore(){ _plat_rollback; return; }"; skip=1; next}
     skip && /^  \}$/{skip=0; next} !skip{print}' "$PDG" > "$REV"
if cmp -s "$PDG" "$REV" || ! bash -n "$REV" 2>/dev/null; then
  bad "D0: 没造出反向副本 —— 本格记无效"
else
  ok "D0: 反向副本就位(失败善后只走 _plat_rollback)"
  seed_machine android; d="$WORK/rev"; mkdir -p "$d"
  o="$(run_platform ios fail "$d" "$REV")"
  [[ ! -e /etc/systemd/system/pdg-mitm.service ]] && ok "D1: 局部还原补不回 pdg-mitm.service —— 这正是原来的现场" || bad "D1: 反向对照没体现差异"
  [[ ! -e /opt/pdg-bot/mitm_server.py ]] && ok "D2: 也补不回 mitm_server.py" || bad "D2: 反向对照没体现差异"
fi

echo
echo "══ 四之二. 局部还原(_plat_rollback)的自启失败必须穿透 ══"
# 这一节跑的是**真实的 _plat_rollback**: 失败点排在退役件撤除之前(_PDG_RETIRE_DONE=0),
# 失败善后因此自然走局部还原那一支, 不用改产品也不用反向副本。
# 三格分开: ① 动作失败但最终值恰好等于目标 ② 动作返回 0 却没生效 ③ 完整健康恢复。

# ── ① 动作返回非零, 而最终观察值**恰好等于目标** ────────────────────────────
seed_machine android; d="$WORK/enrc"; mkdir -p "$d"
o="$(run_platform ios fail-early-enrc "$d")"; p="$(plain "$o")"
exec_valid "$o" "F"
grep -q 'PLAT_RC=0' <<<"$p" && bad "F1: 切换失败却返回 0" || ok "F1: 返回非 0"
[[ "$(cat "$SC/pdg-mitm.en" 2>/dev/null)" == enabled ]] \
  && ok "F2: 前提成立 —— 自启的最终观察值确实等于目标(enabled)" \
  || bad "F2: 前提不成立, 最终值是 $(cat "$SC/pdg-mitm.en" 2>/dev/null)"
grep -qE 'pdg-mitm 自启恢复动作失败\(目标 enabled, rc=[1-9]' <<<"$p" \
  && ok "F3: 动作失败被**具名**记下(带返回码), 没有因为最终值一样就被吞掉" \
  || { bad "F3: 动作失败被吞了"; grep -E '未能恢复|没有确认恢复|自启' <<<"$p" | tail -4 | sed 's/^/      /'; }
# "已恢复**到**原平台…"是无保留的成功句(_miss 为空才打); 有失败项时只能打带"没有确认恢复"的那句。
grep -q '已恢复到原平台' <<<"$p" && bad "F4: 打出了无保留的成功句, 等于宣称局部恢复全部成功" \
                                 || ok "F4: **没有**宣称局部恢复全部成功"
grep -qE '没有确认恢复' <<<"$p" && ok "F5: 明说有项目没有确认恢复" || bad "F5: 没说"
grep -qE '快照仍在, 可 sudo pdg rollback --dir' <<<"$p" \
  && ok "F6: 给出了仍有用途的材料路径(快照)" || bad "F6: 没给材料路径"
grep -q '^start pdg-mitm$' "$d/sc.log" \
  && ok "F7: 自启那一步失败之后, **运行态恢复照常继续**(安全且独立的动作没被中断)" \
  || { bad "F7: 后面的恢复动作被带停了"; tail -8 "$d/sc.log" | sed 's/^/      /'; }

# ── ② 动作返回 0, 但状态没生效(后置不符)——与①分开记 ────────────────────────
seed_machine android; d="$WORK/enlie"; mkdir -p "$d"
o="$(run_platform ios fail-early-lie "$d")"; p="$(plain "$o")"
exec_valid "$o" "G"
grep -q 'PLAT_RC=0' <<<"$p" && bad "G1: 切换失败却返回 0" || ok "G1: 返回非 0"
grep -qE 'pdg-mitm 自启\(目标 enabled\)' <<<"$p" \
  && ok "G2: 后置不符被具名记下" || { bad "G2"; grep -E '未能恢复|没有确认恢复' <<<"$p" | tail -3 | sed 's/^/      /'; }
grep -qE 'pdg-mitm 自启恢复动作失败' <<<"$p" \
  && bad "G3: 动作明明返回 0, 却记成了动作失败(两类混算)" || ok "G3: 动作成功与后置不符**分开**记"

# ── ③ 完整健康恢复: 不该冒出任何未恢复项 ────────────────────────────────────
seed_machine android; d="$WORK/enok"; mkdir -p "$d"
o="$(run_platform ios fail-early "$d")"; p="$(plain "$o")"
exec_valid "$o" "H"
grep -q 'PLAT_RC=0' <<<"$p" && bad "H1: 切换失败却返回 0" || ok "H1: 返回非 0(原始操作确实失败了)"
grep -qE 'pdg-mitm 自启' <<<"$p" && bad "H2: 健康路径冒出了自启未恢复项" || ok "H2: 健康路径没有多余的未恢复项"
grep -qE '没有确认恢复' <<<"$p" && bad "H3: 健康路径却说有项目没确认恢复" || ok "H3: 局部还原被判为完整"
grep -q '已恢复到原平台' <<<"$p" && ok "H4: 健康路径打的是无保留的成功句(逐项复核过)" || bad "H4: 连恢复都没报"

echo
echo "══ 四之三. 局部还原里重新加载防火墙主规则失败必须穿透(S-2) ══"
# 原来 _plat_rollback 写的是 `cp …; _nft_apply_main >/dev/null 2>&1 || true`: 加载失败被吞, 最后照样打无保留的成功句。
seed_machine android; printf 'NFT-ORIG\n' > /etc/nftables.conf; d="$WORK/nftfail"; mkdir -p "$d"
o="$(run_platform ios fail-early-nft "$d")"; p="$(plain "$o")"
exec_valid "$o" "NF"
[[ "$(grep -c '^NFT-APPLY rc=3 conf=NFT-ORIG$' "$d/mig.log")" == 1 && "$(grep -c '^NFT-APPLY' "$d/mig.log")" == 1 ]] \
  && ok "NF1: 前提成立 —— 只在局部还原里、对写回后的原配置加载了 1 次, 并以 3 失败" \
  || bad "NF1: 前提不成立, 加载记录: $(grep '^NFT-APPLY' "$d/mig.log" | tr '\n' '|')"
[[ "$(cat /etc/nftables.conf 2>/dev/null)" == NFT-ORIG ]] && ok "NF2: /etc/nftables.conf 已写回原内容(写回本身成功)" || bad "NF2: 盘上是 $(cat /etc/nftables.conf 2>/dev/null)"
grep -q 'PLAT_RC=0' <<<"$p" && bad "NF3: 切换失败却返回 0" || ok "NF3: 返回非 0"
grep -qF '防火墙主规则重新加载(nft 返回 3)' <<<"$p" \
  && ok "NF4: 重新加载失败被具名记进未恢复项(带 nft 返回码)" \
  || { bad "NF4: 重新加载失败被吞了"; grep -E '没有确认恢复|已恢复' <<<"$p" | tail -3 | sed 's/^/      /'; }
grep -q '已恢复到原平台' <<<"$p" && bad "NF5: 打出了无保留的成功句" || ok "NF5: **没有**宣称局部恢复全部成功"
grep -qE '没有确认恢复' <<<"$p" && ok "NF6: 明说有项目没有确认恢复" || bad "NF6: 没说"
# 对照: 同一现场、加载成功 ⇒ 照常判完整恢复(K 组不是靠恒红取胜)
seed_machine android; printf 'NFT-ORIG\n' > /etc/nftables.conf; d="$WORK/nftok"; mkdir -p "$d"
o="$(run_platform ios fail-early "$d")"; p="$(plain "$o")"
exec_valid "$o" "NFc"
if grep -q '已恢复到原平台' <<<"$p" && ! grep -qE '没有确认恢复' <<<"$p" && [[ "$(cat /etc/nftables.conf 2>/dev/null)" == NFT-ORIG ]]; then
  ok "NF7: 对照 —— 同一现场加载成功时照常判为完整恢复"
else bad "NF7: 对照不成立"; fi
# 撤销对照: 只把防火墙那一支改回 `|| true` 的写法 ⇒ 同一反例重新打出无保留的成功句
REVK="$WORK/pdg-rev-platnft.sh"
python3 - "$PDG" "$REVK" <<'PYREV'
import sys
s = open(sys.argv[1], encoding="utf-8").read()
a = """        nftables.conf)
          # 写回与重新加载各自看结果, 失败进未恢复项(原来 `|| true` 吞掉重新加载的失败, 最后照样报"已恢复")。
          if [[ -e "$wd/$g" ]]; then
            if ! cp -a "$wd/$g" /etc/nftables.conf; then
              _miss+=("/etc/nftables.conf(写回失败)")
            else
              _nfrc=0; _nft_apply_main >/dev/null 2>&1 || _nfrc=$?
              [[ "$_nfrc" == 0 ]] || _miss+=("防火墙主规则重新加载(nft 返回 $_nfrc)")
            fi
          fi;;"""
b = """        nftables.conf) [[ -e "$wd/$g" ]] && { cp -a "$wd/$g" /etc/nftables.conf; _nft_apply_main >/dev/null 2>&1 || true; };;"""
assert s.count(a) == 1, s.count(a)
open(sys.argv[2], "w", encoding="utf-8").write(s.replace(a, b, 1))
PYREV
if ! bash -n "$REVK" 2>/dev/null || cmp -s "$PDG" "$REVK"; then
  bad "NF8: 没造出「防火墙那一支改回 || true」的反向副本 —— 本格记无效"
else
  seed_machine android; printf 'NFT-ORIG\n' > /etc/nftables.conf; d="$WORK/revnft"; mkdir -p "$d"
  o="$(run_platform ios fail-early-nft "$d" "$REVK")"; p="$(plain "$o")"
  if [[ "$(grep -c '^NFT-APPLY rc=3' "$d/mig.log")" == 1 ]] && grep -q '已恢复到原平台' <<<"$p" && ! grep -qF '防火墙主规则重新加载' <<<"$p"; then
    ok "NF8: 撤回之后, 同一次加载失败(rc=3)重新被吞, 照样打无保留的成功句 —— K4/K5 由这处修复保住"
  else bad "NF8: 反向对照没体现差异 —— 本格记无效($(grep -c '^NFT-APPLY' "$d/mig.log") 次加载)"; fi
fi

echo
echo "══ 四之四. 换核防火墙: 应用新配置失败后的还原与重新应用(S-2) ══"
# 跑**真实**的 _switchcore_nft 原文, 在本支隔离出来的 /etc 上读写 /etc/nftables.conf。
# 渲染与合并的外部边界(内网段探测、救援常量、来源匹配、合并器、nft -c)用替身, 只为走到"应用"那一步。
# _nft_apply_main 按 NFTSEQ 逐次给返回码(第 1 次 = 应用新配置, 第 2 次 = 写回原配置后重新应用),
# 每次记下当时盘上配置的摘要; SWCP_FAIL=1 时只让"把备份写回 /etc/nftables.conf"那一次 cp 失败。
SW_ORIG=$'table inet pdg {\n  chain input {\n    tcp dport { 22 } accept\n  }\n}'
run_swnft(){   # $1=场景目录 $2=返回码序列(空格分隔) [$3=1: 写回失败] [$4=被测 pdg.sh]
  local d="$1" src="${4:-$PDG}"; mkdir -p "$d/repo/deploy/firewall"
  printf 'table inet pdg {\n  chain input { tcp dport { __SSH_PORT__ } accept }\n}\n' > "$d/repo/deploy/firewall/nftables-mihomo.conf"
  printf '%s\n' "$SW_ORIG" > /etc/nftables.conf; : > "$d/apply.log"
  { echo 'set -uo pipefail'
    _fn1 "$src" c_g; _fn1 "$src" c_y; _fn1 "$src" c_r
    printf 'REPO_DIR=%q; SWD=%q; SWCP_FAIL=%q; NFTSEQ=(%s)\n' "$d/repo" "$d" "${3:-0}" "$2"
    echo 'python3(){ echo 10.9.0.0/16; }'
    echo '_pdg_nft_foreign_input_chains(){ return 1; }; _fw_ssh_match(){ echo ""; return 0; }'
    echo '_rescue_load(){ PDG_RESCUE_PORT=9999; return 0; }; _fw_tailnet_direct(){ echo ""; }; _pdg_nft_strip_gms(){ :; }'
    echo '_pdg_nft_splice(){ { cat "$2"; echo "# merged"; cat "$1"; } > "$3"; }'
    echo 'nft(){ return 0; }'
    echo '_nft_apply_main(){ local n; n="$(grep -c "^apply" "$SWD/apply.log")"; echo "apply $(md5sum < /etc/nftables.conf | cut -c1-12)" >> "$SWD/apply.log"; return "${NFTSEQ[$n]:-0}"; }'
    echo 'cp(){ if [[ "$SWCP_FAIL" == 1 && "$1" == -a && "$2" == */nftables.conf.bak && "$3" == /etc/nftables.conf ]]; then echo cp-restore-fail >> "$SWD/apply.log"; return 1; fi; command cp "$@"; }'
    _fnN "$src" _switchcore_nft
    echo '_switchcore_nft mihomo; echo "SW_RC=$?"'
  } > "$d/run.sh"
  bash "$d/run.sh" 2>&1
}
SW_OSUM="$(printf '%s\n' "$SW_ORIG" | md5sum | cut -c1-12)"
sw_applies(){ grep '^apply ' "$1/apply.log" | cut -d' ' -f2 | tr '\n' ' '; }
T_SWOK='应用新防火墙失败 → 已还原并重新应用原配置'
d="$WORK/sw0"; mkdir -p "$d"; o="$(run_swnft "$d" "0")"; exec_valid "$o" "SW-0"
if grep -q '^SW_RC=0$' <<<"$o" && grep -q '^# merged$' /etc/nftables.conf && [[ "$(grep -c '^apply ' "$d/apply.log")" == 1 ]]; then
  ok "SW0: 对照 —— 应用成功 ⇒ 返回 0, 盘上是合并后的新配置, 只加载 1 次(说明替身确实把原文带到了应用那一步)"
else bad "SW0: 返回 $(grep -o 'SW_RC=.*' <<<"$o"), 加载 $(sw_applies "$d")"; fi
d="$WORK/sw1"; mkdir -p "$d"; o="$(run_swnft "$d" "1 0")"; exec_valid "$o" "SW-1"
if grep -q '^SW_RC=1$' <<<"$o" && grep -qF "$T_SWOK" <<<"$o" && [[ "$(cat /etc/nftables.conf)" == "$SW_ORIG" ]] \
   && [[ "$(sw_applies "$d")" == *" $SW_OSUM " ]]; then
  ok "SW1: 应用失败、重新应用原配置成功 ⇒ 返回 1, 报已还原并重新应用, 第 2 次加载的确实是原配置"
else bad "SW1: 返回 $(grep -o 'SW_RC=.*' <<<"$o"), 输出 $(grep -E '应用新防火墙' <<<"$o"), 加载 $(sw_applies "$d")"; fi
d="$WORK/sw2"; mkdir -p "$d"; o="$(run_swnft "$d" "1 4")"; exec_valid "$o" "SW-2"
if grep -q '^SW_RC=1$' <<<"$o" && grep -qF '已还原 /etc/nftables.conf, 但重新应用原配置也失败(nft 返回 4), 运行中的防火墙规则未确认' <<<"$o" \
   && ! grep -qF "$T_SWOK" <<<"$o" && [[ "$(cat /etc/nftables.conf)" == "$SW_ORIG" && "$(grep -c '^apply ' "$d/apply.log")" == 2 ]]; then
  ok "SW2: 重新应用原配置也失败(4)⇒ 具名报出且带返回码, 不再说已重新应用; 盘上已写回原配置"
else bad "SW2: 返回 $(grep -o 'SW_RC=.*' <<<"$o"), 输出 $(grep -E '应用新防火墙' <<<"$o"), 加载 $(sw_applies "$d")"; fi
d="$WORK/sw3"; mkdir -p "$d"; o="$(run_swnft "$d" "1 0" 1)"; exec_valid "$o" "SW-3"
if grep -q '^SW_RC=1$' <<<"$o" && grep -qF '应用新防火墙失败, 且还原 /etc/nftables.conf 也失败' <<<"$o" && ! grep -qF "$T_SWOK" <<<"$o" \
   && grep -q '^cp-restore-fail$' "$d/apply.log" && [[ "$(grep -c '^apply ' "$d/apply.log")" == 1 ]]; then
  ok "SW3: 写回失败 ⇒ 具名报出, 不再重新应用(只加载 1 次), 不说已还原"
else bad "SW3: 返回 $(grep -o 'SW_RC=.*' <<<"$o"), 输出 $(grep -E '应用新防火墙' <<<"$o"), 记录 $(tr '\n' '|' < "$d/apply.log")"; fi
# 撤销对照: 改回原来的三行(`cp …; _nft_apply_main … || true; echo 已还原并重新应用`)⇒ SW2 的反例重新报成功
REVSW="$WORK/pdg-rev-swnft.sh"
python3 - "$PDG" "$REVSW" <<'PYREV'
import sys
s = open(sys.argv[1], encoding="utf-8").read()
i = s.index("      # 写回与重新应用各自看结果(原来 `|| true` 吞掉重新应用的失败")
j = s.index("    rm -rf \"$wd\"; return \"$rc\"", i)
b = """      cp -a "$bak" /etc/nftables.conf 2>/dev/null
      _nft_apply_main >/dev/null 2>&1 || true
      echo "应用新防火墙失败 → 已还原并重新应用原配置"
    fi
"""
assert s.count("      # 写回与重新应用各自看结果(原来 `|| true` 吞掉重新应用的失败") == 1
open(sys.argv[2], "w", encoding="utf-8").write(s[:i] + b + s[j:])
PYREV
if ! bash -n "$REVSW" 2>/dev/null || cmp -s "$PDG" "$REVSW"; then
  bad "SW4: 没造出「改回 || true」的反向副本 —— 本格记无效"
else
  d="$WORK/swrev"; mkdir -p "$d"; o="$(run_swnft "$d" "1 4" 0 "$REVSW")"
  if grep -qF "$T_SWOK" <<<"$o" && [[ "$(grep -c '^apply ' "$d/apply.log")" == 2 ]]; then
    ok "SW4: 撤回之后, 重新应用失败(4)照样报「已还原并重新应用原配置」—— SW2 由这处修复保住"
  else bad "SW4: 反向对照没体现差异 —— 本格记无效($(sw_applies "$d"))"; fi
fi
# 四之三 / 四之四 之前现场里没有 /etc/nftables.conf; 撤掉, 后面各节的现场与本轮之前相同。
rm -f /etc/nftables.conf

echo
echo "══ 五. 恢复动作自身失败: 不能被后续成功盖过去 ══"
# 确定性反例: 退役件已经撤除, 随后失败; 恢复时**只让一项本次新增文件删不掉**
# (把它变成非空目录, rm -f 必然 EISDIR), 而快照恢复本身正常成功。
seed_machine android
# 让 pdg-dot.mobileconfig.tmpl 成为"**本次新增**"的那一件(切换前盘上没有它)。
rm -f /opt/pdg-bot/pdg-dot.mobileconfig.tmpl
d="$WORK/delfail"; mkdir -p "$d"
o="$(run_platform ios fail-delete "$d")"; p="$(plain "$o")"
exec_valid "$o" "E"
grep -q 'PLAT_RC=0' <<<"$p" && bad "E1: 切换失败却返回 0" || ok "E1: 返回非 0"
grep -q '已按本次快照恢复到切换前' <<<"$p" && bad "E2: 有东西没删掉却仍宣称完整恢复" || ok "E2: **没有**宣称完整恢复"
grep -q '恢复未完成' <<<"$p" && ok "E3: 明说恢复未完成" || bad "E3"
grep -q '/opt/pdg-bot/pdg-dot.mobileconfig.tmpl' <<<"$p" && ok "E4: 没能删掉的那个文件被**具名**列出" || { bad "E4"; grep -vE '^FINAL' <<<"$p" | tail -16 | sed 's/^/      /'; }
grep -qE '快照恢复: (已完成|\*\*未完成\*\*)' <<<"$p" \
  && ok "E5: 原始操作失败与恢复失败分开报($(grep -o '快照恢复: .*' <<<"$p" | head -1))" || bad "E5"
grep -qE '新增文件清单: .*/newfiles' <<<"$p" && ok "E6: 打出了新增文件清单的可定位路径" || bad "E6"
[[ -d "$(sed -n 's/.*局部备份    : \(.*\)$/\1/p' <<<"$p" | tail -1)" ]] \
  && ok "E7: 局部备份目录**确实还在**(恢复不完整时保留材料)" || bad "E7: 材料被删了"
[[ -e /opt/pdg-bot/pdg-dot.mobileconfig.tmpl ]] && ok "E8: 那个删不掉的东西确实还在盘上(与报告一致)" || bad "E8"
# 四维分别核验(不看输出、不看退出码)
f=/etc/systemd/system/pdg-mitm.service
[[ -e "$f" ]] && ok "E9a: 存在性: pdg-mitm.service 回来了" || bad "E9a"
[[ "$(tail -1 "$f" 2>/dev/null)" == "Description=pdg-mitm ORIG" ]] && ok "E9b: 内容: 与快照一致" || bad "E9b: $(tail -1 "$f" 2>/dev/null)"
[[ "$(stat -c %a "$f" 2>/dev/null)" == 644 ]] && ok "E9c: mode: 644" || bad "E9c: $(stat -c %a "$f" 2>/dev/null)"
[[ "$(stat -c '%u:%g' "$f" 2>/dev/null)" == "0:0" ]] && ok "E9d: uid:gid: 0:0(与打包时一致)" || bad "E9d: $(stat -c '%u:%g' "$f" 2>/dev/null)"

echo
echo "══ 六. WLOC/schema 在可恢复阶段内: 失败必须传播 ══"
# 现场: 没有退役模块、没有 unit, 只有一份 schema-1 记录需要处理。
# 这份记录**故意是坏的** —— 真实代码会按"记录格式/字段白名单"合法拒绝。本支不把这种拒绝
# 改成放行, 只验它**传不传得出去**: 以前它落在 `rm -rf $wd` 之后、又被 `|| true` 吞掉。
# (一份**结构完好**的 schema-1 记录还要配套产物与摘要, 那一格由 tests/test-wloc-retire-schema.py 覆盖。)
seed_machine android
rm -f /etc/systemd/system/pdg-mitm.service /opt/pdg-bot/mitm_server.py /opt/pdg-bot/mitm_wloc.py
printf '{"wloc": {"enabled": false}}\n' > /etc/privdns-gateway/mitm.json
: > /etc/mosdns/rules/mitm_hijack.txt
mkschema1_bad /etc/privdns-gateway/ios-profile.json
d="$WORK/schemafail"; mkdir -p "$d"
o="$(run_platform ios nofail "$d")"; p="$(plain "$o")"
exec_valid "$o" "F"
grep -q 'PLAT_RC=0' <<<"$p" && bad "F1: schema 那一步失败, 切换却返回 0" || ok "F1: 返回非 0"
grep -q '平台已确认' <<<"$p" && bad "F2: 仍然打印了「平台已确认」" || ok "F2: **没有**打印「平台已确认」"
grep -q 'WLOC 退役迁移未完成' <<<"$p" && ok "F3: 明说卡在 WLOC 退役迁移这一步" || bad "F3"
[[ "$(python3 -c 'import json;print(json.load(open("/etc/privdns-gateway/ios-profile.json")).get("schema"))' 2>/dev/null)" == 1 ]] \
  && ok "F4: 记录仍是 schema 1 —— 坏记录被拒就是被拒, 没有被「迁移」过去" || bad "F4"
grep -qE '改用本次快照做整体恢复|已恢复.?原平台' <<<"$p" && ok "F5: 走了恢复路径(不是失败后原地不动)" || bad "F5"
[[ "$(cat /etc/privdns-gateway/platform)" == android ]] && ok "F6: 平台标记回到 android" || bad "F6: $(cat /etc/privdns-gateway/platform)"

echo
echo "══ 七. 成功路径按原样清理; 末尾迁移链真的跑了 ══"
seed_machine android; rm -f /etc/privdns-gateway/ios-profile.json
d="$WORK/okclean"; mkdir -p "$d"
o="$(run_platform ios nofail "$d")"; p="$(plain "$o")"
exec_valid "$o" "G"
grep -q 'PLAT_RC=0' <<<"$p" && ok "G1: 正常切换返回 0" || { bad "G1"; grep -vE '^FINAL' <<<"$p" | tail -12 | sed 's/^/      /'; }
[[ -s "$d/mig.log" ]] && ok "G2: run_all_migrations **真的执行了**($(grep -c . "$d/mig.log") 支幂等迁移被点到)" \
  || bad "G2: 末尾迁移链没跑起来 —— 壳里没装它, 或者被 || true 吞了"
grep -q 'MIGRATE-NOOP migrate_drop_singbox' "$d/mig.log" && ok "G3: 链尾那几支也点到了(不是只跑了前半截)" || bad "G3"
grep -q '材料保留在' <<<"$p" && bad "G4: 成功路径却进了「保留材料」分支" \
  || ok "G4: 成功路径没有保留材料(只有恢复不完整时才留)"

echo
echo "══ 七之二. 快照失败: 快照自己给出的原因要转给用户 ══"
# 以前 cmd_platform 对 cmd_snapshot 是 `>/dev/null 2>&1`: 失败只剩一句"快照失败 → 中止切换", 原因被丢掉。
seed_machine android; d="$WORK/snapfail"; mkdir -p "$d"
o="$(SNAPSAVE_RC=1 run_platform ios nofail "$d")"; p="$(plain "$o")"
exec_valid "$o" "PS"
if grep -q 'PLAT_RC=0' <<<"$p"; then bad "PS1: 快照失败却返回 0"
elif grep -qF '快照失败 → 中止切换(未改动任何东西)' <<<"$p"; then ok "PS1: 快照失败 ⇒ 中止切换并返回非 0"
else bad "PS1: 没打出中止切换: $(grep -vE '^FINAL' <<<"$p" | tail -4 | tr '\n' ' ')"; fi
grep -qF '注入: 服务前像保存失败(SNAPSAVE_RC=1)' <<<"$p" \
  && ok "PS2: 快照自己给出的原因原样转给了用户" \
  || bad "PS2: 原因被吞了: $(grep -vE '^FINAL' <<<"$p" | tail -4 | tr '\n' ' ')"
[[ "$(cat /etc/privdns-gateway/platform)" == android ]] && ok "PS3: 平台标记没动(仍是 android)" \
  || bad "PS3: 平台标记是 $(cat /etc/privdns-gateway/platform)"

echo
echo "══ 八. 撤销对照: 把本轮两处修复分别撤回 ══"
# ① 恢复动作失败不再累计 → "有东西没删掉却仍宣称完整恢复"当场回来
REV1="$WORK/pdg-rev-acct.sh"
python3 - "$PDG" "$REV1" <<'PYREV'
import sys
s = open(sys.argv[1], encoding="utf-8").read()
a = """        rm -f "$nf" 2>/dev/null
        [[ -e "$nf" || -L "$nf" ]] && left+=("$nf")"""
b = """        rm -f "$nf" 2>/dev/null"""
assert s.count(a) == 1
open(sys.argv[2], "w", encoding="utf-8").write(s.replace(a, b, 1))
PYREV
if ! bash -n "$REV1" 2>/dev/null || cmp -s "$PDG" "$REV1"; then
  bad "H0: 没造出「不累计删除失败」的反向副本 —— 本格记无效"
else
  ok "H0: 反向副本就位(只删掉「删不掉就记一笔」那一行)"
  seed_machine android; rm -f /opt/pdg-bot/pdg-dot.mobileconfig.tmpl
  d="$WORK/revacct"; mkdir -p "$d"
  o="$(run_platform ios fail-delete "$d" "$REV1")"; p="$(plain "$o")"
  exec_valid "$o" "H"
  grep -q '已按本次快照恢复到切换前' <<<"$p" \
    && ok "H1: 撤回之后, 有东西没删掉却仍**宣称完整恢复** —— E2 确实由这处修复保住" \
    || bad "H1: 反向对照没体现差异 —— 本格记无效"
  [[ -e /opt/pdg-bot/pdg-dot.mobileconfig.tmpl ]] \
    && ok "H2: 而那个东西确实还在盘上(宣称与现场不符)" || bad "H2: 反向对照无效"
fi

# ② WLOC/schema 挪回 `rm -rf $wd` 之后、`|| true` 里 → "schema 失败却报成功"当场回来
REV2="$WORK/pdg-rev-commit.sh"
python3 - "$PDG" "$REV2" <<'PYREV'
import sys
s = open(sys.argv[1], encoding="utf-8").read()
a = """  if ! migrate_wloc_retire; then
    echo "❌ WLOC 退役迁移未完成(详见上方), 平台切换回退"
    _plat_fail_restore; return 1
  fi
  rm -rf "$wd\""""
b = """  rm -rf "$wd\""""
assert s.count(a) == 1, s.count(a)
open(sys.argv[2], "w", encoding="utf-8").write(s.replace(a, b, 1))
PYREV
if ! bash -n "$REV2" 2>/dev/null || cmp -s "$PDG" "$REV2"; then
  bad "I0: 没造出「WLOC 挪回末尾」的反向副本 —— 本格记无效"
else
  ok "I0: 反向副本就位(只把 WLOC 那一步挪回 rm -rf \$wd 之后的 || true 里)"
  seed_machine android
  rm -f /etc/systemd/system/pdg-mitm.service /opt/pdg-bot/mitm_server.py /opt/pdg-bot/mitm_wloc.py
  printf '{"wloc": {"enabled": false}}\n' > /etc/privdns-gateway/mitm.json
  : > /etc/mosdns/rules/mitm_hijack.txt
  mkschema1_bad /etc/privdns-gateway/ios-profile.json
  d="$WORK/revcommit"; mkdir -p "$d"
  o="$(run_platform ios nofail "$d" "$REV2")"; p="$(plain "$o")"
  exec_valid "$o" "I"
  grep -q 'PLAT_RC=0' <<<"$p" && ok "I1: 撤回之后, schema 那一步失败**仍然返回 0** —— F1 确实由这处修复保住" || bad "I1: 反向对照没体现差异"
  grep -q '平台已确认' <<<"$p" && ok "I2: 且照样打印了「平台已确认」" || bad "I2: 反向对照无效"
  [[ "$(cat /etc/privdns-gateway/platform)" == ios ]] && ok "I3: 平台停在 ios(失败没有被恢复)" || bad "I3"
fi

echo
echo "══ 九. 隔离入口本身 ══"
grep -q 'if \[\[ -z "${PDG_PLAT_NS:-}" \]\]; then' "$HERE/$(basename "${BASH_SOURCE[0]}")" \
  && ok "J1: 最外层判据是「变量为空」, bwrap 那条回退路径(=2)不会再进初始化分支" || bad "J1"
# J2 看现场, 不看字面: 本文件里有十几处沙箱内的正常写入, 按字面找分不开。J3 / J4 各走一条
# 「没隔离成」的路, 前后把系统目录逐项比。目录自己的 mtime 也在内, 写完又删掉也看得出来。
_sysdirs(){ find /etc /opt /usr/local/bin /run -xdev -printf '%p %y %i %m %s %T@ %C@\n' | LC_ALL=C sort; }
_sys0="$(_sysdirs)"
# 行为: 预置 NS=2 且给一个没挂载的自有根 → 必须以"未执行"退出, 不递归、不冒充通过
_probe="$WORK/nsprobe"; mkdir -p "$_probe/etc" "$_probe/opt" "$_probe/usr/local/bin" "$_probe/run"
_out="$(PDG_PLAT_NS=2 FAKE="$_probe" timeout 30 bash "$HERE/$(basename "${BASH_SOURCE[0]}")" 2>&1)"; _rc=$?
if [[ "$_rc" == 124 ]]; then bad "J3: 预置 NS=2 时超时 —— 递归入口还在"
elif grep -q '未执行' <<<"$_out" && [[ "$_rc" != 0 ]]; then ok "J3: 预置 NS=2 且未挂载 → 报「未执行」并非 0 退出(rc=$_rc), 没有递归"
else bad "J3: rc=$_rc, 输出: $(head -2 <<<"$_out" | tr '\n' ' ')"; fi
_j3="$_out"
# 行为: 屏蔽 unshare/bwrap → 必须明确未执行并非 0
mkdir -p "$WORK/shim"; ln -sf /bin/false "$WORK/shim/unshare"; ln -sf /bin/false "$WORK/shim/bwrap"
# 要把 PDG_PLAT_NS/FAKE 一起摘掉 —— 不然子进程以为自己已经在隔离里, 会直接跑整套用例。
_out="$(env -u PDG_PLAT_NS -u FAKE PATH="$WORK/shim:$PATH" timeout 30 bash "$HERE/$(basename "${BASH_SOURCE[0]}")" 2>&1)"; _rc=$?
if grep -q '建不出挂载隔离' <<<"$_out" && [[ "$_rc" != 0 ]]; then ok "J4: 没有 unshare/bwrap 时明确「未执行」并非 0 退出(rc=$_rc)"
else bad "J4: rc=$_rc, 输出: $(head -2 <<<"$_out" | tr '\n' ' ')"; fi
_sys1="$(_sysdirs)"
if ! grep -q '隔离自检失败' <<<"$_j3" || [[ -z "$_sys0" ]]; then bad "J2: 没走到隔离自检, 或没取到系统目录清单 —— 这一格没测到东西"
elif [[ "$_sys0" == "$_sys1" ]]; then ok "J2: 隔离没建成的两条路都没往系统目录写过东西(不写探针)"
else bad "J2: 隔离没建成时往系统目录写了东西: $(diff <(echo "$_sys0") <(echo "$_sys1") | grep '^[<>]' | cut -d' ' -f1,2 | sort -u | tr '\n' ' ')"; fi
# 对照: 往隔离自检前面塞一个「写完就删」的探针, 同一套比对必须看得出来
sed '/^for _m in etc opt usr\/local\/bin run; do$/i echo probe > /etc/.pdg-probe; rm -f /etc/.pdg-probe' \
  "$HERE/$(basename "${BASH_SOURCE[0]}")" > "$WORK/probe.sh"
mkdir -p "$_probe"; PDG_PLAT_NS=2 FAKE="$_probe" timeout 30 bash "$WORK/probe.sh" >/dev/null 2>&1
if [[ "$(grep -c '^echo probe > /etc/' "$WORK/probe.sh")" != 1 ]]; then bad "J2b: 探针没塞进去 —— 这一格没测到东西"
elif [[ "$(_sysdirs)" != "$_sys1" ]]; then ok "J2b: 塞进一个写完就删的探针, 同一套比对看得出来"
else bad "J2b: 写完就删的探针没被看出来 —— J2 没有牙"; fi

echo
echo "──────── 本支仍被替换的产品函数, 以及因此未覆盖的性质 ────────"
cat <<'NOTE'
  cmd_snapshot            → 未覆盖: 快照清单裁剪与元数据写入(材料本身是真打的 tar)
  _plat_write_profile     → 未覆盖: profile.env 的真实渲染内容
  migrate_probe81_public / migrate_ios_gms_cleanup / _plat_verify → 未覆盖: 这三步自身的判据
  _switchcore_nft         → 被用作失败注入点; 四之四跑它的原文, 只覆盖"应用失败后的写回与重新应用";
                            未覆盖: 防火墙按平台重建(渲染、来源匹配、合并器与 nft -c 都是替身)
  mihomo / nft            → 未覆盖: 真实 mihomo -t 校验与真实 nft 装载
  /opt/pdg-bot/bot.py     → 本支放的是**最小但真**的渲染器(产品原文的 _retire_rerender_core
                            会对它的产物做空产出/MITM-OUT/mihomo -t/属性跟随/原子替换/重启核验);
                            未覆盖: 真实 bot.py 的分流与 hosts 段渲染
  (python3 **没有**打桩: 记录格式迁移与渲染都真跑; iosstate.py / pdgtx.py / iosprofile.py /
   mitm_ca.py 用的是仓库里的真文件)
  need_root / _lock       → 未覆盖: 真实取锁
  _pdg_bot_cred / _core_kernel_stable / _pdg_svc_stable / _pdg_nft_ok / doctor
                          → 未覆盖: 切换后的稳定性与自检判据(由 test-platform-install.sh 覆盖)
  systemctl               → 未覆盖: 真实 systemd 的状态机与时序
  ⇒ 这一支证明的是**失败善后把不把东西还回来**, 不是真实 systemd 行为。
NOTE
echo "────────────────────────────────────────"
echo "通过 $pass, 失败 $nfail"
[[ "$nfail" == 0 ]]
