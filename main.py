# -*- coding: utf-8 -*-
"""
文件夹变化对比器 (Folder Diff)
=====================================================================
用途：
    为本地文件夹建立"文件快照"，并在之后与当前状态对比，精准找出
    新增 / 减少的文件，方便把变化的文件定向同步到网盘。

核心设计：
    1. 快照以「相对路径」为唯一标识：记录 {相对路径: {大小, 修改时间}}。
       —— 这样即使整个文件夹被移动到别的盘符，也能正确识别同一个文件。
    2. 历史记录保存在本机 JSON 文件里，按「文件夹绝对路径」作为键，
       因此可以同时在多个文件夹之间来回切换而互不干扰。
    3. 对比严格按相对路径做集合差集：
          新增 = 当前有、历史没有
          减少 = 历史有、当前没有
       文件大小与修改时间仅作为快照信息留存，不参与新增/减少判定。

运行方式：
    源码运行：  python main.py
    打包运行：  使用同目录的 build.bat，生成独立单文件 .exe
=====================================================================
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback
from datetime import datetime

from PyQt5.QtCore import QRect, Qt, QThread, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QPainter, QPen, QTextCharFormat, QTextCursor
from PyQt5.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

# ---------------------------------------------------------------------------
# 全局常量
# ---------------------------------------------------------------------------
APP_NAME = "文件夹变化对比器"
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
    """相对路径（'/' 分隔）-> 当前文件夹下的绝对路径。"""
    return os.path.join(root, *rel_path.split("/"))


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

def scan_folder(root: str) -> tuple[dict, list[str]]:
    """递归扫描文件夹。

    返回 ({相对路径: 元信息}, 无法访问项列表)：
      - 文件条目：值为 {"type": "file", "size": ..., "mtime": ...}
      - 目录条目（含空目录）：值为 {"type": "dir"}
        根目录自身不入记录（它是对比基准）。

    这样空文件夹也会被快照并参与对比，能检出空目录的新增与删除。
    权限不足、文件被占用等异常不会导致整体失败。
    """
    entries: dict[str, dict] = {}
    problems: list[str] = []

    def on_walk_error(err: OSError) -> None:
        name = getattr(err, "filename", "") or ""
        problems.append(f"无法访问目录：{name}（{err}）")

    # followlinks=False：不跟随符号链接目录，避免循环递归
    for dirpath, dirnames, filenames in os.walk(root, onerror=on_walk_error,
                                                  followlinks=False):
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
            entries[to_relative(root, full_path)] = {
                "type": "file",
                "size": int(stat.st_size),
                "mtime": float(stat.st_mtime),
            }
    return entries, problems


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

    def __init__(self, root: str, parent=None):
        super().__init__(parent)
        self.root = root

    def run(self) -> None:
        # 线程内抛出的异常无法跨线程传递，必须在这里捕获后通过信号返回
        try:
            entries, problems = scan_folder(self.root)
            self.scan_done.emit({"entries": entries, "problems": problems}, None)
        except Exception as exc:
            self.scan_done.emit(None, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")


# ===========================================================================
# 四、主界面
# ===========================================================================

class ResultTextEdit(QPlainTextEdit):
    """结果展示框（只读），在纯文本基础上提供两项增强：

    1. 支持按行范围着色：新增区块绿色、减少区块红色，更醒目；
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
        self.on_jump_clicked = None            # 主窗口设置的跳转回调(传入行文本)
        self.jump_lines: set[int] = set()       # 需要显示跳转按钮的行号(0 基)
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
        doc = self.document()
        for line_no in self.jump_lines:
            block = doc.findBlockByNumber(line_no)
            if not block.isValid():
                continue
            # blockBoundingGeometry 已返回视口坐标，自动含滚动偏移，无需再减 contentOffset
            geo = self.blockBoundingGeometry(block)
            y = int(geo.y() + (geo.height() - self.BTN_H) / 2)
            # 所有按钮统一右对齐成一列，整齐落在结果区最后端
            x = self.viewport().width() - self.BTN_W - 10
            rects[line_no] = QRect(x, y, self.BTN_W, self.BTN_H)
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
                if block.isValid() and self.on_jump_clicked:
                    self.on_jump_clicked(block.text())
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


class FolderDiffApp(QWidget):
    """主窗口：支持拖拽 / 按钮选择文件夹，提供扫描、对比、复制三个操作。"""

    def __init__(self):
        super().__init__()
        self.folder: str = ""          # 当前目标文件夹（绝对路径）
        self.worker: ScanWorker | None = None
        self.pending_action: str = ""  # "record" 或 "compare"，用于回调分发
        self.init_ui()

    # -------------------------------------------------- 界面搭建 ----------
    def init_ui(self) -> None:
        self.setWindowTitle(APP_NAME)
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
        hl.addStretch(1)
        tip = QLabel("把文件夹拖进窗口即可开始")
        tip.setObjectName("headerTip")
        hl.addWidget(tip)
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
        self.btn_compare.setToolTip("与历史快照对比，列出新增和减少的文件")
        self.btn_compare.clicked.connect(self.compare)
        button_row.addWidget(self.btn_scan)
        button_row.addWidget(self.btn_compare)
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
            '<span style="color:#2b6cb0">↗ 可跳转</span>'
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
            "③ 文件夹内容变化后 → 点击【对比差异】查看新增 / 减少列表")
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
            QLabel#headerTip {
                color:#dbe9f8; font-size:11px; background:#1e4b7d;
                border-radius:12px; padding:4px 12px;
            }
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
        self.result_box.setPlainText(text)

    def colorize_lines(self, green_lines=None, red_lines=None) -> None:
        """给指定行号(0 基)的文本着色：新增用绿色、减少用红色。

        通过 QTextCursor 选中整行后设置字符格式，不影响纯文本内容，
        因此"复制全部结果"拿到的仍是无格式纯文本路径。
        """
        green_lines = green_lines or []
        red_lines = red_lines or []
        doc = self.result_box.document()
        for color, line_nos in ((QColor("#277a3b"), green_lines),
                                (QColor("#c53030"), red_lines)):
            fmt = QTextCharFormat()
            fmt.setForeground(color)
            for line_no in line_nos:
                block = doc.findBlockByNumber(line_no)
                if not block.isValid():
                    continue
                cursor = QTextCursor(doc)
                # 显式选中从行首到行尾（含换行符），确保整行格式被覆盖
                cursor.setPosition(block.position())
                cursor.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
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
        """扫描期间禁用所有按钮并显示等待光标。"""
        for button in (self.btn_choose, self.btn_scan, self.btn_compare,
                       self.btn_copy, self.btn_clear, self.btn_delete_history):
            button.setEnabled(not busy)
        if busy:
            QApplication.setOverrideCursor(Qt.WaitCursor)
        else:
            QApplication.restoreOverrideCursor()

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
        """启动后台扫描线程。"""
        if not self.check_folder():
            return
        self.set_busy(True)
        self.set_result(f"正在扫描：{self.folder}\n文件较多时可能需要几秒，请稍候……")
        self.worker = ScanWorker(self.folder, self)
        self.worker.scan_done.connect(self.on_scan_done)
        self.worker.start()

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
        if warning:
            lines += ["", "⚠ " + warning]
        if problems:
            lines += ["", f"⚠ 有 {len(problems)} 项无法访问，已跳过："]
            lines += ["    " + item for item in problems[:20]]
            if len(problems) > 20:
                lines.append(f"   …… 其余 {len(problems) - 20} 项已省略")
        lines += ["", "现在可以点击【对比差异】查看文件 / 文件夹变化。"]
        self.set_result("\n".join(lines))
        self.set_status(f"已记录 {file_count} 个文件、{dir_count} 个文件夹 → {db_path}")

    # -------------------------------------------------- 对比差异 ---------
    def do_compare(self, current_entries: dict, problems: list[str]) -> None:
        """以相对路径为基准对比当前快照与历史快照。

        文件与文件夹（含空文件夹）统一参与对比：
        新增 = 当前有、历史无；减少 = 历史有、当前无。
        输出时每个条目独占一行，均为可直接复制的完整绝对路径。
        """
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
        # 兼容旧版快照：旧格式的值没有 "type" 字段，一律当作文件
        history_rel = set(history_entries.keys())
        current_rel = set(current_entries.keys())

        added_rel = current_rel - history_rel
        removed_rel = history_rel - current_rel

        # 排序方便人工核对 / 复制：保留 (绝对路径, 类型) 以便区分文件与文件夹
        added_items = sorted(
            ((to_absolute(self.folder, rel), current_entries[rel].get("type"))
             for rel in added_rel),
            key=lambda item: item[0].lower(),
        )
        removed_items = sorted(
            ((to_absolute(self.folder, rel), history_entries[rel].get("type"))
             for rel in removed_rel),
            key=lambda item: item[0].lower(),
        )
        added = [path for path, _ in added_items]
        removed = [path for path, _ in removed_items]

        # 分别统计文件 / 文件夹数量，便于了解变化构成
        added_files = sum(1 for _, kind in added_items if kind == "file")
        removed_files = sum(1 for _, kind in removed_items if kind == "file")
        added_dirs = len(added_items) - added_files
        removed_dirs = len(removed_items) - removed_files

        last_scan = str(entry.get("last_scan", "")).replace("T", " ")
        lines = [
            "=" * 62,
            "文件夹变化对比结果",
            "=" * 62,
            f"文件夹：{self.folder}",
            f"对比时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"历史记录时间：{last_scan}",
            f"当前记录数：{len(current_entries)}    历史记录数：{len(history_entries)}",
            "",
            f"【新增文件列表】（{len(added)} 个：{added_files} 文件 / {added_dirs} 文件夹）",
        ]

        # 记录各区块标题与条目的行号(0 基)，供着色与跳转按钮使用
        green_lines = [len(lines) - 1]        # 新增标题行
        jump_lines: set[int] = set()           # 每条新增条目都显示"↗跳转"按钮
        if added_items:
            for path, _kind in added_items:
                line_no = len(lines)
                green_lines.append(line_no)
                jump_lines.add(line_no)
                lines.append(path)
        else:
            lines.append("（无）")

        lines += ["", f"【减少文件列表】（{len(removed)} 个：{removed_files} 文件 / {removed_dirs} 文件夹）"]
        red_lines = [len(lines) - 1]          # 减少标题行
        if removed_items:
            for _path, _kind in removed_items:
                red_lines.append(len(lines))
                lines.append(_path)
        else:
            lines.append("（无）")

        if problems:
            lines += ["", f"⚠ 扫描时有 {len(problems)} 项无法访问，这些位置的文件可能未被计入："]
            lines += ["    " + item for item in problems[:10]]
            if len(problems) > 10:
                lines.append(f"    …… 其余 {len(problems) - 10} 项已省略")
        if warning:
            lines += ["", "⚠ " + warning]
        lines += ["", "提示：绿色为新增、红色为减少；点新增条目右侧的【↗ 跳转】按钮可在资源管理器中定位并选中；"
                      "每行均为完整绝对路径，可直接复制用于网盘同步任务。"]

        self.set_result("\n".join(lines))
        # 应用颜色（set_result 会先清空按钮行集合，因此这里在之后设置）
        self.colorize_lines(green_lines=green_lines, red_lines=red_lines)
        self.result_box.jump_lines = jump_lines
        self.result_box.viewport().update()  # 触发重绘，画出跳转按钮
        self.set_status(f"对比完成：新增 {len(added)} 项，减少 {len(removed)} 项")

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
        self.set_status("结果已清空。")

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
