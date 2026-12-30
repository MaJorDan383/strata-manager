"""Strata lifecycle — dashboard backend for the residency chip.

Mounted at ``/api/plugins/strata-lifecycle/*`` (manifest.json -> ``"api"``).

The agent half (``../../__init__.py``) owns autostart, catalog sync and the automatic
unload-on-provider-switch. This half serves the chip and performs the two destructive or
long-running actions a user asks for by hand:

Routes
------
- ``GET  /status``    backend liveness, served model, ownership, catalog, diagnostics
- ``POST /load``      load the model now (starts the saved profile first if nothing serves)
- ``POST /unload``    free VRAM now (Strata answers 409 while a request is running)
- ``POST /settings``  toggle ``unload_on_switch`` / ``autostart``

Design notes that matter:

* ``/status`` probes ``/health`` then ``/v1/status`` -- two local calls (~2 ms each). It
  deliberately does NOT read ``/v1/models`` on every poll: the model list comes from
  ``providers.strata.models`` (which the agent half keeps in sync), so the menu works with
  Strata closed *and* cannot disagree with what Hermes will request.
* Loading a real expert pack takes minutes, so ``/load`` accepts the work, returns, and
  reports progress through ``/status`` (``busy.phase``: starting -> waiting -> loading ->
  done). ``done`` means ``/v1/status`` reports the model loaded, not that a 200 came back.
* Hermes' config lock is a process-local RLock, so this process never writes config.yaml.
  The chip's toggles go to ``_settings_override.json``, which the agent half merges over
  its config defaults; diagnostics come the other way through ``_runtime.json``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter()

_PLUGIN_ID = "strata-lifecycle"
_DEFAULT_BASE_URL = "http://127.0.0.1:18500"
_DEFAULT_KEY_ENV = "STRATA_API_KEY"
_APP_HOST_PORT = 47831
_PROBE_TIMEOUT = 2.5
# A backend that is binding (or loading weights) accepts the socket but does not answer,
# so an HTTP probe costs the whole timeout on every poll. Probe the socket first and keep
# the health call short: the chip polls at 1 s while something is starting.
_HEALTH_TIMEOUT = 0.6
_STATE_TIMEOUT = 1.5
# Strata's unload drains a request queue before it frees VRAM.
_UNLOAD_TIMEOUT = 200.0
# A cold model load is minutes; the route accepts and returns, the worker gets the budget.
_LOAD_TIMEOUT = 900.0

_PLUGIN_DIR = Path(__file__).resolve().parent.parent
_OVERRIDE_NAME = "_settings_override.json"
_RUNTIME_NAME = "_runtime.json"

_BUSY_LOCK = threading.Lock()
_SETTINGS_WRITE_LOCK = threading.Lock()
_BUSY: dict[str, Any] = {"loading": False, "phase": "", "target": "", "error": "",
                         "since": 0.0, "warning": ""}
_WORKER_IN_FLIGHT = False

_SETTINGS_CACHE: dict | None = None
_SETTINGS_AT = 0.0
_SETTINGS_TTL = 2.0
_APP_PID_CACHE: tuple[float, int] = (0.0, 0)
_APP_PID_TTL = 10.0
_APP_STATE_CACHE: tuple[float, str, dict] | None = None   # (when, root, state)
_APP_STATE_TTL = 1.5
_LAUNCHER = None
_CATALOG = None
_APP = None


# ── shared modules, by path (the dashboard may not import the plugin package) ──


def _module(filename: str):
    """Load a plugin-root module fresh.

    Do not reuse ``sys.modules[name]``: the gateway keeps the first copy a remount
    ever imported, so a dashboard-API remount after editing ``strata_launch.py`` or
    ``strata_app.py`` would keep running the old readiness checks. Callers cache the
    returned object for their own lifetime (``_LAUNCHER``, ``_APP``, ...).
    """
    path = _PLUGIN_DIR / filename
    name = "strata_lifecycle_dash_" + filename[:-3]
    # Compile the source directly: SourceFileLoader may reuse a .pyc whose
    # timestamp and size both match the edited file (one-second granularity).
    spec = importlib.util.spec_from_loader(name, loader=None, origin=str(path))
    mod = importlib.util.module_from_spec(spec)
    mod.__file__ = str(path)
    sys.modules[name] = mod
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), mod.__dict__)
    return mod


def _launcher():
    global _LAUNCHER
    if _LAUNCHER is None:
        _LAUNCHER = _module("strata_launch.py")
    return _LAUNCHER


def _catalog_mod():
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = _module("strata_catalog.py")
    return _CATALOG


def _app_mod():
    global _APP
    if _APP is None:
        _APP = _module("strata_app.py")
    return _APP


def _app_state(fresh: bool = False) -> tuple[str, dict]:
    """``(root, state)`` of the desktop app's host, or ``("", {})``. Cached 1.5 s."""
    global _APP_STATE_CACHE
    now = time.monotonic()
    if not fresh and _APP_STATE_CACHE is not None and (now - _APP_STATE_CACHE[0]) < _APP_STATE_TTL:
        return _APP_STATE_CACHE[1], _APP_STATE_CACHE[2]
    app = _app_mod()
    # The desktop shell moves its host to the next free port when 47831 is occupied.
    # Use the shared readiness scan so the dashboard sees the same host as the agent half.
    port = _launcher().app_host_ready_port()
    root = app.find_host(port) if port else None
    state = app.app_state(root, _PROBE_TIMEOUT) if root else {}
    _APP_STATE_CACHE = (now, root or "", state if isinstance(state, dict) else {})
    return _APP_STATE_CACHE[1], _APP_STATE_CACHE[2]


# ── small helpers ────────────────────────────────────────────────────────────


def _hermes_home() -> Path:
    """This profile's Hermes home, resolved without trusting inherited env first."""
    env = (os.environ.get("HERMES_HOME") or "").strip()
    if env and Path(env).is_dir():
        return Path(env)
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local and (Path(local) / "hermes").is_dir():
        return Path(local) / "hermes"
    return Path.home() / ".hermes"


def _read_json_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:  # health: allow BLE001
        return {}


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"false", "no", "0", "off", "disabled"}:
            return False
        if text in {"true", "yes", "1", "on", "enabled"}:
            return True
    return default


def _load_config() -> dict:
    """Hermes config, through the canonical reader when this process can import it."""
    try:
        from hermes_cli.config import load_config_readonly

        return load_config_readonly() or {}
    except Exception:  # health: allow BLE001
        pass
    try:
        import yaml

        path = _hermes_home() / "config.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:  # health: allow BLE001
        return {}


def _settings() -> dict:
    global _SETTINGS_CACHE, _SETTINGS_AT
    now = time.monotonic()
    if _SETTINGS_CACHE is not None and (now - _SETTINGS_AT) < _SETTINGS_TTL:
        return dict(_SETTINGS_CACHE)
    out = {"provider": "strata", "base_url": _DEFAULT_BASE_URL, "key_env": _DEFAULT_KEY_ENV,
           "autostart": True, "sync_models": True, "unload_on_switch": True,
           # Headless first (see the agent half): no app spawned on load; the app sees
           # the loaded model via its `external` scan when opened later.
           "prefer_app": False, "profile": "", "provision_profile": "hermes",
           "strata_home": ""}
    cfg = _load_config()
    entry = ((cfg.get("plugins") or {}).get("entries") or {}).get(_PLUGIN_ID) or {}
    user = entry.get("settings") if isinstance(entry, dict) else None
    if isinstance(user, dict):
        for key in out:
            if key in user and user[key] is not None:
                out[key] = user[key]
    for flag in ("autostart", "sync_models", "unload_on_switch", "prefer_app"):
        out[flag] = _as_bool(out[flag], True)
    prov = (cfg.get("providers") or {}).get(out["provider"]) or {}
    if isinstance(prov, dict):
        out["base_url"] = str(prov.get("base_url") or out["base_url"])
        out["key_env"] = str(prov.get("key_env") or out["key_env"])
    override = _read_json_file(_PLUGIN_DIR / _OVERRIDE_NAME)
    for flag in ("unload_on_switch", "autostart", "prefer_app"):
        if flag in override:
            out[flag] = _as_bool(override[flag], out[flag])
    _SETTINGS_CACHE, _SETTINGS_AT = out, now
    return dict(out)


def _api_key(key_env: str) -> str:
    val = (os.environ.get(key_env) or "").strip()
    if val:
        return val
    try:
        path = _hermes_home() / ".env"
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith(f"{key_env}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:  # health: allow BLE001
        pass
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: a redirect would replay ``Authorization`` at its target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_URL_OPENER = urllib.request.build_opener(_NoRedirect())


def _url_port(parsed: urllib.parse.ParseResult, default: int = 0) -> int:
    try:
        return parsed.port or default
    except ValueError:
        return default


def _api_root(base_url: str) -> str:
    raw = (base_url or "").strip()
    if raw and "//" not in raw:
        raw = "http://" + raw
    url = raw.rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1", "/api"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)]
            break
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "http").lower()
    if scheme not in ("http", "https"):
        scheme = "http"
    host = parsed.hostname or "127.0.0.1"
    path = (parsed.path or "").rstrip("/")
    host_for_url = f"[{host}]" if ":" in host else host
    port = _url_port(parsed, 0)
    netloc = f"{host_for_url}:{port}" if port else host_for_url
    return f"{scheme}://{netloc}{path}"


def _get(url: str, key: str, timeout: float = _PROBE_TIMEOUT) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with _URL_OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:  # health: allow BLE001
            pass
        return exc.code, b""
    except Exception:  # health: allow BLE001
        return 0, b""


def _json(url: str, key: str, timeout: float = _PROBE_TIMEOUT) -> Any:
    status, body = _get(url, key, timeout)
    if status != 200 or not body:
        return None
    try:
        return json.loads(body.decode("utf-8", errors="replace"))
    except Exception:  # health: allow BLE001
        return None


def _post_json(url: str, key: str, payload: dict | None, timeout: float) -> tuple[int, Any]:
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with _URL_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:  # health: allow BLE001
                return resp.status, None
    except urllib.error.HTTPError as exc:
        body: Any = None
        try:
            raw = exc.read()
            try:
                body = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:  # health: allow BLE001
                body = None
        except Exception:  # health: allow BLE001
            body = None
        code = exc.code
        try:
            exc.close()
        except Exception:  # health: allow BLE001
            pass
        return code, body
    except Exception:  # health: allow BLE001
        return 0, None


def _candidate_roots(configured_root: str) -> list[str]:
    """Roots to try: the configured one, the app host, then Strata's usual ports.

    The app host (47831) is the stable OpenAI gateway: same key as Hermes', proxies to
    whatever engine the app loaded, and survives engine restarts that change the engine
    port. The engine ports still matter (a headless ``runtime start`` never touches the
    app host). One list for every route, so the chip cannot report "up" on a port the
    Load button then fails to reach.
    """
    parsed = urllib.parse.urlparse(configured_root)
    host = parsed.hostname or "127.0.0.1"
    scheme = parsed.scheme or "http"
    if scheme not in ("http", "https"):
        scheme = "http"
    out = [configured_root.rstrip("/")]
    host_l = host.lower()
    loopback = host_l in ("localhost", "::1") or host_l.startswith("127.")
    if not loopback:
        # A remote provider URL is the ONLY root we may query (and attach its key to).
        return out
    for port in (_APP_HOST_PORT,) + tuple(_launcher().PORT_CANDIDATES):
        cand = f"{scheme}://{host}:{port}"
        if cand not in out:
            out.append(cand)
    return out


def _live_root(configured_root: str, key: str, strict: bool = False) -> str | None:
    """The answering root among the candidates, or None. Socket first, then /health.

    When several roots answer (the desktop app on 18500 with no model resident, a headless
    ``runtime start`` on 8080 with the weights loaded), prefer the one whose ``/health``
    reports ``loaded: true`` so the chip never reports idle while Hermes' own instance
    serves. Falls back to the first healthy root when nothing is loaded yet.

    The app host (``47831``) is special: its ``/health`` is the SPA shell (HTML), not
    Strata's JSON probe, so its health comes from its own ``/api/native`` surface via
    ``strata_app.find_host`` / ``app_state`` instead -- and a ready instance there means
    the host is serving with Hermes' own key already accepted.
    """
    launcher = _launcher()
    app_mod = _app_mod()
    first_healthy: str | None = None
    for cand in _candidate_roots(configured_root):
        parsed = urllib.parse.urlparse(cand)
        host = parsed.hostname or "127.0.0.1"
        try:
            explicit_port = parsed.port or 0
        except ValueError:
            explicit_port = 0
        if explicit_port:
            port = explicit_port
        elif (parsed.scheme or "http").lower() == "https":
            port = 443
        else:
            host_l = host.lower()
            local = host_l in ("localhost", "::1") or host_l.startswith("127.")
            port = 18500 if local else 80
        if not launcher.port_open(host, port, 0.12):
            continue
        if port == _APP_HOST_PORT:
            if strict:
                continue             # the app host is a gateway, never a load target
            if app_mod.find_host(_APP_HOST_PORT) is None:
                continue
            state = app_mod.app_state(cand, _HEALTH_TIMEOUT)
            root = cand.rstrip("/")
            if first_healthy is None:
                first_healthy = root
            if app_mod.ready_instance(state) is not None:
                return root
            if app_mod.resident_instance(state) is not None:
                return root
            continue                 # idle app host: keep looking for a loaded engine
        # No key for the health probe: verify the service before attaching the key.
        health = _health(cand, "", _HEALTH_TIMEOUT)
        if health is None:
            continue
        root = cand.rstrip("/")
        if first_healthy is None:
            first_healthy = root
        if health.get("loaded"):
            return root
        if strict:
            # A Strata engine root that answers /health is the load target even
            # before its weights are in (runtime start just bound it).
            return root
    return first_healthy if not strict else None


def _wait_live_root(configured_root: str, key: str, deadline_s: float,
                    strict: bool = False) -> str | None:
    deadline = time.time() + deadline_s
    while True:
        found = _live_root(configured_root, key, strict=strict)
        if found:
            return found
        if time.time() >= deadline:
            return None
        time.sleep(1.0)


def _health(root: str, key: str, timeout: float = _HEALTH_TIMEOUT) -> dict | None:
    data = _json(f"{root}/health", key, timeout)
    if isinstance(data, dict) and data.get("service") == "strata":
        return data
    return None


def _health_ok(root: str, key: str, timeout: float = _HEALTH_TIMEOUT) -> bool:
    return _health(root, key, timeout) is not None


def _probe_app_pid() -> int:
    """``strata-desktop.exe`` PID, or 0. Same Toolhelp walk as the agent half."""
    if os.name != "nt":
        try:
            import subprocess

            out = subprocess.run(["ps", "-A", "-o", "pid=,comm="], capture_output=True,
                                 text=True, timeout=10).stdout
            for line in out.splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[0].isdigit() and \
                        parts[1].strip().rsplit("/", 1)[-1].lower() in (
                            "strata-desktop.exe", "strata-desktop"):
                    return int(parts[0])
        except Exception:  # health: allow BLE001
            pass
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap == wintypes.HANDLE(-1).value or not snap:
            return 0
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.lower() == "strata-desktop.exe":
                    return int(entry.th32ProcessID)
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
    except Exception:  # health: allow BLE001
        pass
    return 0


def _desktop_app_pid(fresh: bool = False) -> int:
    global _APP_PID_CACHE
    now = time.monotonic()
    if not fresh and _APP_PID_CACHE[0] and (now - _APP_PID_CACHE[0]) < _APP_PID_TTL:
        return _APP_PID_CACHE[1]
    pid = _probe_app_pid()
    _APP_PID_CACHE = (now, pid)
    return pid


def _instance_model_id(inst: object) -> str:
    """The API id an app instance serves: ``apiModelId`` when present, else ``model``."""
    if not isinstance(inst, dict):
        return ""
    for key in ("apiModelId", "model"):
        value = str(inst.get(key) or "").strip()
        if value:
            return value
    return ""


def _served_state(root: str, key: str) -> tuple[bool, str, int, dict]:
    """``(loaded, model, context, status)`` from ``/v1/status``; empty on failure.

    While weights are loading, ``/v1/status`` can hang past the probe budget
    while the lighter ``/health`` already answers ``loaded`` + ``model``.
    Falling back to it keeps the chip from reporting "idle" at the exact
    moment the model becomes resident.

    The app host (``47831``) has no ``/v1/status`` (verified: "No route for
    GET /v1/status") and its ``/health`` is the SPA shell, so the app's own
    instance list (``/api/native``) is the source there -- that also proves the
    key Hermes uses is accepted, since the gateway only proxies to it when a
    ready instance exists.
    """
    parsed_root = urllib.parse.urlparse(root)
    if _url_port(parsed_root, 0) == _APP_HOST_PORT:
        app = _app_mod()
        root_only = root.rstrip("/")
        state = app.app_state(root_only, _PROBE_TIMEOUT)
        loaded = app.ready_instance(state) is not None
        inst = app.ready_instance(state) or app.resident_instance(state)
        if inst is None:
            return False, "", 0, {}
        ctx = inst.get("context")
        if not isinstance(ctx, int) or isinstance(ctx, bool) or ctx <= 0:
            ctx = 0
        return loaded, _instance_model_id(inst), ctx, {"app_instance": inst}
    state = _json(f"{root}/v1/status", key, _STATE_TIMEOUT)
    if not isinstance(state, dict):
        health = _health(root, "", _HEALTH_TIMEOUT)
        if isinstance(health, dict) and health.get("service") == "strata":
            ctx = health.get("max_context")
            return bool(health.get("loaded")), str(health.get("model") or ""), \
                ctx if isinstance(ctx, int) and not isinstance(ctx, bool) and ctx > 0 else 0, health
        return False, "", 0, {}
    model = str(state.get("model") or "")
    loaded = bool(state.get("loaded"))
    ctx = 0
    context = state.get("context")
    if isinstance(context, dict):
        for field in ("native", "max_positions"):
            val = context.get(field)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                ctx = val
                break
    cache = state.get("cache_max_tokens")
    if not ctx and isinstance(cache, int) and not isinstance(cache, bool):
        ctx = cache
    return loaded, model, ctx, state


def _provider_block() -> dict:
    cfg = _load_config()
    prov = (cfg.get("providers") or {}).get(_settings()["provider"])
    return prov if isinstance(prov, dict) else {}


def _declared_model_ids(prov: dict) -> list[str]:
    models = prov.get("models") if isinstance(prov, dict) else None
    out: list[str] = []
    if isinstance(models, dict):
        out = [k for k in models if isinstance(k, str)]
    elif isinstance(models, list):
        out = [m for m in models if isinstance(m, str)]
    elif isinstance(models, str) and models.strip():
        out = [m.strip() for m in models.split(",")]
    return [m.strip() for m in out if m and m.strip()]


_INSTALLED_TTL_S = 30.0
# Strata's installed run configs change only when a model is installed or removed, and
# `strata models list` costs a CLI start (~1.5 s): cache it, the chip polls every 3 s.
_INSTALLED_CACHE: list[str] = []
_INSTALLED_AT = 0.0


def _installed_ids(settings: dict) -> list[str]:
    """Every model Strata has installed (``strata models list``), cached for 30 s."""
    global _INSTALLED_CACHE, _INSTALLED_AT
    now = time.monotonic()
    if _INSTALLED_AT and (now - _INSTALLED_AT) < _INSTALLED_TTL_S:
        return _INSTALLED_CACHE
    launcher = _launcher()
    home = launcher.find_home(str(settings.get("strata_home") or ""))
    if home is None:
        _INSTALLED_AT = now
        return _INSTALLED_CACHE
    ok, payload = launcher.run_cli_json(home, ["models", "list", "--output", "json"], timeout=30.0)
    if ok and isinstance(payload, dict):
        ids: list[str] = []
        for entry in payload.get("models") or []:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].strip():
                ids.append(entry["id"].strip())
        _INSTALLED_CACHE = ids
    # Cache failures too (empty result): otherwise every 3 s chip poll pays a ~1.5 s CLI
    # start while the installed model list is unreadable.
    _INSTALLED_AT = now
    return _INSTALLED_CACHE


# Strata's tier run configs per model (``strata models update --help`` names Compact,
# Balanced and Ultra for Qwen4-35B-A3B).
_TIER_TAGS = ("compact", "balanced", "ultra")


def _model_family(mid: str) -> str:
    """The model id without its trailing Strata tier tag: 'qwen4-35b-a3b-compact' -> 'qwen4-35b-a3b'.

    Strata ships one model as per-tier run configs, so ``strata models list`` returns the
    same model once per tier. Only the declared id is what Hermes requests, so a tier
    sibling is not a separate model row -- listing both made the one model appear twice.
    """
    text = str(mid or "").strip().lower()
    head, sep, tail = text.rpartition("-")
    if sep and head and tail in _TIER_TAGS:
        return head
    return text


def _catalogue(loaded_model: str, default_model: str, installed=("",)) -> list[dict]:
    """Models the chip can load: what Hermes declares plus Strata's distinct installed models.

    Declared provider ids come first (they work with Strata closed); then every installed
    model (``strata models list``) that is not a tier sibling of a declared one, so the
    list covers models Strata can serve beyond the synced id without showing the same
    model twice (see ``_model_family``). A loaded model is always listed so its row can
    offer Unload. Non-chat entries are filtered out. ``resident`` marks the model currently
    loaded; the chip makes that row a status line and every other row a Load button.
    """
    prov = _provider_block()
    declared = _declared_model_ids(prov)
    if default_model and default_model not in declared:
        declared = [default_model] + declared
    families = {_model_family(mid) for mid in declared}
    ordered = list(declared)
    for mid in installed:
        if mid and mid not in ordered and _model_family(mid) not in families:
            ordered.append(mid)
    if loaded_model and loaded_model not in ordered:
        ordered.append(loaded_model)
    catalog = _catalog_mod()
    rows = []
    for mid in dict.fromkeys(ordered):
        if not catalog.is_chat_model(None, mid):
            continue
        rows.append({
            "id": mid,
            "resident": mid == loaded_model,
            "default": mid == default_model,
            "local": True,
        })
    return rows


def _set_busy(**fields) -> None:
    with _BUSY_LOCK:
        _BUSY.update(fields)
        if fields.get("loading") and not _BUSY.get("since"):
            _BUSY["since"] = time.time()


def _busy_snapshot() -> dict:
    with _BUSY_LOCK:
        snap = dict(_BUSY)
    if snap.get("loading") and snap.get("since"):
        snap["elapsed_s"] = round(time.time() - snap["since"], 1)
    else:
        snap["elapsed_s"] = 0.0
    return snap


# ── routes ───────────────────────────────────────────────────────────────────


@router.get("/status")
def status() -> dict:
    settings = _settings()
    base_url = str(settings["base_url"]).rstrip("/")
    root = _api_root(base_url)
    key = _api_key(str(settings["key_env"]))

    # Find the live server among the candidates: the app serves 18500+, a headless
    # `runtime start` serves the run config's port (measured 8080), and the provider row
    # may still name the other one.
    live_root = _live_root(root, key)
    up = bool(live_root)
    probe_root = live_root or root
    loaded, model, ctx, raw_state = _served_state(probe_root, key) if up else (False, "", 0, {})
    app_pid = _desktop_app_pid()

    prov = _provider_block()
    configured_model = str(prov.get("model") or "")
    declared = _declared_model_ids(prov)
    default_model = configured_model or (declared[0] if declared else "")
    default_stale = bool(up and loaded and default_model and model
                         and default_model != model)
    models = _catalogue(model if loaded else "", default_model, _installed_ids(settings))
    runtime = _read_json_file(_PLUGIN_DIR / _RUNTIME_NAME)
    diagnostics = {
        "last_start_error": str(runtime.get("last_start_error") or ""),
        "last_start_at": runtime.get("last_start_at") or 0,
        "last_spawn_at": runtime.get("last_spawn_at") or 0,
        "last_unload_at": runtime.get("last_unload_at") or 0,
        "last_sync_at": runtime.get("last_sync_at") or 0,
        "catalog_count": runtime.get("catalog_count"),
        "served_context": runtime.get("served_context"),
        "profile": runtime.get("profile") or settings.get("profile") or "",
        "provisioned_profile": runtime.get("provisioned_profile") or "",
        "detected_base_url": (live_root + "/v1") if live_root else str(
            runtime.get("detected_base_url") or ""),
        "agent_updated_at": runtime.get("updated_at") or 0,
    }

    return {
        "ok": True,
        "plugin": _PLUGIN_ID,
        "server_up": bool(up),
        "base_url": base_url,
        "effective_base_url": (live_root or root) + "/v1",
        "loaded": [model] if (loaded and model) else [],
        "model": model if loaded else "",
        "models": models,
        "busy": _busy_snapshot(),
        "can_start": bool(settings["autostart"]),
        # While the app owns the runtime its model is the app's to manage; that is
        # disclosed in the menu and blocks only the automatic unload.
        "app_pid": app_pid,
        "app_owned": bool(app_pid),
        "can_unload": bool(up and loaded),
        "unload_on_switch": bool(settings["unload_on_switch"]),
        "prefer_app": _as_bool(settings.get("prefer_app"), False),
        "default_model": default_model,
        "configured_model": configured_model,
        "default_stale": default_stale,
        # Strata serves one window at a time; Hermes refuses anything under 64K unless the
        # provider is lmstudio with an explicit context_length (Strata documents that
        # workaround). Surface the number so the chip can say which case this is.
        "context": ctx,
        "context_below_floor": bool(ctx and ctx < 64000),
        "uptime_s": (raw_state.get("uptime_s") if isinstance(raw_state, dict) else None),
        "diagnostics": diagnostics,
        "checked_at": time.time(),
    }


class _UnloadBody(BaseModel):
    model: str = ""


@router.post("/unload")
def unload(body: _UnloadBody | None = None) -> Any:
    """Free VRAM now. ``{"model": id}`` targets the served model by name."""
    settings = _settings()
    root = _api_root(str(settings["base_url"]))
    key = _api_key(str(settings["key_env"]))
    # Fresh, never the display cache: this destroys state, so ownership is read now -- but
    # only to REPORT it. The user asked to free VRAM; refusing because the app happens to
    # be running would kill the chip's main action in the normal configuration.
    app_pid = _desktop_app_pid(fresh=True)

    # Always locate the live root that has the model resident. The configured port may be
    # held by the desktop app answering /health with no model loaded, while a headless
    # `runtime start` (the one this plugin spawned) serves the weights on 8080. Probing only
    # when the configured root is DOWN misses that case and reports "nothing is loaded".
    live = _live_root(root, key)
    if not live:
        return {"ok": True, "unloaded": [], "app_owned": bool(app_pid),
                "note": "backend is not running"}
    root = live

    # The app owns instances it started: unload through the app so its GUI/records stay
    # consistent (an engine-level unload would leave the app believing the engine is up
    # until its poll marks it lost). Falls back to the engine route when the app has no
    # instance (a headless server is serving).
    app = _app_mod()
    app_root, app_state = _app_state(fresh=True)
    wanted = str((body.model if body else "") or "").strip()
    if app_root:
        inst = app.ready_instance(app_state) or app.resident_instance(app_state)
        if inst is not None and inst.get("id"):
            inst_model = _instance_model_id(inst)
            if wanted and inst_model and wanted != inst_model:
                # The row asked for another model; never take down the one that is resident.
                return {"ok": True, "unloaded": [], "app_owned": bool(app_pid),
                        "note": f"{wanted} is not resident"}
            code, payload = app.unload_instance(app_root, str(inst["id"]), _UNLOAD_TIMEOUT)
            if code == 200:
                return {"ok": True, "unloaded": [inst_model or "model"],
                        "app_owned": bool(app_pid),
                        "status": (payload or {}).get("status")
                        if isinstance(payload, dict) else None}
            if code == 409:
                return {"ok": False, "unloaded": [], "app_owned": bool(app_pid),
                        "error": "a request is running or queued; Strata refused to unload"}
            if code == 0:
                return {"ok": False, "unloaded": [], "app_owned": bool(app_pid),
                        "error": "Strata did not answer the unload"}
            return {"ok": False, "unloaded": [], "app_owned": bool(app_pid),
                    "error": f"unload answered HTTP {code}"}

    loaded, model, _ctx, _state = _served_state(root, key)
    if wanted and model and wanted != model:
        # Not a failure: the row's action is stateful and can race a poll, so a model that
        # is already gone is exactly the requested end state.
        return {"ok": True, "unloaded": [], "app_owned": bool(app_pid),
                "note": f"{wanted} is not resident"}
    if not loaded:
        return {"ok": True, "unloaded": [], "app_owned": bool(app_pid),
                "note": "nothing is loaded"}

    code, payload = _post_json(f"{root}/v1/unload", key, {}, _UNLOAD_TIMEOUT)
    if code == 200:
        return {"ok": True, "unloaded": [model or "model"], "app_owned": bool(app_pid),
                "status": (payload or {}).get("status") if isinstance(payload, dict) else None}
    if code == 409:
        return {"ok": False, "unloaded": [], "app_owned": bool(app_pid),
                "error": "a request is running or queued; Strata refused to unload"}
    if code == 0:
        return {"ok": False, "unloaded": [], "app_owned": bool(app_pid),
                "error": "Strata did not answer the unload"}
    return {"ok": False, "unloaded": [], "app_owned": bool(app_pid),
            "error": f"unload answered HTTP {code}"}


class _LoadBody(BaseModel):
    model: str = ""


def _source_exists(entry: dict) -> bool:
    """Whether a profile's run config is still on disk (it can outlive its model)."""
    source = str(entry.get("source_config") or "").strip()
    try:
        return bool(source) and Path(source).is_file()
    except OSError:
        return False


def _dashboard_profile(home, settings: dict) -> str:
    """Saved profile for the Load button: configured, the app's, ours, or one made now.

    Same order as the agent half, with one difference in what "made now" means: the
    plugin's own profile is bound to Strata's *current selection* -- the installed run
    config whose model is the one Hermes serves, else one whose components are present.
    ``strata profile create`` / ``strata profile use-config`` do the binding, so switching
    models in Strata is picked up without the user ever making a profile by hand.
    """
    configured = str(settings.get("profile") or "").strip()
    if configured:
        return configured
    launcher = _launcher()
    ok, payload = launcher.run_cli_json(home, ["profile", "list", "--output", "json"], timeout=20.0)
    entries = [p for p in (payload.get("profiles") or []) if isinstance(p, dict) and p.get("id")] \
        if ok and isinstance(payload, dict) else []
    ids = [str(p.get("id")) for p in entries]
    startable = {str(p.get("id")): str(p.get("source_config") or "")
                 for p in entries if _source_exists(p)}
    app = [i for i in startable if i.lower().startswith("app")]
    if app:
        return app[0]
    name = str(settings.get("provision_profile") or "hermes").strip() or "hermes"

    ok, payload = launcher.run_cli_json(home, ["models", "list", "--output", "json"], timeout=40.0)
    models = [m for m in ((payload.get("models") if ok and isinstance(payload, dict) else None)
                          or []) if isinstance(m, dict) and str(m.get("source_config") or "")
           and Path(str(m.get("source_config"))).is_file()]
    want = str(_provider_block().get("model") or "")
    source = ""
    for entry in models:
        if want and str(entry.get("id") or entry.get("name") or "") == want:
            source = str(entry.get("source_config"))
            break
    if not source and models:
        present = [m for m in models if str(m.get("component_status") or "") == "present"]
        source = str((present or models)[0].get("source_config"))

    if name in startable:
        if source and source != startable[name]:
            return _dash_pin(launcher, home, name, source, exists=True) or name
        return name
    if source:
        return _dash_pin(launcher, home, name, source, exists=name in ids)
    if len(startable) == 1:
        return next(iter(startable))
    if len(ids) == 1:
        return ids[0]                      # broken, but its error is the true one
    return ""


def _dash_pin(launcher, home, name: str, source: str, *, exists: bool) -> str:
    """``profile create`` or ``profile use-config`` so profile *name* names *source*."""
    verb = "use-config" if exists else "create"
    ok, _res = launcher.run_cli_json(
        home, ["profile", verb, name, "--from-config", source, "--output", "json"], timeout=40.0)
    return name if ok else ""


def _restart_app_host(settings: dict) -> str:
    """Replace a strict (shell-owned) host with a plugin-owned non-strict one.

    Only one host can hold the profile's chat store, so the shell must go
    first; its host dies with it. Returns the new root or ``""``. When the
    desktop app is open, its host belongs to the person: never kill it --
    the load reports the refusal instead.
    """
    if _desktop_app_pid() > 0:
        return ""
    launcher = _launcher()
    launcher.kill_desktop_app()
    time.sleep(1.0)
    home = launcher.find_home(str(settings.get("strata_home") or ""))
    ok, _error = launcher.spawn_host(home, log_path=_PLUGIN_DIR / "_strata_host.log")
    if not ok:
        return ""
    deadline = time.time() + 45.0
    while time.time() < deadline:
        root, _state = _app_state(fresh=True)
        if root:
            return root
        time.sleep(0.5)
    return ""


def _app_load_worker(model: str) -> None:
    """Load through the desktop app: ensure a host runs, then POST its load job.

    The host is started plugin-owned (non-strict, page token reachable) rather
    than through the shell: the shell's window token lives only in its window,
    so a shell-started host answers every external POST ``403 bad-token`` and
    the load never starts. When a host already answers, a ``403 bad-token``
    restart swaps it for a plugin-owned one and retries once.
    """
    app = _app_mod()
    settings = _settings()
    global _WORKER_IN_FLIGHT
    try:
        app_root, _state = _app_state(fresh=True)
        if not app_root:
            _set_busy(loading=True, phase="starting", target=model, error="", warning="")
            ok, error = _launcher().spawn_host(
                _launcher().find_home(str(settings.get("strata_home") or "")),
                log_path=_PLUGIN_DIR / "_strata_host.log")
            if not ok:
                _set_busy(loading=False, phase="error", error=error)
                return
            deadline = time.time() + 45.0
            while time.time() < deadline:
                app_root, _state = _app_state(fresh=True)
                if app_root:
                    break
                time.sleep(0.5)
            if not app_root:
                _set_busy(loading=False, phase="error",
                          error="the Strata app host did not become ready within 45s")
                return

        _set_busy(loading=True, phase="loading", target=model, error="")
        pre_state = app.app_state(app_root, _PROBE_TIMEOUT)
        seen_jobs = {json.dumps(job, sort_keys=True, default=str)
                     for job in (pre_state.get("jobs") or [] if isinstance(pre_state, dict) else [])
                     if isinstance(job, dict)}
        if model:
            code, payload = app.load_model(
                app_root, model,
                restart_host=lambda: _restart_app_host(settings))
            if code not in (200, 202):
                detail = ""
                if isinstance(payload, dict):
                    err = payload.get("error")
                    detail = (err.get("message") if isinstance(err, dict) else str(err or "")) or ""
                _set_busy(loading=False, phase="error",
                          error=detail or f"the app answered {code or 'nothing'}")
                return

        _set_busy(loading=True, phase="waiting-resident", target=model, error="")
        inst = app.wait_ready(app_root, _LOAD_TIMEOUT, poll_s=2.0, model=model,
                              ignore_jobs=seen_jobs)
        if inst is None:
            # The app's own job list says why (its last error job, when one exists).
            state = app.app_state(app_root)
            reason = ""
            jobs = state.get("jobs") if isinstance(state, dict) else None
            for job in reversed(jobs or []):
                if not isinstance(job, dict):
                    continue
                status = str(job.get("state") or job.get("status") or "").lower()
                if status in ("error", "failed", "cancelled", "canceled"):
                    err = job.get("error")
                    if isinstance(err, dict):
                        err = err.get("message") or err.get("detail") or ""
                    reason = str(err or job.get("summary") or "")
                    break
            _set_busy(loading=False, phase="error",
                      error=reason[:280] or "the app's model did not become ready")
            return
        _set_busy(loading=False, phase="done", target=_instance_model_id(inst) or model,
                  error="", warning="")
    except Exception as exc:  # health: allow BLE001
        _set_busy(loading=False, phase="error", error=f"{type(exc).__name__}: {exc}"[:300])
    finally:
        with _BUSY_LOCK:
            _WORKER_IN_FLIGHT = False


def _load_worker(root: str, key: str, model: str, allow_start: bool) -> None:
    """Start (if needed), load, then wait for residency. Reports phases via /status."""
    global _WORKER_IN_FLIGHT
    try:
        settings = _settings()
        live = _live_root(root, key)
        # `_live_root` falls back to the first healthy root, and an idle app host
        # (47831, no ready/resident instance) counts as one -- but it is not an
        # engine: headless start must still run, or the worker would POST /v1/load
        # to the app gateway and wait for a model nobody started. Only an app host
        # actually owning an instance is already serving for this worker.
        if live and _url_port(urllib.parse.urlparse(live), 0) == _APP_HOST_PORT:
            app = _app_mod()
            state = app.app_state(live.rstrip("/"), _PROBE_TIMEOUT)
            if app.ready_instance(state) is None and app.resident_instance(state) is None:
                live = None
        if not live:
            if not allow_start:
                _set_busy(loading=False, phase="error", error="backend is not running")
                return
            home = _launcher().find_home(str(settings.get("strata_home") or ""))
            profile = _dashboard_profile(home, settings)
            if not profile:
                _set_busy(loading=False, phase="error",
                          error="no saved Strata profile to start")
                return
            _set_busy(loading=True, phase="starting", target=model, error="", warning="")
            ok, error = _launcher().spawn_runtime_start(
                home, profile, log_path=_PLUGIN_DIR / "_strata_start.log")
            if not ok:
                _set_busy(loading=False, phase="error", error=error)
                return

        _set_busy(loading=True, phase="waiting", target=model, error="")
        live = _wait_live_root(root, key, 90.0, strict=True)
        if not live:
            # Background only: report the failure instead of launching the desktop
            # app. The chip never opens the GUI; the runtime's own log says why.
            tail = ""
            try:
                tail = _launcher().read_tail(_PLUGIN_DIR / "_strata_start.log") or ""
            except Exception:
                tail = ""
            _set_busy(loading=False, phase="error",
                      error=("the background runtime did not answer within 90s"
                             + (f" ({tail})" if tail else ""))[:300])
            return

        _set_busy(loading=True, phase="loading", target=model, error="")
        code, payload = _post_json(f"{live}/v1/load", key,
                                   {"model": model} if model else {}, 60.0)
        if code not in (200, 202):
            detail = ""
            if isinstance(payload, dict):
                err = payload.get("error")
                detail = (err.get("message") if isinstance(err, dict) else str(err or "")) or ""
            _set_busy(loading=False, phase="error",
                      error=detail or f"/v1/load answered {code or 'nothing'}")
            return

        _set_busy(loading=True, phase="waiting-resident", target=model, error="")
        deadline = time.time() + _LOAD_TIMEOUT
        ctx = 0
        while time.time() < deadline:
            loaded, served, ctx, _state = _served_state(live, key)
            if loaded and served and model and served.strip().lower() != model.strip().lower():
                _set_busy(loading=False, phase="error",
                          error=f"Strata serves {served}, not the selected {model}")
                return
            if loaded and (not model or not served or served.strip().lower() == model.strip().lower()):
                warning = ""
                if ctx and ctx < 64000:
                    warning = (f"Strata serves a {ctx:,}-token window, below Hermes' 64K "
                               f"floor — turns will be refused. Relaunch Strata with at "
                               f"least 64K context (--context 64k).")
                try:
                    _launcher().register_gui_connection(
                        live, key, (served or model or "").strip(), ctx)
                except Exception:
                    pass
                _set_busy(loading=False, phase="done", target=model or served, error="",
                          warning=warning)
                return
            time.sleep(2.0)
        _set_busy(loading=False, phase="error",
                  error="the model did not become resident within %ds" % int(_LOAD_TIMEOUT))
    except Exception as exc:  # health: allow BLE001
        _set_busy(loading=False, phase="error", error=f"{type(exc).__name__}: {exc}"[:300])
    finally:
        with _BUSY_LOCK:
            _WORKER_IN_FLIGHT = False


@router.post("/load")
def load_model_route(payload: _LoadBody | None = None) -> Any:
    """Accept a load and return; progress is reported through ``/status``."""
    global _WORKER_IN_FLIGHT
    settings = _settings()
    base_url = str(settings["base_url"]).rstrip("/")
    root = _api_root(base_url)
    key = _api_key(str(settings["key_env"]))
    model = str((payload.model if payload else "") or "").strip() or \
        str(_provider_block().get("model") or "")

    with _BUSY_LOCK:
        if _WORKER_IN_FLIGHT:
            return {"ok": True, "accepted": True, "target": model, "already": True}
        _WORKER_IN_FLIGHT = True

    try:
        _set_busy(loading=True, phase="starting", target=model, error="", warning="",
                  since=time.time())

        # Background only: the chip never launches the desktop app. `runtime start`
        # loads the model headless and the GUI picks it up through its API
        # connection (register_gui_connection), so opening the GUI later is enough.
        use_app = False
        target_worker = _load_worker
        worker_args = (root, key, model, bool(settings["autostart"]))

        threading.Thread(target=target_worker, daemon=True, args=worker_args).start()
    except Exception as exc:  # health: allow BLE001
        with _BUSY_LOCK:
            _WORKER_IN_FLIGHT = False
        _set_busy(loading=False, phase="error", error=str(exc)[:200])
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)[:200]})

    try:
        starting_backend = _live_root(root, key) is None
    except Exception:  # health: allow BLE001 -- the worker owns the real state now
        starting_backend = False
    return {"ok": True, "accepted": True, "target": model, "via_app": use_app,
            "starting_backend": starting_backend}


_TOGGLE_KEYS = ("unload_on_switch", "autostart", "prefer_app")


@router.post("/settings")
def settings_write(payload: dict) -> Any:
    """Persist the chip's toggles to the override file the agent reads.

    Deliberately NOT written to config.yaml: the agent half writes that file (catalog
    sync) from a different process, and Hermes' config lock is process-local. One writer
    per file removes the race; the agent merges this file over the config defaults.
    """
    keys = [k for k in _TOGGLE_KEYS if isinstance(payload, dict) and k in payload]
    if not keys:
        return JSONResponse(status_code=400, content={"ok": False, "error": "nothing to set"})

    path = _PLUGIN_DIR / _OVERRIDE_NAME
    try:
        with _SETTINGS_WRITE_LOCK:
            current = _read_json_file(path)
            written = {}
            for key in keys:
                written[key] = _as_bool(payload[key], current.get(key, key != "prefer_app"))
                current[key] = written[key]
            _write_json_atomic(path, current)
        global _SETTINGS_CACHE, _SETTINGS_AT
        _SETTINGS_CACHE, _SETTINGS_AT = None, 0.0
    except PermissionError as exc:
        return JSONResponse(status_code=403, content={"ok": False, "error": str(exc)})
    except Exception as exc:  # health: allow BLE001
        return JSONResponse(status_code=500, content={"ok": False, "error": type(exc).__name__})
    return {"ok": True, **written}


# ── picker selection watch (state.db) — proven Unsloth pattern ───────────────
#
# The Hermes picker writes a session's new model to state.db AT SELECTION TIME.
# The agent half's pre_api_request only fires on the first prompt, so a
# session-scoped picker pick is invisible until the user sends a message. A
# read-only state.db poll closes that gap: the instant a session's model changes
# to an id Strata serves, load it — no prompt required.
#
# Conservative by design:
#   * only CHANGES are reacted to — the first poll is a silent baseline, so
#     stale sessions never grab VRAM on dashboard boot;
#   * only ids the Strata provider declares (providers.strata.models) are
#     warmed, so a lookalike id on another provider never loads Strata;
#   * already-resident / busy are respected via _served_state + _BUSY.

_PICKER_WATCH_S = 1.5
_picker_seen: dict = {}
_picker_seen_lock = threading.Lock()
_picker_started = False
_picker_start_lock = threading.Lock()
_SERVED_CACHE: tuple = (0.0, set())
_SERVED_TTL = 15.0


def _state_db_path() -> Path:
    return _hermes_home() / "state.db"


def _read_session_models() -> dict | None:
    db = _state_db_path()
    if not db.is_file():
        return None
    try:
        import sqlite3

        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = con.execute("SELECT id, model FROM sessions").fetchall()
        finally:
            con.close()
    except Exception:  # health: allow BLE001
        return None
    return {str(r[0]): str(r[1] or "") for r in rows if r and r[0]}


def _strata_served_ids() -> set:
    """Model ids the Strata provider declares (what the Hermes picker lists)."""
    global _SERVED_CACHE
    now = time.monotonic()
    if _SERVED_CACHE[1] and (now - _SERVED_CACHE[0]) < _SERVED_TTL:
        return set(_SERVED_CACHE[1])
    try:
        ids = {str(m).strip().lower()
               for m in _declared_model_ids(_provider_block()) if str(m).strip()}
    except Exception:  # health: allow BLE001
        ids = set()
    _SERVED_CACHE = (now, ids)
    return set(ids)


def _picker_tick(seen: dict, current, served: set):
    if current is None:
        return [], seen
    if not seen:
        return [], dict(current)  # baseline
    changed = [m for sid, m in current.items() if seen.get(sid) != m]
    if not served:
        return [], dict(current)
    targets = []
    for m in changed:
        ml = str(m or "").strip().lower()
        if not ml:
            continue
        if ml in served or any(ml.endswith("/" + s) for s in served):
            targets.append(m)
    return targets, dict(current)


def _picker_warm(model: str) -> None:
    """Load a picker-selected Strata model through the same path as the chip's Load."""
    try:
        with _BUSY_LOCK:
            if _WORKER_IN_FLIGHT:
                return
        settings = _settings()
        root = _api_root(str(settings["base_url"]).rstrip("/"))
        key = _api_key(str(settings["key_env"]))
        live = _live_root(root, key)
        if live:
            loaded, served, _ctx, _state = _served_state(live, key)
            if loaded and served and served.strip().lower() == model.strip().lower():
                return
        load_model_route(_LoadBody(model=model))
    except Exception:  # health: allow BLE001
        pass


def _start_picker_watcher() -> None:
    global _picker_started
    with _picker_start_lock:
        if _picker_started:
            return
        _picker_started = True

    def _loop():
        while True:
            try:
                current = _read_session_models()
                served = _strata_served_ids()
                with _picker_seen_lock:
                    targets, nxt = _picker_tick(_picker_seen, current, served)
                    _picker_seen.clear()
                    _picker_seen.update(nxt)
                for m in targets:
                    _picker_warm(m)
                time.sleep(_PICKER_WATCH_S)
            except Exception:  # health: allow BLE001
                time.sleep(_PICKER_WATCH_S)

    try:
        threading.Thread(target=_loop, name="strata-picker-watch", daemon=True).start()
    except Exception:  # health: allow BLE001
        with _picker_start_lock:
            _picker_started = False


_start_picker_watcher()
