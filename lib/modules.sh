#!/usr/bin/env bash
# shellcheck shell=bash
# shellcheck disable=SC2034  # 本文件供 source, 常量在 install.sh / pdg / 测试里用(同 lib/versions.sh)
# ─────────────────────────────────────────────────────────────────────────────
# 运行模块的**单一事实源**: 装到 /opt/pdg-bot 的那一份 Python 代码到底有哪些。
#
# 为什么要有这个文件: 全新安装(install.sh)与升级(pdg update)原本各自维护一份清单, 而救援
# 平面的模块又散在 deploy/bot 与 deploy/rescue 两个目录。少装一个的后果不是报错 —— 是**整块
# 能力静默降级**: 救援页把「恢复受管配置」「紧急默认出口」标成"旧核心不支持", 而用户此刻正
# 指望它们把机器捞回来。这类缺口只有"两条路读同一份清单"才堵得住。
#
# 清单是从**真实入口**算传递闭包得出的, 不是照抄测试:
#   · 救援服务入口 deploy/rescue/rescue.py —— 注意它经 `_mod("x", API)` **动态导入**
#     cfgrestore / breakglass / pdgtx / emergency, 纯静态扫描看不见(emergency 就是这么漏掉过);
#   · 另外两个入口 breakglass.py 与 rescue_cred.py;
#   · pdg.sh 里 `_pdg_module <name>.py` 引用的模块(cidrgen / rescue_nft / pdgtx …)。
# tests/test-install-closure.py 会重新算一遍闭包与本表比对 —— 表漏了它就红。
#
# 格式: 每行 "<仓库内相对路径> <安装后的文件名> <mode>"。装的是**普通文件**, 绝不是指向
# 仓库的软链 —— 仓库可能被删、被移走、或停在另一个 tag 上, 那时软链指向的东西不再是这一版。
# ─────────────────────────────────────────────────────────────────────────────

PDG_RUNTIME_DIR="${PDG_RUNTIME_DIR:-/opt/pdg-bot}"

# dotwitness.py: linkstat 要经它的 read_evidence() 取 DoT 证据(证据校验器只能有一份,
# 不许把那套 owner/mode/schema 判定抄进 linkstat)。纯标准库单文件, 两个平台都装。
# 与它配套的 pdg-dotwitness.service 由 install.sh 单独安装并 enable --now(起不来就 die),
# 不走这张模块清单 —— 这里只管**文件**, 不管 unit。
# 注意这个清单是**逐行拆三元组的裸字符串**, 里面不能写注释(写了会被当成一行数据,
# 于是"源路径 #  不存在""mode 非法"一起报出来)。说明一律放在这上面。
#
# 平台无关的项目静态文件。三方共用这一份: install.sh 装、`pdg update` 同步、uninstall 删。
# 每行是 `源路径 目标名 mode` —— 必须能表达**改名**(deploy/bot/pdg-bot.py → bot.py)与
# **不同源目录**(deploy/bot/ 与 deploy/ios/), 只登记 basename 靠调用方猜目录是不行的。
PDG_RUNTIME_MODULES="deploy/bot/pdgtx.py pdgtx.py 755
deploy/bot/checks.py checks.py 755
deploy/bot/doctor.py doctor.py 755
deploy/bot/report.py report.py 755
deploy/bot/nftscan.py nftscan.py 755
deploy/bot/nftlive.py nftlive.py 755
deploy/bot/adblock.py adblock.py 755
deploy/bot/linkstat.py linkstat.py 755
deploy/bot/linksess.py linksess.py 755
deploy/bot/dotwitness.py dotwitness.py 755
deploy/bot/probe81.py probe81.py 755
deploy/bot/nftmerge.py nftmerge.py 755
deploy/bot/sb2mihomo.py sb2mihomo.py 755
deploy/bot/mihomorender.py mihomorender.py 755
deploy/bot/cfgrestore.py cfgrestore.py 755
deploy/bot/emergency.py emergency.py 755
deploy/bot/cidrgen.py cidrgen.py 755
deploy/bot/lanroute.py lanroute.py 755
deploy/bot/lanpanel.py lanpanel.py 755
deploy/bot/rescue_const.py rescue_const.py 755
deploy/bot/rescue_nft.py rescue_nft.py 755
deploy/rescue/rescue.py rescue.py 755
deploy/rescue/rescue_cred.py rescue_cred.py 755
deploy/rescue/breakglass.py breakglass.py 755
lib/rescue.sh rescue.sh 644
lib/pdg/adblock.sh pdg-adblock.sh 644
lib/pdg/lan.sh pdg-lan.sh 644
lib/pdg/rescue.sh pdg-rescue.sh 644
lib/pdg/ios.sh pdg-ios.sh 644
lib/pdg/kernel.sh pdg-kernel.sh 644
deploy/bot/pdg-bot.py bot.py 755
deploy/bot/parse-geosite.py parse-geosite.py 755
deploy/bot/update-rules.sh update-rules.sh 755
deploy/bot/scheduled-update.sh scheduled-update.sh 755
deploy/bot/healthcheck.py healthcheck.py 755
deploy/bot/kernelfollow.py kernelfollow.py 755
deploy/bot/unlocktest.py unlocktest.py 755
deploy/bot/installset.py installset.py 755"
# installset.py: 安装清单的写与核对(lib/installset.sh 定全集), doctor 的「安装清单」一项 import 它。
# pdg-adblock.sh / pdg-lan.sh / pdg-rescue.sh / pdg-ios.sh / pdg-kernel.sh 那五行: pdg.sh 拆出去的段(建议 4; adblock、内网面板 lan、救援平面 rescue、iOS 描述文件 ios、
# 内核跟随 kernel)。已安装的 /usr/local/bin/pdg 启动时从
# /opt/pdg-bot/pdg-<段>.sh 载入各段(入口里的 _pdg_part); 644, 只被 source, 从不单独执行。
# ios 段只在 iOS 上用, 也登记在这份通用清单里: 入口启动时不分平台载入所有段, pdg_entry_parts 也只认这份清单;
# 放进下面 iOS 专属的清单, Android 上的 pdg 就会因缺段整个停下。
# rescue.sh 那行不是 Python: rescue_const 解析的常量单一事实源。装一份副本, 于是仓库不在时
# 也读得到(它按 /opt/pdg-bot/rescue.sh → 仓库 lib/rescue.sh 的顺序找)。
#
# 末尾五项以前是 install.sh 里各写一行 `install -m755 …` 装的, 不在任何清单里。后果很实在:
# `pdg update` 从来不同步它们 —— Bot 本体、健康检查、规则更新脚本永远停在装机那一版;
# 卸载也不删, `.200` 上卸完还剩十来个项目程序文件。

# iOS 专属组件。它们是**平台相关**的静态文件: Android 机器上根本不装, 所以不能并进上面那份
# —— 并了之后 Android 装机会多出 MITM 与 :81 探测, 卸载又会去找一批本就不存在的文件。
# 格式完全一致, 同样表达改名与跨目录:
#   deploy/ios/pdg-dot-ondemand.mobileconfig.tmpl → /opt/pdg-bot/pdg-dot.mobileconfig.tmpl
PDG_IOS_MODULES="deploy/bot/iosprofile.py iosprofile.py 755
deploy/bot/iosstate.py iosstate.py 755
deploy/bot/mitm_ca.py mitm_ca.py 755
deploy/ios/pdg-dot-ondemand.mobileconfig.tmpl pdg-dot.mobileconfig.tmpl 644"

# 早期版本装过、现在不再安装的运行文件(只有目标名, 没有源)。卸载要一并收走 —— 老机器上
# 留着一份不再被任何东西调用的旧脚本, 既误导人, 也让"卸载干净了吗"这个问题没有确定答案。
# nftpurge.py: 卸载改成直接从仓库跑它之后就不再往 /opt/pdg-bot 装, `.200` 上那份是旧版遗留。
# mitm_server.py / mitm_wloc.py: WLOC 位置改写连同它专属的 MITM 执行能力已退役 —— 新装不装,
# 但老机器上那两份还躺着。它们是**能跑起来的东西**(一个 HTTP 代理宿主加一个 gs-loc 改写
# 插件), 留着就留了一条把能力接回来的路: 手工 `python3 mitm_server.py 7894` 就够了。
PDG_LEGACY_MODULES="nftpurge.py
mitm_server.py
mitm_wloc.py"

# 逐行输出清单(供 bash 侧遍历)
pdg_runtime_modules(){ printf '%s\n' "$PDG_RUNTIME_MODULES"; }

# 某平台下的静态文件全集 = 通用清单 + 该平台专属清单。$1=平台(ios / android / 空)。
# install、`pdg update`、uninstall 三方都从这里取, 于是"装了什么、同步什么、删什么"
# 不可能再对不上 —— 这正是本轮之前那 11 个文件漏掉的原因: 它们只在 install.sh 里各写一行。
pdg_platform_modules(){
  printf '%s\n' "$PDG_RUNTIME_MODULES"
  [[ "${1:-}" == ios ]] && printf '%s\n' "$PDG_IOS_MODULES"
  return 0
}

# 旧版遗留的运行文件目标名(逐行)。
pdg_legacy_modules(){ printf '%s\n' "$PDG_LEGACY_MODULES"; }

# 入口 /usr/local/bin/pdg 拆出去的段(建议 4)的目标名, 逐行: 通用清单里源路径在 lib/pdg/ 下的那几行。
# 段是入口的一部分, 跟入口同进同出。入口在分派子命令之前就载入段, 缺一段整个 pdg 都跑不起来;
# 所以非 purge 卸载留下入口, 也就得留下段 —— v1.14.0 的非 purge 卸载删了段, 之后
# `pdg uninstall --purge` 停在缺段提示上, 什么都没卸。--purge 删整个 /opt/pdg-bot 时它们跟入口一起走。
# 从上面那份清单算, 不另抄名单: 新拆一段只要在清单里登记一行。
pdg_entry_parts(){
  local src name _
  while read -r src name _; do
    [[ -n "$name" && "$src" == lib/pdg/* ]] && printf '%s\n' "$name"
  done <<< "$PDG_RUNTIME_MODULES"
  return 0
}

# 把清单里的模块装到目标目录。$1=仓库根, $2=目标目录(默认 /opt/pdg-bot)。
# 任一项失败即返回非 0 —— 调用方据此走各自的回滚, 绝不留新旧混装。
# $3=平台(默认取 $PDG_PLATFORM)。install 与 update 传同一个值, 于是同步范围必然一致。
# 部署**之前**先把整份清单校验一遍。原先只判"源文件存在" —— 一份写坏的清单会被照单执行:
# 两个源映射到同一个目标名(后者静默覆盖前者, 而谁赢取决于清单顺序);
# mode 写成 7777 之类的非法值(install 会失败, 但那时前面的文件已经落地了);
# 目标名带 `../`(install -m755 src "$dest/../../etc/passwd" 会真的写出去)。
# 全部在动手前判掉, 一条不合格就整份拒绝 —— 半装比不装更糟。
pdg_validate_modules(){
  local plat="${1:-}" repo="${2:-}" src name mode seen="" why=""
  while read -r src name mode; do
    [[ -n "$src" ]] || continue
    [[ "$src" == *".."* || "$src" == /* ]] && { why="源路径逃出仓库: $src"; break; }
    [[ "$name" == *"/"* || "$name" == *".."* ]] && { why="目标名不是单个文件名: $name"; break; }
    [[ "$mode" =~ ^[0-7]{3}$ ]] || { why="mode 非法(只接受三位八进制): $name=$mode"; break; }
    case " $seen " in *" $name "*) why="目标名重复: $name"; break;; esac
    seen="$seen $name"
    [[ -z "$repo" || -f "$repo/$src" ]] || { why="运行模块缺失: $src"; break; }
  done < <(pdg_platform_modules "$plat")
  [[ -z "$why" ]] && return 0
  echo "运行模块清单不合法: $why" >&2
  return 1
}

# 事前记录: 写任何文件之前, 先记下这次要写哪些运行模块、每个写之前在不在、写进去的是什么
# (deploy/bot/installset.py record, 落在 /var/lib/privdns-gateway/install/txn/)。
# 回滚是 tar 覆盖写, 快照之后才出现的文件它从来不删; 有了这份记录, 本版以后的回滚、下一次成功的
# 升级与卸载才认得出"这是那次新放的、而且没人动过", 把它撤掉。
# 为什么放在这里: 从旧版升上来时, cmd_update 是**旧版**代码, 但它 source 的是新版这份文件、
# 调的是新版这个函数 —— 这是旧版主导的升级里新版最早能插手的地方。
# 只给真正的运行模块目录记(测试里把模块装到临时目录时不记, 免得往宿主写)。
# 记不下来不挡安装: 那只是失去"回滚时撤掉新增模块"这一项, 说一句就继续。
_pdg_modules_record(){
  local repo="$1" dest="$2" plat="$3" py="$1/deploy/bot/installset.py" src name mode
  # 数组名要独一份: ShellCheck 查 pdg.sh 时会把这个文件一起读进来, 别处有当字符串用的 `dir`(SC2178 / SC2128)。
  local -a _pmr_dir=()
  [[ -f "$py" ]] || return 0
  [[ "$dest" == "${PDG_RUNTIME_DIR:-/opt/pdg-bot}" ]] || return 0
  [[ "$dest" == /opt/pdg-bot || -n "${PDG_INSTALLSET_DIR:-}" ]] || return 0
  [[ -n "${PDG_INSTALLSET_DIR:-}" ]] && _pmr_dir=(--dir "$PDG_INSTALLSET_DIR")
  # 循环体用 if 而不是 `[[ ]] && printf`: 后者在空行上返回 1, pipefail 下会让整条记录被判失败。
  while read -r src name mode; do
    if [[ -n "$src" ]]; then printf '%s %s %s\n' "$src" "$dest/$name" "$mode"; fi
  done < <(pdg_platform_modules "$plat") \
    | python3 -I "$py" record --repo "$repo" --pid "$$" "${_pmr_dir[@]}"
}

pdg_install_runtime_modules(){
  local repo="$1" dest="${2:-$PDG_RUNTIME_DIR}" plat="${3:-${PDG_PLATFORM:-}}" src name mode
  pdg_validate_modules "$plat" "$repo" || return 1
  install -d -m755 "$dest" || return 1
  _pdg_modules_record "$repo" "$dest" "$plat" \
    || echo "⚠️ 没记下这次要装哪些运行模块(之后回滚不会撤掉这次新增的模块)" >&2
  while read -r src name mode; do
    [[ -n "$src" ]] || continue
    [[ -f "$repo/$src" ]] || { echo "运行模块缺失: $src" >&2; return 1; }
    # `install` 是覆盖写, 不是"存在就跳过" —— 升级必须真的换掉旧版文件。
    install -m"$mode" "$repo/$src" "$dest/$name" || return 1
  done < <(pdg_platform_modules "$plat")
  # 换掉 .py 之后必须让旧字节码失效, 否则同一秒内改动可能仍读到陈旧 .pyc。
  rm -rf "$dest/__pycache__" 2>/dev/null || true
  return 0
}
