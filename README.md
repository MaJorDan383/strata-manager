# strata-lifecycle

Keeps Strata usable from Hermes: its served model stays in the picker, and a turn that
needs Strata starts the model instead of failing with a bare connection error.

**GUI-owned first (v1.7.0, the default):** when the Strata app is running *and* the owner
has opted it in, the load goes **through the app's own host API** —
`strata_app.py` posts `POST /api/native/operations {"kind":"load"}` to `127.0.0.1:47831`,
the same route the Models page's Load button uses. The app then starts the engine under
its own Control profile, tracks the instance, and **its GUI shows the loaded model**; its
Unload/Stop buttons stay authoritative. This plugin never launches or parks the app — it
only commands one that is already running.

The opt-in is Strata's own documented owner switch (#12310): the shell starts its host with
`STRATA_WINDOW_TOKEN`, which puts the request guard in *strict* mode, so every state change
from a non-browser peer must carry the launch's secret (`request-guard.mjs`, rule 4) —
without it an external POST answers `403 {"code":"bad-token"}`. `STRATA_API_TOKEN_FILE`
makes the host write that secret to an owner-only file for local automation; the host
writes it at start and **removes it at exit**, so the file's presence is also the signal
that the app is up *and* opted in. Point it anywhere:

```bat
setx STRATA_API_TOKEN_FILE "%LOCALAPPDATA%\Strata\api-token.txt"
```

then restart Strata once. `strata_app.token_file()` reads that variable and falls back to
that default path.

**Why this is the only kind of load the GUI can see.** Strata 0.2.47's packaged host never
lists a server it did not start: `native-control.mjs` `controlTool()` returns
`running: null`, and `refresh()` maps that to `external: status.running ?? null` — so
`/api/native` `external` is hard-coded `null` and a background server is invisible no
matter how it was started. Measured on this host with a server resident on 18500:
`{"external": null, "instances": []}`. The `model-providers.json` bridge this plugin also
writes therefore surfaces the model as an *API connection* in Settings → Models, not as a
loaded model.

**The `app-N` slots are the app's, not ours.** `loadEngine` takes the first free
`app-<slot>` and `requireFreeSlot` refuses a load while another session holds it. A
headless `runtime start` on one therefore both squats the slot the GUI needs — its Load
then answers *"Another Strata session may be using this model slot"* — and produces a
server the GUI cannot list. `_pick_profile` / `_dashboard_profile` exclude `app-*` from
headless selection; with nothing else startable the plugin provisions its own profile
rather than borrowing the GUI's.

**Headless fallback:** with the app closed (or running without the opt-in, which the chip
says out loud), the start runs `strata runtime start` for the saved profile — engine on
its run config's port, engine-level `/v1/unload`. A headless start is *not* a fallback for
a load the app **refused**: that would put up a server the GUI cannot see (and, for a
model the app does not have, a *different* model) behind a failed pick, so a refusal is
reported with the app's own words instead.

| Problem | Fix |
|---|---|
| The served model id disappears from / goes stale in the picker | Mirror the server's `/v1/models` into `providers.strata` (`models`, `model`, `context_length`) |
| A turn fails with a connection error because nothing listens | Load it through the running Strata app (GUI-visible), or `strata runtime start` when the app is closed |
| The Strata GUI does not show a model Hermes started | GUI-owned load: the app starts and tracks the instance, so its state is always its own. A packaged GUI *cannot* list a server it did not start (`external` is hard-coded `null`) |
| The GUI's own Load refuses with "another Strata session may be using this model slot" | A headless start squatted one of the app's `app-N` slots; headless selection now excludes them |
| A failed local call reads as a bare "connection refused" | `transform_api_error_classification` attaches Strata's own reason and the next step |

## What it talks to (all of it Strata's own surface)

| Route | Use |
|---|---|
| `GET /health` | liveness; `service: "strata"` is how a port is identified as Strata |
| `GET /v1/models` | the served catalog (needs the API key) |
| `GET /v1/status` | `loaded`, context, concurrency, activity |
| `POST /v1/load` | load the model into VRAM (headless path) |
| `POST /v1/unload` | free VRAM (409 while a request is running; headless path) |
| `POST /v1/chat/completions` | inference, by Hermes itself |
| `GET /api/native` | the app's state: `instances`, `external`, `installed` (app host) |
| `POST /api/native/operations` | the app's load job (`kind: "load"`) |
| `POST /api/native/instances/<id>/unload` | free the app's own instance |
| `POST /api/models/unload` | the app's general unload |

The app host API (47831) is in **strict** mode when the shell started it: `GET` is open,
but every state change from a non-browser peer must carry `x-strata-token` from
`STRATA_API_TOKEN_FILE` (`request-guard.mjs`, rule 4) — without it, `403 bad-token`.
Reads (`GET /api/native`) need no token, which is why `gui_serving()` works for status
even without the opt-in. The app writes each instance's key from `store.serving.apiKey`,
the same serving key Hermes sends, so a GUI-owned instance needs no key exchange.

`strata launch --status`, `strata profile list --output json` and `strata runtime start`
are the documented CLI calls used for discovery, cleanup and the headless fallback.
Nothing reads or writes Strata's own profile/run-config JSON: a hand-written run config
is exactly the second source of truth this plugin refuses to keep.

## Settings

All optional, under `plugins.entries.strata-lifecycle.settings`:

| Key | Default | Meaning |
|---|---|---|
| `provider` | `strata` | The `providers.<slug>` block to manage |
| `base_url` | from that block | Strata endpoint (control routes derive from its root) |
| `key_env` | from that block | Env var holding the Strata API key |
| `autostart` | `true` | Start the saved profile on demand |
| `sync_models` | `true` | Keep `models`, `model` and `context_length` in sync with the server |
| `profile` | auto | Saved Strata profile for the **headless fallback** (configured -> ours -> the only startable non-`app-*` one). The app's `app-N` slots are never chosen headlessly |
| `provision_profile` | `hermes` | Name of the profile saved from an installed run config when nothing startable exists |
| `strata_home` | auto | A non-default Strata install root |

## Headless fallback: no desktop app

The fallback needs no `strata-desktop.exe`. The plugin spawns Strata's own documented CLI,
`strata runtime start --profile <p>`, which starts the profile under a new owner host --
"a background service: it is not tied to the terminal or the process that ran this command"
(`strata_control/runtime.py`). The plugin never passes `--die-with-pid`, never launches the
app binary and never shows a window.

What that costs, stated plainly: **the packaged GUI cannot see this server.** Its
`/api/native` `external` list is hard-coded `null`, so a headless load shows up nowhere in
the app -- and if the profile chosen happens to be one of the app's `app-N` slots, the
GUI's own Load is then refused. That is why the GUI-owned path is the default and why
headless selection excludes `app-*` entirely. With the app closed the app-ownership check
reads 0 and the automatic unload is allowed too.

### It follows Strata's current model -- no profile to make

You never hand-make a profile. When the app's own profile cannot start (no run config on
disk, or the app was closed on a fresh install) the plugin binds its own profile,
`hermes` by default (`provision_profile`), to **the model Strata currently has selected**:

1. `strata models list --output json` -> installed run configs
   (`%LOCALAPPDATA%\Strata\install\strata-*.json`), filtered to files that exist.
2. Pick the selection: the id `providers.strata.model` names (what Hermes last served),
   else what the Strata app loaded last (`native-host.json -> lastLoaded.model`), else the
   first model whose components are `present`.
3. `strata profile create hermes --from-config <run config>` the first time, or
   `strata profile use-config hermes --from-config <run config>` when a different model is
   now selected. Both are documented CLI commands.
4. `strata runtime start --profile hermes` -> serves the selected model.

So switching models in Strata is picked up on the next cold start. The app's own `app-1`
profile is **never** chosen here even when it can start: those slots belong to the GUI
(see above), so a headless start on one locks the GUI out of its own Load. Only when **no
installed model exists at all** does the plugin decline, saying exactly that (`no Strata
model to start: no installed model found`).

Measured on this host with the app closed and a CLI-installed model: the spawned server
answered `/health` on **8080** 40 s after the spawn, reporting
`{"model":"qwen4-35b-a3b-compact","max_context":1048576,"loaded":true,"service":"strata"}`,
and a real `hermes chat` turn on provider `strata` answered `OK` with
`billing_base_url = http://127.0.0.1:8080/v1`.

Two consequences of that measurement, both handled:

- **The port is not 18500.** The app takes `18500+`; a headless `runtime start` serves the
  port its run config names (`8080` here). `_ensure_running` polls the candidate ports and
  repoints `providers.strata.base_url` at whatever answers (loopback only), so the next
  turn goes straight there.
- **A cold model load is slower than the hook budget.** The 14 s health wait expires while
  the engine loads, so the *first* turn after a cold start fails, the classification hook
  explains it ("Strata backend at 127.0.0.1:18500 is unreachable — the last start attempt
  failed: ..."), and the runtime keeps loading behind the turn. The next turn finds it up
  and adopts its port. The chip shows `Strata off` → `Strata <model>` when it lands.

A keyless headless server is normal (the run config has no `api_key`; the app supplies its
own). The plugin sends its `key_env` token anyway and the server ignores it when it is
keyless (`/health` says `"api_key": false`).

### Redirected environment

Some tools give child processes a different `USERPROFILE`/`LOCALAPPDATA`/`APPDATA`
(Unsloth Studio's sandbox does this on this host, measured). Strata's install lives under
`%LOCALAPPDATA%`, its profiles under `%APPDATA%\Strata\profiles` and its state under
`%USERPROFILE%\.strata`, so trusting the environment makes the CLI see an empty profile
store and no install. `strata_launch` resolves the real profile through
`SHGetKnownFolderPath(FOLDERID_Profile)` and overrides only the variables that disagree
when spawning the CLI. `find_home` also derives `Profile\AppData\Local` because
`FOLDERID_LocalAppData` returns `0x80070002` in that redirected context.

## How it hooks in

`pre_api_request` fires once per real API call. When the request targets Strata (provider
slug, or the endpoint, so a `model.provider: custom` launch pointed at Strata works too):

1. **Synchronous:** if nothing is listening, spawn
   `strata runtime start --profile <p>` (hidden, no console) and wait up to 14 s for
   `/health`. The CLI is a *background service* child: abandoning the wait does not
   cancel the start, so a cold engine keeps booting behind the turn.
2. **Background:** sync the catalog on a daemon thread — `pre_api_request` is abandoned at
   `plugins.hook_callback_timeout` (30 s default) and the picker reads config on its own
   schedule.

A probe also runs at plugin load, but only probes (and looks one port over): a plain Hermes
boot must not grab VRAM for a provider you may never select. `/health` answers the moment
the host binds while `/v1/models` lists only READY instances, so when the catalog comes back
empty (a model still loading, a swap in flight) the load-time sync re-probes — six tries,
10 s apart — and gives up only after that window, instead of leaving the picker stale until
some later turn happens to target Strata.

**Selecting a Strata model as Hermes' main model loads it right away**, without waiting for
the first turn. Hermes has no hook for a main-model assignment (the picker only writes
`config.yaml`'s `model:` block), so the long-lived Hermes process (`gateway` / `serve`) runs
a watcher: one `stat` of the config file every 1.5 s, and when the signature changes to a
selection that belongs to Strata (provider slug, or the endpoint), the watcher runs the same
start path as the hook with the selected model id — GUI-owned first, headless as fallback. The
selection present at plugin load is the baseline, so a plain Hermes boot with Strata already
selected does not grab VRAM; `autostart: false` keeps the watcher quiet as well. A pick
that arrives while the previous load is still starting is queued (latest selection wins),
and when the app already serves a different Strata model the selected one is loaded
instead of the old endpoint being adopted. A plugin
reload retires the previous load's watcher thread (Python cannot kill threads, so the new
load raises a private `_WatcherRetired` exception inside it, built from the stale thread's
own module so the old `except` still matches) and starts its own, which runs the code just
loaded.

**Reloading plugins does not remount the dashboard chip API.** `reload_gateway_plugins`
refreshes the agent half, but FastAPI routes already mounted for `/api/plugins/*` stay bound
to the module loaded when the gateway started. After editing `dashboard/plugin_api.py` (or
a shared module it imports), either POST the plugin activation endpoint
(`/api/dashboard/agent-plugins/activate`, authorized by the backend session token) or restart
the gateway. The dashboard half loads `strata_launch.py` / `strata_catalog.py` /
`strata_app.py` fresh on each import, so a remount picks up the current code instead of the
copy left in `sys.modules`. The **agent** half is different: the running gateway holds the
first copy it imported, so an edit to `__init__.py` needs a gateway restart to take effect.

## Why the picker needs the sync

A `providers.<slug>` row only live-probes `/v1/models` when it is the current provider (or
on an explicit `?refresh=1`), so a stopped Strata leaves the picker showing whatever
`models:` happened to declare. Keeping that declaration in sync makes the picker right in
every state, and `models_discovered: true` tells Hermes this mapping is its own discovered
catalog rather than a user-curated allowlist.

Two Strata-specific consequences:

- **Strata serves one model at a time**, and Hermes always requests the configured default.
  When the configured id is not in the live catalog the sync repoints `providers.strata.model`
  at the served id. Leaving it stale means every turn 404s (`model_not_found`) and Hermes
  falls back to another provider without saying so.
- **The image model is not a chat model.** An entry whose `architecture.output_modalities`
  has no `text` (Strata's image model) is filtered out of the declared list, so the picker
  cannot offer an id that 400s on `/v1/chat/completions`.

## Two things Strata requires of Hermes

**1. Reasoning effort.** Strata's engine accepts only `xhigh`, `high`, `low` and `off`;
Hermes' `agent.reasoning_effort: medium` is answered with
`400 Unexpected reasoning effort medium`. Declare the route's vocabulary and Hermes clamps
a stronger request down to the nearest supported level:

```yaml
providers:
  strata:
    models:
      qwen4-35b-a3b-balanced:
        reasoning_efforts: [low, high, xhigh]
```

**2. Context floor.** Hermes refuses any window under 64,000 tokens, and only the
`lmstudio` provider is exempt when `model.context_length` is set explicitly. Serve Strata
with at least 64K (`strata launch --context 64k`, or the app's context setting); the sync
copies the served window into `providers.strata.context_length` so Hermes sizes prompts to
it. The chip says `Window: 32K — below Hermes' 64K floor` when it is too small, rather than
letting every turn be refused for an unexplained reason.

## Statusbar chip (desktop app)

One chip in `statusBar.right`: `Strata <model>`, `Strata idle`, `Strata off`, or
`Strata ?` when its backend is unreachable. Its menu has two parts:

- **Models** — every distinct model Strata has installed (`strata models list`, cached 30 s)
  plus whatever `providers.strata` declares. Tier run configs of the same model
  (`-compact`, `-balanced`, `-ultra`) collapse into the declared row, so the one model is
  listed once, not once per tier; a different installed model still gets its own row. Each
  row carries the action for that model: the loaded model's row is **Unload** (through the
  app when the app owns the instance, so its record does not stay "ready" over freed VRAM;
  otherwise `POST /v1/unload`); every other row is **Load** (`POST /v1/load` for that id,
  which asks the running Strata app to load it and falls back to `strata runtime start`
  only when the app is closed). The working row spins, and a phase line below reports
  `Starting Strata…` → `Waiting for Strata…` → `Loading <model>…`. A row's tooltip carries
  the full model id (the row label itself is truncated to one line). There is no separate
  Load/Unload control anywhere else in the menu.

There is **no toggle** for unloading on a provider switch: it is the fixed constant
`UNLOAD_ON_SWITCH = True`, and `POST /settings` drops a stale client's `unload_on_switch`
without writing it. `autostart` is the only setting the chip writes.

Failures surface as a short line under the toggle (a refused unload, a start error with
Strata's own reason, or the "window below Hermes' 64K floor" warning), and disappear once
the state they described is gone.

The chip half is opt-in: enable it once under **Capabilities → Plugins** after a Rescan (or
an app restart). The Python half needs no such toggle, but a *running gateway* keeps the
plugin set it started with — `hermes gateway restart` (or an app restart) is what loads new
hooks into it.

## Unload on provider switch

There is no `on_model_switch` hook, but `pre_api_request` carries the active `provider`,
`turn_id` and `session_id`. The automatic unload is **session-scoped**: a session that
sent a Strata request is remembered, and only when *that* session then sends a turn on
another provider does the plugin issue a background `POST /v1/unload` (clearing the mark).
Changing the provider in another session or chat — one that never had Strata in use —
does nothing, so it cannot evict the model a different chat is still using. A turn that
*did* use Strata never unloads — otherwise the first fallback would yank the model out
from under the same turn. A call with no `session_id` never triggers an unload. While
`strata-desktop.exe` runs it owns the runtime and its model, so the automatic unload is
skipped (the app's own idle unload covers that case).

## Failing loudly

`transform_api_error_classification` explains a transport failure instead of a bare
"connection refused". It **replaces** the built-in verdict, so it declines unless the
failure is transport-level and provably ours — matched on the provider slug, on the model
id `providers.strata` declares (a named custom row reaches the transport as
`provider="custom"`), or on the endpoint appearing in the message. It returns
`reason: "timeout"`, exactly what core's transport verdict already is, so recovery
behaviour is unchanged.

## Tests

```bash
cd "$HERMES_HOME/plugins/strata-lifecycle"
python tests_regress.py          # 367 checks, exit 1 on any failure
```

Offline: stubbed config, stubbed HTTP, stubbed process spawning. It never starts, stops or
unloads a real model, so it is safe against a live install and a live gateway.

## Layout

```
strata-lifecycle/
  plugin.yaml                agent half manifest
  __init__.py                hooks: autostart, catalog sync, unload-on-switch, classification
  strata_launch.py           install discovery, CLI argv/env, hidden spawn, port probe
  strata_app.py              the running app's host API: token file, GUI-owned load/unload
  strata_catalog.py          chat-vs-image filter and served-context reader (shared)
  desktop/plugin.js          statusbar chip
  dashboard/plugin_api.py    /status, /load, /unload, /settings
  dashboard/manifest.json    api wiring; tab.hidden because the UI is the chip
  tests_regress.py           regression suite
  _runtime.json              agent -> dashboard diagnostics (created at runtime)
  _settings_override.json    dashboard -> agent settings (created at runtime; gitignored)
  _strata_start.log          the runtime-start child's output, read back for real reasons
```

## Verification (what was measured)

- Live API on `127.0.0.1:18500` with the configured key: `/health`,
  `/v1/models` (401 without the key), `/v1/load`, `/v1/unload`, and a chat completion.
- A real `hermes chat` turn on provider `strata` completed with
  `billing_base_url = http://127.0.0.1:18500/v1`.
- The catalog sync wrote `models`, `model` and `context_length` into `config.yaml` from the
  live server; the picker reports the provider with `authenticated: true`.
|- *(Historical, superseded by v1.7.0.)* Autostart once spawned `strata runtime start
  --profile app-1`, and its refusal (`cannot read run config (FileNotFoundError)`) reached
  both the turn error message and the chip's diagnostics. Headless selection now excludes
  `app-*`, so that spawn can no longer happen.
- The desktop-app guard read `strata-desktop.exe` (pid present) and skipped the automatic
  unload, as designed.
- Headless with the app closed (no `strata-desktop` process): the plugin provisioned the
  `hermes` profile from the installed run config, started `strata runtime start --profile
  hermes`, the server answered on 8080 after 40 s, the provider row was repointed to 8080,
  and a real turn answered `OK` with `billing_base_url = http://127.0.0.1:8080/v1`.
- The start child's log carried Strata's own refusal text ("cannot read run config") up
  into the turn error and the chip diagnostics.
- Second model on the same host (glimmer-gsq-rco-iq3_s: 13.4 GB IQ3_S weights, run config
  `--ctx 524288`, 16.3 GiB VRAM resident): after the `hermes` profile was pinned at
  `strata-glimmer-gsq-rco-iq3_s.json` and `strata runtime start --profile hermes` ran,
  `/health` reported `model: glimmer-gsq-rco-iq3_s, max_context: 524288` on 8080 and a real
  `hermes chat` turn on provider `strata` answered `OK` in 23.6 s (cold, system prompt
  included).

### v1.7.0 — why a headless load is invisible, and what the GUI path costs

- **The packaged GUI cannot list a server it did not start.** With an engine resident on
  `127.0.0.1:18500` answering `/health` (`loaded: true`,
  `model: glimmer-gsq-rco-chips-iq3_s`), `GET /api/native` on the running app returned
  `{"available": true, "external": null, "instances": []}`. `native-control.mjs`
  `controlTool()` returns `running: null` and `refresh()` maps that to
  `external: status.running ?? null`, so the field is hard-coded `null` in this build — no
  headless load can ever appear there. This is the measured cause of the reported symptom.
- **The shell-started host is in strict mode.** `POST /api/native/operations` without a
  token answered `403 {"code":"bad-token"}`; with the token from
  `STRATA_API_TOKEN_FILE` the same request reached operation dispatch and answered
  `400 {"error":"Choose a supported native operation."}` — i.e. authenticated. Setting
  `STRATA_API_TOKEN_FILE` at user level and restarting the app once made the host write the
  file (65 bytes), which also confirms the shell forwards the variable to its node host.
- **A GUI-owned instance needs no key exchange.** All five
  `~/.strata/data/native-instances/*.json` carry an `api_key` whose SHA-256 matches
  `store.serving.apiKey`, and that is the same key Hermes already sends — so the instance
  the app starts is reachable with the configured `STRATA_API_KEY` unchanged.
- **The headless fallback squats the GUI's own slot.** A stale `strata runtime start`
  (host pid whose parent had exited — the CLI signature, not a GUI child) held profile
  `app-1` at state `ready` on 18500 while `--profile hermes` was `stopped`, and the GUI
  still reported `instances: []`. Because `loadEngine` takes the first free `app-<slot>`
  and `requireFreeSlot` refuses while another session holds it, that record locks the GUI
  out of its own Load. Headless selection now excludes `app-*`.
- **Not verified end to end:** an actual GUI-owned load. That needs a gateway restart (the
  agent half is held by the running process) plus a real model load, which is left to the
  user rather than spent as a diagnostic.
