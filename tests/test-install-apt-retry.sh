#!/usr/bin/env bash
# 安装时软件源一次没给对包, 要自己再试, 不能当场中止。
# 由来: 2026-12-28 官方 main 那轮 CI 红在这里 —— 镜像站给的 bind9-libs 大小不符, apt 直接退出 100; 同一个包过后就取得到。
# 只抽 install.sh 里的 retry3 / _apt_git / _apt_deps 出来跑; apt-get 与 sleep 都是替身, 不碰本机的包。
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
export W
pass=0; nfail=0
ok(){ echo "[OK]   $1"; pass=$((pass+1)); }
bad(){ echo "[FAIL] $1"; nfail=$((nfail+1)); }
mkdir -p "$W/bin"
{ sed -n '/^c_y(){/p; /^retry3(){/,/^}/p; /^_apt_git(){/p; /^_apt_deps(){/,/^}/p' "$ROOT/install.sh"; } > "$W/fn.sh"
for f in c_y retry3 _apt_git _apt_deps; do grep -q "^$f()" "$W/fn.sh" || { bad "从 install.sh 抽不到 $f"; echo "通过 $pass, 失败 $nfail"; exit 1; }; done
# 替身: 第 1..FAIL_N 次 <FAIL_AT>(update / install) 失败, 其余成功; 每次调用记一行
cat > "$W/bin/apt-get" <<'STUB'
#!/usr/bin/env bash
echo "$1" >> "$W/calls"
if [[ "$1" == "$FAIL_AT" ]]; then
  n=$(grep -c "^$1\$" "$W/calls")
  (( n <= FAIL_N )) && { echo "E: Failed to fetch x.deb  File has unexpected size (1 != 2). Mirror sync in progress?" >&2; exit 100; }
fi
exit 0
STUB
printf '#!/bin/sh\necho "$1" >> "$W/sleeps"\n' > "$W/bin/sleep"; chmod 755 "$W/bin/"*
run(){ # run <函数> <哪一步坏> <坏几次> → rc; 在 set -e 下跑, 与 install.sh 同条件
  : > "$W/calls"; : > "$W/sleeps"
  FAIL_AT="$2" FAIL_N="$3" PATH="$W/bin:$PATH" bash -c 'set -euo pipefail; . "$W/fn.sh"; retry3 '"$1"' || exit $?; echo 走到后面' > "$W/out" 2>&1; rc=$?
  calls="$(tr '\n' ' ' < "$W/calls")"; sleeps="$(tr '\n' ' ' < "$W/sleeps")"
}
run _apt_deps install 0
[[ $rc == 0 && "$calls" == "update install " && -z "$sleeps" ]] && ok "一次就成: 只跑一遍, 不等" || bad "一次就成 rc=$rc calls=$calls sleeps=$sleeps"
run _apt_deps install 1
[[ $rc == 0 && "$calls" == "update install update install " && "$sleeps" == "5 " ]] && ok "第一次给坏包: 等 5 秒, 连索引一起重来, 装成" || bad "坏一次 rc=$rc calls=$calls sleeps=$sleeps"
grep -q '第 1 次, 退出码 100' "$W/out" && ok "说得出是第几次、退出码多少" || bad "没有说明重试: $(cat "$W/out")"
grep -q 'unexpected size' "$W/out" && ok "apt 自己的报错仍看得到" || bad "apt 的报错被吞了"
run _apt_deps install 2
[[ $rc == 0 && "$sleeps" == "5 10 " ]] && ok "坏两次: 第三次装成" || bad "坏两次 rc=$rc sleeps=$sleeps"
run _apt_deps install 99
[[ $rc == 100 && "$calls" == "update install update install update install " && "$sleeps" == "5 10 " ]] && ok "一直坏: 试满 3 次就停, 带出 apt 的退出码" || bad "一直坏 rc=$rc calls=$calls sleeps=$sleeps"
grep -q 走到后面 "$W/out" && bad "没装成还往下走了" || ok "没装成不会往下走"
run _apt_deps update 1
[[ $rc == 0 && "$calls" == "update update install " ]] && ok "更新索引失败: 不拿旧索引去装, 重来" || bad "索引失败 rc=$rc calls=$calls"
run _apt_git install 1
[[ $rc == 0 && "$calls" == "update install update install " ]] && ok "自举装 git 同样会重试" || bad "git rc=$rc calls=$calls"
left="$(grep -nE '^[^#]*apt-get (update|install)' "$ROOT/install.sh" | grep -vE '_apt_git\(\)|^[0-9]+:  apt-get (update -qq \|\| return|install -y -qq curl )|python3|sudo apt-get|update -qq >/dev/null 2>&1 \|\| true')"
[[ -z "$left" ]] && ok "install.sh 里没有绕开重试的裸装包(装 python3 那处自己有兜底与说明)" || bad "这些行没走重试: $left"
echo "────────────────────────────────────────"
echo "通过 $pass, 失败 $nfail"
[[ "$nfail" == 0 ]]
