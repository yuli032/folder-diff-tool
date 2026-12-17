# -*- coding: utf-8 -*-
"""
文件夹变化对比器 (Folder Diff)
=====================================================================
用途：
    为本地文件夹建立"文件快照"，并在之后与当前状态对比，精准找出
    新增 / 减少 / 修改的文件，方便把变化的文件定向同步到网盘。

核心设计：
    1. 快照以「相对路径」为唯一标识：记录 {相对路径: {大小, 修改时间, 内容哈希}}。
       —— 这样即使整个文件夹被移动到别的盘符，也能正确识别同一个文件。
    2. 历史记录保存在本机 JSON 文件里，按「文件夹绝对路径」作为键，
       因此可以同时在多个文件夹之间来回切换而互不干扰。
    3. 对比分四类：
          新增 = 当前有、历史没有
          减少 = 历史有、当前没有
          修改 = 两边路径都有，但内容不同
          移动/重命名 = 路径不同但内容指纹相同（同一个文件换了位置或名字）
    4. "修改"与"移动/重命名"判定均优先用 SHA-256 内容哈希（最准确，能识别
       仅改内容不改时间、或仅碰了一下时间戳但内容未变的情况）；旧版快照无
       哈希时自动回退到「大小 + 修改时间」比对，保证历史数据兼容。超大文件
       与读不出的文件同样回退，不拖慢扫描。
    5. 改名并编辑内容的情况：哈希已变化无法直接配对，改以「创建时间」
       （Windows 下重命名、编辑都不改变它）识别同一个文件；老快照无
       创建时间时回退到「旧修改时间 ≈ 新创建时间」推断。
    6. 配对宁可少配、不可错配：空文件（内容哈希恒定相同）不参与内容
       配对，因此「删掉一个空文件 + 新建一个空文件」会如实报成
       「减少 + 新增」，不会被误判成重命名。
    7. 目录本身无内容：整目录改名/移动时，先配对其下所有文件，再根据
       「旧父目录 → 新父目录」的投票推断；空文件夹移动则用末级同名目录
       配对识别。

    8. 顶端栏「管理历史记录」：表格展示已记录条目，支持过滤、按条删除，
       删除只影响选中条目，不波及其他记录与其他文件夹。
    9. 大文件夹性能与可靠性：未变化文件复用上次哈希，超大文件多点采样；
       采样文件同时检查 mtime，避免窗口外修改漏报；哈希前后二次 stat，
       持续写入的文件不进入基线；扫描与变更包复制均在后台线程执行。
   10. 变更交付（v1.8）：新增/修改/移动后的文件可保留目录结构复制到
       目标位置（不删除源文件），对比结果可导出 CSV、JSON、rclone 清单。

运行方式：
    源码运行：  python main.py
    打包运行：  使用同目录的 build.bat，生成独立单文件 .exe
=====================================================================
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import posixpath
import shutil
import subprocess
import sys
import traceback
from collections import defaultdict
from datetime import datetime

from PyQt5.QtCore import QRect, Qt, QThread, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QPainter, QPen, QTextCharFormat, QTextCursor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

# ---------------------------------------------------------------------------
# 全局常量
# ---------------------------------------------------------------------------
APP_NAME = "文件夹变化对比器"
VERSION = "1.8.0"                            # 程序版本：窗口标题与顶部品牌条同步显示
DATA_FILENAME = "folder_diff_records.json"   # 历史快照数据文件
SCHEMA_VERSION = 1                           # 数据结构版本，便于以后升级兼容


# ===========================================================================
# 一、路径 / 数据存取工具函数
# ===========================================================================

def app_dir() -> str:
    """返回程序所在目录。

    - 打包成 exe 后：sys.executable 是 exe 本身，因此取它的目录；
    - 源码运行时：取 main.py 所在目录。
    这样历史数据文件紧跟程序，便于个人备份和迁移。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def data_file_path() -> str:
    """决定历史数据文件存放位置。

    优先放在程序目录（方便查看 / 备份）；如果程序目录不可写
    （例如 exe 放在 C:\\Program Files），自动退回到 %LOCALAPPDATA%。

    每次操作都重新计算，避免程序目录权限在运行中发生变化。
    """
    main_path = os.path.join(app_dir(), DATA_FILENAME)

    # 已存在的数据文件优先沿用，避免权限变化后"找不到"旧记录
    if os.path.exists(main_path):
        return main_path

    try:
        if os.path.isdir(app_dir()) and os.access(app_dir(), os.W_OK):
            return main_path
    except OSError:
        pass

    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    fallback_dir = os.path.join(base, APP_NAME)
    try:
        os.makedirs(fallback_dir, exist_ok=True)
    except OSError:
        pass
    return os.path.join(fallback_dir, DATA_FILENAME)


def folder_key(path: str) -> str:
    """把文件夹绝对路径规范化为数据库键。

    Windows 路径不区分大小写，os.path.normcase 会统一小写并把
    '/' 转成 '\\'，避免同一文件夹因输入方式不同产生两条记录。
    """
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def to_relative(root: str, full_path: str) -> str:
    """绝对路径 -> 相对路径（内部统一使用 '/' 作为分隔符）。"""
    return os.path.relpath(full_path, root).replace(os.sep, "/")


def to_absolute(root: str, rel_path: str) -> str:
    """相对路径（'/' 分隔）-> 当前文件夹下的绝对路径。

    末尾用 normpath 统一分隔符：root 可能来自 Qt 对话框（'/' 分隔），
    相对路径用 '\\' 拼接，不规范化会输出 'D:/a\\b' 这种混合形式，
    复制到同步工具里容易引起歧义。
    """
    return os.path.normpath(os.path.join(root, *rel_path.split("/")))


def reveal_in_explorer(path: str) -> bool:
    """在资源管理器中打开 path 所在文件夹，并滚动、高亮选中该条目。

    为什么不用 `explorer /select,<路径>`：
        该命令行方式在目标文件夹窗口已打开、路径含空格/特殊字符时，
        经常只激活旧窗口而不滚动定位到具体文件，体验很差。
    这里优先调用 Windows Shell 官方接口 SHOpenFolderAndSelectItems，
    它能可靠地滚动到目标并选中（选中后可直接 Ctrl+X 剪切移动）；
    接口不可用时回退到 explorer /select。
    返回 True 表示已成功发起定位。
    """
    path = os.path.abspath(path)
    if not os.path.exists(path):
        return False

    # ---------- 方案一：Shell API 精确选中（Windows） ----------
    if os.name == "nt":
        try:
            import ctypes

            shell32 = ctypes.windll.shell32
            # 64 位进程下必须显式声明指针类型，否则指针会被截断成 32 位导致崩溃
            shell32.SHParseDisplayName.argtypes = [
                ctypes.c_wchar_p, ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            shell32.SHParseDisplayName.restype = ctypes.c_int32
            shell32.ILFindLastID.argtypes = [ctypes.c_void_p]
            shell32.ILFindLastID.restype = ctypes.c_void_p
            shell32.ILRemoveLastID.argtypes = [ctypes.c_void_p]
            shell32.ILRemoveLastID.restype = ctypes.c_int
            shell32.SHOpenFolderAndSelectItems.argtypes = [
                ctypes.c_void_p, ctypes.c_uint,
                ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32,
            ]
            shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_int32
            shell32.ILFree.argtypes = [ctypes.c_void_p]

            pidl_full = ctypes.c_void_p()
            # 解析完整路径 -> 绝对 PIDL
            hr = shell32.SHParseDisplayName(path, None, ctypes.byref(pidl_full), 0, None)
            if hr == 0 and pidl_full.value:
                try:
                    # 拆成「父文件夹 PIDL」+「目标项 PIDL」，再交给 Shell 打开父目录并选中目标
                    pidl_child = shell32.ILFindLastID(pidl_full)
                    shell32.ILRemoveLastID(pidl_full)
                    children = (ctypes.c_void_p * 1)(pidl_child)
                    hr2 = shell32.SHOpenFolderAndSelectItems(pidl_full, 1, children, 0)
                    if hr2 == 0:
                        return True
                finally:
                    shell32.ILFree(pidl_full)
        except Exception:
            # Shell API 在个别环境可能被安全软件拦截，走回退方案
            pass

    # ---------- 方案二：回退 explorer /select ----------
    try:
        subprocess.Popen(["explorer", f"/select,{path}"])
        return True
    except Exception:
        return False


# ===========================================================================
# 二、扫描与持久化
# ===========================================================================

# 哈希策略（v1.7 增强）：
#   - 普通小文件读全文；
#   - 普通大文件（>64 MB）和视频文件（>16 MB）使用「多点采样」：
#     固定读取头 / 1/4 / 1/2 / 3/4 / 尾各 256 KB，并混入文件大小。
#   视频常有几十 GB，逐字节哈希 impossible；多点采样让耗时与文件体积无关，
#   同时比旧的「只采头尾」更能发现视频中段被剪辑 / 替换的情况。
HASH_MAX_BYTES = 64 * 1024 * 1024          # 普通文件超过 64 MB 改用采样
MEDIA_HASH_MAX_BYTES = 16 * 1024 * 1024    # 视频文件超过 16 MB 就改用采样
SAMPLE_WINDOW = 256 * 1024                 # 每个采样点读取 256 KB
SAMPLE_POINTS = 5                          # 头 / 1/4 / 1/2 / 3/4 / 尾
HASH_KIND_SAMPLE = "sample5"               # 与老版 sample 区分，避免升级后误报
VIDEO_EXTENSIONS = frozenset({
    "mp4", "m4v", "mov", "mkv", "avi", "wmv", "flv", "webm",
    "mpg", "mpeg", "3gp", "ts", "m2ts", "mts", "vob", "rm",
    "rmvb", "asf", "ogv", "divx", "f4v", "mpeg4",
})
HASH_WORKERS = min(8, (os.cpu_count() or 4))  # 并行读文件，重叠 I/O 等待


class ScanCancelled(Exception):
    """用户在扫描完成前主动取消。"""


def is_video_file(path: str) -> bool:
    """按扩展名判断是否是视频文件（大小写不敏感）。"""
    return os.path.splitext(path)[1].lower().lstrip(".") in VIDEO_EXTENSIONS


def compute_file_hash(path: str, size: int) -> tuple[str, str]:
    """返回 (摘要, 类型)。类型 = full（全文）/ sample5（多点采样）/ ''（失败）。

    采样摘要混入文件大小，并均匀覆盖文件头、多个中段位置与文件尾：
    耗时固定（约 1.25 MB 读取量），与视频/大文件的实际体积无关。
    """
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            use_sample = (size > HASH_MAX_BYTES
                          or (is_video_file(path) and size > MEDIA_HASH_MAX_BYTES))
            if not use_sample:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
                return digest.hexdigest(), "full"

            # 多点采样：头 / 25% / 50% / 75% / 尾部，各读固定窗口。
            # 用 (size - window) 计算偏移，避免文件大小小于窗口时越界。
            digest.update(b"sample5:" + str(size).encode("ascii"))
            span = max(0, size - SAMPLE_WINDOW)
            seen_offsets: set[int] = set()
            for point in range(SAMPLE_POINTS):
                offset = span if point == SAMPLE_POINTS - 1 else (
                    span * point // (SAMPLE_POINTS - 1))
                if offset in seen_offsets:
                    continue  # 文件比采样窗口还小时只读一次，避免重复 I/O
                seen_offsets.add(offset)
                handle.seek(offset)
                digest.update(handle.read(SAMPLE_WINDOW))
            return digest.hexdigest(), HASH_KIND_SAMPLE
    except OSError:
        return "", ""


def file_sha256(path: str, size: int) -> str:
    """兼容旧调用的全文哈希入口；新代码请用 compute_file_hash。"""
    return compute_file_hash(path, size)[0]


def _hash_kind(meta: dict) -> str:
    """读取条目的哈希类型；老快照没有该字段，按 full 处理。"""
    kind = meta.get("hash_kind") or ""
    if kind:
        return kind
    return "full" if meta.get("sha256") else ""


def scan_folder(root: str, previous_entries: dict | None = None,
                progress=None, is_cancelled=None) -> tuple[dict, list[str]]:
    """递归扫描文件夹。

    性能与可靠性（v1.8）：
      1. 文件的 (size, mtime, ctime) 与上次快照完全一致时，直接复用哈希；
      2. 需要哈希的文件用线程池并行读取，重叠磁盘 I/O 等待；
      3. 超大文件 / 视频改用固定 5 点采样哈希，不再整文件读取；
      4. 哈希前后二次 stat：发现文件在读取期间变化时自动重试一次；
         两次仍不稳定则标为 unstable、清空哈希，记录快照时不会纳入基线。

    previous_entries: 上一次快照的 {相对路径: 元信息}，用于复用哈希。
    progress:         可选回调 progress(已处理文件数)，用于界面进度提示。
    is_cancelled:     可选回调，返回 True 时中止扫描（抛 ScanCancelled）。

    返回 ({相对路径: 元信息}, 无法访问项列表)：
      - 文件条目：{"type":"file", "size", "mtime", "ctime", "sha256", "hash_kind"}
      - 目录条目（含空目录）：{"type": "dir"}
        根目录自身不入记录（它是对比基准）。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    entries: dict[str, dict] = {}
    problems: list[str] = []
    previous_entries = previous_entries or {}
    # 待哈希项同时携带第一次 stat 的三项元数据，供读取后的稳定性复核
    pending: list[tuple[str, str, int, float, float]] = []
    stat_count = 0

    def on_walk_error(err: OSError) -> None:
        name = getattr(err, "filename", "") or ""
        problems.append(f"无法访问目录：{name}（{err}）")

    # followlinks=False：不跟随符号链接目录，避免循环递归
    for dirpath, dirnames, filenames in os.walk(root, onerror=on_walk_error,
                                                  followlinks=False):
        if is_cancelled and is_cancelled():
            raise ScanCancelled()
        # 记录所有子目录（包括没有任何文件的空目录）
        for name in dirnames:
            entries[to_relative(root, os.path.join(dirpath, name))] = {"type": "dir"}
        for name in filenames:
            full_path = os.path.join(dirpath, name)
            try:
                stat = os.stat(full_path)
            except OSError as exc:
                problems.append(f"无法读取文件：{full_path}（{exc}）")
                continue
            size = int(stat.st_size)
            mtime = float(stat.st_mtime)
            ctime = float(stat.st_ctime)
            rel = to_relative(root, full_path)
            meta = {"type": "file", "size": size, "mtime": mtime,
                    "ctime": ctime, "sha256": "", "hash_kind": ""}

            # 三个时间戳 + 大小都没变 → 内容必然没变，直接复用旧哈希
            old = previous_entries.get(rel)
            if (isinstance(old, dict) and old.get("type") == "file"
                    and old.get("size") == size
                    and abs(safe_float(old.get("mtime", -1)) - mtime) < 1e-6
                    and abs(safe_float(old.get("ctime", -1)) - ctime) < 1e-6):
                meta["sha256"] = old.get("sha256", "")
                meta["hash_kind"] = _hash_kind(old)
            else:
                pending.append((rel, full_path, size, mtime, ctime))

            entries[rel] = meta
            stat_count += 1
            if progress and stat_count % 200 == 0:
                progress(stat_count)

    # 只有"新增或发生变化"的文件才需要读内容；并行化降低大量小文件的等待时间
    if pending:
        def work(item):
            rel, path, size, mtime, ctime = item
            # 文件可能在扫描期间被编辑器、下载器或录制软件持续写入。
            # 读取后再次 stat；不一致就用最新元数据重试一次，最多两次。
            for _attempt in range(2):
                digest, kind = compute_file_hash(path, size)
                try:
                    after = os.stat(path)
                except OSError:
                    return rel, "", "", True, size, mtime, ctime
                new_size = int(after.st_size)
                new_mtime = float(after.st_mtime)
                new_ctime = float(after.st_ctime)
                stable = (new_size == size
                          and abs(new_mtime - mtime) < 1e-6
                          and abs(new_ctime - ctime) < 1e-6)
                if stable:
                    return rel, digest, kind, False, size, mtime, ctime
                size, mtime, ctime = new_size, new_mtime, new_ctime
            # 连续两次都在变化：保留最新元数据用于提示，但哈希不可信
            return rel, "", "", True, size, mtime, ctime

        with ThreadPoolExecutor(max_workers=HASH_WORKERS) as pool:
            futures = [pool.submit(work, item) for item in pending]
            for idx, future in enumerate(as_completed(futures), 1):
                if is_cancelled and is_cancelled():
                    for f in futures:
                        f.cancel()
                    raise ScanCancelled()
                rel, digest, kind, unstable, size, mtime, ctime = future.result()
                meta = entries[rel]
                meta.update({"size": size, "mtime": mtime, "ctime": ctime,
                             "sha256": digest, "hash_kind": kind})
                if unstable:
                    meta["unstable"] = True
                    problems.append(
                        f"文件在扫描期间持续变化：{to_absolute(root, rel)}"
                        "（本次未建立可靠内容基线）")
                elif not digest:
                    problems.append(f"无法读取文件内容：{to_absolute(root, rel)}")
                if progress and idx % 100 == 0:
                    progress(stat_count + idx)
    if progress:
        progress(stat_count + len(pending))
    return entries, problems


# ---------------------------------------------------------------------------
# 差异分析：识别「移动 / 重命名」
# ---------------------------------------------------------------------------

def safe_int(value, default: int = -1) -> int:
    """把快照里的数值字段安全地转成 int（老数据可能是字符串或缺失）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_float(value, default: float = 0.0) -> float:
    """把快照里的数值字段安全地转成 float。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _size_or_mtime_changed(old: dict, new: dict) -> bool:
    """大小或修改时间是否变化；供旧快照和采样哈希回退判定使用。"""
    return (safe_int(old.get("size")) != safe_int(new.get("size"))
            or abs(safe_float(old.get("mtime"))
                   - safe_float(new.get("mtime"))) > 1e-6)


def _file_content_changed(old: dict, new: dict) -> bool:
    """统一的文件内容修改判定。

    - full：全文哈希可信，仅时间戳变化不会误报；
    - sample/sample5：采样窗口之外也可能被编辑，因此除了哈希，还必须
      把大小与 mtime 纳入判定，避免“窗口外修改且大小不变”被漏报；
    - 扫描期间持续变化的文件：保守地标为修改，提示用户稳定后复核。
    """
    if new.get("unstable"):
        return True
    old_hash = old.get("sha256") or ""
    new_hash = new.get("sha256") or ""
    if old_hash and new_hash and _hash_kind(old) == _hash_kind(new):
        kind = _hash_kind(new)
        if kind.startswith("sample"):
            return old_hash != new_hash or _size_or_mtime_changed(old, new)
        return old_hash != new_hash
    return _size_or_mtime_changed(old, new)


def diff_snapshots(history: dict, current: dict) -> dict:
    """对比两份快照，把差异分成四类。

    这是纯函数（不碰界面、不碰磁盘），方便单独测试。

    关键设计：
        传统做法只按「相对路径」做集合差集，一旦文件被改名或移动，
        旧路径消失、新路径出现，就会被误报成「减少 + 新增」。
        这里先用内容指纹在「新增文件」与「减少文件」之间做一对一配对：
        指纹相同 = 同一个文件换了路径 → 归入 renamed（移动/重命名），
        并从 added / removed 中扣除，避免重复报。

    目录的处理：
        目录本身没有内容指纹。若某个目录被整体改名/移动，其下所有文件
        都会被配对成 renamed，于是可以根据这些文件的「旧父目录 → 新父目录」
        关系投票，推断出目录级别的移动/重命名。

    返回：
        {
          "added":    [(rel_path, meta), ...],        真正新增
          "removed":  [(rel_path, meta), ...],        真正减少
          "modified": [rel_path, ...],                同路径但内容变化
          "renamed":  [(old_rel, new_rel, kind, content_changed), ...]
                      移动/重命名，kind = file/dir，
                      content_changed = 内容是否也被修改过
        }
    """
    history_rel = set(history.keys())
    current_rel = set(current.keys())

    added_rel = current_rel - history_rel
    removed_rel = history_rel - current_rel

    # ---- 1. 同路径内容修改（原有逻辑） ----
    modified: list[str] = []
    for rel in current_rel & history_rel:
        cur = current[rel]
        old = history[rel]
        if cur.get("type") != "file" or old.get("type", "file") != "file":
            continue  # 目录没有「内容」概念
        # 全文哈希与采样哈希采用不同精度；采样结果必须同时检查 mtime，
        # 防止固定窗口之外的修改被漏掉。具体规则集中在 _file_content_changed。
        if _file_content_changed(old, cur):
            modified.append(rel)

    # ---- 2. 文件移动 / 重命名：多轮一对一配对 ----
    # 配对结果是 (旧相对路径, 新相对路径, 内容是否也变了)：
    #   内容没变 = 纯改名/移动；内容变了 = 改名后还编辑过。
    #
    # 判定原则：宁可少配（报成新增+减少），也不要乱配（把「删一个、建一个」
    # 错报成重命名）。因此「创建时间相同」放在最前，它是 Windows 下
    # 重命名/移动的固有特征（rename 不改变 ctime），证据最强；
    # 「内容哈希相同」只作辅助，且必须满足额外条件才认可。
    added_files = {r: current[r] for r in added_rel
                   if current[r].get("type") == "file"}
    removed_files = {r: history[r] for r in removed_rel
                     if history[r].get("type", "file") == "file"}

    matched_added: set[str] = set()
    matched_removed: set[str] = set()
    renamed_files: list[tuple[str, str, bool]] = []

    def content_changed_between(old: dict, new: dict) -> bool:
        """判断配对成功的这一对文件，内容是否也发生了变化。"""
        return _file_content_changed(old, new)

    def take(old_rel: str, new_rel: str, changed: bool) -> None:
        """登记一对配对结果（旧路径 -> 新路径）。"""
        renamed_files.append((old_rel, new_rel, changed))
        matched_added.add(new_rel)
        matched_removed.add(old_rel)

    def match_by_key(key_fn) -> None:
        """按 key_fn(相对路径, 元信息) 生成的键，在未配对的增删文件间一对一配对。

        同一个键下可能有多个文件（例如内容完全相同的副本），
        排序后 zip 保证一对一，不会出现一个旧文件配多个新文件。
        """
        new_by_key: dict = defaultdict(list)
        old_by_key: dict = defaultdict(list)
        for rel, meta in added_files.items():
            if rel in matched_added:
                continue
            key = key_fn(rel, meta)
            if key is not None:
                new_by_key[key].append(rel)
        for rel, meta in removed_files.items():
            if rel in matched_removed:
                continue
            key = key_fn(rel, meta)
            if key is not None:
                old_by_key[key].append(rel)
        for key in sorted(set(old_by_key) & set(new_by_key), key=str):
            for old_rel, new_rel in zip(sorted(old_by_key[key]),
                                        sorted(new_by_key[key])):
                if old_rel in matched_removed or new_rel in matched_added:
                    continue
                take(old_rel, new_rel,
                     content_changed_between(removed_files[old_rel],
                                             added_files[new_rel]))

    def ctime_key(meta):
        """创建时间键；缺失返回 None（老快照没有 ctime 字段）。"""
        ctime = meta.get("ctime")
        if not ctime:
            return None
        return round(safe_float(ctime), 2)

    # 轮 1：创建时间 + 文件名相同 —— 纯改名（同一目录内改名）
    match_by_key(lambda rel, m: (
        ("ctime_name", ctime_key(m), posixpath.basename(rel))
        if ctime_key(m) is not None else None))

    # 轮 2：创建时间 + 大小相同 —— 改名后编辑了内容但文件大小没变
    match_by_key(lambda rel, m: (
        ("ctime_size", ctime_key(m), safe_int(m.get("size")))
        if ctime_key(m) is not None else None))

    # 轮 3：创建时间相同 —— 改名并编辑了内容。
    # Windows 下重命名文件、编辑内容都不会改变创建时间(ctime)，
    # 因此 ctime 一致是「同一个文件换了名字（并可能改了内容）」的强证据。
    match_by_key(lambda rel, m: (
        ("ctime", ctime_key(m)) if ctime_key(m) is not None else None))

    # 轮 4：内容哈希相同 —— 纯移动 / 跨盘移动（内容原封不动）。
    # 附加限制（缺一不可，否则「删一个 + 建一个」会被误判成重命名）：
    #   a. 空文件（size 0）不参与：所有空文件的 SHA-256 都是同一个值，
    #      没有任何身份信息，删掉一个空文件再建一个空文件必然「哈希相同」；
    #   b. 两边都有创建时间却不同、文件名也不同 → 直接判为删除+新建。
    #      同卷改名会保留 ctime，ctime 变了说明是两个不同时刻诞生的文件。
    hash_removed: dict = defaultdict(list)
    hash_added: dict = defaultdict(list)
    for rel, meta in removed_files.items():
        if rel in matched_removed:
            continue
        digest = meta.get("sha256") or ""
        if digest and safe_int(meta.get("size"), 0) > 0:
            # 哈希类型也要一致：全文摘要与采样摘要不可直接比较
            hash_removed[(_hash_kind(meta), digest)].append(rel)
    for rel, meta in added_files.items():
        if rel in matched_added:
            continue
        digest = meta.get("sha256") or ""
        if digest and safe_int(meta.get("size"), 0) > 0:
            hash_added[(_hash_kind(meta), digest)].append(rel)

    for key in sorted(set(hash_removed) & set(hash_added)):
        olds = sorted(hash_removed[key])
        news = sorted(hash_added[key])

        # 4a. 优先配同名文件：跨盘移动通常保留文件名
        for old_rel in olds:
            for new_rel in news:
                if old_rel in matched_removed or new_rel in matched_added:
                    continue
                if posixpath.basename(old_rel) == posixpath.basename(new_rel):
                    take(old_rel, new_rel, False)

        # 4b. 剩下的是「文件名也变了」的情况：只有在一方缺少创建时间
        #     （老版本快照）时才允许按内容配对，否则视为删除+新建。
        for old_rel in olds:
            if old_rel in matched_removed:
                continue
            old_ct = removed_files[old_rel].get("ctime")
            for new_rel in news:
                if new_rel in matched_added:
                    continue
                new_ct = added_files[new_rel].get("ctime")
                if old_ct and new_ct:
                    continue  # 两个不同时刻创建的文件，不是同一个
                take(old_rel, new_rel, False)
                break

    # 轮 5：兼容更老的快照（没有 sha256 也没有 ctime）——
    # 用「大小 + 修改时间完全相同」认定同一个文件。
    match_by_key(lambda rel, m: (
        ("legacy", safe_int(m.get("size")), round(safe_float(m.get("mtime")), 3))
        if not m.get("sha256") and not m.get("ctime") else None))

    # 轮 6：兼容老快照的「改名并编辑」——
    # 旧文件在基线时刚建好，mtime ≈ 其创建时刻；改名并编辑后，
    # 新文件保留原 ctime、mtime 变为编辑时刻，故两者应当非常接近。
    # 只在旧记录缺 ctime 时使用，窗口收紧到 1 秒，避免误配。
    for old_rel in list(removed_files):
        if old_rel in matched_removed:
            continue
        old = removed_files[old_rel]
        if old.get("ctime"):
            continue
        old_mtime = safe_float(old.get("mtime"))
        if not old_mtime:
            continue
        for new_rel in sorted(added_files):
            if new_rel in matched_added:
                continue
            new_ctime = safe_float(added_files[new_rel].get("ctime"))
            if new_ctime and abs(old_mtime - new_ctime) <= 1.0:
                take(old_rel, new_rel, True)
                break

    added_rel -= matched_added
    removed_rel -= matched_removed

    # ---- 3. 目录移动 / 重命名：由已配对文件的父目录关系推断 ----
    old_dirs = {r for r in removed_rel if history[r].get("type") == "dir"}
    new_dirs = {r for r in added_rel if current[r].get("type") == "dir"}
    dir_votes: dict[tuple[str, str], int] = defaultdict(int)

    for old_rel, new_rel, _changed_flag in renamed_files:
        old_parent = posixpath.dirname(old_rel)
        new_parent = posixpath.dirname(new_rel)
        # 逐级向上投票：A/sub/f.txt -> B/sub/f.txt 会同时投给
        # (A/sub -> B/sub) 和 (A -> B)，覆盖「子目录移动」和「整目录改名」
        while old_parent and new_parent and old_parent != "." and new_parent != ".":
            if old_parent != new_parent:
                if old_parent in old_dirs and new_parent in new_dirs:
                    dir_votes[(old_parent, new_parent)] += 1
            old_parent = posixpath.dirname(old_parent)
            new_parent = posixpath.dirname(new_parent)

    renamed_dirs: list[tuple[str, str]] = []
    used_old_dirs: set[str] = set()
    used_new_dirs: set[str] = set()

    def take_dir(old_dir: str, new_dir: str) -> None:
        renamed_dirs.append((old_dir, new_dir))
        used_old_dirs.add(old_dir)
        used_new_dirs.add(new_dir)
        added_rel.discard(new_dir)
        removed_rel.discard(old_dir)

    # 第 1 轮：按文件投票，票数高的优先认定为目录移动
    for (old_dir, new_dir), _votes in sorted(
            dir_votes.items(), key=lambda kv: -kv[1]):
        if old_dir in used_old_dirs or new_dir in used_new_dirs:
            continue
        take_dir(old_dir, new_dir)

    # 第 2 轮：剩下的目录按「末级名字相同」配对。
    # 覆盖「空文件夹被移动到别处」——里面没有文件可供投票，
    # 但目录名没变，仍能可靠认定为移动。
    old_by_name: dict[str, list[str]] = defaultdict(list)
    new_by_name: dict[str, list[str]] = defaultdict(list)
    for r in removed_rel:
        if history[r].get("type") == "dir" and r not in used_old_dirs:
            old_by_name[posixpath.basename(r)].append(r)
    for r in added_rel:
        if current[r].get("type") == "dir" and r not in used_new_dirs:
            new_by_name[posixpath.basename(r)].append(r)
    for name in sorted(set(old_by_name) & set(new_by_name)):
        for old_dir, new_dir in zip(sorted(old_by_name[name]),
                                    sorted(new_by_name[name])):
            if old_dir == new_dir:
                continue  # 路径相同不该出现在增删差集里，防御性跳过
            if old_dir in used_old_dirs or new_dir in used_new_dirs:
                continue
            take_dir(old_dir, new_dir)

    renamed = ([(old, new, "file", changed)
                for old, new, changed in renamed_files]
               + [(old, new, "dir", False) for old, new in renamed_dirs])

    return {
        "added": [(r, current[r]) for r in added_rel],
        "removed": [(r, history[r]) for r in removed_rel],
        "modified": modified,
        "renamed": renamed,
    }


# ---------------------------------------------------------------------------
# 变更交付与导出：全部复用 diff_snapshots 的结构化结果
# ---------------------------------------------------------------------------

def stable_snapshot_entries(entries: dict) -> dict:
    """过滤扫描期间持续变化的文件，避免把不可靠哈希写成下次基线。"""
    return {rel: meta for rel, meta in entries.items()
            if not (isinstance(meta, dict) and meta.get("unstable"))}


def human_size(size: int) -> str:
    """把字节数格式化为便于预检阅读的文本。"""
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} PB"


def build_delivery_plan(root: str, diff: dict, current: dict) -> list[dict]:
    """生成变更包计划：新增、修改、移动后的新路径；不包含任何删除动作。

    新增/移动的空目录也会保留。又改又移只保留一个目标路径，并把原因合并，
    避免同一文件被复制两次。
    """
    plan: dict[str, dict] = {}

    def add(rel: str, kind: str, reason: str) -> None:
        meta = current.get(rel)
        if kind not in ("file", "dir") or not isinstance(meta, dict):
            return
        item = plan.setdefault(rel, {
            "relative_path": rel,
            "source_path": to_absolute(root, rel),
            "type": kind,
            "size": safe_int(meta.get("size"), 0) if kind == "file" else 0,
            "reasons": [],
        })
        if reason not in item["reasons"]:
            item["reasons"].append(reason)

    for rel, meta in diff.get("added", []):
        add(rel, meta.get("type", "file"), "added")
    for rel in diff.get("modified", []):
        add(rel, "file", "modified")
    for _old, new, kind, changed in diff.get("renamed", []):
        add(new, kind, "renamed_modified" if kind == "file" and changed else "renamed")
    return sorted(plan.values(), key=lambda item: item["relative_path"].lower())


def safe_destination_path(root: str, relative_path: str) -> str:
    """把相对路径安全地拼到目标根目录，拒绝绝对路径与 .. 越界。"""
    rel = str(relative_path).replace("\\", "/")
    parts = rel.split("/")
    if (not rel or rel.startswith("/") or os.path.isabs(rel)
            or os.path.splitdrive(rel)[0]
            or any(part in ("", ".", "..") for part in parts)):
        raise ValueError(f"非法相对路径：{relative_path}")
    root_abs = os.path.abspath(root)
    target = os.path.abspath(os.path.join(root_abs, *parts))
    if os.path.normcase(os.path.commonpath([root_abs, target])) != os.path.normcase(root_abs):
        raise ValueError(f"目标路径越界：{relative_path}")
    return target


def copy_change_package(plan: list[dict], destination: str,
                        progress=None, is_cancelled=None) -> dict:
    """按计划复制变更文件，保留相对路径；覆盖目标同名文件，不碰源文件。

    返回统计与逐项错误；调用方可随时通过 is_cancelled 请求停止。
    """
    files = [item for item in plan if item.get("type") == "file"]
    result = {
        "destination": os.path.abspath(destination),
        "total_files": len(files),
        "total_dirs": len(plan) - len(files),
        "total_bytes": sum(safe_int(item.get("size"), 0) for item in files),
        "copied_files": 0,
        "created_dirs": 0,
        "copied_bytes": 0,
        "cancelled": False,
        "errors": [],
    }
    os.makedirs(destination, exist_ok=True)
    total = len(plan)
    for index, item in enumerate(plan, 1):
        if is_cancelled and is_cancelled():
            result["cancelled"] = True
            break
        rel = item["relative_path"]
        try:
            target = safe_destination_path(destination, rel)
            source = item["source_path"]
            if os.path.normcase(os.path.abspath(source)) == os.path.normcase(target):
                raise ValueError("源路径与目标路径相同")
            if item.get("type") == "dir":
                existed = os.path.isdir(target)
                os.makedirs(target, exist_ok=True)
                if not existed:
                    result["created_dirs"] += 1
            else:
                if not os.path.isfile(source):
                    raise FileNotFoundError("源文件不存在或不是普通文件")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                actual_size = os.path.getsize(source)
                shutil.copy2(source, target)
                result["copied_files"] += 1
                result["copied_bytes"] += actual_size
        except Exception as exc:
            result["errors"].append(f"{rel}：{type(exc).__name__}: {exc}")
        if progress:
            progress(index, total)
    return result


def _json_entry(rel: str, meta: dict) -> dict:
    """导出快照条目的公共字段，不把内部临时状态写进报告。"""
    return {
        "path": rel,
        "type": meta.get("type", "file"),
        "size": safe_int(meta.get("size"), 0),
        "mtime": safe_float(meta.get("mtime")),
        "ctime": safe_float(meta.get("ctime")),
        "sha256": meta.get("sha256") or "",
        "hash_kind": _hash_kind(meta),
    }


def export_diff_json(path: str, root: str, diff: dict, current: dict,
                     generated_at: str) -> dict:
    """导出完整结构化 JSON（UTF-8），同时附带变更包计划。"""
    plan = build_delivery_plan(root, diff, current)
    data = {
        "application": APP_NAME,
        "version": VERSION,
        "root": root,
        "generated_at": generated_at,
        "summary": {key: len(diff.get(key, []))
                    for key in ("added", "removed", "modified", "renamed")},
        "changes": {
            "added": [_json_entry(rel, meta) for rel, meta in diff.get("added", [])],
            "removed": [_json_entry(rel, meta) for rel, meta in diff.get("removed", [])],
            "modified": [_json_entry(rel, current[rel]) for rel in diff.get("modified", [])
                         if rel in current],
            "renamed": [{"old_path": old, "new_path": new, "type": kind,
                         "content_changed": changed}
                        for old, new, kind, changed in diff.get("renamed", [])],
        },
        "delivery_plan": plan,
        "note": "delivery_plan 只含新增、修改与移动后的新路径，不包含删除操作。",
    }
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return data


def export_diff_csv(path: str, root: str, diff: dict, current: dict) -> int:
    """导出 Excel 友好的 UTF-8 BOM CSV，返回数据行数。"""
    rows: list[list] = []

    def add(category, rel, meta, old_rel="", changed=""):
        kind = meta.get("type", "file")
        rows.append([category, rel, old_rel, kind,
                     safe_int(meta.get("size"), 0) if kind == "file" else "",
                     changed, to_absolute(root, rel)])

    for rel, meta in diff.get("added", []):
        add("added", rel, meta)
    for rel, meta in diff.get("removed", []):
        add("removed", rel, meta)
    for rel in diff.get("modified", []):
        if rel in current:
            add("modified", rel, current[rel])
    for old, new, kind, changed in diff.get("renamed", []):
        meta = current.get(new, {"type": kind})
        add("renamed_modified" if kind == "file" and changed else "renamed",
            new, meta, old, str(bool(changed)).lower())

    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["category", "relative_path", "old_relative_path",
                         "type", "size_bytes", "content_changed", "absolute_path"])
        writer.writerows(rows)
    return len(rows)


def export_rclone_manifest(path: str, plan: list[dict]) -> int:
    """导出 rclone --files-from 清单：仅文件、相对路径、UTF-8 无 BOM。"""
    rels = [item["relative_path"].replace("\\", "/") for item in plan
            if item.get("type") == "file"]
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(rels) + ("\n" if rels else ""))
    return len(rels)


def load_database(path: str) -> tuple[dict, str | None]:
    """读取历史数据库。返回 (数据库对象, 警告信息或 None)。

    文件损坏（JSON 语法错误 / 结构异常）时不会让程序崩溃：
    自动把损坏文件改名备份，然后返回空数据库并给出提示。
    """
    empty = {"version": SCHEMA_VERSION, "folders": {}}
    if not os.path.exists(path):
        return empty, None

    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or not isinstance(data.get("folders"), dict):
            raise ValueError("JSON 结构不符合预期（缺少 folders 对象）")
        return data, None
    except Exception as exc:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = f"{path}.corrupt.{stamp}"
        try:
            os.replace(path, backup)
            warning = (f"历史记录文件损坏，已自动备份为：{backup}\n"
                       f"原因：{exc}。本次使用空记录继续运行。")
        except OSError as backup_exc:
            warning = (f"历史记录文件损坏且无法备份：{exc}；{backup_exc}。\n"
                       f"本次使用空记录继续运行，请手动检查：{path}")
        return empty, warning


def save_database(path: str, data: dict) -> None:
    """原子写入数据库：先写临时文件再替换，避免中途断电留下半截 JSON。"""
    tmp_path = path + ".tmp"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        # 写失败时清理临时文件，避免残留干扰
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def backup_existing_data(path: str) -> str | None:
    """把现有数据文件备份为 .bak，返回备份路径；无数据文件时返回 None。"""
    if not os.path.exists(path):
        return None
    backup_path = path + ".bak"
    try:
        shutil.copy2(path, backup_path)
        return backup_path
    except OSError:
        return None


# ===========================================================================
# 三、后台扫描线程（避免大文件夹扫描时界面卡死）
# ===========================================================================

class ScanWorker(QThread):
    """在后台执行 scan_folder，结束后通过信号把结果送回主线程。

    注意：QThread 自带 finished 信号，因此自定义信号不能叫 finished，
    否则签名冲突，这里命名为 scan_done。
    """

    # payload: {"entries": {...}, "problems": [...]}；error: 错误信息或 None
    # entries 同时包含文件与目录（含空目录），由条目的 "type" 字段区分
    scan_done = pyqtSignal(object, object)
    scan_progress = pyqtSignal(int)     # 已处理文件数
    scan_cancelled = pyqtSignal()       # 用户主动取消

    def __init__(self, root: str, previous_entries: dict | None = None, parent=None):
        super().__init__(parent)
        self.root = root
        self.previous_entries = previous_entries or {}
        self._cancelled = False

    def cancel(self) -> None:
        """请求中止扫描；scan_folder 会在下一个检查点退出。"""
        self._cancelled = True

    def run(self) -> None:
        # 线程内抛出的异常无法跨线程传递，必须在这里捕获后通过信号返回
        try:
            entries, problems = scan_folder(
                self.root,
                previous_entries=self.previous_entries,
                progress=lambda count: self.scan_progress.emit(count),
                is_cancelled=lambda: self._cancelled,
            )
            if self._cancelled:
                self.scan_cancelled.emit()
                return
            self.scan_done.emit({"entries": entries, "problems": problems}, None)
        except ScanCancelled:
            self.scan_cancelled.emit()
        except Exception as exc:
            self.scan_done.emit(None, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")


class DeliveryWorker(QThread):
    """后台复制变更包，避免大文件 / 视频复制时卡住界面。"""

    delivery_done = pyqtSignal(object, object)
    delivery_progress = pyqtSignal(int, int)

    def __init__(self, plan: list[dict], destination: str, parent=None):
        super().__init__(parent)
        self.plan = plan
        self.destination = destination
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            result = copy_change_package(
                self.plan, self.destination,
                progress=lambda done, total: self.delivery_progress.emit(done, total),
                is_cancelled=lambda: self._cancelled,
            )
            self.delivery_done.emit(result, None)
        except Exception as exc:
            self.delivery_done.emit(
                None, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")


# ===========================================================================
# 四、主界面
# ===========================================================================

class ResultTextEdit(QPlainTextEdit):
    """结果展示框（只读），在纯文本基础上提供两项增强：

    1. 支持按行范围着色：新增绿、减少红、修改琥珀色，更醒目；
    2. 在可跳转条目行尾自绘一个"↗跳转"小按钮。按钮绘制在视口上，
       不写入文档，因此：
         - 复制结果始终是纯文本路径，不含任何按钮字符；
         - 只有点在按钮矩形内才触发跳转，点文字照常可以选中/拖选。
    """

    # 按钮外观常量
    BTN_TEXT = "↗ 跳转"
    BTN_W = 52
    BTN_H = 18

    def __init__(self, parent=None):
        super().__init__(parent)
        self.on_jump_clicked = None            # 主窗口设置的跳转回调(传入路径)
        self.jump_lines: set[int] = set()       # 需要显示跳转按钮的行号(0 基)
        # 行号 -> 实际跳转路径。重命名行的文本是「旧路径 → 新路径」，
        # 不能直接当路径用，因此用这个映射显式指定跳转到新路径。
        self.jump_targets: dict[int, str] = {}
        self._button_rects: dict[int, QRect] = {}  # 行号 -> 按钮在视口中的矩形
        self._hover_line: int | None = None     # 当前悬停的按钮行，用于高亮反馈
        # 右侧预留一列宽度给跳转按钮，文字不会延伸到按钮下方被遮挡
        self.setViewportMargins(0, 0, self.BTN_W + 16, 0)

    # -------------------------------------------------- 按钮绘制 ----------
    def _compute_button_rects(self) -> dict[int, QRect]:
        """按当前滚动位置计算每个跳转按钮应在视口中的位置。

        关键点：必须用 blockBoundingGeometry()（返回视口坐标），
        而不是 documentLayout().blockBoundingRect()——后者在本场景下
        所有行的 y 都是 0，会导致所有按钮重叠在顶部。
        """
        rects: dict[int, QRect] = {}
        if not self.jump_lines:
            return rects
        # 只遍历"当前可见"的文本块。旧实现遍历全部跳转行，且每次
        # findBlockByNumber 都是 O(n)，几万行结果时每次重绘/鼠标移动
        # 都会变成平方级开销，界面看起来就是卡死。
        viewport = self.viewport()
        bottom = viewport.height()
        x = viewport.width() - self.BTN_W - 10
        block = self.firstVisibleBlock()
        while block.isValid():
            geo = self.blockBoundingGeometry(block)
            if geo.y() > bottom:
                break
            line_no = block.blockNumber()
            if line_no in self.jump_lines and geo.bottom() >= 0:
                y = int(geo.y() + (geo.height() - self.BTN_H) / 2)
                # 所有按钮统一右对齐成一列，整齐落在结果区最后端
                rects[line_no] = QRect(x, y, self.BTN_W, self.BTN_H)
            block = block.next()
        return rects

    def paintEvent(self, event) -> None:
        # 先让父类把文本与颜色正常绘制出来
        super().paintEvent(event)
        self._button_rects = self._compute_button_rects()
        if not self._button_rects:
            return

        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.Antialiasing)
        font = self.font()
        font.setPointSize(9)
        painter.setFont(font)
        visible = self.viewport().rect()
        for line_no, rect in self._button_rects.items():
            if not visible.intersects(rect):
                continue
            # 悬停时高亮为深蓝，正常为品牌蓝；圆角小按钮
            hovered = (line_no == self._hover_line)
            color = QColor("#1b4f8a") if hovered else QColor("#2b6cb0")
            painter.setPen(QPen(color, 1))
            painter.setBrush(color)
            painter.drawRoundedRect(rect, 5, 5)
            painter.setPen(QColor("white"))
            painter.drawText(rect, Qt.AlignCenter, self.BTN_TEXT)
        painter.end()

    # -------------------------------------------------- 鼠标交互 ----------
    def _hit_button(self, pos) -> int | None:
        """返回被点中的按钮所在行号，未命中返回 None。"""
        self._button_rects = self._compute_button_rects()
        for line_no, rect in self._button_rects.items():
            if rect.contains(pos):
                return line_no
        return None

    def mousePressEvent(self, event) -> None:
        # 命中按钮：只执行跳转，不再交给父类处理，避免影响文字选中
        if event.button() == Qt.LeftButton:
            line_no = self._hit_button(event.pos())
            if line_no is not None:
                block = self.document().findBlockByNumber(line_no)
                target = self.jump_targets.get(
                    line_no, block.text() if block.isValid() else "")
                if target and self.on_jump_clicked:
                    self.on_jump_clicked(target.strip())
                return
        # 其他位置交给父类：正常的光标定位 / 文本选中
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        super().mouseMoveEvent(event)
        hovered = self._hit_button(event.pos())
        if hovered != self._hover_line:
            self._hover_line = hovered
            self.viewport().update()  # 触发重绘以更新按钮高亮
        self.viewport().setCursor(
            Qt.PointingHandCursor if hovered is not None else Qt.IBeamCursor)

    def leaveEvent(self, event) -> None:
        self._hover_line = None
        self.viewport().setCursor(Qt.IBeamCursor)
        self.viewport().update()
        super().leaveEvent(event)

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        """滚动时重算按钮位置，避免按钮与条目错位。"""
        super().scrollContentsBy(dx, dy)
        self._button_rects = self._compute_button_rects()
        self.viewport().update()


class HistoryManagerDialog(QDialog):
    """历史记录管理窗口。

    以表格列出某个已记录文件夹下的全部条目（文件/文件夹），支持：
      · 按关键字过滤
      · 勾选多条后删除单条 / 多条记录（不影响该文件夹的其他条目，
        也不影响其他文件夹）
      · 删除时自动备份数据文件，并原子写回，防止误删或写坏
    """

    def __init__(self, parent=None, current_folder: str = ""):
        super().__init__(parent)
        self.setWindowTitle("管理历史记录")
        self.setMinimumSize(920, 560)
        self.db_path = data_file_path()
        self.current_folder = current_folder
        self.database: dict = {}
        self.warning: str | None = None

        self._build_ui()
        self._load_database()
        self._reload_folders()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # ---- 顶部：文件夹选择 ----
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(QLabel("已记录的文件夹："))
        self.folder_combo = QComboBox()
        self.folder_combo.setMinimumWidth(360)
        self.folder_combo.currentIndexChanged.connect(self._on_folder_changed)
        top.addWidget(self.folder_combo, 1)
        root.addLayout(top)

        # ---- 中部：过滤 + 统计 ----
        mid = QHBoxLayout()
        mid.setSpacing(8)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("输入关键字过滤路径（留空显示全部）")
        self.filter_edit.textChanged.connect(self._apply_filter)
        mid.addWidget(self.filter_edit, 1)
        self.stat_label = QLabel("")
        self.stat_label.setMinimumWidth(220)
        mid.addWidget(self.stat_label)
        root.addLayout(mid)

        # ---- 表格 ----
        self.table = QTableWidget()
        self.table.setColumnCount(6)
        self.table.setHorizontalHeaderLabels(
            ["相对路径", "类型", "大小(字节)", "修改时间", "创建时间", "内容哈希"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in range(1, 6):
            hh.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.table.setSortingEnabled(True)
        root.addWidget(self.table, 1)

        # ---- 底部按钮 ----
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.btn_select_all = QPushButton("全选")
        self.btn_select_all.clicked.connect(self.table.selectAll)
        self.btn_clear_sel = QPushButton("取消选择")
        self.btn_clear_sel.clicked.connect(self.table.clearSelection)
        self.btn_delete = QPushButton("删除选中记录")
        self.btn_delete.setObjectName("danger")
        self.btn_delete.clicked.connect(self._delete_selected)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.accept)
        bottom.addWidget(self.btn_select_all)
        bottom.addWidget(self.btn_clear_sel)
        bottom.addStretch(1)
        bottom.addWidget(self.btn_delete)
        bottom.addWidget(self.btn_close)
        root.addLayout(bottom)

        if self.warning:
            warn = QLabel("⚠ " + self.warning)
            warn.setWordWrap(True)
            warn.setObjectName("warningLabel")
            root.addWidget(warn)

    # ---------------- 数据加载 ----------------
    def _load_database(self) -> None:
        self.database, self.warning = load_database(self.db_path)

    def _reload_folders(self) -> None:
        """重新填充文件夹下拉框，并尽量保持当前选中项。"""
        folders = list(self.database.get("folders", {}).keys())
        self.folder_combo.blockSignals(True)
        self.folder_combo.clear()
        if not folders:
            self.folder_combo.addItem("（暂无历史记录）", "")
        else:
            for key in folders:
                display = self.database["folders"][key].get("display_path", key)
                self.folder_combo.addItem(f"{display}   [{key}]", key)
            # 默认选中当前正在处理的文件夹
            target = folder_key(self.current_folder) if self.current_folder else ""
            if target in folders:
                self.folder_combo.setCurrentIndex(folders.index(target))
        self.folder_combo.blockSignals(False)
        self._on_folder_changed()

    def _current_key(self) -> str:
        return self.folder_combo.currentData() or ""

    def _on_folder_changed(self) -> None:
        key = self._current_key()
        entry = self.database.get("folders", {}).get(key)
        files = entry.get("files", {}) if isinstance(entry, dict) else {}

        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(files))
        for row, (rel, meta) in enumerate(sorted(files.items())):
            if not isinstance(meta, dict):
                meta = {}
            is_dir = meta.get("type") == "dir"
            values = [
                rel,
                "文件夹" if is_dir else "文件",
                "-" if is_dir else str(meta.get("size", "")),
                "-" if is_dir else self._fmt_time(meta.get("mtime")),
                "-" if is_dir else self._fmt_time(meta.get("ctime")),
                (meta.get("sha256") or "")[:16],
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setData(Qt.UserRole, rel)  # 和删除用的相对路径绑定
                self.table.setItem(row, col, item)
        self.table.setSortingEnabled(True)
        self._update_stat()

    @staticmethod
    def _fmt_time(ts) -> str:
        if not ts:
            return "-"
        try:
            return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OSError):
            return "-"

    def _apply_filter(self) -> None:
        text = self.filter_edit.text().strip().lower()
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is None:
                continue
            match = not text or text in item.text().lower()
            self.table.setRowHidden(row, not match)
        self._update_stat()

    def _update_stat(self) -> None:
        key = self._current_key()
        entry = self.database.get("folders", {}).get(key)
        total = len(entry.get("files", {})) if isinstance(entry, dict) else 0
        visible = sum(1 for r in range(self.table.rowCount())
                      if not self.table.isRowHidden(r))
        selected = len(self.table.selectionModel().selectedRows())
        self.stat_label.setText(f"记录 {total} 条 / 显示 {visible} / 选中 {selected}")

    # ---------------- 删除 ----------------
    def _delete_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.information(self, "未选择", "请先在表格中选择要删除的记录。")
            return
        key = self._current_key()
        entry = self.database.get("folders", {}).get(key)
        if not isinstance(entry, dict):
            return
        files = entry.get("files", {})
        rels = []
        for idx in rows:
            item = self.table.item(idx.row(), 0)
            if item:
                rel = item.data(Qt.UserRole)
                if rel in files:
                    rels.append(rel)
        if not rels:
            return

        names = "\n".join("  · " + r for r in rels[:10])
        if len(rels) > 10:
            names += f"\n  …… 共 {len(rels)} 条"
        reply = QMessageBox.question(
            self, "确认删除记录",
            f"将从历史记录中删除以下 {len(rels)} 条记录：\n{names}\n\n"
            "只影响这些条目，不会删除磁盘上的实际文件，也不影响其他记录。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        for rel in rels:
            files.pop(rel, None)
        # 同步维护 dirs 列表与计数，保持数据自洽
        entry["dirs"] = sorted(
            k for k, v in files.items()
            if isinstance(v, dict) and v.get("type") == "dir")
        entry["file_count"] = sum(
            1 for v in files.values()
            if isinstance(v, dict) and v.get("type") == "file")
        entry["dir_count"] = len(entry["dirs"])

        try:
            backup_existing_data(self.db_path)
            save_database(self.db_path, self.database)
        except Exception as exc:
            QMessageBox.critical(
                self, "保存失败",
                f"删除记录时保存失败：\n{type(exc).__name__}: {exc}")
            self._load_database()
            return

        self._on_folder_changed()
        self._apply_filter()
        self.set_status_message(f"已删除 {len(rels)} 条历史记录。")

    def set_status_message(self, text: str) -> None:
        """把操作结果提示给父窗口状态栏（若可用），否则弹窗提示。"""
        parent = self.parent()
        if parent and hasattr(parent, "set_status"):
            parent.set_status(text)
        else:
            self.stat_label.setText(text)


class FolderDiffApp(QWidget):
    """主窗口：支持拖拽 / 按钮选择文件夹，提供扫描、对比、复制三个操作。"""

    def __init__(self):
        super().__init__()
        self.folder: str = ""          # 当前目标文件夹（绝对路径）
        self.worker: ScanWorker | None = None
        self.delivery_worker: DeliveryWorker | None = None
        self.pending_action: str = ""  # "record" 或 "compare"，用于回调分发
        self.last_diff: dict | None = None  # 最近一次有效对比（供复制与导出）
        self._busy = False
        self.init_ui()

    # -------------------------------------------------- 界面搭建 ----------
    def init_ui(self) -> None:
        self.setWindowTitle(f"{APP_NAME}  v{VERSION}")
        self.setObjectName("mainWindow")
        self.setMinimumSize(960, 660)
        self.setAcceptDrops(True)  # 关键：允许把文件夹拖进窗口
        self.setFont(QFont("Microsoft YaHei UI", 10))

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(12)

        # ---- 顶部品牌条 ----
        header = QFrame()
        header.setObjectName("header")
        header.setFixedHeight(74)
        hl = QHBoxLayout(header)
        hl.setContentsMargins(16, 0, 16, 0)
        hl.setSpacing(12)
        logo = QLabel("FD")
        logo.setObjectName("logo")
        logo.setAlignment(Qt.AlignCenter)
        logo.setFixedSize(40, 40)
        hl.addWidget(logo)
        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        title = QLabel("文件夹变化对比器")
        title.setObjectName("title")
        subtitle = QLabel("本地文件快照与差异比对  ·  定向同步网盘")
        subtitle.setObjectName("subtitle")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        hl.addLayout(title_col)
        # 版本号直接显示在窗口标题和顶部品牌条，分享 exe 时一眼可辨
        version_tag = QLabel(f"v{VERSION}")
        version_tag.setObjectName("versionTag")
        version_tag.setToolTip(f"当前版本：v{VERSION}")
        hl.addWidget(version_tag)
        hl.addStretch(1)
        tip = QLabel("把文件夹拖进窗口即可开始")
        tip.setObjectName("headerTip")
        hl.addWidget(tip)
        # 顶端栏：历史记录管理入口
        self.btn_manage_history = QPushButton("📚 管理历史记录")
        self.btn_manage_history.setObjectName("headerBtn")
        self.btn_manage_history.setToolTip("查看已记录的条目，并按条删除而不影响其他记录")
        self.btn_manage_history.clicked.connect(self.open_history_manager)
        hl.addWidget(self.btn_manage_history)
        root.addWidget(header)

        # ---- 目标文件夹卡片 ----
        folder_card = QFrame()
        folder_card.setObjectName("card")
        fcard = QVBoxLayout(folder_card)
        fcard.setContentsMargins(14, 10, 14, 12)
        fcard.setSpacing(7)
        sec1 = QLabel("目标文件夹")
        sec1.setObjectName("section")
        fcard.addWidget(sec1)
        folder_row = QHBoxLayout()
        folder_row.setSpacing(8)
        self.path_edit = QLineEdit()
        self.path_edit.setReadOnly(True)
        self.path_edit.setPlaceholderText("尚未选择文件夹（可拖拽到本窗口）")
        folder_row.addWidget(self.path_edit, 1)
        self.btn_choose = QPushButton("选择文件夹…")
        self.btn_choose.clicked.connect(self.choose_folder)
        folder_row.addWidget(self.btn_choose)
        fcard.addLayout(folder_row)
        root.addWidget(folder_card)

        # ---- 操作按钮行 ----
        button_row = QHBoxLayout()
        button_row.setSpacing(8)
        self.btn_scan = QPushButton("▶  扫描并记录")
        self.btn_scan.setObjectName("primary")
        self.btn_scan.setToolTip("递归扫描当前文件夹，并把文件快照保存到本机")
        self.btn_scan.clicked.connect(self.scan_and_record)
        self.btn_compare = QPushButton("⇄  对比差异")
        self.btn_compare.setObjectName("primary")
        self.btn_compare.setToolTip("与历史快照对比，列出新增、减少和修改的文件")
        self.btn_compare.clicked.connect(self.compare)
        button_row.addWidget(self.btn_scan)
        button_row.addWidget(self.btn_compare)
        self.btn_cancel = QPushButton("■  取消扫描")
        self.btn_cancel.setObjectName("danger")
        self.btn_cancel.setToolTip("中止正在进行的扫描（已完成的扫描不会丢失）")
        self.btn_cancel.clicked.connect(self.cancel_scan)
        self.btn_cancel.setVisible(False)
        button_row.addWidget(self.btn_cancel)
        button_row.addStretch(1)
        self.btn_copy = QPushButton("复制全部结果")
        self.btn_copy.clicked.connect(self.copy_result)
        self.btn_clear = QPushButton("清空结果")
        self.btn_clear.clicked.connect(self.clear_result)
        # 危险操作用红色样式，点击后需二次确认，防止误删全部历史
        self.btn_delete_history = QPushButton("删除全部历史记录")
        self.btn_delete_history.setObjectName("danger")
        self.btn_delete_history.setToolTip("删除本机保存的全部文件夹历史快照（不可恢复，需二次确认）")
        self.btn_delete_history.clicked.connect(self.delete_all_history)
        button_row.addWidget(self.btn_copy)
        button_row.addWidget(self.btn_clear)
        button_row.addWidget(self.btn_delete_history)
        root.addLayout(button_row)

        # ---- 变更交付 / 导出行（只使用最近一次有效对比结果） ----
        delivery_row = QHBoxLayout()
        delivery_row.setSpacing(8)
        delivery_label = QLabel("变更交付")
        delivery_label.setObjectName("section")
        delivery_row.addWidget(delivery_label)
        self.btn_package = QPushButton("📦 复制变化文件到…")
        self.btn_package.setToolTip(
            "保留相对目录，复制新增、修改和移动后的文件；不删除任何源文件")
        self.btn_package.clicked.connect(self.copy_changes)
        self.btn_export_csv = QPushButton("导出 CSV")
        self.btn_export_csv.clicked.connect(lambda: self.export_result("csv"))
        self.btn_export_json = QPushButton("导出 JSON")
        self.btn_export_json.clicked.connect(lambda: self.export_result("json"))
        self.btn_export_rclone = QPushButton("导出 rclone 清单")
        self.btn_export_rclone.setToolTip("生成可用于 rclone --files-from 的相对路径清单")
        self.btn_export_rclone.clicked.connect(lambda: self.export_result("rclone"))
        for button in (self.btn_package, self.btn_export_csv,
                       self.btn_export_json, self.btn_export_rclone):
            button.setEnabled(False)
            delivery_row.addWidget(button)
        delivery_row.addStretch(1)
        root.addLayout(delivery_row)

        # ---- 结果区卡片 ----
        result_card = QFrame()
        result_card.setObjectName("card")
        rcard = QVBoxLayout(result_card)
        rcard.setContentsMargins(10, 10, 10, 10)
        rcard.setSpacing(8)
        result_head = QHBoxLayout()
        sec2 = QLabel("对比结果")
        sec2.setObjectName("section")
        result_head.addWidget(sec2)
        legend = QLabel(
            '<span style="color:#277a3b">● 新增</span>　'
            '<span style="color:#c53030">● 减少</span>　'
            '<span style="color:#b7791f">● 修改</span>　'
            '<span style="color:#2b6cb0">● 移动/重命名</span>　'
            '<span style="color:#1b4f8a">↗ 可跳转</span>'
        )
        legend.setObjectName("legend")
        result_head.addStretch(1)
        result_head.addWidget(legend)
        rcard.addLayout(result_head)

        self.result_box = ResultTextEdit()
        self.result_box.setReadOnly(True)
        # 不自动换行：保证每个文件路径在视觉上也独占一行
        self.result_box.setLineWrapMode(QPlainTextEdit.NoWrap)
        mono = QFont("Consolas", 10)
        mono.setStyleHint(QFont.Monospace)
        self.result_box.setFont(mono)
        self.result_box.setPlaceholderText(
            "① 选择或拖入文件夹 → ② 点击【扫描并记录】建立基线\n"
            "③ 文件夹内容变化后 → 点击【对比差异】查看新增 / 减少 / 修改列表")
        self.result_box.on_jump_clicked = self.open_and_select_folder
        rcard.addWidget(self.result_box, 1)
        root.addWidget(result_card, 1)

        # ---- 底部状态栏 ----
        status_bar = QFrame()
        status_bar.setObjectName("statusBar")
        sb = QHBoxLayout(status_bar)
        sb.setContentsMargins(12, 0, 12, 0)
        sb.setSpacing(8)
        self.status_dot = QLabel("●")
        self.status_dot.setObjectName("statusDot")
        sb.addWidget(self.status_dot)
        self.status_label = QLabel("就绪")
        self.status_label.setObjectName("statusText")
        sb.addWidget(self.status_label, 1)
        root.addWidget(status_bar)

        self.setStyleSheet("""
            QWidget#mainWindow { background:#eef2f7; }
            QFrame#header {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #163a63, stop:1 #2b6cb0);
                border-radius:12px;
            }
            QLabel#logo {
                background:#3a7cc4; color:white; font-size:16px;
                font-weight:bold; border-radius:10px;
            }
            QLabel#title { color:white; font-size:17px; font-weight:600; }
            QLabel#subtitle { color:#c9dcf2; font-size:11px; }
            QLabel#versionTag {
                color:#e8f2ff; font-size:11px; font-weight:600;
                background:#285f99; border:1px solid #4a90d9;
                border-radius:10px; padding:2px 9px;
            }
            QLabel#headerTip {
                color:#dbe9f8; font-size:11px; background:#1e4b7d;
                border-radius:12px; padding:4px 12px;
            }
            QPushButton#headerBtn {
                background:#2b6cb0; color:white; border:1px solid #4a90d9;
                border-radius:14px; padding:5px 14px; font-size:11px;
            }
            QPushButton#headerBtn:hover { background:#3a7fc4; }
            QLabel#warningLabel { color:#b7791f; font-size:11px; }
            QFrame#card {
                background:white; border:1px solid #dfe6ee; border-radius:10px;
            }
            QLabel#section { color:#1a365d; font-size:12px; font-weight:600; }
            QLabel#legend { color:#555; font-size:11px; }
            QLineEdit {
                border:1px solid #cbd5e0; border-radius:6px; padding:7px 10px;
                background:white; color:#2d3748; selection-background-color:#2b6cb0;
            }
            QLineEdit:focus { border:1px solid #2b6cb0; }
            QPushButton {
                padding:8px 14px; border:1px solid #cbd5e0; border-radius:6px;
                background:white; color:#2d3748;
            }
            QPushButton:hover { background:#f4f7fb; border-color:#9db8d8; }
            QPushButton:disabled { color:#a0aec0; background:#f7fafc; border-color:#e2e8f0; }
            QPushButton#primary {
                background:#2b6cb0; color:white; border:1px solid #2b6cb0;
                font-weight:600; padding:9px 18px;
            }
            QPushButton#primary:hover { background:#245a95; border-color:#245a95; }
            QPushButton#primary:disabled { background:#a9c0d8; border-color:#a9c0d8; color:white; }
            QPushButton#danger {
                background:#c53030; color:white; border:1px solid #c53030;
            }
            QPushButton#danger:hover { background:#9b2c2c; border-color:#9b2c2c; }
            QPushButton#danger:disabled { background:#d8a8a8; border-color:#d8a8a8; color:white; }
            QPlainTextEdit {
                background:white; border:1px solid #e2e8f0; border-radius:8px;
            }
            QPlainTextEdit:focus { border:1px solid #7fb0e0; }
            QFrame#statusBar {
                background:white; border:1px solid #dfe6ee; border-radius:8px;
            }
            QLabel#statusDot { color:#a0aec0; font-size:12px; }
            QLabel#statusText { color:#4a5568; font-size:11px; }
        """)

    # -------------------------------------------------- 通用 UI 辅助 -----
    def set_status(self, text: str) -> None:
        self.status_label.setText(text)
        # 状态圆点：失败/异常红、成功绿、其他灰，提供一眼可辨的反馈
        if any(k in text for k in ("失败", "错误", "不存在", "无法", "异常")):
            color = "#c53030"
        elif any(k in text for k in ("完成", "已", "定位", "复制", "清空")):
            color = "#277a3b"
        else:
            color = "#a0aec0"
        self.status_dot.setStyleSheet(f"color:{color};")

    def set_result(self, text: str) -> None:
        # 每次刷新文本都清空旧的跳转按钮行，避免旧状态残留
        self.result_box.jump_lines.clear()
        self.result_box.jump_targets.clear()
        self.result_box.setPlainText(text)

    def colorize_lines(self, green_lines=None, red_lines=None,
                       amber_lines=None, blue_lines=None) -> None:
        """给指定行号(0 基)的文本着色：新增绿、减少红、修改琥珀、移动蓝。

        通过 QTextCursor 选中整行后设置字符格式，不影响纯文本内容，
        因此"复制全部结果"拿到的仍是无格式纯文本路径。
        """
        green_lines = green_lines or []
        red_lines = red_lines or []
        amber_lines = amber_lines or []
        blue_lines = blue_lines or []
        doc = self.result_box.document()

        # 先把整个文档重置为默认黑色，避免上一次对比的残留格式
        # 或因换行符继承导致的"提示/说明文字跟着变色"。
        black_fmt = QTextCharFormat()
        black_fmt.setForeground(QColor("#000000"))
        full = QTextCursor(doc)
        full.select(QTextCursor.Document)
        full.setCharFormat(black_fmt)

        def consecutive_ranges(lines):
            """把行号压成连续区间，避免上万条结果创建上万个 QTextCursor。"""
            ordered = sorted(set(lines))
            if not ordered:
                return []
            ranges = []
            start = prev = ordered[0]
            for line_no in ordered[1:]:
                if line_no == prev + 1:
                    prev = line_no
                else:
                    ranges.append((start, prev))
                    start = prev = line_no
            ranges.append((start, prev))
            return ranges

        for color, line_nos in ((QColor("#277a3b"), green_lines),
                                (QColor("#c53030"), red_lines),
                                (QColor("#b7791f"), amber_lines),
                                (QColor("#2b6cb0"), blue_lines)):
            fmt = QTextCharFormat()
            fmt.setForeground(color)
            for first_no, last_no in consecutive_ranges(line_nos):
                first = doc.findBlockByNumber(first_no)
                last = doc.findBlockByNumber(last_no)
                if not first.isValid() or not last.isValid():
                    continue
                cursor = QTextCursor(doc)
                # 只选中到最后一行的可见字符，不含结尾换行符——
                # 否则换行符会继承颜色，导致紧邻的说明/提示行串色。
                cursor.setPosition(first.position())
                cursor.setPosition(last.position() + max(last.length() - 1, 0),
                                   QTextCursor.KeepAnchor)
                cursor.setCharFormat(fmt)

    def open_and_select_folder(self, line_text: str) -> None:
        """点"↗跳转"按钮时，在资源管理器中打开所在目录并精确选中该新增条目。

        文件与文件夹都支持：Shell API 会滚动到目标并高亮选中，
        选中后可直接 Ctrl+X 剪切移动到网盘同步目录。
        路径已不存在时仅给状态提示，不弹窗打断。
        """
        target = line_text.strip()
        if not target or not os.path.exists(target):
            self.set_status(f"该条目已不存在，无法定位：{target}")
            return
        try:
            if reveal_in_explorer(target):
                self.set_status(f"已在资源管理器中定位并选中：{target}")
            else:
                self.set_status(f"定位失败，请手动打开：{target}")
        except Exception as exc:
            self.set_status(f"定位失败：{exc}")

    def set_busy(self, busy: bool) -> None:
        """扫描/复制期间禁用其他按钮，只留下「取消」可用。"""
        self._busy = busy
        for button in (self.btn_choose, self.btn_scan, self.btn_compare,
                       self.btn_copy, self.btn_clear, self.btn_delete_history,
                       self.btn_manage_history):
            button.setEnabled(not busy)
        self.update_delivery_buttons()
        self.btn_cancel.setVisible(busy)
        self.btn_cancel.setEnabled(busy)
        # 耗时操作在后台线程跑，主界面保持响应，不强制全局等待光标
        if busy:
            self.btn_cancel.setFocus()

    def update_delivery_buttons(self) -> None:
        """只有存在最近一次有效对比、且当前空闲时才允许复制/导出。"""
        enabled = bool(self.last_diff) and not self._busy
        for button in (self.btn_package, self.btn_export_csv,
                       self.btn_export_json, self.btn_export_rclone):
            button.setEnabled(enabled)

    def check_folder(self) -> bool:
        """执行操作前校验目标文件夹是否仍然有效。"""
        if not self.folder:
            self.set_result("请先选择文件夹：可以拖进窗口，或点击【选择文件夹...】。")
            return False
        if not os.path.isdir(self.folder):
            self.set_result(f"文件夹不存在或已被移动：\n{self.folder}")
            return False
        return True

    # -------------------------------------------------- 选择文件夹 -------
    def choose_folder(self) -> None:
        start_dir = self.folder or os.path.expanduser("~")
        path = QFileDialog.getExistingDirectory(self, "选择要监控的文件夹", start_dir)
        if path:
            self.set_folder(path)

    def set_folder(self, path: str) -> None:
        """统一处理"用户选定文件夹"后的状态更新。"""
        cleaned = os.path.abspath(os.path.normpath(str(path).strip().strip('"')))
        if not os.path.isdir(cleaned):
            self.set_result(f"错误：下面的路径不存在，或不是文件夹：\n{cleaned}")
            return
        self.folder = cleaned
        self.last_diff = None  # 防止把上一个文件夹的结果用于复制/导出
        self.update_delivery_buttons()
        self.path_edit.setText(cleaned)
        self.set_status(f"当前文件夹：{cleaned}")
        self.set_result(
            f"已选择文件夹：{cleaned}\n\n"
            "请点击【扫描并记录】建立基线；之后再点【对比差异】即可查看文件变化。"
        )

    # -------------------------------------------------- 拖拽支持 ---------
    def dragEnterEvent(self, event) -> None:
        # 只接受包含 URL 的拖拽（资源管理器拖出来的文件夹/文件）
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.set_status("松开鼠标即可载入拖入的文件夹")
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self.set_status(f"当前文件夹：{self.folder}" if self.folder else "就绪")
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if not urls:
            event.ignore()
            return
        event.acceptProposedAction()

        # 支持一次拖入多个：取第一个真正是文件夹的
        picked = None
        for url in urls:
            local = url.toLocalFile()
            if local and os.path.isdir(local):
                picked = local
                break
        if picked is None:
            first = urls[0].toLocalFile() or ""
            self.set_result(f"拖入的不是文件夹，请把文件夹拖到窗口里。\n收到：{first}")
            return
        self.set_folder(picked)

    # -------------------------------------------------- 扫描 / 记录 ------
    def scan_and_record(self) -> None:
        self.pending_action = "record"
        self.start_scan()

    def compare(self) -> None:
        self.pending_action = "compare"
        self.start_scan()

    def start_scan(self) -> None:
        """启动后台扫描线程，并把上次快照传进去以复用哈希。"""
        if not self.check_folder():
            return
        self.set_busy(True)
        self.set_result(f"正在扫描：{self.folder}\n大文件夹首次扫描可能需要一会儿，之后再次扫描会快很多……")
        # 读取上次快照：未变化的文件直接复用哈希，不再逐文件读取内容
        previous: dict = {}
        try:
            database, _warning = load_database(data_file_path())
            old = database["folders"].get(folder_key(self.folder))
            if isinstance(old, dict) and isinstance(old.get("files"), dict):
                previous = old["files"]
        except Exception:
            previous = {}
        self.worker = ScanWorker(self.folder, previous, self)
        self.worker.scan_done.connect(self.on_scan_done)
        self.worker.scan_progress.connect(self.on_scan_progress)
        self.worker.scan_cancelled.connect(self.on_scan_cancelled)
        self.worker.start()

    def on_scan_progress(self, count: int) -> None:
        """后台扫描进度提示（只更新状态栏，不重建结果文本）。"""
        self.set_status(f"正在扫描：已处理 {count} 个文件…")

    def cancel_scan(self) -> None:
        """取消当前扫描或变更包复制；已写入的目标文件不会被反删。"""
        worker = getattr(self, "worker", None)
        delivery = getattr(self, "delivery_worker", None)
        if worker is not None and worker.isRunning():
            worker.cancel()
            self.set_status("正在取消扫描…")
            self.btn_cancel.setEnabled(False)
        elif delivery is not None and delivery.isRunning():
            delivery.cancel()
            self.set_status("正在取消复制（已完成的文件会保留）…")
            self.btn_cancel.setEnabled(False)

    def on_scan_cancelled(self) -> None:
        """扫描被取消：恢复界面，保留上一次的对比结果。"""
        self.set_busy(False)
        self.set_status("已取消扫描")
        self.set_result("扫描已取消，未修改历史记录。可重新点击【扫描并记录】或【对比差异】。")

    def on_scan_done(self, payload, error) -> None:
        """扫描完成回调（运行在主线程，可安全操作界面）。"""
        self.set_busy(False)
        if error:
            self.set_result(f"扫描过程中发生错误：\n{error}")
            return
        if self.pending_action == "record":
            self.do_record(payload["entries"], payload["problems"])
        else:
            self.do_compare(payload["entries"], payload["problems"])

    # -------------------------------------------------- 记录快照 ---------
    def do_record(self, entries: dict, problems: list[str]) -> None:
        # 持续变化的文件不进入基线，防止不可靠哈希影响之后的所有对比
        unstable_count = sum(1 for v in entries.values()
                             if isinstance(v, dict) and v.get("unstable"))
        entries = stable_snapshot_entries(entries)
        self.last_diff = None
        self.update_delivery_buttons()
        # entries 同时包含文件与目录（含空目录），由 value["type"] 区分
        file_count = sum(1 for v in entries.values() if v.get("type") == "file")
        dir_count = sum(1 for v in entries.values() if v.get("type") == "dir")

        db_path = data_file_path()
        database, warning = load_database(db_path)
        key = folder_key(self.folder)

        old_entry = database["folders"].get(key)
        if isinstance(old_entry, dict):
            old_files = old_entry.get("files", {})
            old_file_count = sum(
                1 for v in old_files.values()
                if isinstance(v, dict) and v.get("type") == "file"
            ) if isinstance(old_files, dict) else len(old_files)
            old_dir_count = len(old_entry.get("dirs", []))
        else:
            old_file_count = old_dir_count = 0

        # 覆盖写入该文件夹的快照（其他文件夹的记录保持不变）
        # dirs 单独存一份相对路径列表，便于阅读与旧版本兼容
        database["folders"][key] = {
            "display_path": self.folder,
            "last_scan": datetime.now().isoformat(timespec="seconds"),
            "file_count": file_count,
            "dir_count": dir_count,
            "files": entries,
            "dirs": sorted(k for k, v in entries.items() if v.get("type") == "dir"),
        }

        try:
            save_database(db_path, database)
        except Exception as exc:
            self.set_result(
                "扫描完成，但保存历史记录失败：\n"
                f"{type(exc).__name__}: {exc}\n\n"
                f"本次快照未写入磁盘。数据文件：{db_path}\n"
                "请检查该目录的写入权限，或关闭可能的占用程序后重试。"
            )
            return

        time_str = database["folders"][key]["last_scan"].replace("T", " ")
        lines = [
            "=" * 62,
            "扫描并记录完成",
            "=" * 62,
            f"文件夹：{self.folder}",
            f"本次记录：{file_count} 个文件，{dir_count} 个文件夹（含空文件夹）",
            (f"上次记录：{old_file_count} 个文件，{old_dir_count} 个文件夹"
             if old_entry else "上次记录：无（首次建立基线）"),
            f"记录时间：{time_str}",
            f"数据文件：{db_path}",
        ]
        if unstable_count:
            lines += ["", f"⚠ {unstable_count} 个文件在扫描期间持续变化，未纳入本次基线；"
                      "请待写入完成后重新扫描。"]
        if warning:
            lines += ["", "⚠ " + warning]
        if problems:
            lines += ["", f"⚠ 有 {len(problems)} 项访问或稳定性提示："]
            lines += ["    " + item for item in problems[:20]]
            if len(problems) > 20:
                lines.append(f"   …… 其余 {len(problems) - 20} 项已省略")
        lines += ["", "现在可以点击【对比差异】查看文件 / 文件夹变化。"]
        self.set_result("\n".join(lines))
        self.set_status(f"已记录 {file_count} 个文件、{dir_count} 个文件夹 → {db_path}")

    # -------------------------------------------------- 对比差异 ---------
    def do_compare(self, current_entries: dict, problems: list[str]) -> None:
        """对比当前快照与历史快照，输出新增 / 减少 / 修改 / 移动重命名。

        分类逻辑由纯函数 diff_snapshots 完成：
          - 同路径内容变化        → 修改
          - 新增/减少间指纹相同    → 移动/重命名（从新增、减少中扣除）
          - 其余                  → 新增 / 减少
        每条输出均为完整绝对路径；重命名行显示「旧路径 → 新路径」，
        其【↗ 跳转】按钮定位到新路径。
        """
        self.last_diff = None
        self.update_delivery_buttons()
        db_path = data_file_path()
        database, warning = load_database(db_path)
        entry = database["folders"].get(folder_key(self.folder))

        if not isinstance(entry, dict) or not isinstance(entry.get("files"), dict):
            extra = f"\n\n⚠ {warning}" if warning else ""
            self.set_result(
                "该文件夹尚无历史记录，无法对比。\n"
                f"文件夹：{self.folder}\n\n"
                "请先点击【扫描并记录】建立基线，之后再次点击【对比差异】即可查看变化。"
                + extra
            )
            return

        history_entries: dict = entry["files"]
        diff = diff_snapshots(history_entries, current_entries)
        generated_at = datetime.now().isoformat(timespec="seconds")
        self.last_diff = {
            "root": self.folder,
            "generated_at": generated_at,
            "diff": diff,
            "current": current_entries,
        }
        self.update_delivery_buttons()

        # 排序便于人工核对 / 复制：保留类型以区分文件与文件夹
        def sorted_items(pairs):
            return sorted(
                ((to_absolute(self.folder, rel), meta.get("type"))
                 for rel, meta in pairs),
                key=lambda item: item[0].lower(),
            )

        added_items = sorted_items(diff["added"])
        removed_items = sorted_items(diff["removed"])
        modified_items = sorted(
            (to_absolute(self.folder, rel) for rel in diff["modified"]),
            key=lambda path: path.lower(),
        )
        # 重命名按「新路径」排序，便于在结果里找目标位置
        renamed_items = sorted(
            ((to_absolute(self.folder, old), to_absolute(self.folder, new),
              kind, changed)
             for old, new, kind, changed in diff["renamed"]),
            key=lambda item: item[1].lower(),
        )

        # 「又改又移」的文件：内容确实变了，必须同时出现在修改列表里，
        # 否则用户会误以为它内容没变、无需重新同步。这里用「新路径」加入。
        moved_and_changed = [
            new for _old, new, kind, changed in renamed_items
            if kind == "file" and changed
        ]
        modified_all = list(dict.fromkeys(
            list(modified_items) + moved_and_changed))  # 去重且保持顺序

        added = [path for path, _ in added_items]
        removed = [path for path, _ in removed_items]

        # 分别统计文件 / 文件夹数量，便于了解变化构成
        added_files = sum(1 for _, kind in added_items if kind == "file")
        removed_files = sum(1 for _, kind in removed_items if kind == "file")
        added_dirs = len(added_items) - added_files
        removed_dirs = len(removed_items) - removed_files
        renamed_file_count = sum(1 for _, _, kind, _ in renamed_items if kind == "file")
        renamed_dir_count = len(renamed_items) - renamed_file_count

        last_scan = str(entry.get("last_scan", "")).replace("T", " ")
        lines = [
            "=" * 62,
            "文件夹变化对比结果",
            "=" * 62,
            f"文件夹：{self.folder}",
            f"对比时间：{generated_at.replace('T', ' ')}",
            f"历史记录时间：{last_scan}",
            f"当前记录数：{len(current_entries)}    历史记录数：{len(history_entries)}",
            "",
            f"【新增文件列表】（{len(added)} 个：{added_files} 文件 / {added_dirs} 文件夹）",
        ]

        # 记录各区块标题与条目的行号(0 基)，供着色与跳转按钮使用
        green_lines = [len(lines) - 1]        # 新增标题行
        red_lines: list[int] = []
        amber_lines: list[int] = []
        blue_lines: list[int] = []
        jump_lines: set[int] = set()

        if added_items:
            for path, _kind in added_items:
                line_no = len(lines)
                green_lines.append(line_no)
                jump_lines.add(line_no)
                lines.append(path)
        else:
            lines.append("（无）")

        lines += ["", f"【减少文件列表】（{len(removed)} 个：{removed_files} 文件 / {removed_dirs} 文件夹）"]
        red_lines.append(len(lines) - 1)
        if removed_items:
            for path, _kind in removed_items:
                red_lines.append(len(lines))
                lines.append(path)
        else:
            lines.append("（无）")

        # 建立「新路径 -> 旧路径」映射，用于在修改列表里标注又改又移的条目
        moved_changed_map = {
            new: old for old, new, kind, changed in renamed_items
            if kind == "file" and changed
        }
        lines += ["", f"【修改文件列表】（{len(modified_all)} 个：内容变化的文件）"]
        amber_lines.append(len(lines) - 1)
        if modified_all:
            for path in modified_all:
                line_no = len(lines)
                amber_lines.append(line_no)
                jump_lines.add(line_no)
                old_path = moved_changed_map.get(path)
                if old_path:
                    # 又改又移：在修改列表里标明它是从哪个路径移过来的
                    lines.append(f"{path}   ※由 {old_path} 移动/改名")
                else:
                    lines.append(path)
        else:
            lines.append("（无）")

        # 移动/重命名放最后：一行同时给出旧、新路径，跳转按钮定位到新路径
        lines += ["", f"【移动 / 重命名列表】（{len(renamed_items)} 个："
                      f"{renamed_file_count} 文件 / {renamed_dir_count} 文件夹）"]
        blue_lines.append(len(lines) - 1)
        if renamed_items:
            for old_path, new_path, _kind, changed in renamed_items:
                line_no = len(lines)
                blue_lines.append(line_no)
                jump_lines.add(line_no)
                # content_changed=True 表示改名的同时还编辑了内容
                suffix = "   ※改名并编辑" if changed else ""
                lines.append(f"{old_path}  →  {new_path}{suffix}")
        else:
            lines.append("（无）")

        if problems:
            lines += ["", f"⚠ 扫描时有 {len(problems)} 项无法访问，这些位置的文件可能未被计入："]
            lines += ["    " + item for item in problems[:10]]
            if len(problems) > 10:
                lines.append(f"    …… 其余 {len(problems) - 10} 项已省略")
        if warning:
            lines += ["", "⚠ " + warning]
        lines += [
            "",
            "提示：绿色新增、红色减少、琥珀色修改、蓝色移动/重命名；"
            "「又改又移」的文件会同时出现在【修改】和【移动/重命名】两个列表，"
            "便于确认哪些内容需要重新同步；"
            "点条目右侧的【↗ 跳转】按钮可在资源管理器中定位并选中（重命名行定位到新路径）；"
            "每行均为完整绝对路径，可直接复制用于同步任务；"
            "也可用上方【复制变化文件到…】生成变更包，或导出 CSV / JSON / rclone 清单。",
        ]

        self.set_result("\n".join(lines))
        # 重命名行文本是「旧 → 新」，必须显式给出跳转目标为新路径。
        # blue_lines[0] 是标题行，其后依次对应 renamed_items。
        for offset, (_old, new_path, _kind, _changed) in enumerate(renamed_items, start=1):
            self.result_box.jump_targets[blue_lines[offset]] = new_path
        self.colorize_lines(
            green_lines=green_lines, red_lines=red_lines,
            amber_lines=amber_lines, blue_lines=blue_lines,
        )
        self.result_box.jump_lines = jump_lines
        self.result_box.viewport().update()  # 触发重绘，画出跳转按钮
        self.set_status(
            f"对比完成：新增 {len(added)}、减少 {len(removed)}、"
            f"修改 {len(modified_all)}、移动/重命名 {len(renamed_items)} 项"
        )

    # -------------------------------------------------- 变更包 / 导出 ---
    def copy_changes(self) -> None:
        """预检后后台复制最近一次对比中的变化文件，不执行删除。"""
        payload = self.last_diff
        if not payload:
            self.set_status("请先完成一次有效的【对比差异】。")
            return
        plan = build_delivery_plan(payload["root"], payload["diff"], payload["current"])
        files = [item for item in plan if item["type"] == "file"]
        if not plan:
            self.set_status("没有可复制的新增、修改或移动条目。")
            return

        destination = QFileDialog.getExistingDirectory(
            self, "选择变更包目标目录（只会写入该目录）", os.path.expanduser("~"))
        if not destination:
            return
        destination = os.path.abspath(destination)
        source_root = os.path.abspath(payload["root"])
        if os.path.normcase(destination) == os.path.normcase(source_root):
            QMessageBox.warning(self, "目标目录无效", "目标目录不能与源文件夹相同。")
            return

        total_bytes = sum(item["size"] for item in files)
        try:
            free_bytes = shutil.disk_usage(destination).free
        except OSError as exc:
            QMessageBox.warning(self, "无法预检目标目录", str(exc))
            return
        if total_bytes > free_bytes:
            QMessageBox.warning(
                self, "目标空间不足",
                f"本次约需 {human_size(total_bytes)}，目标仅剩 {human_size(free_bytes)}。\n"
                "未复制任何文件。")
            return

        inside_source = False
        try:
            inside_source = os.path.normcase(os.path.commonpath(
                [source_root, destination])) == os.path.normcase(source_root)
        except ValueError:
            pass
        notice = ("\n\n注意：目标位于源文件夹内部，这些副本会出现在后续扫描中。"
                  if inside_source else "")
        answer = QMessageBox.question(
            self, "确认复制变更包",
            f"源文件夹：{source_root}\n目标目录：{destination}\n\n"
            f"将复制 {len(files)} 个文件（{human_size(total_bytes)}），"
            f"并保留 {len(plan) - len(files)} 个新增/移动目录。\n"
            "目标中的同名文件会被覆盖；源文件不会修改或删除，也不执行减少列表。"
            + notice,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return

        self.set_busy(True)
        self.btn_cancel.setText("■  取消复制")
        self.set_status(f"正在复制 {len(files)} 个变化文件…")
        self.delivery_worker = DeliveryWorker(plan, destination, self)
        self.delivery_worker.delivery_progress.connect(self.on_delivery_progress)
        self.delivery_worker.delivery_done.connect(self.on_delivery_done)
        self.delivery_worker.start()

    def on_delivery_progress(self, done: int, total: int) -> None:
        self.set_status(f"正在复制变更包：已处理 {done}/{total} 项…")

    def on_delivery_done(self, result, error) -> None:
        self.set_busy(False)
        self.btn_cancel.setText("■  取消扫描")
        if error:
            self.set_status("变更包复制失败。")
            QMessageBox.critical(self, "复制失败", error)
            return
        summary = (
            f"目标目录：{result['destination']}\n"
            f"已复制：{result['copied_files']}/{result['total_files']} 个文件，"
            f"{human_size(result['copied_bytes'])}\n"
            f"新建目录：{result['created_dirs']} 个\n"
            f"失败：{len(result['errors'])} 项"
        )
        if result["cancelled"]:
            summary = "复制已取消，已完成的文件保留在目标目录。\n\n" + summary
        if result["errors"]:
            summary += "\n\n失败明细（最多显示 10 项）：\n" + "\n".join(result["errors"][:10])
            QMessageBox.warning(self, "变更包复制完成（有失败项）", summary)
        else:
            QMessageBox.information(self, "变更包复制完成", summary)
        self.set_status(
            f"变更包：成功 {result['copied_files']} 个，失败 {len(result['errors'])} 个"
            + ("，已取消" if result["cancelled"] else ""))

    def export_result(self, fmt: str) -> None:
        """把最近一次有效对比导出为 CSV / JSON / rclone files-from。"""
        payload = self.last_diff
        if not payload:
            self.set_status("请先完成一次有效的【对比差异】。")
            return
        extensions = {"csv": "csv", "json": "json", "rclone": "txt"}
        if fmt not in extensions:
            return
        ext = extensions[fmt]
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        default_name = f"folder-diff-{stamp}.{ext}"
        filters = {
            "csv": "CSV 文件 (*.csv)",
            "json": "JSON 文件 (*.json)",
            "rclone": "rclone files-from 清单 (*.txt)",
        }
        path, _selected = QFileDialog.getSaveFileName(
            self, "导出对比结果", os.path.join(os.path.expanduser("~"), default_name),
            filters[fmt])
        if not path:
            return
        if not path.lower().endswith("." + ext):
            path += "." + ext
        try:
            if fmt == "json":
                data = export_diff_json(path, payload["root"], payload["diff"],
                                        payload["current"], payload["generated_at"])
                detail = f"{sum(data['summary'].values())} 条变化"
            elif fmt == "csv":
                count = export_diff_csv(path, payload["root"], payload["diff"],
                                        payload["current"])
                detail = f"{count} 条变化"
            else:
                plan = build_delivery_plan(
                    payload["root"], payload["diff"], payload["current"])
                count = export_rclone_manifest(path, plan)
                detail = (f"{count} 个待同步文件\n\n"
                          f"用法：rclone copy \"{payload['root']}\" 远端:目标 "
                          f"--files-from \"{path}\"")
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", f"{type(exc).__name__}: {exc}")
            self.set_status("导出失败。")
            return
        self.set_status(f"已导出 {fmt.upper()}：{path}")
        QMessageBox.information(self, "导出完成", f"文件：{path}\n{detail}")

    # -------------------------------------------------- 复制 / 清空 -----
    def copy_result(self) -> None:
        text = self.result_box.toPlainText()
        if not text.strip():
            self.set_status("结果为空，无需复制。")
            return
        QApplication.clipboard().setText(text)
        self.set_status(f"已复制 {len(text)} 个字符到剪贴板。")

    def clear_result(self) -> None:
        self.result_box.clear()
        self.last_diff = None
        self.update_delivery_buttons()
        self.set_status("结果已清空。")

    # -------------------------------------------------- 管理历史记录 -----
    def open_history_manager(self) -> None:
        """打开历史记录管理窗口，查看并按条删除记录。"""
        dlg = HistoryManagerDialog(self, current_folder=self.folder)
        dlg.exec_()

    # -------------------------------------------------- 删除历史记录 -----
    def delete_all_history(self) -> None:
        """删除本机保存的全部历史扫描记录（整个数据文件）。

        出于安全考虑必须二次确认；确认后先备份为 .bak 再删除，
        万一误删还可以从备份恢复。数据文件不存在时给出友好提示。
        """
        db_path = data_file_path()

        if not os.path.exists(db_path):
            self.set_result(
                "当前没有历史记录文件，无需删除。\n"
                f"数据文件位置：{db_path}"
            )
            self.set_status("没有可删除的历史记录。")
            return

        # 统计涉及多少文件夹，供用户确认时参考
        database, _ = load_database(db_path)
        folder_count = len(database.get("folders", {}))

        answer = QMessageBox.question(
            self,
            "确认删除",
            f"确定要删除全部历史扫描记录吗？\n\n"
            f"涉及文件夹记录：{folder_count} 个\n"
            f"数据文件：{db_path}\n\n"
            f"删除后会先自动备份为 .bak 文件，操作不可在程序内撤销。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,  # 默认选中"否"，防止误操作
        )
        if answer != QMessageBox.Yes:
            self.set_status("已取消删除历史记录。")
            return

        try:
            # 先备份再删除：保留一条退路
            backup_path = f"{db_path}.bak"
            if os.path.exists(backup_path):
                os.remove(backup_path)
            os.replace(db_path, backup_path)
        except Exception as exc:
            self.set_result(
                "删除历史记录失败：\n"
                f"{type(exc).__name__}: {exc}\n\n"
                f"数据文件：{db_path}\n"
                "请检查文件权限或是否被其他程序占用后重试。"
            )
            self.set_status("删除历史记录失败。")
            return

        self.set_result(
            "=" * 62 + "\n"
            "全部历史扫描记录已删除\n" +
            "=" * 62 + "\n"
            f"已清除文件夹记录：{folder_count} 个\n"
            f"原文件已备份为：{backup_path}\n\n"
            "如需彻底清理，可手动删除上面的 .bak 备份文件；\n"
            "下次使用时请重新点击【扫描并记录】建立新基线。"
        )
        self.set_status(f"已删除全部历史记录（{folder_count} 个文件夹），备份于 {backup_path}")


# ===========================================================================
# 五、程序入口
# ===========================================================================

def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(VERSION)
    app.setOrganizationName(APP_NAME)
    window = FolderDiffApp()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # 打包后没有控制台，把致命错误写入日志，方便排查
        log_path = os.path.join(os.path.dirname(data_file_path()), "folder_diff_crash.log")
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n===== {datetime.now().isoformat()} =====\n")
                fh.write(traceback.format_exc())
        except OSError:
            pass
        raise
