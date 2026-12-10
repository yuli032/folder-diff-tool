# -*- coding: utf-8 -*-
"""历史记录管理对话框测试：加载/展示/按条删除不影响其他。"""
import os, json, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import main
from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import Qt

app = QApplication([])

# 用临时数据文件，避免影响真实记录
tmp = tempfile.mkdtemp(prefix="fd_hist_")
db_path = os.path.join(tmp, "records.json")
main.data_file_path = lambda: db_path

folder = r"D:\测试文件夹"
key = main.folder_key(folder)
db = {"version": 1, "folders": {
    key: {
        "display_path": folder,
        "last_scan": "2026-12-10T15:00:00",
        "file_count": 3, "dir_count": 1,
        "files": {
            "a.txt": {"type": "file", "size": 10, "mtime": 1000.0,
                      "ctime": 900.0, "sha256": "aaa"},
            "b.txt": {"type": "file", "size": 20, "mtime": 1001.0,
                      "ctime": 901.0, "sha256": "bbb"},
            "c.txt": {"type": "file", "size": 30, "mtime": 1002.0,
                      "ctime": 902.0, "sha256": "ccc"},
            "emptydir": {"type": "dir"},
        },
        "dirs": ["emptydir"],
    },
    main.folder_key(r"D:\另一个文件夹"): {
        "display_path": r"D:\另一个文件夹",
        "last_scan": "2026-12-10T15:00:00",
        "files": {"x.txt": {"type": "file", "size": 5, "mtime": 1.0,
                            "ctime": 1.0, "sha256": "xxx"}},
        "dirs": [], "file_count": 1, "dir_count": 0,
    },
}}
json.dump(db, open(db_path, "w", encoding="utf-8"), ensure_ascii=False)

# 打开对话框
dlg = main.HistoryManagerDialog(current_folder=folder)
assert dlg.table.rowCount() == 4, f"应有4条记录，实际{dlg.table.rowCount()}"
assert dlg.folder_combo.count() == 2, "应有2个文件夹"
print("[PASS] 对话框加载并显示记录")

# 过滤
dlg.filter_edit.setText("b.txt")
visible = sum(1 for r in range(dlg.table.rowCount()) if not dlg.table.isRowHidden(r))
assert visible == 1, f"过滤后应显示1条，实际{visible}"
dlg.filter_edit.setText("")
print("[PASS] 关键字过滤")

# 删除一行（直接调用落盘逻辑，绕过确认弹窗）
dlg.table.selectRow(1)  # b.txt
rel = dlg.table.item(1, 0).data(Qt.UserRole)
assert rel == "b.txt", f"选中行应为b.txt，实际{rel}"
# 打桩确认弹窗为 Yes
main.QMessageBox.question = lambda *a, **k: main.QMessageBox.Yes
dlg._delete_selected()

saved = json.load(open(db_path, encoding="utf-8"))
files = saved["folders"][key]["files"]
assert "b.txt" not in files, "b.txt 应被删除"
assert "a.txt" in files and "c.txt" in files and "emptydir" in files, "其他记录应保留"
assert files and len(files) == 3, f"应剩3条，实际{len(files)}"
assert "x.txt" in saved["folders"][main.folder_key(r"D:\另一个文件夹")]["files"], "其他文件夹不受影响"
print("[PASS] 删除单条不影响其他条目及文件夹")

# 计数同步
assert saved["folders"][key]["file_count"] == 2, "file_count应更新为2"
assert saved["folders"][key]["dir_count"] == 1, "dir_count应保持1"
print("[PASS] 计数与dirs同步更新")

# 备份生成
assert os.path.exists(db_path + ".bak"), "应生成 .bak 备份"
print("[PASS] 备份生成")

print("\n结论：历史记录管理测试全部通过 ✅")
