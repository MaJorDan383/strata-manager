"""The Strata desktop app's host API: how a load becomes GUI-owned.

Strata 0.2.47's packaged GUI only ever shows the instances *it* started. Its
``/api/native`` ``external`` list is hard-coded to ``null`` -- ``host/server/native-control.mjs``
``controlTool()`` returns ``running: null``, and ``refresh()`` maps that to
``external: status.running ?? null`` -- so a server started outside the app is invisible
to it however it was started, and the GUI's own Load then collides with whatever holds
its ``app-N`` profile slot. Driving a load through the app's host API is therefore the
only kind of load the GUI can show, manage and unload.

Two documented pieces of the app make that possible, and both are the app's own:

* ``POST /api/native/operations`` ``{"kind": "load", "args": {"model": id}}`` -- the
  same route the Models page's Load button uses (``index.mjs`` -> ``native.operation``
  -> ``loadEngine``). The app starts the engine under its own Control profile, tracks
  the instance, and serves it on the port it chose. The instance it writes carries the
  serving key from ``store.serving.apiKey``, which is the key Hermes already sends, so
  a GUI-owned load needs no key exchange here.
* ``x-strata-token`` -- the shell starts the host with ``STRATA_WINDOW_TOKEN``, which
  puts the request guard in *strict* mode: every state change from a non-browser peer
  must carry the launch's secret (``request-guard.mjs``, rule 4). ``STRATA_API_TOKEN_FILE``
  (#12310) is the owner opt-in that writes that secret to an owner-only file for local
  automation. The host writes it at start and removes it at exit, so the file's presence
  is also the signal that the app is running *and* opted in.

Nothing here parses Strata's files, spawns anything, or writes to the app's state. When
the token is missing -- app closed, or closed without the opt-in -- ``gui_load`` reports
``OFF`` and the caller falls back to the headless ``strata runtime start`` path.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

#: The app's host port (``shell-prefs.mjs`` DEFAULT_PORT; the shell drifts off it only
#: when 47831 itself is busy, which a single-user machine does not normally see).
DEFAULT_HOST_PORT = 47831

_PROBE_TIMEOUT = 1.0
_STATE_TIMEOUT = 8.0
_OPERATION_TIMEOUT = 30.0
_UNLOAD_TIMEOUT = 200.0

#: The token file's name when ``STRATA_API_TOKEN_FILE`` is not set: the location this
#: plugin asked the owner to opt in at (``setx STRATA_API_TOKEN_FILE``).
_TOKEN_FILE_NAME = "api-token.txt"

# What a GUI-owned load attempt ended as.
OFF = "off"        # no app host, or no token: the caller must use its own path
READY = "ready"    # an instance of the app is serving the model
LOADING = "loading"  # the app accepted the job; it is still starting
FAILED = "failed"    # the app refused, or the job errored


# ── the owner opt-in ──────────────────────────────────────────────────────────


def token_file() -> Path | None:
    """The file the host writes its ``/api`` token to when the owner opted in.

    ``STRATA_API_TOKEN_FILE`` wins (it is the documented knob, #12310); otherwise the
    default location this plugin's opt-in points at. ``None`` when neither can be
    resolved, which simply means no GUI-owned loads.
    """
    env = (os.environ.get("STRATA_API_TOKEN_FILE") or "").strip()
    if env:
        return Path(env)
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        return Path(local) / "Strata" / _TOKEN_FILE_NAME
    return None


def read_api_token() -> str:
    """The host's current ``/api`` token, or ``""`` when the app is not opted in.

    The host removes the file when it exits, so an empty read means "no GUI-owned
    loads right now" rather than an error.
    """
    path = token_file()
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# ── the app's own HTTP surface ────────────────────────────────────────────────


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
    except Exception:  # health: allow BLE001 -- refused/timeout both mean "not up"
        return 0, None
    try:
        return 200, json.loads(body.decode("utf-8", errors="replace"))
    except Exception:  # health: allow BLE001
        return 200, None


def _post(url: str, payload: dict, token: str, timeout: float) -> tuple[int, object]:
    data = json.dumps(payload or {}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["x-strata-token"] = token
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:  # health: allow BLE001
            body = b""
        try:
            return exc.code, json.loads(body.decode("utf-8", errors="replace"))
        except Exception:  # health: allow BLE001
            return exc.code, None
    except Exception:  # health: allow BLE001
        return 0, None
    try:
        return 200, json.loads(body.decode("utf-8", errors="replace"))
    except Exception:  # health: allow BLE001
        return 200, None


def host_root(port: int = DEFAULT_HOST_PORT, timeout: float = _PROBE_TIMEOUT) -> str:
    """The app host's root URL when it answers ``/api/native``, else ``""``.

    A GET, so the strict-mode token does not apply; only the state changes below do.
    """
    root = f"http://127.0.0.1:{port}"
    status, state = _get(f"{root}/api/native", timeout)
    return root if status == 200 and isinstance(state, dict) else ""


def app_state(root: str, timeout: float = _STATE_TIMEOUT) -> dict:
    """``GET /api/native``: the app's instances, installed models and jobs."""
    status, state = _get(f"{root.rstrip('/')}/api/native", timeout)
    return state if status == 200 and isinstance(state, dict) else {}


def instances_of(state: dict) -> list[dict]:
    out = state.get("instances") if isinstance(state, dict) else None
    return [i for i in out if isinstance(i, dict)] if isinstance(out, list) else []


def ready_instance(state: dict) -> dict | None:
    """A truly resident ready instance; ``ready`` + ``phase: unloaded`` is idle-stopped.

    Strata leaves the instance record at ``status: ready`` after its idle timer frees
    the engine, with ``phase`` moved to ``unloaded``. That record is not a loaded model.
    """
    for inst in instances_of(state):
        if str(inst.get("status") or "") == "ready" and \
                str(inst.get("phase") or "").lower() != "unloaded":
            return inst
    return None


def resident_instance(state: dict) -> dict | None:
    """An actively resident or loading instance (``None`` when the app has nothing)."""
    loading = None
    for inst in instances_of(state):
        status = str(inst.get("status") or "")
        phase = str(inst.get("phase") or "").lower()
        if status == "ready" and phase != "unloaded":
            return inst
        if status == "loading" and loading is None:
            loading = inst
    return loading


def installed_ids(state: dict) -> list[str]:
    installed = state.get("installed") if isinstance(state, dict) else None
    models = installed.get("models") if isinstance(installed, dict) else None
    if not isinstance(models, list):
        return []
    return [str(m.get("model")) for m in models
            if isinstance(m, dict) and isinstance(m.get("model"), str)]


def _matches(inst: dict, model: str) -> bool:
    want = str(model or "").strip().lower()
    if not want:
        return True
    ids = {str(inst.get(k) or "").strip().lower()
           for k in ("apiModelId", "model") if str(inst.get(k) or "").strip()}
    return bool(ids) and want in ids


def serving_base(root: str, inst: dict | None) -> str:
    """The ``.../v1`` base URL an instance serves on, or ``""`` when it names no port.

    The app picks the engine's port (``freePort()``, 18500+), so the instance record --
    not the host's own port -- is where Hermes has to point.
    """
    if not isinstance(inst, dict):
        return ""
    port = inst.get("port")
    try:
        port = int(port)
    except (TypeError, ValueError):
        return ""
    if port <= 0:
        return ""
    host = urllib.parse.urlparse(root).hostname or "127.0.0.1"
    return f"http://{host}:{port}/v1"


def _error_text(code: int, payload: object) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or "")[:200]
        if err:
            return str(err)[:200]
    return f"HTTP {code or 'no answer'}"


def load_model(root: str, token: str, model: str,
               timeout: float = _OPERATION_TIMEOUT) -> tuple[int, object]:
    """``POST /api/native/operations`` kind ``load`` -- the Models page's own Load."""
    return _post(f"{root.rstrip('/')}/api/native/operations",
                 {"kind": "load", "args": {"model": str(model)}}, token, timeout)


def unload_instance(root: str, token: str, instance_id: str,
                    timeout: float = _UNLOAD_TIMEOUT) -> tuple[int, object]:
    """``POST /api/native/instances/<id>/unload`` -- free the instance the app owns."""
    return _post(f"{root.rstrip('/')}/api/native/instances/{instance_id}/unload",
                 {}, token, timeout)


# ── the two operations both halves of the plugin need ─────────────────────────


def gui_load(model: str, *, wait_s: float = 26.0,
             poll_s: float = 2.0) -> tuple[str, str, str]:
    """Load ``model`` *through the running Strata app*; never raises.

    Returns ``(base_url, phase, detail)``. ``READY`` carries the base URL the instance
    serves on; ``LOADING`` means the app took the job and it is still starting (the
    caller may keep waiting, or let it finish behind the hook); ``FAILED`` means the
    app refused or the job errored, with ``detail`` saying why; ``OFF`` means this path
    does not apply -- no app host, or no token -- and the caller must fall back.

    The app deduplicates an in-flight load of the same args and answers "already ready"
    for a matching resident instance, so calling this again while a load runs is safe.
    """
    model = str(model or "").strip()
    token = read_api_token()
    if not token:
        # No token file means the host never wrote one: the app is closed, or it is
        # running WITHOUT the owner opt-in. Both are "this path does not apply", and
        # neither may be answered with a probe -- the offline regression suite runs
        # against a live install, and a probe here could reach a real GUI and submit a
        # real load job. The caller distinguishes the two cases from its own process
        # list (``_desktop_app_pid``) to decide whether to warn.
        return "", OFF, ""
    root = host_root()
    if not root:
        return "", OFF, ""
    try:
        return _load_and_wait(root, token, model, wait_s=wait_s, poll_s=poll_s)
    except Exception as exc:  # health: allow BLE001 -- a GUI hint must never break a turn
        return "", FAILED, f"{type(exc).__name__}: {exc}"[:200]


def _load_and_wait(root: str, token: str, model: str, *,
                   wait_s: float, poll_s: float) -> tuple[str, str, str]:
    if not model:
        return "", OFF, ""
    state = app_state(root, _STATE_TIMEOUT)
    inst = ready_instance(state)
    if inst is not None and _matches(inst, model):
        base = serving_base(root, inst)
        return (base, READY, "") if base else ("", LOADING, "")

    # Never submit a job the app will reject: a model that is not installed (and is not
    # already being loaded or served) can never become ready. An empty list means we
    # cannot confirm either way, so the app itself decides.
    installed = installed_ids(state)
    resident = resident_instance(state)
    if installed and model not in installed and resident is None:
        return "", FAILED, f"{model} is not installed in Strata"

    before = {_job_id(j) for j in (state.get("jobs") or []) if isinstance(j, dict)}
    code, payload = load_model(root, token, model)
    if code not in (200, 202):
        return "", FAILED, _error_text(code, payload)

    deadline = time.monotonic() + max(1.0, wait_s)
    while time.monotonic() < deadline:
        time.sleep(max(0.2, poll_s))
        state = app_state(root, _PROBE_TIMEOUT)
        inst = ready_instance(state)
        if inst is not None and _matches(inst, model):
            base = serving_base(root, inst)
            if base:
                return base, READY, ""
        for job in (state.get("jobs") or []):
            if not isinstance(job, dict) or _job_id(job) in before:
                continue
            if str(job.get("state") or "") == "error":
                return "", FAILED, str(job.get("error") or job.get("summary")
                                       or "the load job failed")[:200]
    return "", LOADING, ""


def _job_id(job: dict) -> str:
    return str(job.get("id") or "")


def gui_ready(model: str, *, timeout: float = 240.0,
              poll_s: float = 2.0) -> str:
    """Wait for the app's instance of ``model`` to become ready; its base URL or ``""``.

    For a load the app already took and has not finished inside ``gui_load``'s window:
    keeps asking the app for ITS instance instead of port-scanning, so a slow cold load
    is never mistaken for a failure and never answered with a second headless engine
    beside the one the GUI is starting.
    """
    if not read_api_token():
        return ""
    root = host_root()
    if not root:
        return ""
    want = str(model or "").strip()
    deadline = time.monotonic() + max(1.0, timeout)
    while True:
        try:
            state = app_state(root, _PROBE_TIMEOUT)
        except Exception:  # health: allow BLE001 -- a blip is not a failure
            state = {}
        inst = ready_instance(state)
        if inst is not None and _matches(inst, want):
            base = serving_base(root, inst)
            if base:
                return base
        if time.monotonic() >= deadline:
            return ""
        time.sleep(max(0.2, poll_s))


def gui_serving() -> tuple[str, str]:
    """``(base_url, model)`` of the instance the app is serving right now, else ``("", "")``.

    A GET, so it works without the owner opt-in: reading the app's state is not a change.
    Used to keep the chip honest when the GUI owns an instance on a port the engine scan
    does not cover (``freePort`` starts at 18500 and walks up).
    """
    root = host_root()
    if not root:
        return "", ""
    try:
        state = app_state(root, _PROBE_TIMEOUT)
    except Exception:  # health: allow BLE001
        return "", ""
    inst = ready_instance(state)
    if inst is None:
        return "", ""
    model = str(inst.get("model") or inst.get("apiModelId") or "")
    return serving_base(root, inst), model


def gui_unload(model: str = "", *, timeout: float = _UNLOAD_TIMEOUT) -> tuple[bool, str]:
    """Unload the instance the app owns, so the GUI's own state stays truthful.

    Returns ``(did_it, detail)``. ``False`` with an empty detail means this path does
    not apply (no app, no token, nothing resident) and the caller should use the
    engine's own ``/v1/unload``.
    """
    token = read_api_token()
    if not token:
        return False, ""
    root = host_root()
    if not root:
        return False, ""
    try:
        state = app_state(root, _STATE_TIMEOUT)
    except Exception as exc:  # health: allow BLE001
        return False, f"{type(exc).__name__}: {exc}"[:200]
    want = str(model or "").strip().lower()
    inst = None
    for candidate in instances_of(state):
        if str(candidate.get("status") or "") in ("ready", "loading") and \
                str(candidate.get("phase") or "").lower() != "unloaded" and \
                (not want or _matches(candidate, want)):
            inst = candidate
            break
    if inst is None:
        return False, ""
    instance_id = str(inst.get("id") or "")
    if not instance_id:
        return False, ""
    code, payload = unload_instance(root, token, instance_id, timeout)
    if code in (200, 202, 404):
        return True, ""
    return False, _error_text(code, payload)