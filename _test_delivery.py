# -*- coding: utf-8 -*-
"""v1.8 变更包与导出测试（不启动 GUI，不碰用户历史数据）。

运行：python _test_delivery.py
"""

import csv
import json
import os
import tempfile

import main

base = tempfile.mkdtemp(prefix="fd_delivery_test_")
source = os.path.join(base, "source")
target = os.path.join(base, "target")
os.makedirs(source)


def write_source(rel, data):
    path = os.path.join(source, rel.replace("/", os.sep))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def meta(rel, kind="file"):
    path = os.path.join(source, rel.replace("/", os.sep))
    size = os.path.getsize(path) if kind == "file" else 0
    return {"type": kind, "size": size, "mtime": 100.0, "ctime": 50.0,
            "sha256": "HASH-" + rel, "hash_kind": "full"}


write_source("new/sub/a.txt", b"new-file")
write_source("mod.txt", b"modified-content")
write_source("moved/new.txt", b"moved-content")
current = {
    "new/sub/a.txt": meta("new/sub/a.txt"),
    "new/sub": {"type": "dir"},
    "new": {"type": "dir"},
    "mod.txt": meta("mod.txt"),
    "moved/new.txt": meta("moved/new.txt"),
    "moved": {"type": "dir"},
    "empty": {"type": "dir"},
}
diff = {
    "added": [("new/sub/a.txt", current["new/sub/a.txt"]),
              ("empty", current["empty"])],
    "removed": [("old/deleted.txt", {"type": "file", "size": 12, "mtime": 1})],
    "modified": ["mod.txt"],
    "renamed": [("old/place.txt", "moved/new.txt", "file", True)],
}

ok = True


def check(name, condition, detail=""):
    global ok
    ok = ok and bool(condition)
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


# 1. 变更计划：只含待复制的新路径，不包含删除项，不重复
plan = main.build_delivery_plan(source, diff, current)
rels = {item["relative_path"] for item in plan}
check("计划包含新增/修改/移动与空目录",
      rels == {"new/sub/a.txt", "mod.txt", "moved/new.txt", "empty"}, str(sorted(rels)))
check("减少列表不会进入复制计划", "old/deleted.txt" not in rels)
check("计划相对路径不重复", len(plan) == len(rels))
check("变更包体积预检正确",
      sum(item["size"] for item in plan if item["type"] == "file")
      == sum(os.path.getsize(os.path.join(source, rel.replace("/", os.sep)))
             for rel in ("new/sub/a.txt", "mod.txt", "moved/new.txt")))

# 2. 后台复制所使用的纯函数：保留结构、覆盖目标、不修改源文件
os.makedirs(target)
with open(os.path.join(target, "mod.txt"), "wb") as fh:
    fh.write(b"stale-target-content")
result = main.copy_change_package(plan, target)
check("变更包复制无失败", not result["errors"], str(result["errors"]))
check("复制文件数量正确", result["copied_files"] == 3, str(result))
check("空目录被保留", os.path.isdir(os.path.join(target, "empty")))
for rel, expected in (("new/sub/a.txt", b"new-file"),
                      ("mod.txt", b"modified-content"),
                      ("moved/new.txt", b"moved-content")):
    path = os.path.join(target, rel.replace("/", os.sep))
    with open(path, "rb") as fh:
        check(f"目标内容正确：{rel}", fh.read() == expected)
with open(os.path.join(source, "mod.txt"), "rb") as fh:
    check("源文件未被修改", fh.read() == b"modified-content")
check("减少文件没有被创建", not os.path.exists(os.path.join(target, "old", "deleted.txt")))

# 3. 路径安全与取消
try:
    main.safe_destination_path(target, "../escape.txt")
    check("拒绝 .. 越界路径", False)
except ValueError:
    check("拒绝 .. 越界路径", True)
cancelled = main.copy_change_package(plan, os.path.join(base, "cancelled"),
                                     is_cancelled=lambda: True)
check("取消复制不会开始写入", cancelled["cancelled"] and cancelled["copied_files"] == 0)

# 4. 三种导出
json_path = os.path.join(base, "report.json")
data = main.export_diff_json(json_path, source, diff, current, "2026-12-17T08:30:00")
with open(json_path, "r", encoding="utf-8") as fh:
    loaded = json.load(fh)
check("JSON 可解析且版本正确", loaded["version"] == main.VERSION)
check("JSON 分类计数正确", loaded["summary"] == {
    "added": 2, "removed": 1, "modified": 1, "renamed": 1})
check("JSON 附带变更计划", len(loaded["delivery_plan"]) == 4)

csv_path = os.path.join(base, "report.csv")
rows = main.export_diff_csv(csv_path, source, diff, current)
with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
    csv_rows = list(csv.DictReader(fh))
check("CSV 行数与分类一致", rows == 5 and len(csv_rows) == 5)
check("CSV 改名行保留旧路径",
      any(row["category"] == "renamed_modified"
          and row["old_relative_path"] == "old/place.txt" for row in csv_rows))

rclone_path = os.path.join(base, "files-from.txt")
count = main.export_rclone_manifest(rclone_path, plan)
with open(rclone_path, "r", encoding="utf-8") as fh:
    lines = fh.read().splitlines()
check("rclone 清单只含文件", count == 3 and len(lines) == 3)
check("rclone 清单使用相对正斜杠路径",
      set(lines) == {"new/sub/a.txt", "mod.txt", "moved/new.txt"})

print("\n结论：" + ("全部通过 ✅" if ok else "存在失败 ❌"))
raise SystemExit(0 if ok else 1)
