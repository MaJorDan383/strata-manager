"""Keep Strata usable from Hermes when nothing is serving.

Strata's engine is owned by its runtime (the desktop app's Start button, or
``strata runtime start``). When that instance is not up, Hermes' ``strata`` provider row
is a dead endpoint: every turn fails with a transport error and falls back to another
provider, which is silent and expensive. Two independent problems, two fixes:

1. **The catalog goes stale in the picker.** A ``providers.<slug>`` row only live-probes
   ``/v1/models`` when it is the current provider (or the caller asked for a refresh),
   and a stopped Strata answers nothing at all. Fix: mirror the served catalog into
   ``providers.strata.models`` whenever the server answers, so the picker is right
   whether Strata is up, down or between models.

2. **Nothing is listening.** ``pre_api_request`` fires before every real call; when the
   request targets Strata and the port is dead, start the saved profile with Strata's own
   documented ``strata runtime start`` (the same ``strata_control.runtime.start`` the
   desktop app's Start button runs), then wait for ``/health`` before letting the call go.

Design constraints carried over from the Unsloth lifecycle plugin, for the same reasons:

* ``pre_api_request`` is **abandoned** at ``plugins.hook_callback_timeout`` (30 s default),
  so the start path only spawns and polls a bounded window; the CLI child keeps working
  after the hook is abandoned.
* The spawn must never show a console window (see ``strata_launch.hidden_popen_kwargs``).
* Writes go through ``save_config`` and only when something changed, so a turn cannot
  churn ``config.yaml``.
* Everything is best-effort: a plugin that breaks a turn to tidy a picker is worse than a
  stale picker. Every entry point swallows its own exceptions.

Strata specifics this half encodes:

* ``/health`` is unauthenticated and 2 ms, and its ``service`` field is ``"strata"`` --
  that is how a port is identified as Strata rather than something else.
* ``/v1/unload`` frees VRAM but needs a JSON content type (Strata refuses a plain form
  POST so a random web page cannot unload the model); no ``Origin`` header means "not a
  browser", which is what we are.
* The served model id changes with whatever the app loaded last, and Hermes always asks
  for the configured default. So the sync also repoints ``providers.strata.model`` at the
  single served id when the configured one is gone -- otherwise every turn 404s.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

MODULE_VERSION = 1

# ── defaults (all overridable through plugins.entries.strata-lifecycle.settings) ──
DEFAULT_PROVIDER = "strata"
DEFAULT_BASE_URL = "http://127.0.0.1:18500"
#: Strata's app default engine port (host/server/native-control.mjs, "18500+ range").
DEFAULT_PORT = 18500
DEFAULT_KEY_ENV = "STRATA_API_KEY"
#: Profile this plugin saves for an installed model when nothing startable exists. Named,
#: so it is obvious in `strata profile list` which profile the plugin created.
DEFAULT_PROVISION_PROFILE = "hermes"

# The hook is abandoned at the 30 s callback timeout; leave room for the call itself.
# Measured on this host: profile discovery 1.4 s + a spawn that returns instantly, so the
# wait dominates. A cold engine that needs longer keeps starting behind us (the CLI is its
# own process).
HEALTH_DEADLINE_S = 14.0
# Off the turn path, a CLI child plus a catalog read can be slow, but nothing like
# Unsloth's 43 s cold catalog: Strata answers /v1/models in ~2 ms once bound.
SYNC_TIMEOUT_S = 30.0
# The host answers /health as soon as it binds, but /v1/models lists only READY instances:
# at boot a model can still be loading (measured ~30-45 s here). The load-time sync
# re-probes for about a minute before giving up on an empty catalog, instead of leaving
# the picker stale until some later turn happens to target Strata.
LOAD_SYNC_RETRIES = 6
LOAD_SYNC_RETRY_GAP_S = 10.0
PROBE_TIMEOUT_S = 2.5
HEALTH_TIMEOUT_S = 0.6
# Unloading a 24-40 GB expert pack is a real teardown, not an HTTP formality.
UNLOAD_TIMEOUT_S = 200.0
# A broken profile must not spawn a child on every single turn.
START_BACKOFF_S = 120.0
# "Bound but not healthy yet" is remembered, so a foreign process squatting the port does
# not cost HEALTH_DEADLINE_S on every turn.
BOUND_UNHEALTHY_BACKOFF_S = 60.0
# A CLI call is ~0.4 s; discovery is cached so it never runs per turn.
PROFILE_TTL_S = 60.0
#: The Strata desktop app's host port (strata_app.py / shell-prefs.mjs DEFAULT_PORT).
APP_HOST_PORT = 47831
#: After the app accepts a load job, how long ``pre_api_request`` waits for the engine to
#: answer through the app. The hook is abandoned at 30 s either way; a longer load keeps
#: going behind it and the next turn finds the model resident.
APP_LOAD_WAIT_S = 26.0
#: How long to keep polling the app's state for a ready instance after its load job ends
#: (off the turn path, in the worker thread).
APP_READY_WAIT_S = 240.0
#: How long a freshly spawned app has to bring its host API up before the start falls
#: back to the headless path.
APP_HOST_WAIT_S = 45.0

_STATE_LOCK = threading.Lock()
_RUNTIME_LOCK = threading.Lock()
_LAST_FAILED_START = 0.0


class _WatcherRetired(BaseException):
    """Raised inside a previous module load's watcher thread to end it on plugin reload.

    A ``BaseException`` so the watcher loop's own ``except Exception`` guards do not
    swallow it; the loop catches it explicitly and returns, so the thread ends without
    reaching Python's unhandled-exception hook (which logged the old ``SystemExit`` as a
    gateway crash on every reload).
    """
_LAST_APP_FAIL_AT = 0.0
_START_IN_FLIGHT = False
#: Set by ``_start_via_app``'s installed guard when it refuses a load job because the
#: model is not installed. The headless fallback must then not start a *different* model
#: and pretend the pick worked -- the turn should fail clearly instead.
_APP_REFUSED_UNINSTALLED = False
_SYNC_IN_FLIGHT = False
_UNLOAD_IN_FLIGHT = False
_PRELOAD_IN_FLIGHT = False
_PRELOAD_DESIRED = ""
_LOAD_SYNC_DONE = threading.Event()
_LAST_START_ERROR = ""
_LAST_START_AT = 0.0
_BOUND_UNHEALTHY_UNTIL = 0.0
# turn_id -> True once a Strata request was seen for that turn (a fallback chain issues
# several pre_api_request calls per turn with different providers).
_TURN_SAW_STRATA: dict[str, bool] = {}
# dict, not set: trimming must evict OLDEST first.
_UNLOADED_TURNS: dict[str, bool] = {}
# session_id -> True while that session has Strata in use. The automatic unload fires only
# when THIS session then sends a turn on another provider; another chat/session switching
# its provider must not evict the model the Strata session is still using.
_SESSIONS_USING_STRATA: dict[str, bool] = {}
_MAX_TURN_TRACK = 128

_SETTINGS_CACHE: tuple[object, dict] | None = None
_API_KEY_CACHE: dict[str, tuple[object, str]] = {}
_HOME_CACHE: tuple[float, Path | None] | None = None
_PROFILE_CACHE: tuple[float, str] | None = None
_LAUNCHER = None
_CATALOG = None
_APP = None

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_DESKTOP_APP_EXE = "strata-desktop.exe"
_TH32CS_SNAPPROCESS = 0x00000002
if os.name == "nt":  # pragma: no cover - platform specific
    import ctypes as _ct
    from ctypes import wintypes as _wt

    class _PROCESSENTRY32W(_ct.Structure):
        _fields_ = [
            ("dwSize", _wt.DWORD),
            ("cntUsage", _wt.DWORD),
            ("th32ProcessID", _wt.DWORD),
            ("th32DefaultHeapID", _ct.POINTER(_ct.c_ulong)),
            ("th32ModuleID", _wt.DWORD),
            ("cntThreads", _wt.DWORD),
            ("th32ParentProcessID", _wt.DWORD),
            ("pcPriClassBase", _ct.c_long),
            ("dwFlags", _wt.DWORD),
            ("szExeFile", _wt.WCHAR * 260),
        ]
else:
    _PROCESSENTRY32W = None  # type: ignore[assignment]

_PLUGIN_DIR = Path(__file__).resolve().parent
_RUNTIME_NAME = "_runtime.json"
_OVERRIDE_NAME = "_settings_override.json"
# The runtime-start child's own output. Strata's reason for refusing a start appears here
# and nowhere else, so a failed autostart can explain itself instead of reporting a timeout.
_START_LOG_NAME = "_strata_start.log"
# The desktop app's stdout/stderr when the plugin launches it (a crashed host says why).
_APP_LOG_NAME = "_strata_app.log"
_HOST_LOG_NAME = "_strata_host.log"


# ─────────────────────────── shared modules, by path ───────────────────────────


def _by_path(filename: str):
    """Import a sibling module by file path.

    ``__init__`` is loaded under more than one name (``hermes_plugins.strata_lifecycle``
    in the gateway, by file path in the test harness), so a relative import is not
    dependable. Both modules are stdlib-only by design, which is what lets the dashboard
    half import the same code from a different process.
    """
    global _LAUNCHER
    if filename == "strata_launch.py" and _LAUNCHER is not None:
        return _LAUNCHER
    path = _PLUGIN_DIR / filename
    spec = importlib.util.spec_from_file_location("strata_lifecycle_" + filename[:-3], path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    if filename == "strata_launch.py":
        _LAUNCHER = mod
    return mod


def _launcher():
    return _by_path("strata_launch.py")


def _app():
    global _APP
    if _APP is None:
        _APP = _by_path("strata_app.py")
    return _APP


def _catalog_mod():
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = _by_path("strata_catalog.py")
    return _CATALOG


# ─────────────────────────── handoff files ───────────────────────────
# Hermes' config lock is a process-local RLock, so the agent and the dashboard writing
# config.yaml concurrently could each lose the other's change. The halves own ONE file
# each: _runtime.json (agent -> dashboard) and _settings_override.json (dashboard -> agent).


def _atomic_write_json(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: could not write %s", path.name, exc_info=True)


def _file_sig(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _read_override() -> dict:
    try:
        raw = (_PLUGIN_DIR / _OVERRIDE_NAME).read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:  # health: allow BLE001
        return {}


def _publish_runtime(**fields) -> None:
    """Merge diagnostics into ``_runtime.json`` for the chip. Never raises."""
    try:
        path = _PLUGIN_DIR / _RUNTIME_NAME
        with _RUNTIME_LOCK:
            current: dict = {}
            try:
                existing = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(existing, dict):
                    current = existing
            except Exception:  # health: allow BLE001
                current = {}
            current.update(fields)
            current["updated_at"] = time.time()
            _atomic_write_json(path, current)
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: runtime publish failed", exc_info=True)


# ─────────────────────────── settings ───────────────────────────


def _config_sig():
    try:
        from hermes_cli.config import get_config_path

        st = Path(get_config_path()).stat()
        return (st.st_mtime_ns, st.st_size)
    except Exception:  # health: allow BLE001
        return None


def _settings() -> dict:
    """Plugin settings via the canonical read, with safe defaults.

    ``plugins.entries.<id>.settings`` is the documented home for plugin tunables, so no
    new config key is invented here. Memoized on ``config.yaml`` and the override file,
    because this runs before every API request.
    """
    global _SETTINGS_CACHE
    sig = (_config_sig(), _file_sig(_PLUGIN_DIR / _OVERRIDE_NAME))
    if _SETTINGS_CACHE is not None and _SETTINGS_CACHE[0] == sig:
        return dict(_SETTINGS_CACHE[1])
    out = _read_settings()
    override = _read_override()
    for key in ("unload_on_switch", "autostart", "prefer_app"):
        if key in override:
            out[key] = _as_bool(override[key], default=out[key])
    _SETTINGS_CACHE = (sig, out)
    return dict(out)


def _read_settings() -> dict:
    out = {
        "provider": DEFAULT_PROVIDER,
        "base_url": DEFAULT_BASE_URL,
        "key_env": DEFAULT_KEY_ENV,
        "autostart": True,
        "sync_models": True,
        "unload_on_switch": True,
        # Headless first: `strata runtime start` for the saved profile, no app spawned.
        # The runtime writes Strata's own runtime/procs records, so when the desktop app
        # is opened later its `strata_status` scan reports the loaded model under
        # `external` (`/api/native`). True starts the model THROUGH the desktop app
        # instead (minimized, tray-resident; its GUI then owns the instance).
        "prefer_app": False,
        "profile": "",
        "provision_profile": DEFAULT_PROVISION_PROFILE,
        "strata_home": "",
        "model": "",
    }
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        entry = ((cfg.get("plugins") or {}).get("entries") or {}).get("strata-lifecycle") or {}
        user = entry.get("settings") if isinstance(entry, dict) else None
        if isinstance(user, dict):
            for key in out:
                if key in user and user[key] is not None:
                    out[key] = user[key]
        for flag in ("autostart", "sync_models", "unload_on_switch", "prefer_app"):
            out[flag] = _as_bool(out[flag], default=True)
        # The provider block is the source of truth for the endpoint, so a user who
        # repointed providers.strata does not have to repoint the plugin too.
        prov = (cfg.get("providers") or {}).get(out["provider"]) or {}
        if isinstance(prov, dict):
            out["base_url"] = str(prov.get("base_url") or out["base_url"])
            out["key_env"] = str(prov.get("key_env") or out["key_env"])
            out["model"] = str(prov.get("model") or out.get("model") or "")
    except Exception:  # health: allow BLE001 -- settings must never break a hook
        logger.debug("strata-lifecycle: settings read failed; using defaults", exc_info=True)
    return out


def _as_bool(value: object, *, default: bool) -> bool:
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


def _api_key(key_env: str) -> str:
    """The bearer token Strata expects (env first, then ``.env``), memoized on the file.

    A keyless Strata is legitimate (``--no-api-key``), so an empty result is a supported
    state, not an error: requests then go out without an Authorization header.
    """
    val = (os.environ.get(key_env) or "").strip()
    if val:
        return val
    try:
        from hermes_constants import get_hermes_home

        env_path = Path(get_hermes_home()) / ".env"
        try:
            st = env_path.stat()
            sig: object = (st.st_mtime_ns, st.st_size)
        except OSError:
            return ""
        cached = _API_KEY_CACHE.get(key_env)
        if cached is not None and cached[0] == sig:
            return cached[1]
        found = ""
        if env_path.is_file():
            for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith(f"{key_env}="):
                    found = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        _API_KEY_CACHE[key_env] = (sig, found)
        return found
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: .env key read failed", exc_info=True)
    return ""


# ─────────────────────────── URL + HTTP helpers ───────────────────────────


def _host_port(base_url: str, *, want_root: bool = False):
    """``(host, port)`` for a base URL -- plus the root URL when *want_root*.

    One parser for every caller, so the port probed for openness and the root used for
    ``/health`` can never disagree. The root keeps any path prefix and the scheme's
    default port rather than inventing one.
    """
    from urllib.parse import urlparse

    raw = (base_url or "").strip()
    if raw and "//" not in raw:
        raw = f"http://{raw}"
    url = raw.rstrip("/")
    for suffix in ("/v1/chat/completions", "/v1", "/api"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)]
            break
    try:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "http").lower()
        host = parsed.hostname or "127.0.0.1"
        explicit = parsed.port
        path = (parsed.path or "").rstrip("/")
    except Exception:  # health: allow BLE001
        return ("127.0.0.1", DEFAULT_PORT, "http://127.0.0.1:%d" % DEFAULT_PORT) \
            if want_root else ("127.0.0.1", DEFAULT_PORT)

    default_port = {"http": 80, "https": 443}.get(scheme, DEFAULT_PORT)
    if not want_root:
        return host, explicit or DEFAULT_PORT
    port = explicit or default_port
    host_for_url = f"[{host}]" if ":" in host else host
    netloc = f"{host_for_url}:{explicit}" if explicit else host_for_url
    return host, port, f"{scheme}://{netloc}{path}"


def _api_root(base_url: str) -> str:
    """``base_url`` minus its OpenAI path suffix: the root the control routes live under.

    A provider row's ``base_url`` is the *inference* endpoint (``http://host:18500/v1``),
    but ``/health`` hangs off the root. Naive concatenation yields ``/v1/health``, which
    404s and reads as "server down" forever.
    """
    return _host_port(base_url, want_root=True)[2]


def _get(url: str, key: str, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        # HTTPError holds a socket; closing it explicitly avoids a descriptor leak on a
        # helper this hot.
        try:
            exc.close()
        except Exception:  # health: allow BLE001
            pass
        return exc.code, b""
    except Exception:  # health: allow BLE001 -- refused/timeout are both "not up"
        return 0, b""


def _json_get(url: str, key: str, timeout: float) -> object | None:
    status, body = _get(url, key, timeout)
    if status != 200 or not body:
        return None
    try:
        return json.loads(body.decode("utf-8", errors="replace"))
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: JSON parse failed for %s", url, exc_info=True)
        return None


def _post_json(url: str, key: str, payload: dict | None, timeout: float) -> tuple[int, object]:
    """POST JSON. Strata's control routes require ``application/json`` from non-browsers."""
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:  # health: allow BLE001
                return resp.status, None
    except urllib.error.HTTPError as exc:
        body = None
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


def _health(base_url: str, key: str, timeout: float = HEALTH_TIMEOUT_S) -> dict | None:
    """Strata's own liveness route: ``{status: ok, service: strata, model, loaded, ...}``.

    ``service`` is the proof that this port is Strata and not some other OpenAI-shaped
    server, so a stale ``base_url`` is detected instead of silently trusted.
    """
    data = _json_get(f"{_api_root(base_url)}/health", key, timeout)
    if isinstance(data, dict) and data.get("service") == "strata":
        return data
    return None


def _health_ok(base_url: str, key: str, timeout: float = HEALTH_TIMEOUT_S) -> bool:
    return _health(base_url, key, timeout) is not None


def _v1_status(base_url: str, key: str, timeout: float = PROBE_TIMEOUT_S) -> dict | None:
    """``GET /v1/status``: loaded state, context, concurrency, activity (one call)."""
    data = _json_get(f"{_api_root(base_url)}/v1/status", key, timeout)
    return data if isinstance(data, dict) else None


def _live_catalog(base_url: str, key: str, timeout: float = SYNC_TIMEOUT_S) -> list | None:
    """The served catalog, or ``None`` when the server did not answer.

    ``None`` and ``[]`` mean different things: an empty list is a server that is up and
    reports no model (fully unloaded), which must NOT prune the declared picker list --
    a model id that is temporarily unloadable is still the right thing to ask for.
    """
    data = _json_get(f"{_api_root(base_url)}/v1/models", key, timeout)
    if not isinstance(data, dict):
        return None
    items = data.get("data")
    if not isinstance(items, list):
        return None
    return items


def _endpoint_candidates(base_url: str) -> list[str]:
    """Ports worth probing when the configured endpoint does not answer.

    The desktop app's host (47831) is the stable gateway: it always carries the serving
    key Hermes uses and proxies to the loaded engine whatever port the engine took. The
    app's own engine takes ``18500+``, a headless ``strata runtime start`` serves whatever
    port the run config names (measured: 8080), so a stale ``base_url`` is a real failure
    mode -- the row keeps pointing at a port nothing serves while the model answers
    elsewhere.
    """
    host, _port, root = _host_port(base_url, want_root=True)
    out = [root]
    for port in (APP_HOST_PORT,) + tuple(_launcher().PORT_CANDIDATES):
        cand = f"http://{host}:{port}"
        if cand not in out:
            out.append(cand)
    return out


def _first_healthy(base_url: str, key: str, timeout: float = HEALTH_TIMEOUT_S,
                   *, model: str = "", require_ready: bool = False) -> str | None:
    """The answering root among the candidates, as a ``.../v1`` base URL, or ``None``.

    Socket first so a closed port costs microseconds; only an open port pays the HTTP probe.
    When several roots answer (the desktop app on 18500 with no model resident, a headless
    ``runtime start`` on 8080 with the weights loaded), prefer the one whose ``/health``
    reports ``loaded: true``: the app's idle endpoint must not hide the serving instance
    from the chip or the unload path. Falls back to the first healthy root when none has a
    model loaded yet, so cold-start polling keeps working.

    ``require_ready`` only accepts a truly resident model (used by the start waits);
    ``model`` filters candidates to the selected id, so an old model being swapped out
    is not mistaken for the newly selected one.

    The app host (``47831``) is special: its ``/health`` is the SPA shell (HTML), not
    Strata's JSON probe, so its health comes from its own ``/api/native`` surface via
    ``strata_app.find_host`` / ``app_state`` instead -- and a ready instance there means
    the host is serving with Hermes' own key already accepted.
    """
    launcher = _launcher()
    app_mod = _app()
    first_healthy: str | None = None
    for root in _endpoint_candidates(base_url):
        host, port = _host_port(root)
        if not launcher.port_open(host, port, 0.12):
            continue
        if port == APP_HOST_PORT:
            # The app host answers on /api/native even when its engine was
            # idle-unloaded. Only treat it as a serving root when it actually
            # owns a ready/loading instance; otherwise skip it so the start
            # path reloads the model through the app.
            if app_mod.find_host(APP_HOST_PORT) is None:
                continue
            state = app_mod.app_state(root, timeout)
            ready_inst = app_mod.ready_instance(state)
            inst = ready_inst if ready_inst is not None else app_mod.resident_instance(state)
            if inst is None or (require_ready and ready_inst is None):
                continue
            if model and not _instance_model_matches(inst, model):
                continue
            candidate = root.rstrip("/") + "/v1"
            if first_healthy is None:
                first_healthy = candidate
            if ready_inst is not None:
                return candidate
            continue
        health = _health(root, "", timeout)
        if health is None:
            continue
        if model:
            served = str(health.get("model") or "").strip()
            if served and served.lower() != model.strip().lower():
                continue
        candidate = root.rstrip("/") + "/v1"
        if health.get("loaded"):
            return candidate
        if not require_ready and first_healthy is None:
            first_healthy = candidate
    return first_healthy


def _app_host_idle(base_url: str, key: str, timeout: float = 1.5) -> str | None:
    """The app host when it runs but has no resident model (idle-unloaded or stopped).

    The app's own control plane stays up (its host answers on ``/api/native``) even when
    the data plane stopped, so "host answers" is not "model loaded". Returns the host root
    when there is *no ready and no loading* instance -- i.e. the app has stopped the idle
    engine and the plugin must ask it to load again -- else None. This is what stops the
    plugin from leaving a request hanging on a dead engine port.
    """
    root = _app_host()
    if root is None:
        return None
    state = _app().app_state(root, timeout)
    if isinstance(state, dict) and "instances" in state and not state.get("instances"):
        return root                     # app host up, valid empty state: engine stopped
    if app_ready_or_loading(state):
        return None
    return root


def app_ready_or_loading(state: dict) -> bool:
    """True when the app owns a ready or in-progress instance (no idle stop pending)."""
    return _app().ready_instance(state) is not None or \
        _app().resident_instance(state) is not None


def _adopt_endpoint(found: str, provider: str) -> str:
    """Point ``providers.<slug>.base_url`` at where Strata actually answers.

    Only for the same (loopback) host: repointing a remote URL on a port sweep would be a
    guess, not a fix. Returns the base URL to use for this turn either way.
    """
    settings = _settings()
    configured = str(settings.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
    if found.rstrip("/") == configured:
        return configured
    try:
        c_host, _c_port, _ = _host_port(configured, want_root=True)
        f_host, _f_port, _ = _host_port(found, want_root=True)
        if c_host.lower() not in _LOOPBACK_HOSTS or f_host.lower() != c_host.lower():
            return configured
        try:
            from hermes_cli.config import load_config, save_config
        except Exception:  # health: allow BLE001 -- no config writer in this process
            return found

        cfg = load_config()
        prov = (cfg.get("providers") or {}).get(provider)
        if not isinstance(prov, dict):
            return configured
        if str(prov.get("base_url") or "").rstrip("/") == found.rstrip("/"):
            return found
        prov["base_url"] = found
        cfg.setdefault("providers", {})[provider] = prov
        save_config(cfg)
        logger.info("strata-lifecycle: Strata answers on %s, not %s; providers.%s.base_url "
                    "repointed", found, configured, provider)
        _publish_runtime(detected_base_url=found, base_url=found)
        return found
    except Exception:  # health: allow BLE001 -- a config write failure must not break the turn
        logger.warning("strata-lifecycle: could not adopt %s", found, exc_info=True)
        return found


def _discover_endpoint(base_url: str, key: str) -> tuple[str, dict] | None:
    """Find the Strata server on a nearby port. Returns ``(root, health)`` or ``None``.

    The app gateway has no Strata ``/health`` route: its /health is the SPA shell. For
    that root, build the health summary from the app's native state and installed config;
    engine roots retain the normal JSON /health verification.
    """
    found = _first_healthy(base_url, key)
    if not found:
        return None
    if _host_port(found)[1] == APP_HOST_PORT:
        state = _app().app_state(_api_root(found))
        inst = _app().ready_instance(state) or _app().resident_instance(state)
        if inst is None:
            return None
        return _api_root(found), {"service": "strata", "model": str(inst.get("model") or ""),
                                  "loaded": str(inst.get("phase") or "").lower() != "unloaded",
                                  "max_context": int(inst.get("context") or 0)}
    health = _health(found, "")
    return (_api_root(found), health) if health is not None else None


# ─────────────────────────── install, profile, start ───────────────────────────


def _strata_home() -> Path | None:
    """Strata's install root, cached: a moved install is rare, a per-turn ``stat`` is not."""
    global _HOME_CACHE
    now = time.monotonic()
    if _HOME_CACHE is not None and (now - _HOME_CACHE[0]) < PROFILE_TTL_S:
        return _HOME_CACHE[1]
    explicit = ""
    try:
        explicit = str(_settings().get("strata_home") or "").strip()
    except Exception:  # health: allow BLE001
        explicit = ""
    home = _launcher().find_home(explicit)
    _HOME_CACHE = (now, home)
    return home


def _profile_entries(home: Path | None) -> list[dict]:
    """Saved profiles as ``strata profile list --output json`` reports them."""
    ok, payload = _launcher().run_cli_json(home, ["profile", "list", "--output", "json"],
                                           timeout=20.0)
    if not ok or not isinstance(payload, dict):
        return []
    return [p for p in (payload.get("profiles") or []) if isinstance(p, dict) and p.get("id")]


def _source_exists(entry: dict) -> bool:
    """Whether a profile's run config is actually on disk.

    A profile can outlive the run config it names (the Strata app's own ``app-1`` did,
    after its model was removed). Starting it fails with ``cannot read run config``, so it
    must not win selection over one that can start.
    """
    source = str(entry.get("source_config") or "").strip()
    if not source:
        return False
    try:
        return Path(source).is_file()
    except OSError:
        return False


def _pick_profile(entries: list[dict], configured: str = "") -> str:
    """Choose a profile to start: configured, the app's own, ours, or the only startable one."""
    if configured:
        return configured
    ids = [str(p.get("id")) for p in entries]
    startable = [str(p.get("id")) for p in entries if _source_exists(p)]
    app = [i for i in startable if i.lower().startswith("app")]
    if app:
        return app[0]
    if DEFAULT_PROVISION_PROFILE in startable:
        return DEFAULT_PROVISION_PROFILE
    if len(startable) == 1:
        return startable[0]
    if len(ids) == 1:
        return ids[0]          # even broken: its own error is the most truthful one
    return ""


def _installed_models(home: Path | None) -> list[dict]:
    """Installed run configs as ``strata models list --output json`` reports them."""
    ok, payload = _launcher().run_cli_json(home, ["models", "list", "--output", "json"],
                                           timeout=40.0)
    if not ok or not isinstance(payload, dict):
        return []
    out: list[dict] = []
    for entry in payload.get("models") or []:
        if not isinstance(entry, dict):
            continue
        source = str(entry.get("source_config") or "").strip()
        if source and Path(source).is_file():
            out.append(entry)
    return out


def _last_loaded_model() -> str:
    """What the Strata app loaded last, read from its own state (tie-break hint only).

    ``<profile>/.strata/data/native-host.json`` -> ``lastLoaded.model``. Read-only, and
    only consulted when several installed models exist: it mirrors what Strata's own UI
    had selected.
    """
    try:
        path = _launcher().real_profile() / ".strata" / "data" / "native-host.json"
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        loaded = data.get("lastLoaded") if isinstance(data, dict) else None
        return str((loaded or {}).get("model") or "") if isinstance(loaded, dict) else ""
    except Exception:  # health: allow BLE001
        return ""


def _selected_model(home: Path | None = None, want: str = "") -> dict | None:
    """The model to serve: Strata's current selection, not a saved profile.

    Order: the requested model (a Hermes pick, when it is installed), then the id
    ``providers.strata.model`` names (what Hermes last served), then the model the
    Strata app loaded last, then the first installed model whose components are
    present, then the first installed model.
    """
    models = _installed_models(home)
    if not models:
        return None
    requested = str(want or "").strip()
    if requested:
        for entry in models:
            if str(entry.get("id") or entry.get("name") or "") == requested:
                return entry
    try:
        want_cfg = str(_settings().get("model") or "").strip()
    except Exception:  # health: allow BLE001
        want_cfg = ""
    if want_cfg:
        for entry in models:
            if str(entry.get("id") or entry.get("name") or "") == want_cfg:
                return entry
    last = _last_loaded_model()
    if last:
        for entry in models:
            if str(entry.get("id") or entry.get("name") or "") == last:
                return entry
    present = [m for m in models if str(m.get("component_status") or "") == "present"]
    return (present or models)[0]


def _pin_own_profile(home: Path | None, name: str, source: str) -> str:
    """Point profile *name* at run config *source*, creating it when it does not exist.

    ``strata profile use-config NAME --from-config`` is Strata's documented way to move a
    saved profile onto another run config: when its selection changes (…-balanced ->
    …-compact) this plugin's profile follows it instead of the plugin refusing until a
    profile is made by hand.
    """
    entries = _profile_entries(home)
    existing = next((p for p in entries if str(p.get("id")) == name), None)
    if existing is not None and _source_exists(existing) \
            and str(existing.get("source_config") or "") == source:
        return name
    argv = (["profile", "use-config", name, "--from-config", source, "--output", "json"]
            if existing is not None else
            ["profile", "create", name, "--from-config", source, "--output", "json"])
    ok, _res = _launcher().run_cli_json(home, argv, timeout=40.0)
    if ok:
        logger.info("strata-lifecycle: profile %r -> %s (%s)", name, source, argv[1])
        return name
    for entry in _profile_entries(home):      # "create" refuses a name that already exists
        if str(entry.get("id")) == name and _source_exists(entry):
            return name
    return ""


def _provision_profile(home: Path | None, name: str, want: str = "") -> str:
    """Serve Strata's currently selected model without needing a saved profile.

    Finds the installed run config Strata would start (``strata models list``) and pins the
    plugin's own profile at it (``profile create``, or ``profile use-config`` when it
    already exists). So a machine that never opened the GUI -- or one whose app profile
    lost its run config -- can still start, and switching models in Strata is picked up.
    When *want* names an installed model (a Hermes pick), that one is served instead.
    Returns the profile name, or ``""`` when no installed model exists.
    """
    model = _selected_model(home, want=want)
    if not model:
        return ""
    return _pin_own_profile(home, name, str(model.get("source_config") or ""))


def _discover_profile(home: Path | None = None, model: str = "") -> str:
    """Which saved profile to start.

    The plugin setting wins. Otherwise: the desktop app's own profile (``app-*``) when its
    run config is readable, then a profile this plugin provisioned, then the only startable
    profile. With nothing startable -- or when our own profile points at a model Strata no
    longer selects -- it binds the plugin profile to Strata's current selection. When
    *model* names an installed model (a Hermes pick), our own profile is repinned to it
    first, so the headless fallback starts the picked model, not the stale one the
    profile was pinned to. All through the documented ``strata profile``/``strata models``
    CLI; never by parsing Strata's files.
    """
    global _PROFILE_CACHE
    try:
        configured = str(_settings().get("profile") or "").strip()
    except Exception:  # health: allow BLE001
        configured = ""
    if configured:
        return configured

    # A pick changes the answer, so the cache must not serve a profile pinned to the
    # previous model: recompute whenever a model is requested.
    now = time.monotonic()
    if not model and _PROFILE_CACHE is not None and (now - _PROFILE_CACHE[0]) < PROFILE_TTL_S:
        return _PROFILE_CACHE[1]

    home = home or _strata_home()
    entries = _profile_entries(home)
    profile = _pick_profile(entries)
    startable = {str(p.get("id")): str(p.get("source_config") or "")
                 for p in entries if _source_exists(p)}
    name = DEFAULT_PROVISION_PROFILE
    try:
        name = str(_settings().get("provision_profile") or name).strip() or name
    except Exception:  # health: allow BLE001
        pass

    if profile in startable:
        if profile == name:
            # Our own profile follows Strata's current selection -- and a Hermes pick
            # (when it is installed) wins over the stale provider default.
            selected = _selected_model(home, want=model)
            source = str((selected or {}).get("source_config") or "")
            if source and source != startable[profile]:
                profile = _pin_own_profile(home, name, source) or profile
    else:
        provisioned = _provision_profile(home, name, want=model)
        if provisioned:
            profile = provisioned
            _publish_runtime(provisioned_profile=provisioned)
    _PROFILE_CACHE = (now, profile)
    return profile


def _wait_health(base_url: str, key: str, deadline_s: float,
                 *, model: str = "") -> str | None:
    """Poll the candidates until one has a ready model or the window closes."""
    deadline = time.monotonic() + deadline_s
    while True:
        found = _first_healthy(base_url, key, model=model, require_ready=True)
        if found:
            return found
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def _app_host() -> str | None:
    """The running desktop app's host root, or None (cheap probe, cached 3 s)."""
    return _app().find_host(APP_HOST_PORT)


def _default_model_for_start(base_url: str, key: str) -> str:
    """The model id to ask the app to load, in order of preference.

    The provider's configured model first (what Hermes will request), then the app's own
    last-loaded model (its auto-load choice, from its native-host.json or its host API),
    then its first installed model. Empty when nothing names a model -- the caller then
    logs and falls back.
    """
    configured = str(_settings().get("model") or "").strip()
    if configured:
        return configured
    # The app's own choice: read it through the launcher so a redirected Strata profile
    # uses the same state as the rest of profile discovery.
    model = _last_loaded_model()
    if model:
        return model
    root = _app_host()
    if root is not None:
        state = _app().app_state(root)
        installed = _app().installed_ids(state)
        if installed:
            return installed[0]
    return ""


def _instance_model_id(inst: object) -> str:
    """The model id an app instance (``/api/native``) serves: its API id, else its model."""
    if not isinstance(inst, dict):
        return ""
    for key in ("apiModelId", "model"):
        value = str(inst.get(key) or "").strip()
        if value:
            return value
    return ""


def _instance_model_matches(inst: object, model: str) -> bool:
    """True when *inst* serves *model*; also when the instance (or request) names none.

    Only a KNOWN different model is a mismatch (a missing field must not make the plugin
    reload a model that is already serving).
    """
    want = (model or "").strip().lower()
    if not want:
        return True
    if not isinstance(inst, dict):
        return True
    ids = {str(inst.get(k) or "").strip().lower()
           for k in ("apiModelId", "model") if str(inst.get(k) or "").strip()}
    return not ids or want in ids


def _restart_app_host() -> str:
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
    ok, _error = launcher.spawn_host(_strata_home(), log_path=_PLUGIN_DIR / _HOST_LOG_NAME)
    if not ok:
        return ""
    deadline = time.monotonic() + APP_HOST_WAIT_S
    while time.monotonic() < deadline:
        root = _app_host()
        if root is not None:
            return root
        time.sleep(0.5)
    return ""


def _start_via_app(home: Path | None, model: str) -> bool:
    """Make the desktop app load ``model``, returning False when the app cannot.

    Order of operations, all through the app's own host API (``strata_app.py``):

    1. App already running? If not, spawn it without activation (``SW_SHOWMINNOACTIVE``:
       nothing raised, focus untouched) and immediately close its window to the tray
       (``WM_CLOSE``, when ``tray: true`` in ``shell-prefs.json``), then wait for its host
       to answer. The app ends up tray-only -- no taskbar window.
    2. A headless server the app did not start would make its load refuse ("already
       running outside this UI"): if the app reports one AND no healthy engine answers,
       clear it with ``strata runtime cleanup`` (owner-verified, ends only what Strata
       recorded).
    3. POST the load job, then wait briefly for the ready instance.

    The app is then the launcher of record: its GUI, tray and Unload/Stop buttons manage
    the instance it owns (``--die-with-pid``), so nothing is ever "invisible" to it.
    """
    app = _app()
    global _APP_REFUSED_UNINSTALLED
    _APP_REFUSED_UNINSTALLED = False
    root = _app_host()
    if root is None:
        # Start the host plugin-owned (non-strict): a shell-started host answers
        # every external POST ``403 bad-token`` (its window token is unreachable),
        # so loads never start. The shell is not spawned here -- it owns its own
        # host and would crash on the profile's chat-store lock.
        ok, error = _launcher().spawn_host(home, log_path=_PLUGIN_DIR / _HOST_LOG_NAME)
        if not ok:
            logger.warning("strata-lifecycle: could not launch the Strata app host: %s", error)
            return False
        deadline = time.monotonic() + APP_HOST_WAIT_S
        while time.monotonic() < deadline:
            root = _app_host()
            if root is not None:
                break
            time.sleep(0.5)
        if root is None:
            logger.warning("strata-lifecycle: the Strata app host did not answer within %.0fs",
                           APP_HOST_WAIT_S)
            return False
        logger.info("strata-lifecycle: Strata app host is up on %s", root)

    state = app.app_state(root)
    ready = app.ready_instance(state)
    if ready is not None:
        if _instance_model_matches(ready, model):
            return True                               # the app already has the model ready
        logger.info("strata-lifecycle: the app has %s ready; loading %s instead",
                    _instance_model_id(ready), model)

    # A headless instance blocks the app's load only when it still holds the ports: if no
    # healthy engine answers anywhere, a stale record is all that is left -- clear it.
    if app.external_running(state) and _first_healthy(
            str(_settings().get("base_url") or DEFAULT_BASE_URL),
            _api_key(str(_settings().get("key_env") or DEFAULT_KEY_ENV))) is None:
        logger.info("strata-lifecycle: clearing a headless Strata record the app reports")
        ok, payload = _launcher().run_cli_json(home, ["runtime", "cleanup", "--output", "json"],
                                               timeout=120.0)
        if not ok:
            logger.warning("strata-lifecycle: runtime cleanup refused: %s", payload)
        state = app.app_state(root)

    resident = app.resident_instance(state)
    if resident is not None and _instance_model_matches(resident, model):
        return True                                   # already loading; the app owns it now

    if not model:
        logger.warning("strata-lifecycle: the app is up but no model id is known to load")
        return False
    # Never submit a load job the app will reject: a model that isn't installed (and
    # isn't already being loaded/served) can never become ready, so asking would only
    # dump a failing job into the app and burn the turn's wait budget. The app itself
    # would refuse it -- we just fail fast and let the backoff stop the retry loop.
    installed = app.installed_ids(state)
    already = any(_instance_model_matches(inst, model)
                  for inst in (app.ready_instance(state), app.resident_instance(state))
                  if inst is not None)
    # Only refuse when we can confirm the model is not installed: a positive installed
    # list that excludes it means the app will reject the job (it does: "not installed").
    # An empty/unknown list means we can't confirm either way — proceed as before so the
    # app itself decides (and a model already being served/loaded keeps the start).
    if installed and model not in installed and not already:
        logger.warning("strata-lifecycle: %s is not installed in Strata; refusing to submit a load job", model)
        _APP_REFUSED_UNINSTALLED = True
        return False
    code, payload = app.load_model(root, model, restart_host=_restart_app_host)
    if code not in (200, 202):
        logger.warning("strata-lifecycle: the app refused the load job (HTTP %s: %s)",
                       code or "no answer", payload)
        return False
    logger.info("strata-lifecycle: the Strata app accepted the load of %s", model)
    return True


def _wait_app_ready(deadline_s: float) -> dict | None:
    """The app's ready instance, or None after ``deadline_s`` (polls its host)."""
    root = _app_host()
    if root is None:
        return None
    return _app().wait_ready(root, deadline_s, poll_s=1.0)


def _start_server(home: Path | None, profile: str) -> bool:
    """Start the saved profile through Strata's own runtime. Returns False on spawn failure."""
    global _LAST_START_ERROR, _LAST_START_AT
    if not profile:
        _LAST_START_ERROR = ("no Strata model to start: no installed model found — install or "
                             "prepare one in Strata, or set "
                             "plugins.entries.strata-lifecycle.settings.profile")
        _LAST_START_AT = time.monotonic()
        _publish_runtime(server_up=False, last_start_error=_LAST_START_ERROR,
                         last_start_at=time.time())
        logger.warning("strata-lifecycle: %s", _LAST_START_ERROR)
        return False
    ok, error = _launcher().spawn_runtime_start(home, profile,
                                                log_path=_PLUGIN_DIR / _START_LOG_NAME)
    if not ok:
        _LAST_START_ERROR = error
        _LAST_START_AT = time.monotonic()
        _publish_runtime(server_up=False, last_start_error=error, last_start_at=time.time())
        logger.warning("strata-lifecycle: could not start profile %s: %s", profile, error)
        return False
    logger.info("strata-lifecycle: asked Strata to start profile %s", profile)
    _publish_runtime(last_spawn_at=time.time(), profile=profile, server_up=True,
                     last_start_error="")
    return True


_GUI_REGISTER_AT = 0.0


def _register_gui_connection(base_url: str, key: str, model: str = "") -> None:
    """Point the Strata GUI's external API connection at the background runtime.

    The GUI treats any server it did not start as external and tells the user to
    connect its API in Settings -> Models; writing that one entry means the next
    GUI launch already lists the background model. Throttled: the GUI reads the
    file at launch, so one write every 30 s is plenty and keeps turns cheap.
    """
    global _GUI_REGISTER_AT
    now = time.monotonic()
    if now - _GUI_REGISTER_AT < 30.0:
        return
    _GUI_REGISTER_AT = now
    try:
        health = _health(base_url, key, timeout=2.0) or {}
        served = str(model or health.get("model") or "").strip()
        if not served:
            return
        ctx = 0
        for field in ("max_context", "context", "context_length"):
            try:
                ctx = int(health.get(field) or 0)
            except (TypeError, ValueError):
                ctx = 0
            if ctx:
                break
        _launcher().register_gui_connection(base_url, key, served, ctx)
    except Exception:  # health: allow BLE001 -- a GUI hint must never break a turn
        logger.debug("strata-lifecycle: could not register the GUI connection",
                     exc_info=True)


def _ensure_running(base_url: str, key: str, model: str = "") -> str | None:
    """Make sure Strata answers; start the model once if nothing is listening.

    ``model`` names the id to load when a start is needed (the main-model watch passes
    the model Hermes just selected); empty keeps the configured provider model.

    Returns the base URL that actually answers (``None`` on failure). The answer can be on
    another port than the configured one: the app serves 18500+, a headless
    ``runtime start`` serves whatever port the run config names (8080 for a CLI-installed
    model). In that case the provider row is repointed so the next turn goes straight there.

    With ``prefer_app`` off (the default) the start is headless: ``strata runtime
    start`` for the discovered profile, no desktop app spawned. The runtime's own
    records make the loaded model visible to the Strata app when it is opened later
    (its ``strata_status`` scan -> ``/api/native`` ``external``). With ``prefer_app``
    on, the start goes THROUGH the desktop app first (``_start_via_app``): the app
    loads the model itself, parked in the tray so its GUI always shows the instance.
    The headless ``runtime start`` remains the fallback (app missing, host API dead,
    app refused) and the only path when ``prefer_app`` is off.
    """
    global _LAST_FAILED_START, _START_IN_FLIGHT, _LAST_START_ERROR, _LAST_START_AT
    global _BOUND_UNHEALTHY_UNTIL, _LAST_APP_FAIL_AT, _APP_REFUSED_UNINSTALLED
    provider = str(_settings().get("provider") or DEFAULT_PROVIDER)

    # The app host can remain up after it idle-unloads the engine. Its engine port may
    # still answer /health with `loaded:false`, and _first_healthy deliberately has a
    # cold-start fallback for headless servers. But in the app-owned case, that is NOT a
    # usable model: force the app-load path below instead of returning the stale engine
    # endpoint and letting the inference request fail with "model is not loaded".
    idle_app_root = None
    if _settings().get("prefer_app") is not False:
        idle_app_root = _app_host_idle(base_url, key)

    found = _first_healthy(base_url, key)
    # The selected main model can differ from the one the server already serves
    # (another Strata model picked in Hermes): a healthy endpoint is then not enough --
    # ask the app to load the selected model instead of adopting the old one. Check the
    # engine path too: with the default provider base_url on 18500 the old engine wins
    # the candidate scan before the app host is even considered.
    stale_model = ""
    if found and model:
        _found_host, found_port = _host_port(found)
        if found_port == APP_HOST_PORT:
            state = _app().app_state(_api_root(found), timeout=1.5)
            inst = _app().ready_instance(state) or _app().resident_instance(state)
            served = _instance_model_id(inst)
            if not _instance_model_matches(inst, model):
                stale_model = served
                logger.info("strata-lifecycle: the app serves %s, not the selected %s; "
                            "starting %s instead", served, model, model)
        else:
            health = _health(_api_root(found), "", timeout=1.0) or {}
            served = str(health.get("model") or "").strip()
            if (health.get("loaded") and served
                    and served.lower() != model.strip().lower()):
                stale_model = served
                logger.info("strata-lifecycle: the engine serves %s, not the selected %s; "
                            "starting %s instead", served, model, model)

    if found and idle_app_root is None and not stale_model:
        with _STATE_LOCK:
            _LAST_FAILED_START = 0.0
            _LAST_APP_FAIL_AT = 0.0
        _BOUND_UNHEALTHY_UNTIL = 0.0
        # A server that answers now supersedes any earlier failed start: without
        # this the chip's diagnostics kept showing the old error (and
        # server_up: false) forever while the model was loaded.
        _LAST_START_ERROR = ""
        _publish_runtime(server_up=True, last_start_error="")
        adopted = _adopt_endpoint(found, provider)
        _register_gui_connection(adopted, key, model)
        return adopted

    host, port = _host_port(base_url)
    launcher = _launcher()

    # App host up but its engine was idle-stopped: the port is open and /health is the
    # SPA shell, so the generic "bound but unhealthy" backoff below would wrongly block
    # the reload. Detect this specific state and load through the app instead.
    # The app host port itself is never a "bound engine": with prefer_app off it may be
    # open (the user opened the app, or it is tray-resident) while nothing is loaded,
    # and that must not block the headless start below -- the app host is not the
    # engine the runtime start would use.
    if idle_app_root is None and not stale_model and port != APP_HOST_PORT \
            and launcher.port_open(host, port):
        # A foreign server answering /health with a different ``service`` (Basalt
        # on 8080) is not a Strata mid-boot: waiting for it burns the hook and
        # then blocks every start behind the backoff. Fall through and start.
        health = _json_get(f"{_api_root(base_url)}/health", key, PROBE_TIMEOUT_S)
        if isinstance(health, dict) and health.get("service") \
                and str(health.get("service")) != "strata":
            logger.debug("strata-lifecycle: %s:%s answers as %s, not Strata; starting anyway",
                         host, port, health.get("service"))
        else:
            now = time.monotonic()
            if now < _BOUND_UNHEALTHY_UNTIL:
                logger.debug("strata-lifecycle: %s:%s was recently unhealthy; not waiting again",
                             host, port)
                return None
            found = _wait_health(base_url, key, HEALTH_DEADLINE_S, model=model)
            if found:
                with _STATE_LOCK:
                    _LAST_FAILED_START = 0.0
                    _LAST_APP_FAIL_AT = 0.0
                _BOUND_UNHEALTHY_UNTIL = 0.0
                _LAST_START_ERROR = ""
                _publish_runtime(server_up=True, last_start_error="")
                logger.info("strata-lifecycle: Strata finished starting on %s", found)
                adopted = _adopt_endpoint(found, provider)
                _register_gui_connection(adopted, key, model)
                return adopted
            _BOUND_UNHEALTHY_UNTIL = time.monotonic() + BOUND_UNHEALTHY_BACKOFF_S
            logger.warning("strata-lifecycle: %s:%s is bound but never became healthy; not "
                           "starting a duplicate", host, port)
            return None

    home = _strata_home()
    profile = _discover_profile(home, model=model)

    # The installed guard (in _start_via_app) sets this when the pick is uninstalled; the
    # check below must see only this turn's refusal, never a stale one from the last turn.
    _APP_REFUSED_UNINSTALLED = False

    # The app-first path: model through the desktop app (GUI-visible, tray). Anything the
    # app loads serves on the app's engine port (18500+), so adopt whichever candidate
    # answers -- the wait is bounded by the hook budget; a longer load finishes behind it.
    # App failures gate the APP path only (their own backoff): the headless fallback below
    # still runs this turn, so a broken app never blocks the model.
    if idle_app_root is not None or _settings().get("prefer_app") is not False:
        with _STATE_LOCK:
            start_app = (not _START_IN_FLIGHT
                         and (not _LAST_APP_FAIL_AT
                              or (time.monotonic() - _LAST_APP_FAIL_AT) >= START_BACKOFF_S))
            if start_app:
                _START_IN_FLIGHT = True
        if start_app:
            try:
                model = str(model or "").strip() or str(_settings().get("model") or "") or \
                    _default_model_for_start(base_url, key)
                if _start_via_app(home, model):
                    found = _wait_health(base_url, key, APP_LOAD_WAIT_S, model=model)
                    if found:
                        with _STATE_LOCK:
                            _LAST_FAILED_START = 0.0
                            _LAST_APP_FAIL_AT = 0.0
                        _LAST_START_ERROR = ""
                        _publish_runtime(server_up=True, last_start_error="")
                        logger.info("strata-lifecycle: Strata (app) is up on %s", found)
                        return _adopt_endpoint(found, provider)
                    # The load job may still be running (big model): report the app as
                    # launcher and let the load finish behind the hook, like headless.
                    if _app_host() is not None and _app().resident_instance(
                            _app().app_state(_app_host())) is not None:
                        _publish_runtime(server_up=True, last_start_error="",
                                         last_spawn_at=time.time())
                        logger.info("strata-lifecycle: the app is still loading %s; "
                                    "the start continues behind the hook", model)
                        return None
                # The app could not start it (missing exe, refused job): remember so the
                # next turns skip the app wait, and let headless try immediately.
                with _STATE_LOCK:
                    _LAST_APP_FAIL_AT = time.monotonic()
            except Exception:  # health: allow BLE001 -- app path must not break the turn
                logger.warning("strata-lifecycle: app-driven start failed", exc_info=True)
                with _STATE_LOCK:
                    _LAST_APP_FAIL_AT = time.monotonic()
            finally:
                with _STATE_LOCK:
                    _START_IN_FLIGHT = False

    # The installed guard refused: the picked model is not installed, so a headless start
    # would load a *different* model (the profile's) and the turn would still 404 on the
    # pick. Fail this turn instead of pretending -- the pick needs installing in Strata.
    if _APP_REFUSED_UNINSTALLED:
        _APP_REFUSED_UNINSTALLED = False
        logger.info("strata-lifecycle: %s is not installed; not loading a different model "
                    "headless", model)
        return None

    with _STATE_LOCK:
        if _START_IN_FLIGHT:
            starting = False
        # Backoff gates FAILED starts only: a server that came up and was stopped
        # afterwards (the desktop app's Stop, `runtime stop`) must start again at once.
        elif _LAST_FAILED_START and (time.monotonic() - _LAST_FAILED_START) < START_BACKOFF_S:
            logger.debug("strata-lifecycle: previous start failed recently; not retrying yet")
            return None
        else:
            _START_IN_FLIGHT = True
            starting = True

    if starting:
        try:
            if not _start_server(home, profile):
                with _STATE_LOCK:
                    _LAST_FAILED_START = time.monotonic()
                return None
        finally:
            with _STATE_LOCK:
                _START_IN_FLIGHT = False

    found = _wait_health(base_url, key, HEALTH_DEADLINE_S, model=model)
    if found:
        with _STATE_LOCK:
            _LAST_FAILED_START = 0.0
            _LAST_APP_FAIL_AT = 0.0
        _LAST_START_ERROR = ""
        _publish_runtime(server_up=True, last_start_error="")
        logger.info("strata-lifecycle: Strata is up on %s", found)
        adopted = _adopt_endpoint(found, provider)
        _register_gui_connection(adopted, key, model)
        return adopted

    with _STATE_LOCK:
        _LAST_FAILED_START = time.monotonic()
    # Strata's own reason, when the child already printed one ("cannot read run config",
    # "the port is held"). Without it the chip can only say "did not answer", which is
    # true and useless.
    tail = _launcher().read_tail(_PLUGIN_DIR / _START_LOG_NAME)
    _LAST_START_ERROR = ("started profile %s, but /health did not answer within %.0fs"
                         % (profile or "?", HEALTH_DEADLINE_S))
    if tail:
        _LAST_START_ERROR += f" ({tail})"
    _LAST_START_AT = time.monotonic()
    _publish_runtime(server_up=False, last_start_error=_LAST_START_ERROR,
                     last_start_at=time.time())
    logger.warning("strata-lifecycle: Strata did not answer on %s within %ss",
                   base_url, HEALTH_DEADLINE_S)
    return None


# ─────────────────────────── catalog sync ───────────────────────────


def _declared_ids(cfg: dict, provider: str) -> list[str]:
    """Every model id the provider block declares, in any of the three supported shapes.

    Blank and non-string ids are dropped: a ``models:`` list of dicts can carry an entry
    without a usable ``id``, and writing ``""`` back would invent a model.
    """
    prov = (cfg.get("providers") or {}).get(provider)
    models = (prov or {}).get("models") if isinstance(prov, dict) else None
    ids: list[str] = []
    if isinstance(models, dict):
        ids = [k for k in models if isinstance(k, str)]
    elif isinstance(models, list):
        for entry in models:
            if isinstance(entry, str):
                ids.append(entry)
            elif isinstance(entry, dict):
                mid = entry.get("id")
                if isinstance(mid, str):
                    ids.append(mid)
    elif isinstance(models, str) and models.strip():
        ids = models.split(",")
    return [mid.strip() for mid in ids if mid and mid.strip()]


def _sync_models(base_url: str, key: str, provider: str,
                 timeout: float = SYNC_TIMEOUT_S) -> int:
    """Mirror the served catalog into ``providers.<slug>``. Returns the count written.

    Why the declaration and not discovery: a ``providers:`` row live-probes only when it
    is current (or on an explicit refresh), so a stopped Strata leaves the picker showing
    a stale subset. Keeping ``models:`` in sync makes the picker right in every state,
    and Hermes still prefers a live read whenever it can get one.

    Strata serves ONE model at a time, so the default follows the server: when the
    configured ``model`` is not in the live catalog, it is repointed at the single served
    id. Leaving it stale means every turn sends an id the server answers 404 for --
    ``model_not_found`` -- and Hermes falls back to another provider without saying so.
    """
    live = _live_catalog(base_url, key, timeout)
    if not live:
        logger.debug("strata-lifecycle: no catalog to sync (server down, or nothing loaded)")
        return 0

    catalog = _catalog_mod()
    chat = catalog.chat_ids(live)
    if not chat:
        logger.debug("strata-lifecycle: catalog has no chat model; leaving the picker alone")
        return 0
    hidden = [i.get("id") for i in live if isinstance(i, dict) and i.get("id") not in chat]
    if hidden:
        logger.info("strata-lifecycle: hiding %d non-chat model(s): %s",
                    len(hidden), ", ".join(str(x) for x in hidden[:4]))
    served_ctx = catalog.context_of(live, chat[0])

    try:
        from hermes_cli.config import load_config, save_config

        cfg = load_config()
        prov = (cfg.get("providers") or {}).get(provider)
        if not isinstance(prov, dict):
            logger.debug("strata-lifecycle: providers.%s missing; nothing to sync", provider)
            return 0

        declared = _declared_ids(cfg, provider)
        existing = prov.get("models")
        metadata = existing if isinstance(existing, dict) else {}

        # Keep the existing order for survivors, append arrivals.
        ordered = [mid for mid in declared if mid in set(chat)]
        ordered += [mid for mid in chat if mid not in set(ordered)]

        configured = str(prov.get("model") or "").strip()
        new_default = ""
        if configured not in ordered:
            new_default = ordered[0]
            logger.warning("strata-lifecycle: providers.%s.model %r is not served; "
                           "repointing it at %r", provider, configured, new_default)

        ctx_changed = False
        if served_ctx >= 8000 and prov.get("context_length") != served_ctx:
            ctx_changed = True

        same = (set(declared) == set(ordered) and prov.get("models_discovered") is True
                and prov.get("discover_models") is False
                and not new_default and not ctx_changed)
        if same:
            _publish_runtime(catalog_count=len(ordered), last_sync_at=time.time(),
                             served_context=served_ctx)
            return 0

        # Strata serves one model at a time and its id changes with the build (…-balanced ->
        # …-compact). The route's per-model metadata (reasoning_efforts above all) belongs to
        # the engine family, not the id, so it follows the repointed default instead of being
        # dropped -- dropping it brings back the 400 "Unexpected reasoning effort".
        carried: dict = {}
        for mid in declared:
            entry_meta = metadata.get(mid)
            if isinstance(entry_meta, dict) and entry_meta:
                carried = entry_meta
                break
        prov["models"] = {
            mid: (dict(metadata[mid]) if isinstance(metadata.get(mid), dict) and metadata.get(mid)
                  else ({} if mid == configured else dict(carried)))
            for mid in ordered
        }
        prov["models_discovered"] = True
        # The declared map is curated (chat-only), so runtime enumeration must not put the
        # hidden ids straight back into the picker.
        if prov.get("discover_models") is not False:
            prov["discover_models"] = False
        if new_default:
            prov["model"] = new_default
        if ctx_changed:
            prov["context_length"] = served_ctx
        cfg.setdefault("providers", {})[provider] = prov
        save_config(cfg)
        logger.info("strata-lifecycle: synced %d model(s) into providers.%s (context %s)",
                    len(ordered), provider, served_ctx or "unstated")
        _publish_runtime(catalog_count=len(ordered), last_sync_at=time.time(),
                         served_context=served_ctx, default_model=ordered[0])
        return len(ordered)
    except Exception:  # health: allow BLE001 -- a sync failure must never break a turn
        logger.warning("strata-lifecycle: model sync failed", exc_info=True)
        return 0


def _schedule_background_sync(base_url: str, key: str, provider: str) -> None:
    """One catalog sync on a daemon thread, coalescing repeats."""
    global _SYNC_IN_FLIGHT
    with _STATE_LOCK:
        if _SYNC_IN_FLIGHT:
            return
        _SYNC_IN_FLIGHT = True

    def _run() -> None:
        global _SYNC_IN_FLIGHT
        try:
            _sync_models(base_url, key, provider, timeout=SYNC_TIMEOUT_S)
        finally:
            with _STATE_LOCK:
                _SYNC_IN_FLIGHT = False

    try:
        threading.Thread(target=_run, name="strata-lifecycle-sync", daemon=True).start()
    except Exception:  # health: allow BLE001
        with _STATE_LOCK:
            _SYNC_IN_FLIGHT = False
        logger.debug("strata-lifecycle: could not schedule sync", exc_info=True)


# ─────────────────────────── ownership + unload ───────────────────────────


def _desktop_app_pid() -> int:
    """PID of ``strata-desktop.exe``, or 0 when the app is not running.

    A direct Toolhelp snapshot rather than a ``tasklist`` subprocess: shelling out costs
    ~480 ms on this host, far too much for something consulted around a turn. The walk is
    a few milliseconds and spawns nothing.

    While the app runs it owns the runtime and its model, which is the signal that stops
    an *automatic* unload from interrupting normal Strata use.
    """
    if os.name != "nt":
        try:
            out = subprocess.run(["ps", "-A", "-o", "pid=,comm="],
                                 capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                parts = line.split(None, 1)
                if len(parts) != 2 or not parts[0].isdigit():
                    continue
                name = parts[1].strip().rsplit("/", 1)[-1].lower()
                if name in (_DESKTOP_APP_EXE, "strata-desktop"):
                    return int(parts[0])
        except Exception:  # health: allow BLE001
            logger.debug("strata-lifecycle: POSIX app probe failed", exc_info=True)
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snap == wintypes.HANDLE(-1).value or not snap:
            return 0
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            found = 0
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.lower() == _DESKTOP_APP_EXE:
                    found = int(entry.th32ProcessID)
                    break
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            return found
        finally:
            k32.CloseHandle(snap)
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: desktop app probe failed", exc_info=True)
    return 0


def _unload_resident(base_url: str, key: str) -> bool:
    """Free the served model's VRAM. Returns True when freed.

    With ``prefer_app`` and the app running, the unload goes through the app
    (``/api/native/instances/<id>/unload`` first, its general unload second): the app owns
    instances it started (``--die-with-pid``), so its records stay consistent and its GUI
    immediately reflects the freed VRAM. A raw engine-level ``/v1/unload`` would leave the
    app believing the engine is still up until its poll marks it lost.

    Headless (app absent, ``prefer_app`` off): the engine's own route.
    Strata answers 409 (``ModelBusy``) while a request is running or queued: that is a
    refusal, not a failure, and the caller must not treat it as one.
    """
    app = _app()
    if _settings().get("prefer_app") is not False:
        root = app.find_host(APP_HOST_PORT)
        if root is not None:
            state = app.app_state(root)
            inst = app.ready_instance(state) or app.resident_instance(state)
            if inst is not None and inst.get("id"):
                status, _payload = app.unload_instance(root, str(inst["id"]),
                                                       timeout=UNLOAD_TIMEOUT_S)
                if status == 200:
                    logger.info("strata-lifecycle: the app unloaded %s (instance %s)",
                                inst.get("model") or "?", inst.get("id"))
                    _publish_runtime(last_unload_at=time.time(), model="")
                    return True
                logger.debug("strata-lifecycle: the app's instance unload answered %s", status)
                if status == 409:
                    logger.info("strata-lifecycle: unload refused -- a request is running")
                    return False
            status, _payload = app.unload_any(root, timeout=UNLOAD_TIMEOUT_S)
            if status == 200:
                logger.info("strata-lifecycle: the app's general unload succeeded")
                _publish_runtime(last_unload_at=time.time(), model="")
                return True
            if status == 409:
                logger.info("strata-lifecycle: unload refused -- a request is running")
                return False
            logger.debug("strata-lifecycle: the app's general unload answered %s; "
                         "falling back to the engine route", status)
        # App absent: fall through to the engine route (a headless instance may serve).

    status, body = _post_json(f"{_api_root(base_url)}/v1/unload", key, {}, UNLOAD_TIMEOUT_S)
    if status == 200:
        state = body.get("status") if isinstance(body, dict) else ""
        logger.info("strata-lifecycle: unloaded the Strata model (status=%s)", state or "?")
        _publish_runtime(last_unload_at=time.time(), model="")
        return True
    if status == 409:
        logger.info("strata-lifecycle: unload refused -- a request is running")
    else:
        logger.debug("strata-lifecycle: unload answered %s", status)
    return False


def _schedule_unload(base_url: str, key: str) -> None:
    """Coalesced background unload, off the turn path."""
    global _UNLOAD_IN_FLIGHT
    with _STATE_LOCK:
        if _UNLOAD_IN_FLIGHT:
            return
        _UNLOAD_IN_FLIGHT = True

    def _run() -> None:
        global _UNLOAD_IN_FLIGHT
        try:
            # With the app-first design the app running is the NORMAL state: its own
            # routes keep its records consistent, so the automatic unload goes through
            # the app instead of being blocked. The old guard (app running -> never
            # unload) remains only for the headless path, where an unprompted eviction
            # would interrupt a conversation in the app.
            if _settings().get("prefer_app") is False and _desktop_app_pid():
                logger.debug("strata-lifecycle: desktop app is running; not unloading")
            else:
                live = _first_healthy(base_url, key) or base_url
                _unload_resident(live, key)
        finally:
            with _STATE_LOCK:
                _UNLOAD_IN_FLIGHT = False

    try:
        threading.Thread(target=_run, name="strata-lifecycle-unload", daemon=True).start()
    except Exception:  # health: allow BLE001
        with _STATE_LOCK:
            _UNLOAD_IN_FLIGHT = False
        logger.debug("strata-lifecycle: could not schedule unload", exc_info=True)


def _trim_turn_track_locked() -> None:
    """Bound the turn trackers. Caller holds ``_STATE_LOCK``.

    Both are keyed by turn id and would otherwise grow for the life of the process.
    Insertion order is iteration order, so dropping the first key drops the oldest.
    """
    while len(_TURN_SAW_STRATA) > _MAX_TURN_TRACK:
        _TURN_SAW_STRATA.pop(next(iter(_TURN_SAW_STRATA)), None)
    while len(_UNLOADED_TURNS) > _MAX_TURN_TRACK:
        _UNLOADED_TURNS.pop(next(iter(_UNLOADED_TURNS)), None)
    while len(_SESSIONS_USING_STRATA) > _MAX_TURN_TRACK:
        _SESSIONS_USING_STRATA.pop(next(iter(_SESSIONS_USING_STRATA)), None)


# ─────────────────────────── hooks ───────────────────────────


def _provider_matches(provider: str | None, base_url: str | None, target: str,
                      target_url: str) -> bool:
    """Does this request belong to the Strata provider?

    Match the slug, and also the endpoint: a ``model.provider: custom`` launch pointed at
    Strata should still get the server started.
    """
    if (provider or "").strip().lower() == target.lower():
        return True
    try:
        from urllib.parse import urlparse

        a = urlparse((base_url or "").strip())
        b = urlparse(target_url.strip())
        if not (a.hostname and b.hostname):
            return False
        host_a, host_b = a.hostname.lower(), b.hostname.lower()
        same_host = (host_a == host_b
                     or (host_a in _LOOPBACK_HOSTS and host_b in _LOOPBACK_HOSTS))
        return same_host and a.port == b.port
    except Exception:  # health: allow BLE001
        return False


def _mentions_endpoint(text: str, root: str) -> bool:
    """Does a transport error message name this endpoint?

    Real clients spell it ``host='127.0.0.1', port=18500`` (httpx) or as a bare URL, so
    testing only for the contiguous ``host:port`` misses the common case and the hook
    would silently never fire.
    """
    if not text or not root:
        return False
    if root in text:
        return True
    try:
        from urllib.parse import urlparse

        parsed = urlparse(root)
        host = (parsed.hostname or "").lower()
        port = str(parsed.port or "")
    except Exception:  # health: allow BLE001
        return False
    low = text.lower()
    return bool(host) and bool(port) and host in low and port in low


_TRANSPORT_MARKERS = ("ConnectionError", "ConnectionRefused", "ConnectError",
                      "APIConnectionError", "Timeout", "URLError", "OSError",
                      "NewConnectionError", "RemoteDisconnected", "ConnectTimeout")


def _declared_model_ids(provider: str) -> list[str]:
    """The ids ``providers.<slug>`` declares, for identifying a failure by its model."""
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:  # health: allow BLE001
        return []
    return _declared_ids(cfg, provider)


def _is_our_failure(provider: str, model: str, message: str, root: str,
                    slug: str) -> bool:
    """Does this failed call belong to the Strata provider?

    Three independent signals, because each one alone misses the common case:

    1. the provider slug is ours;
    2. the model id is one ``providers.strata`` declares -- required in practice, because a
       named custom provider row is handed to the transport as ``provider="custom"``;
    3. the message names our endpoint -- the only signal left for a
       ``model.provider: custom`` launch with a model id we have never seen.

    A connection *timeout* strings out of httpx as ``timed out``, naming nothing, which is
    why (2) has to exist: without it every real timeout was declined and the user got the
    bare transport verdict this hook is supposed to explain.
    """
    if (provider or "").strip().lower() == slug.lower():
        return True
    wanted = (model or "").strip()
    if wanted and wanted in _declared_model_ids(slug):
        return True
    return _mentions_endpoint(message, root)


def on_transform_api_error_classification(**kwargs):
    """Explain a failed local Strata call instead of a bare connection error.

    Core maps transport failures to ``timeout`` (``_V_TIMEOUT``, no hint overrides), so
    returning that same reason cannot change recovery behaviour -- this only adds an
    actionable message. Declines unless the failure is transport-level AND belongs to this
    provider: this hook REPLACES the built-in verdict, so a wrong guess for someone else's
    provider would silently change their retry behaviour.
    """
    try:
        if kwargs.get("status_code"):
            return None                      # never override an HTTP-level verdict

        error = kwargs.get("error")
        error_type = str(kwargs.get("error_type") or "")
        message = str(kwargs.get("error_message") or "")
        transport = isinstance(error, (ConnectionError, TimeoutError, OSError)) or any(
            marker in error_type for marker in _TRANSPORT_MARKERS)
        if not transport:
            return None

        settings = _settings()
        provider = str(settings.get("provider") or DEFAULT_PROVIDER)
        root = _api_root(str(settings.get("base_url") or DEFAULT_BASE_URL))
        if not _is_our_failure(str(kwargs.get("provider") or ""), str(kwargs.get("model") or ""),
                               message, root, provider):
            return None                      # not our endpoint: stay out of the way
        host_port = root.split("://", 1)[-1]

        if settings.get("autostart") is False:
            why = "autostart is disabled (plugins.entries.strata-lifecycle.settings.autostart)"
        elif _LAST_START_ERROR and (time.monotonic() - _LAST_START_AT) < 600:
            why = f"the last start attempt failed: {_LAST_START_ERROR}"
        else:
            why = "it is not running and did not start"

        return {
            "reason": "timeout",             # mirrors the built-in transport verdict
            "retryable": True,
            "message": (f"Strata backend at {host_port} is unreachable — {why}. "
                        f"Start Strata (or a model in the Strata app), or use the Strata "
                        f"statusbar chip to check it."),
        }
    except Exception:  # health: allow BLE001 -- classification hooks must never raise
        logger.debug("strata-lifecycle: error classification declined", exc_info=True)
        return None


def on_pre_api_request(**kwargs) -> None:
    """Start Strata (if needed) before the call; unload it once the user moves away."""
    try:
        settings = _settings()
        provider = str(settings.get("provider") or DEFAULT_PROVIDER)
        base_url = str(settings.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        turn_id = str(kwargs.get("turn_id") or "")
        session_id = str(kwargs.get("session_id") or "")
        key = _api_key(str(settings.get("key_env") or DEFAULT_KEY_ENV))

        if not _provider_matches(kwargs.get("provider"), kwargs.get("base_url"), provider,
                                 base_url):
            # A turn on another provider. Unload only when THIS turn never used Strata (so
            # a mid-turn fallback cannot yank the model the same turn is about to retry on)
            # AND this session is the one that had Strata in use. Changing the provider in
            # another session or chat must not evict the model that session still uses.
            if settings.get("unload_on_switch") is not False and turn_id and session_id:
                fire = False
                with _STATE_LOCK:
                    if (not _TURN_SAW_STRATA.get(turn_id, False)
                            and session_id in _SESSIONS_USING_STRATA
                            and turn_id not in _UNLOADED_TURNS):
                        _SESSIONS_USING_STRATA.pop(session_id, None)
                        _UNLOADED_TURNS[turn_id] = True
                        fire = True
                    _trim_turn_track_locked()
                if fire:
                    _schedule_unload(base_url, key)
            return

        with _STATE_LOCK:
            if turn_id:
                _TURN_SAW_STRATA[turn_id] = True
                _UNLOADED_TURNS.pop(turn_id, None)
            if session_id:
                _SESSIONS_USING_STRATA[session_id] = True
            _trim_turn_track_locked()
        if kwargs.get("retry_count") not in (0, None):
            # A retry already has a warm (or known-dead) server; skip the probe.
            return

        effective = base_url
        if settings.get("autostart") is not False:
            found = _ensure_running(base_url, key, model=str(kwargs.get("model") or ""))
            if not found:
                return  # the turn will fail; the classification hook explains it
            effective = found

        if settings.get("sync_models") is not False:
            # OFF the turn path: pre_api_request is abandoned at the hook timeout, and the
            # picker reads config on its own schedule, so the catalog can land a moment
            # later without delaying the user's call.
            _schedule_background_sync(effective, key, provider)
    except Exception:  # health: allow BLE001 -- hooks must fail open
        logger.warning("strata-lifecycle: pre_api_request failed", exc_info=True)


def _initial_sync_with_retry(base_url: str, key: str, provider: str) -> None:
    """Sync at load, re-probing while the server has no ready chat model yet.

    ``_discover_endpoint`` only needs ``/health``, which Strata answers the moment it
    binds -- while ``/v1/models`` lists only READY instances. A model that is still
    loading (or a swap in flight) therefore yields an empty catalog, and a one-shot sync
    would give up silently until some later turn targeted Strata. Poll briefly instead;
    stop at the first catalog with a chat model, then hand off to the coalesced sync.
    """
    catalog = _catalog_mod()
    attempts = max(1, LOAD_SYNC_RETRIES)
    for attempt in range(attempts):
        live = _live_catalog(base_url, key, SYNC_TIMEOUT_S)
        if live and catalog.chat_ids(live):
            _schedule_background_sync(base_url, key, provider)
            return
        if attempt + 1 < attempts:
            time.sleep(LOAD_SYNC_RETRY_GAP_S)


def _background_initial_sync() -> None:
    """Initial probe + sync at plugin load, off the load path.

    Deliberately does NOT start the server: a plain Hermes boot must not grab VRAM for a
    provider the user may never select. It does look one port over, because Strata's app
    picks ``18500+`` and a stale ``base_url`` is worth reporting before the first turn.
    The sync retries while the served catalog is empty (a model can still be loading when
    the gateway boots) -- see ``_initial_sync_with_retry``.
    """
    if _LOAD_SYNC_DONE.is_set():
        return
    _LOAD_SYNC_DONE.set()
    try:
        settings = _settings()
        if settings.get("sync_models") is False:
            return
        base_url = str(settings.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        key = _api_key(str(settings.get("key_env") or DEFAULT_KEY_ENV))
        found = _discover_endpoint(base_url, key)
        if found is None:
            return
        root, health = found
        if root != _api_root(base_url):
            logger.info("strata-lifecycle: Strata answers on %s, not the configured %s",
                        root, base_url)
            _publish_runtime(detected_base_url=root, server_up=True,
                             model=str(health.get("model") or ""))
        _initial_sync_with_retry(root + "/v1", key,
                                 str(settings.get("provider") or DEFAULT_PROVIDER))
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: initial sync failed", exc_info=True)


# ───────────────────── main-model selection watch ─────────────────────
# Hermes exposes no hook or route a plugin can subscribe to for a main-model assignment:
# the picker POSTs /api/model/set, which only writes config.yaml's ``model:`` block. A
# model chosen as the main model should start loading right then, not on the first turn
# that targets it, so the long-lived Hermes process (gateway / desktop backend) polls the
# config signature and runs the same start path the turn hook uses. One stat a second on
# one file, and only a CHANGE acts: a plain Hermes boot with Strata already selected must
# not grab VRAM by itself (same rule as the load-time probe).

_MAIN_WATCH_INTERVAL_S = 1.5
_MAIN_WATCH_NAME = "strata-lifecycle-main-model"


def _main_model_selection() -> tuple[str, str, str]:
    """``(provider, model, base_url)`` of Hermes' main model (config.yaml ``model:``)."""
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:  # health: allow BLE001
        return "", "", ""
    block = cfg.get("model")
    if isinstance(block, dict):
        return (str(block.get("provider") or "").strip(),
                str(block.get("default") or block.get("name") or "").strip(),
                str(block.get("base_url") or "").strip())
    if isinstance(block, str):
        return "", block.strip(), ""
    return "", "", ""


def _selection_key(provider: str, model: str, base_url: str, settings: dict):
    """``(provider, model)`` of a main-model selection that belongs to Strata, else None.

    The provider slug is the usual match; the endpoint comparison catches a ``custom``
    provider pointed at Strata's port (the same rule the turn hook uses).
    """
    model = (model or "").strip()
    if not model:
        return None
    target = str(settings.get("provider") or DEFAULT_PROVIDER)
    target_url = str(settings.get("base_url") or DEFAULT_BASE_URL)
    if not _provider_matches(provider, base_url, target, target_url):
        return None
    return ((provider or "").strip().lower(), model)


def _spawn_preload(model: str) -> None:
    """Queue *model* for loading; a newer selection replaces an older unstarted one.

    A selection can arrive while the previous load is still starting (ensure_running
    can wait up to APP_LOAD_WAIT_S). Returning early on the in-flight guard would drop
    it, so the latest selection is remembered and the worker loads it next.
    """
    global _PRELOAD_DESIRED, _PRELOAD_IN_FLIGHT
    with _STATE_LOCK:
        _PRELOAD_DESIRED = model
        if _PRELOAD_IN_FLIGHT:
            return
        _PRELOAD_IN_FLIGHT = True
    try:
        threading.Thread(target=_preload_main_model, name="strata-lifecycle-preload",
                         daemon=True).start()
    except Exception:  # health: allow BLE001
        with _STATE_LOCK:
            _PRELOAD_DESIRED = ""
            _PRELOAD_IN_FLIGHT = False
        raise


def _preload_one(model: str) -> None:
    """Start Strata (app first) and load *model*; raises nothing to the worker loop."""
    try:
        settings = _settings()
        if settings.get("autostart") is False:
            return
        provider = str(settings.get("provider") or DEFAULT_PROVIDER)
        base_url = str(settings.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        key = _api_key(str(settings.get("key_env") or DEFAULT_KEY_ENV))
        logger.info("strata-lifecycle: main model selected (%s); loading it now", model)
        found = _ensure_running(base_url, key, model=model)
        if found and settings.get("sync_models") is not False:
            _schedule_background_sync(found, key, provider)
    except Exception:  # health: allow BLE001
        logger.warning("strata-lifecycle: preload of %s failed", model, exc_info=True)


def _preload_main_model(model: str = "") -> None:
    """Load the model Hermes just selected as its main one; then any newer selection.

    The worker drains ``_PRELOAD_DESIRED`` after each load, so a second pick made while
    the first was still loading is honored (last selection wins).
    """
    global _PRELOAD_DESIRED, _PRELOAD_IN_FLIGHT
    pending = (model or "").strip()
    completed = False
    try:
        while True:
            with _STATE_LOCK:
                if _PRELOAD_DESIRED:
                    pending, _PRELOAD_DESIRED = _PRELOAD_DESIRED, ""
                if not pending:
                    _PRELOAD_IN_FLIGHT = False
                    completed = True
                    return
            _preload_one(pending)
            pending = ""
    finally:
        if not completed:
            with _STATE_LOCK:
                _PRELOAD_IN_FLIGHT = False


def _main_watch_state() -> dict:
    """Current config signature + selection: the baseline the next change is compared to."""
    try:
        settings = _settings()
        selection = _main_model_selection()
        sig = _config_sig()
        if sig != _config_sig():          # config changed mid-read: don't baseline it
            sig = ""
        key = _selection_key(*selection, settings)
    except Exception:  # health: allow BLE001
        try:
            sig = _config_sig()
        except Exception:  # health: allow BLE001
            sig = ""
        key = None
    return {"sig": sig, "key": key}


def _main_model_watch_tick(state: dict) -> str:
    """One watch step: the model id it started loading, or "" when nothing changed."""
    sig = _config_sig()
    if not sig:
        return ""
    settings = _settings()
    selection = _main_model_selection()
    if sig != _config_sig():        # settings/selection moved under us; retry next tick
        return ""
    key = _selection_key(*selection, settings)
    if not state.get("sig"):
        # Baseline only: never start a load from a state that failed to initialise.
        state["sig"], state["key"] = sig, key
        return ""
    if sig == state.get("sig"):
        return ""
    if key is None or settings.get("autostart") is False:
        state["sig"], state["key"] = sig, key
        return ""
    if key == state.get("key"):
        state["sig"] = sig
        return ""
    try:
        _spawn_preload(key[1])
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: could not start the preload thread", exc_info=True)
        return ""                    # keep old state: retry on the next tick
    # Only advance after the spawn succeeded, so a failed preload is retried.
    state["sig"], state["key"] = sig, key
    return key[1]


def _watch_main_model_selection() -> None:
    state = _main_watch_state()
    try:
        while True:
            time.sleep(_MAIN_WATCH_INTERVAL_S)
            try:
                _main_model_watch_tick(state)
            except Exception:  # health: allow BLE001
                logger.debug("strata-lifecycle: main-model watch tick failed", exc_info=True)
    except _WatcherRetired:
        return


def _ctx_process_role(ctx) -> str:
    """The Hermes process role of this plugin's host: ``gateway``, ``serve``, ``cli``...

    The legacy register context exposes ``process_role`` as a method, the SDK host context
    as a property; accept both (and a plain string, for tests).
    """
    role = getattr(ctx, "process_role", "")
    if callable(role):
        try:
            role = role()
        except Exception:  # health: allow BLE001
            role = ""
    return str(role or "").strip().lower()


def _retire_stale_watcher() -> None:
    """End a watcher left by an earlier load of this module, then wait it out.

    Hermes cannot stop a plugin's threads on reload (Python cannot kill a thread), so
    without this the first load's watcher would stay the only one running -- on its old
    module globals and its old copy of ``strata_launch`` -- and a selection change would
    go through stale code. Raising :class:`_WatcherRetired` inside that thread ends its
    loop without touching the host process.
    """
    stale = [t for t in threading.enumerate()
             if t.name == _MAIN_WATCH_NAME and t.is_alive()
             and getattr(t, "_target", None) is not _watch_main_model_selection]
    if not stale:
        return
    try:
        import ctypes

        set_async_exc = ctypes.pythonapi.PyThreadState_SetAsyncExc
        set_async_exc.argtypes = [ctypes.c_ulong, ctypes.py_object]
        set_async_exc.restype = ctypes.c_int
        for thread in stale:
            ident = thread.ident
            target = getattr(thread, "_target", None)
            # An earlier load of this module has its own class object; raise the copy
            # its own `except _WatcherRetired` matches, or the exception goes uncaught
            # and the gateway logs it as a crash on every plugin reload.
            retired = getattr(target, "__globals__", {}).get("_WatcherRetired", _WatcherRetired)
            if ident:
                set_async_exc(ctypes.c_ulong(ident), ctypes.py_object(retired))
        logger.info("strata-lifecycle: retired the previous main-model watcher")
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: could not retire the previous watcher", exc_info=True)
    for thread in stale:
        thread.join(timeout=5.0)
        if thread.is_alive():
            # An async exception cannot interrupt a blocking socket/HTTP call; the
            # stale watcher will still exit on its next bytecode. Do not let it block
            # installing the watcher for the newly loaded module.
            logger.warning("strata-lifecycle: previous main-model watcher is still "
                           "finishing a call; starting the new watcher alongside it")


def _argv_is_long_lived_server() -> bool:
    """True when this process was launched as a long-lived server.

    ``hermes gateway run`` discovers plugins on a background thread before
    ``gateway/run.py`` sets ``_HERMES_GATEWAY`` (and publishes the message
    injector), so ``process_role()`` still reports ``cli`` at register time
    and a role-only gate never starts the watcher in the gateway -- the
    pick then loads nothing until the first prompt. The argv and the marker
    (once set) do not depend on import order.
    """
    if os.environ.get("_HERMES_GATEWAY") == "1":
        return True
    try:
        argv = [str(a) for a in sys.argv[1:]]
    except Exception:  # health: allow BLE001
        return False
    for i, token in enumerate(argv):
        if token == "gateway" and i + 1 < len(argv) and argv[i + 1] == "run":
            return True
        if token in ("serve", "dashboard"):
            return True
    return False


def _start_main_model_watch(role: str) -> bool:
    """Start the config watcher, for long-lived Hermes processes only.

    ``gateway`` / ``serve`` are where a main-model pick lands and the processes
    that stay up; a one-shot CLI run must not install a watcher. The argv/env
    fallback covers a gateway whose plugins were discovered before its
    ``_HERMES_GATEWAY`` marker was set (see ``_argv_is_long_lived_server``).
    A reload in the same process retires the previous load's watcher first,
    so the new one runs the code just loaded.
    """
    if role not in ("gateway", "serve") and not _argv_is_long_lived_server():
        logger.debug("strata-lifecycle: main-model watcher skipped (role %s)", role)
        return False
    _retire_stale_watcher()
    if any(t.name == _MAIN_WATCH_NAME and t.is_alive()
           and getattr(t, "_target", None) is _watch_main_model_selection
           for t in threading.enumerate()):
        return False
    logger.info("strata-lifecycle: watching the main-model selection (%s)", role)
    threading.Thread(target=_watch_main_model_selection, name=_MAIN_WATCH_NAME,
                     daemon=True).start()
    return True


def register(ctx) -> None:
    """Register the hooks, kick the catalog probe and watch the main-model selection."""
    ctx.register_hook("pre_api_request", on_pre_api_request)
    ctx.register_hook("transform_api_error_classification",
                      on_transform_api_error_classification)
    try:
        threading.Thread(target=_background_initial_sync, name="strata-lifecycle-sync",
                         daemon=True).start()
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: could not start initial sync thread", exc_info=True)
    try:
        _start_main_model_watch(_ctx_process_role(ctx))
    except Exception:  # health: allow BLE001
        logger.debug("strata-lifecycle: could not start the main-model watcher",
                     exc_info=True)
    logger.info("strata-lifecycle registered (v%s, py%s)", MODULE_VERSION,
                sys.version.split()[0])
