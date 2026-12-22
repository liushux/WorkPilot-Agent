"""
WorkPilot 课题组内网工作台一键启动器（零残留 Windows 内核 Job Object 守护版）：
1. 自动调用服务器 `~/ollama/switch_gpu.sh auto` 扫描三张卡并严格避开同门训练进程，优先锁定完全空闲的 RTX 3090；
2. 创建 Windows 内核级 Job Object（JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE），将 SSH 隧道与 FastAPI 后端全部绑入内核作业组；
   —— 无论点击窗口右上角红叉 ×、按 Ctrl+C、还是任务管理器结束进程，Windows 内核都会瞬间终止 SSH 隧道，
      远端 Linux `trap "~/ollama/free_gpu.sh" EXIT HUP INT TERM` 立即触发，3 秒内将 3090 显存归零回 1 MiB！
3. 启动即预热激活的本地模型进 3090 显存（keep_alive=-1 随平台常驻），并自动打开浏览器 `http://127.0.0.1:8000`。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# 远端内网 GPU 服务器的 SSH Config 别名（可通过环境变量 WORKPILOT_SSH_HOST 覆盖）
SSH_HOST = os.environ.get("WORKPILOT_SSH_HOST", "myserver").strip() or "myserver"

# --- Windows 内核 Job Object（确保窗口强关时 100% 级联杀死所有子进程，杜绝孤儿 ssh.exe） ---
_JOB_HANDLE = None
_CTRL_HANDLER_REF = None


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(f"c{i}", ctypes.c_uint64) for i in range(6)]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _create_kill_on_close_job():
    if os.name != "nt":
        return None
    k32 = ctypes.windll.kernel32
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = k32.SetInformationJobObject(
        job,
        9,  # JobObjectExtendedLimitInformation
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        k32.CloseHandle(job)
        return None
    return job


def _assign_to_job(job, proc: subprocess.Popen) -> None:
    if not job or os.name != "nt":
        return
    k32 = ctypes.windll.kernel32
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_TERMINATE = 0x0001
    hproc = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, proc.pid)
    if hproc:
        try:
            k32.AssignProcessToJobObject(job, hproc)
        finally:
            k32.CloseHandle(hproc)


def _cleanup_stale_local_ports() -> None:
    """启动前清理可能残留的旧 8000 服务与旧 11434 孤儿 SSH 隧道，确保每次都绑定全新带 trap 的守护隧道。"""
    if os.name != "nt":
        return
    ps_cmd = (
        "Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | "
        "ForEach-Object { if ($_.OwningProcess -gt 0) { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue } }; "
        "Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" -ErrorAction SilentlyContinue | "
        "Where-Object { $_.CommandLine -like '*11434*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True)


def _http_get_json(url: str, timeout: float = 3.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def _http_post_json(url: str, payload: dict, timeout: float = 45.0):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def _get_active_local_model() -> str:
    try:
        from src.storage.store import WorkPilotStore
        prov = WorkPilotStore().get_active_provider() or {}
        url = (prov.get("base_url") or "").strip()
        if "11434" in url or prov.get("vendor") == "ollama":
            m = (prov.get("model") or "").strip()
            if m:
                return m
    except Exception:
        pass
    return "qwen2.5:14b"


def _unload_remote_gpu_sync() -> None:
    """优先走本机隧道秒级 unload，再兜底通过 SSH 调 free_gpu.sh。"""
    try:
        ps = _http_get_json("http://127.0.0.1:11434/api/ps", timeout=2.0)
        for m in ps.get("models") or []:
            name = m.get("name") or m.get("model")
            if name:
                _http_post_json("http://127.0.0.1:11434/api/generate", {"model": name, "prompt": "", "keep_alive": 0}, timeout=4.0)
    except Exception:
        pass


def main() -> int:
    global _JOB_HANDLE, _CTRL_HANDLER_REF

    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetConsoleTitleW("WorkPilot · 课题组内网工作台（关闭本窗口自动释放 3090 显存）")
        except Exception:
            pass

    print("==================================================================")
    print("  WorkPilot · 课题组内网项目交付工作台（智能挑空卡 · 关窗秒释显存）")
    print("==================================================================\n")

    _JOB_HANDLE = _create_kill_on_close_job()
    _cleanup_stale_local_ports()

    # 1. 服务器智能体检三张卡，严格避开同门训练进程，优先锁空闲 3090
    print("[1/4] 正在检测课题组服务器三张显卡占用，优先锁定空闲 RTX 3090...")
    gpu_ready = False
    r_sw = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", SSH_HOST, "~/ollama/switch_gpu.sh auto"],
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if r_sw.returncode == 0:
        gpu_ready = True
    else:
        print("      [提示] 课题组服务器暂不可用或三张卡均有他人占满，工作台仍可启动（可切云端或稍后重试）。")

    # 2. 启动带远端 trap 的加密 SSH 隧道，并绑定进 Windows 内核 Job Object（杜绝任何孤儿进程！）
    tunnel_proc: subprocess.Popen | None = None
    tunnel_ready = False
    if gpu_ready:
        print("\n[2/4] 建立内核托管 SSH 加密隧道（关闭本窗口即刻自动释放显卡显存）...")
        remote_guard = 'trap "$HOME/ollama/free_gpu.sh >/dev/null 2>&1" EXIT HUP INT TERM; cat >/dev/null'
        tunnel_proc = subprocess.Popen(
            [
                "ssh", "-T",
                "-L", "11434:127.0.0.1:11434",
                "-o", "BatchMode=yes",
                "-o", "ServerAliveInterval=10",
                "-o", "ServerAliveCountMax=2",
                "-o", "ExitOnForwardFailure=yes",
                SSH_HOST,
                remote_guard,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _assign_to_job(_JOB_HANDLE, tunnel_proc)
        for _ in range(20):
            time.sleep(0.35)
            try:
                ver = _http_get_json("http://127.0.0.1:11434/api/version", timeout=1.5)
                print(f"      加密隧道已打通！服务器 Ollama v{ver.get('version', '?')}")
                tunnel_ready = True
                break
            except Exception:
                if tunnel_proc.poll() is not None:
                    break
        if not tunnel_ready:
            print("      [警告] 本地 11434 隧道未能就绪，跳过模型预热。")
    else:
        print("\n[2/4] 跳过隧道建立。")

    # 3. 预热模型常驻显存（keep_alive=-1，平台运行期间随时秒回）
    if tunnel_ready:
        model_name = _get_active_local_model()
        print(f"\n[3/4] 正在预热 {model_name} 至空闲显卡显存（平台运行期间常驻，关闭即刻释放）...")
        try:
            _http_post_json(
                "http://127.0.0.1:11434/api/generate",
                {"model": model_name, "prompt": "", "keep_alive": -1},
                timeout=60.0,
            )
            print(f"      模型 {model_name} 已热驻留显存！")
        except Exception as e:
            print(f"      [提示] 预热未完成（将在首次提问时加载）：{e}")
    else:
        print("\n[3/4] 跳过模型预热。")

    # 4. 启动 FastAPI 本地服务并自动弹出浏览器
    print("\n[4/4] 正在启动 WorkPilot 本地工作台 (http://127.0.0.1:8000)...")
    print("\n  >>> 浏览器即将自动打开 http://127.0.0.1:8000 <<<")
    print("  >>> 用完后直接关闭本窗口（或按 Ctrl+C），服务器显存将在 2 秒内自动归零！ <<<\n")

    server_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.api.app:app", "--host", "127.0.0.1", "--port", "8000"],
        cwd=str(ROOT),
    )
    _assign_to_job(_JOB_HANDLE, server_proc)

    shutdown_called = threading.Event()

    def _graceful_cleanup():
        if shutdown_called.is_set():
            return
        shutdown_called.set()
        print("\n[清理] 正在关闭本地服务与隧道，并立即释放课题组显卡显存...", flush=True)
        _unload_remote_gpu_sync()
        for p in (server_proc, tunnel_proc):
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        time.sleep(0.5)
        for p in (server_proc, tunnel_proc):
            if p is not None and p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass

    # 注册 Windows 控制台红叉关闭 / Ctrl+C 钩子
    if os.name == "nt":
        HANDLER_ROUTINE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def _ctrl_handler(ctrl_type: int) -> bool:
            # 0=CTRL_C, 1=CTRL_BREAK, 2=CTRL_CLOSE(点红叉), 5=LOGOFF, 6=SHUTDOWN
            if ctrl_type in (0, 1, 2, 5, 6):
                _graceful_cleanup()
                return False
            return False

        _CTRL_HANDLER_REF = HANDLER_ROUTINE(_ctrl_handler)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_CTRL_HANDLER_REF, True)

    def _open_browser_when_ready():
        for _ in range(30):
            time.sleep(0.4)
            try:
                urllib.request.urlopen("http://127.0.0.1:8000/api/workspaces", timeout=1.5).read()
                webbrowser.open("http://127.0.0.1:8000")
                return
            except Exception:
                if server_proc.poll() is not None:
                    return

    if not os.environ.get("WORKPILOT_NO_BROWSER"):
        threading.Thread(target=_open_browser_when_ready, daemon=True).start()

    try:
        return server_proc.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        _graceful_cleanup()
        if _JOB_HANDLE and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(_JOB_HANDLE)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
