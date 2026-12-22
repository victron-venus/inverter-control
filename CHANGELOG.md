# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.23.13] - Unreleased

### Changed

- ci: render the toolkit pin at 15f3990e (#498)
- ci: render the toolkit pin at d6d58413 (#497)
- ci: render the toolkit pin at 9b25982f (#496)
- chore(deps): update application dependencies (major) (#493)
- chore(deps): update application dependencies (#491)
- ci: render the toolkit pin at e85d150a (#494)
- ci: render the toolkit pin at f10f62fe (#492)
- chore(deps): update github actions and reusable workflows (#487)

### Upgrade

TODO(release-owner)

### Security

TODO(release-owner)

## [1.23.12] - 2026-12-20

### Fixed

- raise the base version to 1.23.12 so the next publication can be cut; the tree is unchanged from the 1.23.11 release apart from the version line.

### Upgrade

No configuration or data migration is required. Use the existing update procedure and retain the previous release for rollback.

### Security

No security-relevant input changes: certificate and hostname verification stay enabled and the pinned dependency and image inputs are unchanged.

1.23.11] - Candidate series

### Fixed

- Keep the deployment hold active until the controller completes a control cycle. The external watchdog still receives its separate startup heartbeat during warm-up.
- Reject legacy MQTT ESS toggles in dry-run mode, consistent with the explicit ESS selector. Successful legacy toggles invalidate pending submeter trim calculations.
- Stop refreshing a forced-charge command when the operator disables it, even while the backup meter is repeating the last sample. A held command also stays suppressed throughout an expensive interval until a fresh calculation can run.
- Skip redundant flash writes when saving an unchanged, already private power-limit pair.
- Read optional battery freshness metadata in one D-Bus snapshot. Virtual batteries without timing paths no longer trigger repeated reads of those missing paths, and sources with known timing metadata still require fresh samples.

### Upgrade

Retain the existing local configuration, runtime selector, limits and operating modes. Check `svstat` before upgrading. If daemontools reports `supervise not running` for a controller that is still publishing fresh telemetry, restore service supervision in a controlled maintenance window before installing.

### Security

The legacy ESS command now respects dry-run. The release does not change MQTT authentication or permissions.

## [1.23.10] - Candidate series, updated 2026-10-30

### Added

- Make the default automatic setpoint limits (−2300/+2250 W) explicit in the example configuration and configurable through local settings, interactive SetupHelper, or unattended installation options. Validate the effective pair before service interruption and preserve explicit choices through upgrades. Desktop/MQTT limit changes are saved across restarts; a persistence failure retains the previous running limits.
- Allow the display-only console timezone to be overridden with `TIMEZONE` in `local_config.py`. The TOU expensive-hours policy still follows the GX `/Settings/System/TimeZone` setting; an invalid or unavailable display zone prints labelled UTC timestamps.

### Fixed

- Back off repeated reads of unavailable Emporia auxiliary channels independently: retry after 5, 10, 20, 40 and then at most once per 60 seconds. Available channels keep their normal cadence, a successful read restores it, and the independent grid-backup sampler keeps its existing freshness checks and polling interval.
- Require `certifi>=2026.10.19` in both runtime installation manifests and reject an older or unreadable certifi in the installer preflight before services stop, so an update cannot report success while the selected interpreter still uses the affected emSign roots. The reviewed lockfile already selects this version; an existing runtime still has to be rebuilt or updated as described under Upgrade.
- Extend that preflight to the other security floors declared by both manifests: an interpreter with `requests` below 2.34.2 or `idna` below 3.15 (CVE-2026-45409) is likewise rejected before services stop instead of leaving a stale package in place. A contract test keeps the installer floors equal to `pyproject.toml`.
- Require `paho-mqtt>=2.0.0` in the installer preflight as well. Version 1.x imports but lacks the `CallbackAPIVersion` API used by the MQTT bridge, so an update could otherwise stop services and fail only during startup.
- Reject out-of-range `TOU_EXPENSIVE_START_HOUR`/`TOU_EXPENSIVE_END_HOUR` bootstrap values at startup. A value outside the GX settings range failed `AddSetting` and left the fallback policy blocking forced charging indefinitely. Fractional hours are rejected instead of being truncated by `int()` into a different valid hour.
- Accept valid PEP 440 post/local release suffixes in the installer version check while continuing to reject prereleases, so a compliant patched package does not block an update.
- Apply the configured expensive-hours window to `charge_battery` from MQTT, desktop and local controls as well as forecast pre-charge. Keep the requested flag so charging can resume outside the window while ordinary regulation continues during it.
- Recheck forced charging at the write boundary and when holding a backup-meter sample, so a previously calculated charging command cannot bypass a new expensive interval. Refresh tariff settings and timezone in the background; unavailable or expired policy data pauses forced charging.
- Move Home Assistant dump-load commands used by `minimize_charging` off the control cycle. Bound pending work and discard superseded or expired requests so an unavailable Home Assistant does not stall grid regulation or replay an old command backlog.
- Reject non-finite or out-of-range water/vehicle percentages and invalid pump/valve states as unknown readings. Preserve valid wallbox power when vehicle SoC is invalid, and use monotonic clocks for water/EV cache expiry.
- Persist the battery daily-energy accumulator with a calendar date as well as the legacy day-of-year. A file from a previous year that shares yesterday's day-of-year is no longer promoted to "yesterday" after a new-year restart; legacy files remain readable.
- Keep console rendering available with explicitly labelled UTC timestamps if the configured display timezone cannot be loaded; invalid water/vehicle percentages display as unknown. The display fallback does not change TOU policy.
- Align device requirements with package metadata by including the required MQTT client and removing unused `msgpack`. Align pre-commit Ruff with the locked CI version, and correct outdated EV-control and release-evidence documentation.

### Changed

- Refresh GitHub Actions and reusable workflow pins, and update the isolated ARMv7 TLS artifact builder to the hash-pinned setuptools 84.1.0 wheel.

### Upgrade

Updating application files alone does not update a running Python environment. Prepare and validate the complete dependency set from this release's lockfile and authenticated TLS bundle in a new private runtime before the controlled service update. Do not replace the firmware's shared Python packages. Preserve the active configuration, site-meter binding, tariff, control modes, limits and override; retain the previous package and runtime selector for rollback. Verify the selected interpreter's certifi version, native D-Bus/GI imports and fresh telemetry after switching. Existing local configuration and tariff formats remain compatible. The optional `power-limits.json` stores explicitly saved limits and takes precedence over `POWER_LIMIT_MIN`/`POWER_LIMIT_MAX` in local configuration; ordinary upgrades do not create this override. Desktop/MQTT limit changes now persist by default (`persist: false` keeps a change temporary). NoEV house-support behavior is unchanged from 1.23.9.

Review the GUI expensive-hours settings before enabling `charge_battery`: it no longer bypasses that window. Explicit numeric setpoints and timed setpoint overrides retain their operator-controlled behavior; battery safety and ordinary solar/house regulation remain separate from this forced-charge policy. Verify the exact beta on the target device before relying on it for unattended control.

### Security

The certifi floor removes the affected emSign CA roots identified by GHSA-6q48-6c7w-9gw2 from newly resolved application environments. Setuptools 84.1.0 addresses GHSA-xmj3-9gf7-h52w in the build dependency; the advisory's legacy Windows wheel-extraction path was not demonstrated on this Linux builder. These changes do not automatically remediate an already installed runtime. Acceptance of the exact release assets on the target device remains required.

## [1.23.9] - 2026-10-19

### Added

- Support an explicitly selected private Python environment for the controller, log forwarder and installer checks. New application dependencies can be prepared before the update without replacing Python packages used by other Venus OS services.

### Fixed

- Preserve unavailable EV site-meter power as unknown instead of treating it as a measured zero. With `DO_NOT_SUPPLY_CHARGER` enabled, normal house-load regulation continues when `ONLY CHARGING` and `NO FEED` are both off; a diagnostic makes the temporarily unavailable EV exclusion explicit.
- Remove the separate EV-exclusion solar-only cap so a valid EV reading can be excluded while the battery supplies the house. `ONLY CHARGING` keeps its own discharge limit, and `NO FEED` keeps its existing target.
- Apply the unknown-EV nonnegative setpoint floor only when either of those restricting modes is active. Recheck the reading and all governing flags at the write boundary, replace stale availability diagnostics, and report incompatible negative-only limits. Explicit manual commands and grid-loss watchdog ownership retain their existing behavior.

### Upgrade

Preserve the existing site-meter binding and active configuration when updating. Prepare and validate the supported Python dependencies before stopping the controller; a private runtime is opt-in through the device-local `runtime-python` selector described in `docs/tls-dependencies.md`. Retain the previous package and selector for rollback, and verify operation on the target device. Control flags are process state: record their current values before the controlled restart and explicitly restore and verify any active modes afterwards. The guard does not establish the accuracy of a finite nonnegative meter reading and does not use vehicle telemetry as a fallback. While the site reading is unavailable and both restricting modes are off, some EV load may be supplied as part of normal regulation.

### Security

This is an automatic-control safety correction, not a claimed security vulnerability fix. The optional runtime selector is restricted to a private, root-owned device setting and a bounded runtime path; an invalid selection fails closed rather than silently running a different interpreter. Application authentication and permissions are unchanged. Automated validation does not replace acceptance of the exact release candidate on the target device.

## [1.23.8] - 2026-10-18

### Changed

- Route Dependabot metadata approval through the trusted default branch while preserving the existing author and review policy.
- Refresh the documented dashboard preview and shared CI workflow pins.
- Use uv 0.12.18 in Linux validation and release security jobs, matching the maintained shared generator.

### Upgrade

Use the existing installation procedure and preserve configuration. No runtime interfaces or data formats change.

### Security

The uv update includes the upstream Windows wheel-extraction fix. These jobs run on Linux; this release does not claim a corresponding application runtime vulnerability. Existing device acceptance remains required.

## [1.23.7] - 2026-10-17

### Changed

- Replace stale service-discovery handoff notes with maintained operating and architecture guidance.
- Remove obsolete local drafts and link source-bound RC fuzzing results.

### Upgrade

Use the existing installation procedure and preserve configuration. Service-discovery behavior and runtime interfaces are unchanged.

### Security

This documentation maintenance release introduces no new security policy or vulnerability fix. Existing device acceptance remains required.

## [1.23.6] - 2026-10-14

### Changed

- Validate each public release candidate with bounded, network-isolated fuzz campaigns against its exact source revision.
- Require positive engine execution counts, instrumented production code and validated seed corpora; retain source-bound reports and diagnostic evidence.
- Run deterministic seed and configuration checks in ordinary CI without starting mutation campaigns on betas.

### Upgrade

Use the existing installation procedure, preserve local configuration and keep the previous accepted package for rollback. This maintenance release updates release validation and does not change the application configuration format. Deployment and applicable device or integration acceptance remain separate from publication.

### Security

The release gate rejects absent or invalid fuzz evidence and unsafe seed inputs. No application vulnerability or new target-device acceptance is claimed by these tooling changes.

## [1.23.5] - Candidate series, started 2026-10-06

### Release candidate validation

- Require bounded fuzzing on public release candidates, with source-bound reports and retained diagnostics; beta and ordinary CI do not run mutation campaigns.

### Added
- Read-only [D-Bus diagnostic tools](docs/dbus-diagnostics.md) for saved timing
  and writer provenance records, with bounded runtime inventory verification.
- Separate Home Assistant token files and documented Loki netrc credential
  rotation, so credentials can be replaced without editing ordinary configuration.
- Signed source and optional ARMv7 dependency payloads, with fixed publisher,
  workflow and source-commit verification. Historical unsigned releases remain
  unsigned; follow [signature verification](docs/release-signatures.md).
- Standard `make install` / `make uninstall` entry points and isolated `DESTDIR`
  staging. Native CFFI builds check repeatability and preserve requested debug
  information; a separate sanitizer job exercises native memory access.
- Plain terminal output through `NO_COLOR` and explicit valve-state text.

### Fixed
- Reject non-object or oversized MQTT commands, non-finite control values,
  malformed solar summaries and invalid Home Assistant entity paths before
  changing accepted state or issuing an HTTP request.
- Fail closed when an explicitly authenticated Loki configuration would use
  the standard-library transport, which does not implement netrc authentication.
- Require at least RSA 2048 for operator SSH deployment/restart, preserving
  stronger configured minima and using fresh authenticated connections.
- Enforce exact certificate-key minima on Home Assistant and both Loki HTTPS
  transports before sending headers or logs, including RSA 2048 bits throughout
  the verified chain. OpenSSL security level 2 alone accepted a 2047-bit root.
- Publish unknown battery voltage, current, power and SoC as null when the
  source is absent, disconnected, incomplete or stale, and display an em dash
  in the console. Preserve real zero measurements.
- Report battery source and availability separately from physical sample age.
  Use upstream MQTT timestamps when available; a local D-Bus read is not a new
  physical measurement. Clear stale chain SoC instead of retaining it forever.
- Skip dump-load decisions when battery power is unavailable.
- Ignore SmartShunt readings received while disconnected. Require fresh readings
  after reconnecting, and reject in-flight poll or seed responses superseded by
  a newer signal or source-owner change. Read values and availability coherently.
- Preserve observed freshness/completeness requirements when a later native
  metadata read fails, instead of treating the source as a legacy battery.
- Recover the metrics listener after delayed network availability and preserve
  queued Loki log delivery during temporary connection failures.
- Keep console replay and Home Assistant cleanup failures from silently hiding
  connection problems. Serialize creation and reset of the D-Bus singleton.
- Bound asynchronous regression-test waits and restore scheduled Trivy reports.

### Upgrade
- `HA_TOKEN` remains supported. For new installations or credential migration,
  provision a private `HA_TOKEN_FILE` outside the application directory; an
  invalid selected file stops startup instead of reusing an inline token. See
  [credential operations](docs/credentials.md) before a controlled restart.
- Fractional manual setpoints, boolean numeric values and malformed forecast
  metadata are now rejected. Valid integer setpoints, numeric interval strings
  and partial daily MQTT forecasts retain their documented behavior.
- Authenticated Loki should use Requests with an explicit private `NETRC` path
  in the log-forwarder service environment. The optional urllib fallback rejects
  that configuration; install the declared Requests dependency before migration.
- Install the new `cryptography` dependency and verify its native wheel/runtime
  compatibility before updating; the installer checks it before stopping the
  controller. HTTPS fails closed without a verified-chain API or supported key.
  Existing plaintext HTTP/MQTT behavior is unchanged. See
  [the security design](docs/security-design.md) for CA/proxy and platform limits.
- Existing site configuration remains in `local_config.py`; preserve this file
  when updating. Unavailable battery values are now JSON null rather than zero,
  so dashboard and automation consumers must distinguish missing data from a
  measured zero. Use `--dry-run` for the first observation on a test installation.
- The supported project interpreter is Python 3.12. Install dependencies from the
  current manifests/lockfile; updating source without its dependencies does not
  apply the dependency security fix below.
- Candidate releases require target-device acceptance before production use.
  Automated tests and mock integration do not establish physical safety.

### Security
- Raise the minimum `idna` version to 3.15 in both runtime dependency manifests,
  excluding CVE-2026-45409 / GHSA-65pc-fj4g-8rjx. The lockfile resolves 3.18.
  This is a dependency vulnerability, not an assigned vulnerability in the
  Inverter Control application itself.
- Use fixed D-Bus executable paths in the daemon to prevent command substitution
  through an unexpected PATH. Validate complete Bandit results at every severity
  and exercise bounded tariff imports with an Atheris fuzz target.
- Publish human-readable release changes, upgrade guidance, and security notes
  from the changelog at the exact package source commit. Missing notes block
  publication for releases opting into this requirement.
- Install private site configuration and tariff files with owner-only
  permissions and reject unsafe symlink destinations before copying them.
  Retire the legacy TLS helper instead of offering its obsolete key-generation
  defaults.

### Documentation
- Document maintainer responsibilities, contribution rights, continuity gaps,
  a one-year roadmap, accessibility limits and a security assurance case.
- Refresh contributor, development, security, and interface guidance for the
  OpenSSF Best Practices self-assessment. The documentation is evidence for the
  assessment, not a claim of certification or independent hardware review.

### Validation
- Cover delayed and disconnected sources, null readings, stale local reads,
  frozen upstream timestamps and recovery, valid zero SoC, and console output.
- Original battery-telemetry change, before later candidate fixes: the Python
  3.12 suite passed 1667 tests and 15 subtests with 92.24% coverage. This is the
  historical validation scope, not the result for the latest source.
- Review follow-up: deterministic disconnect/reconnect and interleaving regressions
  cover native reads, CLI reads, synchronous fallback, and reconnect seeding.
  This follow-up is included in the release; it has not been installed on Cerbo.

## [1.23.4] - 2026-10-03

### Added
- Optional backup grid-submeter selection and bounded submeter trim during
  settled grid holds; site-specific configuration controls their use.
- Editable electricity tariffs with persistent SetupHelper configuration and
  deployment support, plus daily energy tracking from the physical grid meter.
- Explicit ESS profile/power commands, a daemon-owned setpoint override, and
  additional D-Bus write/stage timing diagnostics for soak-test analysis.

### Fixed
- Keep auxiliary reads, display updates, MQTT diagnostics, and logging out of
  timing-sensitive control and hardware-write paths.
- Serialize native writes with their CLI fallback, apply active power limits
  to automatic writes, and preserve grid-source transition reasons on recovery.
- Reject stale D-Bus owners, replayed MQTT commands, expired precharge requests,
  and malformed precharge journals instead of treating them as accepted work.
- Use bounded coordinated shutdown for workers and one-shot runs. Preserve
  service availability through watchdog backoff and validate startup liveness.
- Preserve unknown grid-energy values and device-local metrics configuration.

### Upgrade
- Use Python 3.12 and preserve the site's private `local_config.py` and tariff
  file. Review the new optional backup-meter, trim, and override settings before
  enabling them; a branch-circuit meter is not a substitute for a whole-grid meter.
- Consumers of grid energy must handle unavailable values separately from zero.
  Recheck MQTT command/acknowledgment behavior against the interface documentation.
- Observe a target installation in dry-run before any controlled live test.
  Stable promotion copied verified RC package bytes; it did not itself perform
  physical hardware testing.

### Security
- Bound webhook request handling and queued precharge expiry; reject malformed
  persisted requests and replayed commands. These changes reduce invalid or
  stale input reaching control decisions.
- This retrospective summary identifies no assigned application CVE from the
  reviewed changes. That statement is not a claim that the release has no
  vulnerabilities or that its historical dependencies remain current.

### Release process
- Freeze candidate versions before building, validate artifact receipts, and
  retain full CI when a stable version closes a candidate cycle.
- These notes were reconstructed from the merged changes for the 2026-10-03
  release; no new testing or package rebuild is implied by their publication.

## [1.23.3] - 2026-09-12

### Fixed
- Keep background telemetry polling running when an optional D-Bus service
  disappears and its CLI fallback returns no result. Preserve the existing
  zero fallback instead of raising an exception before later reads finish.

### Validation
- Cover unavailable and empty CLI replies, service backoff, continued polling
  of another PV service and battery energy, and recovery on a later poll.

## [1.23.1] - 2026-09-12

### Fixed
- Preserve the current background grid EMA in the setpoint calculator instead
  of replacing it with the raw measurement. Keep the legacy EMA as a fallback.
- Apply matching home blending and EV exclusion to raw and filtered grid values
  so burst detection compares signals with the same reference.
- Apply burst and derivative corrections before higher-priority mode limits.
- Clear accumulated creep at exact zero error instead of creating a new offset.
- Include service definitions and update/keepalive scripts in release packages.
- Also includes the watchdog retry, listener/endpoint hardening, and console
  escape fixes merged since v1.23.0.

### Documentation
- Explain why home-minus-solar estimates can be biased by battery charging and
  why a smooth grid average does not measure separate import/export energy.
- Keep scheduling, battery reserve policy, and Quattro on/off transitions in
  Home Assistant. Control gains and the -2300/+2250 W limits are unchanged.

### Validation
- Add ten regression tests for filter wiring, load steps, zero creep, and mode
  precedence. Hardware response still requires observation after deployment.

## [1.23.0] - 2026-09-10

### Added
- **EV charger / vehicle data from D-Bus** (no Home Assistant):
  - New `inverter_control/evcharger.py` module — `EvChargerReader` mirrors
    the `water.py` pattern (TTL cache, missing service → `None`, singleton
    `get_evcharger()` / `reset_evcharger_for_testing()`)
  - Autodetects services by prefix:
    - `com.victronenergy.evcharger.<N>` → wallbox (dbus-evcharger)
    - `com.victronenergy.ev.<suffix>` → vehicle (dbus-ev)
  - Vehicle is distinguished by `/Mgmt/Connection` starting with
    `evcharger:` AND presence of `/Soc` and/or `/VIN`. If the
    `evcharger.<N>` service also advertises `/Soc` it is reclassified as
    the vehicle, never treated as a second wallbox
  - New config: `EV_INSTANCE` (default 22), `EVCHARGER_INSTANCE` (default 40)
  - `ENABLE_EV` no longer auto-disables on missing `HA_TOKEN` (EV is
    D-Bus based, like water)
  - `local_config.example.py`: removed `car_soc`, `ev_charging_power`,
    `ev_charger` from `HA_SENSORS`; added `EV_INSTANCE` /
    `EVCHARGER_INSTANCE` overrides
  - UI_CONFIG `ev` section: keys renamed to D-Bus paths
    (`soc_path=/Soc`, `power_path=/Ac/Power`) plus instance numbers
  - Console UI now reads car SoC from the D-Bus reader; falls back to
    `--%` when the service is absent
  - Tests: `tests/test_evcharger.py` (11 cases) plus updated
    `tests/test_main.py` and `tests/test_console_ui.py`

### Changed
- `InverterController._get_ev_state()` reads from `EvChargerReader` instead
  of `HomeAssistantClient`. Missing service → `None`, not `0` (matches
  water pattern)
- `InverterController.calculate_setpoint()` uses
  `self.evcharger.read()["ev_power"]` instead of
  `self.ha.get_vue_sensor("ev_charger", 0)`
- `ConsoleUI.__init__` now takes an `evcharger_reader` parameter

### Fixed
- Python Security workflow: removed `|| true` from Bandit and Safety steps;
  workflow now fails on high/medium Bandit findings and Safety vulnerabilities,
  with SARIF artifacts preserved on upload
- CLI fallback latency: removed `_dbus_lock` contention from `_dbus_get` and
  `_dbus_set` subprocess paths; fallback reads/writes no longer block
  telemetry or control loop


## [1.22.0] - 2026-08-25

### Changed
- **BREAKING (wire format)**: renamed the `tasmota_*` keys in the published
  MQTT state and daily stats to vendor-neutral `pv_inverter_*`:
  `tasmota_powers` → `pv_inverter_powers`, `tasmota_total` →
  `pv_inverter_total`, `tasmota_individual` → `pv_inverter_individual`,
  `tasmota_daily` → `pv_inverter_daily`, `tasmota_yesterday` →
  `pv_inverter_yesterday`. Matches the D-Bus method names
  (`get_pv_inverter_daily_yields()` etc.) and the per-device `pv_inverters`
  list; internal names follow. Consumers already read live V/I/P from the
  cerbo MQTT `pv_inverters` path, so dashboards are unaffected

## [1.21.3] - 2026-08-25

### Added
- `setup` is now self-sufficient for standalone manual installs: installs the
  daemontools services (persistent `/data/inverter-control/service/*` dirs
  symlinked into tmpfs `/service`) and an idempotent `rc.local` boot block;
  UNINSTALL removes symlinks; skips file copies when run from the install dir
  itself (#153)

### Changed
- README install section rewritten: Option 3 is now the on-device tarball +
  `setup install auto` recipe; PackageManager section describes the real
  persistent-service layout (#154)
- deploy.sh auto-pushes a local `local_config.py` when present (PUSH_LOCAL_CONFIG
  path in update.sh) (#151)

### Fixed
- Auto-merge workflow never fired: automerge-action default label list
  (`automerge`) did not match the repo label (`auto-merge`); retry window
  3×10s was shorter than CI; dead `check_suite` trigger removed (#152)

## [1.21.2] - 2026-08-25

Post-incident hardening release (Cerbo GX investigation 2026-08-24/25: grid not
held at zero, vebus passthru dips, watchdog restart storm). Covers everything
since v1.21.1.

### Added
- **Persistent `dbus_fast` connection** for Get/Set hot path, replacing per-call
  `dbus-send` subprocesses; signal-driven fast inputs via BusItem change
  signals with slow tree-poll reconciliation
- **Rolling control-loop latency metrics**: cycle/setpoint-write/snapshot-age
  p50/p95/p99 in the MQTT `perf` block, missed-deadline counter, process
  CPU/RSS on Linux (#113, #114)
- **Per-stage cycle timing** (`perf.stage_ms.{stage}.{p50,p95,max}`) and a
  deadline-anchored main-loop sleep (#140); Prometheus exposition on
  `:9102/metrics` via `INVERTER_METRICS_PORT` (#136)
- **Signal-path health truth**: `signals_healthy` is now re-derived from
  observed traffic (10s silence invalidates), transition logging, and the
  dbus-send spawn counter published as a storm canary (#141)
- **Loud ESS warning**: sustained "ESS not in External control" (>5 min while
  live) raises an MQTT warning notification (desktop banner) and re-warns
  hourly; recovery emits info (#142)
- Real battery yesterday charge/discharge from D-Bus history (#117)
- `/api/v1/forecast` webhook storing daily solar forecast into MQTT state (#119)
- Retained `inverter/portal` MQTT topic with the auto-detected VRM Portal ID (#121)
- Background GridFilter thread for the CT grid value + decoupled heartbeat
  writer thread (#132)

### Changed
- **Water system migrated from Home Assistant to dbus-pump D-Bus services**
  (`WATER_TANK/PUMP/VALVE_INSTANCE` config; water no longer requires HA) (#120)
- **Watchdog failsafe forces setpoint only** — no longer flips ESS out of
  External control on stall (each Hub4 3↔1 flap caused a vebus passthru dip
  and reset BatteryLife State); recovery restores the prior setpoint
  unconditionally. `WATCHDOG_TIMEOUT_SECONDS` / `WATCHDOG_CHECK_INTERVAL`
  knobs added (#144)
- **External watchdog**: timeout default 60→300s, new `WATCHDOG_ALERT_ONLY=1`
  mode, dead service names dropped from `SERVICES` (#145)
- **Grid-zero deadband HIGH tightened +80W → +30W** (LOW stays −50W);
  rollback via local_config.py (#146)
- derived_gt smoothing moved into the GridFilter thread
  (`GRID_SMOOTHING_DERIVED_TAU`, default 3.2s; 0 = legacy alpha path) (#147)

### Fixed
- Unhealthy signal-path fallback throttled from 5Hz to 1s — the dbus-send
  spawn storm behind the watchdog restart loop (#141)
- ThreadPoolExecutor crash on empty MPPT service lists (#133)
- Service runs unbuffered (`python3 -u`) and logs via multilog (#134, #135)
- setup script refuses interactive prompt on non-TTY stdin (#137)
- `PUSH_LOCAL_CONFIG` is opt-in in deploy path (#138)
- Missing daemontools log/run for watchdog and log-forwarder (#139)
- `service/` and `services/` trees unified (single source of truth) (#143)
- `release.sh` now syncs pyproject.toml with the version file and asserts
  agreement before tagging

### Ops note
`svc -t` does not promptly restart the service under daemontools (graceful
SIGTERM handling) — use `kill -9 <pid>` and let runit respawn it.

### Added
- Retained `inverter/portal` MQTT topic: the auto-detected VRM Portal ID is
  published on every broker connect, so remote consumers (desktop app) can
  discover the `N/<portal>/...` water/alarm topics with no manual config.

### Changed
- **Water system migrated from Home Assistant to dbus-pump D-Bus services** (no HA):
  - New `inverter_control/water.py` reads `com.victronenergy.tank.ha_tank{N}` `/Level`
    and `com.victronenergy.pump.startstop{N}` `/State` with a 2 s TTL cache;
    a missing service yields "no data" instead of zeros
  - Config: `WATER_TANK_INSTANCE` / `WATER_PUMP_INSTANCE` / `WATER_VALVE_INSTANCE`
    (defaults 21/1/2) replace `HA_WATER_VALVE` / `HA_PUMP_SWITCH`; water no longer
    auto-disables when HA_TOKEN is absent
  - Console UI shows tank level in % (was cm) and colors by valve state
  - MQTT: `water_level` / `water_valve` / `pump_switch` are always relayed on
    `inverter/state` (removed from `MQTT_SLIM_EXCLUDE_KEYS`)

## [1.21.0] - 2026-08-21

### Changed
- **Tasmota daily yields are no longer computed synthetically**: `_poll_daily_yields`
  reads `/Ac/Energy/Daily` published by dbus-tasmota-pv (Tasmota's own `ENERGY.Today`
  counter) instead of subtracting a midnight reference from the lifetime counter.
  Removes the `_pv_midnight_kwh` tracker and its timezone/reset edge cases
- MPPT yesterday yield is now read from `/History/Daily/1/Yield`

### Added
- Yesterday production in `daily_stats` on `inverter/state`: `produced_yesterday`,
  `tasmota_yesterday[]`, `mppt_yesterday[]` (Tasmota yesterday comes from the new
  dbus-tasmota-pv 3.0 path `/Energy/Daily/Yesterday`; older module versions report 0)

## [1.20.0] - 2026-08-16

### Fixed
- **BrokenPipeError crash**: `print()` to multilog pipe could raise EPIPE after service restart; wrapped stdout/stderr in `_BrokenPipeSafeStream` that swallows EPIPE, keeping the control loop alive
- **Watchdog not restarting services**: `svc -k` only kills the process; runit never auto-restarts — added `svc -u` after the kill so the service actually comes back
- **Stale orphan processes on update**: when a service dir inode changes, svscan spawns a new supervise but the old one is never killed; they linger with `(deleted)` cwd and corrupt log pipes. New update.sh step removes symlinks, then kills all supervises + run processes under the install tree before replacing files

### Changed
- **Background battery cell data polling**: replaced ~72 per-cell `dbus-send` subprocess calls with a single tree query per chain (~55 ms); cached in background poller, control loop reads cache — eliminates the 5 s cycle watchdog timeouts that were happening every 30 s
- Watchdog disable backoff (600 s default) with sticky marker so it stops hammering a stale service and flooding the log
- Watchdog `VERSION` bumped to 1.1.0

### Added
- 4 unit tests for battery cell data cache (tree poller parsing, throttle, cache hit, stale fallback)

## [1.19.1] - 2026-08-15

### Added
- **Grid Smoothing with Home Load**: New config options `ENABLE_GRID_SMOOTHING_WITH_HOME`, `GRID_SMOOTHING_HOME_WEIGHT`, `GRID_SMOOTHING_DERIVED_ALPHA`
- **Derived Grid Estimate**: `derived_gt = home_total (Vue) - pv_total (MPPT + Tasmota)` blended with instantaneous CT meter at configurable weight (default 0.7)
- **EMA Smoothing**: Derived grid EMA-smoothed with alpha 0.1 before blending
- **SystemState fields**: Added `home_total`, `derived_gt`, `filtered_gt` to dataclass

### Changed
- `SetpointCalculator.calculate()` now blends derived and instantaneous grid before strategy execution
- `main.py` fetches `home_total` from HA sensors and computes `derived_gt`

### Fixed
- Dataclass field ordering for `SystemState` (non-default args before defaults)

## [1.19.0] - 2026-08-15

### Added
- **Background D-Bus Polling Thread**: 5 Hz (`_poll_loop`) caches full service trees; eliminates ~9 subprocess calls per 3 Hz control cycle
- **Async MQTT Publish**: Background queue with `publish_state()`/`publish_console()` non-blocking; `flush()` for tests
- **Cached hot-path methods**: `get_system_data()`, `get_mppt_data()`, `get_tasmota_pv_power()`, `get_battery_chain_socs()`, `get_inverter_state()`, `get_inverter_power()`, `get_ac_in_power()`
- **`GET_VALUE_METHOD` constant**: Replaces 6 duplicate string literals
- **Caching tests**: 4 new tests in `test_caching.py` (TTL, hits, expiry, call counts)

### Changed
- Control loop latency: **200–300 ms → 10–20 ms** on Cerbo GX (RPi 3)
- Cognitive complexity: All functions < 15 (was up to 17)
- Empty `except:` → `logger.debug()` with context
- Regex patterns simplified to avoid catastrophic backtracking
- `_parse_mppt_output()` extracted (3-line helper, was inline 17-branch block)

### Fixed
- SonarCloud: Empty except clauses, cognitive complexity, regex performance, duplicate literals

## [1.18.13] - 2026-08-14

### Changed
- Migrated CI to shared `venus-os-ci-toolkit` workflows (pinned SHA `8757623`)
- Auto-approve workflow updated for `4alvit` user/org
- Hardware watchdog failsafe (30 s heartbeat) resets ESS setpoint on telemetry loss

## [1.3.1] - 2026-03-29

### Added
- Home section with Recliner, Garage, Laundry controls
- Pending button state (black) until HA update
- Washer/Dryer sections with power/pause controls
- Large power values formatted as kW (e.g., 9.5kW)
- Dishwasher running time display

### Changed
- Merged Laundry section into Home section
- Improved button state handling

### Fixed
- Toggle buttons not responding
- DRY and ESS mode button colors
- Duration parsing for HH:MM:SS format

## [1.2.0] - 2026-03-27

### Added
- Optional EV, Water, Home Assistant sections
- Feature flags in config.py
- HTTP session pooling for HA
- Circuit breaker pattern for HA polling
- Graceful shutdown handling
- Periodic garbage collection

### Changed
- Improved 24/7 reliability
- Better error handling throughout

## [1.1.0] - 2026-03-26

### Added
- HTTPS support with SSL certificates
- Loop interval control in web UI
- Uptime display in footer
- Power limits override in web UI

### Changed
- Improved web interface design
- Better mobile responsiveness

## [1.0.0] - 2026-03-25

### Added
- Initial release
- Grid-zero feed-in control
- Split-phase compensation
- Web dashboard with real-time graphs
- Multiple operating modes
- Home Assistant integration
- D-Bus communication with Victron

[1.3.1]: https://github.com/victron-venus/inverter-control/releases/tag/v1.3.1
[1.3.0]: https://github.com/victron-venus/inverter-control/releases/tag/v1.3.0
[1.2.0]: https://github.com/victron-venus/inverter-control/releases/tag/v1.2.0
[1.1.0]: https://github.com/victron-venus/inverter-control/releases/tag/v1.1.0
[1.0.0]: https://github.com/victron-venus/inverter-control/releases/tag/v1.0.0
