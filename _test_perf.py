# -*- coding: utf-8 -*-
"""扫描性能优化的回归测试（不启动 GUI，不碰用户历史数据）。

运行：python _test_perf.py
"""

import builtins
import os
import tempfile
import time

import main

root = tempfile.mkdtemp(prefix="fd_perf_test_")
os.makedirs(os.path.join(root, "sub"), exist_ok=True)


def w(rel, data):
    path = os.path.join(root, rel.replace("/", os.sep))
    with open(path, "wb") as fh:
        fh.write(data)
    return path


ok = True


def check(name, cond, detail=""):
    global ok
    ok = ok and bool(cond)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


# 1. 首次扫描 + 进度回调
progress = []
first, problems = main.scan_folder(root, progress=progress.append)
check("首次扫描记录空目录", len(first) == 1, f"条目={len(first)}")
check("空目录被记录", "sub" in first and first["sub"]["type"] == "dir")

w("sub/a.bin", b"A" * 4096)
w("sub/b.bin", b"B" * 4096)
progress.clear()
first, _ = main.scan_folder(root, progress=progress.append)
check("文件条目含哈希类型", all(
    first[r]["hash_kind"] == "full" for r in ("sub/a.bin", "sub/b.bin")))
check("进度回调被触发", bool(progress), f"最后={progress[-1] if progress else None}")

# 2. 复用哈希：内容与时间戳均不变时不应重新读文件
original_open = builtins.open
calls = []


def counting_open(path, mode="r", *args, **kwargs):
    if path.endswith(("a.bin", "b.bin")) and "b" in mode:
        calls.append(path)
    return original_open(path, mode, *args, **kwargs)


builtins.open = counting_open
try:
    second, _ = main.scan_folder(root, previous_entries=first)
finally:
    builtins.open = original_open
check("未变化的文件不再读内容", not calls, f"open 次数={len(calls)}")
check("复用后哈希完全一致", all(
    second[r]["sha256"] == first[r]["sha256"] for r in ("sub/a.bin", "sub/b.bin")))

# 3. 变化的文件才重新算哈希，且能被识别为修改
w("sub/a.bin", b"A" * 4096 + b"changed")
third, _ = main.scan_folder(root, previous_entries=second)
d = main.diff_snapshots(second, third)
check("变化文件被识别为修改", d["modified"] == ["sub/a.bin"], str(d["modified"]))
check("未变化文件不误报", not d["added"] and not d["removed"])

# 4. 采样哈希：超过上限的文件用 full/sample 区分，类型不同不直接比较
old_limit = main.HASH_MAX_BYTES
try:
    main.HASH_MAX_BYTES = 1024
    digest, kind = main.compute_file_hash(os.path.join(root, "sub", "b.bin"), 4096)
    check("超大文件使用多点采样哈希",
          kind == main.HASH_KIND_SAMPLE and len(digest) == 64, kind)
    mixed = main.diff_snapshots(
        {"x.bin": {"type": "file", "size": 4096, "mtime": 1, "ctime": 1,
                   "sha256": "FULLHASH"}},
        {"x.bin": {"type": "file", "size": 4096, "mtime": 1, "ctime": 1,
                   "sha256": "SAMPLEHASH", "hash_kind": "sample5"}})
    check("全文/采样哈希不同类时回退时间判定", not mixed["modified"])
    mixed_old = main.diff_snapshots(
        {"x.bin": {"type": "file", "size": 4096, "mtime": 1, "ctime": 1,
                   "sha256": "OLDSAMPLE", "hash_kind": "sample"}},
        {"x.bin": {"type": "file", "size": 4096, "mtime": 1, "ctime": 1,
                   "sha256": "NEWSAMPLE", "hash_kind": "sample5"}})
    check("新旧采样算法升级后不互相误判", not mixed_old["modified"])
finally:
    main.HASH_MAX_BYTES = old_limit

# 5. 取消扫描
cancelled = main.scan_folder(root, is_cancelled=lambda: True) if False else None
try:
    main.scan_folder(root, is_cancelled=lambda: True)
    check("取消信号能中止扫描", False, "未抛 ScanCancelled")
except main.ScanCancelled:
    check("取消信号能中止扫描", True)

# 6. 大文件采样哈希耗时与文件大小无关（上限内/外各 100 次）
big = os.path.join(root, "big.bin")
with open(big, "wb") as fh:
    fh.write(b"X" * (256 * 1024))
t0 = time.perf_counter()
for _ in range(100):
    main.compute_file_hash(big, 256 * 1024)
small_time = time.perf_counter() - t0
main.HASH_MAX_BYTES = 1024
t0 = time.perf_counter()
for _ in range(100):
    main.compute_file_hash(big, 256 * 1024)
sample_time = time.perf_counter() - t0
main.HASH_MAX_BYTES = old_limit
check("采样哈希明显快于全文哈希", sample_time < small_time,
      f"全文 {small_time:.3f}s / 采样 {sample_time:.3f}s")

# 7. 视频文件：低于通用大文件阈值也走采样，且中段改动能被发现
old_max = main.HASH_MAX_BYTES
old_media = main.MEDIA_HASH_MAX_BYTES
old_window = main.SAMPLE_WINDOW
try:
    main.HASH_MAX_BYTES = 10 * 1024 * 1024
    main.MEDIA_HASH_MAX_BYTES = 1024
    main.SAMPLE_WINDOW = 1024
    video = os.path.join(root, "clip.mp4")
    data = bytearray(os.urandom(64 * 1024))
    with open(video, "wb") as fh:
        fh.write(data)
    vh1, vkind = main.compute_file_hash(video, len(data))
    check("视频文件走多点采样", vkind == main.HASH_KIND_SAMPLE, vkind)
    data[32 * 1024] ^= 0xFF  # 修改采样点覆盖到的中段位置
    with open(video, "wb") as fh:
        fh.write(data)
    vh2, _ = main.compute_file_hash(video, len(data))
    check("视频中段改动能被采样发现", vh2 != vh1)
    check("视频扩展名识别（大小写不敏感）",
          main.is_video_file("A.MKV") and not main.is_video_file("notes.txt"))
finally:
    main.HASH_MAX_BYTES = old_max
    main.MEDIA_HASH_MAX_BYTES = old_media
    main.SAMPLE_WINDOW = old_window

print("\n结论：" + ("全部通过 ✅" if ok else "存在失败 ❌"))
raise SystemExit(0 if ok else 1)
