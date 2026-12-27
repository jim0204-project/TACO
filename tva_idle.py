"""電腦閒置才分析：有人在用滑鼠或鍵盤時先停下，閒置夠久再接著做（設定 → 執行時段）。

- 模型分析：在兩次呼叫模型之間停下（core.Job.check 會等）
- 語音辨識／抽畫面：另外的程序，直接凍結、之後解凍，不用重做
"""
import ctypes
import os
import threading
import time
from ctypes import wintypes

import tva_config as config

WIN = os.name == "nt"
BUSY = threading.Event()      # 有人在用電腦（而且設定有開）


class _LastInput(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class _Proc(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("parent", wintypes.DWORD), ("pri", wintypes.LONG), ("flags", wintypes.DWORD), ("exe", ctypes.c_char * 260)]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("t1", ctypes.c_int64), ("t2", ctypes.c_int64), ("LimitFlags", wintypes.DWORD), ("min", ctypes.c_size_t),
                ("max", ctypes.c_size_t), ("active", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                ("priority", wintypes.DWORD), ("sched", wintypes.DWORD)]


class _ExtLimit(ctypes.Structure):
    _fields_ = [("basic", _BasicLimit), ("io", ctypes.c_uint64 * 6), ("mem", ctypes.c_size_t * 4)]


if WIN:
    _k = ctypes.WinDLL("kernel32", use_last_error=True)
    _nt = ctypes.WinDLL("ntdll")
    _u = ctypes.WinDLL("user32")
    for _f in (_k.CreateToolhelp32Snapshot, _k.OpenProcess, _k.CreateJobObjectW):
        _f.restype = wintypes.HANDLE
    _k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k.CloseHandle.argtypes = [wintypes.HANDLE]
    _k.Process32First.argtypes = _k.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Proc)]
    _nt.NtSuspendProcess.argtypes = _nt.NtResumeProcess.argtypes = [wintypes.HANDLE]


def cfg() -> dict:
    return config.personal("idle")


def idle_seconds() -> float:
    """滑鼠、鍵盤多久沒動了；查不到就當作沒人在用"""
    if not WIN:
        return 1e9
    i = _LastInput(ctypes.sizeof(_LastInput), 0)
    if not _u.GetLastInputInfo(ctypes.byref(i)):
        return 1e9
    return ((_k.GetTickCount() - i.dwTime) & 0xFFFFFFFF) / 1000


def in_use() -> bool:
    c = cfg()
    return bool(c["enabled"]) and idle_seconds() < c["minutes"] * 60


def _tree(pid: int) -> list[int]:
    """這個程序和它開的所有子程序"""
    kids, h, e = {}, _k.CreateToolhelp32Snapshot(2, 0), _Proc()
    e.dwSize = ctypes.sizeof(_Proc)
    ok = _k.Process32First(h, ctypes.byref(e))
    while ok:
        kids.setdefault(e.parent, []).append(e.pid)
        ok = _k.Process32Next(h, ctypes.byref(e))
    _k.CloseHandle(h)
    out = [pid]
    for p in out:
        out += [c for c in kids.get(p, []) if c not in out]
    return out


def _each(pids, fn) -> None:
    for pid in pids:
        h = _k.OpenProcess(0x0800, False, pid)   # PROCESS_SUSPEND_RESUME
        if h:
            fn(h)
            _k.CloseHandle(h)


_job = None


def adopt(p) -> None:
    """可以凍結的程序：TACO 結束時一起結束，不會留下凍結的程序占著顯示卡"""
    global _job
    p.can_freeze, p.frozen = WIN, []
    if not WIN:
        return
    if _job is None:
        _job = _k.CreateJobObjectW(None, None)
        lim = _ExtLimit()
        lim.basic.LimitFlags = 0x2000            # KILL_ON_JOB_CLOSE
        _k.SetInformationJobObject(_job, 9, ctypes.byref(lim), ctypes.sizeof(lim))
    _k.AssignProcessToJobObject(_job, int(p._handle))


def freeze(p) -> None:
    if getattr(p, "can_freeze", False) and not p.frozen and p.poll() is None:
        p.frozen = _tree(p.pid)
        _each(p.frozen, _nt.NtSuspendProcess)


def thaw(p) -> None:
    if getattr(p, "frozen", None):
        _each(p.frozen, _nt.NtResumeProcess)
        p.frozen = []


def guard(running, on_change) -> None:
    """每 2 秒看一次。running()：進行中的工作；on_change(忙不忙)：狀態改變時通知"""
    while True:
        try:
            now = in_use()
            if now != BUSY.is_set():
                (BUSY.set if now else BUSY.clear)()
                on_change(now)
            for job in running():
                for p in list(job.procs):
                    (freeze if now else thaw)(p)
        except Exception as e:
            print("idle guard:", e)
        time.sleep(2)
