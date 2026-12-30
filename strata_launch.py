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
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

#: The engine port the Strata desktop app picks (host/server/native-control.mjs:
#: ``DEFAULT_PORT = 18500``, "18500+ range"). Only used when a base URL names none.
DEFAULT_PORT = 18500
#: The desktop shell's own App Host port (``shell-prefs.json`` port 0 => 47831; the
#: shell tries the next free port if it is taken).
APP_HOST_PORT = 47831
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
    its "minimise to tray" preference (``shell-prefs.json`` ``tray: true``) is on. The
    window is held off-screen from the moment it appears and the close is sent only once
    the page has loaded, so nothing paints on screen and the close parks instead of quits.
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


def app_native_ready(port: int = APP_HOST_PORT, timeout: float = 1.0) -> bool:
    """True once the app host's own native state is available (``GET /api/native``).

    The host binds its port in the first second, but ``/api/native`` stays unavailable
    while the host runs its startup engine/model checks (and while it retries a check
    that failed) -- 6 to 12+ s on this machine. The page writes its version into the
    caption before that settles, so a caption alone is not the app's readiness; a
    ``WM_CLOSE`` sent in that window quits the app instead of parking it to the tray.
    """
    import urllib.request

    try:
        req = urllib.request.Request(f"http://127.0.0.1:{int(port)}/api/native",
                                     headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            if resp.status != 200:
                return False
        state = json.loads(body.decode("utf-8", errors="replace"))
        return isinstance(state, dict) and state.get("available") is True
    except Exception:  # health: allow BLE001 -- refused/timeout/garbled all mean "not ready"
        return False


def app_host_ready_port(timeout: float = 0.3) -> int:
    """The app host's ready port (47831, or the next free one the shell fell back to)."""
    for port in range(APP_HOST_PORT, APP_HOST_PORT + 10):
        if port_open("127.0.0.1", port, 0.05) and app_native_ready(port, timeout):
            return port
    return 0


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
            timeout=timeout, env=cli_env(), stdin=subprocess.DEVNULL,
            **hidden_popen_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, "strata %s timed out after %.0fs" % (" ".join(args), timeout)
    except Exception as exc:  # health: allow BLE001
        return False, "%s: %s" % (type(exc).__name__, exc)
    # Keep stdout and stderr apart: stderr often carries a warning line whose tail looks
    # like JSON and would mask the real payload printed on stdout.
    out_payload = _last_json_line(proc.stdout)
    payload = out_payload if out_payload is not None else _last_json_line(proc.stderr)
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
    if home is None:
        return False, "Strata install not found"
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

    The shell has no "start in tray" switch and it shows its own window during startup,
    so no Windows show flag can stop the flash. With ``tray: true`` in
    ``shell-prefs.json`` a daemon thread keeps that window off-screen from the instant
    it appears and posts ``WM_CLOSE`` -- the window's own close button -- only once the
    page has put its version in the caption *and* ``/api/native`` reports ``available``
    (the caption appears seconds before the host settles its startup engine/model
    checks; the close then parks the app to the tray with its host on 47831 and any
    loaded model still running). With the preference off the close would quit the app,
    so nothing is posted and the app stays minimized. The thread never delays the turn
    hook or the dashboard worker that called this.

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


def host_paths(home: Path | None) -> tuple[Path | None, Path | None, Path | None]:
    """``(node.exe, host/server/index.mjs, host/dist)`` for the bundled App Host."""
    if home is None:
        return None, None, None
    node = home / "node" / "node.exe"
    entry = home / "host" / "server" / "index.mjs"
    dist = home / "host" / "dist"
    return (node if node.is_file() else None,
            entry if entry.is_file() else None,
            dist if dist.is_dir() else None)


def spawn_host(home: Path | None, port: int = APP_HOST_PORT,
               log_path: Path | None = None) -> tuple[bool, str]:
    """Start the App Host directly, without the shell's window token.

    The shell starts the host with ``STRATA_WINDOW_TOKEN`` set (strict mode):
    every non-GET then needs ``x-strata-token``, and the only copy lives inside
    the window's JS -- no external caller can ever POST a load. Started here,
    with no window token, the host injects its token into the served page
    (``<meta name="strata-token">``) and accepts plain loopback POSTs. A shell
    started afterwards attaches to this host (its own host exits 0 on
    ``EADDRINUSE``), so the GUI and the plugin share one host either way.
    """
    node, entry, dist = host_paths(home)
    if node is None or entry is None or dist is None:
        return False, "bundled App Host not found under %s" % home
    env = cli_env()
    env["STRATA_PORT"] = str(int(port))
    env["STRATA_PACKAGED"] = "1"
    env["STRATA_BIND"] = "127.0.0.1"
    for name in ("STRATA_WINDOW_TOKEN", "STRATA_SHUTDOWN_TOKEN"):
        env.pop(name, None)
    handle = None
    try:
        if log_path is not None:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                handle = open(log_path, "ab")
            except OSError:
                handle = None
        subprocess.Popen(
            [str(node), str(entry), "--dist", str(dist)],
            stdin=subprocess.DEVNULL,
            stdout=handle if handle is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if handle is not None else subprocess.DEVNULL,
            close_fds=True,
            cwd=str(home),
            env=env,
            **hidden_popen_kwargs(),
        )
        return True, ""
    except Exception as exc:  # health: allow BLE001
        return False, ("%s: %s" % (type(exc).__name__, exc))[:300]
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:  # health: allow BLE001
                pass


def kill_desktop_app() -> bool:
    """End every ``strata-desktop.exe`` (its host child goes with it)."""
    if os.name != "nt":
        return False
    try:
        subprocess.run(["taskkill", "/F", "/IM", "strata-desktop.exe"],
                       capture_output=True, timeout=10.0,
                       stdin=subprocess.DEVNULL, **hidden_popen_kwargs())
        return True
    except Exception:  # health: allow BLE001
        return False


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


def app_window_handles(pid: int, *, include_hidden: bool = False) -> list[int]:
    """The top-level ``Tauri Window`` handles owned by *pid* (Windows; [] elsewhere).

    The app's other top-level windows (``ai.strata.desktop-*`` webview helpers,
    ``Tao Thread Event Target``, IME) are not the window a close button belongs to, so
    only Tauri's own window class is returned. Hidden windows are skipped unless
    ``include_hidden`` is set, because the parking thread moves the window off-screen
    and then needs to find it again after it is no longer visible.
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
        callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [callback, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        found: list[int] = []

        def visit(hwnd, _lparam):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and (include_hidden or user32.IsWindowVisible(hwnd)):
                name = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, name, 64)
                if name.value == "Tauri Window":
                    found.append(int(hwnd))
            return True

        user32.EnumWindows(callback(visit), 0)
        return found
    except Exception:  # health: allow BLE001
        return []


_PAGE_CAPTION_RE = re.compile(r"\bv\d+(?:\.\d+)+")


def app_window_title(hwnd: int) -> str:
    """The caption of a window, or '' when it cannot be read (Windows; '' elsewhere)."""
    if os.name != "nt" or not hwnd:
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        return buf.value
    except Exception:  # health: allow BLE001
        return ""


def page_caption_ready(title: str) -> bool:
    """True once the caption carries the page's version (``Strata v0.2.44 · Engine 0.1.94``).

    Tauri creates the shell window with the bare product name (``Strata``); the page
    replaces it after its scripts have run. Until then ``WM_CLOSE`` is a real close:
    measured on 0.2.44 the window disappears but the process exits about 2.6 s later.
    After it the same message parks the window in the tray and the process (host and
    any loaded model) stays up -- which is the only exterior sign of "the page is up"
    that the shell exposes.
    """
    return bool(_PAGE_CAPTION_RE.search(title or ""))


def process_alive(pid: int) -> bool:
    """True when *pid* is still running (Windows; never raises)."""
    if os.name != "nt" or not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                                ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return (bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code)))
                    and code.value == 259)                      # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # health: allow BLE001
        return False


def close_app_window_to_tray(pid: int, *, wait_s: float = 90.0) -> bool:
    """Park the app's window to the tray without it ever showing on screen.

    Tauri shows its window itself during startup and ignores the process's show flag, so
    the window is caught by a WinEvent hook and minimized without activation the instant
    it appears or tries to take the foreground (a 5 ms poll is the backstop). It is also
    moved off-screen and DWM-cloaked while loading: minimizing (SW_SHOWMINNOACTIVE) keeps
    WebView2 attaching normally, where hiding it would fail webview creation with
    ``0x800700AA``. The window is not hidden or closed until the page and host are ready,
    so the load is never disturbed.

    ``WM_CLOSE`` is posted only once the app is genuinely up (version caption, rendered
    webview, host state settled via :func:`app_native_ready`) and is retried while the
    app is busy with its own work -- a load can ignore an early close, leaving the window
    on screen. Once the window hides, the app is parked in its tray, the host on 47831 and
    any loaded model still running. The window is restored to where the shell first put
    it (hidden), so tray "Open Strata" lands on screen. Nothing is activated and the
    cursor is never moved. Returns True once the window is hidden and the process alive.
    """
    if os.name != "nt" or not pid:
        return False
    hook = None
    fg_hook = None
    user32 = None
    dwm = None
    hwnd = 0
    home: list[tuple[int, int]] = []
    original_style: dict[int, int] = {}
    cloaked: set[int] = set()
    show_at: dict[int, float] = {}
    fg_locked = False
    no_activate = 0x1 | 0x4 | 0x10          # NOSIZE | NOZORDER | NOACTIVATE
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        post = user32.PostMessageW
        post.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        post.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        wintypes.UINT]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindowAsync.restype = wintypes.BOOL
        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_long.argtypes = [wintypes.HWND, ctypes.c_int]
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_long.restype = ctypes.c_ssize_t
        try:
            dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
            dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                                  ctypes.c_void_p, wintypes.DWORD]
            dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        except Exception:  # health: allow BLE001
            dwm = None

        def webview_rendered(hwnd: int) -> bool:
            """True once the webview container exists and the page is live in the window."""
            seen = [False]
            visitor = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            user32.EnumChildWindows.argtypes = [wintypes.HWND, visitor, wintypes.LPARAM]
            user32.EnumChildWindows.restype = wintypes.BOOL

            def child(child_hwnd, _lparam):
                name = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(child_hwnd, name, 64)
                if name.value in ("WRY_WEBVIEW", "Chrome_RenderWidgetHostHWND"):
                    seen[0] = True
                return True

            user32.EnumChildWindows(hwnd, visitor(child), 0)
            return seen[0]

        GWL_EXSTYLE = -20
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TOOLWINDOW = 0x00000080

        def minimize_now(hwnd: int, *, force: bool = False) -> None:
            """Keep the loading window off the screen and minimized without activating.

            A window belongs to another process, so its extended style cannot be
            changed from here; off-screen + SW_SHOWMINNOACTIVE is the non-activating
            treatment Windows allows. Hiding is deliberately not done here: hiding
            while WebView2 is still attaching fails webview creation with 0x800700AA.
            """
            if not user32.IsWindow(hwnd):
                return
            if not home:
                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                if rect.left > -30000:       # ignore an already parked position
                    home.append((rect.left, rect.top))
            # Move first (no paint at the old spot), then minimize without activating.
            user32.SetWindowPos(hwnd, None, -32000, -32000, 0, 0, no_activate)
            if not user32.IsIconic(hwnd):
                # Async: never wait on the shell's UI thread while it is busy loading.
                now = time.monotonic()
                if force or now - show_at.get(hwnd, 0.0) >= 0.15:
                    user32.ShowWindowAsync(hwnd, 7)   # SW_SHOWMINNOACTIVE
                    show_at[hwnd] = now

        event_proc_type = ctypes.WINFUNCTYPE(
            None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, ctypes.c_long,
            ctypes.c_long, wintypes.DWORD, wintypes.DWORD)

        def on_event(_hook, event, event_hwnd, obj_id, child_id, _thread, _when):
            try:
                if not event_hwnd:
                    return
                if event == 0x8002:
                    if obj_id != 0 or child_id != 0:
                        return
                elif event != 0x0003:          # EVENT_SYSTEM_FOREGROUND
                    return
                owner = wintypes.DWORD()
                user32.GetWindowThreadProcessId(event_hwnd, ctypes.byref(owner))
                name = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(event_hwnd, name, 64)
                if owner.value == pid and name.value == "Tauri Window":
                    minimize_now(int(event_hwnd))
            except Exception:  # health: allow BLE001
                return

        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                   ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.LockSetForegroundWindow.argtypes = [wintypes.UINT]
        user32.LockSetForegroundWindow.restype = wintypes.BOOL
        user32.SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                           event_proc_type, wintypes.DWORD, wintypes.DWORD,
                                           wintypes.DWORD]
        user32.SetWinEventHook.restype = wintypes.HANDLE
        user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        user32.UnhookWinEvent.restype = wintypes.BOOL
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                        wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user32.PeekMessageW.restype = wintypes.BOOL
        msg_ptr = ctypes.POINTER(wintypes.MSG)
        user32.TranslateMessage.argtypes = [msg_ptr]
        user32.TranslateMessage.restype = wintypes.BOOL
        user32.DispatchMessageW.argtypes = [msg_ptr]
        user32.DispatchMessageW.restype = ctypes.c_ssize_t
        user32.MsgWaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.c_void_p,
                                                     wintypes.BOOL, wintypes.DWORD,
                                                     wintypes.DWORD]
        user32.MsgWaitForMultipleObjects.restype = wintypes.DWORD
        event_proc = event_proc_type(on_event)
        hook = user32.SetWinEventHook(0x8002, 0x8002, None, event_proc, pid, 0,
                                      0x0000 | 0x0002)   # OUTOFCONTEXT | SKIPOWNPROCESS
        if not hook:
            hook = None
        fg_hook = user32.SetWinEventHook(0x0003, 0x0003, None, event_proc, 0, 0,
                                         0x0000 | 0x0002)
        if not fg_hook:
            fg_hook = None

        deadline = time.monotonic() + max(0.1, wait_s)
        close_sent = False
        next_close = 0.0
        next_ready_check = 0.0
        ready = False
        while time.monotonic() < deadline:
            if hook is not None or fg_hook is not None:
                msg = wintypes.MSG()
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            if hwnd and not user32.IsWindow(hwnd):
                hwnd = 0
            if not hwnd:
                handles = app_window_handles(pid, include_hidden=True)
                if handles:
                    hwnd = handles[0]
            # Any normal-state (restored) window is re-minimized at once; the shell may
            # call show()/set_focus() again after its first paint.
            if hwnd and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                minimize_now(hwnd)
            if not hwnd:
                user32.MsgWaitForMultipleObjects(0, None, False, 5, 0x04FF)
                continue
            now = time.monotonic()
            caption = page_caption_ready(app_window_title(hwnd))
            if caption and not fg_locked:
                # Acquired only once the page has loaded: held from before launch the
                # lock kept WebView2 from initialising its page at all. From here it
                # stops the shell's set_focus() calls taking the user's foreground.
                if user32.LockSetForegroundWindow(1):   # LSFW_LOCK
                    fg_locked = True
            if not ready and now >= next_ready_check:
                next_ready_check = now + 1.0
                ready = (caption and webview_rendered(hwnd)
                         and app_host_ready_port(timeout=0.5))
            if close_sent:
                if not user32.IsWindowVisible(hwnd):
                    break
            if ready and (not close_sent or now >= next_close):
                if post(hwnd, 0x0010, 0, 0):          # WM_CLOSE
                    close_sent = True
                    next_close = now + 3.0
            if close_sent and not user32.IsWindowVisible(hwnd):
                break
            # Wakes at once for a hook event, else after 5 ms as the poll backstop.
            user32.MsgWaitForMultipleObjects(0, None, False, 5, 0x04FF)
        if not hwnd or user32.IsWindowVisible(hwnd):
            return False
        # A close that landed before the page was up hides the window and then lets
        # the process exit a couple of seconds later; a parked app stays up.
        settle = time.monotonic() + 4.0
        while time.monotonic() < settle and process_alive(pid):
            time.sleep(0.2)
        return process_alive(pid)
    except Exception:  # health: allow BLE001
        return False
    finally:
        if fg_locked and user32 is not None:
            try:
                user32.LockSetForegroundWindow(2)   # LSFW_UNLOCK
            except Exception:  # health: allow BLE001
                pass
        for active_hook in (hook, fg_hook):
            if active_hook is not None:
                try:
                    user32.UnhookWinEvent(active_hook)
                except Exception:  # health: allow BLE001
                    pass
        # Whether the close parked the app or the page never came up, the window goes
        # back where the shell placed it (still hidden/minimized, never raised), and its
        # original extended style returns so tray "Open Strata" behaves like a normal app.
        if user32 is not None and hwnd:
            try:
                if hwnd in original_style:
                    set_long(hwnd, -20, original_style[hwnd])
                if hwnd in cloaked:
                    if dwm is not None:
                        value = ctypes.c_int(0)
                        dwm.DwmSetWindowAttribute(hwnd, 13, ctypes.byref(value),
                                                  ctypes.sizeof(value))
                    cloaked.discard(hwnd)
                # A parked window is still iconic (minimized) from the off-screen loading
                # treatment: the shell's tray "Open Strata" calls show() -> SW_SHOW, which
                # does not un-minimize an iconic window, so clicking the tray icon brought
                # nothing up. Clear the minimized state while the window is still tucked
                # off-screen (SW_SHOWNOACTIVATE restores to normal without activating), then
                # hide it again; the tray's show() then lands on a normal window at home.
                if not user32.IsWindowVisible(hwnd) and user32.IsIconic(hwnd):
                    user32.ShowWindowAsync(hwnd, 4)      # SW_SHOWNOACTIVATE: un-minimize
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline and user32.IsIconic(hwnd):
                        time.sleep(0.01)
                    if not user32.IsIconic(hwnd):
                        user32.ShowWindowAsync(hwnd, 0)  # SW_HIDE: back to the tray
                        deadline = time.monotonic() + 1.0
                        while time.monotonic() < deadline and user32.IsWindowVisible(hwnd):
                            time.sleep(0.01)
                if home:
                    user32.SetWindowPos(hwnd, None, home[0][0], home[0][1], 0, 0,
                                        no_activate)
            except Exception:  # health: allow BLE001
                pass


def runtime_stop(home: Path | None, profile: str) -> tuple[bool, object]:
    """``strata runtime stop`` -- drain and stop the owned instance (unloads the model)."""
    return run_cli_json(home, ["runtime", "stop", "--profile", profile, "--output", "json"],
                        timeout=420.0)


GUI_CONNECTION_ID = "7d3f9c2a-1b4e-4c6d-9a8f-2e5b0c1d3f47"
GUI_CONNECTION_NAME = "Strata (background)"


def gui_providers_file() -> Path:
    """The Strata GUI's saved API connections (Settings -> Models)."""
    return real_profile() / ".strata" / "data" / "model-providers.json"


def register_gui_connection(base_url: str, api_key: str, model: str,
                            context_max: int = 0, *, path: Path | None = None,
                            name: str = GUI_CONNECTION_NAME) -> bool:
    """Expose the background runtime to the Strata GUI as an external API connection.

    Strata 0.2.47's GUI never re-adopts a runtime it did not start: any other server
    is reported as "already running outside this UI" and the GUI's own Load refuses.
    Its documented bridge is Settings -> Models -> connect its API, stored in
    ``<home>/.strata/data/model-providers.json`` and read once when the GUI host
    starts. Keeping one entry pointed at the live runtime makes the background model
    show up in the GUI's picker the next time it is opened.

    Idempotent: unchanged content is not rewritten and other connections are kept.
    """
    try:
        url = str(base_url or "").strip().rstrip("/")
        key = str(api_key or "").strip()
        mid = str(model or "").strip()
        if not url.startswith(("http://", "https://")) or not key or not mid:
            return False
        if not url.endswith("/v1"):
            url += "/v1"
        target = path if path is not None else gui_providers_file()
        existing: list = []
        if target.exists():
            try:
                raw = json.loads(target.read_text(encoding="utf-8-sig") or "[]")
            except (OSError, ValueError):
                return False          # never clobber a file we cannot parse
            if not isinstance(raw, list):
                return False
            existing = raw
        entry = {
            "id": GUI_CONNECTION_ID,
            "kind": "custom",
            "provider": None,
            "name": name,
            "baseUrl": url,
            "protocol": "openai-chat",
            "apiKey": key,
            "models": [{
                "id": mid,
                "name": mid,
                "contextMax": int(context_max) if context_max else None,
                "maxOutput": None,
                "vision": False,
                "reasoning": None,
            }],
        }
        merged: list = []
        placed = False
        for row in existing:
            if isinstance(row, dict) and row.get("id") == GUI_CONNECTION_ID:
                if not placed:
                    merged.append(entry)
                    placed = True
                continue
            merged.append(row)
        if not placed:
            merged.append(entry)
        if merged == existing:
            return True
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(merged, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return True
    except Exception:  # health: allow BLE001 -- a GUI hint must never break a turn
        return False


def python_bits() -> str:
    return "py%s" % sys.version.split()[0]
