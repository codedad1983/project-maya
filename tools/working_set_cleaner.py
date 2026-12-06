#!/usr/bin/env python3
"""清理指定进程的驻留内存（Windows 工作集 / Linux RSS / macOS 常驻页）。

公共 API：
    from working_set_cleaner import clean
    clean(pid)                          # 只执行清理，无返回值；不读取内存数据

命令行用法：
    python tools/working_set_cleaner.py 1234
    python tools/working_set_cleaner.py maya-hy4.exe --all
    python tools/working_set_cleaner.py 1234 --dry-run

依赖：psutil（进程枚举、内存读数、文件映射列表）。
      POSIX 的 madvise / process_madvise 无第三方封装，用 ctypes 调 libc。

平台实现：
    Windows  SetProcessWorkingSetSizeEx(h, -1, -1)
    Linux    自身进程 madvise(MADV_DONTNEED)；其他进程 process_madvise(MADV_PAGEOUT)
    macOS    自身进程 madvise(MADV_FREE)；无公开跨进程接口

POSIX 只处理文件映射：MADV_DONTNEED 对私有匿名页会清零数据，不能碰。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import platform
import sys
import time

import psutil

IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
IS_MAC = sys.platform == "darwin"


# ---------------------------------------------------------------- 公共 API

def clean(pid: int) -> None:
    """清理 PID 的驻留内存，不读取也不返回内存数据。

    失败时抛出 OSError / RuntimeError。macOS 上传入非自身 PID 会报 RuntimeError。
    """
    if IS_WIN:
        _trim_windows(pid)
    else:
        _trim_posix(pid)


# ---------------------------------------------------------------- 内部工具

def _resolve(specs: list[str], all_matches: bool) -> list[tuple[int, str]]:
    procs = sorted((p.pid, p.info["name"]) for p in
                   psutil.process_iter(["pid", "name"]) if p.info["name"])
    by_pid = dict(procs)
    picked: dict[int, str] = {}
    for spec in specs:
        if spec.isdigit():
            pid = int(spec)
            if pid not in by_pid:
                raise ValueError(f"找不到 PID {pid}")
            picked[pid] = by_pid[pid]
            continue
        needle = spec.lower().removesuffix(".exe")
        hits = [(pid, name) for pid, name in procs
                if name.lower().removesuffix(".exe") == needle]
        if not hits:
            raise ValueError(f"找不到进程名 {spec!r}")
        if len(hits) > 1 and not all_matches:
            found = ", ".join(f"{pid}({name})" for pid, name in hits)
            raise ValueError(f"{spec!r} 匹配多个进程：{found}；用 PID 指定或加 --all")
        picked.update(hits)
    if not picked:
        raise ValueError("没有指定目标进程")
    return sorted(picked.items())


def _mem_info(pid: int) -> tuple[int, int]:
    mi = psutil.Process(pid).memory_info()
    return mi.rss, getattr(mi, "private", getattr(mi, "vms", 0))


def _mib(n: int) -> str:
    return f"{n / 1048576:,.1f} MiB"


# ---------------------------------------------------------------- Windows

def _trim_windows(pid: int) -> None:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.SetProcessWorkingSetSizeEx.argtypes = [ctypes.c_void_p, ctypes.c_size_t,
                                                ctypes.c_size_t, ctypes.c_ulong]
    k32.SetProcessWorkingSetSizeEx.restype = ctypes.c_bool
    h = k32.OpenProcess(0x0100, False, pid)             # PROCESS_SET_QUOTA
    if not h:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        minus_one = ctypes.c_size_t(-1).value
        if not k32.SetProcessWorkingSetSizeEx(h, minus_one, minus_one, 0):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(h)


# ---------------------------------------------------------------- POSIX

class _IOVec(ctypes.Structure):
    _fields_ = [("iov_base", ctypes.c_void_p), ("iov_len", ctypes.c_size_t)]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def _file_maps(pid: int) -> list[tuple[int, int]]:
    """返回文件映射的 (addr, length)，跳过匿名/特殊映射。"""
    out: list[tuple[int, int]] = []
    for m in psutil.Process(pid).memory_maps():
        path = getattr(m, "path", "") or ""
        if not path or path.startswith("["):
            continue
        lo, hi = m.addr
        lo = int(lo, 16) if isinstance(lo, str) else int(lo)
        hi = int(hi, 16) if isinstance(hi, str) else int(hi)
        if hi > lo:
            out.append((lo, hi - lo))
    return out


def _syscall_nr(name: str) -> int:
    machine = platform.machine().lower()
    if machine not in ("x86_64", "amd64", "aarch64", "arm64"):
        raise RuntimeError(f"无法确定 {name} 的 syscall 号（{machine}）")
    return {"pidfd_open": 434, "process_madvise": 440}[name]


def _pidfd_open(pid: int) -> int:
    libc = _libc()
    fn = getattr(libc, "pidfd_open", None)
    if fn is not None:
        fn.argtypes, fn.restype = [ctypes.c_int, ctypes.c_uint], ctypes.c_int
        fd = fn(pid, 0)
    else:
        libc.syscall.restype = ctypes.c_long
        fd = libc.syscall(_syscall_nr("pidfd_open"), pid, 0, 0)
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, f"pidfd_open: {os.strerror(err)}")
    return int(fd)


def _trim_linux_other(pid: int, ranges: list[tuple[int, int]]) -> None:
    """跨进程只能 COLD/PAGEOUT/WILLNEED/COLLAPSE；PAGEOUT=21 非破坏性。"""
    libc = _libc()
    fd = _pidfd_open(pid)
    try:
        arr = (_IOVec * len(ranges))(*[_IOVec(ctypes.c_void_p(a), n)
                                       for a, n in ranges])
        fn = getattr(libc, "process_madvise", None)
        if fn is not None:
            fn.argtypes = [ctypes.c_int, ctypes.POINTER(_IOVec), ctypes.c_size_t,
                           ctypes.c_int, ctypes.c_uint]
            fn.restype = ctypes.c_ssize_t
            rc = fn(fd, arr, len(arr), 21, 0)
        else:
            libc.syscall.restype = ctypes.c_long
            rc = libc.syscall(_syscall_nr("process_madvise"), fd, ctypes.byref(arr),
                              len(arr), 21, 0)
        if rc < 0:                         # 成功时返回处理字节数，不是 0
            err = ctypes.get_errno()
            raise OSError(err, f"process_madvise: {os.strerror(err)}")
    finally:
        os.close(fd)


def _trim_posix(pid: int) -> None:
    ranges = _file_maps(pid)
    if not ranges:
        raise RuntimeError("没有可安全清理的文件映射")
    if pid == os.getpid():
        # Linux MADV_DONTNEED=4；macOS MADV_FREE=5（均只用于文件映射）
        advice = 4 if IS_LINUX else 5
        libc = _libc()
        libc.madvise.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        libc.madvise.restype = ctypes.c_int
        for addr, length in ranges:
            if libc.madvise(ctypes.c_void_p(addr), length, advice) != 0:
                err = ctypes.get_errno()
                raise OSError(err, f"madvise: {os.strerror(err)}")
        return
    if IS_LINUX:
        _trim_linux_other(pid, ranges)
        return
    raise RuntimeError("macOS 无公开跨进程清理接口；只能传入脚本自身 PID")


# ---------------------------------------------------------------- 命令行入口

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="清理指定进程的驻留内存（跨平台）")
    ap.add_argument("targets", nargs="+", help="PID 或进程名（可多个）")
    ap.add_argument("--all", action="store_true", help="同名进程全部处理")
    ap.add_argument("--dry-run", action="store_true", help="只显示信息，不清空")
    args = ap.parse_args()

    label = "工作集" if IS_WIN else "RSS"
    try:
        targets = _resolve(args.targets, args.all)
    except (ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(2)

    rc = 0
    for pid, name in targets:
        try:
            if args.dry_run:
                before, private = _mem_info(pid)
                extra = f"  私有 {_mib(private)}" if private else ""
                print(f"{pid:>7} {name:<28} {label} {_mib(before)}{extra} (dry-run)")
                continue
            before = _mem_info(pid)[0]
            clean(pid)                             # 清理本身不读内存，读数由 CLI 负责
            time.sleep(0.15)                       # 等内核更新驻留统计
            after = _mem_info(pid)[0]
            print(f"{pid:>7} {name:<28} {label} {_mib(before)} -> {_mib(after)} "
                  f"(减少 {_mib(max(before - after, 0))})")
        except Exception as exc:                       # 单进程失败不中断
            print(f"{pid:>7} {name:<28} 失败：{exc}", file=sys.stderr)
            rc = 1
    sys.exit(rc)
