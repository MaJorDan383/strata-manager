/**
 * Strata lifecycle chip — desktop half.
 *
 * Status-bar chip for the local Strata runtime (OpenAI-compatible, engine on
 * 127.0.0.1:18500+). Menu: selection-box controls (Load on pick, Unload on
 * switch, idle auto-sleep, engine config — max context, parallel slots), and
 * every found model with a per-row Load / Unload action. The settings-only
 * rows (Load on pick, Unload on switch, idle) apply on click; the engine rows
 * (context, slots) stage as a draft and are committed together by one master
 * Apply / Reload button (amber pill = staged, green = applied). Engine config
 * edits the profile's run-config args and restarts the engine once, reloading
 * the resident model if there was one.
 * The status-bar button tints faint green (loaded) or yellow (loading);
 * idle and off are untinted.
 * No picker auto-load: opening a new session/chat re-sets the host's
 * selected model, so a pick-driven load fires even when the model is
 * already the main one. Loads happen only from explicit UI actions
 * (chip menu rows, pane buttons) and the Python pre_api_request hook
 * on the first real call. The web UI lives only in the right-column sidebar
 * pane (hide-only chrome, so closing it never disables the plugin), toggled
 * from the chip popup; it is also available as a full-page route and a
 * sidebar nav entry. Mirrors the peripheral-vision pane seams and the
 * basalt-lifecycle SDK seams. Detection is on open: /status probes the live
 * engine (18500+ scan, then the Strata app's own instance via /api/native),
 * so loads started from the app or the web UI show up without a
 * Hermes-initiated load.
 * Plain ESM, jsx() calls (no JSX syntax), namespace SDK import for back-compat.
 */
import * as sdk from '@hermes/plugin-sdk'
import { useEffect, useRef, useState } from 'react'
import { jsx } from 'react/jsx-runtime'

const {
  cn, Codicon, DropdownMenu, DropdownMenuContent, DropdownMenuItem,
  DropdownMenuSeparator, DropdownMenuTrigger,
  PANES_AREA, useQuery, useValue, host, atom
} = sdk

const ID = 'strata-lifecycle'
const POLL_MS = 3000
const BUSY_POLL_MS = 1000
const DOWN_POLL_MS = 2000
const NOTE = 'px-2 pb-1 text-xs text-muted-foreground'
const MENU_LABEL =
  'px-2 py-1 text-[0.6875rem] font-semibold uppercase tracking-wide text-muted-foreground'
const IDLE_PRESETS = [5, 15, 0]

// The right-sidebar pane. The registry namespaces a contribution id as
// `<pluginId>:<localId>`, so the pane registered below is reachable as
// `strata-lifecycle:strata-right`.
const PANE_ID = `${ID}:strata-right`
// On-screen visibility of that pane (`host.paneVisibility` is memoized per id,
// so this is resolved once and subscribed to normally — atom(false) for
// desktops without it).
const PANE_VISIBLE = typeof host.paneVisibility === 'function' ? host.paneVisibility(PANE_ID) : atom(false)
// Whether the pane contribution is mounted right now. The chip hides the pane
// by taking the contribution out of the host's pane area — ctx.register()
// returns that disposer, and on this desktop build it is the only "hide" a
// plugin is given. Visibility alone cannot answer "is the pane closed?"
// then: an unregistered pane is still in the persisted layout tree, so the
// host's own visibility atom can stay true for it. Both must hold for the
// pane to be on screen.
const PANE_MOUNTED = atom(false)
// Where a chip-hidden pane is remembered across reloads (ctx.storage is the
// plugin-scoped localStorage — the same persistence the app's own hidden
// strip tabs have).
const PANE_HIDDEN_KEY = 'paneHidden'

function shortModel(id) {
  if (!id) return ''
  const base = String(id).split(/[\\/]/).filter(Boolean).pop() || String(id)
  return base.replace(/\.gguf$/i, '').replace(/-GGUF$/i, '')
}

function fmtCtx(n) {
  const v = Number(n) || 0
  if (!v) return '?'
  if (v >= 1048576) return `${Math.round(v / 1048576)}M`
  if (v >= 1024) return `${Math.round(v / 1024)}K`
  return String(v)
}

function label(state) {
  if (!state || state.ok === false) return 'Strata ?'
  if (!state.server_up) return 'Strata off'
  const m = state.loaded && state.loaded[0]
  if (m) {
    // Decode speed wins while generating; otherwise show the prefill rate.
    // Suffix marks the phase: D = decoding, P = prefilling.
    const speed = typeof state.tps === 'number' && state.tps > 0
      ? ` ${Math.round(state.tps)}t/s D`
      : typeof state.prefill_tps === 'number' && state.prefill_tps > 0
        ? ` ${Math.round(state.prefill_tps)}t/s P`
        : ''
    return `Strata${speed}`
  }
  return 'Strata idle'
}

function WebUiBar({ root, onOpen, onPopToggle, popped, logTag }) {
  // The contained pane's bottom bar: a slim footer below the webview
  // (same style as the chip popups — thin borders, compact pills).
  // Pop out opens the guest URL in a detached, resizable OS window via
  // the guest's window.open (allowpopups); Pop back closes it. Open
  // launches the desktop app exe via POST /open.
  const btn = {
    fontSize: 11, padding: '2px 8px', borderRadius: 999, cursor: 'pointer',
    border: '1px solid rgba(127,127,127,0.3)', background: 'rgba(127,127,127,0.06)',
    color: 'inherit', font: 'inherit'
  }
  return jsx('div', {
    style: {
      flexShrink: 0, display: 'flex', alignItems: 'center', gap: 8,
      minHeight: 30, padding: '3px 8px', fontSize: 12,
      borderTop: '1px solid rgba(127,127,127,0.22)',
      background: 'rgba(127,127,127,0.05)'
    },
    children: [
      jsx('span', {
        key: 'dot',
        style: {
          width: 8, height: 8, borderRadius: 999, flexShrink: 0,
          background: root ? '#22c55e' : 'rgba(127,127,127,0.5)'
        }
      }),
      jsx('span', { key: 'spacer', style: { flex: 1 } }),
      onPopToggle ? jsx('button', {
        key: 'popout', type: 'button', style: btn,
        onClick: (e) => { e.stopPropagation(); e.preventDefault(); if (logTag) console.error(`[${logTag}] ${popped ? 'pop back' : 'pop out'}`); onPopToggle() },
        children: popped ? 'Pop back' : 'Pop out'
      }) : null,
      root ? jsx('button', {
        key: 'open', type: 'button', style: btn,
        onClick: (e) => { e.stopPropagation(); e.preventDefault(); if (logTag) console.error(`[${logTag}] open app`); if (onOpen) onOpen() },
        children: 'Open'
      }) : null
    ]
  })
}

function StrataFrame({ ctx, onPopHide, onPopShow }) {
  // Strata's own web UI in a <webview> — a real top-level browsing
  // context, exactly like a browser tab. A direct iframe to the engine
  // root fails: the desktop renderer runs at file://, which the
  // engine's frame-ancestors CSP rejects. A webview has no document
  // ancestor, so the framing headers don't apply. ctx.rest('/webui')
  // still runs first: it starts the headless backend and returns the
  // root URL to load. Loopback-only, no key.
  const logTag = 'strata-frame'
  const [root, setRoot] = useState('')
  const [error, setError] = useState('')
  const [popped, setPopped] = useState(false)
  const aliveRef = useRef(true)
  const guestHostRef = useRef(null)
  const frameRef = useRef(null)
  const fetchRoot = () => {
    if (typeof ctx.rest !== 'function') { setError('no ctx.rest'); return }
    setRoot(''); setError('')
    // Engine start on open can take up to the backend's 90s wait; the
    // fetch must outlast it or the pane reports an error on a healthy start.
    ctx.rest('/webui', { timeoutMs: 120000 })
      .then((r) => {
        if (!aliveRef.current) return
        if (r && r.ok && typeof r.root === 'string') setRoot(r.root)
        else setError((r && r.error) || 'Strata web UI unavailable')
      })
      .catch((e) => { if (aliveRef.current) setError((e && e.message) || 'Strata web UI unavailable') })
  }
  const openApp = () => {
    if (typeof ctx.rest !== 'function') return
    ctx.rest('/open', { method: 'POST', timeoutMs: 15000 })
      .then((r) => { if (r && r.ok === false) console.error('[strata-frame] open failed', (r && r.error) || '') })
      .catch((e) => console.error('[strata-frame] open failed', (e && e.message) || e))
  }
  useEffect(() => {
    // Create the webview imperatively: React sets props after the
    // element is inserted, but Electron reads `allowpopups` at attach
    // — a React prop lands too late and the guest's window.open stays
    // denied. Setting every attribute before appendChild makes
    // pop-out work.
    const hostEl = guestHostRef.current
    if (!hostEl || !root) return undefined
    const el = document.createElement('webview')
    el.setAttribute('src', root)
    el.setAttribute('partition', 'persist:strata')
    el.setAttribute('webpreferences', 'contextIsolation=yes,nodeIntegration=no,sandbox=yes')
    el.setAttribute('allowpopups', 'true')
    el.setAttribute('title', 'Strata')
    el.style.flex = '1'
    el.style.width = '100%'
    el.style.minHeight = '0'
    el.style.border = 'none'
    el.style.display = 'block'
    el.style.background = 'transparent'
    frameRef.current = el
    hostEl.appendChild(el)
    const done = () => {
      console.error(`[${logTag}]`, JSON.stringify({ event: 'did-finish-load', root }))
      // Open on the Monitor tab: Strata's UI is one page (no /monitor
      // route), the monitor is a tab (id="tab-btn-monitor"). Click it
      // once the view is ready; retry briefly in case scripts lag.
      const openMonitor = () => {
        try {
          const b = el.executeJavaScript(`(function(){
              var t = document.getElementById('tab-btn-monitor');
              if (t) { t.click(); return 'clicked'; }
              return 'no-tab';
            })()`)
          Promise.resolve(b).then((r) => {
            if (r === 'no-tab') window.setTimeout(() => { try { el.executeJavaScript(`(function(){ var t = document.getElementById('tab-btn-monitor'); if (t) t.click(); return 'retry'; })()`).catch(() => {}) } catch { /* guest gone */ } }, 1500)
          }).catch(() => {})
        } catch { /* guest gone */ }
      }
      window.setTimeout(openMonitor, 800)
      // The guest BrowserView latches the element's size at attach and
      // does not re-sync when the flex layout later stretches it. A
      // display toggle forces a bounds re-measure.
      window.setTimeout(() => {
        try {
          el.style.display = 'none'
          requestAnimationFrame(() => { el.style.display = '' })
        } catch (e) { console.error(`[${logTag} resize]`, ((e && e.message) || e)) }
      }, 400)
    }
    const failed = (e) => console.error(`[${logTag}]`, JSON.stringify({ event: 'did-fail-load', root, code: e && e.errorCode, desc: e && e.errorDescription }))
    el.addEventListener('did-finish-load', done)
    el.addEventListener('did-fail-load', failed)
    return () => {
      el.removeEventListener('did-finish-load', done)
      el.removeEventListener('did-fail-load', failed)
      try { el.remove() } catch { /* already detached */ }
      if (frameRef.current === el) frameRef.current = null
    }
  }, [root])
  const popToggle = () => {
    const el = frameRef.current
    if (!el || !root) { console.error(`[strata-frame] pop out skipped`, JSON.stringify({ hasEl: Boolean(el), hasRoot: Boolean(root) })); return }
    if (popped) { Promise.resolve(el.executeJavaScript(`(function(){
          var w = window.__hermesPopup;
          if (w) { try { w.close(); } catch (e) {} }
          return w ? String(w.closed) : 'none';
        })()`))
        .then((r) => console.error(`[strata-frame] pop back result`, r))
        .catch((e) => console.error(`[strata-frame] pop back failed`, ((e && e.message) || e)))
      // Popup closed: back to the sidebar — un-hide and reveal by PANE_ID.
      setPopped(false)
      if (typeof onPopShow === 'function') { onPopShow() }
      return
    }
    // The guest's window.open (allowpopups, set before attach) opens a
    // detached, resizable BrowserWindow. The embedder's `new-window`
    // event does not fire in this Electron build, so track the popup
    // from the guest: stash the proxy, give the popup its own Pop back
    // button, and poll `closed` to flip the bar back.
    // Pop out happens FIRST; hiding the pane unmounts the webview's
    // React tree, so once the popup is open, hide the pane below.
    Promise.resolve(el.executeJavaScript(`(function(){
        var w = window.open(${JSON.stringify(root)}, '_blank', 'width=1000,height=800');
        if (!w) return JSON.stringify({ opened: false });
        window.__hermesPopup = w;
        var inject = function(){
          try {
            if (w.document && w.document.getElementById && w.document.getElementById('__hermes-popback')) return;
            if (!w.document || !w.document.body) return;
            // Land on the Monitor tab, like the contained pane does.
            try { var t = w.document.getElementById('tab-btn-monitor'); if (t) t.click(); } catch (e) {}
            var b = w.document.createElement('button');
            b.id = '__hermes-popback';
            b.textContent = 'Pop back';
            b.style.cssText = 'position:fixed;top:10px;right:10px;z-index:9999;padding:4px 10px;border-radius:6px;border:1px solid rgba(127,127,127,.4);background:rgba(30,30,30,.85);color:#eee;font:12px system-ui,sans-serif;cursor:pointer;';
            b.addEventListener('click', function(){ w.close(); });
            w.document.body.appendChild(b);
          } catch (e) { /* guest not ready */ }
        };
        try {
          if (w.document && w.document.readyState === 'complete') inject();
          else w.addEventListener('load', inject);
        } catch (e) { /* ignore */ }
        return JSON.stringify({ opened: true });
      })()`))
      .then((r) => {
        console.error(`[strata-frame] pop out result`, r)
        try {
          if (!JSON.parse(r).opened) return
          setPopped(true)
          // Popup open: hide the sidebar via the visibility atom — the
          // frame stays mounted, so the closed-poll below keeps running
          // and can bring the pane back when the popup closes.
          if (typeof onPopHide === 'function') { onPopHide() }
        } catch { /* ignore */ }
      })
      .catch((e) => console.error(`[strata-frame] pop out failed`, ((e && e.message) || e)))
  }
  // While popped, poll the guest's stored proxy for `closed` so the bar
  // flips back to "Pop out" however the popup was dismissed.
  useEffect(() => {
    if (!popped) return undefined
    const el = frameRef.current
    if (!el) return undefined
    const iv = window.setInterval(() => {
      Promise.resolve(el.executeJavaScript(`(function(){
          var w = window.__hermesPopup;
          return w ? String(w.closed) : 'none';
        })()`))
        .then((r) => {
          if (r !== 'true' && r !== 'none') return
          setPopped(false)
          console.error(`[${logTag}]`, JSON.stringify({ event: 'pop back' }))
          if (typeof onPopShow === 'function') { onPopShow() }
        })
        .catch(() => {})
    }, 1000)
    return () => window.clearInterval(iv)
  }, [popped])
  useEffect(() => {
    aliveRef.current = true
    const onMsg = (e) => {
      const d = e && e.data
      if (d && d.__strata) console.error('[strata-frame]', JSON.stringify(d))
    }
    window.addEventListener('message', onMsg)
    fetchRoot()
    return () => { aliveRef.current = false; window.removeEventListener('message', onMsg) }
  }, [ctx])
  return jsx('div', {
    style: { width: '100%', height: '100%', display: 'flex', flexDirection: 'column', minHeight: 0 },
    children: [
      root
        ? jsx('div', {
            key: 'strata-guest-host',
            ref: guestHostRef,
            style: { flex: 1, width: '100%', minHeight: 0, display: 'flex', flexDirection: 'column' }
          })
        : jsx('div', {
            key: 'waiting',
            style: { flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 13, opacity: 0.7, padding: 16, textAlign: 'center' },
            children: error || 'Loading Strata web UI…'
          }),
      jsx(WebUiBar, {
        key: 'bar', root, logTag, popped,
        onOpen: openApp,
        onPopToggle: popToggle
      })
    ]
  })
}

function SelectRow({ icon, label, value, appliedValue, options, onChange, disabled, title, single, horizontal, rectangular, divider }) {
  // Pill-button row: plain <button>s (proven peripheral-vision pattern) —
  // always pass children inside the props object, never as a bare
  // third-array argument to jsx(), which the packaged Electron app silently
  // drops. Each pill stopPropagation + preventDefault so the menu stays open
  // while picking; onChange fires with the chosen value. `single` renders
  // icon + label + pills on ONE line (every current row except Context) so
  // the popup stays short. `divider` draws the faint borderTop line above
  // the row (every section except the first). `value` is the draft
  // selection, `appliedValue` the committed value: draft picks render
  // amber, applied picks green.
  const dividerStyle = divider
    ? { borderTop: '1px solid rgba(127,127,127,0.18)', marginTop: 6 }
    : {}
  const cur = String(value)
  const applied = appliedValue !== undefined ? String(appliedValue) : cur
  const pill = (o) => {
    const isDraft = String(o.value) === cur
    const isApplied = String(o.value) === applied
    const pending = isDraft && !isApplied
    return jsx('button', {
      key: String(o.value),
      type: 'button',
      'aria-pressed': isDraft,
      onClick: (e) => { e.stopPropagation(); e.preventDefault(); if (!isDraft) onChange(o.value) },
      style: {
        fontSize: 11, padding: '2px 8px', borderRadius: rectangular ? 6 : 999, cursor: 'pointer',
        border: pending ? '1px solid rgba(74,222,128,0.5)' : isApplied ? '1px solid rgba(74,222,128,0.4)' : '1px solid rgba(127,127,127,0.35)',
        background: pending ? 'rgba(74,222,128,0.16)' : isApplied ? 'rgba(74,222,128,0.08)' : 'rgba(127,127,127,0.07)',
        color: 'inherit', font: 'inherit',
        fontWeight: pending || isApplied ? 600 : 400
      },
      children: o.label
    })
  }
  const pillsChildren = [
    jsx('div', {
      key: 'pills',
      style: { display: 'flex', flexWrap: 'wrap', gap: 4 },
      children: options.map((o) => pill(o))
    })
  ]
  // Single-line mode: icon + label, then the pills flowing flush left
  // right after the label — no header row, no separate pill line, no
  // redundant current-value readout (the active pill's green state
  // carries it).
  // Horizontal mode: icon + label, then rectangular buttons in one row,
  // each sized tightly to its number (Slots). Wraps only if the row would
  // overflow the menu. Same draft/applied colouring as pills.
  if (horizontal) {
    return jsx('div', {
      title,
      style: {
        display: 'flex', alignItems: 'center', gap: 8,
        fontSize: 13,
        opacity: disabled ? 0.55 : 1, pointerEvents: disabled ? 'none' : 'auto',
        ...dividerStyle
      },
      onPointerDown: (e) => { e.stopPropagation() },
      children: [
        jsx(Codicon, { key: 'ic', name: icon, className: 'shrink-0 text-xs' }),
        jsx('span', { key: 'lb', style: { opacity: 0.85 }, children: label }),
        jsx('span', {
          key: 'pills',
          style: { display: 'flex', flexWrap: 'wrap', gap: 4 },
          children: options.map((o) => pill(o))
        })
      ]
    })
  }
  if (single) {
    return jsx('div', {
      title,
      style: {
        display: 'flex', alignItems: 'center', gap: 8,
        fontSize: 13,
        opacity: disabled ? 0.55 : 1, pointerEvents: disabled ? 'none' : 'auto',
        ...dividerStyle
      },
      onPointerDown: (e) => { e.stopPropagation() },
      children: [
        jsx(Codicon, { key: 'ic', name: icon, className: 'shrink-0 text-xs' }),
        jsx('span', { key: 'lb', style: { opacity: 0.85 }, children: label }),
        jsx('span', {
          key: 'pills',
          style: { display: 'flex', gap: 4 },
          children: options.map((o) => pill(o, false))
        })
      ]
    })
  }
  return jsx('div', {
    title,
    style: {
      fontSize: 13,
      opacity: disabled ? 0.55 : 1, pointerEvents: disabled ? 'none' : 'auto',
      ...dividerStyle
    },
    onPointerDown: (e) => { e.stopPropagation() },
    children: [
      jsx('div', {
        key: 'hd',
        style: { display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 },
        children: [
          jsx(Codicon, { key: 'ic', name: icon, className: 'shrink-0 text-xs' }),
          jsx('span', { key: 'lb', style: { opacity: 0.85 }, children: label })
        ]
      }),
      ...pillsChildren
    ]
  })
}

// Snapshot of the committed setting values, used to seed the chip's draft.
// Draft picks are staged locally (amber pills) and only committed by the
// master Apply / Reload button.
function draftFromStatus(state) {
  const d = state || {}
  const ec = d.engine_config || {}
  return {
    // Fallbacks match the render derivations exactly, so a missing value
    // seeds the draft identical to what is displayed (no phantom pending).
    ctx: String(Number(ec.max_context) || 0),
    slots: String(Number(ec.slots) || 1)
  }
}

function ToggleRow({ key: _k, icon, label, value, onChange, title, divider }) {
  // Settings-only row (Unsloth chip style): whole row is a menu item,
  // click-to-apply. The green On / muted Off capsule is the readout.
  const on = value !== false
  return jsx(DropdownMenuItem, {
    key: _k,
    title: title || label,
    style: divider ? { borderTop: '1px solid rgba(127,127,127,0.18)', marginTop: 6 } : undefined,
    onSelect: () => onChange(!on),
    children: [
      jsx(Codicon, { name: icon, className: 'mr-2 text-xs' }),
      jsx('span', { className: 'font-medium', children: label }),
      jsx('span', {
        style: {
          marginLeft: 8, padding: '2px 8px', borderRadius: 999, fontSize: 11,
          fontWeight: 600, color: on ? '#4ade80' : undefined,
          background: on ? 'rgba(74,222,128,0.12)' : 'rgba(127,127,127,0.10)',
          border: on ? '1px solid rgba(74,222,128,0.42)' : '1px solid rgba(127,127,127,0.25)'
        },
        children: on ? 'On' : 'Off'
      })
    ]
  })
}

function StrataChip({ ctx, showPane, hidePane }) {
  const [pollMs, setPollMs] = useState(POLL_MS)
  const status = useQuery({
    queryKey: [ID, 'status'],
    queryFn: () => ctx.rest('/status'),
    refetchInterval: pollMs
  })
  // On screen = mounted AND visible (see PANE_MOUNTED note above).
  const paneVisible = useValue(PANE_VISIBLE)
  const paneMounted = useValue(PANE_MOUNTED)
  const paneOpen = Boolean(paneVisible && paneMounted)
  const togglePane = () => { if (paneOpen) { if (typeof hidePane === 'function') hidePane() } else if (typeof showPane === 'function') showPane() }
  const [busyUnload, setBusyUnload] = useState(false)
  const [busyLoad, setBusyLoad] = useState(false)
  const [configBusy, setConfigBusy] = useState(false)
  const [applyBusy, setApplyBusy] = useState(false)
  const [draft, setDraft] = useState(null)
  const [notice, setNotice] = useState('')
  const timerRef = useRef(null)
  const aliveRef = useRef(true)
  const draftInitRef = useRef(false)

  useEffect(() => () => {
    aliveRef.current = false
    if (timerRef.current) clearTimeout(timerRef.current)
  }, [])

  const state = status.data || { ok: false }
  const up = Boolean(state.server_up)
  const loaded = state.loaded || []
  const model = loaded[0] || state.model || ''
  const resident = loaded.length > 0
  const busy = Boolean(busyUnload)
  const serverBusy = state.busy || {}
  const loadInFlight = Boolean(serverBusy.loading) || busyLoad
  const phase = serverBusy.phase || ''
  const wantModel = state.default_model || state.model || ''
  const idleMin = typeof state.idle_minutes === 'number' ? state.idle_minutes : 15
  const autostart = state.autostart !== false

  const ec = state.engine_config || {}
  const ctxOpts = (ec.context_options && ec.context_options.length) ? ec.context_options : [65536, 131072, 262144, 524288]
  const ctxNow = Number(ec.max_context) || 0
  const ctxOptions = ctxOpts.map((n) => ({ value: String(n), label: fmtCtx(n) }))
  const ctxDisplay = String(ctxNow)
  const slotOpts = (ec.slot_options && ec.slot_options.length) ? ec.slot_options : [1, 2, 3, 4]
  const slotsNow = Number(ec.slots) || 1
  const slotOptions = slotOpts.map((n) => ({ value: String(n), label: String(n) }))
  const slotsDisplay = String(slotsNow)
  const idleOptions = IDLE_PRESETS.map((n) => ({ value: String(n), label: n > 0 ? `${n}m` : 'off' }))
  const idleDisplay = String(idleMin)

  useEffect(() => {
    setNotice('')
  }, [status.data && status.data.model, status.data && status.data.server_up])

  // Seed the draft from the first real status; polls after that must NOT
  // reseed (an open menu keeps the user's staged picks).
  useEffect(() => {
    if (!draftInitRef.current && status.data) {
      draftInitRef.current = true
      setDraft(draftFromStatus(status.data))
    }
  }, [status.data])

  const setDraftField = (key, value) => {
    setDraft((d) => (d ? { ...d, [key]: value } : draftFromStatus(state)))
  }

  useEffect(() => {
    const d = status.data || {}
    const sb = Boolean(d.busy && d.busy.loading)
    setPollMs(sb || busyLoad ? BUSY_POLL_MS : d.server_up ? POLL_MS : DOWN_POLL_MS)
  }, [status.data, busyLoad])

  const refetchSoon = () => {
    // One chain at a time: a second action replaces the pending chain
    // instead of stacking a second set of refetches.
    if (timerRef.current) clearTimeout(timerRef.current)
    let tries = 0
    const tick = () => {
      if (!aliveRef.current) return
      tries += 1
      status.refetch()
      if (tries < 10) timerRef.current = setTimeout(tick, 700)
    }
    timerRef.current = setTimeout(tick, 700)
  }

  const unload = () => {
    setBusyUnload(true); setNotice('')
    ctx.rest('/unload', { method: 'POST', body: { model }, timeoutMs: 210000 })
      .then((r) => {
        if (!aliveRef.current) return
        if (r && r.ok === false) { setBusyUnload(false); setNotice(r.error || 'unload failed'); status.refetch(); return }
        refetchSoon()
        setTimeout(() => { if (aliveRef.current) setBusyUnload(false) }, 8000)
      })
      .catch((e) => { if (aliveRef.current) { setBusyUnload(false); setNotice((e && e.message) || 'unload failed'); status.refetch() } })
  }

  const load = (modelId) => {
    const target = String(modelId || wantModel || '').trim()
    if (!target) return
    setBusyLoad(true); setNotice('')
    ctx.rest('/load', { method: 'POST', body: { model: target }, timeoutMs: 30000 })
      .then((r) => {
        if (!aliveRef.current) return
        setBusyLoad(false)
        if (r && r.ok === false) setNotice(r.error || 'load failed')
        status.refetch()
        // No auto-open: the web UI lives in the right-sidebar pane, toggled
        // from the popup button (or the sidebar nav / full-page route).
      })
      .catch((e) => { if (aliveRef.current) { setBusyLoad(false); setNotice((e && e.message) || 'load failed'); status.refetch() } })
  }

  const setEngineConfig = (patch) => {
    if (typeof ctx.rest !== 'function') return Promise.resolve(null)
    setConfigBusy(true); setNotice('')
    // /config restarts the engine (up to 90s wait) and reloads the resident
    // model (up to 60s), so it needs a longer budget than the other routes.
    return ctx.rest('/config', { method: 'POST', body: patch, timeoutMs: 180000 })
      .then((r) => {
        if (!aliveRef.current) return r
        setConfigBusy(false)
        if (r && r.ok === false) { setNotice(r.error || 'config failed'); status.refetch(); return r }
        refetchSoon()
        return r
      })
      .catch((e) => { if (aliveRef.current) { setConfigBusy(false); setNotice((e && e.message) || 'config failed'); status.refetch() } return null })
  }

  // Engine pill picks only stage into the draft; nothing hits the engine
  // until the master Apply / Reload button commits the whole combo at once.
  const pickCtx = (v) => {
    const n = Number(v)
    if (loadInFlight || busy || configBusy || !Number.isFinite(n) || String(n) === (draft && draft.ctx)) return
    setDraftField('ctx', String(n))
  }
  const pickSlots = (v) => {
    const n = Number(v)
    if (loadInFlight || busy || configBusy || !Number.isFinite(n) || String(n) === (draft && draft.slots)) return
    setDraftField('slots', String(n))
  }
  // Settings-only rows (idle unload, Load on pick, Unload on switch) need no
  // engine reload, so they apply on click via /settings — no staging.
  const saveSetting = (patch) => {
    if (typeof ctx.rest !== 'function') return
    ctx.rest('/settings', { method: 'POST', body: patch, timeoutMs: 30000 })
      .then((r) => { if (aliveRef.current) { if (r && r.ok === false) setNotice(r.error || 'save failed'); status.refetch() } })
      .catch((e) => { if (aliveRef.current) { setNotice((e && e.message) || 'save failed'); status.refetch() } })
  }
  const pickIdle = (v) => {
    const n = Number(v)
    if (!Number.isFinite(n) || String(n) === idleDisplay) return
    saveSetting({ idle_minutes: n })
  }
  const pickToggle = (key) => (v) => {
    const b = v === 'true'
    const cur = key === 'autostart' ? autostart : state.unload_on_switch !== false
    if (cur === b) return
    saveSetting({ [key]: b })
  }

  const enginePending = Boolean(draft) && (
    draft.ctx !== ctxDisplay || draft.slots !== slotsDisplay)
  const pendingCount = (draft ? [
    draft.ctx !== ctxDisplay, draft.slots !== slotsDisplay
  ].filter(Boolean).length : 0)

  const applyAll = () => {
    if (!draft || applyBusy || loadInFlight || busy || configBusy) return
    const eng = {}
    if (draft.ctx !== ctxDisplay) { const n = Number(draft.ctx); if (Number.isFinite(n)) eng.max_context = n }
    if (draft.slots !== slotsDisplay) { const n = Number(draft.slots); if (Number.isFinite(n)) eng.slots = n }
    if (!Object.keys(eng).length) return
    setApplyBusy(true); setNotice('')
    Promise.allSettled([setEngineConfig(eng)]).then(() => {
      if (!aliveRef.current) return
      setApplyBusy(false)
      refetchSoon()
    })
  }

  const onOffOptions = [
    { value: 'true', label: 'on' },
    { value: 'false', label: 'off' }
  ]

  // No auto-load on model pick: opening a new session/chat re-sets the host's
  // selected model, so a pick-driven load fires even when the model is already
  // the main one. Loads happen only from explicit UI actions (chip menu rows,
  // pane buttons) and the Python pre_api_request hook on the first real call.

  const progressNote = loadInFlight
    ? (phase === 'loading' || phase === 'waiting-resident' ? `Loading ${shortModel(serverBusy.target || wantModel)}…`
      : phase === 'waiting' ? 'Waiting for Strata…'
      : phase === 'unloading' ? 'Freeing VRAM…'
      : 'Starting Strata…')
    : null

  // Status-bar tint: green when a model is loaded, yellow while
  // loading, no tint otherwise (idle or server off).
  const chipTint = loadInFlight || busy || configBusy
    ? { backgroundColor: 'rgba(234,179,8,0.08)', boxShadow: 'inset 0 0 0 1px rgba(234,179,8,0.35)' }
    : resident
      ? { backgroundColor: 'rgba(74,222,128,0.13)', boxShadow: 'inset 0 0 0 1px rgba(74,222,128,0.65)' }
      : null

  return jsx(DropdownMenu, {
    // Opening the menu reseeds the draft from the committed values, so
    // staged-but-unapplied picks from a previous open are discarded.
    onOpenChange: (open) => { if (open) setDraft(draftFromStatus(state)) },
    children: [
      jsx(DropdownMenuTrigger, {
        asChild: true,
        children: jsx('button', {
          type: 'button',
          style: chipTint || undefined,
          title: resident && model ? model : label(state),
          className: cn('hermes-strata-chip inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground',
            up && resident && 'hermes-strata-chip-hot', !up && 'hermes-strata-chip-off'),
          children: [
            jsx(Codicon, { name: busy || loadInFlight || configBusy ? 'sync' : up ? 'server-process' : 'server', spinning: Boolean(busy || loadInFlight || configBusy), className: 'hermes-strata-chip-icon' }),
            jsx('span', { className: 'hermes-strata-chip-label', children: label(state) })
          ]
        })
      }),
      jsx(DropdownMenuContent, {
        align: 'end',
        className: 'w-64',
        children: [
          jsx(ToggleRow, {
            key: 'autostart',
            icon: 'play',
            label: 'Load on pick',
            value: autostart,
            onChange: (next) => pickToggle('autostart')(next ? 'true' : 'false'),
            title: 'Load the engine when a Strata model is picked in the Hermes model picker. Applies immediately.'
          }),
          jsx(ToggleRow, {
            key: 'unload_on_switch',
            icon: 'debug-stop',
            label: 'Unload on switch',
            value: state.unload_on_switch !== false,
            onChange: (next) => pickToggle('unload_on_switch')(next ? 'true' : 'false'),
            divider: true,
            title: 'Unload the resident model when the session that was using it switches to another model. Applies immediately.'
          }),
          jsx(DropdownMenuSeparator, {}),
          jsx('div', { className: MENU_LABEL, children: 'Engine (apply reloads)' }),
          jsx(SelectRow, {
            key: 'slots',
            icon: 'layers',
            label: 'Slots',
            value: draft ? draft.slots : slotsDisplay,
            appliedValue: slotsDisplay,
            options: slotOptions,
            onChange: pickSlots,
            horizontal: true,
            rectangular: true,
            disabled: loadInFlight || busy || configBusy,
            title: 'Parallel request slots (--parallel). Staged — Apply & Reload edits the run config and restarts the engine.'
          }),
          ec.restart_required ? jsx('div', { className: NOTE, children: 'Saved context differs from the running engine — restart to apply.' }) : null,
          jsx(SelectRow, {
            key: 'ctx',
            icon: 'dashboard',
            label: 'Context',
            value: draft ? draft.ctx : ctxDisplay,
            appliedValue: ctxDisplay,
            options: ctxOptions,
            onChange: pickCtx,
            rectangular: true,
            divider: true,
            disabled: loadInFlight || busy || configBusy,
            title: 'Max context length for the model (--ctx). Staged — Apply & Reload edits the run config and restarts the engine.'
          }),
          jsx('div', {
            key: 'apply-row',
            style: { borderTop: '1px solid rgba(127,127,127,0.18)', marginTop: 6 },
            onPointerDown: (e) => { e.stopPropagation() },
            children: jsx('button', {
              type: 'button',
              disabled: !pendingCount || applyBusy || loadInFlight || busy || configBusy,
              onClick: (e) => { e.stopPropagation(); e.preventDefault(); applyAll() },
              style: {
                display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 6, width: '100%',
                padding: '2px 8px', borderRadius: 999, fontSize: 11, fontWeight: 600,
                cursor: pendingCount ? 'pointer' : 'default', font: 'inherit', color: 'inherit',
                border: pendingCount ? '1px solid rgba(74,222,128,0.5)' : '1px solid rgba(127,127,127,0.3)',
                background: pendingCount ? 'rgba(74,222,128,0.14)' : 'rgba(127,127,127,0.06)',
                opacity: applyBusy || loadInFlight || busy || configBusy ? 0.6 : 1
              },
              children: applyBusy ? 'Applying…'
                : enginePending ? `Apply & reload${pendingCount ? ` · ${pendingCount} pending` : ''}`
                : pendingCount ? `Apply${pendingCount ? ` · ${pendingCount} pending` : ''}`
                : 'Apply'
            })
          }),
          jsx(SelectRow, {
            key: 'idle',
            icon: 'check',
            label: 'Idle unload',
            value: idleDisplay,
            appliedValue: idleDisplay,
            options: idleOptions,
            onChange: pickIdle,
            single: true,
            rectangular: true,
            divider: true,
            title: 'Idle auto-sleep: the engine releases VRAM after this many minutes without generation. Off disables it. Applies immediately.'
          }),
          jsx(DropdownMenuSeparator, {}),
          jsx('div', { className: MENU_LABEL, children: 'Models' }),
          ...(state.models || []).map((entry) => {
            const rowResident = Boolean(entry.resident)
            const rowDisabled = loadInFlight || busy || (rowResident && !state.can_unload)
            const rowBusy = rowResident ? busy : loadInFlight
            // One line — icon, then the action word (Load / Unload /
            // Loading… / Freeing VRAM…), then the muted truncated model
            // name. No pill, no second line.
            return jsx(DropdownMenuItem, {
              key: `model-${entry.id}`,
              title: entry.id,
              disabled: rowDisabled,
              onSelect: () => { if (rowDisabled) return; if (rowResident) unload(); else load(entry.id) },
              children: [
                jsx(Codicon, {
                  name: rowBusy ? 'sync' : rowResident ? 'debug-stop' : 'play',
                  spinning: Boolean(rowBusy),
                  className: 'mr-2 text-xs'
                }),
                jsx('span', {
                  className: 'font-medium',
                  children: rowResident
                    ? (busy ? 'Freeing VRAM…' : 'Unload')
                    : (loadInFlight ? 'Loading…' : 'Load')
                }),
                jsx('span', {
                  title: entry.id,
                  className: 'ml-2 truncate text-muted-foreground',
                  children: shortModel(entry.id)
                })
              ]
            })
          }),
          !(state.models || []).length ? jsx('div', { className: NOTE, children: up ? 'No models found.' : 'Strata off — Load starts the engine.' }) : null,
          progressNote ? jsx('div', { className: NOTE, children: progressNote }) : null,
          notice ? jsx('div', { className: NOTE, children: notice }) : null,
          !notice && serverBusy.phase === 'error' && serverBusy.error ? jsx('div', { className: NOTE, children: serverBusy.error }) : null,
          !notice && serverBusy.warning ? jsx('div', { className: NOTE, children: serverBusy.warning }) : null,
          jsx('div', {
            key: 'webui-row',
            style: { borderTop: '1px solid rgba(127,127,127,0.18)', marginTop: 6 },
            onPointerDown: (e) => { e.stopPropagation() },
            children: jsx('button', {
              type: 'button',
              onClick: (e) => { e.stopPropagation(); e.preventDefault(); togglePane() },
              style: {
                display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 6, width: '100%',
                padding: '2px 8px', borderRadius: 999, fontSize: 11, fontWeight: 600,
                cursor: 'pointer', font: 'inherit', color: 'inherit',
                border: '1px solid rgba(74,222,128,0.45)',
                background: 'rgba(74,222,128,0.10)'
              },
              children: paneOpen ? 'Hide Strata web UI' : 'Show Strata web UI'
            })
          })
        ]
      })
    ]
  })
}

const CHIP_CSS = `
.hermes-strata-chip { white-space: nowrap; }
.hermes-strata-chip-icon { font-size: 12px; opacity: .7; }
.hermes-strata-chip-hot .hermes-strata-chip-icon { opacity: 1; }
.hermes-strata-chip-off .hermes-strata-chip-label { opacity: .6; }
.hermes-strata-chip-label { white-space: nowrap; max-width: 30ch; overflow: hidden; text-overflow: ellipsis; }
`

// The right-sidebar pane contribution. Hide-only chrome (`hideOnly: true`):
// the tab has no ✕ — closing a single-pane plugin's only pane calls
// setPluginEnabled(false) and takes the whole plugin (chip included) down
// with it. Hide-only is the host's own answer to that: a Hide/Show row in the
// zone menu and an auto-registered ⌘K "Toggle strip tab" command replace
// Close, and the hidden state persists across launches. Mounted through a
// disposer the chip can call (see register): hide unmounts the contribution,
// show re-registers and asks the host to reveal it.
function paneContribution(ctx, onPopHide, onPopShow) {
  return {
    id: 'strata-right',
    area: PANES_AREA,
    title: 'Strata',
    data: {
      placement: 'right',
      width: '360px',
      minWidth: '300px',
      collapsible: true,
      hideOnly: true,
      // Dock into the right-sidebar group alongside portal-overview (the same
      // mechanism the host's own panes use, e.g. the bots pane docking to
      // sessions). A group holding portal-overview + this pane renders as a
      // side-panel zone: the host draws its 48px tabstrip header with the
      // "Open in this panel" (+) and "More panel actions" (…) tools, exactly
      // like Basalt's pane. Without a dock, a lone pane lands in its own
      // zone, which gets only a Minimize button.
      dock: { pane: 'portal-overview', pos: 'center', enforce: true }
    },
    render: () => jsx(StrataFrame, { ctx, onPopHide, onPopShow })
  }
}

// Single-tab right zones only draw the host tabstrip when the zone holds
// 2+ shown panes (Basalt's zone does; a lone Strata/Unsloth pane does not),
// so a single engine pane starts under the min/max/close cluster with no
// header. The host's tabStripDefault setting ('auto'|'always'|'never',
// localStorage-backed persistent atom) decides; 'always' gives every
// single-tab zone the same 48px header Basalt's content sits below. Set it
// once at register; the atom re-reads on a storage event, so it applies
// without a reload.
function ensureTabStripDefault() {
  try {
    if (localStorage.getItem('hermes.desktop.tabStripDefault') !== 'always') {
      localStorage.setItem('hermes.desktop.tabStripDefault', 'always')
      window.dispatchEvent(new StorageEvent('storage', { key: 'hermes.desktop.tabStripDefault', newValue: 'always' }))
    }
  } catch { /* localStorage unavailable — the pane keeps its own bar */ }
}

export default {
  id: ID,
  name: 'Strata',
  defaultEnabled: true,
  register(ctx) {
    ensureTabStripDefault()
    const style = document.createElement('style')
    style.textContent = CHIP_CSS
    document.head.append(style)
    ctx.onDispose(() => style.remove())

    // The sidebar pane: mounted through a disposer the chip can call.
    // ctx.register() hands back a disposer that takes the contribution out
    // of the host's pane area; on a desktop without host.dismissPane that
    // is the one hide a plugin has, so the chip's hide is an unmount and
    // its open re-registers before revealing. A pane hidden with the chip
    // is remembered in ctx.storage; the host's own Hide row / "Toggle
    // strip tab" command do the same for a hide made in the tab menu —
    // revealPane clears both records.
    let paneOff = null
    const mountPane = () => {
      if (paneOff) return
      const off = ctx.register(paneContribution(ctx, hideForPop, showFromPop))
      paneOff = typeof off === 'function' ? off : null
      PANE_MOUNTED.set(true)
    }
    const unmountPane = () => {
      const off = paneOff
      paneOff = null
      PANE_MOUNTED.set(false)
      if (!off) return
      try {
        off()
      } catch {
        /* the host already took the contribution down */
      }
    }

    const showPane = () => {
      ctx.storage.set(PANE_HIDDEN_KEY, false)
      mountPane()
      if (typeof host.revealPane === 'function') {
        host.revealPane(PANE_ID)
      }
    }
    const hidePane = () => {
      if (typeof host.dismissPane === 'function') {
        host.dismissPane(PANE_ID)
        return
      }
      unmountPane()
      ctx.storage.set(PANE_HIDDEN_KEY, true)
    }
    // Pop-out pair: hide the sidebar without unmounting the frame (the
    // closed-poll in StrataFrame needs the webview alive), and bring it
    // back when the popup closes. showFromPop also re-mounts, in case the
    // visibility hide did unmount the contribution.
    const hideForPop = () => {
      try {
        if (PANE_VISIBLE && typeof PANE_VISIBLE.set === 'function') { PANE_VISIBLE.set(false); return }
      } catch { /* fall through to the unmount hide */ }
      hidePane()
    }
    const showFromPop = () => {
      ctx.storage.set(PANE_HIDDEN_KEY, false)
      try {
        if (PANE_VISIBLE && typeof PANE_VISIBLE.set === 'function') { PANE_VISIBLE.set(true) }
      } catch { /* revealPane below still restores it */ }
      mountPane()
      if (typeof host.revealPane === 'function') { host.revealPane(PANE_ID) }
    }

    if (ctx.storage.get(PANE_HIDDEN_KEY, false) === true) {
      // Hidden with the chip last time — stay closed until the chip opens
      // it again. The pane id is still in the persisted layout tree, so
      // re-registering restores its slot.
      PANE_MOUNTED.set(false)
    } else {
      mountPane()
    }

    ctx.register({ id: 'strata-chip', area: 'statusBar.right', order: 33, render: () => jsx(StrataChip, { ctx, showPane, hidePane }) })
    // Pop-out is a detached OS window off the right pane's "Pop out"
    // button (see StrataFrame) — no full-page route, no left rail row.
  }
}
