# Naiad — Code Review (2026-12-29)

Full review of the backend (`src/backend/naiad/`), frontend (`src/frontend/src/`)
and the container image on top of the 2026-11-20 review (see the git history of this
file). Everything clearly fixable was fixed in the same change with regression
tests; what remains below needs a decision.

Verification: pytest 516 passed, vitest 63 passed, ruff, ruff format, mypy (strict),
eslint, `tsc -b`, typegen consistency. The image was run in an isolated Docker network
against a mock Home Assistant and a Mosquitto broker: the previous image was killed
mid-run and the new one started on the same database (migration + crash recovery),
followed by API/MQTT scenarios and a headless-browser pass over the UI.

---

## Fixed in this review

### Valve safety and runs
| # | Finding | Fix |
|---|---|---|
| 1 | Cancelling the caller of `runner.stop()` cancelled the run task itself. A wind alarm clearing while its abort was closing the valve left the valve open until the next plan tick. | The run task is shielded; an abort past its threshold is no longer cancellable. |
| 2 | Clearing a retained MQTT message (empty payload) on a start topic **started the sequence**; a retained press was replayed on every reconnect. | Buttons only accept `PRESS`; retained commands are ignored. |
| 3 | Rain that started while HA was unreachable never aborted a run that kept going: only events, not the state after reconnect, were evaluated. | State differences found on reconnect are replayed to the listeners; removed entities are evicted. |
| 4 | A stop, rain abort or pause arriving while one valve was closing still opened the next one briefly. | Checked before every zone. |
| 5 | In `et0_zonal` mode an explicitly chosen duration was replaced by the deficit runtime (or the zone skipped), although the dialog promises the set duration. | Explicit durations win, also after a crash (`active_run.explicit_duration`). |
| 6 | Pausing and resuming a run lost its chosen duration: the remaining zones ran for the configured basis. | Stored in the snapshot (`resume_snapshot.explicit_duration_min`). |
| 7 | Resuming used the stored zone *index*; after editing the zone list it watered the wrong zone or nothing. | Resolved by zone id. |

### Watering decisions
| # | Finding | Fix |
|---|---|---|
| 8 | The season sensor is documented as optional, but leaving it empty meant "season off": no automatic run ever started. | Not configured = no winter pause. A configured but unreadable sensor still blocks. |
| 9 | The daily forecast peak contained yesterday's value (still shown at midnight) all day, and yesterday's peak stayed cached after midnight. | Carried-over state excluded; peaks expire at local midnight. |
| 10 | Rain during an "unavailable" gap of the rain sensor was lost for the rain credit and ET₀ balances. | Compared with the last numeric reading. |
| 11 | `nan`/`inf` in recorder history could poison maxima, credits and factors. | Non-finite states are ignored. |
| 12 | A second run within the hour used the zone balance from *before* the first and watered twice (`et0_zonal`). | Balance is recomputed after every recorded run. |
| 13 | A skipped occurrence that fired late (within its misfire grace) ran anyway. | Matching covers the grace time. |

### API, security, robustness
| # | Finding | Fix |
|---|---|---|
| 14 | Since bcrypt moved to a thread, parallel logins passed the lockout check before the first failure was counted (19 instead of 6 guesses in a burst of 30). | Attempts are counted before the check. |
| 15 | Reloading or bookmarking any `/settings/…` page showed a blank page: relative asset URLs resolved below `/settings/` and got `index.html`. | The shell's URLs are adjusted to the route depth; missing assets are a 404 (`spa.py`). |
| 16 | HTTP 500 for extreme history dates, `older_than_days` and plan dates, and for an import with an empty `ha:`/`auth:`/`mqtt:` section. | Validated → 422. |
| 17 | History rows of crashed runs stayed "running" forever and their water was missing from all totals. | Finalized on recovery with the known duration (`abort_reason: interrupted`). |
| 18 | Changing MQTT settings could block the event loop (valve timers) while paho's thread was joined; a changed discovery prefix left ghost topics. | Joined off-loop, restarts serialized, old topics cleared. |

### Frontend
| # | Finding | Fix |
|---|---|---|
| 19 | Start/pause/stop buttons on the cards could not be used by keyboard (dnd-kit swallowed Enter/Space). | Drag activator limited to the card itself. |
| 20 | Server notifications ("valve may be open", watchdog, …) were broadcast but never displayed in the app. | Shown as toasts on the dashboard. |
| 21 | An unreachable server at startup deleted the login token. | Only a 401 does. |
| 22 | Tabbing through the watering settings stored overrides of untouched values, which then masked config changes; Enter saved twice. | Only real changes are emitted, once. |
| 23 | The water estimate in the start dialog used a fixed 7.7 L/min. | Uses the zones' configured flow. |
| 24 | The dashboard's right column was cut off below ~1600 px. | Outer columns shrink first. |
| 25 | Silent failures (master switch, deleting history), clearing the reminder time produced `NaN` cron, unhelpful planner errors for an empty time. | Toasts / ignored / localized message. |

---

## Open findings — need a decision

### R-1: No live rain gate at automatic start
`run_sequence_job` gates on master, pause, wind, season, frost, cistern and the
zero factor — but not on the rain sensor's *current* state. The live rain abort
only fires on a state *change*, so a cron run that starts while it is already
raining runs to completion. Adding a `rain` skip reason is easy (new
`DecisionReason`, i18n, notification), but some rain sensors latch "on" for hours
after rain and would then suppress runs — product decision.

### R-2: Naive-UTC storage (was B-7) — now cheap to migrate
sqlmodel now ships `UTCDateTime` (aware in, aware UTC out) and reads existing
naive-UTC SQLite values back as UTC, so the migration needs **no data
migration** — only the code paths that build naive datetimes / compare with them
(`timeutil`, `_utcnow_naive`, `.replace(tzinfo=None)` sites). Recommended as a
dedicated refactor; the `NaiveDatetime` annotations are the bridge until then.

### R-3: Login throttle is global behind a reverse proxy (was B-3)
Unchanged: keyed on `request.client.host`; behind a TLS-terminating proxy all
clients share one IP. Needs a trusted-proxy concept (uvicorn `--proxy-headers`
+ `forwarded_allow_ips`).

### R-4: Tokens stored in plaintext (was B-4)
Unchanged: storing SHA-256 of the token is cheap but logs every device out once.

### R-5: Graceful shutdown leaves a running valve to the staircase/recovery net
On SIGTERM the run task is cancelled and the ActiveRun record kept for crash
recovery; the valve is not closed. That is consistent with the recovery design
(resume after a quick restart), but during a longer outage the valve stays open
unless the actuator has a staircase timer. Option: close valves on shutdown
unless a restart is expected.

### R-6: CI action majors
`actions/checkout@v4`, `setup-python@v5`, `setup-node@v4`, `setup-uv@v8.2.0`,
docker actions v3/v5/v6 are several majors behind (latest: checkout v7,
setup-python/-node v7, setup-uv v10, build-push v7). Not bumped blind because
they cannot be exercised here. Suggest adding `.github/dependabot.yml` for
`github-actions`, `npm`, `uv` and `docker` so updates arrive as tested PRs.

### R-7: One-off plans have no expiry
A plan that became due while Naiad was down (or blocked by a long run) starts as soon
as possible, even days later. Deferred cron runs expire after 15 minutes. Suggestion: a
limit for plans too, with a notification.

### R-8: A scheduled run continues a forgotten pause
If a sequence is paused and never resumed, its next scheduled run waters only the
remainder. Options: expire snapshots, or let a scheduled run start from the top.

### R-9: Smaller items
- With `auth.mode: none`, any website open in a browser on the same network can start
  runs (cross-site POST without a body needs no preflight). In `forward_header` mode
  the WebSocket does not check `Origin` (read-only).
- Zone/sequence IDs are not validated; imported YAML can contain characters that
  break MQTT topics (`/`, `+`, `#`). The UI slugifies, so only imports are affected.
- The service worker skips every path containing `/api/` — under HA ingress
  (`/api/hassio_ingress/…`) it therefore never caches anything.
- `_RequestIDMiddleware` does not feed the request ID into the JSON logs (was B-10).
