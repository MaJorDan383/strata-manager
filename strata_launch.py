"""Where Strata lives and how to run it, shared by both halves of the plugin.

The agent half (``__init__.py``, gateway process) needs to start serving on a turn; the
dashboard half (``dashboard/plugin_api.py``, dashboard process) needs the same start for
the chip's Load action, and wants ``strata runtime status`` for diagnostics. Those are
separate processes, so this module is stdlib-only and importable by path: no Hermes
imports, no plugin host state, no settings lookups.

Everything funnels through Strata's *documented* CLI:

    <home>/control/python/python.exe <home>/control/strata.py runtime start --profile P

which is the same ``strata_control.runtime.start`` the desktop app's Start button runs
(``docs/MANAGEMENT_PROTOCOL.md``), so a server this plugin starts is indistinguishable
from one the app started. Nothing here parses or writes Strata's own profile/run-config
JSON: that is Strata's business, and a hand-written run config is exactly the kind of
second source of truth this plugin refuses to keep.

Two Windows details are load-bearing and kept with the code: ``hidden_popen_kwargs``
(why ``DETACHED_PROCESS`` is the wrong flag) and the bundled interpreter (why we do not
shell out to ``strata.cmd``).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

#: The engine port the Strata desktop app picks (host/server/native-control.mjs:
#: ``DEFAULT_PORT = 18500``, "18500+ range"). Only used when a base URL names none.
DEFAULT_PORT = 18500
#: The CLI's own default port (``strata launch`` --port 8080); probed as a second guess.
CLI_PORT = 8080
#: The app's configured port may drift upward when 18500 is taken ("18500+ range").
PORT_CANDIDATES = (DEFAULT_PORT, DEFAULT_PORT + 1, DEFAULT_PORT + 2, CLI_PORT, 8080 + 1)

_INTERPRETERS = (
    "control/python/python.exe",
    "control/python/bin/python3",
    "control/python/bin/python",
    "control/.venv/Scripts/python.exe",
    "control/.venv/bin/python",
)


def _windows_known_folders() -> list[Path]:
    """The REAL user folders via the shell API, ignoring a redirected environment.

    Some tools give a child a different ``LOCALAPPDATA``/``USERPROFILE`` (Unsloth Studio's
    sandbox does exactly this), and a plugin that trusts those variables then cannot see an
    install that is plainly there. ``SHGetKnownFolderPath`` answers from the logged-in
    profile, so it is right in both worlds. Stdlib only: ctypes ships with Python.
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_byte * 8)]

        def _guid(d1: int, d2: int, d3: int, tail: tuple) -> "GUID":
            return GUID(d1, d2, d3, (ctypes.c_byte * 8)(*tail))

        # FOLDERID_LocalAppData and FOLDERID_Profile, from KnownFolders.h.
        folders = (
            _guid(0xF1B32785, 0x6FBA, 0x4FCF, (0x9D, 0x55, 0x7B, 0x8E, 0x7F, 0x15, 0x70, 0x91)),
            _guid(0x5E6C858F, 0x0E22, 0x4760, (0x9A, 0xFE, 0xEA, 0x33, 0x17, 0xB6, 0x71, 0x73)),
        )
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

        out: list[Path] = []
        for folder in folders:
            raw = ctypes.c_wchar_p()
            hr = shell32.SHGetKnownFolderPath(ctypes.byref(folder), 0, None, ctypes.byref(raw))
            try:
                if hr == 0 and raw.value:
                    out.append(Path(raw.value))
            finally:
                if raw:
                    ole32.CoTaskMemFree(ctypes.cast(raw, ctypes.c_void_p))
        return out
    except Exception:  # health: allow BLE001
        return []


def find_home(explicit: str = "") -> Path | None:
    """The Strata install root: the folder that holds ``control/strata.py``.

    Checked in order: the plugin's ``strata_home`` setting, ``STRATA_HOME``, the
    desktop app's per-user install folder, the components folder, then a few CLI-only
    locations. Only a folder with a real ``control/strata.py`` is accepted, so a stale
    setting cannot make the plugin spawn the wrong interpreter.

    The per-user folder is looked up through the shell's known folders as well as through
    ``LOCALAPPDATA``: an inherited redirect (sandboxed child processes do this) would
    otherwise hide an install that is plainly on disk.
    """
    roots: list[Path] = []
    for cand in (explicit, os.environ.get("STRATA_HOME"), os.environ.get("STRATA_ROOT")):
        if cand:
            roots.append(Path(cand))

    bases: list[Path] = []
    for env_key in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(env_key)
        if base:
            bases.append(Path(base))
    known = _windows_known_folders()
    bases.extend(known)
    # FOLDERID_LocalAppData can fail to resolve in a redirected process context (measured:
    # HRESULT 0x80070002 while Profile resolves fine), so derive the standard layout too.
    bases.extend(folder / "AppData" / "Local" for folder in known)
    bases.append(Path.home())
    for base in bases:
        roots.append(base / "Programs" / "Strata")
        roots.append(base / "Strata")

    roots.extend([Path("/opt/strata"), Path("/usr/local/strata"),
                  Path.home() / ".local" / "share" / "strata"])

    seen: set[str] = set()
    for root in roots:
        try:
            resolved = root.expanduser().resolve()
        except OSError:
            continue
        key = str(resolved).lower()
        if key in seen:
            continue
        seen.add(key)
        if (resolved / "control" / "strata.py").is_file():
            return resolved
    return None


def interpreter(home: Path) -> Path | None:
    """Strata's own Python, the one its ``strata.cmd`` launcher prefers.

    Calling ``strata.cmd`` would put ``cmd.exe`` between us and the CLI: an extra shell
    to quote through and one more process that can flash a console. Running the bundled
    interpreter against ``strata.py`` directly is what the launcher does anyway (it sets
    ``PYTHONNOUSERSITE``/``PYTHONHOME``/``PYTHONPATH`` first -- ``cli_env`` does the same).
    """
    override = (os.environ.get("STRATA_PYTHON") or "").strip()
    if override and Path(override).is_file():
        return Path(override)
    for rel in _INTERPRETERS:
        cand = home / rel
        if cand.is_file():
            return cand
    return None


def cli_argv(home: Path, *args: str) -> list[str] | None:
    """``[python, strata.py, *args]``, or ``None`` when this install cannot run the CLI."""
    py = interpreter(home)
    if py is None:
        return None
    entry = home / "control" / "strata.py"
    if not entry.is_file():
        return None
    return [str(py), str(entry), *args]


def _windows_profile() -> Path | None:
    """The real user profile folder (FOLDERID_Profile) through the shell API.

    ``SHGetKnownFolderPath`` answers from the logged-in account, so it is right in a child
    whose ``USERPROFILE`` has been redirected to a sandbox (measured on this host: the env
    pointed at an Unsloth Studio sandbox folder while the shell still reported the real
    profile). Stdlib only.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_byte * 8)]

        profile = GUID(0x5E6C858F, 0x0E22, 0x4760,
                       (ctypes.c_byte * 8)(0x9A, 0xFE, 0xEA, 0x33, 0x17, 0xB6, 0x71, 0x73))
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        raw = ctypes.c_wchar_p()
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(profile), 0, None, ctypes.byref(raw))
        try:
            if hr == 0 and raw.value:
                return Path(raw.value)
        finally:
            if raw:
                ole32.CoTaskMemFree(ctypes.cast(raw, ctypes.c_void_p))
    except Exception:  # health: allow BLE001
        pass
    return None


def _real_user_env() -> dict:
    """Env overrides that point a Strata CLI child at the REAL user profile.

    Strata keeps its state in ``%USERPROFILE%\\.strata`` (``runtime_dir``), its profiles in
    ``%APPDATA%\\Strata\\profiles`` and its app install under ``%LOCALAPPDATA%``. A redirected
    ``USERPROFILE``/``APPDATA``/``LOCALAPPDATA`` (the Unsloth sandbox does this to child
    processes) makes the CLI see an empty profile store and a different install, so a start
    that the user's app could do would look impossible. Only the variables that disagree
    with the real profile are replaced, so a normal environment is untouched.
    """
    real = _windows_profile()
    if real is None:
        return {}
    out: dict = {}
    for key, value in (("USERPROFILE", real),
                       ("LOCALAPPDATA", real / "AppData" / "Local"),
                       ("APPDATA", real / "AppData" / "Roaming")):
        current = (os.environ.get(key) or "").strip()
        try:
            same = bool(current) and Path(current).resolve() == value.resolve()
        except OSError:
            same = False
        if not same:
            out[key] = str(value)
    return out


def real_profile() -> Path:
    """The logged-in user's profile folder, ignoring a redirected environment."""
    return _windows_profile() or Path.home()


def cli_env(extra: dict | None = None) -> dict:
    """Environment for a Strata CLI child: ours, minus Python path leaks.

    Hermes runs its own interpreter with ``PYTHONPATH``/``VIRTUAL_ENV`` pointing at the
    Hermes venv. A child inherits that and Strata's private runtime then imports Hermes's
    packages against its own stdlib, which fails in ways that look like Strata bugs. The
    launcher's own ``strata.cmd`` clears exactly these three for the bundled runtime; we
    do the same, plus ``PYTHONUTF8`` (its launcher sets that too, for non-ASCII paths).
    """
    env = {
        key: val
        for key, val in os.environ.items()
        if key.upper() not in (
            "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONNOUSERSITE",
            "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "PYTHONEXECUTABLE",
        )
    }
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # Point the child at the real profile when ours is redirected (see _real_user_env):
    # Strata's state, profiles and install all hang off those variables.
    env.update(_real_user_env())
    # A CLI-spawned server must never inherit the plugin's own "do not acquire" hints:
    # the desktop app sets these for its own children and launch already handles them.
    for noisy in ("STRATA_NO_ACQUIRE", "STRATA_QUIET"):
        env.pop(noisy, None)
    if extra:
        env.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return env


def hidden_popen_kwargs(*, minimized: bool = False) -> dict:
    """Windows flags that keep a spawned CLI from ever showing a console window.

    ``DETACHED_PROCESS`` gives the child *no* console, and Windows then **ignores**
    ``CREATE_NO_WINDOW`` -- so the first grandchild that wants a console (the engine, or
    any python subprocess) allocates a new, visible one. That is the pop-up window.
    ``CREATE_NO_WINDOW`` alone gives the child an *invisible* console that grandchildren
    inherit, so nothing pops up. Detaching was never what kept the server alive: on
    Windows a child outlives its parent regardless, and ``runtime start`` is explicitly a
    background service ("keeps serving after this terminal closes").

    ``STARTUPINFO``/``SW_HIDE`` mirrors what Strata's own launcher does for its engine.

    ``minimized=True`` is for the desktop *app*: instead of hiding its (GUI) window
    outright it starts minimized without activation (``SW_SHOWMINNOACTIVE``), so the app
    comes up in the taskbar without stealing focus or coming to the foreground. That is
    only a way to open quietly, not tray-only: Windows has no ``SW_HIDE``-to-tray flag and
    the shell has no CLI switch for it, so ``spawn_desktop_app`` follows the launch with
    the shell's own close button (``WM_CLOSE``), which hides the window to the tray when
    its "minimise to tray" preference (``shell-prefs.json`` ``tray: true``) is on.
    """
    if os.name != "nt":
        return {"start_new_session": True}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    kwargs: dict = {"creationflags": flags}
    startupinfo_factory = getattr(subprocess, "STARTUPINFO", None)
    startf_use_showwindow = getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
    if startupinfo_factory is not None:
        info = startupinfo_factory()
        info.dwFlags |= startf_use_showwindow
        if minimized:
            info.wShowWindow = getattr(subprocess, "SW_SHOWMINNOACTIVE", 7)
        else:
            info.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = info
    return kwargs


def port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    """Is *anything* listening on host:port, regardless of what it answers?

    The difference between "nothing is there" and "something is there but not answering
    yet" decides whether a start is needed at all. Strata's engine takes seconds to bind
    and load, so a mid-startup port that looks dead would otherwise trigger a second
    ``runtime start`` -- and Strata answers that with its own in-progress instance, not a
    duplicate, but the wasted waits are still real.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _last_json_line(text: str) -> object | None:
    """The CLI prints exactly one JSON object per ``--output json`` call, on its own line."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            return json.loads(line)
        except Exception:  # health: allow BLE001
            continue
    return None


def run_cli_json(home: Path | None, args: list[str], timeout: float = 30.0) -> tuple[bool, object]:
    """Run a read-only ``--output json`` CLI call and return ``(ok, payload_or_error)``.

    Used off the turn path only (profile discovery, diagnostics): a CLI child costs a
    full interpreter start (~0.4 s here) and must never sit in front of an API request.
    """
    if home is None:
        return False, "Strata install not found"
    argv = cli_argv(home, *args)
    if argv is None:
        return False, "no usable Strata interpreter under %s" % home
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=cli_env(), **hidden_popen_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, "strata %s timed out after %.0fs" % (" ".join(args), timeout)
    except Exception as exc:  # health: allow BLE001
        return False, "%s: %s" % (type(exc).__name__, exc)
    payload = _last_json_line(proc.stdout) or _last_json_line(proc.stderr)
    if proc.returncode != 0:
        detail = ""
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or "")
            elif err:
                detail = str(err)
        detail = detail or (proc.stderr or proc.stdout or "").strip()
        detail = " ".join(detail.splitlines()[-1:]).strip()
        return False, detail[:300] or ("exit %d" % proc.returncode)
    if payload is None:
        tail = (proc.stdout or "").strip().splitlines()
        return False, ("no JSON in output: %s" % (tail[-1][:200] if tail else "empty"))
    return True, payload


def spawn_runtime_start(home: Path | None, profile: str, wait_s: float = 300.0,
                        log_path: Path | None = None) -> tuple[bool, str]:
    """Start the saved profile as a background service. Returns ``(ok, error)``.

    Deliberately does **not** wait for the child: ``runtime start`` blocks until the
    instance is ready (up to ``--wait``), which is minutes for a large model, while
    ``pre_api_request`` is abandoned at the hook timeout. The CLI keeps running on its
    own, so abandoning the wait does not cancel the start -- the plugin polls ``/health``
    for a bounded window instead and the start finishes behind it.

    The child's output goes to *log_path* when given. That is the only place Strata's own
    reason for a refused start appears ("cannot read run config", "the port is held"), and
    a bare "--wait expired" would otherwise be all the user ever saw.
    """
    argv = cli_argv(home, "runtime", "start", "--profile", profile,
                    "--wait", str(int(wait_s)), "--output", "json")
    if argv is None:
        return False, "Strata install or interpreter not found under %s" % home
    handle = None
    try:
        if log_path is not None:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                handle = open(log_path, "wb")          # truncate: the last attempt is the
            except OSError:                            # one worth reading
                handle = None
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=handle if handle is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if handle is not None else subprocess.DEVNULL,
            close_fds=True,
            cwd=str(home),
            env=cli_env(),
            **hidden_popen_kwargs(),
        )
        return True, ""
    except Exception as exc:  # health: allow BLE001
        return False, ("%s: %s" % (type(exc).__name__, exc))[:300]
    finally:
        # Popen duplicated the descriptor; closing ours does not disturb the child.
        if handle is not None:
            try:
                handle.close()
            except Exception:  # health: allow BLE001
                pass


def read_tail(path: Path | None, max_chars: int = 240) -> str:
    """The last meaningful line of a spawn log, for reporting why a start failed.

    Strata's CLI prints one JSON object (``{"ok": false, "error": {...}}``) on failure and
    plain progress lines before that, so prefer the JSON error when one is present.
    """
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    payload = _last_json_line(text)
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:max_chars]
        if isinstance(err, str) and err:
            return err[:max_chars]
        if payload.get("ok") is False and payload.get("message"):
            return str(payload["message"])[:max_chars]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return (lines[-1][:max_chars] if lines else "")


def desktop_app_exe(home: Path | None) -> Path | None:
    """``strata-desktop.exe`` next to ``control/`` in the install, or None."""
    if home is None:
        return None
    for name in ("strata-desktop.exe", "strata-desktop"):
        cand = home / name
        if cand.is_file():
            return cand
    return None


def spawn_desktop_app(home: Path | None, log_path: Path | None = None) -> tuple[bool, str]:
    """Launch the Strata desktop app tray-only, without activation.

    ``SW_SHOWMINNOACTIVE`` puts the app in the taskbar without raising it, so nothing
    steals focus or moves the cursor, but it is still a taskbar window. The shell has no
    "start in tray" switch and Windows has no show-window flag for the tray, so as soon
    as the app's window exists the launcher posts ``WM_CLOSE`` to it -- the same message
    the window's close button sends. With ``tray: true`` in ``shell-prefs.json`` (read
    once by the shell at start) the shell answers by hiding the window and staying alive
    in the tray, its host on 47831 and any model it loads still running. With the
    preference off the close would quit the app, so nothing is posted then and the app
    stays minimized. The wait/close runs on a daemon thread so a slow window creation
    never delays the turn hook or the dashboard worker that called this.

    ``CREATE_NO_WINDOW`` is still right here: it shapes the *console* the node host
    inherits, while ``STARTUPINFO``/``SW_SHOWMINNOACTIVE`` shapes the app's own window.
    Detached-start semantics are not needed: the app outlives this process on Windows,
    like ``runtime start`` does.
    """
    exe = desktop_app_exe(home)
    if exe is None:
        return False, "strata-desktop.exe not found under %s" % home
    handle = None
    env = cli_env()
    try:
        if log_path is not None:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                handle = open(log_path, "ab")                 # append: an app restart keeps
            except OSError:                                   # the previous crash's tail
                handle = None
        proc = subprocess.Popen(
            [str(exe)],
            stdin=subprocess.DEVNULL,
            stdout=handle if handle is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if handle is not None else subprocess.DEVNULL,
            close_fds=True,
            cwd=str(home),
            env=env,
            **hidden_popen_kwargs(minimized=True),
        )
        if os.name == "nt" and tray_enabled(env):
            threading.Thread(target=close_app_window_to_tray, args=(proc.pid,),
                             name="strata-park-in-tray", daemon=True).start()
        return True, ""
    except Exception as exc:  # health: allow BLE001
        return False, ("%s: %s" % (type(exc).__name__, exc))[:300]
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:  # health: allow BLE001
                pass


def desktop_data_dir(env: dict | None = None) -> Path:
    """The desktop app's data folder -- where it reads ``shell-prefs.json`` at start.

    ``STRATA_DESKTOP_DATA_DIR`` overrides it (the shell checks it first); otherwise it is
    ``%LOCALAPPDATA%\\Strata`` on Windows. The same env the child is given is used, so a
    redirected profile is seen the way the app will see it.
    """
    source = os.environ if env is None else env
    override = str(source.get("STRATA_DESKTOP_DATA_DIR") or "").strip()
    if override:
        return Path(override)
    local = str(source.get("LOCALAPPDATA") or "").strip()
    if local:
        return Path(local) / "Strata"
    real = _windows_profile()
    if real is not None:
        return real / "AppData" / "Local" / "Strata"
    return Path.home() / "AppData" / "Local" / "Strata"


def tray_enabled(env: dict | None = None) -> bool:
    """True when the app's own "minimise to tray" preference is on (``shell-prefs.json``).

    The shell reads this file once, before any page exists: with ``tray: true`` closing
    its window hides the app to the tray (process, host and loaded model stay up); with
    it missing or false, closing quits. Only a tray-enabled app may be sent the close
    message, otherwise the launch would kill the app it just started.
    """
    path = desktop_data_dir(env) / "shell-prefs.json"
    try:
        prefs = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(prefs, dict) and prefs.get("tray") is True


def app_window_handles(pid: int) -> list[int]:
    """The visible top-level ``Tauri Window`` handles owned by *pid* (Windows; [] elsewhere).

    The app's other top-level windows (``ai.strata.desktop-*`` webview helpers,
    ``Tao Thread Event Target``, IME) are not the window a close button belongs to, so
    only Tauri's own window class is returned.
    """
    if os.name != "nt" or not pid:
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                   ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        callback = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [callback, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        found: list[int] = []

        def visit(hwnd, _lparam):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and user32.IsWindowVisible(hwnd):
                name = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, name, 64)
                if name.value == "Tauri Window":
                    found.append(int(hwnd))
            return True

        user32.EnumWindows(callback(visit), 0)
        return found
    except Exception:  # health: allow BLE001
        return []


def close_app_window_to_tray(pid: int, *, wait_s: float = 20.0,
                             settle_s: float = 0.5) -> bool:
    """Post ``WM_CLOSE`` to the app's window, exactly what its close button sends.

    Tauri turns that into ``close-requested``, which the shell answers by hiding the
    window to the tray when ``tray: true`` (measured on 0.2.41 and 0.2.44: the process,
    its host on 47831 and any loaded model stay up, the taskbar button disappears).
    ``PostMessageW`` needs no foreground, does not activate anything and moves no cursor,
    so focus is untouched. Returns True once the window is no longer visible.
    """
    if os.name != "nt" or not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        post = user32.PostMessageW
        post.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        post.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        deadline = time.monotonic() + max(0.1, wait_s)
        handles: list[int] = []
        while time.monotonic() < deadline:
            handles = app_window_handles(pid)
            if handles:
                break
            time.sleep(0.25)
        if not handles:
            return False
        time.sleep(max(0.0, settle_s))
        for hwnd in handles:
            if post(hwnd, 0x0010, 0, 0):                 # WM_CLOSE
                break
        until = time.monotonic() + 5.0
        while time.monotonic() < until:
            if not any(user32.IsWindowVisible(hwnd) for hwnd in handles):
                return True
            time.sleep(0.2)
        return False
    except Exception:  # health: allow BLE001
        return False


def runtime_stop(home: Path | None, profile: str) -> tuple[bool, object]:
    """``strata runtime stop`` -- drain and stop the owned instance (unloads the model)."""
    return run_cli_json(home, ["runtime", "stop", "--profile", profile, "--output", "json"],
                        timeout=420.0)


def python_bits() -> str:
    return "py%s" % sys.version.split()[0]
