# -*- coding: utf-8 -*-
"""diff_snapshots 回归测试（不启动 GUI，不写历史数据）。

运行：python _test_diff.py
"""

import main


def f(hash_value="h1", size=100, mtime=1000.0, ctime=None):
    """构造一个文件条目。"""
    entry = {"type": "file", "size": size, "mtime": mtime,
             "sha256": hash_value}
    if ctime is not None:
        entry["ctime"] = ctime
    return entry


def d():
    """构造一个目录条目。"""
    return {"type": "dir"}


def rels(pairs):
    return sorted(rel for rel, _ in pairs)


def norm_renamed(renamed):
    # 四元组 (old, new, kind, content_changed)
    return sorted((old, new, kind, changed) for old, new, kind, changed in renamed)


def check(name, history, current, expect):
    result = main.diff_snapshots(history, current)
    actual = {
        "added": rels(result["added"]),
        "removed": rels(result["removed"]),
        "modified": sorted(result["modified"]),
        "renamed": norm_renamed(result["renamed"]),
    }
    ok = actual == expect
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    if not ok:
        print("  预期:", expect)
        print("  实际:", actual)
    return ok


all_ok = True

# 1. 单个文件重命名
all_ok &= check(
    "文件重命名",
    {"a.txt": f("AAA")},
    {"b.txt": f("AAA")},
    {"added": [], "removed": [], "modified": [],
     "renamed": [("a.txt", "b.txt", "file", False)]},
)

# 2. 文件移动到新建子目录（目录本身算新增）
all_ok &= check(
    "文件移动到新子目录",
    {"a.txt": f("BBB")},
    {"sub": d(), "sub/a.txt": f("BBB")},
    {"added": ["sub"], "removed": [], "modified": [],
     "renamed": [("a.txt", "sub/a.txt", "file", False)]},
)

# 3. 整个文件夹改名（文件全配对 + 目录推断）
all_ok &= check(
    "整个文件夹改名",
    {"Old": d(), "Old/a.txt": f("C1"), "Old/b.txt": f("C2")},
    {"New": d(), "New/a.txt": f("C1"), "New/b.txt": f("C2")},
    {"added": [], "removed": [], "modified": [],
     "renamed": [("Old", "New", "dir", False),
                 ("Old/a.txt", "New/a.txt", "file", False),
                 ("Old/b.txt", "New/b.txt", "file", False)]},
)

# 4. 文件夹移动到另一个父目录
all_ok &= check(
    "文件夹移动到新父目录",
    {"Proj": d(), "Proj/src": d(), "Proj/src/x.py": f("D1")},
    {"Work": d(), "Work/Proj": d(), "Work/Proj/src": d(),
     "Work/Proj/src/x.py": f("D1")},
    {"added": ["Work"], "removed": [], "modified": [],
     "renamed": [("Proj", "Work/Proj", "dir", False),
                 ("Proj/src", "Work/Proj/src", "dir", False),
                 ("Proj/src/x.py", "Work/Proj/src/x.py", "file", False)]},
)

# 5. 同路径内容修改
all_ok &= check(
    "同路径内容修改",
    {"a.txt": f("OLD")},
    {"a.txt": f("NEW")},
    {"added": [], "removed": [], "modified": ["a.txt"], "renamed": []},
)

# 6. 仅修改时间变化（内容哈希相同）不应报修改
all_ok &= check(
    "仅时间戳变化不报修改",
    {"a.txt": f("SAME", mtime=1000.0)},
    {"a.txt": f("SAME", mtime=2000.0)},
    {"added": [], "removed": [], "modified": [], "renamed": []},
)

# 7. 纯新增与纯删除
all_ok &= check(
    "纯新增与纯删除",
    {"gone.txt": f("G")},
    {"brandnew.txt": f("N")},
    {"added": ["brandnew.txt"], "removed": ["gone.txt"],
     "modified": [], "renamed": []},
)

# 8. 旧版快照无哈希：回退 size+mtime 配对
all_ok &= check(
    "旧版无哈希快照回退配对",
    {"old.bin": {"size": 4096, "mtime": 12345.678}},
    {"new.bin": {"type": "file", "size": 4096,
                 "mtime": 12345.678, "sha256": ""}},
    {"added": [], "removed": [], "modified": [],
     "renamed": [("old.bin", "new.bin", "file", False)]},
)

# 9. 多个内容相同的文件一对一配对（避免一对多误配）
all_ok &= check(
    "重复内容一对一配对",
    {"a1.txt": f("SAME"), "a2.txt": f("SAME")},
    {"b1.txt": f("SAME"), "b2.txt": f("SAME"), "b3.txt": f("SAME")},
    {"added": ["b3.txt"], "removed": [], "modified": [],
     "renamed": [("a1.txt", "b1.txt", "file", False),
                 ("a2.txt", "b2.txt", "file", False)]},
)

# 10. 混合场景：重命名 + 真新增 + 真删除 + 内容修改
all_ok &= check(
    "混合场景",
    {"keep.txt": f("K0"), "renamed.txt": f("R"), "deleted.txt": f("DEL"),
     "EmptyDir": d()},
    {"keep.txt": f("K1"), "moved.txt": f("R"), "fresh.txt": f("FRESH")},
    {"added": ["fresh.txt"], "removed": ["EmptyDir", "deleted.txt"],
     "modified": ["keep.txt"],
     "renamed": [("renamed.txt", "moved.txt", "file", False)]},
)

# 11. 改名并编辑内容：ctime 相同、哈希不同 → 应识别为重命名(内容已变)
all_ok &= check(
    "改名并编辑内容(ctime 相同)",
    {"old.txt": f("OLDHASH", size=0, mtime=1000.0, ctime=900.0)},
    {"new.txt": f("NEWHASH", size=5, mtime=2000.0, ctime=900.0)},
    {"added": [], "removed": [], "modified": [],
     "renamed": [("old.txt", "new.txt", "file", True)]},
)

# 12. 老快照兼容：旧记录无 ctime，旧 mtime ≈ 新 ctime
all_ok &= check(
    "老快照改名并编辑(mtime≈ctime)",
    {"old.txt": {"type": "file", "size": 0, "mtime": 1000.0,
                 "sha256": "OLDHASH"}},
    {"new.txt": f("NEWHASH", size=5, mtime=2000.0, ctime=1000.5)},
    {"added": [], "removed": [], "modified": [],
     "renamed": [("old.txt", "new.txt", "file", True)]},
)

# 13. 空文件夹移动：目录名相同、位置不同，无文件可供投票
all_ok &= check(
    "空文件夹移动(按同名目录配对)",
    {"Empty": d(), "Empty/sub": d()},
    {"Parent": d(), "Parent/Empty": d(), "Parent/Empty/sub": d()},
    {"added": ["Parent"], "removed": [], "modified": [],
     "renamed": [("Empty", "Parent/Empty", "dir", False),
                 ("Empty/sub", "Parent/Empty/sub", "dir", False)]},
)

# 14. 目录条目不应参与内容配对
all_ok &= check(
    "目录不参与哈希配对",
    {"folderA": d()},
    {"folderB": d()},
    {"added": ["folderB"], "removed": ["folderA"],
     "modified": [], "renamed": []},
)

# 15. 删掉一个空文件、再新建一个空文件 —— 必须报「减少 + 新增」，不是重命名
#     所有空文件的 SHA-256 都是同一个值，不能被当成同一文件的证据。
EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
all_ok &= check(
    "空文件删除+新建不误判为重命名",
    {"新建 文本文档.txt": f(EMPTY, size=0, mtime=1000.0, ctime=900.0)},
    {"1.txt": f(EMPTY, size=0, mtime=2000.0, ctime=1900.0)},
    {"added": ["1.txt"], "removed": ["新建 文本文档.txt"],
     "modified": [], "renamed": []},
)

# 16. 删掉一个有内容的文件、再新建一个内容完全相同的文件 —— 同样是增删
#     两个文件的创建时间不同，说明是不同时刻诞生的两个文件。
all_ok &= check(
    "内容相同但创建时间不同的增删不误判",
    {"a.txt": f("SAME", size=100, mtime=1000.0, ctime=900.0)},
    {"b.txt": f("SAME", size=100, mtime=2000.0, ctime=1900.0)},
    {"added": ["b.txt"], "removed": ["a.txt"], "modified": [], "renamed": []},
)

# 17. 同盘改名（内容不变）：ctime 被保留 → 可靠识别为重命名
all_ok &= check(
    "同盘改名(ctime 保留)识别为重命名",
    {"a.txt": f("SAME", size=100, mtime=1000.0, ctime=900.0)},
    {"b.txt": f("SAME", size=100, mtime=1000.0, ctime=900.0)},
    {"added": [], "removed": [], "modified": [],
     "renamed": [("a.txt", "b.txt", "file", False)]},
)

# 18. 跨盘移动（内容相同、文件名相同、ctime 变了）→ 仍识别为移动
all_ok &= check(
    "跨盘移动(同名同内容)识别为移动",
    {"x.txt": f("SAME", size=100, mtime=1000.0, ctime=900.0)},
    {"sub": d(), "sub/x.txt": f("SAME", size=100, mtime=2000.0, ctime=1900.0)},
    {"added": ["sub"], "removed": [], "modified": [],
     "renamed": [("x.txt", "sub/x.txt", "file", False)]},
)

print("\n结论：" + ("全部通过 ✅" if all_ok else "存在失败 ❌"))
raise SystemExit(0 if all_ok else 1)
