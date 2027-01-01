"""Strata lifecycle — dashboard backend for the residency chip.

Mounted at ``/api/plugins/strata-lifecycle/*`` (manifest.json -> ``"api"``).

The agent half (``../../__init__.py``) owns autostart, catalog sync and the automatic
unload-on-provider-switch. This half serves the chip and performs the two destructive or
long-running actions a user asks for by hand:

Routes
------
- ``GET  /status``    backend liveness, served model, catalog, diagnostics
- ``POST /load``      load the model now (starts the saved profile first if nothing serves)
- ``POST /unload``    free VRAM now (Strata answers 409 while a request is running)
- ``POST /settings``  toggle ``autostart`` and ``idle_minutes``
- ``GET  /webui``     Strata's own web UI, fetched server-side with a ``<base>`` injected
- ``POST /open``      launch Strata's desktop app (``strata-desktop.exe``)
- ``GET  /config``    engine rows (context, slots) from the profile's run-config args
- ``POST /config``    stage context/slots, then restart and reload if resident

Headless only: this plugin never starts ``strata-desktop.exe``. Loads go through
``strata runtime start --profile P`` and ``POST /v1/load`` on the engine (18500+),
and the engine's web UI at the same root is what tracks them. 8080 is Basalt's port.
Detection on open works both ways: the agent registers the headless instance in the
desktop app's ``model-providers.json`` so the app lists it when opened, and
``_gui_live_root`` asks the app host (47831, ``/api/native``) for an app-owned
engine when the chip or the right-pane web UI opens.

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
_LAUNCHER = None
_CATALOG = None
_APP = None


# ── shared modules, by path (the dashboard may not import the plugin package) ──


def _module(filename: str):
    """Load a plugin-root module fresh.

    Do not reuse ``sys.modules[name]``: the gateway keeps the first copy a remount
    ever imported, so a dashboard-API remount after editing ``strata_launch.py`` or
    ``strata_catalog.py`` would keep running the old code. Callers cache the
    returned object for their own lifetime (``_LAUNCHER``, ``_CATALOG``, ...).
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


def _app():
    global _APP
    if _APP is None:
        _APP = _module("strata_app.py")
    return _APP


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
           "autostart": True, "sync_models": True, "profile": "",
           "provision_profile": "hermes", "strata_home": "",
           "idle_minutes": 15, "unload_on_switch": True}
    cfg = _load_config()
    entry = ((cfg.get("plugins") or {}).get("entries") or {}).get(_PLUGIN_ID) or {}
    user = entry.get("settings") if isinstance(entry, dict) else None
    if isinstance(user, dict):
        for key in out:
            if key in user and user[key] is not None:
                out[key] = user[key]
    for flag in ("autostart", "sync_models", "unload_on_switch"):
        out[flag] = _as_bool(out[flag], True)
    try:
        out["idle_minutes"] = max(0, min(120, int(out["idle_minutes"])))
    except (TypeError, ValueError):
        out["idle_minutes"] = 15
    prov = (cfg.get("providers") or {}).get(out["provider"]) or {}
    if isinstance(prov, dict):
        out["base_url"] = str(prov.get("base_url") or out["base_url"])
        out["key_env"] = str(prov.get("key_env") or out["key_env"])
    override = _read_json_file(_PLUGIN_DIR / _OVERRIDE_NAME)
    for flag in ("autostart", "unload_on_switch"):
        if flag in override:
            out[flag] = _as_bool(override[flag], out[flag])
    if "idle_minutes" in override:
        try:
            out["idle_minutes"] = max(0, min(120, int(override["idle_minutes"])))
        except (TypeError, ValueError):
            pass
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
    """Roots to try: the configured one, then Strata's usual engine ports (18500+).

    One list for every route, so the chip cannot report "up" on a port the Load button
    then fails to reach. Never 8080: Basalt owns that port.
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
    for port in tuple(_launcher().PORT_CANDIDATES):
        cand = f"{scheme}://{host}:{port}"
        if cand not in out:
            out.append(cand)
    return out


def _live_root(configured_root: str, key: str, strict: bool = False) -> str | None:
    """The answering root among the candidates, or None. Socket first, then /health.

    When several roots answer (a headless ``runtime start`` on 18500 with the weights
    loaded, a second instance on 18501 with none), prefer the one whose ``/health``
    reports ``loaded: true`` so the chip never reports idle while Hermes' own instance
    serves. Falls back to the first healthy root when nothing is loaded yet.
    """
    launcher = _launcher()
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


def _gui_live_root() -> str | None:
    """Engine root of the instance the Strata app owns, or None.

    The app's ``freePort`` walks up from 18500, so an app-owned instance can
    sit beyond the engine scan (18500-18502). ``GET /api/native`` on the app
    host (47831) names its port directly; the root is only trusted when its
    own ``/health`` reports a loaded model, so an idle-stopped record or a
    stale port never wins. This is what lets the chip and the right-pane web
    UI see a load the GUI made itself -- and vice versa, ``gui_serving`` in
    the agent half keeps Hermes pointed at it.
    """
    try:
        app = _app()
        root = app.host_root()
        if not root:
            return None
        inst = app.ready_instance(app.app_state(root, _PROBE_TIMEOUT))
        base = app.serving_base(root, inst) if inst else ""
        if not base:
            return None
        engine_root = base.rstrip("/").removesuffix("/v1")
        health = _health(engine_root, "", _HEALTH_TIMEOUT)
        if health and health.get("loaded"):
            return engine_root
    except Exception:  # health: allow BLE001 -- GUI detection is a fallback only
        pass
    return None


def _wait_live_root(configured_root: str, key: str, deadline_s: float,
                    strict: bool = False) -> str | None:
    deadline = time.time() + deadline_s
    while True:
        found = _live_root(configured_root, key, strict=strict)
        if found:
            return found
        found = _gui_live_root()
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


def _served_state(root: str, key: str) -> tuple[bool, str, int, dict]:
    """``(loaded, model, context, status)`` from ``/v1/status``; empty on failure.

    While weights are loading, ``/v1/status`` can hang past the probe budget
    while the lighter ``/health`` already answers ``loaded`` + ``model``.
    Falling back to it keeps the chip from reporting "idle" at the exact
    moment the model becomes resident.
    """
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
    # Surface live concurrency so the chip can show the slots row as "serving N".
    concurrency = state.get("concurrency")
    if isinstance(concurrency, dict):
        state = {**state, "concurrency": {
            "serving": concurrency.get("serving") if isinstance(concurrency.get("serving"), int) else 0,
            "requested": concurrency.get("requested") if isinstance(concurrency.get("requested"), int) else 0,
        }}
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

    # Find the live engine among the candidates (18500+), then the Strata
    # app's own instance via /api/native (47831) -- an app-owned load can sit
    # on a freePort beyond the scan, and the chip must see it either way.
    live_root = _live_root(root, key) or _gui_live_root()
    up = bool(live_root)
    probe_root = live_root or root
    loaded, model, ctx, raw_state = _served_state(probe_root, key) if up else (False, "", 0, {})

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

    concurrency = raw_state.get("concurrency") if isinstance(raw_state, dict) else None
    if not isinstance(concurrency, dict):
        concurrency = {"serving": 0, "requested": 0}

    result = {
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
        "can_unload": bool(up and loaded),
        "default_model": default_model,
        "configured_model": configured_model,
        "default_stale": default_stale,
        # Strata serves one window at a time; Hermes refuses anything under 64K unless the
        # provider is lmstudio with an explicit context_length (Strata documents that
        # workaround). Surface the number so the chip can say which case this is.
        "context": ctx,
        "context_below_floor": bool(ctx and ctx < 64000),
        "concurrency": concurrency,
        "autostart": bool(settings["autostart"]),
        "unload_on_switch": bool(settings["unload_on_switch"]),
        "app_pid": _desktop_app_pid(),
        "idle_minutes": int(settings["idle_minutes"]),
        "uptime_s": (raw_state.get("uptime_s") if isinstance(raw_state, dict) else None),
        "diagnostics": diagnostics,
        "checked_at": time.time(),
    }
    # Chip popup reads engine config from the same poll (mirrors Basalt's
    # status-embedded engine_config); never let a profile probe break status.
    try:
        result["engine_config"] = _engine_config_summary(settings, ctx)
    except Exception:  # health: allow BLE001
        result["engine_config"] = {}
    return result


class _UnloadBody(BaseModel):
    model: str = ""


@router.post("/unload")
def unload(body: _UnloadBody | None = None) -> Any:
    """Free VRAM now. ``{"model": id}`` targets the served model by name."""
    settings = _settings()
    root = _api_root(str(settings["base_url"]))
    key = _api_key(str(settings["key_env"]))

    # Always locate the live root that has the model resident: the engine
    # scan, then the app's own instance. Probing only the configured root
    # misses an instance the start just bound on another 18500+ port.
    live = _live_root(root, key) or _gui_live_root()
    if not live:
        return {"ok": True, "unloaded": [], "note": "backend is not running"}
    root = live

    wanted = str((body.model if body else "") or "").strip()
    loaded, model, _ctx, _state = _served_state(root, key)
    if wanted and model and wanted != model:
        # Not a failure: the row's action is stateful and can race a poll, so a model that
        # is already gone is exactly the requested end state.
        return {"ok": True, "unloaded": [], "note": f"{wanted} is not resident"}
    if not loaded:
        return {"ok": True, "unloaded": [], "note": "nothing is loaded"}

    code, payload = _post_json(f"{root}/v1/unload", key, {}, _UNLOAD_TIMEOUT)
    if code == 200:
        return {"ok": True, "unloaded": [model or "model"],
                "status": (payload or {}).get("status") if isinstance(payload, dict) else None}
    if code == 409:
        return {"ok": False, "unloaded": [],
                "error": "a request is running or queued; Strata refused to unload"}
    if code == 0:
        return {"ok": False, "unloaded": [], "error": "Strata did not answer the unload"}
    return {"ok": False, "unloaded": [], "error": f"unload answered HTTP {code}"}


class _LoadBody(BaseModel):
    model: str = ""


def _source_exists(entry: dict) -> bool:
    """Whether a profile's run config is still on disk (it can outlive its model)."""
    source = str(entry.get("source_config") or "").strip()
    try:
        return bool(source) and Path(source).is_file()
    except OSError:
        return False


def _is_app_slot(profile_id: object) -> bool:
    """Whether a profile id is one of Strata's own ``app-N`` slots.

    Those slots belong to the desktop app -- ``loadEngine`` takes the first free one
    and ``requireFreeSlot`` refuses a load while another session holds it -- so a
    headless ``runtime start`` on one squats the slot the app needs. The plugin never
    starts the GUI exe, but the profile store still lists its slots.
    """
    return str(profile_id or "").strip().lower().startswith("app")


_DASHBOARD_PROFILE_CACHE: tuple = (0.0, "", "")
_DASHBOARD_PROFILE_TTL = 30.0


def _dashboard_profile(home, settings: dict, want_model: str = "") -> str:
    """Saved profile for the Load button: configured, ours, or one made now.

    Same order as the agent half, with one difference in what "made now" means: the
    plugin's own profile is bound to Strata's *current selection* -- the installed run
    config whose model is the one Hermes serves, else one whose components are present.
    ``strata profile create`` / ``strata profile use-config`` do the binding, so switching
    models in Strata is picked up without the user ever making a profile by hand.

    ``want_model`` (the model the chip just asked for) wins over the provider's
    configured model, so the headless start binds the run config the GUI saved
    for *that* model -- its --ctx, --parallel, mmproj and sampling included --
    not whatever the provider block happens to name.

    The ``app-N`` slots are never chosen (see ``_is_app_slot``): this profile feeds
    the headless ``runtime start`` the plugin uses, and starting one of the app's own
    slots headlessly locks the app out of it.

    Cached 30 s: /status embeds engine_config (which needs this) on every chip
    poll, and the underlying probe spawns the CLI twice.
    """
    global _DASHBOARD_PROFILE_CACHE
    cache_key = (str(home), str(settings.get("profile") or ""),
                 str(settings.get("provision_profile") or ""), str(want_model or ""))
    now = time.monotonic()
    if (_DASHBOARD_PROFILE_CACHE[0] and (now - _DASHBOARD_PROFILE_CACHE[0]) < _DASHBOARD_PROFILE_TTL
            and _DASHBOARD_PROFILE_CACHE[1] == cache_key):
        return _DASHBOARD_PROFILE_CACHE[2]
    result = _dashboard_profile_uncached(home, settings, want_model)
    _DASHBOARD_PROFILE_CACHE = (now, cache_key, result)
    return result


def _dashboard_profile_uncached(home, settings: dict, want_model: str = "") -> str:
    configured = str(settings.get("profile") or "").strip()
    if configured:
        return configured
    launcher = _launcher()
    ok, payload = launcher.run_cli_json(home, ["profile", "list", "--output", "json"], timeout=20.0)
    entries = [p for p in (payload.get("profiles") or []) if isinstance(p, dict) and p.get("id")] \
        if ok and isinstance(payload, dict) else []
    entries = [p for p in entries if not _is_app_slot(p.get("id"))]
    ids = [str(p.get("id")) for p in entries]
    startable = {str(p.get("id")): str(p.get("source_config") or "")
                 for p in entries if _source_exists(p)}
    name = str(settings.get("provision_profile") or "hermes").strip() or "hermes"

    ok, payload = launcher.run_cli_json(home, ["models", "list", "--output", "json"], timeout=40.0)
    models = [m for m in ((payload.get("models") if ok and isinstance(payload, dict) else None)
                          or []) if isinstance(m, dict) and str(m.get("source_config") or "")
           and Path(str(m.get("source_config"))).is_file()]
    want = str(want_model or "").strip() or str(_provider_block().get("model") or "")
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


def _load_worker(root: str, key: str, model: str, allow_start: bool) -> None:
    """Start (if needed), load, then wait for residency. Reports phases via /status.

    Headless only: ``runtime start`` binds the engine (18500+), then ``POST /v1/load``
    loads the model. The engine's web UI at the same root tracks both.
    """
    global _WORKER_IN_FLIGHT
    try:
        settings = _settings()
        live = _live_root(root, key) or _gui_live_root()
        if live:
            # Already resident (headless or GUI-owned): don't start a duplicate.
            loaded, served, _ctx, _state = _served_state(live, key)
            if loaded and (not model or not served
                           or served.strip().lower() == model.strip().lower()):
                _set_busy(loading=False, phase="done", target=model or served, error="")
                return
        if not live:
            # A running Strata app is commanded first, so the load is visible
            # in its own UI and in the right-pane web UI; headless is the
            # fallback when the app is closed or has no token.
            if model:
                try:
                    app = _app()
                    gui_base, phase, detail = app.gui_load(model, wait_s=20.0)
                except Exception:  # health: allow BLE001 -- app path is best-effort
                    gui_base, phase, detail = "", "OFF", ""
                if phase == getattr(app, "READY", "READY") and gui_base:
                    engine_root = gui_base.rstrip("/").removesuffix("/v1")
                    loaded, served, _ctx, _state = _served_state(engine_root, key)
                    if loaded and served and served.strip().lower() == model.strip().lower():
                        _set_busy(loading=False, phase="done", target=model, error="")
                        return
                elif phase == getattr(app, "LOADING", "LOADING"):
                    try:
                        waited = app.gui_ready(model, timeout=240.0, poll_s=2.0)
                    except Exception:  # health: allow BLE001
                        waited = ""
                    if waited:
                        engine_root = waited.rstrip("/").removesuffix("/v1")
                        loaded, served, _ctx, _state = _served_state(engine_root, key)
                        if loaded and served and served.strip().lower() == model.strip().lower():
                            _set_busy(loading=False, phase="done", target=model, error="")
                            return
                elif phase == getattr(app, "FAILED", "FAILED"):
                    _set_busy(loading=False, phase="error", target=model,
                              error=detail or "Strata app failed to load the model")
                    return
            if not allow_start:
                _set_busy(loading=False, phase="error", error="backend is not running")
                return
            home = _launcher().find_home(str(settings.get("strata_home") or ""))
            profile = _dashboard_profile(home, settings, want_model=model)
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
            # Background only: report the failure instead of launching anything else.
            # The runtime's own log says why.
            tail = ""
            try:
                tail = _launcher().read_tail(_PLUGIN_DIR / "_strata_start.log") or ""
            except Exception:  # health: allow BLE001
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
                detail = (err.get("message") if isinstance(err, dict)
                          else str(err or "")) or ""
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

        # Headless only: `runtime start` binds the engine and /v1/load loads the model;
        # the engine's web UI at the same root shows both.
        threading.Thread(target=_load_worker, daemon=True,
                         args=(root, key, model, bool(settings["autostart"]))).start()
    except Exception as exc:  # health: allow BLE001
        with _BUSY_LOCK:
            _WORKER_IN_FLIGHT = False
        _set_busy(loading=False, phase="error", error=str(exc)[:200])
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)[:200]})

    try:
        starting_backend = _live_root(root, key) is None
    except Exception:  # health: allow BLE001 -- the worker owns the real state now
        starting_backend = False
    return {"ok": True, "accepted": True, "target": model,
            "starting_backend": starting_backend}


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


_TOGGLE_KEYS = ("autostart", "unload_on_switch")
_APP_PID_CACHE = (0.0, 0)
_APP_PID_TTL = 2.0


@router.post("/settings")
def settings_write(payload: dict) -> Any:
    """Persist the chip's toggles to the override file the agent reads.

    Deliberately NOT written to config.yaml: the agent half writes that file (catalog
    sync) from a different process, and Hermes' config lock is process-local. One writer
    per file removes the race; the agent merges this file over the config defaults.
    """
    keys = [k for k in _TOGGLE_KEYS if isinstance(payload, dict) and k in payload]
    idle = None
    if isinstance(payload, dict) and "idle_minutes" in payload:
        try:
            idle = max(0, min(120, int(payload["idle_minutes"])))
        except (TypeError, ValueError):
            idle = None
    if not keys and idle is None:
        if isinstance(payload, dict) and payload:
            # A stale client may still send a removed toggle: accept and drop it
            # without writing anything.
            return {"ok": True}
        return JSONResponse(status_code=400, content={"ok": False, "error": "nothing to set"})

    path = _PLUGIN_DIR / _OVERRIDE_NAME
    try:
        with _SETTINGS_WRITE_LOCK:
            current = _read_json_file(path)
            written = {}
            for key in keys:
                written[key] = _as_bool(payload[key], current.get(key, True))
                current[key] = written[key]
            if idle is not None:
                current["idle_minutes"] = idle
                written["idle_minutes"] = idle
            _write_json_atomic(path, current)
        global _SETTINGS_CACHE, _SETTINGS_AT
        _SETTINGS_CACHE, _SETTINGS_AT = None, 0.0
    except PermissionError as exc:
        return JSONResponse(status_code=403, content={"ok": False, "error": str(exc)})
    except Exception as exc:  # health: allow BLE001
        return JSONResponse(status_code=500, content={"ok": False, "error": type(exc).__name__})
    return {"ok": True, **written}


# ── engine config (context / slots from the profile's run-config args) ──────

_CONTEXT_OPTIONS = [65536, 131072, 262144, 524288]
_SLOT_OPTIONS = [1, 2, 3, 4]
_PROFILE_SOURCES_CACHE: tuple = (0.0, {})
_PROFILE_SOURCES_TTL = 30.0


def _profile_sources(settings: dict) -> dict:
    """``{profile_id: source_config_path}`` from ``strata profile list``, cached 30 s."""
    global _PROFILE_SOURCES_CACHE
    now = time.monotonic()
    if _PROFILE_SOURCES_CACHE[0] and (now - _PROFILE_SOURCES_CACHE[0]) < _PROFILE_SOURCES_TTL:
        return dict(_PROFILE_SOURCES_CACHE[1])
    launcher = _launcher()
    home = launcher.find_home(str(settings.get("strata_home") or ""))
    out: dict = {}
    if home is not None:
        ok, payload = launcher.run_cli_json(
            home, ["profile", "list", "--output", "json"], timeout=20.0)
        if ok and isinstance(payload, dict):
            for entry in payload.get("profiles") or []:
                if isinstance(entry, dict) and entry.get("id") and entry.get("source_config"):
                    out[str(entry["id"])] = str(entry["source_config"])
    _PROFILE_SOURCES_CACHE = (now, out)
    return dict(out)


def _arg_value(args: list, flag: str) -> int:
    for i, token in enumerate(args):
        if token == flag and i + 1 < len(args):
            try:
                return int(args[i + 1])
            except (TypeError, ValueError):
                return 0
        if isinstance(token, str) and token.startswith(flag + "="):
            try:
                return int(token.split("=", 1)[1])
            except ValueError:
                return 0
    return 0


def _read_run_config(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:  # health: allow BLE001
        return None


def _engine_config_summary(settings: dict, live_ctx: int = 0) -> dict:
    """Current context/slots for the plugin's profile, from its run-config args."""
    home = _launcher().find_home(str(settings.get("strata_home") or ""))
    profile = _dashboard_profile(home, settings) if home is not None else ""
    source = _profile_sources(settings).get(profile, "") if profile else ""
    current: dict = {"max_context": 0, "slots": 0}
    if source:
        cfg = _read_run_config(Path(source))
        if isinstance(cfg, dict):
            args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
            current["max_context"] = _arg_value(args, "--ctx")
            current["slots"] = _arg_value(args, "--parallel")
    # restart_required: the saved window differs from the one actually served.
    restart = bool(live_ctx and current["max_context"]
                   and int(live_ctx) != int(current["max_context"]))
    return {**current, "context_options": list(_CONTEXT_OPTIONS),
            "slot_options": list(_SLOT_OPTIONS), "profile": profile,
            "restart_required": restart}


@router.get("/config")
def get_config() -> dict:
    return {"ok": True, **_engine_config_summary(_settings())}


class _ConfigBody(BaseModel):
    max_context: int = 0
    slots: int = 0


def _set_arg(args: list, flag: str, value: int) -> list:
    """Replace flag's value in *args* (insert at the end when absent)."""
    out = list(args)
    for i, token in enumerate(out):
        if token == flag:
            if i + 1 < len(out):
                out[i + 1] = str(value)
            else:
                out.append(str(value))
            return out
        if isinstance(token, str) and token.startswith(flag + "="):
            out[i] = f"{flag}={value}"
            return out
    out.extend([flag, str(value)])
    return out


@router.post("/config")
def set_config(body: _ConfigBody) -> Any:
    """Apply context/slots: edit the run-config args, restart, reload if resident."""
    settings = _settings()
    if body.max_context and body.max_context not in _CONTEXT_OPTIONS:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "unknown context"})
    if body.slots and body.slots not in _SLOT_OPTIONS:
        return JSONResponse(status_code=400, content={"ok": False, "error": "unknown slots"})
    if not body.max_context and not body.slots:
        return JSONResponse(status_code=400, content={"ok": False, "error": "nothing to set"})

    home = _launcher().find_home(str(settings.get("strata_home") or ""))
    profile = _dashboard_profile(home, settings) if home is not None else ""
    source = _profile_sources(settings).get(profile, "") if profile else ""
    if not source:
        return JSONResponse(status_code=409, content={
            "ok": False, "error": "no saved profile with a run config to edit"})
    path = Path(source)
    cfg = _read_run_config(path)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("args"), list):
        return JSONResponse(status_code=409,
                            content={"ok": False, "error": "run config has no args to edit"})
    args = list(cfg["args"])
    if body.max_context:
        args = _set_arg(args, "--ctx", int(body.max_context))
    if body.slots:
        args = _set_arg(args, "--parallel", int(body.slots))
    cfg["args"] = args
    try:
        # Keep the previous run config inside the plugin dir, NOT beside the
        # original: Strata scans install/*.json as model run configs and a
        # .prev.json there shows up as a phantom second model.
        prev = _PLUGIN_DIR / (path.name + ".prev")
        if path.is_file():
            prev.write_text(path.read_text(encoding="utf-8-sig", errors="replace"),
                            encoding="utf-8")
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        return JSONResponse(status_code=500,
                            content={"ok": False, "error": f"could not write run config: {exc}"})

    root = _api_root(str(settings["base_url"]))
    key = _api_key(str(settings["key_env"]))
    live = _live_root(root, key)
    was_loaded = False
    served_model = ""
    if live:
        was_loaded, served_model, _ctx, _state = _served_state(live, key)
    if live and home is not None:
        _launcher().runtime_stop(home, profile)
    ok, error = _launcher().spawn_runtime_start(
        home, profile, log_path=_PLUGIN_DIR / "_strata_start.log") if home is not None else (False, "no Strata install")
    if not ok:
        return {"ok": False, "error": error, "restarted": False}
    live = _wait_live_root(root, key, 90.0, strict=True)
    if not live:
        return {"ok": False, "error": "restarted but the engine did not answer", "restarted": True}
    reloaded = False
    if was_loaded:
        code, _payload = _post_json(f"{live}/v1/load", key,
                                    {"model": served_model} if served_model else {}, 60.0)
        reloaded = code in (200, 202)
    return {"ok": True, "restarted": True, "reloaded": reloaded,
            "max_context": int(body.max_context or 0), "slots": int(body.slots or 0)}


# ── web UI: Strata's own index, fetched server-side ──────────────────────────

_REPORTER = """
<script>
window.__strataReport = function () {
  try {
    var b = document.body;
    window.parent.postMessage({__strata: 1, readyState: document.readyState,
      bodyChildren: b ? b.children.length : -1,
      scripts: document.querySelectorAll('script').length,
      styles: document.querySelectorAll('style,link[rel=stylesheet]').length,
      buttons: document.querySelectorAll('button').length,
      inputs: document.querySelectorAll('input,select,textarea').length,
      localStorage: !!window.localStorage}, '*');
  } catch (e) {}
};
window.addEventListener('error', function (ev) {
  window.parent.postMessage({__strata: 1, error: String(ev.message || ev.type)}, '*');
});
window.__strataReport();
window.addEventListener('load', window.__strataReport);
// Open on Monitor (model / VRAM status), not Chat: the pane's job is to
// show loads. Deferred to load: showTab touches chat UI state that is not
// ready during parsing (a synchronous call here leaves Chat selected).
window.addEventListener('load', function () {
  try { if (typeof showTab === 'function') showTab('monitor'); } catch (e) {}
});
</script>
"""

# Injected into the served index so the page frames correctly inside the
# 360px right-sidebar pane (and the full-page route): the page sizes itself
# from --viewport / 100dvh, which inside an Electron srcDoc iframe can
# resolve against the outer window instead of the iframe, and its header
# (24px brand, 62px tabs) overflows the pane. Height is pinned to the
# iframe's own box and the header becomes a compact single row when narrow.
_PANE_STYLE = """
<style data-hermes-pane>
html, body { height: 100% !important; max-height: 100%; overflow: hidden !important; }
@media (max-width: 480px) {
  .st-header { gap: 8px; padding: 6px 10px; flex-wrap: nowrap; }
  .st-header__brand { font-size: 16px; }
  .st-header__brand svg { width: 20px; height: 20px; }
  .st-tabs { margin-inline-start: 0; gap: 2px; }
  .st-tab { min-height: 34px; padding: 0 6px; font-size: 12px; }
}
</style>
"""


def _get_html(url: str, timeout: float = 5.0) -> str | None:
    req = urllib.request.Request(url, headers={"Accept": "text/html"})
    try:
        with _URL_OPENER.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return resp.read().decode("utf-8", errors="replace")
    except Exception:  # health: allow BLE001
        return None


# ── web UI ───────────────────────────────────────────────────────────────────

_WEBUI_START_LOCK = threading.Lock()


def _start_engine_only(root: str, key: str) -> str | None:
    """Bind the engine (``runtime start``) without loading a model.

    The web UI is served by the engine root itself, so opening the pane or
    the full-page route needs a running engine, not a resident model. Same
    headless path as ``_load_worker``'s start phase: discover the plugin's
    own profile, spawn, wait for a live root. Returns the live root, or
    ``None`` when nothing answers. Serialised so two frames opening at once
    cannot spawn two engines.
    """
    with _WEBUI_START_LOCK:
        live = _live_root(root, key) or _gui_live_root()
        if live:
            return live
        try:
            settings = _settings()
            home = _launcher().find_home(str(settings.get("strata_home") or ""))
            profile = _dashboard_profile(home, settings)
            if not profile:
                return None
            ok, _error = _launcher().spawn_runtime_start(
                home, profile, log_path=_PLUGIN_DIR / "_strata_start.log")
            if not ok:
                return None
        except Exception:  # health: allow BLE001
            return None
        return _wait_live_root(root, key, 90.0, strict=True)


@router.get("/webui")
def webui() -> Any:
    settings = _settings()
    root = _api_root(str(settings["base_url"]))
    key = _api_key(str(settings["key_env"]))
    live = _live_root(root, key) or _gui_live_root()
    if not live:
        # Pressing "Show Strata web UI" starts the engine itself so the pane
        # has something to render; a model is never loaded here.
        live = _start_engine_only(root, key)
    if not live:
        return JSONResponse(status_code=409,
                            content={"ok": False, "error": "backend is not running"})
    html = _get_html(live + "/")
    if html is None or "<html" not in html.lower():
        return JSONResponse(status_code=502,
                            content={"ok": False, "error": "engine returned no web UI"})
    base = f'<base href="{live}/">'
    if "<head>" in html.lower():
        idx = html.lower().index("<head>") + len("<head>")
        html = html[:idx] + base + html[idx:]
    elif "<head" in html.lower():
        idx = html.lower().index("<head")
        end = html.index(">", idx) + 1
        html = html[:end] + base + html[end:]
    else:
        html = base + html
    if "</head>" in html.lower():
        idx = html.lower().index("</head>")
        html = html[:idx] + _PANE_STYLE + html[idx:]
    if "</body>" in html.lower():
        idx = html.lower().rindex("</body>")
        html = html[:idx] + _REPORTER + html[idx:]
    else:
        html = html + _REPORTER
    return {"ok": True, "html": html, "root": live}


@router.post("/open")
def open_app() -> Any:
    """Launch the Strata desktop app (the pane bar's Open button)."""
    pid = _desktop_app_pid(fresh=True)
    if pid:
        return {"ok": True, "already_running": True, "pid": pid}
    settings = _settings()
    launcher = _launcher()
    home = launcher.find_home(str(settings.get("strata_home") or ""))
    exe = launcher.desktop_app_exe(home)
    if exe is None:
        return {"ok": False, "error": "Strata desktop app not found"}
    ok, err = launcher.spawn_desktop_app(exe)
    if not ok:
        return {"ok": False, "error": err}
    return {"ok": True}


# ── idle unload watcher ──────────────────────────────────────────────────────

_IDLE_SEEN_AT = 0.0
_idle_started = False
_idle_start_lock = threading.Lock()


def _start_idle_watcher() -> None:
    global _idle_started
    with _idle_start_lock:
        if _idle_started:
            return
        _idle_started = True

    def _loop():
        global _IDLE_SEEN_AT
        while True:
            try:
                settings = _settings()
                idle = int(settings.get("idle_minutes") or 0)
                if idle > 0:
                    root = _api_root(str(settings["base_url"]))
                    key = _api_key(str(settings["key_env"]))
                    live = _live_root(root, key) or _gui_live_root()
                    if live:
                        loaded, _model, _ctx, state = _served_state(live, key)
                        activity = state.get("activity") if isinstance(state, dict) else None
                        in_flight = 0
                        last_req = 0.0
                        if isinstance(activity, dict):
                            in_flight = activity.get("in_flight") or 0
                            last_req = float(activity.get("last_request_at") or 0)
                        if in_flight:
                            _IDLE_SEEN_AT = time.time()
                        elif loaded:
                            if last_req:
                                quiet_for = time.time() - last_req
                            elif _IDLE_SEEN_AT:
                                quiet_for = time.time() - _IDLE_SEEN_AT
                            else:
                                _IDLE_SEEN_AT = time.time()
                                quiet_for = 0.0
                            if quiet_for > idle * 60:
                                _post_json(f"{live}/v1/unload", key, {}, _UNLOAD_TIMEOUT)
                                _IDLE_SEEN_AT = time.time()
                time.sleep(15.0)
            except Exception:  # health: allow BLE001
                time.sleep(15.0)

    try:
        threading.Thread(target=_loop, name="strata-idle-watch", daemon=True).start()
    except Exception:  # health: allow BLE001
        with _idle_start_lock:
            _idle_started = False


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
    """Load a picker-selected Strata model through the same path as the chip's Load.

    Honors ``autostart`` (Load on pick) first, like Basalt's ``_warm_now2``:
    with the toggle off, a pick must not grab VRAM — the first prompt still
    wakes the model via the gateway hook's ``pre_api_request``. Without this
    gate the watch would load the model whenever the engine was already up,
    since ``allow_start`` in the load worker only gates starting the engine,
    not loading the weights.
    """
    try:
        settings = _settings()
        if settings.get("autostart") is False:
            return
        with _BUSY_LOCK:
            if _WORKER_IN_FLIGHT:
                return
        root = _api_root(str(settings["base_url"]).rstrip("/"))
        key = _api_key(str(settings["key_env"]))
        live = _live_root(root, key) or _gui_live_root()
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


_start_idle_watcher()
_start_picker_watcher()