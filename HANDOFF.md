# HANDOFF.md

## Current State

- Branch: `main`
- Latest release: `v0.10.0`
- Release commit includes the SQLite authority cutover and the completed
  post-`v0.9.0` architecture and product work

Prime Observer currently ships:

- Storage Phase 5 SQLite authority for Prime-owned raw observations, with every
  semantic-critical reader behind the centralized source boundary
- Storage Phase 2 diagnostic read-path evaluation with exact bounded raw-history
  parity and read-only comparison tooling supporting the later authority cutover
- Storage Phase 3 verified SQLite-native local backup, deterministic retention,
  defensive restore/restore-latest, atomic CSV rebuild, separately reported
  optional iCloud replication, operator health status, and a tracked daily
  LaunchAgent
- deterministic health modeling over local telemetry
- observation-backed attribution and episode semantics
- automatic current-event investigation generation with incident lifecycle,
  phases, and deterministic replay
- immutable completed-event investigation history; scored similarity and
  operational-learning claim production are disabled by default for the
  pre-soak period while their implementations remain available
- operator-first Investigation rendering with deterministic local assessment
- Python-owned multidimensional health evaluation with additive artifact fields
  rendered in the dashboard and Investigation UI
- adaptive learned baselines with durable baseline memory in
  `viz/baseline_history.json`, a recency-aware active window, and
  post-recovery stabilization protection
- impact-v2 fields that preserve legacy `user_impact` while separating
  estimated user impact from observed reports
- manual requested-window investigation generation and viewing
- direct link/bookmark entry points for current, selected-interval, and
  completed incident views
- one deterministic selected-interval summary rendered on exact route match
- optional NextDNS summary context
- optional Cloudflare Radar Internet Conditions context
- optional APS Power Infrastructure context
- optional local Application Experience probes that feed estimated impact only
- optional current and historical Mesh Signal evidence rendered as compact LAN
  context and non-causal timeline markers,
  with no health, attribution, investigation, or assistant consumer
- local operator impact feedback that feeds observed impact only

## Recent Completed Work

Repository-backed recent milestones (all committed):

- `v0.8.0`: Observation domain foundation
- `v0.8.1`: Bucket selection alignment
- `v0.8.2`: Dashboard operator polish
- `v0.9.0`: Internet Conditions external context
- `v0.10.0`: completed post-`v0.9.0` architecture and product milestone,
  including SQLite authority for Prime-owned raw observations
- v0.10.0 event-aligned automatic investigation lifecycle and hardened
  completed-event history
- v0.10.0 operator-first Investigation redesign; its original asynchronous
  external-model generation is retired in the current working tree
- v0.10.0 health-dimensions work: Phase 1 calibration document, Phase 2
  deterministic evaluator with additive artifact output, and Phase 3 browser
  rendering for emitted multidimensional fields
- v0.10.0 Investigation IA redesign of `viz/investigate.html` as an
  Incident Record over existing artifacts
- v0.10.0 Operator Assistant model selection pinned to
  `google/gemini-3.5-flash` by default, provider auto-routing rejected, and
  additive impact-v2 fields distinguish estimated and observed user impact
  (the external-model path is retired in the current post-release working tree)
- v0.10.0 separate local application-experience collector feeding
  estimated impact only
- v0.10.0 `bin/record_operator_impact.py` and local operator impact
  feedback feeding observed impact only
- v0.10.0 Incident Intelligence Phases 1-3: explicit entry points,
  Python-owned `incident_record`, `incident_phases`, and deterministic replay
- v0.10.0 Adaptive Baseline Phases A-C and recency-aware durable
  baselines: resolver adaptive classification metadata, adaptive incident
  eligibility, and `viz/baseline_history.json` durable memory with a newest-two
  active source window and post-recovery stabilization guardrail
- v0.10.0 Temporal Memory Phase 1: one deterministic selected-interval
  summary in `viz/interval_summary.json`
- v0.10.0 Incident Intelligence Phase E: deterministic current-incident
  similarity in `viz/incident_similarity.json`
- v0.10.0 Operational Learning Phase 1: deterministic lessons in
  `viz/operational_learnings.json`
- v0.10.0 Temporal Workspace Phase 1: default selected-time context in
  `viz/time_context.json`
- v0.10.0 dashboard presentation work: consolidated hierarchy, unified
  time context, simplified operator dashboard, and restored visualization
  rendering

Next conceptual milestone:

- `Needs Matthew Review` after the current committed state is lived with

## Current Architecture State

Current artifact flow:

- authoritative telemetry history in generated `data/prime_observer.db`, with
  optional idempotent `data/bakeoff_YYYYMMDD.csv` export for diagnostics and
  explicit recovery
- centralized raw source routing for every semantic branch; the browser remains
  database-unaware
- `bin/transform_latest.py` generates dashboard, observation, baseline,
  interval, time-context, mutable current investigation, write-once completed
  snapshot, and investigation catalog artifacts. It currently writes explicit
  disabled placeholders for similarity and operational learning.
- `bin/build_investigation.py` generates manual requested-window evidence
  artifacts
- optional fetchers generate DNS, Internet Conditions, and APS Power
  Infrastructure summaries
- `bin/fetch_application_experience.py` generates local DNS/HTTPS transaction
  evidence for impact-v2 corroboration
- `bin/record_operator_impact.py` records bounded local operator feedback for
  the current investigation incident
- `bin/interval_summary.py` builds one deterministic selected-interval summary
  during automatic transform
- `bin/incident_similarity.py` retains the deterministic weighted comparison
  implementation, but normal runtime generation is disabled by default
- `bin/operational_learnings.py` retains the deterministic learning
  implementation, but normal runtime generation is disabled by default
- `bin/time_context.py` emits the default selected-time context for the dashboard
  workspace
- `bin/mesh_context.py` validates the optional normalized Mesh Signal artifact,
  reads history schema 0.1 through SQLite read-only mode, and atomically emits
  minimized local infrastructure evidence; it performs no router or other
  network calls. Process configuration overrides the ignored `.env.mesh`, and
  the standard Mesh history path needs no tracked private path.
- `viz/index.html` and `viz/investigate.html` consume generated local files

Current projection state:

- `viz/latest.csv` remains the dashboard telemetry input
- `viz/network_attribution.json` remains the backward-compatible attribution
  export
- `viz/observations.json` is the repository-described authoritative Observation
  projection for deterministic semantics Prime Observer owns
- `viz/baseline_history.json` is compact generated durable baseline memory keyed
  by phase, target class, and host/member identity, with a recency-aware active
  window over the newest two telemetry source files
- `viz/interval_summary.json` is the generated deterministic summary for one
  selected interval, rendered only when route start/end match the artifact
- `viz/incident_similarity.json` is currently an explicit disabled placeholder
  with no current incident, matches, scores, or explanations
- `viz/operational_learnings.json` is currently an explicit disabled placeholder
  with no learning claims or insights
- `viz/time_context.json` is the generated default time context used by the
  dashboard when no heatmap interval is selected
- `viz/mesh_context.json` is the generated, uncommitted Mesh evidence projection.
  It keeps latest-attempt and independently aged family-level last-good facts
  separate, adds identity-minimized change points plus Python-aligned
  before/during/after interval context, and is safe to be absent. Schema 0.3
  local identity can uniquely map the Prime host to a client using transient
  local-address intersection; addresses, MACs, client IDs, and client names are
  not persisted.
  Its minimized `lan_evidence` block renders the probe attachment beside the LAN
  chart. `history_evidence` supplies neutral timeline markers and selected-time
  context without copying identifiers or source evidence values, altering chart
  scale, claiming causation, or changing health, attribution, Observation,
  Investigation, or deterministic summary semantics.
- `viz/investigation.json` is the mutable current investigation artifact
- `viz/investigations/<event-id>.json` contains immutable completed-event
  snapshots published atomically and never overwritten
- `viz/investigation_catalog.json` schema 2 is the generated canonical completed
  history projection, with exact legacy aliases to original paths and separately
  preserved invalid, identity-incomplete, and conflicting records
- the current post-release working tree removes the external-model worker,
  provider client, prompt package, generation state, and renderer consumption;
  dashboard and Investigation summaries use deterministic local artifacts only

## Active Watch Period

The v0.10.0 release includes the investigation lifecycle redesign, adaptive
baselines, semantic parity, interval intelligence, incident similarity,
operational learning, historical context, the temporal dashboard workspace, and
the SQLite authority cutover.

Direct links/bookmarks for current, selected-interval, and historical
investigation entry points are explicit: `?view=current`,
`?view=interval&start=<ISO>&end=<ISO>`, and
`?view=incident&event=<event-id>`. Selected interval view uses matching
Python-generated `viz/interval_summary.json` evidence when available and keeps a
safe request state otherwise. Current investigation can show deterministic
`Seen before` similarity from `viz/incident_similarity.json`; completed incident
views remain immutable evidence views. Operational Learning Phase 1 can show
repeated deterministic lessons from completed incidents and durable baselines; it
does not use external-model summarization or browser inference. Legacy
`?event=<event-id>` links remain supported. Multiple stored interval summaries
remain future work.

SQLite is authoritative for Prime-owned raw observations. CSV is an explicit
export, diagnostic, rebuild, and recovery source. Generated CSV/JSON artifacts
remain canonical browser and downstream contracts, and the browser remains
database-unaware. Mesh Signal SQLite remains externally owned and read-only;
immutable completed-incident snapshots remain write-once files.

Verified local backups under `~/Library/Application Support/Prime Observer/Backups`
are authoritative for disaster recovery. The 03:15 LaunchAgent completes that
non-TCC transaction first; iCloud Drive is only optional best-effort off-host
replication, with failures reported separately from local backup health.

Watch items currently named in the repository:

- stable-but-noticeable false negatives
- noisy-but-masked false positives
- whether DNS Security adds context or clutter
- whether Pattern confidence feels trustworthy
- whether turbulence is informative or distracting
- whether attribution confidence matches real experience
- whether the compact Connection card and refocused WAN Health Summary improve
  scanning
- whether investigation navigation and nearby-event discovery improve evidence
  review without implying correlation
- whether the recency-aware active baseline and post-recovery stabilization
  behave as expected over time

## Resume Checklist

When resuming work:

1. Confirm the current tag, branch, and working tree state.
2. Read `README.md`, `AGENTS.md`, `ROADMAP.md`, and `DECISIONS.md`.
3. Read the specific docs and code for the area being changed.
4. Preserve the repository’s architecture boundaries and terminology.
5. Mark any unsupported assumption as `Needs Matthew Review`.

## Needs Matthew Review

- What milestone should follow the v0.10.0 release.
- Whether the repository wants a standing handoff file updated each release or
  only when work pauses midstream.

## Cloud Services implementation checkpoint — December 24, 2026

- Objective: implement the Cloud Services skeleton end to end, with Cloudflare
  and Card Vault Pro as the initial configured example.
- Branch `main`, starting and current HEAD `95a2941`. The existing uncommitted
  continuity review above was preserved. Cloud Services changes are uncommitted
  for Matthew's review. No release, commit, push or launchd installation occurred.
- Added provider adapters, normalized hourly metrics, bounded per-mode history,
  account-level capacity/financial projections, alert lifecycle, application
  telemetry contract, config examples, and Cloud Services navigation and view.
  The existing optional context wrapper now invokes the disabled-by-default
  cloud collector. Production and synthetic histories/artifacts are distinct
  and ignored; the generated fixture is available for local preview.
- Verified 608 unit tests (16 new Cloud Services tests), Python compilation,
  JavaScript syntax, shell syntax, `git diff --check`, disabled and synthetic
  collectors, and browser smoke over local HTTP. The Cloud Services view
  rendered eleven charts with range selection, pointer/keyboard inspection,
  light/dark theme, responsive layout, independent account/application selection,
  and distinct fixture/production modes in Chromium. The cached WebKit browser
  also passed the cloud preview, chart inspection, and theme checks.
  Network heatmap, all three latency charts, tooltips, interval pin/clear, and
  navigation passed. Existing network artifacts were used for the regression
  smoke; no network collector or transform change was required.
- Production access is pending Matthew/Sheldon's independent configuration.
  The collector requires the account ID, exact Worker name, and an account-scoped
  Account Analytics Read token. Card Vault must expose the aggregate read-only
  telemetry endpoint and provide account-wide neuron coverage via an independent
  account feed or confirmed exhaustive applications. Live API entitlement and
  response shape remain unverified until configured. No live Cloudflare,
  DNS, billing, or Card Vault changes were made. External notification delivery
  is outside the existing local alert mechanism.
- Next action: review `docs/cloud-services.md`, the disabled configuration
  examples and the uncommitted changes. Run `python3 bin/fetch_cloud_services.py
  --synthetic` and open `viz/cloud-services.html?synthetic=1` through the local
  dashboard HTTP server. When credentials and hooks are independently ready,
  use the documented live activation steps and verify the first real collection
  and account coverage before relying on forecasts or financial estimates.

## Private LAN dashboard access — December 24, 2026

- Objective: restore access to port 8000 on Terminus from the trusted LAN,
  retaining localhost and the existing tailnet-only Tailscale Serve proxy.
- Branch `main`, HEAD `95a2941`; the existing uncommitted Cloud Services and
  continuity changes are preserved. The LAN change is uncommitted.
- Diagnosis: the September system-daemon migration deliberately changed HTTP
  to loopback-only. The installed service was running, `viz/` was correct,
  Bonjour advertised `192.168.1.22`, firewall permitted Python, and Tailscale
  Serve forwarded port 8000 to loopback with Funnel disabled.
- Source-controlled HTTP plist now invokes `bin/serve_dashboard.py`, which
  retains loopback and follows the IPv4 address of `en1` within
  `192.168.1.0/24`, accepting LAN peers only from that subnet. Files outside
  `viz/`, hidden files and directory listings are denied. The remaining
  core and optional jobs retain their existing configuration.
- All 610 unit tests passed. Temporary-port live HTTP checks confirmed the
  dashboard HTML and three JSON artifacts over both addresses and rejection of
  attempts to access repository files. Plist lint, shell/Python checks and
  `git diff --check` passed.
- Deployment: Matthew approved and authenticated the scoped HTTP LaunchDaemon
  update. The original plist is backed up under
  `/Library/Application Support/Prime Observer/http-lan-update.JsTO1H8a/`.
  The installed plist matches source;
  system-owned HTTP runs as `mbeason` with only `127.0.0.1:8000` and
  `192.168.1.22:8000` listening. The firewall is still enabled and the existing
  tailnet-only Tailscale Serve configuration is unchanged.
- Live verification: port 8000 returned HTTP 200 for all three dashboard paths,
  their JSON artifacts, CSS/JS and `latest.csv` on loopback, LAN IPv4, the Bonjour
  hostname routed explicitly to its advertised LAN address, Tailscale IPv4,
  and Tailscale MagicDNS. Restricted
  path probes returned 404. Chrome over the LAN address rendered the heatmap,
  three latency charts, eleven synthetic charts and the production setup state;
  only the missing favicon reported a console error. The production JSON is
  `not_configured`. Tailscale's advertised IPv6 address timed out in a self-test;
  IPv4 and MagicDNS work. Pipeline integrity and backup dry-run passed. Actual
  iPhone access and a reboot have yet to be independently exercised.

## Cloud Services remediation — December 25, 2026

- Objective: implement all five phases of the independent engineering and UX
  remediation assignment. Branch `main`, HEAD `95a2941`. The earlier uncommitted
  Cloud Services implementation, continuity review, and private LAN/HTTP
  deployment changes were preserved. This checkpoint is uncommitted.
- Confirmed against the original December 24 fixture before regeneration:
  allocation day 96,460 vs rolling 24 hours 167,960 neurons; independently
  recomputed completed-day means 74,280 (30-day) and 211,151.43 (7-day) and
  healthy weekday median 7,808. These are different windows, and large
  outliers distorted the previous mean-based comparison. The preceding-day
  comparison and immediate recovery, all-or-nothing app attribution, and
  duplicate eleven-chart dashboard were confirmed in code.
- Implemented matched UTC windows, held median/MAD healthy references with
  weekday/weekend and hourly context, separate coverage-aware demand scenarios
  and confidence/backtest evidence, configurable hysteresis and distinct
  observation streaks, partial-day cost attribution and gaps, separate
  collection/application/exposure dimensions, deterministic verdict and grouped
  incidents, scan capacity, reconciled workload/efficiency decomposition and
  censored-demand handling. Account subscription and daily allowances remain
  shared once per account. Additional database/framework/LLM/service count: zero.
- Final synthetic default (simulated December 24 16:20 UTC): both account and
  app show 94,640 allocation-day neurons and 164,840 rolling 24h neurons;
  reference 7.21 vs observed 157.74 neurons/scan (21.9×), DB ~78% vs 41%;
  $20.31 estimated expenditure vs $15 budget, trajectory $34.94, healthy
  return $20.39, sustained elevated $38.60. Three grouped incidents, efficiency
  detected at simulated December 21 16:20 UTC and active for 72h; the estimated
  historical onset remains separate. Decomposition: +157,135.21 neurons =
  −169.45 volume +157,304.66 unit-efficiency +0 residual (rounded). Estimated
  included scans ~63 vs ~1,387 at healthy efficiency, loss ~1,323.
- Mathematical validation: 24k-neuron paid day plus zero day produces $0.154
  AI charges. Two apps whose known hourly contributions are 600 and 400
  neurons, with one missing hour for the second, receive $0.0924 and $0.0590333
  respectively on a complete 24k-neuron account day; $0.0025667 of AI charge
  remains unattributed in addition to the shared subscription. Independent
  official Cloudflare pricing checked again.
- Default rendered document heights in CSS pixels, measured with the same
  Chromium viewports before/after, light/dark final identical: 1440×900
  3990→1633; 820×1180 3860→1781; 430×932 6098→2336; 390×844 6593→2476.
  Healthy fixture default at 430px was 1443px. All final charts use 12px axis
  text at native container size, with no horizontal overflow. Reviewed actual
  screenshots in both themes and mobile/tablet/desktop layouts. Consolidated
  into six expandable groups, with the highest-priority evidence open in an
  anomalous scenario; healthy starts collapsed. Verified keyboard, WebKit
  touch selection with vertical scrolling permitted, local Phoenix/UTC labels,
  separate forecast traces, incident/technical disclosure, shared app selection,
  and automatic refresh preserving selection, focus and disclosures.
- Full final regression suite: 619 passed, including 25 Cloud Services tests.
  Python compile, JavaScript syntax, JSON generation/schema and `git diff
  --check` passed. Network dashboard browser smoke verified heatmap, all three
  primary charts, tooltips, selected interval and navigation on the existing
  loopback HTTP server. The legacy missing favicon response was the only
  nonfatal network console error. Default synthetic scenario restored; normal
  projection remains `not_configured`. Existing production credentials,
  Sheldon application, Cloudflare, LAN/Tailscale and LaunchDaemon configuration
  were not modified or enabled by this remediation.
- Next review: `docs/cloud-services.md` documents the thresholds, held-reference
  bootstrap limitation, conditional scenario assumptions, financial scope and
  synthetic fixture modes. Confirm recovery policy and billing/telemetry basis
  with Matthew before future live rollout. Live API entitlement, metered usage
  completeness and actual invoice reconciliation remain unverified. Defer the
  explicitly out-of-scope simulations, advanced counterfactuals, incident
  memory/similarity, cross-domain correlation, notifications, LLMs and added
  providers. Preview at `http://127.0.0.1:8000/cloud-services.html?synthetic=1`.

## Cloud Services final remediation and local release — December 25, 2026

- E1–E10 reviewed and addressed. Verified-recovery trajectory uses two covered
  consecutive days, current corroborating evidence and seasonal adjustment;
  recovered headline changed from $23.38 to $14.12 with $14.08 incurred and
  $15 advisory budget. Historical elevated scenario remains $34.14.
- Baselines now separate statistical consistency from independently configured
  expected efficiency limits and operational verification. Incomplete evidence
  retains confirmed incident severity and identity; rolling alert windows use
  hourly abnormal evidence and six clear hours to support recovery. The UI
  distinguishes incident-open duration and observed abnormal activity.
- Missing billing hours retain an observed expenditure floor, coverage and
  counts. Conditional future scenarios exclude unknown historical charges;
  no precise imputation or reliable headline is claimed. Daily allocation
  dates are UTC while operational timestamps default to Phoenix.
- Full suite passed (622 tests at this checkpoint), Python compilation,
  JavaScript and shell syntax, JSON validation, HTTP plist lint, and Git diff
  checks. Chromium checked all four requested viewports, both themes, all three
  ranges and six synthetic scenarios, plus network heatmap/charts/tooltips,
  selection and navigation. No fatal browser errors.
- Default degraded fixture restored. Live projection remains not configured;
  Cloudflare entitlement, aggregate hook coverage, independent expected baseline
  limits and actual billing reconciliation remain future live requirements.
  No service reload, live infrastructure change or remote push was performed.
- Cloud Services and previously approved trusted-LAN HTTP work are separately
  scoped local commits for review. Unrelated continuity edits remain in the
  working tree. See `docs/cloud-services.md` for the calculation and setup contract.
