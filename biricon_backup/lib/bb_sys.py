# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operating system helpers of Biricon Backup. No Odoo import.

Everything that differs between POSIX and Windows lives here: detaching a
child process, stopping it, testing whether a process is alive, lowering the
priority.  The Windows branches follow the documented Win32 calls but were
NOT run on Windows by the authors (see the manual, "Windows").
"""
import os
import platform
import signal
import subprocess
import sys

WINDOWS = os.name == "nt"

# Win32 constants
_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_PROCESS_MODE_BACKGROUND_BEGIN = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def start_optionen(windows=None):
    """Keyword arguments for ``subprocess.Popen`` that put the child into its
    own session (POSIX) or process group without a console window (Windows)."""
    windows = WINDOWS if windows is None else windows
    if windows:
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {"start_new_session": True}


def wurzel_verzeichnis():
    """A working directory that always exists and is never unmounted."""
    return os.environ.get("SystemRoot", "C:\\") if WINDOWS else "/"


def gruppe_beenden(p, hart=False):
    """Stop a child started with :func:`start_optionen` and its children."""
    if p.poll() is not None:
        return
    try:
        if WINDOWS:
            if hart:
                p.kill()
            else:
                p.terminate()
        else:
            os.killpg(p.pid, signal.SIGKILL if hart else signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass


def pid_lebt(pid):
    """True if a process with this id exists (a zombie counts as dead)."""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if WINDOWS:
        return _pid_lebt_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def _pid_lebt_windows(pid):      # pragma: no cover - not run on Windows by the authors
    # os.kill(pid, 0) must not be used on Windows: signal 0 is CTRL_C_EVENT there
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    except Exception:
        return False


def prioritaet_senken(speicher_mb=None):
    """Lowest CPU and I/O priority for this process and its children.

    POSIX: nice 19, I/O class idle, address space limit, oom_score_adj +500.
    Windows: BELOW_NORMAL priority class and background mode (low I/O and
    memory priority); no memory limit.  Returns what was achieved."""
    if WINDOWS:
        return _prioritaet_windows()
    erreicht = {}
    try:
        os.nice(19 - os.nice(0))
        erreicht["nice"] = os.nice(0)
    except OSError:
        erreicht["nice"] = None
    erreicht["ionice"] = _ionice_idle()
    if speicher_mb:
        try:
            import resource
            grenze = int(speicher_mb) * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (grenze, grenze))
            erreicht["rlimit_as_mb"] = int(speicher_mb)
        except (ImportError, ValueError, OSError):
            erreicht["rlimit_as_mb"] = None
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("500")
        erreicht["oom_score_adj"] = 500
    except OSError:
        erreicht["oom_score_adj"] = None
    return erreicht


def _prioritaet_windows():      # pragma: no cover - not run on Windows by the authors
    erreicht = {"nice": None, "ionice": None, "rlimit_as_mb": None, "oom_score_adj": None,
                "windows": None}
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetCurrentProcess()
        if k.SetPriorityClass(h, _BELOW_NORMAL_PRIORITY_CLASS):
            erreicht["windows"] = "below_normal"
        if k.SetPriorityClass(h, _PROCESS_MODE_BACKGROUND_BEGIN):
            erreicht["windows"] = "background"
            erreicht["ionice"] = "background"
    except Exception:
        pass
    return erreicht


def _ionice_idle():
    """ioprio_set(IOPRIO_WHO_PROCESS, 0, IDLE) - children inherit it."""
    try:
        import ctypes
        nr = {"x86_64": 251, "aarch64": 30, "i686": 289, "armv7l": 314}.get(platform.machine())
        if nr and sys.platform.startswith("linux"):
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.syscall(nr, 1, 0, 3 << 13) == 0:
                return "idle"
    except Exception:
        pass
    try:
        r = subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())],
                           capture_output=True, timeout=5)
        return "idle" if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def kopier_befehl(quelle_muster, ziel_muster):
    """Shell command copying one file, for PostgreSQL's ``restore_command``."""
    if WINDOWS:
        return 'copy "%s" "%s"' % (quelle_muster.replace("/", "\\\\"), ziel_muster)
    return 'cp "%s" "%s"' % (quelle_muster, ziel_muster)


def odoo_sh():
    """True on Odoo.sh (the platform sets ODOO_STAGE in every container)."""
    return bool(os.environ.get("ODOO_STAGE"))
