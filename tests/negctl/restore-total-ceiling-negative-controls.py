#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ─────────────────────────────────────────────────────────────────────────────
# 恢复总量天花板那组判据的负控: 每条**就地撤掉一处防线**, 跑对应判据, 要求它转红,
# 然后逐字节还原。0 条转红一律判无效 —— 那说明没有任何判据在盯着它。
#
# 为什么专门给这组判据配负控:
#   判据原来长这样 —— 被测代码在 reload_limits() 里采一次可用空间, 测试过一会儿自己再采
#   一次, 两边同一个公式 max(64MB, free/2), 比大小。两次采样之间盘上掉一个 4KiB 块, 上限
#   就比天花板高出半个块, 假红(线上见过差 2048 字节)。修法是把可用空间钉死(打 stdlib 的
#   shutil.disk_usage, 生产代码一行没改), 于是天花板能按等号验。
#   把"不等式 + 实时采样"换成"等号 + 钉死读数", 听着像把判据放松了 —— 没有。这个文件就是
#   来证明它更紧: 下面每一条都是真把防线拆了, 每一条都得转红。
#
# 规矩(踩出来的):
#   · 改哪个文件, 哪个文件就必须在 TOUCHED 里。不在名单 = 不备份 = 跑完不还原。
#   · 不用 git reset/checkout/clean 还原 —— 那会连带冲掉别的改动。备份 + sha256 核对。
#   · 语法错、测试崩溃不算红灯, harness 自己判掉。
# ─────────────────────────────────────────────────────────────────────────────
import hashlib
import io
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import tmpguard          # 一次性临时目录: 建了就登记, 退出即清(PDG_KEEP_TMP=1 留现场)

BAK = tmpguard.mkdtemp(prefix="negctl-ceiling.")

TOUCHED = [
    "deploy/bot/cfgrestore.py",
]
SHA = {}
for f in TOUCHED:
    src = os.path.join(ROOT, f)
    shutil.copyfile(src, os.path.join(BAK, f.replace("/", "__")))
    SHA[f] = hashlib.sha256(open(src, "rb").read()).hexdigest()


def restore():
    for f in TOUCHED:
        shutil.copyfile(os.path.join(BAK, f.replace("/", "__")), os.path.join(ROOT, f))
        got = hashlib.sha256(open(os.path.join(ROOT, f), "rb").read()).hexdigest()
        if got != SHA[f]:
            print("!! 还原校验失败: %s" % f)
            sys.exit(9)


def read(f):
    return io.open(os.path.join(ROOT, f), encoding="utf-8").read()


def write(f, s):
    io.open(os.path.join(ROOT, f), "w", encoding="utf-8").write(s)


def sub(s, old, new, why):
    n = s.count(old)
    if n != 1:
        raise AssertionError("锚点命中 %d 次(应为 1): %s" % (n, why))
    return s.replace(old, new, 1)


RESULTS = []
ONLY = {int(a) for a in sys.argv[1:] if a.isdigit()}


def syntax_ok():
    bad = []
    for f in TOUCHED:
        p = os.path.join(ROOT, f)
        r = subprocess.run([sys.executable, "-m", "py_compile", p], capture_output=True)
        if r.returncode != 0:
            bad.append(f)
    return bad


def run_test(rel, timeout=600):
    e = dict(os.environ); e["PDG_TEST_STRICT"] = "1"
    try:
        p = subprocess.run([sys.executable, rel], cwd=ROOT, capture_output=True,
                           text=True, timeout=timeout, env=e)
    except subprocess.TimeoutExpired:
        return 0, "超时"
    out = p.stdout + p.stderr
    red = sum(1 for l in out.splitlines() if l.startswith("[FAIL"))
    if "Traceback" in out or "SyntaxError" in out:
        return red, "抛异常"
    if red == 0 and p.returncode != 0:
        red = 1
    return red, ""


def nc(num, title, breaker, gates):
    if ONLY and num not in ONLY:
        return
    print("\n═══ NC%02d: %s ═══" % (num, title))
    try:
        breaker()
    except AssertionError as e:
        print("  [无效] 改坏器锚点没命中: %s" % e)
        RESULTS.append((num, title, None, "锚点没命中")); restore(); return
    print("  锚点已命中并改写")
    bad = syntax_ok()
    if bad:
        print("  [无效] 改坏后代码不合法(%s)" % ",".join(bad))
        RESULTS.append((num, title, None, "改坏器把代码弄成语法错")); restore(); return
    total, detail = 0, []
    for g in gates:
        r, note = run_test(g)
        total += r
        detail.append("%s:%d%s" % (os.path.basename(g), r, ("/" + note) if note else ""))
    if total > 0:
        print("  ✅ 转红 %d 条  (%s)" % (total, " ".join(detail)))
        RESULTS.append((num, title, total, " ".join(detail)))
    else:
        print("  ❌ 0 条转红 —— 无效负控(没有判据盯着它)")
        RESULTS.append((num, title, 0, " ".join(detail)))
    restore()


TAR = ["tests/test-restore-tar-safety.py"]


# ══ 1. 直接把天花板拆掉: PDG_RESTORE_MAX_TOTAL_BYTES 想写多大写多大 ═══════════
def b1():
    s = read("deploy/bot/cfgrestore.py")
    s = sub(s, "1024 * 1024, _total_ceiling())", "1024 * 1024, 10 ** 18)",
            "总量限额的上界(_limit 的 hi)")
    write("deploy/bot/cfgrestore.py", s)


nc(1, "天花板拆掉(总量上限想调多高调多高 = 压缩炸弹防线关闭)", b1, TAR)


# ══ 2. 天花板拍成常数: 不再跟着盘走 ═════════════════════════════════════════
# 盘大的机器调不上去(超大备份还得改代码), 盘小的机器却能配到 2GiB 把根分区写满 —— 正是
# _total_ceiling 的 docstring 说不要的那两头。
def b2():
    s = read("deploy/bot/cfgrestore.py")
    s = sub(s, """    free = _fs_free(_rs_dir())
    if not free:
        return 2 * 1024 * 1024 * 1024
    return max(64 * 1024 * 1024, free // 2)""",
            "    return 2 * 1024 * 1024 * 1024",
            "天花板的磁盘比例算法")
    write("deploy/bot/cfgrestore.py", s)


nc(2, "天花板拍成 2GiB 常数(盘大调不上去, 盘小照样写满)", b2, TAR)


# ══ 3. 问错文件系统: 拿根分区的余量去限 rs 目录的写入量 ══════════════════════
# 数值上仍是"可用的一半", 只是问的不是恢复目标那块盘。rs 目录单独挂盘时, 这条等于没限。
def b3():
    s = read("deploy/bot/cfgrestore.py")
    s = sub(s, "free = _fs_free(_rs_dir())", 'free = _fs_free("/")',
            "天花板采样的文件系统")
    write("deploy/bot/cfgrestore.py", s)


nc(3, "天花板问错文件系统(rs 单独挂盘时等于没限)", b3, TAR)


# ══ 4. 半个盘变整个盘 ═══════════════════════════════════════════════════════
# 仍然"跟着盘走", 但恢复一个包就能把盘正好写满 —— 留的余量没了。
def b4():
    s = read("deploy/bot/cfgrestore.py")
    s = sub(s, "return max(64 * 1024 * 1024, free // 2)",
            "return max(64 * 1024 * 1024, free)", "天花板留的余量(可用空间的一半)")
    write("deploy/bot/cfgrestore.py", s)


nc(4, "天花板从半个盘放到整个盘(恢复一次正好写满)", b4, TAR)


# ══ 5. 读不到磁盘信息时借机放开 ═════════════════════════════════════════════
# 容器里的怪文件系统问不出 disk_usage → 退回保守常数, 不能变成"那就不限了"。
def b5():
    s = read("deploy/bot/cfgrestore.py")
    s = sub(s, """    if not free:
        return 2 * 1024 * 1024 * 1024""",
            """    if not free:
        return 10 ** 18""", "问不到磁盘信息时的保守退路")
    write("deploy/bot/cfgrestore.py", s)


nc(5, "问不到磁盘信息就放开限制(容器里等于没防线)", b5, TAR)


# ── 汇总 ────────────────────────────────────────────────────────────────────
print("\n" + "═" * 78)
invalid = [r for r in RESULTS if r[2] == 0]
for num, title, red, detail in RESULTS:
    mark = "✅" if red else "❌"
    print("  %s NC%02d %-46s %s" % (mark, num, title[:46], detail))
print("═" * 78)
for f in TOUCHED:
    got = hashlib.sha256(open(os.path.join(ROOT, f), "rb").read()).hexdigest()
    print("还原核对 %s: %s" % (f, "一致" if got == SHA[f] else "**不一致**"))
if invalid:
    print("\n%d 条无效负控 —— 判据没有牙齿" % len(invalid))
    sys.exit(1)
print("\n%d 条全部转红: 天花板判据有牙齿(钉死可用空间没有把它放松)" % len(RESULTS))
