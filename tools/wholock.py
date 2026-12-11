"""查谁占着某个文件：走 Windows Restart Manager（rstrtmgr.dll）。

用法：  python _wholock.py "D:\\path\\to\\file.xlsx"
不给路径就用下面 DEFAULT 里的那个。
"""

import ctypes
import ctypes.wintypes as w
import os
import sys
from pathlib import Path

DEFAULT = str(Path(os.environ.get("MD32_PROJECT_DIR",
                                  Path(__file__).resolve().parent.parent / "md32_project"))
              / "副本cs1237温度校准.xlsx")


class RM_UNIQUE_PROCESS(ctypes.Structure):
    _fields_ = [("dwProcessId", w.DWORD), ("ProcessStartTime", w.FILETIME)]


class RM_PROCESS_INFO(ctypes.Structure):
    _fields_ = [("Process", RM_UNIQUE_PROCESS),
                ("strAppName", w.WCHAR * 256),
                ("strServiceShortName", w.WCHAR * 64),
                ("ApplicationType", ctypes.c_uint),
                ("AppStatus", w.ULONG),
                ("TSSessionId", w.ULONG),
                ("bRestartable", w.BOOL)]


def who_locks(path: str) -> int:
    if not os.path.exists(path):
        # Restart Manager 对不存在的路径只会返回 0 个占用，容易误判，先拦掉
        print(f"路径不存在：{path}")
        return -1
    rm = ctypes.WinDLL("rstrtmgr.dll")
    rm.RmStartSession.argtypes = [ctypes.POINTER(w.DWORD), w.DWORD,
                                  ctypes.POINTER(w.WCHAR * 256)]
    rm.RmRegisterResources.argtypes = [w.DWORD, w.UINT, ctypes.POINTER(w.LPCWSTR),
                                       w.UINT, ctypes.c_void_p, w.UINT, ctypes.c_void_p]
    rm.RmGetList.argtypes = [w.DWORD, ctypes.POINTER(w.UINT), ctypes.POINTER(w.UINT),
                             ctypes.POINTER(RM_PROCESS_INFO), ctypes.POINTER(w.ULONG)]
    rm.RmEndSession.argtypes = [w.DWORD]

    sess = w.DWORD()
    key = (w.WCHAR * 256)()
    if rm.RmStartSession(ctypes.byref(sess), 0, ctypes.byref(key)) != 0:
        raise SystemExit("RmStartSession 失败")
    files = (w.LPCWSTR * 1)(path)
    if rm.RmRegisterResources(sess, 1, files, 0, None, 0, None) != 0:
        raise SystemExit("RmRegisterResources 失败")

    need, count, reasons = w.UINT(0), w.UINT(0), w.ULONG(0)
    rc = rm.RmGetList(sess, ctypes.byref(need), ctypes.byref(count), None,
                      ctypes.byref(reasons))
    if rc == 234 and need.value:                      # ERROR_MORE_DATA
        arr = (RM_PROCESS_INFO * need.value)()
        count = w.UINT(need.value)
        rm.RmGetList(sess, ctypes.byref(need), ctypes.byref(count), arr,
                     ctypes.byref(reasons))
        print(f"占用进程 {count.value} 个：")
        for i in range(count.value):
            p = arr[i]
            print(f"  PID {p.Process.dwProcessId:<6} {p.strAppName:<44} type={p.ApplicationType}")
    else:
        print("没有进程占用该文件")
    rm.RmEndSession(sess)
    return count.value


if __name__ == "__main__":
    n = who_locks(sys.argv[1] if len(sys.argv) > 1 else DEFAULT)
    sys.exit(2 if n < 0 else 0)
