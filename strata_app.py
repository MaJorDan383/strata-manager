"""Strata desktop-app API, shared by both halves of the plugin.

The app's own host serves ``http://127.0.0.1:47831`` (``shell-prefs.mjs``
``DEFAULT_PORT``; the shell takes the next free port only when 47831 is busy). Its
browser-facing guard challenges requests that carry browser headers (Origin /
Sec-Fetch-Site); this plugin's urllib calls carry neither, so they pass as scripts
(``request-guard.mjs``, rule 4). That makes the app's own routes the safe way to start a
model *through the app*, so its GUI always knows what is loaded and its Unload/Stop
buttons stay authoritative.

Routes used here (verified in the installed 0.2.41 host):

- ``GET  /api/native``                       full state: ``external``, ``instances``,
                                             ``installed.models``
- ``POST /api/native/operations``            ``{"kind": "load", "args": {...}}`` -> 202
- ``POST /api/native/instances/<id>/unload`` free the model the app owns -> 200
- ``POST /api/models/unload``                free whatever the app considers loaded -> 200
- ``POST /api/native/auto-load``             ``{"enabled": true}`` reload the last model

The instance shape on ``/api/native``: ``{id, status: loading|ready|error|unloading,
model, port, profile, label, ...}``. ``status`` "ready" means the engine answered.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

#: The app's host port (shell-prefs.mjs DEFAULT_PORT). The shell only drifts off it when
#: 47831 itself is busy, which a single-user machine does not normally see.
DEFAULT_HOST_PORT = 47831
_PROBE_TIMEOUT = 1.0
_REFRESH_TIMEOUT = 20.0
_OPERATION_TIMEOUT = 30.0
_UNLOAD_TIMEOUT = 200.0


def _get(url: str, timeout: float) -> tuple[int, object]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:  # health: allow BLE001
            pass
        return exc.code, None
    except Exception:  # health: allow BLE001 -- refused/timeout are both "not up"
        return 0, None
    try:
        return 200, json.loads(body.decode("utf-8", errors="replace"))
    except Exception:  # health: allow BLE001
        return 200, None


_TOKEN_CACHE: dict[str, str] = {}
_TOKEN_RE = re.compile(r'<meta\s+name="strata-token"\s+content="([^"]+)"')


def window_token(root: str, *, refresh: bool = False) -> str:
    """The host's window token from the served page, or ``""`` when unusable.

    A host started without ``STRATA_WINDOW_TOKEN`` injects its token into the
    page (``<meta name="strata-token">``); a shell-started (strict) host
    injects nothing and only its window holds the token, so external callers
    get ``""`` and POSTs answer ``403 bad-token``. Cached per root.
    """
    if not refresh and root in _TOKEN_CACHE:
        return _TOKEN_CACHE[root]
    token = ""
    try:
        with urllib.request.urlopen(root.rstrip("/") + "/", timeout=3.0) as resp:
            page = resp.read(65536).decode("utf-8", errors="replace")
        match = _TOKEN_RE.search(page)
        if match:
            token = match.group(1).strip()
    except Exception:  # health: allow BLE001
        token = ""
    _TOKEN_CACHE[root] = token
    return token


def _post(url: str, payload: dict | None, timeout: float) -> tuple[int, object]:
    def _send(headers: dict) -> tuple[int, object]:
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json",
                     **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:  # health: allow BLE001
                body = b""
            code = exc.code
            try:
                exc.close()
            except Exception:  # health: allow BLE001
                pass
            try:
                return code, json.loads(body.decode("utf-8", errors="replace"))
            except Exception:  # health: allow BLE001
                return code, None
        except Exception:  # health: allow BLE001
            return 0, None
        try:
            return 200, json.loads(body.decode("utf-8", errors="replace"))
        except Exception:  # health: allow BLE001
            return 200, None

    root = url.split("/api/", 1)[0]
    headers: dict = {}
    token = window_token(root)
    if token:
        headers["x-strata-token"] = token
    code, body = _send(headers)
    err = body.get("error") if isinstance(body, dict) else None
    if code == 403 and isinstance(err, dict) and err.get("code") == "bad-token":
        token = window_token(root, refresh=True)
        if token:
            headers["x-strata-token"] = token
            code, body = _send(headers)
    return code, body


def find_host(port: int = DEFAULT_HOST_PORT) -> str | None:
    """The app host's root URL, or None when it does not answer."""
    root = f"http://127.0.0.1:{port}"
    status, state = _get(f"{root}/api/native", _PROBE_TIMEOUT)
    return root if status == 200 and isinstance(state, dict) else None


def app_state(root: str, timeout: float = _REFRESH_TIMEOUT) -> dict:
    """``GET /api/native`` -- external servers, the app's instances, its jobs."""
    status, state = _get(f"{root.rstrip('/')}/api/native", timeout)
    return state if status == 200 and isinstance(state, dict) else {}


def instances_of(state: dict) -> list[dict]:
    out = state.get("instances") if isinstance(state, dict) else None
    return [i for i in out if isinstance(i, dict)] if isinstance(out, list) else []


def resident_instance(state: dict) -> dict | None:
    """An actively resident/loading instance; ``phase: unloaded`` is not resident.

    Strata leaves the app-side instance record at ``status: ready`` after its idle
    timer frees the engine. Its ``phase`` becomes ``unloaded`` in that case, while the
    app's OpenAI gateway remains up. Don't treat that record as a loaded model: the
    plugin must issue a new app load job on the next request.
    """
    loading = None
    for inst in instances_of(state):
        status = str(inst.get("status") or "")
        phase = str(inst.get("phase") or "").lower()
        if status == "ready" and phase != "unloaded":
            return inst
        if status == "loading" and loading is None:
            loading = inst
    return loading


def ready_instance(state: dict) -> dict | None:
    """A truly resident ready instance; ready + phase=unloaded is idle-stopped."""
    for inst in instances_of(state):
        if str(inst.get("status") or "") == "ready" and \
                str(inst.get("phase") or "").lower() != "unloaded":
            return inst
    return None


def external_running(state: dict) -> list[dict]:
    """Servers the app sees on its ports that it did not start (its ``external`` list)."""
    out = state.get("external") if isinstance(state, dict) else None
    return [e for e in out if isinstance(e, dict)] if isinstance(out, list) else []


def installed_ids(state: dict) -> list[str]:
    installed = state.get("installed") if isinstance(state, dict) else None
    models = installed.get("models") if isinstance(installed, dict) else None
    if not isinstance(models, list):
        return []
    return [str(m.get("model")) for m in models
            if isinstance(m, dict) and isinstance(m.get("model"), str)]


def load_model(root: str, model: str, *, resource_profile: str | None = None,
               vision: str = "yes", timeout: float = _OPERATION_TIMEOUT,
               restart_host=None) -> tuple[int, object]:
    """``POST /api/native/operations`` kind ``load``: the app loads the model itself.

    The app may keep a record with ``status: ready, phase: unloaded`` after its idle
    timer frees the engine. In the installed app's load operation, a matching ready record
    with the same model/placement can take the "already ready" early return and never
    spawn a new engine. Remove ONLY that stale unloaded record through the app's own
    instance-unload route first; then the app's normal load job allocates a fresh instance
    and the GUI tracks it normally.

    ``restart_host`` (callable returning a root URL or ``""``) handles a shell-started
    host answering ``403 bad-token``: the shell's window token is unreachable from
    outside, so the caller restarts the host non-strict (plugin-owned) and the load
    is retried once against the new root.
    """
    state = app_state(root, timeout)
    stale = next((i for i in instances_of(state)
                  if str(i.get("model") or "") == model
                  and str(i.get("status") or "") == "ready"
                  and str(i.get("phase") or "").lower() == "unloaded"), None)
    if stale and stale.get("id"):
        code, payload = unload_instance(root, str(stale["id"]), timeout)
        if code not in (200, 404):
            return code, payload
    args: dict = {"model": model, "vision": vision}
    if resource_profile:
        args["resourceProfile"] = resource_profile
    code, payload = _post(f"{root.rstrip('/')}/api/native/operations",
                          {"kind": "load", "args": args}, timeout)
    err = payload.get("error") if isinstance(payload, dict) else None
    if code == 403 and isinstance(err, dict) and err.get("code") == "bad-token" \
            and restart_host is not None:
        new_root = restart_host()
        if new_root:
            _TOKEN_CACHE.pop(new_root.rstrip("/"), None)
            return _post(f"{new_root.rstrip('/')}/api/native/operations",
                         {"kind": "load", "args": args}, timeout)
    return code, payload


def unload_instance(root: str, instance_id: str,
                    timeout: float = _UNLOAD_TIMEOUT) -> tuple[int, object]:
    """``POST /api/native/instances/<id>/unload`` -- free the app's own instance."""
    return _post(f"{root.rstrip('/')}/api/native/instances/{instance_id}/unload",
                 {}, timeout)


def unload_any(root: str, timeout: float = _UNLOAD_TIMEOUT) -> tuple[int, object]:
    """``POST /api/models/unload`` -- the app's general unload (its Models page button)."""
    return _post(f"{root.rstrip('/')}/api/models/unload", {}, timeout)


def set_auto_load(root: str, enabled: bool = True,
                  timeout: float = _OPERATION_TIMEOUT) -> tuple[int, object]:
    """``POST /api/native/auto-load`` -- the app reloads its last model at every start."""
    return _post(f"{root.rstrip('/')}/api/native/auto-load",
                 {"enabled": bool(enabled)}, timeout)


def wait_ready(root: str, deadline_s: float, poll_s: float = 2.0, *,
               model: str = "", ignore_jobs: set[str] | None = None) -> dict | None:
    """Poll ``/api/native`` until an instance is ready (or the deadline passes).

    Returns the ready instance, or None. With ``model`` set, only an instance actually
    serving that model counts (so an old resident model is not mistaken for the load in
    progress). A job that fails or is cancelled after ``ignore_jobs`` stops the wait
    immediately instead of spinning for the full deadline.
    """
    deadline = time.monotonic() + max(1.0, deadline_s)
    want = (model or "").strip().lower()
    ignore = ignore_jobs or set()
    while True:
        state = app_state(root, _PROBE_TIMEOUT)
        inst = ready_instance(state)
        if inst is not None:
            if not want:
                return inst
            ids = {str(inst.get(k) or "").strip().lower()
                   for k in ("apiModelId", "model") if str(inst.get(k) or "").strip()}
            if not ids or want in ids:
                return inst
        if isinstance(state, dict):
            for job in state.get("jobs") or []:
                if not isinstance(job, dict):
                    continue
                status = str(job.get("status") or job.get("state") or "").lower()
                if status not in ("error", "failed", "cancelled", "canceled"):
                    continue
                key = json.dumps(job, sort_keys=True, default=str)
                if key not in ignore:
                    return None        # a fresh failure: let the caller read the reason
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_s)
