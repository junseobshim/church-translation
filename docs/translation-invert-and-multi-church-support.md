# Plan: Inverted Caption Relay + Multi-Church Support

Status: draft for review.

**Scope.** This plan covers the caption transport, the viewer page, and multi-church
identity. The native macOS operator app is a **separate, in-progress track** owned by
someone else — §9 defines the contract that track needs to implement, and this plan
otherwise makes no claims about the app's internals or UI.

## 1. Summary

Two changes, one dependent on the other:

1. **Invert the caption flow.** Today the operator's Mac *is* the origin: every phone
   polls `/api/latest` through a Cloudflare tunnel down to the laptop (~6 req/s per
   viewer). After this change the Mac *pushes* caption lines out to a Cloudflare
   Durable Object, and phones read from Cloudflare's edge over a WebSocket.
2. **Add multi-church support.** Each church self-serves a permanent URL at
   `<name>.example.org`, with open signup, renames, and no per-church setup work
   from RC.

Inverting is what makes (2) cheap. With no per-church tunnel UUID to point a CNAME
at, the whole thing collapses to **one wildcard DNS record** regardless of how many
churches sign up — see §11.

Net effect: `cloudflared` leaves the product entirely, and the sanctuary Mac holds
exactly two connections — one outbound push, one local ProPresenter feed.

## 2. Placeholder: domain

Everything below is settled except the domain itself.

`example.org` throughout is a **placeholder** — no domain is registered yet. Only the
*wildcard-subdomain shape* is load-bearing, so choosing a real domain is a
find-and-replace, not a redesign. Revisit this document once one is purchased.

## 3. Architecture

### Current

```
Soniox WS ─┐
Claude API ─┴─> main.py ──> in-memory window ──> HTTP :8080 ──> cloudflared tunnel
                                                                         |
                                                                         v
                                                                  Cloudflare edge
                                                                         |
                                                            phones poll /api/latest
                                                                 (~6 req/s each)
```

Every viewer request terminates on the laptop. 100 phones ≈ 600 req/s inbound.

### Target

```
Soniox WS ─┐
Claude API ─┴─> operator app ──> in-memory window ──┬──> HTTP :8080 (loopback/LAN)
                                                    │       └─> ProPresenter only
                                                    │
                                                    └──> WSS push ──> Durable Object
                                                                           │
                                                             ┌─────────────┴──────────┐
                                                        phones (WS)          waiting state
```

The Mac makes ~1 outbound request per caption line (0.3–1 req/s) instead of absorbing
~600 req/s inbound.

## 4. Component inventory

### New (this plan)

- **`relay/` — Worker + Durable Object.** One DO instance per church, addressed by
  `env.FEEDS.getByName(<name>)`. Holds the rolling caption window and the connected
  viewer sockets. Extends `DurableObject` from `"cloudflare:workers"`; sockets
  accepted with `this.ctx.acceptWebSocket()` (hibernatable — *not* `ws.accept()`),
  handlers `webSocketMessage` / `webSocketClose`, broadcast via
  `this.ctx.getWebSockets()`. ~200–400 lines.
- **`relay/` — identity endpoints.** Name claim, magic-link login, rename,
  quarantine, device secret issue/revoke.
- **Wildcard DNS + Worker route** — `*.example.org`.

### Changed (this plan)

- `static/viewer.js` — `poll()` replaced by a WebSocket client with reconnect and
  backoff. The `start` / `total` resync arithmetic (`viewer.js:838`) is **deleted**:
  the DO sends the backlog on connect, so a viewer cannot miss lines.
- `static/viewer.html` / `viewer.css` — new display parameter vocabulary (§8).

### Retired by this plan

- `cloudflared` — the binary, `tunnels.json`, `start_cloudflare_tunnel()`
  (`main.py:411`), `--tunnel` / `--no-tunnel`, the `pkill` reaping in `launcher.sh:51`
  and `launcher.sh:96`, and the stale-tunnel troubleshooting in `README.md:178`.
- `worker/` (`church-waiting-room`) — the DO knows the live state directly, so there
  is nothing to infer by probing origin health. This also disposes of the four
  hand-configured Dashboard routes its README warns about.

### Retired by the native app track (noted, not this plan's work)

`control_server.py`, `control.html`, `launcher.sh`, `Control Panel.app`, and with them
the heartbeat watchdog, `/api/goodbye`, and tab-close-as-shutdown (`ea3cad0`) — all of
which exist only because the panel is a browser tab.

## 5. Identity model

Three separate concepts. Keeping them distinct is what makes rename and failover
tractable.

- **Account** — an email address. No password. Magic-link verification only. Created
  at first name claim. Sole recovery anchor if a laptop dies.
- **Name** — the subdomain (`remnantchurch`). Owned by exactly one account. Open
  signup, first-come-first-served.
- **Device secret** — a per-device push credential, minted on magic-link login,
  stored in that Mac's Keychain. An account may hold several (sanctuary Mac, backup
  Mac). **At most one may be actively pushing at a time.**

### 5.1 Device takeover: lenient (decided)

**Exclusivity applies to caption push only — not to having the app open.** Two devices
signed into the same account may run the app simultaneously: both logged in, both
browsing settings, both using the display creator, both previewing. The one thing
exactly one device may do at a time is **push captions to the name**.

Consequences:

- The push socket opens on **Start**, never on app launch or login. A takeover prompt
  can therefore only appear when an operator actually starts a service — opening the
  app on the backup Mac to check a setting can never disturb a live one.
- A second device that is open but not pushing should show **read-only status** —
  "Sanctuary Mac is broadcasting, since 9:47" — so a backup operator can see the state
  of the service without touching it.
- "Registered" and "pushing" are different states. An account may hold many registered
  devices (§5); at most one of them is the active pusher at any moment.

Secrets are **long-lived**; login *adds* a device rather than replacing one. The
single-pusher invariant is enforced at connection time by the Durable Object, which
is single-threaded and therefore a race-free arbiter. A backup Mac registered once,
months ago, can fail over in seconds with no email round-trip — which matters,
because the moment you need failover is minutes before a service, on church WiFi.

Two mechanisms close the gaps this would otherwise leave:

1. **Confirmed takeover.** If a second device connects while another is *actively
   pushing*, the DO does not displace the incumbent automatically — the newcomer is
   told "currently broadcasting from Sanctuary Mac" and must confirm. Without this,
   someone merely opening the app on the backup Mac would silently steal the live
   feed mid-sermon. When the incumbent is closed or crashed there is no active
   socket, so the common failover case stays frictionless and the prompt appears only
   when a human decision is genuinely warranted.
2. **Devices list** in Settings — device name, last used, per-device Remove, plus
   "sign out all other devices." Revocation becomes an intentional act rather than an
   accidental side effect of logging in elsewhere.

Displacement is **visible**: the DO closes the incumbent push socket with a distinct
code (`4409 superseded`) so the displaced app can state what happened rather than
failing with a bare 401.

## 6. Name lifecycle

### Claim
1. Operator types a name. App checks availability (`GET /api/name/:name`).
2. Operator supplies email. Worker sends a magic link.
3. On verification: account created if new, name bound to it, device secret minted,
   returned once, stored in Keychain.
4. App shows `https://<name>.example.org` and a printable QR.

### Rename
1. Authenticated by the current device secret (or a fresh magic link).
2. New name checked for availability, including against quarantine.
3. **Atomic:** name rebound, new device secret minted, **all prior secrets revoked**.
   This is what guarantees a church never pushes to two URLs at once.
4. Old name enters quarantine.

### Quarantine — 7 days
- Old host **301-redirects** to the new one, so bulletins, printed QR codes, and
  ProPresenter configs keep working through the transition.
- The name **cannot be claimed by anyone else** during the hold.
- **The prior owner may revert at any point during the hold** — the quarantine record
  stores the prior owner's account ID, so revert is an authorized re-claim. This makes
  an accidental rename recoverable rather than permanent.
- After 7 days the name is released to open signup.

Rationale for the hold: without it, a church renames on Monday, another claims the old
name on Tuesday, and the first church's printed QR code now points a congregation at a
different church's sermon.

### Rotation
Rotation is rename-with-the-same-name: mint new, revoke old, atomically. Exposed as a
"Revoke and reissue" button. Needed for the mundane leak paths — a Mac sold or donated
with Keychain intact, a volunteer operator leaving, a secret caught in a screenshot.

Open signup does **not** make this unnecessary. Open signup governs who can get *a*
name; the device secret is what stops a stranger pushing arbitrary text to *your*
name — onto a sanctuary screen, mid-sermon.

## 7. Wire protocol

### Push (operator app → DO)

`WSS <name>.example.org/push`, `Authorization: Bearer <device-secret>`.

```jsonc
// on connect
{"t":"hello","source":"ko","targets":["en","es"],"device":"<id>","v":1}

// per caption line — same shape main.py already produces (main.py:254)
{"t":"line","kind":"translation","lang":"en","text":"…","src":"ko"}

// on clean stop
{"t":"bye"}
```

The DO appends to a 300-line rolling window (matching `_WEB_LINES_MAX`) and fans out
to viewers.

Server → pusher:

```jsonc
{"t":"incumbent","device":"Sanctuary Mac","since":1710000000}  // confirm to take over
{"t":"ok"}                                                      // you are live
```

### Viewer (phone → DO)

`WSS <name>.example.org/live`, no auth.

```jsonc
// server → client, immediately on connect
{"t":"state","live":true,"source":"ko","targets":["en","es"],"lines":[…]}

// server → client, per line
{"t":"line","kind":"translation","lang":"en","text":"…","src":"ko"}

// server → client, when the operator stops or the push socket drops
{"t":"state","live":false}
```

`state.live:false` replaces the entire waiting-page Worker: viewers switch to the
waiting view instantly rather than discovering it through failed polls.
`state.targets` replaces `GET /api/config` for validating a viewer's saved language
against what is actually running.

## 8. Display URL vocabulary

Legacy params (`?lang=`, `?langs=`, `?slot=`, `?hideStatus=`) are **retired**. Existing
ProPresenter configs will need re-pasting; accepted in exchange for one clean
vocabulary. Named and human-readable — no encoded blob.

| Param | Values | Meaning |
|---|---|---|
| `view` | `transcription` \| lang code \| `auto` | What this box shows |
| `slot` | `1` \| `2` | With `view=auto`, which unspoken language |
| `order` | e.g. `ko,en,es` | Priority for `auto` (replaces hardcoded `LANG_ORDER`) |
| `w`, `h` | px | Canvas size, matched to ProPresenter output |
| `box` | `x,y,w,h` | Text box rect within the canvas |
| `font` | family name | Typeface |
| `size` | px | Font size |
| `weight` | 100–900 | Font weight |
| `color` | hex | Text color |
| `bg` | hex \| `transparent` | Background |
| `lines` | int | Max visible lines |
| `align` | `left`\|`center`\|`right` | Horizontal |
| `valign` | `top`\|`middle`\|`bottom` | Vertical (captions usually grow upward) |
| `chrome` | `0`\|`1` | `0` = no spinner/status ever painted (replaces `hideStatus=1`) |

`view=auto` preserves the two-slot behaviour from `2c9d706`: each box shows one of the
two languages *not* currently being spoken, so a trilingual service covers all three
with two boxes. Making `order` a parameter is a real gain — the priority list is
currently hardcoded at `viewer.js:10`.

The in-app **display creator** that generates these URLs belongs to the native app
track. This table is the contract it targets.

## 9. Native app integration contract

What the operator app must do for this plan to work. Everything else about the app is
out of scope here.

**Credentials**
- Store the device secret in Keychain; never in a config file or the repo.
- Support re-login (magic link) minting a fresh secret, and a "revoke and reissue"
  action.

**Push client**
- Open `WSS <name>.example.org/push` **on Start, not on launch or login** — see
  §5.1. Use `Authorization: Bearer <device-secret>`.
- Send `hello` on connect, `line` per caption, `bye` on clean stop.
- Handle `incumbent` by prompting the operator to confirm takeover (§5.1).
- Handle close code `4409` as "displaced by another device", surfaced plainly.
- Reconnect with backoff; buffer lines while disconnected so a brief drop does not
  lose captions.
- While open but not pushing, show read-only live status for the name rather than
  competing for it.

**Local display server**
- Keep serving the caption page on `:8080` **while also publishing** — both run
  simultaneously. This is a change from today's either/or `--no-tunnel`.
- **Consumer is ProPresenter only.** Congregation phones, including on church WiFi,
  use the public URL. This holds the Mac at one local client.
- **Bind address is a setting**, defaulting to the safer option:
  - "ProPresenter on this Mac" → bind `127.0.0.1` *(default)*
  - "ProPresenter on another machine" → bind `0.0.0.0`
- Rationale: sub-millisecond loopback versus an edge round trip, and — the stronger
  reason — **projection survives an internet hiccup mid-service**, because it never
  leaves the machine.

Note this is not an offline mode. Soniox (`wss://stt-rt.soniox.com`) and Claude are
both cloud services; with no internet there are no captions at all.

## 10. Viewer and projection flows

**Caption viewer:** open `<name>.example.org` → waiting view if not live, auto-joins on
start → backlog arrives instantly on connect → pick view (transcription or a target
language, validated against `state.targets`) → adjust font/size, persisted to
`localStorage` under `rctranslation.viewerSettings.v1` → scroll back to re-read,
re-pin to the live edge.

Unchanged from today except that lines are pushed rather than polled, so they appear as
soon as Claude finishes them rather than up to a poll interval later.

**Projection operator:** paste display-creator URLs into ProPresenter web fills, one per
text box, pointed at localhost.

## 11. Cost and limits

| Resource | Free tier | Notes |
|---|---|---|
| DNS records | 200/zone (free zones ≥ 2024-09-01) | **Avoided entirely** — one wildcard `*.example.org`, since there is no per-church tunnel UUID to point at. The tunnel-per-church alternative capped out near 195 churches. |
| Workers requests | 100k/day | $5/mo → 10M/mo, then $0.30/M |
| Durable Objects | 100k req/day, 13k GB-s/day, SQLite backend only on free | WebSocket Hibernation keeps idle sanctuaries off the duration meter |
| Bandwidth | unmetered | — |
| TLS | free Universal SSL | Covers the apex and **first-level** subdomains, so `<name>.example.org` needs no paid certificate. |

**Names must stay flat — one level.** Universal SSL wildcards cover exactly one
subdomain level, so a two-level scheme like `live.<name>.example.org` would require
Advanced Certificate Manager (a paid add-on). Enforce single-label names at claim time.

One church's service (100 viewers, 2h) is ~100 WebSocket connections plus a few
thousand pushes — inside the free tier. Several concurrent churches move you to Workers
Paid at $5/mo. No per-church cost, and no hard church ceiling.

## 12. Security

- Push endpoint is authenticated; viewer endpoint is public and read-only.
- The relay holds **no Cloudflare API token**. With a wildcard DNS record there are no
  per-church DNS or tunnel API calls to make, which removes the account-wide-token
  blast radius the tunnel-per-church design would have required.
- Open signup needs rate limiting on name claims and magic-link sends.
- Names screened against a reserved list (`www`, `api`, `admin`, `mail`) and an
  offensive-term filter, since they sit under RC's domain.

### Pre-existing exposure worth fixing now

`control_server.py:447` binds `("", port)` — that is `0.0.0.0`, all interfaces — and
`/api/start`, `/api/stop`, `/api/shutdown` have **no authentication**. Anyone on the
church guest WiFi can currently stop a service mid-sermon at
`http://<mac-lan-ip>:9090`. This is live on `rctranslation.org` and stays live for the
duration of this project, so it is worth a one-line fix (`127.0.0.1`) now rather than
waiting for the panel to be replaced. (`main.py:366` uses the same bind, but there it
is correct — LAN viewers need it.)

## 13. Phasing

1. **Relay skeleton** — Worker + DO, push and viewer sockets, wildcard route,
   hardcoded name, no auth. Prove the transport with the existing Python app pushing
   to it.
2. **Viewer rewrite** — `viewer.js` polling → WebSocket, against the skeleton.
3. **Identity** — accounts, magic link, name claim, device secrets, rename, quarantine,
   revert, devices list.
4. **Display vocabulary** — new params in the viewer page (§8); the creator UI lands on
   the app track against that contract.
5. **Migrate RC**, then retire `cloudflared` and `worker/`.

Steps 1–2 are independently useful and reversible: they run over today's tunnel and can
be validated before any identity work begins.

### Rollout constraints

- **`rctranslation.org` is the only live deployment and stays on the existing tunnel**
  for the entire duration of this work. It is not migrated until the new path has been
  tested and judged live-ready.
- **All work happens on a feature branch.** `main` continues to describe the running
  tunnel-based system, so a Sunday service is never one `git pull` away from a
  half-finished relay.
- **Merge to `main` only after the new flow has been exercised end-to-end** — ideally
  through a full-length service on the testing host before it fronts a live one.
- Retiring `cloudflared` and `worker/` is the **last** step, after RC itself has moved.
  Until then the tunnel path must keep working unmodified.
