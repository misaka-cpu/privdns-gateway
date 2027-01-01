#!/usr/bin/env python3
"""反例检查(tests/negctl)的锚点还对得上现在的代码吗。

tests/negctl 按惯例是本地手动跑的, CI 不跑。它们靠"在产品代码里找到这一段、改坏它"工作; 代码一搬家或改了
措辞, 锚点就打空, 那一格从此什么也没验, 而 CI 照样全绿(2027-01 一次普查出 11 处, 有的空了一个多月)。
这里只数锚点命中几次, 不跑那些检查, 一秒以内跑完。

只认一种写法: (标签, 文件, [(锚点, 替换, 次数)…], …)。别的写法不在这里管, 也不假装管了 —— 认得的支数少了会报红。
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES, ANCHORS = 12, 130            # 认得的支数 / 锚点数的下限: 写法一变就认不出来, 那时不能算通过


def scan(path, root):
    """→ [(标签, 文件, 锚点, 命中, 应为)]"""
    tree, env, rows = ast.parse(path.read_text(encoding="utf-8")), {}, []

    def val(n):
        if isinstance(n, ast.Name):
            return env.get(n.id)
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            a, b = val(n.left), val(n.right)
            return a + b if isinstance(a, str) and isinstance(b, str) else None
        try:
            return ast.literal_eval(n)
        except (ValueError, TypeError, SyntaxError):
            return None

    for s in tree.body:
        if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
            v = val(s.value)
            if isinstance(v, str):
                env[s.targets[0].id] = v
    for t in ast.walk(tree):
        if not (isinstance(t, ast.Tuple) and len(t.elts) >= 3):
            continue
        rel = next((x for x in map(val, t.elts) if isinstance(x, str) and "/" in x and "\n" not in x and len(x) < 100
                    and (root / x).is_file()), None)
        for e in (x for lst in t.elts if rel and isinstance(lst, ast.List) for x in lst.elts):
            if isinstance(e, ast.Tuple) and len(e.elts) >= 2 and isinstance(val(e.elts[0]), str) and val(e.elts[0]):
                want = val(e.elts[2]) if len(e.elts) > 2 else None
                got = (root / rel).read_text(encoding="utf-8").count(val(e.elts[0]))
                rows.append((str(val(t.elts[0])), rel, val(e.elts[0]), got, want if isinstance(want, int) else None))
    return rows


def main():
    files = total = 0
    dead = []
    for p in sorted((ROOT / "tests/negctl").glob("*.py")):
        rows = scan(p, ROOT)
        files += bool(rows)
        total += len(rows)
        dead += [(p.name,) + r for r in rows if (r[3] != r[4] if r[4] is not None else r[3] == 0)]
    for name, label, rel, anchor, got, want in dead:
        print("[FAIL] %s %s: 在 %s 里命中 %d 次(应为 %s): %r" % (name, label, rel, got, want or "至少 1", anchor[:80]))
    if files < FILES or total < ANCHORS:
        print("[FAIL] 只认出 %d 支 / %d 个锚点(至少要有 %d / %d) —— 写法变了?" % (files, total, FILES, ANCHORS))
        return 1
    print("test-negctl-anchors.py: %d 支, %d 个锚点, 失效 %d" % (files, total, len(dead)))
    return 1 if dead else 0


if __name__ == "__main__":
    sys.exit(main())
