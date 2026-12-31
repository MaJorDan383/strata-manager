"""Offline regression suite for strata-lifecycle.

Runs against a normal interpreter, never touches the network, never starts or stops a real
Strata instance, and never writes config.yaml: every Hermes/HTTP/process edge is stubbed.
Safe to run against a live install and live gateway.

    python tests_regress.py

Exit code 0 when every check passes. The suite prints one line per failure with the check
name and what actually happened, so a regression names itself.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
CHECKS: list[str] = []
FAILURES: list[str] = []


def check(name: str, cond: object, detail: str = "") -> None:
    CHECKS.append(name)
    if not cond:
        FAILURES.append(f"{name}{(' — ' + detail) if detail else ''}")


def eq(name: str, got: object, want: object) -> None:
    check(name, got == want, f"got {got!r}, want {want!r}")


class _FakeApp:
    """Stand-in for ``strata_app.py``: the GUI path is OFF until a test arms it.

    The suite runs against a LIVE Strata install on a machine where the desktop app may
    be running with the owner opt-in in place. Without this, ``_ensure_running`` /
    ``_load_worker`` would reach the real host and could submit a real 15 GB load job.
    Every loaded half gets this object in place of the module, and ``main()`` resets it
    before each test so an armed phase can never leak into the next one.
    """

    OFF = "off"
    READY = "ready"
    LOADING = "loading"
    FAILED = "failed"

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.phase = self.OFF
        self.detail = ""
        self.base = ""
        self.serving: tuple[str, str] = ("", "")
        self.unload_result: tuple[bool, str] = (False, "")
        self.load_calls: list[str] = []
        self.ready_calls: list[str] = []
        self.unload_calls: list[str] = []

    def arm(self, phase: str, *, base: str = "", detail: str = "") -> "_FakeApp":
        self.phase = phase
        self.base = base
        self.detail = detail
        return self

    def gui_load(self, model: str, *, wait_s: float = 0.0,
                 poll_s: float = 0.0) -> tuple[str, str, str]:
        self.load_calls.append(str(model))
        if self.phase == self.READY:
            return self.base, self.READY, ""
        if self.phase == self.LOADING:
            return "", self.LOADING, ""
        if self.phase == self.FAILED:
            return "", self.FAILED, self.detail or "refused"
        return "", self.OFF, ""

    def gui_ready(self, model: str, *, timeout: float = 0.0,
                  poll_s: float = 0.0) -> str:
        self.ready_calls.append(str(model))
        return self.base if self.phase in (self.READY, self.LOADING) else ""

    def gui_serving(self) -> tuple[str, str]:
        return self.serving

    def gui_unload(self, model: str = "", *, timeout: float = 0.0) -> tuple[bool, str]:
        self.unload_calls.append(str(model))
        return self.unload_result


FAKE_APP = _FakeApp()


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    # A dashboard half resolves ``strata_app`` lazily through ``_app_mod``; hand it the
    # fake so no test can reach the live host.
    if hasattr(mod, "_APP_MOD"):
        mod._APP_MOD = FAKE_APP
    if hasattr(mod, "_APP"):
        mod._APP = FAKE_APP
    return mod


# ── the two stdlib halves ────────────────────────────────────────────────────

launch = load("strata_launch_under_test", "strata_launch.py")
catalog = load("strata_catalog_under_test", "strata_catalog.py")
agent = load("strata_lifecycle_under_test", "__init__.py")
agent._APP = FAKE_APP          # the agent half caches through ``_app()``
app_mod = load("strata_app_under_test", "strata_app.py")


# ── URL parsing ──────────────────────────────────────────────────────────────


def test_urls() -> None:
    eq("url/inference-endpoint", agent._host_port("http://127.0.0.1:18500/v1"), ("127.0.0.1", 18500))
    eq("url/root-strips-v1", agent._api_root("http://127.0.0.1:18500/v1"), "http://127.0.0.1:18500")
    eq("url/root-keeps-path", agent._api_root("http://gw.example.com/strata/v1"),
       "http://gw.example.com/strata")
    eq("url/no-port-defaults-18500", agent._host_port("http://127.0.0.1"), ("127.0.0.1", 18500))
    eq("url/schemeless", agent._host_port("127.0.0.1:18501/v1"), ("127.0.0.1", 18501))
    eq("url/https-default-port", agent._host_port("https://gw.example.com", want_root=True)[1], 443)
    eq("url/root-preserves-scheme", agent._api_root("https://gw.example.com:8443/v1"),
       "https://gw.example.com:8443")
    eq("url/garbage-falls-back", agent._host_port("::not a url::")[1], agent.DEFAULT_PORT)
    # A trailing slash and a chat path both resolve to the same root.
    eq("url/trailing-slash", agent._api_root("http://127.0.0.1:18500/v1/"),
       "http://127.0.0.1:18500")
    eq("url/full-chat-path", agent._api_root("http://127.0.0.1:18500/v1/chat/completions"),
       "http://127.0.0.1:18500")


# ── provider matching ────────────────────────────────────────────────────────


def test_matching() -> None:
    m = agent._provider_matches
    check("match/by-slug", m("strata", None, "strata", "http://127.0.0.1:18500"))
    check("match/slug-case", m("Strata", None, "strata", "http://127.0.0.1:18500"))
    check("match/custom-provider-by-endpoint",
          m("custom", "http://localhost:18500/v1", "strata", "http://127.0.0.1:18500/v1"))
    check("match/ipv6-loopback",
          m("custom", "http://[::1]:18500/v1", "strata", "http://127.0.0.1:18500"))
    check("match/other-port", not m("custom", "http://127.0.0.1:18501/v1", "strata",
                                    "http://127.0.0.1:18500"))
    check("match/other-host", not m("custom", "http://10.0.0.5:18500/v1", "strata",
                                    "http://127.0.0.1:18500"))
    check("match/empty", not m("", "", "strata", "http://127.0.0.1:18500"))


def test_endpoint_message() -> None:
    f = agent._mentions_endpoint
    check("msg/root", f("cannot connect to http://127.0.0.1:18500/v1/models",
                        "http://127.0.0.1:18500"))
    check("msg/httpx-shape", f("All connection attempts failed (host='127.0.0.1', port=18500)",
                               "http://127.0.0.1:18500"))
    check("msg/unrelated", not f("host='127.0.0.1', port=8888", "http://127.0.0.1:18500"))
    check("msg/empty", not f("", "http://127.0.0.1:18500"))


# ── settings coercion + declared ids ────────────────────────────────────────


def test_settings_helpers() -> None:
    b = agent._as_bool
    eq("bool/true-string", b("true", default=False), True)
    eq("bool/false-string", b("false", default=True), False)
    eq("bool/off", b("off", default=True), False)
    eq("bool/one", b("1", default=False), True)
    eq("bool/none-default", b(None, default=True), True)
    eq("bool/int", b(0, default=True), False)
    eq("bool/number-str-fallback", b("maybe", default=True), True)

    cfg = {"providers": {"strata": {"models": {"a": {}, "b": {}}}}}
    eq("declared/dict", agent._declared_ids(cfg, "strata"), ["a", "b"])
    eq("declared/list-dicts",
       agent._declared_ids({"providers": {"strata": {"models": [{"id": "x"}, {"id": None}, 7]}}},
                           "strata"), ["x"])
    eq("declared/comma-string",
       agent._declared_ids({"providers": {"strata": {"models": "a, b ,"}}}, "strata"), ["a", "b"])
    eq("declared/missing", agent._declared_ids({}, "strata"), [])
    eq("declared/blank-string",
       agent._declared_ids({"providers": {"strata": {"models": "   "}}}, "strata"), [])


# ── catalog filter ──────────────────────────────────────────────────────────


def test_catalog() -> None:
    is_chat = catalog.is_chat_model
    check("catalog/text-output",
          is_chat({"architecture": {"output_modalities": ["text"]}}, "qwen4-35b-a3b"))
    check("catalog/image-output-rejected",
          not is_chat({"architecture": {"output_modalities": ["image"]}}, "strata-image"))
    check("catalog/missing-architecture",
          is_chat({"id": "qwen4-35b-a3b-balanced"}, "qwen4-35b-a3b-balanced"))
    check("catalog/embedding-name", not is_chat(None, "bge-m3-embedding"))
    check("catalog/tts-name", not is_chat(None, "kittentts-mini"))
    check("catalog/blank", not is_chat(None, ""))

    items = [
        {"id": "qwen4-35b-a3b-balanced", "max_model_len": 262144},
        {"id": "strata-image", "architecture": {"output_modalities": ["image"]}},
        {"id": "qwen4-35b-a3b-balanced"},
    ]
    eq("catalog/chat-ids-dedupe", catalog.chat_ids(items), ["qwen4-35b-a3b-balanced"])
    eq("catalog/context-max-model-len", catalog.context_of(items, "qwen4-35b-a3b-balanced"), 262144)
    eq("catalog/context-limit-nested",
       catalog.context_of([{"id": "m", "limit": {"context": 32768}}], "m"), 32768)
    eq("catalog/context-absent", catalog.context_of([{"id": "m"}], "m"), 0)
    eq("catalog/chat-ids-empty", catalog.chat_ids(None), [])


# ── health / catalog HTTP parsing (stubbed) ─────────────────────────────────


def test_http_parsing() -> None:
    calls: list[str] = []

    def fake_json_get(url, key, timeout):
        calls.append(url)
        if url.endswith("/health"):
            return {"status": "ok", "service": "strata", "model": "m", "loaded": True}
        if url.endswith("/v1/models"):
            return {"object": "list", "data": [{"id": "m"}]}
        return None

    original = agent._json_get
    agent._json_get = fake_json_get
    try:
        health = agent._health("http://127.0.0.1:18500/v1", "k")
        eq("health/parsed", health.get("model"), "m")
        check("health/probes-root-not-v1", calls[-1] == "http://127.0.0.1:18500/health", calls[-1])
        eq("catalog/live-ids", [m["id"] for m in agent._live_catalog("http://127.0.0.1:18500/v1", "k")],
           ["m"])

        # A 200 from something that is NOT Strata must not count as healthy.
        agent._json_get = lambda url, key, timeout: {"status": "ok"}
        check("health/rejects-foreign-server", agent._health("http://127.0.0.1:18500", "") is None)

        # An empty catalog is "up with nothing loaded", not "server down": sync must skip.
        agent._json_get = lambda url, key, timeout: {"object": "list", "data": []}
        eq("catalog/empty-is-not-none", agent._live_catalog("http://127.0.0.1:18500", ""), [])
        agent._json_get = lambda url, key, timeout: None
        check("catalog/down-is-none", agent._live_catalog("http://127.0.0.1:18500", "") is None)
    finally:
        agent._json_get = original


# ── catalog sync (config stubbed) ───────────────────────────────────────────


def test_sync() -> None:
    saved: list[dict] = []

    def fake_load():
        return json.loads(json.dumps(CURRENT["cfg"]))

    def fake_save(cfg):
        CURRENT["cfg"] = json.loads(json.dumps(cfg))
        saved.append(cfg)

    fake_cfg_mod = types.ModuleType("hermes_cli.config")
    fake_cfg_mod.load_config = fake_load
    fake_cfg_mod.save_config = fake_save
    fake_mod = types.ModuleType("hermes_cli")
    fake_mod.config = fake_cfg_mod
    original = sys.modules.get("hermes_cli")
    had = "hermes_cli" in sys.modules
    sys.modules["hermes_cli"] = fake_mod
    sys.modules["hermes_cli.config"] = fake_cfg_mod

    CURRENT = {"cfg": {
        "providers": {"strata": {
            "name": "Strata",
            "base_url": "http://127.0.0.1:18500/v1",
            "model": "old-model-id",
            "models": {"old-model-id": {"reasoning_efforts": ["low", "high", "xhigh"]},
                       "stale-id": {}},
            "key_env": "STRATA_API_KEY",
        }},
    }}

    original_live = agent._live_catalog
    try:
        agent._live_catalog = lambda base_url, key, timeout=0: [
            {"id": "qwen4-35b-a3b-balanced", "max_model_len": 262144,
             "architecture": {"output_modalities": ["text"]}},
            {"id": "strata-image", "architecture": {"output_modalities": ["image"]}},
        ]
        n = agent._sync_models("http://127.0.0.1:18500/v1", "k", "strata")
        prov = CURRENT["cfg"]["providers"]["strata"]
        eq("sync/count", n, 1)
        eq("sync/models-written", list(prov["models"]), ["qwen4-35b-a3b-balanced"])
        eq("sync/default-repointed", prov["model"], "qwen4-35b-a3b-balanced")
        eq("sync/context-written", prov.get("context_length"), 262144)
        eq("sync/discovered-marker", prov.get("models_discovered"), True)
        eq("sync/discovery-off", prov.get("discover_models"), False)
        eq("sync/payload-preserved", prov["name"], "Strata")
        eq("sync/key-env-preserved", prov["key_env"], "STRATA_API_KEY")
        # Per-model metadata follows the repointed id instead of being dropped (the 400
        # "Unexpected reasoning effort" regression when a build id changes).
        eq("sync/efforts-carried",
           prov["models"]["qwen4-35b-a3b-balanced"].get("reasoning_efforts"),
           ["low", "high", "xhigh"])

        # A second identical sync must not rewrite config at all.
        writes = len(saved)
        eq("sync/noop-count", agent._sync_models("http://127.0.0.1:18500/v1", "k", "strata"), 0)
        eq("sync/noop-no-write", len(saved), writes)

        # Server down: nothing pruned, nothing written.
        agent._live_catalog = lambda base_url, key, timeout=0: None
        before = json.dumps(CURRENT["cfg"], sort_keys=True)
        eq("sync/down-count", agent._sync_models("http://127.0.0.1:18500/v1", "k", "strata"), 0)
        eq("sync/down-unchanged", json.dumps(CURRENT["cfg"], sort_keys=True), before)

        # Catalog with only an image model: leave the picker alone.
        agent._live_catalog = lambda base_url, key, timeout=0: [
            {"id": "strata-image", "architecture": {"output_modalities": ["image"]}}]
        eq("sync/image-only-count", agent._sync_models("http://127.0.0.1:18500/v1", "k", "strata"), 0)
        eq("sync/image-only-unchanged", json.dumps(CURRENT["cfg"], sort_keys=True), before)

        # A provider row that does not exist is not invented.
        CURRENT["cfg"]["providers"].pop("strata")
        eq("sync/missing-provider", agent._sync_models("http://127.0.0.1:18500/v1", "k", "strata"), 0)
        check("sync/missing-provider-not-created", "strata" not in CURRENT["cfg"]["providers"])
    finally:
        agent._live_catalog = original_live
        if had:
            sys.modules["hermes_cli"] = original
        else:
            sys.modules.pop("hermes_cli", None)
        sys.modules.pop("hermes_cli.config", None)


# ── start path ──────────────────────────────────────────────────────────────


def test_read_tail() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "_strata_start.log"
        path.write_text('{"schema_version": 1, "ok": false, "error": {"code": 5, '
                        '"message": "cannot read run config (FileNotFoundError)"}}\n',
                        encoding="utf-8")
        eq("tail/json-error", launch.read_tail(path), "cannot read run config (FileNotFoundError)")

        path.write_text("checking the engine\nstarting profile app-1\nport 18500 is held\n",
                        encoding="utf-8")
        eq("tail/last-line", launch.read_tail(path), "port 18500 is held")

        path.write_text("", encoding="utf-8")
        eq("tail/empty", launch.read_tail(path), "")
        eq("tail/missing", launch.read_tail(Path(tmp) / "nope.log"), "")
        eq("tail/none", launch.read_tail(None), "")

        # A long message is truncated so it cannot fill the chip's note.
        path.write_text(json.dumps({"ok": False, "error": {"message": "x" * 500}}), encoding="utf-8")
        eq("tail/truncated", len(launch.read_tail(path, max_chars=60)), 60)


def test_profiles() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        good = Path(tmp) / "good.json"
        good.write_text("{}", encoding="utf-8")
        broken = str(Path(tmp) / "gone.json")
        p = agent

        eq("profile/source-exists", p._source_exists({"source_config": str(good)}), True)
        eq("profile/source-missing", p._source_exists({"source_config": broken}), False)
        eq("profile/source-empty", p._source_exists({}), False)

        # The app's own slots are NEVER a headless target, even when readable: starting
        # one squats the slot the GUI needs and produces a server the packaged GUI
        # cannot list. This is the regression that hid a loaded model from the GUI.
        eq("profile/app-slot-excluded",
           p._pick_profile([{"id": "hermes", "source_config": str(good)},
                            {"id": "app-1", "source_config": str(good)}]), "hermes")
        eq("profile/app-slot-only-is-empty",
           p._pick_profile([{"id": "app-1", "source_config": str(good)}]), "")
        eq("profile/app-slot-broken-loses",
           p._pick_profile([{"id": "app-1", "source_config": broken},
                            {"id": "hermes", "source_config": str(good)}]), "hermes")
        eq("profile/our-profile-wins-over-stranger",
           p._pick_profile([{"id": "zzz", "source_config": str(good)},
                            {"id": "hermes", "source_config": str(good)}]), "hermes")
        eq("profile/only-startable",
           p._pick_profile([{"id": "one", "source_config": str(good)}]), "one")
        eq("profile/ambiguous", p._pick_profile([{"id": "a", "source_config": str(good)},
                                                 {"id": "b", "source_config": str(good)}]), "")
        # An explicit setting still wins: it is the owner's own choice, app slot or not.
        eq("profile/configured-wins",
           p._pick_profile([{"id": "app-1", "source_config": str(good)}], configured="mine"),
           "mine")
        eq("profile/is-app-slot",
           [p._is_app_slot(x) for x in ("app-1", "APP-2", " app-3", "hermes", "", None)],
           [True, True, True, False, False, False])


def test_provision() -> None:
    created: list[list[str]] = []
    listing: dict = {"profiles": []}
    holder: list = [None]

    def fake_run_cli_json(home, args, timeout=20.0):
        created.append(list(args))
        if args[:2] == ["models", "list"]:
            return True, {"models": [{"id": "m", "component_status": "present",
                                      "source_config": str(holder[0])}]}
        if args[:2] == ["profile", "create"]:
            listing["profiles"] = [{"id": args[2], "source_config": str(holder[0])}]
            return True, {"ok": True}
        if args[:2] == ["profile", "list"]:
            return True, listing
        return False, "unexpected"

    original = (agent._launcher, agent._settings, agent._last_loaded_model)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "strata-x.json"
        src.write_text("{}", encoding="utf-8")
        holder[0] = src
        agent._launcher = lambda: types.SimpleNamespace(run_cli_json=fake_run_cli_json)
        agent._last_loaded_model = lambda: ""
        try:
            agent._PROFILE_CACHE = None
            name = agent._provision_profile(Path("C:/fake"), "hermes")
            eq("provision/name", name, "hermes")
            check("provision/calls-models-list", ["models", "list", "--output", "json"] in created)
            check("provision/calls-create",
                  any(c[:2] == ["profile", "create"] and c[2] == "hermes" for c in created))

            # No installed model: refuse cleanly instead of inventing a profile.
            agent._launcher = lambda: types.SimpleNamespace(
                run_cli_json=lambda home, args, timeout=20.0: (True, {"models": []}))
            eq("provision/nothing-to-do", agent._provision_profile(Path("C:/fake"), "hermes"), "")

            # Discovery provisions when every saved profile is broken (the real Strata state).
            fresh = Path(tmp) / "fresh.json"
            fresh.write_text("{}", encoding="utf-8")
            listing["profiles"] = [{"id": "app-1", "source_config": str(Path(tmp) / "gone.json")}]
            created.clear()
            agent._PROFILE_CACHE = None

            def discover_cli(home, args, timeout=20.0):
                created.append(list(args))
                if args[:2] == ["profile", "list"]:
                    return True, listing
                if args[:2] == ["models", "list"]:
                    return True, {"models": [{"id": "m", "component_status": "present",
                                              "source_config": str(fresh)}]}
                if args[:2] == ["profile", "create"]:
                    listing["profiles"].append({"id": args[2], "source_config": str(fresh)})
                    return True, {"ok": True}
                return False, "unexpected"

            agent._launcher = lambda: types.SimpleNamespace(run_cli_json=discover_cli)
            agent._settings = lambda: {"profile": "", "provision_profile": "hermes"}
            eq("provision/discovery-uses-it", agent._discover_profile(Path("C:/fake")), "hermes")
        finally:
            agent._launcher, agent._settings, agent._last_loaded_model = original
            agent._PROFILE_CACHE = None


def test_selection() -> None:
    """The plugin should start what Strata has selected, without needing a profile."""
    calls: list[list[str]] = []

    def run_cli_json(home, args, timeout=20.0):
        calls.append(list(args))
        if args[:2] == ["profile", "list"]:
            return True, {"profiles": PROFILES[0]}
        return True, {"ok": True}

    original = (agent._launcher, agent._settings, agent._last_loaded_model,
                agent._installed_models)
    agent._launcher = lambda: types.SimpleNamespace(
        run_cli_json=run_cli_json, real_profile=lambda: Path("C:/fake/profile"))
    agent._last_loaded_model = lambda: ""
    agent._settings = lambda: {"model": "", "provision_profile": "hermes"}
    PROFILES = [[]]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            a_src = Path(tmp) / "strata-a.json"
            b_src = Path(tmp) / "strata-b.json"
            a_src.write_text("{}", encoding="utf-8")
            b_src.write_text("{}", encoding="utf-8")
            models = [{"id": "a", "component_status": "missing", "source_config": str(a_src)},
                      {"id": "b", "component_status": "present", "source_config": str(b_src)}]
            agent._installed_models = lambda home: models

            # Present components win when Hermes has no preference.
            eq("select/present-wins", agent._selected_model()["id"], "b")
            # The id Hermes serves wins over everything (no switching while in use).
            agent._settings = lambda: {"model": "a", "provision_profile": "hermes"}
            eq("select/hermes-model-wins", agent._selected_model()["id"], "a")
            # Else the model the Strata app loaded last.
            agent._settings = lambda: {"model": "zzz", "provision_profile": "hermes"}
            agent._last_loaded_model = lambda: "b"
            eq("select/strata-last-loaded", agent._selected_model()["id"], "b")
            agent._last_loaded_model = lambda: ""

            # No installed model: nothing to select, and the message says so.
            agent._installed_models = lambda home: []
            check("select/none", agent._selected_model() is None)
            eq("select/provision-none", agent._provision_profile(Path("C:/fake"), "hermes"), "")

            # Pinning: create when missing, use-config when it exists, skip when unchanged.
            agent._installed_models = lambda home: models
            PROFILES[0] = []
            calls.clear()
            eq("pin/creates", agent._pin_own_profile(Path("C:/fake"), "hermes", str(b_src)), "hermes")
            check("pin/create-verb", calls[-1][:2] == ["profile", "create"], str(calls[-1]))

            PROFILES[0] = [{"id": "hermes", "source_config": str(b_src)}]
            calls.clear()
            eq("pin/same-no-call", agent._pin_own_profile(Path("C:/fake"), "hermes", str(b_src)),
               "hermes")
            eq("pin/same-no-cli", len(calls), 1)     # only the profile list read

            PROFILES[0] = [{"id": "hermes", "source_config": str(a_src)}]
            calls.clear()
            eq("pin/use-config", agent._pin_own_profile(Path("C:/fake"), "hermes", str(b_src)),
               "hermes")
            check("pin/use-config-verb", calls[-1][:2] == ["profile", "use-config"],
                  str(calls[-1]))
    finally:
        (agent._launcher, agent._settings, agent._last_loaded_model,
         agent._installed_models) = original


def test_adopt_endpoint() -> None:
    saved: list[dict] = []
    cfg = {"providers": {"strata": {"base_url": "http://127.0.0.1:18500/v1"}}}

    def fake_load():
        return json.loads(json.dumps(cfg))

    def fake_save(new):
        saved.append(json.loads(json.dumps(new)))
        cfg.clear()
        cfg.update(new)

    fake_cfg = types.ModuleType("hermes_cli.config")
    fake_cfg.load_config = fake_load
    fake_cfg.save_config = fake_save
    fake_mod = types.ModuleType("hermes_cli")
    fake_mod.config = fake_cfg
    had = "hermes_cli" in sys.modules
    original_mod = sys.modules.get("hermes_cli")
    sys.modules["hermes_cli"] = fake_mod
    sys.modules["hermes_cli.config"] = fake_cfg
    original_settings = agent._settings
    original_publish = agent._publish_runtime
    agent._settings = lambda: {"base_url": "http://127.0.0.1:18500/v1", "provider": "strata"}
    agent._publish_runtime = lambda **fields: None
    try:
        # Same endpoint: nothing written.
        eq("adopt/same", agent._adopt_endpoint("http://127.0.0.1:18500/v1", "strata"),
           "http://127.0.0.1:18500/v1")
        eq("adopt/same-no-write", len(saved), 0)

        # A headless server on 8080: the provider row follows it.
        out = agent._adopt_endpoint("http://127.0.0.1:8080/v1", "strata")
        eq("adopt/returns-new", out, "http://127.0.0.1:8080/v1")
        eq("adopt/writes-config", len(saved), 1)
        eq("adopt/new-base-url", cfg["providers"]["strata"]["base_url"], "http://127.0.0.1:8080/v1")

        # A different host is never adopted on a port sweep.
        before = len(saved)
        eq("adopt/remote-host-ignored",
           agent._adopt_endpoint("http://10.0.0.9:8080/v1", "strata"), "http://127.0.0.1:18500/v1")
        eq("adopt/remote-no-write", len(saved), before)
    finally:
        agent._settings = original_settings
        agent._publish_runtime = original_publish
        if had:
            sys.modules["hermes_cli"] = original_mod
        else:
            sys.modules.pop("hermes_cli", None)
        sys.modules.pop("hermes_cli.config", None)


def test_ensure_running() -> None:
    original_health = agent._health
    original_launcher = agent._launcher
    original_profile = agent._discover_profile
    original_settings = agent._settings
    spawned: list[str] = []
    state: dict = {"ports": set(), "healthy": set(), "tail": "", "spawn_ports": set(),
                   "spawn_healthy": set(), "spawn_result": (True, "")}

    def spawn(home, profile, wait_s=300, log_path=None):
        spawned.append(profile)
        state["ports"].update(state["spawn_ports"])
        state["healthy"].update(state["spawn_healthy"])
        return state["spawn_result"]

    fake_launcher = types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: port in state["ports"],
        spawn_runtime_start=spawn,
        find_home=lambda explicit="": Path("C:/fake/Strata"),
        run_cli_json=lambda *a, **k: (True, {"profiles": [{"id": "app-1"}]}),
        read_tail=lambda path=None, max_chars=240: state["tail"],
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081),
    )

    agent._launcher = lambda: fake_launcher
    agent._strata_home = lambda: Path("C:/fake/Strata")
    agent._discover_profile = lambda home=None, model="": "app-1"
    # Headless suite: the app-first path was removed; only the runtime start path runs.
    agent._settings = lambda: {"provider": "strata",
                               "base_url": "http://127.0.0.1:18500"}

    def _fake_health(base_url, key, timeout=0):
        # Same per-port healthy set the old _health_ok stub used, but returning the
        # health dict (with loaded:true) so the loaded-root preference has data.
        if any(f":{p}" in base_url for p in state["healthy"]):
            return {"service": "strata", "loaded": True, "model": "test-model"}
        return None

    agent._health = _fake_health
    agent.HEALTH_DEADLINE_S = 0.5
    agent.START_BACKOFF_S = 0.0
    agent._LAST_FAILED_START = 0.0
    agent._BOUND_UNHEALTHY_UNTIL = 0.0

    def reset(**kw) -> None:
        state.update({"ports": set(), "healthy": set(), "tail": "",
                      "spawn_ports": set(), "spawn_healthy": set(), "spawn_result": (True, "")})
        state.update(kw)
        agent._LAST_FAILED_START = 0.0
        agent._BOUND_UNHEALTHY_UNTIL = 0.0

    try:
        # Healthy on the configured port: no spawn, same URL returned.
        reset(ports={18500}, healthy={18500})
        eq("start/already-up", agent._ensure_running("http://127.0.0.1:18500/v1", "k"),
           "http://127.0.0.1:18500/v1")
        eq("start/no-spawn-when-up", len(spawned), 0)

        # Dead port: one spawn, then the server answers on the configured port.
        reset(spawn_ports={18500}, spawn_healthy={18500})
        eq("start/spawns-and-waits", agent._ensure_running("http://127.0.0.1:18500/v1", "k"),
           "http://127.0.0.1:18500/v1")
        eq("start/spawned-profile", spawned[-1] if spawned else None, "app-1")

        # A headless `runtime start` serves the run config's port (8080): the returned base
        # URL follows the live server, not the configured 18500.
        reset(spawn_ports={8080}, spawn_healthy={8080})
        eq("start/headless-port-followed",
           agent._ensure_running("http://127.0.0.1:18500/v1", "k"), "http://127.0.0.1:8080/v1")

        # Server already answering on another port (a start that finished behind us).
        reset(ports={18500, 8080}, healthy={8080})
        eq("start/finds-other-port",
           agent._ensure_running("http://127.0.0.1:18500/v1", "k"), "http://127.0.0.1:8080/v1")

        # Bound but never healthy: wait, then decline without a duplicate spawn.
        reset(ports={18500})
        before = len(spawned)
        check("start/bound-unhealthy-declines",
              agent._ensure_running("http://127.0.0.1:18500/v1", "k") is None)
        eq("start/bound-no-duplicate", len(spawned), before)
        check("start/bound-remembers", agent._BOUND_UNHEALTHY_UNTIL > time.monotonic())

        # Spawn accepted but never healthy: Strata's own reason is appended to the report.
        reset(tail="cannot read run config (FileNotFoundError)")
        check("start/timeout-reported",
              agent._ensure_running("http://127.0.0.1:18500/v1", "k") is None)
        check("start/timeout-carries-strata-reason",
              "cannot read run config" in agent._LAST_START_ERROR, agent._LAST_START_ERROR)

        # Spawn failure is reported, records the error, and backs off.
        reset(spawn_result=(False, "boom"))
        agent.START_BACKOFF_S = 120.0
        check("start/spawn-failure",
              agent._ensure_running("http://127.0.0.1:18500/v1", "k") is None)
        eq("start/records-error", agent._LAST_START_ERROR, "boom")
        check("start/backoff-armed", agent._LAST_FAILED_START > 0)
        check("start/backoff-blocks-retry",
              agent._ensure_running("http://127.0.0.1:18500/v1", "k") is None)

        # No profile: refuse with a message that says what to set.
        reset()
        agent.START_BACKOFF_S = 0.0
        agent._discover_profile = lambda home=None, model="": ""
        check("start/no-profile",
              agent._ensure_running("http://127.0.0.1:18500/v1", "k") is None)
        check("start/no-profile-message", "profile" in agent._LAST_START_ERROR.lower(),
              agent._LAST_START_ERROR)

        # A server that answers after a failed attempt clears the recorded error
        # and reports up -- previously the chip kept showing the stale failure
        # (and server_up: false) while the model was loaded.
        published: list[dict] = []
        original_publish = agent._publish_runtime
        agent._publish_runtime = lambda **fields: published.append(dict(fields))
        try:
            reset(ports={18500}, healthy={18500})
            agent._LAST_START_ERROR = "boom"
            eq("start/recovers-after-failure",
               agent._ensure_running("http://127.0.0.1:18500/v1", "k"),
               "http://127.0.0.1:18500/v1")
            eq("start/error-cleared-on-recovery", agent._LAST_START_ERROR, "")
            check("start/runtime-reports-up-after-recovery",
                  any(p.get("server_up") is True and p.get("last_start_error") == ""
                      for p in published), str(published))
        finally:
            agent._publish_runtime = original_publish
    finally:
        agent._health = original_health
        agent._launcher = original_launcher
        agent._discover_profile = original_profile
        agent._settings = original_settings
        agent.HEALTH_DEADLINE_S = 14.0
        agent.START_BACKOFF_S = 120.0


# ── error classification hook ───────────────────────────────────────────────


def test_classification() -> None:
    settings = {"provider": "strata", "base_url": "http://127.0.0.1:18500/v1", "autostart": True}
    original = agent._settings
    original_declared = agent._declared_model_ids
    agent._settings = lambda: dict(settings)
    agent._declared_model_ids = lambda provider: ["qwen4-35b-a3b-balanced"]
    agent._LAST_START_ERROR = ""
    try:
        hook = agent.on_transform_api_error_classification
        base = dict(error_type="APIConnectionError",
                    error_message="All connection attempts failed (host='127.0.0.1', port=18500)",
                    error=OSError("refused"), status_code=None)

        out = hook(**base)
        check("classify/fires", isinstance(out, dict) and out.get("reason") == "timeout")
        check("classify/message-names-endpoint", "127.0.0.1:18500" in (out or {}).get("message", ""))
        check("classify/retryable", (out or {}).get("retryable") is True)

        # A real httpx timeout says only "timed out": the provider slug must be enough.
        out = hook(provider="strata", model="qwen4-35b-a3b-balanced",
                   error_type="ConnectTimeout", error_message="timed out",
                   error=TimeoutError("timed out"), status_code=None)
        check("classify/fires-on-bare-timeout", isinstance(out, dict), str(out))

        # A named custom provider row reaches the transport as provider="custom": the
        # declared model id is the signal that identifies it.
        out = hook(provider="custom", model="qwen4-35b-a3b-balanced",
                   error_type="ConnectTimeout", error_message="timed out",
                   error=TimeoutError("timed out"), status_code=None)
        check("classify/fires-by-model-id", isinstance(out, dict), str(out))

        out = hook(provider="custom", model="some-hosted-model", error_type="ConnectTimeout",
                   error_message="timed out", error=TimeoutError("timed out"), status_code=None)
        check("classify/unknown-model-declined", out is None)
        out = hook(provider="openai", model="gpt-6-luna", error_type="APIConnectionError",
                   error_message="Connection error.", error=OSError("boom"), status_code=None)
        check("classify/other-provider-declined", out is None)

        check("classify/http-verdict-declined",
              hook(**{**base, "status_code": 404}) is None)
        check("classify/other-endpoint-declined",
              hook(**{**base, "error_message": "host='127.0.0.1', port=8888"}) is None)
        check("classify/non-transport-declined",
              hook(error_type="BadRequestError", provider="strata", model="qwen4-35b-a3b-balanced",
                   error_message="host='127.0.0.1', port=18500",
                   error=ValueError("bad"), status_code=None) is None)
        check("classify/no-message-declined",
              hook(provider="other", model="other", error_type="ConnectTimeout",
                   error_message="", error=TimeoutError(""), status_code=None) is None)

        settings["autostart"] = False
        out = hook(**base)
        check("classify/autostart-off-explained", "autostart is disabled" in out["message"])

        settings["autostart"] = True
        agent._LAST_START_ERROR = "cannot read run config"
        agent._LAST_START_AT = time.monotonic()
        out = hook(**base)
        check("classify/last-error-surfaced", "cannot read run config" in out["message"])
    finally:
        agent._settings = original
        agent._declared_model_ids = original_declared
        agent._LAST_START_ERROR = ""


# ── turn hooks ──────────────────────────────────────────────────────────────


def test_turn_hooks() -> None:
    settings = {"provider": "strata", "base_url": "http://127.0.0.1:18500/v1",
                "key_env": "STRATA_API_KEY", "autostart": True, "sync_models": True,
                "profile": "app-1", "strata_home": ""}
    original = (agent._settings, agent._api_key, agent._ensure_running,
                agent._schedule_unload, agent._schedule_background_sync)
    seen = {"ensure": 0, "unload": 0, "sync": 0}
    agent._settings = lambda: dict(settings)
    agent._api_key = lambda *_: "k"
    agent._ensure_running = lambda *a, **k: (seen.__setitem__("ensure", seen["ensure"] + 1)
                                             or "http://127.0.0.1:18500/v1")
    agent._schedule_unload = lambda *a, **k: seen.__setitem__("unload", seen["unload"] + 1)
    agent._schedule_background_sync = lambda *a, **k: seen.__setitem__("sync", seen["sync"] + 1)
    try:
        agent._TURN_SAW_STRATA.clear()
        agent._UNLOADED_TURNS.clear()
        agent._SESSIONS_USING_STRATA.clear()
        check("hook/unload-constant-on", agent.UNLOAD_ON_SWITCH is True)

        agent.on_pre_api_request(provider="strata", base_url="http://127.0.0.1:18500/v1",
                                 turn_id="t1", session_id="s1", retry_count=0)
        eq("hook/ensures-once", seen["ensure"], 1)
        eq("hook/syncs", seen["sync"], 1)
        eq("hook/no-unload-on-our-turn", seen["unload"], 0)

        # Same turn, now on another provider (a fallback): must NOT unload.
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="t1",
                                 session_id="s1", retry_count=0)
        eq("hook/no-unload-after-our-turn", seen["unload"], 0)

        # Another session (never used Strata) on another provider: must NOT unload.
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="t2",
                                 session_id="s2", retry_count=0)
        eq("hook/no-unload-other-session", seen["unload"], 0)
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="t2b",
                                 session_id="s2", retry_count=0)
        eq("hook/no-unload-other-session-later", seen["unload"], 0)

        # The Strata session switching to another provider: exactly one unload,
        # and the chip's Unload-on-switch toggle gates it (off = stays resident).
        settings["unload_on_switch"] = False
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="t3",
                                 session_id="s1", retry_count=0)
        eq("hook/unload-off-respects-setting", seen["unload"], 0)
        settings["unload_on_switch"] = True
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="t3",
                                 session_id="s1", retry_count=0)
        eq("hook/unloads-session-after-switch", seen["unload"], 1)
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="t3",
                                 session_id="s1", retry_count=0)
        eq("hook/unload-once-per-turn", seen["unload"], 1)
        # Later turns of that session stay quiet until it uses Strata again.
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="t3b",
                                 session_id="s1", retry_count=0)
        eq("hook/no-unload-after-session-left", seen["unload"], 1)

        # A retry of a Strata turn skips the probe.
        before = seen["ensure"]
        agent.on_pre_api_request(provider="strata", base_url=None, turn_id="t4",
                                 session_id="s1", retry_count=1)
        eq("hook/retry-skips-probe", seen["ensure"], before)

        # No turn id: never track, never unload.
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="",
                                 session_id="s1", retry_count=0)
        eq("hook/no-turn-no-unload", seen["unload"], 1)

        # No session id: cannot tell which chat this is, so never unload.
        agent.on_pre_api_request(provider="strata", base_url=None, turn_id="t6",
                                 retry_count=0)
        agent.on_pre_api_request(provider="openai-codex", base_url=None, turn_id="t6",
                                 retry_count=0)
        eq("hook/no-session-no-unload", seen["unload"], 1)

        # Trackers stay bounded, the session map included.
        for i in range(400):
            agent.on_pre_api_request(provider="openai-codex", base_url=None,
                                     turn_id=f"x{i}", session_id=f"y{i}", retry_count=0)
        check("hook/tracks-bounded", len(agent._TURN_SAW_STRATA) <= agent._MAX_TURN_TRACK,
              str(len(agent._TURN_SAW_STRATA)))
        check("hook/unloaded-bounded", len(agent._UNLOADED_TURNS) <= agent._MAX_TURN_TRACK,
              str(len(agent._UNLOADED_TURNS)))
        agent._SESSIONS_USING_STRATA.clear()
        for i in range(300):
            agent._SESSIONS_USING_STRATA[f"sx{i}"] = True
        agent._trim_turn_track_locked()
        check("hook/sessions-bounded",
              len(agent._SESSIONS_USING_STRATA) <= agent._MAX_TURN_TRACK,
              str(len(agent._SESSIONS_USING_STRATA)))
    finally:
        (agent._settings, agent._api_key, agent._ensure_running, agent._schedule_unload,
         agent._schedule_background_sync) = original
        agent._TURN_SAW_STRATA.clear()
        agent._UNLOADED_TURNS.clear()
        agent._SESSIONS_USING_STRATA.clear()


def test_load_sync() -> None:
    settings = {"provider": "strata", "base_url": "http://127.0.0.1:18500/v1",
                "key_env": "STRATA_API_KEY", "sync_models": True}
    original = (agent._settings, agent._api_key, agent._discover_endpoint,
                agent._live_catalog, agent._schedule_background_sync,
                agent.LOAD_SYNC_RETRIES, agent.LOAD_SYNC_RETRY_GAP_S)
    seen = {"live": 0, "sync": 0}
    ready = [{"id": "glimmer-gsq-rco-iq3_s",
              "architecture": {"output_modalities": ["text"]}}]
    catalogs: list = []
    agent._settings = lambda: dict(settings)
    agent._api_key = lambda *_: "k"
    agent._discover_endpoint = lambda base_url, key: (
        "http://127.0.0.1:18500", {"service": "strata", "model": "glimmer-gsq-rco-iq3_s"})
    agent._live_catalog = lambda base_url, key, timeout=0: (
        seen.__setitem__("live", seen["live"] + 1)
        or (catalogs.pop(0) if catalogs else None))
    agent._schedule_background_sync = lambda *a, **k: seen.__setitem__("sync", seen["sync"] + 1)
    agent.LOAD_SYNC_RETRIES = 6
    agent.LOAD_SYNC_RETRY_GAP_S = 0.0
    try:
        # Gateway boots while the model is still loading: empty catalogs, then ready -> one sync.
        catalogs[:] = [[], [], ready]
        agent._LOAD_SYNC_DONE.clear()
        agent._background_initial_sync()
        eq("loadsync/probes-until-ready", seen["live"], 3)
        eq("loadsync/syncs-once-ready", seen["sync"], 1)

        # Nothing answers at boot: no retry loop at all.
        seen["live"] = 0
        catalogs[:] = []
        agent._discover_endpoint = lambda base_url, key: None
        agent._LOAD_SYNC_DONE.clear()
        agent._background_initial_sync()
        eq("loadsync/down-no-probe", seen["live"], 0)
        eq("loadsync/down-no-sync", seen["sync"], 1)

        # Up but never ready (image-only catalog): bounded retries, no sync, no hang.
        agent._discover_endpoint = lambda base_url, key: (
            "http://127.0.0.1:18500", {"service": "strata"})
        image_only = [{"id": "strata-image", "architecture": {"output_modalities": ["image"]}}]
        agent._live_catalog = (lambda base_url, key, timeout=0, _img=image_only:
            (seen.__setitem__("live", seen["live"] + 1) or list(_img)))
        seen["live"] = 0
        agent._LOAD_SYNC_DONE.clear()
        agent._background_initial_sync()
        eq("loadsync/bounded-retries", seen["live"], agent.LOAD_SYNC_RETRIES)
        eq("loadsync/image-only-no-sync", seen["sync"], 1)
    finally:
        (agent._settings, agent._api_key, agent._discover_endpoint,
         agent._live_catalog, agent._schedule_background_sync,
         agent.LOAD_SYNC_RETRIES, agent.LOAD_SYNC_RETRY_GAP_S) = original
        agent._LOAD_SYNC_DONE.set()


# ── dashboard half ──────────────────────────────────────────────────────────


def test_dashboard() -> None:
    try:
        import fastapi  # noqa: F401
        import pydantic  # noqa: F401
    except Exception:
        CHECKS.append("dashboard/import")
        FAILURES.append("dashboard/import — fastapi/pydantic unavailable in this interpreter")
        return

    api = load("strata_plugin_api_under_test", "dashboard/plugin_api.py")
    settings = {"provider": "strata", "base_url": "http://127.0.0.1:18500/v1",
                "key_env": "STRATA_API_KEY", "autostart": True, "sync_models": True,
                "profile": "app-1", "strata_home": ""}
    api._settings = lambda: dict(settings)
    api._api_key = lambda *_: "k"
    api._desktop_app_pid = lambda fresh=False: 0
    api._provider_block = lambda: {"model": "qwen4-35b-a3b-balanced",
                                   "models": {"qwen4-35b-a3b-balanced": {}}}
    cli_calls: list[list[str]] = []

    def fake_cli(home, args, timeout=20.0):
        cli_calls.append(list(args))
        if args[:2] == ["models", "list"]:
            return True, {"models": [{"id": "qwen4-35b-a3b-balanced"},
                                     {"id": "qwen4-35b-a3b-compact"},
                                     {"id": "llama-3-8b-instruct"}]}
        return True, {"models": []}

    api._launcher = lambda: types.SimpleNamespace(
        port_open=lambda *a, **k: True,
        find_home=lambda explicit="": Path("C:/fake/Strata"),
        run_cli_json=fake_cli,
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))
    api._settings = lambda: {"provider": "strata",
                             "base_url": "http://127.0.0.1:18500", "key_env": "K",
                             "autostart": True, "sync_models": True,
                             "profile": "", "strata_home": "",
                             "unload_on_switch": True, "idle_minutes": 15}

    # Down.
    api._INSTALLED_AT = 0.0
    api._health_ok = lambda *a, **k: False
    api._json = lambda *a, **k: None
    st = api.status()
    eq("dash/status-down", st["server_up"], False)
    eq("dash/status-down-ok-flag", st["ok"], True)
    eq("dash/status-engine-config-embedded", isinstance(st.get("engine_config"), dict), True)
    eq("dash/status-engine-config-options", st["engine_config"].get("context_options"),
       [65536, 131072, 262144, 524288])
    eq("dash/status-effective-base-url", st.get("effective_base_url"), "http://127.0.0.1:18500/v1")
    eq("dash/status-model-row", [m["id"] for m in st["models"]],
       ["qwen4-35b-a3b-balanced", "llama-3-8b-instruct"])
    check("dash/status-has-diagnostics", isinstance(st.get("diagnostics"), dict))
    check("dash/status-no-app-toggle", "prefer_app" not in st)
    eq("dash/status-unload-on-switch-field", st.get("unload_on_switch"), True)
    eq("dash/status-app-pid-field", st.get("app_pid"), 0)
    # Installed list is cached: a second status() must not spawn the CLI again.
    calls_before = len(cli_calls)
    api.status()
    eq("dash/installed-cached", len(cli_calls), calls_before)

    # Up with a model.
    api._health_ok = lambda *a, **k: True
    api._json = lambda url, key, timeout=0: {
        "service": "strata", "model": "qwen4-35b-a3b-balanced", "loaded": True,
        "context": {"native": 262144}, "uptime_s": 12}
    st = api.status()
    eq("dash/status-up", st["server_up"], True)
    eq("dash/status-loaded", st["loaded"], ["qwen4-35b-a3b-balanced"])
    eq("dash/status-context", st["context"], 262144)
    eq("dash/status-below-floor", st["context_below_floor"], False)
    eq("dash/status-can-unload", st["can_unload"], True)
    eq("dash/status-resident-row", st["models"][0]["resident"], True)

    # /v1/status hangs while weights load but /health already reports loaded:
    # the chip must show the model at that moment, not "idle".
    def _json_status_down(url, key, timeout=0):
        if url.endswith("/health"):
            return {"service": "strata", "model": "qwen4-35b-a3b-balanced",
                    "loaded": True, "max_context": 262144}
        return None

    api._json = _json_status_down
    st = api.status()
    eq("dash/status-loaded-via-health-fallback", st["loaded"], ["qwen4-35b-a3b-balanced"])
    eq("dash/status-context-via-health", st["context"], 262144)
    eq("dash/status-resident-via-health", st["models"][0]["resident"], True)

    # A health answer saying not loaded must not be upgraded to loaded.
    api._json = lambda url, key, timeout=0: (
        {"service": "strata", "model": "m", "loaded": False, "max_context": 262144}
        if url.endswith("/health") else None)
    st = api.status()
    eq("dash/status-health-not-loaded-stays-idle", st["loaded"], [])

    # A sub-64K window is flagged, because Hermes will refuse the turn.
    api._json = lambda url, key, timeout=0: {
        "service": "strata", "model": "m", "loaded": True, "context": {"native": 32768}}
    st = api.status()
    eq("dash/status-small-window-flagged", st["context_below_floor"], True)

    # Unload paths: down, busy (409), ok, gone.
    api._health_ok = lambda *a, **k: False
    api._json = lambda *a, **k: None
    eq("dash/unload-when-down", api.unload(None)["note"], "backend is not running")

    api._health_ok = lambda *a, **k: True
    api._json = lambda url, key, timeout=0: {"service": "strata", "model": "m", "loaded": True}
    api._post_json = lambda *a, **k: (409, {"error": {"message": "busy"}})
    out = api.unload(None)
    eq("dash/unload-busy-not-ok", out["ok"], False)
    check("dash/unload-busy-explained", "running" in out["error"])

    api._post_json = lambda *a, **k: (200, {"status": "unloaded"})
    out = api.unload(None)
    eq("dash/unload-ok", out["ok"], True)
    eq("dash/unload-target", out["unloaded"], ["m"])

    out = api.unload(api._UnloadBody(model="other"))
    eq("dash/unload-not-resident", out["unloaded"], [])
    check("dash/unload-not-resident-note", "not resident" in out["note"])

    # Load accepts and starts a worker; with autostart off and nothing up it refuses.
    api._health_ok = lambda *a, **k: False
    api._json = lambda *a, **k: None
    settings["autostart"] = False
    out = api.load_model_route(api._LoadBody(model="m"))
    eq("dash/load-accepted", out.get("accepted"), True)
    time.sleep(0.4)
    eq("dash/load-without-autostart-refuses", api._busy_snapshot()["phase"], "error")
    settings["autostart"] = True

    # Settings land in the override file, not config.yaml. autostart and
    # unload_on_switch are both toggles (mirrors the Basalt chip); a stale
    # client POST with an unknown key is dropped without an error or a write.
    with tempfile.TemporaryDirectory() as tmp:
        original_dir = api._PLUGIN_DIR
        api._PLUGIN_DIR = Path(tmp)
        try:
            out = api.settings_write({"autostart": False, "unload_on_switch": False})
            eq("dash/settings-ok", out["ok"], True)
            data = json.loads((Path(tmp) / "_settings_override.json").read_text())
            eq("dash/settings-written", data["autostart"], False)
            eq("dash/settings-unload-on-switch-written", data["unload_on_switch"], False)
            out = api.settings_write({"sync_models": True})
            eq("dash/settings-unknown-key-accepted", out["ok"], True)
            data = json.loads((Path(tmp) / "_settings_override.json").read_text())
            eq("dash/settings-unknown-key-not-persisted", data.get("autostart"), False)
            check("dash/settings-unknown-key-absent", "sync_models" not in data)
            eq("dash/settings-bad-body", api.settings_write({}).status_code, 400)
        finally:
            api._PLUGIN_DIR = original_dir


def test_dashboard_shared_module_fresh() -> None:
    """A remounted dashboard API reloads shared files from disk, not sys.modules."""
    try:
        import fastapi  # noqa: F401
        import pydantic  # noqa: F401
    except Exception:
        CHECKS.append("dashboard/shared-module-import")
        FAILURES.append("dashboard/shared-module-import — fastapi/pydantic unavailable")
        return
    api = load("strata_plugin_api_fresh_under_test", "dashboard/plugin_api.py")
    original_dir = api._PLUGIN_DIR
    with tempfile.TemporaryDirectory() as tmp:
        api._PLUGIN_DIR = Path(tmp)
        try:
            probe = Path(tmp) / "probe_shared.py"
            probe.write_text("VALUE = 1\n", encoding="utf-8")
            eq("dash/shared-module-first", api._module("probe_shared.py").VALUE, 1)
            probe.write_text("VALUE = 2\n", encoding="utf-8")
            eq("dash/shared-module-reloaded", api._module("probe_shared.py").VALUE, 2)
        finally:
            api._PLUGIN_DIR = original_dir


def test_headless_idle_app_host() -> None:
    """The app gateway port (47831) is never an engine root or a load target.

    There is no app path any more: a scan must skip 47831 even when it answers a
    healthy Strata /health, and a start configured against it must fall straight
    through to the headless ``runtime start`` instead of waiting on the gateway.
    """
    original_launcher = agent._launcher
    original_settings = agent._settings
    original_health = agent._health
    original_profile = agent._discover_profile
    spawned: list[str] = []
    probed: list[str] = []
    state: dict = {"ports": {47831}, "healthy": set()}

    def spawn(home, profile, wait_s=300, log_path=None):
        spawned.append(profile)
        state["ports"].add(8080)
        state["healthy"].add(8080)
        return True, ""

    def fake_health(base_url, key, timeout=0):
        probed.append(base_url)
        return ({"service": "strata", "loaded": True, "model": "test-model"}
                if any(f":{p}" in base_url for p in state["healthy"]) else None)

    fake_launcher = types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: port in state["ports"],
        spawn_runtime_start=spawn,
        read_tail=lambda path=None, max_chars=240: "",
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))
    agent._launcher = lambda: fake_launcher
    agent._strata_home = lambda: Path("C:/fake/Strata")
    agent._discover_profile = lambda home=None, model="": "hermes"
    agent._settings = lambda: {"provider": "strata",
                               "base_url": "http://127.0.0.1:47831/v1"}
    agent._health = fake_health
    agent.HEALTH_DEADLINE_S = 0.5
    agent.START_BACKOFF_S = 0.0
    agent._LAST_FAILED_START = 0.0
    agent._BOUND_UNHEALTHY_UNTIL = 0.0
    try:
        # The gateway answers /health like an engine here, and is still skipped.
        state["healthy"].add(47831)
        probed.clear()
        check("headless-gateway/skipped",
              agent._first_healthy("http://127.0.0.1:47831/v1", "k") is None,
              str(probed))
        check("headless-gateway/never-probed",
              not any(":47831" in url for url in probed), str(probed))
        state["healthy"].discard(47831)

        # A start configured against the gateway falls through to headless.
        out = agent._ensure_running("http://127.0.0.1:47831/v1", "k")
        eq("headless-gateway/spawns", spawned, ["hermes"])
        eq("headless-gateway/follows-engine", out, "http://127.0.0.1:8080/v1")
        eq("headless-gateway/no-bound-backoff", agent._BOUND_UNHEALTHY_UNTIL, 0.0)
    finally:
        agent._launcher, agent._settings, agent._health = (
            original_launcher, original_settings, original_health)
        agent._discover_profile = original_profile
        agent.HEALTH_DEADLINE_S = 14.0
        agent.START_BACKOFF_S = 120.0
        agent._LAST_FAILED_START = 0.0
        agent._BOUND_UNHEALTHY_UNTIL = 0.0


def test_dashboard_picker_watch() -> None:
    try:
        import fastapi  # noqa: F401
        import pydantic  # noqa: F401
    except Exception:
        CHECKS.append("picker/import")
        FAILURES.append("picker/import — fastapi/pydantic unavailable in this interpreter")
        return
    import sqlite3

    api = load("strata_plugin_api_picker_test", "dashboard/plugin_api.py")
    strata_id = "glimmer-gsq-rco-chips-iq3_s"
    served = {strata_id}

    # First poll is a silent baseline: stale sessions never grab VRAM on boot.
    targets, seen = api._picker_tick({}, {"s1": strata_id, "s2": "gpt-5"}, served)
    eq("picker/baseline-no-targets", targets, [])
    eq("picker/baseline-seen", seen, {"s1": strata_id, "s2": "gpt-5"})
    # A change to a Strata id fires; a change to another provider does not.
    targets, seen = api._picker_tick(seen, {"s1": strata_id, "s2": "gpt-5.1"}, served)
    eq("picker/other-provider-quiet", targets, [])
    targets, seen = api._picker_tick(seen, {"s1": strata_id, "s2": strata_id}, served)
    eq("picker/change-fires", targets, [strata_id])
    # Same value again is not a change; a provider-prefixed id still matches.
    targets, _ = api._picker_tick(seen, {"s1": strata_id, "s2": strata_id}, served)
    eq("picker/no-change-quiet", targets, [])
    targets, _ = api._picker_tick(seen, {"s1": "strata/" + strata_id, "s2": strata_id}, served)
    eq("picker/prefixed-matches", targets, ["strata/" + strata_id])
    # Missing DB / no declared ids: never fire, seen still advances.
    targets, seen2 = api._picker_tick(seen, None, served)
    eq("picker/no-db-quiet", targets, [])
    eq("picker/no-db-seen-kept", seen2, seen)
    targets, seen3 = api._picker_tick(seen, {"s1": strata_id}, set())
    eq("picker/no-served-quiet", targets, [])
    eq("picker/no-served-seen-advances", seen3, {"s1": strata_id})

    # _picker_warm: nothing live -> the chip's Load path; already serving the
    # same id -> no-op; serving a different id -> load the picked one.
    api._settings = lambda: {"base_url": "http://127.0.0.1:18500/v1", "key_env": "STRATA_API_KEY"}
    api._api_key = lambda *_: "k"
    loads: list[str] = []
    api.load_model_route = lambda body: loads.append(body.model)
    api._live_root = lambda *_: None
    api._picker_warm(strata_id)
    eq("picker/warm-loads-when-down", loads, [strata_id])
    api._live_root = lambda *_: "http://127.0.0.1:18500/v1"
    api._served_state = lambda *_: (True, strata_id, 524288, "ready")
    api._picker_warm(strata_id)
    eq("picker/warm-same-resident-noop", loads, [strata_id])
    api._served_state = lambda *_: (True, "some-other-model", 524288, "ready")
    api._picker_warm(strata_id)
    eq("picker/warm-different-resident-loads", loads, [strata_id, strata_id])

    # _read_session_models against a real (temp) state.db.
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        con = sqlite3.connect(str(Path(td) / "state.db"))
        con.execute("CREATE TABLE sessions (id TEXT, model TEXT)")
        con.executemany("INSERT INTO sessions VALUES (?, ?)",
                        [("s1", strata_id), ("s2", None)])
        con.commit()
        con.close()
        api._hermes_home = lambda: Path(td)
        eq("picker/read-session-models",
           api._read_session_models(), {"s1": strata_id, "s2": ""})
        api._hermes_home = lambda: Path(td) / "missing"
        eq("picker/read-missing-db", api._read_session_models(), None)


def test_dashboard_load_worker_idle_app_host() -> None:
    """Chip Load (headless): 47831 is never an engine root, and a load against
    it reports an error instead of spawning the app."""
    try:
        import fastapi  # noqa: F401
        import pydantic  # noqa: F401
    except Exception:
        CHECKS.append("dash/load-worker-idle-app")
        FAILURES.append("dash/load-worker-idle-app — fastapi/pydantic unavailable")
        return
    api = load("strata_plugin_api_idle_app_under_test", "dashboard/plugin_api.py")
    spawned: list[str] = []
    loaded_urls: list[str] = []
    state: dict = {"ports": {47831}, "healthy": set()}

    api._settings = lambda: {"provider": "strata",
                             "base_url": "http://127.0.0.1:47831/v1", "key_env": "K",
                             "autostart": True, "sync_models": True,
                             "profile": "", "strata_home": ""}
    api._dashboard_profile = lambda home, settings: "hermes"

    def spawn(home, profile, log_path=None):
        spawned.append(profile)
        state["ports"].add(8080)
        state["healthy"].add(8080)
        return True, ""

    api._launcher = lambda: types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: port in state["ports"],
        find_home=lambda explicit="": Path("C:/fake/Strata"),
        spawn_runtime_start=spawn,
        read_tail=lambda path=None, max_chars=240: "",
        register_gui_connection=lambda *a, **k: True,
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))
    api._health = lambda root, key, timeout=0: (
        {"service": "strata", "loaded": True, "model": "m"}
        if any(f":{p}" in root for p in state["healthy"]) else None)
    api._post_json = lambda url, key, payload, timeout: (
        loaded_urls.append(url), (200, {}))[1]
    api._served_state = lambda root, key: (True, "m", 262144, {})
    api._WORKER_IN_FLIGHT = False
    api._BUSY.update({"loading": False, "phase": "", "target": "", "error": "",
                      "since": 0.0, "warning": ""})

    # The gateway port is open but is not an engine root: _live_root skips it.
    check("dash/load-worker-gateway-skipped",
          api._live_root("http://127.0.0.1:47831", "k") is None)

    # With only 47831 up the worker must start the runtime headless and load the
    # engine root it serves -- never POST /v1/load to the gateway.
    api._load_worker("http://127.0.0.1:47831", "k", "m", True)
    eq("dash/load-worker-gateway/spawns-headless", spawned, ["hermes"])
    eq("dash/load-worker-gateway/loads-engine", loaded_urls, ["http://127.0.0.1:8080/v1/load"])
    eq("dash/load-worker-gateway/done", api._BUSY["phase"], "done")
    eq("dash/load-worker-gateway/target", api._BUSY["target"], "m")


# ── headless pick / start path ────────────────────────────────────────────────


def test_pick_starts_requested_model() -> None:
    """A Hermes pick must start the picked model, not the profile's stale one.

    ``_discover_profile`` repins the plugin's own profile to the picked model
    (when installed) and hands it to the headless start.
    """
    # 1. _selected_model: the requested model wins when it is installed.
    original_installed = agent._installed_models
    original_settings = agent._settings
    original_last = agent._last_loaded_model
    agent._installed_models = lambda home: [
        {"id": "a", "component_status": "missing", "source_config": "C:/fake/a.json"},
        {"id": "b", "component_status": "present", "source_config": "C:/fake/b.json"},
    ]
    agent._settings = lambda: {"model": "a", "provision_profile": "hermes"}
    agent._last_loaded_model = lambda: "a"
    try:
        eq("pick/selected-requested", agent._selected_model(want="b")["id"], "b")
        eq("pick/selected-falls-back", agent._selected_model(want="zzz")["id"], "a")
        eq("pick/selected-no-want", agent._selected_model()["id"], "a")
    finally:
        agent._installed_models = original_installed
        agent._settings = original_settings
        agent._last_loaded_model = original_last

    # 2. _discover_profile repins the plugin's own profile to the picked model.
    original_entries = agent._profile_entries
    original_pin = agent._pin_own_profile
    pinned: list[tuple] = []
    agent._profile_entries = lambda home: [
        {"id": "hermes", "source_config": "C:/fake/a.json"},
        {"id": "app-1", "source_config": "C:/fake/app.json"},
    ]
    agent._pin_own_profile = lambda home, name, source: (
        pinned.append((name, source)), "hermes")[1]
    agent._settings = lambda: {"profile": "", "provision_profile": "hermes"}
    agent._installed_models = lambda home: [
        {"id": "a", "component_status": "present", "source_config": "C:/fake/a.json"},
        {"id": "b", "component_status": "present", "source_config": "C:/fake/b.json"},
    ]
    agent._PROFILE_CACHE = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # _source_exists checks real files; make hermes's exist, app-1's not
            # (as in production, where app-1's run config was gone, so the headless
            # fallback used the plugin's own profile).
            Path(tmp, "a.json").write_text("{}", encoding="utf-8")
            Path(tmp, "b.json").write_text("{}", encoding="utf-8")
            agent._profile_entries = lambda home: [
                {"id": "hermes", "source_config": str(Path(tmp, "a.json"))},
                {"id": "app-1", "source_config": str(Path(tmp, "gone.json"))},
            ]
            agent._pin_own_profile = lambda home, name, source: (
                pinned.append((name, source)), "hermes")[1]
            eq("pick/discover-repins",
               agent._discover_profile(Path("C:/fake"), model="b"), "hermes")
            check("pick/repin-target",
                  ("hermes", "C:/fake/b.json") in pinned, str(pinned))
    finally:
        agent._profile_entries = original_entries
        agent._pin_own_profile = original_pin
        agent._PROFILE_CACHE = None

    # 3. _ensure_running: the picked model reaches the headless start.
    original_launcher = agent._launcher
    original_home = agent._strata_home
    original_profile = agent._discover_profile
    original_settings = agent._settings
    original_health = agent._health
    original_publish = agent._publish_runtime
    spawned_headless: list[str] = []
    discovered: list[str] = []

    fake_launcher = types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: False,
        spawn_runtime_start=lambda home, profile, wait_s=300, log_path=None: (
            spawned_headless.append(profile), (True, ""))[1],
        run_cli_json=lambda *a, **k: (True, {}),
        read_tail=lambda path=None, max_chars=240: "",
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))

    def discover(home=None, model=""):
        discovered.append(model)
        return "hermes"

    agent._launcher = lambda: fake_launcher
    agent._strata_home = lambda: Path("C:/fake/Strata")
    agent._discover_profile = discover
    agent._settings = lambda: {"provider": "strata",
                               "base_url": "http://127.0.0.1:18500",
                               "model": "other-model"}
    agent._health = lambda *a, **k: None
    agent._publish_runtime = lambda **fields: None
    agent.HEALTH_DEADLINE_S = 0.3
    agent.START_BACKOFF_S = 0.0
    agent._LAST_FAILED_START = 0.0
    try:
        out = agent._ensure_running("http://127.0.0.1:18500/v1", "k",
                                   model="picked-model")
        check("pick/discover-got-model", "picked-model" in discovered,
              f"discovered: {discovered}")
        eq("pick/starts-headless", spawned_headless, ["hermes"])
        check("pick/returns-none-when-dead", out is None, f"out: {out}")
    finally:
        (agent._launcher, agent._strata_home, agent._discover_profile,
         agent._settings, agent._health, agent._publish_runtime) = (
            original_launcher, original_home, original_profile,
            original_settings, original_health, original_publish)
        agent.HEALTH_DEADLINE_S = 14.0
        agent.START_BACKOFF_S = 120.0
        agent._LAST_FAILED_START = 0.0


# ── package wiring ──────────────────────────────────────────────────────────


def test_main_model_watch() -> None:
    """Picking a Strata model as Hermes' main model loads it without waiting for a turn."""
    import threading

    settings = {"provider": "strata", "base_url": "http://127.0.0.1:18500/v1",
                "key_env": "STRATA_API_KEY", "autostart": True, "sync_models": True}
    original = (agent._settings, agent._config_sig, agent._main_model_selection,
                agent._spawn_preload, agent._ensure_running, agent._schedule_background_sync,
                agent._api_key, agent._PRELOAD_IN_FLIGHT, agent._PRELOAD_DESIRED)
    orig_spawn_preload = agent._spawn_preload
    sig = [100]
    selection = [("om-orcarouter", "deepseek/deepseek-v4", "https://orcarouter.example/v1")]
    loads: list[str] = []
    ensures: list[str] = []
    agent._settings = lambda: dict(settings)
    agent._config_sig = lambda: sig[0]
    agent._main_model_selection = lambda: selection[0]
    agent._spawn_preload = lambda model: loads.append(model)
    agent._ensure_running = lambda base_url, key, model="": (
        ensures.append(model) or "http://127.0.0.1:18500/v1")
    agent._schedule_background_sync = lambda *a, **k: None
    agent._api_key = lambda *_: "k"
    try:
        eq("watch/key-slug",
           agent._selection_key("strata", "glimmer-x", "http://127.0.0.1:18500/v1", settings),
           ("strata", "glimmer-x"))
        eq("watch/key-endpoint",
           agent._selection_key("custom", "glimmer-x", "http://127.0.0.1:18500/v1", settings),
           ("custom", "glimmer-x"))
        eq("watch/key-foreign",
           agent._selection_key("openai", "gpt-5", "https://api.openai.com/v1", settings), None)
        eq("watch/key-no-model", agent._selection_key("strata", "", "", settings), None)

        state = agent._main_watch_state()
        eq("watch/initial-quiet", agent._main_model_watch_tick(state), "")
        eq("watch/initial-no-load", loads, [])

        # The picker writes config.yaml: the main model is now one of Strata's.
        sig[0] = 101
        selection[0] = ("strata", "glimmer-gsq-rco-chips-iq3_xxs", "http://127.0.0.1:18500/v1")
        eq("watch/loads-on-select", agent._main_model_watch_tick(state),
           "glimmer-gsq-rco-chips-iq3_xxs")
        eq("watch/load-called", loads, ["glimmer-gsq-rco-chips-iq3_xxs"])

        # The plugin's own sync rewrites the same config: same selection, no reload.
        sig[0] = 102
        eq("watch/no-repeat-on-own-write", agent._main_model_watch_tick(state), "")
        eq("watch/no-repeat-load", loads, ["glimmer-gsq-rco-chips-iq3_xxs"])

        # Another provider selected: quiet. Picking Strata again loads again.
        sig[0] = 103
        selection[0] = ("openai-codex", "gpt-5-codex", "")
        eq("watch/other-provider-quiet", agent._main_model_watch_tick(state), "")
        sig[0] = 104
        selection[0] = ("strata", "glimmer-gsq-rco-chips-iq3_xxs", "")
        eq("watch/reselect-loads", agent._main_model_watch_tick(state),
           "glimmer-gsq-rco-chips-iq3_xxs")
        eq("watch/reselect-count", len(loads), 2)

        # autostart off: the selection is remembered, nothing loads.
        settings["autostart"] = False
        sig[0] = 105
        selection[0] = ("strata", "other-model", "")
        eq("watch/autostart-off", agent._main_model_watch_tick(state), "")
        eq("watch/autostart-off-load", len(loads), 2)

        # No config change: the file is not even read.
        settings["autostart"] = True
        eq("watch/same-sig-skip", agent._main_model_watch_tick(state), "")
        eq("watch/same-sig-no-load", len(loads), 2)

        # The preload itself passes the selected model to the start path.
        agent._preload_main_model("picked-model")
        eq("watch/preload-passes-model", ensures, ["picked-model"])

        # A pick that arrives while the previous load is still starting must not be
        # dropped: the worker queues it and loads the latest selection next.
        gate = threading.Event()
        started = threading.Event()
        seen: list[str] = []

        def slow_ensure(base_url, key, model=""):
            seen.append(model)
            started.set()
            gate.wait(3.0)
            return "http://127.0.0.1:18500/v1"

        agent._ensure_running = slow_ensure
        agent._spawn_preload = orig_spawn_preload
        agent._spawn_preload("first-model")
        check("watch/queue-first-started", started.wait(2.0))
        agent._spawn_preload("second-model")
        agent._spawn_preload("third-model")
        gate.set()
        until = time.monotonic() + 2.0
        while time.monotonic() < until and seen != ["first-model", "third-model"]:
            time.sleep(0.01)
        eq("watch/queue-latest-wins", seen, ["first-model", "third-model"])
        until = time.monotonic() + 2.0
        while time.monotonic() < until and agent._PRELOAD_IN_FLIGHT:
            time.sleep(0.01)
        eq("watch/queue-worker-done", agent._PRELOAD_IN_FLIGHT, False)

        # Only long-lived processes (gateway/serve) watch; a CLI run never does.
        eq("watch/cli-no-watcher", agent._start_main_model_watch("cli"), False)

        # A gateway discovered on the background thread before gateway/run.py
        # set _HERMES_GATEWAY still reports role "cli": the argv must still
        # start the watcher, or the pick loads nothing until the first prompt.
        _saved_argv, _saved_env = sys.argv, os.environ.get("_HERMES_GATEWAY")
        _saved_thread = threading.Thread
        started: list[str] = []

        class _FakeThread:
            def __init__(self, target=None, name=None, daemon=None, **_kw):
                self._target, self.name = target, name

            def start(self):
                started.append(self.name or "")

        try:
            os.environ.pop("_HERMES_GATEWAY", None)
            sys.argv = ["hermes", "gateway", "run"]
            check("watch/argv-gateway-run", agent._argv_is_long_lived_server())
            sys.argv = ["hermes", "gateway", "status"]
            check("watch/argv-gateway-status-quiet", not agent._argv_is_long_lived_server())
            sys.argv = ["hermes", "serve"]
            check("watch/argv-serve", agent._argv_is_long_lived_server())
            sys.argv = ["hermes", "dashboard"]
            check("watch/argv-dashboard", agent._argv_is_long_lived_server())
            sys.argv = ["hermes", "chat"]
            check("watch/argv-chat-quiet", not agent._argv_is_long_lived_server())
            os.environ["_HERMES_GATEWAY"] = "1"
            check("watch/env-marker", agent._argv_is_long_lived_server())
            os.environ.pop("_HERMES_GATEWAY", None)
            sys.argv = ["hermes", "gateway", "run"]
            # Isolate the start from a real watcher an earlier check left
            # running: with nothing enumerated, _retire is a no-op and the
            # already-running guard sees a free slot.
            _saved_enumerate = threading.enumerate
            threading.enumerate = lambda: []
            try:
                threading.Thread = _FakeThread
                eq("watch/cli-with-gateway-argv", agent._start_main_model_watch("cli"), True)
                eq("watch/argv-thread-started", started, [agent._MAIN_WATCH_NAME])
            finally:
                threading.enumerate = _saved_enumerate
        finally:
            sys.argv, threading.Thread = _saved_argv, _saved_thread
            if _saved_env is None:
                os.environ.pop("_HERMES_GATEWAY", None)
            else:
                os.environ["_HERMES_GATEWAY"] = _saved_env

        # The register context has process_role as a method (legacy) or a property (SDK).
        class _MethodRole:
            def process_role(self):
                return "gateway"

        class _PropRole:
            process_role = "serve"

        eq("watch/role-method", agent._ctx_process_role(_MethodRole()), "gateway")
        eq("watch/role-property", agent._ctx_process_role(_PropRole()), "serve")
        eq("watch/role-none", agent._ctx_process_role(object()), "")

        # A plugin reload leaves the previous load's watcher thread alive (Python cannot
        # kill threads); it runs the old module's globals, i.e. whatever strata_launch.py
        # it imported then. The new load retires it and starts its own.
        def old_load_watcher():
            try:
                while True:
                    time.sleep(0.02)
            except agent._WatcherRetired:
                return

        stale = threading.Thread(target=old_load_watcher, name=agent._MAIN_WATCH_NAME,
                                 daemon=True)
        stale.start()
        time.sleep(0.05)
        agent._retire_stale_watcher()
        eq("watch/stale-retired", stale.is_alive(), False)
        eq("watch/stale-slot-free",
           any(getattr(t, "_target", None) is old_load_watcher
               for t in threading.enumerate()), False)
    finally:
        (agent._settings, agent._config_sig, agent._main_model_selection,
         agent._spawn_preload, agent._ensure_running, agent._schedule_background_sync,
         agent._api_key, agent._PRELOAD_IN_FLIGHT, agent._PRELOAD_DESIRED) = original


class _FakeClock:
    """Deterministic monotonic/sleep so polling loops run instantly."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, float(seconds))


def test_strata_app_unit() -> None:
    """``strata_app``: the GUI host-API client, offline against stubbed HTTP.

    Nothing here may reach the network: the module is exercised through stubbed
    ``read_api_token``/``host_root``/``app_state``/``load_model``/``unload_instance``
    and a fake clock.
    """
    m = app_mod
    names = ("read_api_token", "host_root", "app_state", "load_model",
             "unload_instance", "time", "urllib", "_PROBE_TIMEOUT")
    saved = {n: getattr(m, n) for n in names}
    real_load_model = m.load_model
    real_unload_instance = m.unload_instance
    clock = _FakeClock()
    m.time = clock
    m._PROBE_TIMEOUT = 0.0

    def state(instances=None, installed=("a",), jobs=None) -> dict:
        return {"instances": instances or [],
                "installed": {"models": [{"model": x} for x in installed]},
                "jobs": jobs or []}

    inst = {"id": "1", "status": "ready", "phase": "idle", "model": "a", "port": 18501}
    try:
        # -- pure helpers ---------------------------------------------------
        eq("app/ready-idle-unloaded-is-not-ready",
           m.ready_instance(state([dict(inst, phase="unloaded")])) is None, True)
        eq("app/ready-idle", m.ready_instance(state([inst]))["id"], "1")
        eq("app/resident-loading",
           m.resident_instance(state([{"id": "2", "status": "loading",
                                       "phase": "loading", "model": "a"}]))["id"], "2")
        eq("app/resident-none-when-idle-stopped",
           m.resident_instance(state([dict(inst, phase="unloaded")])) is None, True)
        eq("app/serving-base", m.serving_base("http://127.0.0.1:47831", inst),
           "http://127.0.0.1:18501/v1")
        eq("app/serving-base-no-port", m.serving_base("http://127.0.0.1:47831",
                                                        {"id": "1"}), "")
        eq("app/matches-by-model", m._matches({"model": "A"}, "a"), True)
        eq("app/matches-by-api-id", m._matches({"apiModelId": "b"}, "b"), True)
        eq("app/mismatch", m._matches({"model": "a"}, "b"), False)
        eq("app/installed-ids", m.installed_ids(state(installed=("x", "y"))), ["x", "y"])
        eq("app/installed-ids-missing", m.installed_ids({}), [])

        # -- the safety property: no token means NO probe at all -------------
        probed: list[int] = []
        m.host_root = lambda *a, **k: (probed.append(1), "")[1]
        m.read_api_token = lambda: ""
        _base, phase, _detail = m.gui_load("a")
        eq("app/no-token-is-off", phase, m.OFF)
        eq("app/no-token-does-not-probe", probed, [])
        eq("app/no-token-unload", m.gui_unload("a"), (False, ""))
        eq("app/no-token-ready", m.gui_ready("a", timeout=0.5), "")

        # -- gui_load -------------------------------------------------------
        m.read_api_token = lambda: "tok"
        m.host_root = lambda *a, **k: "http://127.0.0.1:47831"
        posted: list[tuple] = []
        m.load_model = lambda root, token, model, timeout=0: (
            posted.append((root, token, model)), (202, {}))[1]

        # Already resident: report it, submit no job.
        m.app_state = lambda root, timeout=0: state([dict(inst, port=18502)])
        base, phase, _d = m.gui_load("a", wait_s=1.0, poll_s=0.5)
        eq("app/already-ready", phase, m.READY)
        eq("app/already-ready-base", base, "http://127.0.0.1:18502/v1")
        eq("app/already-ready-no-job", posted, [])

        # Not installed: refused up front, so the app never gets a doomed job.
        m.app_state = lambda root, timeout=0: state([], installed=("other",))
        _base, phase, detail = m.gui_load("a", wait_s=1.0, poll_s=0.5)
        eq("app/not-installed-refused", phase, m.FAILED)
        check("app/not-installed-detail", "not installed" in detail, detail)
        eq("app/not-installed-no-job", posted, [])

        # Job accepted, then the instance appears.
        posted.clear()
        calls = {"n": 0}

        def becomes_ready(root, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                return state([], installed=("a",))
            return state([dict(inst, port=18503)])

        m.app_state = becomes_ready
        base, phase, _d = m.gui_load("a", wait_s=2.0, poll_s=0.5)
        eq("app/job-then-ready", phase, m.READY)
        eq("app/job-submitted", posted,
           [("http://127.0.0.1:47831", "tok", "a")])
        eq("app/job-ready-base", base, "http://127.0.0.1:18503/v1")

        # A job that errors is reported with the app's own words.
        posted.clear()

        def job_errors(root, timeout=0):
            calls["n"] += 1
            if calls["n"] % 2 == 1:
                return state([], installed=("a",))
            return state([], installed=("a",),
                         jobs=[{"id": "j9", "state": "error",
                                "error": "not enough VRAM"}])

        m.app_state = job_errors
        _base, phase, detail = m.gui_load("a", wait_s=2.0, poll_s=0.5)
        eq("app/job-error-is-failed", phase, m.FAILED)
        check("app/job-error-detail", "VRAM" in detail, detail)

        # Still starting when the window closes: LOADING, not a failure.
        m.app_state = lambda root, timeout=0: state([], installed=("a",))
        _base, phase, _d = m.gui_load("a", wait_s=1.0, poll_s=0.5)
        eq("app/never-ready-is-loading", phase, m.LOADING)
        check("app/loading-slept", bool(clock.sleeps), str(clock.sleeps))

        # gui_ready waits for the app's instance instead of port-scanning.
        m.app_state = lambda root, timeout=0: state([dict(inst, port=18504)])
        eq("app/gui-ready", m.gui_ready("a", timeout=1.0, poll_s=0.5),
           "http://127.0.0.1:18504/v1")
        m.app_state = lambda root, timeout=0: state([])
        eq("app/gui-ready-none", m.gui_ready("a", timeout=0.5, poll_s=0.25), "")

        # -- gui_serving / gui_unload ---------------------------------------
        m.app_state = lambda root, timeout=0: state(
            [dict(inst, id="9", port=18505)])
        eq("app/serving", m.gui_serving(), ("http://127.0.0.1:18505/v1", "a"))
        m.app_state = lambda root, timeout=0: state([])
        eq("app/serving-empty", m.gui_serving(), ("", ""))

        un: list[tuple] = []
        m.unload_instance = lambda root, token, iid, timeout=0: (
            un.append((root, iid)), (200, {}))[1]
        m.app_state = lambda root, timeout=0: state(
            [{"id": "7", "status": "ready", "phase": "idle", "model": "a",
              "port": 18500}])
        eq("app/unload-ok", m.gui_unload("a"), (True, ""))
        eq("app/unload-target", un, [("http://127.0.0.1:47831", "7")])
        # Nothing resident, and an idle-stopped record: not applicable, so the
        # caller falls back to the engine's own route.
        m.app_state = lambda root, timeout=0: state([])
        eq("app/unload-nothing-resident", m.gui_unload("a"), (False, ""))
        m.app_state = lambda root, timeout=0: state(
            [dict(inst, id="8", phase="unloaded")])
        eq("app/unload-idle-not-resident", m.gui_unload("a"), (False, ""))
        m.unload_instance = lambda root, token, iid, timeout=0: (409, {"error": "busy"})
        m.app_state = lambda root, timeout=0: state(
            [{"id": "7", "status": "ready", "phase": "idle", "model": "a",
              "port": 18500}])
        _ok, detail = m.gui_unload("a")
        eq("app/unload-refused", _ok, False)
        check("app/unload-refused-detail", "busy" in detail, detail)

        # -- the token really rides on the write (strict-mode guard, rule 4) --
        import urllib.error as _ue
        import urllib.request as _ur
        seen: list[tuple] = []

        class _Resp:
            def __init__(self, body: bytes) -> None:
                self._b = body

            def read(self) -> bytes:
                return self._b

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, *a) -> bool:
                return False

        def _urlopen(req, timeout=0):
            seen.append((req.full_url, dict(req.headers), req.data))
            return _Resp(b'{"ok":true}')

        m.urllib = types.SimpleNamespace(
            request=types.SimpleNamespace(Request=_ur.Request, urlopen=_urlopen),
            error=_ue)
        m.load_model = real_load_model
        m.unload_instance = real_unload_instance
        code, _body = m.load_model("http://127.0.0.1:47831", "sekret", "a")
        eq("app/post-code", code, 200)
        eq("app/post-url", seen[0][0],
           "http://127.0.0.1:47831/api/native/operations")
        headers = {k.lower(): v for k, v in seen[0][1].items()}
        eq("app/post-token-header", headers.get("x-strata-token"), "sekret")
        eq("app/post-payload", json.loads(seen[0][2].decode()),
           {"kind": "load", "args": {"model": "a"}})
        code, _body = m.unload_instance("http://127.0.0.1:47831", "sekret", "7")
        eq("app/unload-url", seen[-1][0],
           "http://127.0.0.1:47831/api/native/instances/7/unload")
        eq("app/unload-code", code, 200)
    finally:
        for n, v in saved.items():
            setattr(m, n, v)


def test_gui_owned_load_agent() -> None:
    """A running, opted-in Strata app is the launcher: the model loads THROUGH it.

    The packaged GUI cannot list a server it did not start (its ``/api/native``
    ``external`` is hard-coded null), so a headless start here would both hide the
    model from the GUI and squat one of the app's ``app-N`` profile slots.
    """
    keys = ("_launcher", "_settings", "_health", "_publish_runtime", "_strata_home",
            "_discover_profile", "_desktop_app_pid", "_adopt_endpoint",
            "_register_gui_connection", "GUI_LOAD_WAIT_S", "HEALTH_DEADLINE_S",
            "START_BACKOFF_S")
    saved = {k: getattr(agent, k) for k in keys}
    spawned: list[str] = []
    adopted: list[str] = []
    published: list[dict] = []
    fake_launcher = types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: False,
        spawn_runtime_start=lambda home, profile, wait_s=300, log_path=None: (
            spawned.append(profile), (True, ""))[1],
        run_cli_json=lambda *a, **k: (True, {}),
        read_tail=lambda path=None, max_chars=240: "",
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))
    agent._launcher = lambda: fake_launcher
    agent._strata_home = lambda: Path("C:/fake/Strata")
    agent._discover_profile = lambda home=None, model="": "hermes"
    agent._settings = lambda: {"provider": "strata",
                               "base_url": "http://127.0.0.1:18500", "model": ""}
    agent._health = lambda *a, **k: None
    agent._publish_runtime = lambda **fields: published.append(fields)
    agent._desktop_app_pid = lambda: 4242
    agent._adopt_endpoint = lambda found, provider: (adopted.append(found), found)[1]
    agent._register_gui_connection = lambda *a, **k: None
    agent.GUI_LOAD_WAIT_S = 0.0
    agent.HEALTH_DEADLINE_S = 0.3
    # The FAILED case below arms the start backoff; the OFF case must still be able to
    # reach the headless spawn in the same test run.
    agent.START_BACKOFF_S = 0.0
    agent._LAST_FAILED_START = 0.0
    agent._BOUND_UNHEALTHY_UNTIL = 0.0
    try:
        # READY: adopt the port the app's instance names; never spawn headless.
        FAKE_APP.arm(FAKE_APP.READY, base="http://127.0.0.1:18501/v1")
        eq("gui-load/adopts-app-port",
           agent._ensure_running("http://127.0.0.1:18500/v1", "k", model="m"),
           "http://127.0.0.1:18501/v1")
        eq("gui-load/no-headless-spawn", spawned, [])
        eq("gui-load/asked-for-model", FAKE_APP.load_calls, ["m"])
        check("gui-load/published-up",
              any(p.get("server_up") for p in published), str(published))

        # LOADING: the app took the job -- do NOT put a second engine beside it.
        spawned.clear()
        FAKE_APP.load_calls.clear()
        FAKE_APP.arm(FAKE_APP.LOADING)
        check("gui-load/loading-returns-none",
              agent._ensure_running("http://127.0.0.1:18500/v1", "k",
                                    model="m") is None)
        eq("gui-load/loading-no-headless", spawned, [])

        # FAILED: the app is the launcher and it said no -- no invisible fallback.
        spawned.clear()
        published.clear()
        FAKE_APP.arm(FAKE_APP.FAILED, detail="m is not installed in Strata")
        check("gui-load/failed-returns-none",
              agent._ensure_running("http://127.0.0.1:18500/v1", "k",
                                    model="m") is None)
        eq("gui-load/failed-no-headless", spawned, [])
        check("gui-load/failed-reports-reason",
              any("not installed" in str(p.get("last_start_error")) for p in published),
              str(published))

        # OFF (app closed): the headless fallback still works.
        spawned.clear()
        FAKE_APP.load_calls.clear()
        FAKE_APP.arm(FAKE_APP.OFF)
        agent._desktop_app_pid = lambda: 0
        out = agent._ensure_running("http://127.0.0.1:18500/v1", "k", model="m")
        check("gui-load/off-falls-back", out is None, str(out))
        eq("gui-load/off-spawned-headless", spawned, ["hermes"])

        # The user loaded it in the GUI themselves, on a port the engine scan does not
        # cover: adopt that instance instead of starting a second engine beside it.
        spawned.clear()
        FAKE_APP.load_calls.clear()
        FAKE_APP.serving = ("http://127.0.0.1:18507/v1", "m")
        agent._desktop_app_pid = lambda: 4242
        eq("gui-load/adopts-gui-instance",
           agent._ensure_running("http://127.0.0.1:18500/v1", "k", model="m"),
           "http://127.0.0.1:18507/v1")
        eq("gui-load/adopt-spawns-nothing", spawned, [])
        eq("gui-load/adopt-loads-nothing", FAKE_APP.load_calls, [])

        # A GUI instance serving a DIFFERENT model is not adoptable: the picked model
        # has to be loaded, so this falls through to the GUI load path.
        spawned.clear()
        FAKE_APP.load_calls.clear()
        FAKE_APP.serving = ("http://127.0.0.1:18507/v1", "other-model")
        FAKE_APP.arm(FAKE_APP.OFF)
        check("gui-load/mismatch-not-adopted",
              agent._ensure_running("http://127.0.0.1:18500/v1", "k",
                                    model="m") is None)
        # App running but not opted in: warn, then the headless fallback still serves
        # the turn -- it just cannot be seen by the GUI.
        eq("gui-load/mismatch-falls-back-headless", spawned, ["hermes"])

        # A closed app must cost nothing: no probe at all.
        FAKE_APP.serving = ("http://127.0.0.1:18507/v1", "m")
        agent._desktop_app_pid = lambda: 0
        agent._strata_home = lambda: Path("C:/fake/Strata")
        probed: list[str] = []
        real_serving = FAKE_APP.gui_serving
        FAKE_APP.gui_serving = lambda: (probed.append("x"), real_serving())[1]
        agent._ensure_running("http://127.0.0.1:18500/v1", "k", model="m")
        eq("gui-load/closed-app-no-probe", probed, [])
        FAKE_APP.gui_serving = real_serving
    finally:
        for k, v in saved.items():
            setattr(agent, k, v)


def test_dashboard_load_worker_gui_owned() -> None:
    """The chip's Load commands a running Strata app instead of going headless."""
    try:
        import fastapi  # noqa: F401
        import pydantic  # noqa: F401
    except Exception:
        CHECKS.append("dash/load-worker-gui")
        FAILURES.append("dash/load-worker-gui — fastapi/pydantic unavailable")
        return
    api = load("strata_plugin_api_gui_under_test", "dashboard/plugin_api.py")
    spawned: list[str] = []
    posted: list[str] = []
    api._settings = lambda: {"provider": "strata",
                             "base_url": "http://127.0.0.1:18500/v1", "key_env": "K",
                             "autostart": True, "sync_models": True,
                             "profile": "", "strata_home": ""}
    api._api_key = lambda *_: "k"
    api._live_root = lambda root, key, strict=False: None
    api._wait_live_root = lambda root, key, deadline, strict=False: ""
    api._provider_block = lambda: {"model": "m"}
    api._desktop_app_pid = lambda fresh=False: 4242
    api._served_state = lambda root, key: (True, "m", 262144, {})
    api._post_json = lambda url, key, payload, timeout: (
        posted.append(url), (200, {}))[1]
    api._launcher = lambda: types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: False,
        find_home=lambda explicit="": Path("C:/fake/Strata"),
        spawn_runtime_start=lambda home, profile, wait_s=300, log_path=None: (
            spawned.append(profile), (True, ""))[1],
        read_tail=lambda path=None, max_chars=240: "",
        register_gui_connection=lambda *a, **k: True,
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))
    api._WORKER_IN_FLIGHT = False
    api._BUSY.update({"loading": False, "phase": "", "target": "", "error": "",
                      "since": 0.0, "warning": ""})
    try:
        # READY: verify residency on the app's own port; no headless spawn and no
        # second ``/v1/load`` beside the one the app is already running.
        FAKE_APP.arm(FAKE_APP.READY, base="http://127.0.0.1:18501/v1")
        api._load_worker("http://127.0.0.1:18500", "k", "m", True)
        eq("gui-dash/no-headless-spawn", spawned, [])
        eq("gui-dash/no-second-load-post", posted, [])
        eq("gui-dash/done", api._BUSY["phase"], "done")
        eq("gui-dash/target", api._BUSY["target"], "m")

        # LOADING: wait for the app's instance, still no second engine.
        spawned.clear()
        FAKE_APP.load_calls.clear()
        FAKE_APP.arm(FAKE_APP.LOADING, base="http://127.0.0.1:18502/v1")
        api._load_worker("http://127.0.0.1:18500", "k", "m", True)
        eq("gui-dash/loading-no-spawn", spawned, [])
        eq("gui-dash/loading-asked-app", FAKE_APP.ready_calls, ["m"])
        eq("gui-dash/loading-done", api._BUSY["phase"], "done")

        # FAILED: report it; do not fall back to an invisible headless start.
        spawned.clear()
        FAKE_APP.arm(FAKE_APP.FAILED, detail="m is not installed in Strata")
        api._load_worker("http://127.0.0.1:18500", "k", "m", True)
        eq("gui-dash/failed-no-spawn", spawned, [])
        eq("gui-dash/failed-phase", api._BUSY["phase"], "error")
        check("gui-dash/failed-detail",
              "not installed" in str(api._BUSY["error"]), str(api._BUSY["error"]))
    finally:
        api._WORKER_IN_FLIGHT = False


def test_package() -> None:
    import yaml

    manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    eq("pkg/name", manifest["name"], "strata-lifecycle")
    eq("pkg/no-pip-deps", manifest.get("pip_dependencies"), [])
    declared = set(manifest.get("provides_hooks") or [])

    registered: list[str] = []

    class Ctx:
        def register_hook(self, name, fn):
            registered.append(name)

    agent._LOAD_SYNC_DONE.set()          # do not let register() spawn the probe thread
    agent.register(Ctx())
    eq("pkg/hooks-declared", declared, set(registered))
    eq("pkg/hook-count", len(registered), 2)

    dash = json.loads((PLUGIN_DIR / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
    eq("pkg/manifest-version", dash["version"], manifest["version"])
    check("pkg/manifest-api-file", (PLUGIN_DIR / "dashboard" / dash["api"]).is_file())
    check("pkg/chip-file", (PLUGIN_DIR / "desktop" / "plugin.js").is_file())
    eq("pkg/tab-hidden", (dash.get("tab") or {}).get("hidden"), True)


def test_foreign_occupant_gate() -> None:
    """8080 answered by Basalt (service != strata) is not a Strata mid-boot.

    The bound-unhealthy gate must not wait on it: the plugin falls straight
    through to the headless ``runtime start`` and arms no backoff.
    """
    original_launcher = agent._launcher
    original_json_get = agent._json_get
    original_health = agent._health
    original_settings = agent._settings
    original_home = agent._strata_home
    original_profile = agent._discover_profile
    original_publish = agent._publish_runtime
    spawned: list[str] = []
    fake_launcher = types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: port == 8080,
        spawn_runtime_start=lambda home, profile, wait_s=300, log_path=None: (
            spawned.append(profile), (True, ""))[1],
        run_cli_json=lambda *a, **k: (True, {}),
        read_tail=lambda path=None, max_chars=240: "",
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))
    agent._launcher = lambda: fake_launcher
    agent._json_get = lambda url, key, timeout: {"service": "basalt", "loaded": True}
    agent._health = lambda *a, **k: None
    agent._settings = lambda: {"provider": "strata",
                               "base_url": "http://127.0.0.1:8080/v1", "model": "m1"}
    agent._strata_home = lambda: Path("C:/fake/Strata")
    agent._discover_profile = lambda home=None, model="": "hermes"
    agent._publish_runtime = lambda **fields: None
    agent._LAST_FAILED_START = 0.0
    agent._BOUND_UNHEALTHY_UNTIL = 0.0
    agent.HEALTH_DEADLINE_S = 0.3
    agent.START_BACKOFF_S = 0.0
    try:
        out = agent._ensure_running("http://127.0.0.1:8080/v1", "k", model="m1")
        check("foreign-occupant/starts-headless", spawned == ["hermes"], str(spawned))
        check("foreign-occupant/no-bound-backoff", agent._BOUND_UNHEALTHY_UNTIL == 0.0,
              str(agent._BOUND_UNHEALTHY_UNTIL))
        check("foreign-occupant/returns-none", out is None, str(out))
        # The removed app-*spawn* path stays gone: ``_APP`` is now the host-API client
        # cache (it commands a GUI that is ALREADY running), never a spawner.
        check("foreign-occupant/no-app-spawn-path",
              not hasattr(agent, "_start_via_app")
              and not hasattr(agent, "spawn_desktop_app")
              and not hasattr(launch, "spawn_desktop_app")
              and not hasattr(launch, "spawn_host"))
    finally:
        (agent._launcher, agent._json_get, agent._health, agent._settings,
         agent._strata_home, agent._discover_profile, agent._publish_runtime) = (
            original_launcher, original_json_get, original_health, original_settings,
            original_home, original_profile, original_publish)
        agent.HEALTH_DEADLINE_S = 14.0
        agent.START_BACKOFF_S = 120.0
        agent._LAST_FAILED_START = 0.0
        agent._BOUND_UNHEALTHY_UNTIL = 0.0


def test_gui_connection_registration() -> None:
    """The background runtime is registered as a GUI API connection, idempotently."""
    launcher = load("strata_launch_gui_conn_under_test", "strata_launch.py")
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "model-providers.json"
        p.write_text(json.dumps([{
            "id": "other", "kind": "custom", "provider": None, "name": "Mine",
            "baseUrl": "http://127.0.0.1:9000/v1", "protocol": "openai-chat",
            "apiKey": "***", "models": [{"id": "x"}],
        }]), encoding="utf-8")
        ok = launcher.register_gui_connection("http://127.0.0.1:18500", "secret",
                                              "glimmer-gsq-rco-chips-iq3_s", 262144, path=p)
        eq("gui-conn/registered", ok, True)
        rows = json.loads(p.read_text(encoding="utf-8"))
        eq("gui-conn/kept-other", [r["id"] for r in rows if r["id"] == "other"], ["other"])
        ours = [r for r in rows if r["id"] == launcher.GUI_CONNECTION_ID]
        eq("gui-conn/one-entry", len(ours), 1)
        eq("gui-conn/url", ours[0]["baseUrl"], "http://127.0.0.1:18500/v1")
        eq("gui-conn/protocol", ours[0]["protocol"], "openai-chat")
        eq("gui-conn/model", ours[0]["models"][0]["id"], "glimmer-gsq-rco-chips-iq3_s")
        eq("gui-conn/context", ours[0]["models"][0]["contextMax"], 262144)
        before = p.stat().st_mtime_ns
        ok2 = launcher.register_gui_connection("http://127.0.0.1:18500/v1", "secret",
                                               "glimmer-gsq-rco-chips-iq3_s", 262144, path=p)
        eq("gui-conn/idempotent", ok2, True)
        eq("gui-conn/no-rewrite", p.stat().st_mtime_ns, before)
        eq("gui-conn/still-two", len(json.loads(p.read_text(encoding="utf-8"))), 2)
        bad = Path(tmp) / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        eq("gui-conn/bad-refused", launcher.register_gui_connection(
            "http://127.0.0.1:18500", "secret", "m", path=bad), False)
        eq("gui-conn/bad-untouched", bad.read_text(encoding="utf-8"), "{not json")


def test_idle_engine_wrong_model_is_not_adopted() -> None:
    """An idle engine pinned to the old model is not adoptable: the picked model wins.

    ``/health`` reports ``svc.model`` whether or not the weights are resident, so a
    stale endpoint would answer the turn with 404 model_not_found instead of serving
    the picked model. The plugin must fall straight through to the headless start for
    the picked model, and must not arm the bound-but-unhealthy backoff (the port is
    answering Strata -- it simply serves the wrong model).
    """
    original_launcher = agent._launcher
    original_settings = agent._settings
    original_health = agent._health
    original_profile = agent._discover_profile
    original_publish = agent._publish_runtime
    original_home = agent._strata_home
    spawned: list[str] = []
    discovered: list[str] = []
    fake_launcher = types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: port == 18500,
        spawn_runtime_start=lambda home, profile, wait_s=300, log_path=None: (
            spawned.append(profile), (True, ""))[1],
        run_cli_json=lambda *a, **k: (True, {}),
        read_tail=lambda path=None, max_chars=240: "",
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))

    def discover(home=None, model=""):
        discovered.append(model)
        return "hermes"

    agent._launcher = lambda: fake_launcher
    agent._strata_home = lambda: Path("C:/fake/Strata")
    agent._discover_profile = discover
    agent._settings = lambda: {"provider": "strata",
                               "base_url": "http://127.0.0.1:18500"}
    # The engine answers /health with the OLD model, but nothing is resident.
    agent._health = lambda root, key, timeout=0: (
        {"service": "strata", "model": "old-model", "loaded": False}
        if ":18500" in root else None)
    agent._publish_runtime = lambda **fields: None
    agent.HEALTH_DEADLINE_S = 0.3
    agent.START_BACKOFF_S = 0.0
    agent._LAST_FAILED_START = 0.0
    agent._BOUND_UNHEALTHY_UNTIL = 0.0
    try:
        out = agent._ensure_running("http://127.0.0.1:18500/v1", "k",
                                    model="picked-model")
        eq("stale-idle/discovered-picked-model", discovered, ["picked-model"])
        eq("stale-idle/starts-headless", spawned, ["hermes"])
        check("stale-idle/does-not-adopt-idle-engine", out is None, str(out))
        check("stale-idle/no-bound-backoff", agent._BOUND_UNHEALTHY_UNTIL == 0.0,
              str(agent._BOUND_UNHEALTHY_UNTIL))
    finally:
        (agent._launcher, agent._settings, agent._health, agent._discover_profile,
         agent._publish_runtime, agent._strata_home) = (
            original_launcher, original_settings, original_health, original_profile,
            original_publish, original_home)
        agent.HEALTH_DEADLINE_S = 14.0
        agent.START_BACKOFF_S = 120.0
        agent._LAST_FAILED_START = 0.0
        agent._BOUND_UNHEALTHY_UNTIL = 0.0


def test_dashboard_webui_autostart() -> None:
    """Opening the web UI starts the engine (never a model) when nothing is up.

    The pane's "Show Strata web UI" button mounts the frame, which fetches
    /webui; with the engine down that fetch must spawn a headless
    ``runtime start`` and serve the index once it answers -- and must never
    POST /v1/load, since the web UI is served by the engine root itself.
    """
    try:
        import fastapi  # noqa: F401
        import pydantic  # noqa: F401
    except Exception:
        CHECKS.append("webui-autostart/import")
        FAILURES.append("webui-autostart/import — fastapi/pydantic unavailable")
        return
    api = load("strata_plugin_api_webui_test", "dashboard/plugin_api.py")
    spawned: list[str] = []
    posts: list[str] = []
    state: dict = {"healthy": set()}

    def spawn(home, profile, log_path=None):
        spawned.append(profile)
        state["healthy"].add("18500")
        return True, ""

    api._settings = lambda: {"provider": "strata",
                             "base_url": "http://127.0.0.1:18500/v1", "key_env": "K",
                             "autostart": True, "sync_models": True,
                             "profile": "", "strata_home": ""}
    api._api_key = lambda *_: "k"
    api._dashboard_profile = lambda home, settings: "hermes"
    api._launcher = lambda: types.SimpleNamespace(
        port_open=lambda host, port, timeout=0: str(port) in state["healthy"],
        find_home=lambda explicit="": Path("C:/fake/Strata"),
        spawn_runtime_start=spawn,
        PORT_CANDIDATES=(18500, 18501, 18502, 8080, 8081))
    api._health = lambda root, key, timeout=0: (
        {"service": "strata", "loaded": False, "model": "m"}
        if ":18500" in root and "18500" in state["healthy"] else None)
    api._gui_live_root = lambda: None
    api._post_json = lambda url, key, payload, timeout: (posts.append(url), (200, {}))[1]
    api._get_html = lambda url, timeout=5.0: (
        "<html><head><title>Strata</title></head><body>ui</body></html>"
        if ":18500" in url and "18500" in state["healthy"] else None)

    out = api.webui()
    eq("webui-autostart/spawns-headless", spawned, ["hermes"])
    eq("webui-autostart/serves-index", out.get("ok"), True)
    check("webui-autostart/base-injected",
          '<base href="http://127.0.0.1:18500/">' in out.get("html", ""))
    eq("webui-autostart/no-model-load", posts, [])

    # Already up: no second spawn.
    api.webui()
    eq("webui-autostart/up-no-respawn", spawned, ["hermes"])


def main() -> int:
    for fn in (test_urls, test_matching, test_endpoint_message, test_settings_helpers,
               test_catalog, test_http_parsing, test_sync, test_read_tail, test_profiles,
               test_provision, test_selection, test_adopt_endpoint, test_ensure_running,
               test_pick_starts_requested_model,
               test_classification, test_turn_hooks, test_load_sync, test_dashboard,
               test_dashboard_shared_module_fresh,
               test_headless_idle_app_host, test_dashboard_picker_watch,
               test_dashboard_load_worker_idle_app_host,
               test_dashboard_webui_autostart,
               test_package,
               test_main_model_watch, test_foreign_occupant_gate,
               test_gui_connection_registration,
               test_idle_engine_wrong_model_is_not_adopted,
               test_strata_app_unit, test_gui_owned_load_agent,
               test_dashboard_load_worker_gui_owned):
        FAKE_APP.reset()      # no armed GUI phase may leak into the next test
        try:
            fn()
        except Exception as exc:  # a crash is a failure, named
            FAILURES.append(f"{fn.__name__} raised {type(exc).__name__}: {exc}")

    total = len(CHECKS)
    failed = len(FAILURES)
    for line in FAILURES:
        print(f"FAIL  {line}")
    print(f"\n{total - failed}/{total} checks passed"
          f"{' — ' + str(failed) + ' failed' if failed else ''}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
