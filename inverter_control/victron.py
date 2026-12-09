#!/usr/bin/env python3
"""
Victron D-Bus Interface
Fast D-Bus access for grid control and monitoring
"""

import json
import logging
import math
import os
import re

# Subprocess calls below use argument vectors with shell=False.
import subprocess  # nosec B404
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import (
    GRID_BACKUP_CONTROL_MAX_AGE_SECONDS,
    GRID_BACKUP_MAX_AGE_SECONDS,
    GRID_BACKUP_RECOVERY_SECONDS,
    GRID_BACKUP_SERVICE,
    GRID_EXPECTED_PHASES,
    GRID_EXPECTED_SERVICE,
    INVERTER_STATES,
    USE_GRID_SUBMETER_AS_BACKUP,
    USE_NATIVE_DBUS,
)
from .control_flags import CONTROL_FLAG_KEYS
from .dbus import VUE_RETRY_INITIAL_SECONDS, VUE_RETRY_MAX_SECONDS
from .dbus_native import SLOW_SET_TIMING_MS, NativeDbusClient
from .grid_backup import GridBackup, parse_backup_snapshot
from .grid_energy import STATE_FILE as GRID_ENERGY_STATE_FILE
from .grid_energy import GridEnergyLedger, parse_energy_snapshot, parse_meter_source
from .grid_telemetry import (
    GRID_PATHS,
    GridTelemetry,
    parse_grid_meter_snapshot,
    parse_grid_snapshot,
)
from .victron_parse import (
    calculate_battery_soc_from_voltage,
    parse_shunt_data_output,
    parse_system_data_output,
)
from .write_diagnostics import WriteDiagnostics

logger = logging.getLogger("inverter-control")

# D-Bus path constants
CONNECTED_PATH = "/Connected"
DC_CURRENT_PATH = "/Dc/0/Current"
SETTINGS_SERVICE = "com.victronenergy.settings"
TIME_ZONE_PATH = "/Settings/System/TimeZone"
_SETTINGS_PREFIX = "/Settings/"
HUB4_MODE_PATH = f"{_SETTINGS_PREFIX}CGwacs/Hub4Mode"
TOU_START_SETTING = "/Settings/InverterControl/TouExpensiveStartHour"
TOU_END_SETTING = "/Settings/InverterControl/TouExpensiveEndHour"


def _control_flag_setting_name(key: str) -> str:
    return "".join(part.capitalize() for part in key.split("_"))


# Mirror daemon flags for Venus UI / MQTT. Startup deliberately resets them;
# Settings values do not restore or control the daemon's in-process state.
CONTROL_FLAG_SETTINGS = {
    key: f"/Settings/InverterControl/{_control_flag_setting_name(key)}" for key in CONTROL_FLAG_KEYS
}

SYSTEM_SERVICE = "com.victronenergy.system"
GET_VALUE_METHOD = "com.victronenergy.BusItem.GetValue"
PRINT_REPLY_LITERAL = "--print-reply=literal"
PV_INVERTER_ENERGY_FORWARD_PATH = "/Ac/Energy/Forward"
PV_INVERTER_ENERGY_DAILY_PATH = "/Ac/Energy/Daily"
# Published by dbus-tasmota-pv >= 3.0 (Tasmota ENERGY.Yesterday)
PV_INVERTER_ENERGY_YESTERDAY_PATH = "/Energy/Daily/Yesterday"
AC_POWER_PATH = "/Ac/Power"
YIELD_POWER_PATH = "/Yield/Power"
# Battery daily energy is integrated from battery power (no D-Bus history on
# dbus-systemcalc-py based systems). State file survives service restarts.
BATTERY_ENERGY_STATE_FILE = "/data/inverter-control/battery_daily_energy.json"
BATTERY_ENERGY_PERSIST_INTERVAL = 30.0

# Battery chains with per-cell data, polled as full tree queries in the
# background. Reading each Cell/N/Voltage with a separate dbus-send subprocess
# (as get_battery_cell_data used to) is ~72 subprocess calls per cycle which
# blows the 5s cycle watchdog on a slow RPi.
BATTERY_CHAIN_1 = "com.victronenergy.battery.mqtt_chain1"
BATTERY_CHAIN_2 = "com.victronenergy.battery.mqtt_chain2"
BATTERY_CELL_SERVICES = [BATTERY_CHAIN_1, BATTERY_CHAIN_2]
# How often the background poller refreshes the cell-data cache.
CELL_DATA_POLL_INTERVAL = 30

# Fast inputs driven by BusItem PropertiesChanged signals instead of the 5Hz
# tree polls; the tree queries remain only as a slow reconciliation pass
# against missed events. gt/tt are derived (g1+g2 / t1+t2) like the parser.
SYSTEM_SIGNAL_PATHS = {
    "/Ac/Grid/L1/Power": "g1",
    "/Ac/Grid/L2/Power": "g2",
    "/Ac/Consumption/L1/Power": "t1",
    "/Ac/Consumption/L2/Power": "t2",
    "/Dc/Pv/Power": "pv_total",
}
# Bank V/I/P come straight from the SmartShunt — the ground-truth meter for
# the whole bank. The system/0 Dc/Battery aggregate only equals the shunt
# while virtual_chain is healthy (it is derived: shunt - chain1 - chain2),
# so reading the aggregate adds a failure mode without adding information.
# No fallback: if the shunt is missing the values stay at 0 until it is found.
SHUNT_SIGNAL_PATHS = {
    "/Dc/0/Voltage": "bv",
    "/Dc/0/Current": "bc",
    "/Dc/0/Power": "bp",
}
# Core keys hot-path consumers (calculate_setpoint, console format_line) index
# directly with []. The signal path updates _system_data one key at a time, so
# the cached dict can hold only a subset briefly at startup; get_system_data
# merges over these defaults so a partial cache never KeyErrors.
_SYSTEM_DATA_KEYS = frozenset({"g1", "g2", "gt", "t1", "t2", "tt", "bv", "bc", "bp"})
SHUNT_READ_MAX_AGE = 70.0  # two 30s reconciliation opportunities plus margin
# MPPT chargers, PV inverters and Vue acloads are signal-driven too;
# their single-value reads remain only as a slow reconciliation pass.
MPPT_SIGNAL_PATHS = {
    YIELD_POWER_PATH: "w",
    DC_CURRENT_PATH: "a",
}
PV_SIGNAL_PATHS = {"/Ac/Power": "p"}
ACLOAD_NAME_PATH = "/CustomName"
VEBUS_STATE_PATH = "/State"
VEBUS_INV_POWER_PATH = "/Devices/0/Ac/Inverter/P"
# While signals are healthy, hot tree polls run only this often
SIGNAL_RECONCILE_INTERVAL = 30.0
# Getter cache TTLs must exceed the worst-case background refresh cadence
# (UNHEALTHY_POLL_INTERVAL), or control-loop getters fall into sync reads.
GROUP_CACHE_TTL = 1.2
# When the signal path is down, tree polls back off from every 5Hz pass to
# this cadence (matches the control-thread staleness budget of ~1s).
UNHEALTHY_POLL_INTERVAL = 1.0
# Failed subscribe attempts are retried at this cadence (vebus may simply not
# be up yet during boot; a mid-run daemon drop needs faster repair than 60s).
SIGNAL_SETUP_RETRY_INTERVAL = 10.0
# A healthy-flagged path that produces no data for this long is treated as
# dead: subscriptions can silently vanish (daemon restart drops match rules),
# so the flag must be re-derived from observed traffic, not trusted forever.
SIGNAL_SILENCE_TIMEOUT = 10.0


class VictronDBus:
    """
    Fast D-Bus interface for Victron system.

    Reads/signals and writes use separate persistent dbus_fast connections
    and event loops, with the same confirmed dbus-send fallback. Telemetry
    callbacks and reconciliation cannot queue work on the writer's loop.
    """

    # Total dbus-send invocations (perf metric; class default covers
    # instances created without __init__, e.g. in tests)
    subprocess_calls = 0

    # Auto-rescan thresholds
    RESCAN_ERROR_THRESHOLD = 5  # Rescan after N consecutive errors
    RESCAN_INTERVAL_SECONDS = (
        1800  # Rescan every 30 minutes regardless (fallback for event-driven discovery)
    )
    RESCAN_COOLDOWN_SECONDS = 60  # Minimum time between error-triggered rescans
    # Timeout for the `dbus -y` service-listing subprocess. Generous: on a
    # heavily loaded GX the D-Bus daemon answers slowly (2 s timed out during
    # the 2026-08-27 load 5-7 incident), which was logged as a false
    # "discovery failed" every minute. Discovery runs off the control-loop hot
    # path, so a few seconds here does not delay setpoints.
    DISCOVERY_TIMEOUT = 5.0

    # Service health tracking: after N consecutive timeouts, back off
    SERVICE_FAIL_THRESHOLD = 3  # Consecutive failures before backing off
    SERVICE_BACKOFF_BASE = 10.0  # Initial backoff: 10s
    SERVICE_BACKOFF_MAX = 300.0  # Max backoff: 5 minutes
    # The system aggregate and the grid meter gate every control cycle; a long
    # exponential backoff there keeps the controller blind after recovery.
    CONTROL_CRITICAL_BACKOFF_MAX = 2.0
    SERVICE_PROBE_INTERVAL = 30.0  # How often to probe backed-off services

    def __init__(self, test_mode: bool = False):
        self._service_names: tuple[str, ...] = ()
        self._vebus_service: str | None = None
        self._shunt_service: str | None = None
        self._mppt_services: list = []
        self._consecutive_errors: int = 0
        self._last_scan_time: float = 0
        self._last_success_time: float = 0
        self._last_rescan_time: float = 0  # Cooldown tracker for error-triggered rescans
        self._dbus_lock = threading.Lock()
        self._shunt_lock = threading.RLock()
        self._shunt_generation = 0
        # Setpoint writes get their own lock so a telemetry read holding
        # _dbus_lock can never delay the control-loop write path.
        self._set_lock = threading.Lock()
        self.write_diagnostics = WriteDiagnostics()
        self._write_lock_timings = deque(maxlen=64)
        self._write_lock_timings_lock = threading.Lock()
        # Serializes background service discovery (startup, NameOwnerChanged on
        # the native signal thread, and the poll-thread rescan can otherwise
        # run overlapping `dbus -y` subprocesses and race the service maps).
        self._discovery_lock = threading.Lock()
        self._discovery_requested = threading.Event()
        # Persistent native D-Bus connection (None in test mode / disabled)
        self._native: NativeDbusClient | None = None
        self._native_write: NativeDbusClient | None = None
        # ESS mode rarely changes; cache it so the per-cycle dashboard read
        # doesn't cost 2 D-Bus roundtrips every loop.
        self._ess_selection_lock = threading.RLock()
        self._ess_mode_cache: dict[str, Any] | None = None
        self._ess_mode_cache_time: float = 0.0
        # Cache of discovered cell counts per chain service, so we don't probe
        # up to 16 cells every cycle once the real count is known.
        self._chain_cell_counts: dict[str, int] = {}
        # Cache for detailed battery chain cell data (DVCC), refreshed in the
        # background so the control loop never blocks on per-cell dbus calls.
        self._cached_battery_cell_data: dict[str, Any] = {}
        self._last_battery_cell_data_time: float = 0.0
        # Cache for MPPT data to reduce D-Bus calls
        self._cached_mppt_data: dict[str, dict[str, float]] = {}
        self._last_mppt_time: float = 0.0
        # Cache for PV inverter power
        self._cached_pv_powers: list = []
        self._last_pv_time: float = 0.0
        # Cache for battery chain SoC
        self._cached_battery_chain_socs: list = []
        self._last_battery_chain_soc_time: float = 0.0
        self._timestamped_battery_sources: set[str] = set()
        self._complete_battery_sources: set[str] = set()
        # Cache for inverter state
        self._cached_inverter_state: tuple[int, str] = (0, "Unknown")
        self._last_inverter_state_time: float = 0.0
        # Cache for acload (Emporia Vue) power channels: per-service reads
        # composed into the named {CustomName: power} view on demand
        self._acload_services: list = []
        self._acload_names: dict[str, str] = {}
        self._acload_powers_by_service: dict[str, float] = {}
        self._acload_retry_state: dict[str, tuple[float, float]] = {}
        self._acload_signal_generation: dict[str, int] = {}
        # Only protects short cache/retry updates, never D-Bus I/O or control writes.
        self._acload_lock = threading.Lock()
        self._last_acload_time: float = 0.0
        # Cache for discovered PV inverter services
        self._pv_inverter_services: list = []
        # Cache for daily/yesterday yields (MPPT + PV inverters) and battery daily energy
        self._cached_mppt_daily_yields: list[float] = []
        self._cached_pv_inverter_daily_yields: list[float] = []
        self._cached_mppt_yesterday_yields: list[float] = []
        self._cached_pv_inverter_yesterday_yields: list[float] = []
        self._cached_battery_daily_energy: tuple[float, float] = (0.0, 0.0)
        self._last_daily_yields_time: float = 0.0
        self._last_battery_daily_energy_time: float = 0.0
        # Cache for get_all_batteries() and get_mppt_chargers() - avoid 15+ D-Bus calls per cycle
        self._cached_all_batteries: list = []
        self._last_all_batteries_time: float = 0.0
        self._cached_mppt_chargers: list = []
        self._last_mppt_chargers_time: float = 0.0
        # Battery daily energy integration state (charge/discharge kWh)
        self._battery_energy_file = BATTERY_ENERGY_STATE_FILE
        self._battery_energy_date: int = 0
        self._battery_energy_last_time: float = 0.0
        self._battery_energy_last_persist: float = 0.0
        # Yesterday's totals, promoted from today's at the local-midnight rollover
        self._battery_energy_yesterday: tuple[float, float] = (0.0, 0.0)
        # Service health tracking: detect unresponsive D-Bus services
        # and back off to avoid 4+ second freezes from sequential timeouts.
        self._service_consecutive_fails: dict[str, int] = {}
        self._service_backoff_until: dict[str, float] = {}
        # Venus OS system clock runs UTC; user timezone lives in localsettings,
        # read lazily on first _local_today() (localsettings may lag at boot).
        self._tz_name: str = ""
        self._grid_energy = GridEnergyLedger(None if test_mode else GRID_ENERGY_STATE_FILE)
        self._grid_energy_generation = -1
        self._timezone_subscriptions_ready = False
        self._next_timezone_subscription_retry = 0.0
        self._grid_energy_timezone = ""
        self._grid_energy_timezone_revision = 0
        self._grid_energy_timezone_lock = threading.RLock()
        self._load_battery_daily_energy()

        self._test_mode = test_mode
        # D-Bus discovery failure log throttling (once per minute)
        self._last_discovery_failed_log: float = 0.0

        # One reconciliation interval plus the existing silence budget gives
        # unchanged values time to be revalidated without relying on shunt traffic.
        self._grid_telemetry = GridTelemetry(
            SIGNAL_RECONCILE_INTERVAL + SIGNAL_SILENCE_TIMEOUT,
            GRID_EXPECTED_SERVICE,
            GRID_EXPECTED_PHASES,
        )
        self._grid_backup = (
            GridBackup(
                GRID_BACKUP_SERVICE,
                GRID_BACKUP_MAX_AGE_SECONDS,
                GRID_BACKUP_RECOVERY_SECONDS,
                enabled=USE_GRID_SUBMETER_AS_BACKUP,
                control_max_age=GRID_BACKUP_CONTROL_MAX_AGE_SECONDS,
            )
            if GRID_BACKUP_SERVICE
            else None
        )
        self._next_backup_poll = 0.0

        if not test_mode and USE_NATIVE_DBUS:
            self._native = NativeDbusClient()
            # No telemetry subscriptions or reseeding hook on the writer.
            # Separate locks alone cannot isolate work on a shared event loop.
            self._native_write = NativeDbusClient(
                observe_write_send=True, write_diagnostics=self.write_diagnostics
            )
            # Set up NameOwnerChanged handler for service discovery
            self._native.add_name_owner_handler(self._on_name_owner_changed)

        # Signal-driven fast inputs (see SYSTEM_SIGNAL_PATHS)
        self._signal_paths_subscribed = False
        self._signal_handler_attached = False
        self._last_signal_reconcile = 0.0
        self._next_grid_retry: float | None = None
        self._last_signal_setup_try = 0.0
        self._last_signal_ok_monotonic: float | None = None
        self._next_unhealthy_poll = 0.0

        # Background polling thread (like HA does) - skip in test mode
        self._poll_thread: threading.Thread | None = None
        self._poll_stop_event = threading.Event()
        self._poll_interval = 0.2  # Poll at 5Hz, faster than control loop (3Hz)
        self._system_data: dict[str, Any] = {}  # Populated by background polling
        self._shunt_read_times: dict[str, float] = {}
        self._shunt_connected: bool | None = None
        if not test_mode:
            self._start_background_polling()

        self._discover_services()

    def _fast_targets(self) -> list[tuple[str, str]]:
        """(service, path) pairs for all signal-driven fast inputs."""
        targets = [
            (SYSTEM_SERVICE, path) for path in dict.fromkeys((*SYSTEM_SIGNAL_PATHS, *GRID_PATHS))
        ]
        if self._shunt_service:
            targets.append((self._shunt_service, CONNECTED_PATH))
            targets.extend((self._shunt_service, path) for path in SHUNT_SIGNAL_PATHS)
        if self._vebus_service:
            targets.append((self._vebus_service, VEBUS_STATE_PATH))
            targets.append((self._vebus_service, VEBUS_INV_POWER_PATH))
        for service in self._mppt_services:
            targets.extend((service, path) for path in MPPT_SIGNAL_PATHS)
        for service in self._pv_inverter_services:
            targets.extend((service, path) for path in PV_SIGNAL_PATHS)
        for service in self._acload_services:
            targets.append((service, ACLOAD_NAME_PATH))
            targets.append((service, AC_POWER_PATH))
        return targets

    def _setup_fast_signals(self):
        """Subscribe to BusItem change signals for the fast inputs and seed values.

        com.victronenergy.system (dbus-systemcalc-py) announces changes via the
        bulk ItemsChanged snapshot on "/" and not per-item signals, so both
        shapes are armed. Signals fire on change only, so current values are
        fetched once here; the reconnect hook re-seeds them after a drop."""
        if self._native is None:
            return
        self._last_signal_setup_try = time.time()
        if not self._signal_handler_attached:
            self._native.on_reconnect = self._seed_fast_values
            self._native.add_signal_handler(self._on_fast_signal)
            self._signal_handler_attached = True

        subscribed = [self._native.subscribe_service_items(SYSTEM_SERVICE)]
        if self._shunt_service:
            subscribed.append(self._native.subscribe_service_items(self._shunt_service))
        if self._vebus_service:
            # vebus is a C++ service; arm both signal shapes for it
            subscribed.extend(
                [
                    self._native.subscribe_service_items(self._vebus_service),
                    self._native.subscribe_busitem(self._vebus_service, VEBUS_STATE_PATH),
                    self._native.subscribe_busitem(self._vebus_service, VEBUS_INV_POWER_PATH),
                ]
            )
        # Discovered services (solarcharger C++, pvinverter/acload velib-python)
        for service in (*self._mppt_services, *self._pv_inverter_services, *self._acload_services):
            subscribed.append(self._native.subscribe_service_items(service))
        self._set_signals_healthy(all(subscribed))
        if all(subscribed):
            self._last_signal_ok_monotonic = time.monotonic()
        else:
            logger.debug(
                "Fast signal subscribe incomplete (%d/%d)", sum(subscribed), len(subscribed)
            )

        self._seed_fast_values()

    def _set_grid_energy_timezone(self, raw, *, revision=None):
        """Update display trust without changing the legacy control/battery timezone cache."""
        with self._grid_energy_timezone_lock:
            if revision is not None and revision != self._grid_energy_timezone_revision:
                return  # A newer signal/owner change wins over an in-flight settings read.
            self._grid_energy_timezone_revision += 1
            name = raw if isinstance(raw, str) else ""
            old = self._grid_energy_timezone
            self._grid_energy_timezone = name
            if name != old or not name:
                reason = "timezone_changed" if old else "awaiting_meter"
                self._grid_energy.invalidate(
                    reason if name else "timezone_unavailable",
                    reset=bool(old and name and old != name),
                )

    def _maintain_timezone_subscriptions(self):
        """Bounded display-worker repair; never invoked by the grid poll/control path."""
        if self._native is not None and not self._native.optional_subscriptions_healthy():
            self._timezone_subscriptions_ready = False
            self._set_grid_energy_timezone(None)
        now = time.monotonic()
        if now < self._next_timezone_subscription_retry:
            return
        if (
            self._native is not None
            and self._timezone_subscriptions_ready
            and self._grid_energy_timezone
        ):
            return
        self._next_timezone_subscription_retry = now + (
            SIGNAL_SETUP_RETRY_INTERVAL if self._native is not None else 60.0
        )
        if self._native is not None:
            bulk = self._native.subscribe_service_items(SETTINGS_SERVICE, required=False)
            item = self._native.subscribe_busitem(SETTINGS_SERVICE, TIME_ZONE_PATH, required=False)
            if not (bulk and item):
                return
            self._timezone_subscriptions_ready = True
        revision = self._grid_energy_timezone_revision
        raw = (
            self._native.get_value_connected(SETTINGS_SERVICE, TIME_ZONE_PATH, timeout=0.25)
            if self._native is not None
            else self._dbus_get(SETTINGS_SERVICE, TIME_ZONE_PATH)
        )
        self._set_grid_energy_timezone(raw, revision=revision)

    def _seed_fast_values(self):
        """Fetch current values for all subscribed paths (initial/reconnect)."""
        if self._native is None:
            return
        # A reconnect can miss a display timezone change; its worker reseeds.
        self._set_grid_energy_timezone(None)
        generation = self._grid_telemetry.generation
        grid_fields = self._native.get_values(SYSTEM_SERVICE)
        if isinstance(grid_fields, dict):
            applied_generation = self._replace_grid_snapshot(grid_fields, generation)
            if applied_generation is not None:
                self._system_data["_last_update"] = time.time()
                meter = self._grid_telemetry.selected_meter()
                if meter and not self._native.subscribe_service_items(meter):
                    self._set_signals_healthy(False)
                self._refresh_grid_meter(applied_generation)
        elif generation == self._grid_telemetry.generation:
            self._invalidate_grid_snapshot(generation, "System grid snapshot unavailable")
        self._schedule_grid_retry()
        for service, path in self._fast_targets():
            self._seed_fast_target(service, path)
        self._last_signal_reconcile = time.monotonic()

    def _signals_healthy(self) -> bool:
        """True when all fast-input subscriptions are armed on the live bus."""
        return bool(
            self._native is not None
            and self._signal_paths_subscribed
            and self._native.subscriptions_healthy()
        )

    def is_signals_healthy(self) -> bool:
        """Public view of fast-signal path health (for perf telemetry)."""
        return self._signals_healthy()

    def drain_write_timings(self) -> list[dict]:
        """Collect bounded diagnostics without reading or controlling devices."""
        samples = (
            list(self._native_write.drain_write_timings()) if self._native_write is not None else []
        )
        with self._write_lock_timings_lock:
            samples.extend(self._write_lock_timings)
            self._write_lock_timings.clear()
        return samples

    def drain_write_diagnostics(self) -> list[dict]:
        return self.write_diagnostics.drain()

    def _record_write_diagnostic(self, event, **context) -> None:
        try:
            self.write_diagnostics.record(event, **context)
        # Optional diagnostics must never interrupt hardware control or recovery.
        except Exception:  # nosec B110
            # Optional evidence cannot replace transport results or exceptions.
            pass

    def _record_write_lock_timing(self, requested: float, acquired: float) -> None:
        wait_ms = (acquired - requested) * 1000.0
        if wait_ms < SLOW_SET_TIMING_MS:
            return
        sample = {
            "phase": "write_lock",
            "clock": "monotonic",
            "pid": os.getpid(),
            "caller_native_tid": threading.get_native_id(),
            "anchors": {"lock_requested_at": requested, "lock_acquired_at": acquired},
            "lock_wait_ms": round(wait_ms, 3),
        }
        # The performance worker may be descheduled while draining. Never
        # delay a control write for optional diagnostics; losing a sample is OK.
        if not self._write_lock_timings_lock.acquire(blocking=False):
            return
        try:
            self._write_lock_timings.append(sample)
        finally:
            self._write_lock_timings_lock.release()

    def request_stop(self) -> None:
        self._poll_stop_event.set()

    def stop_polling(self, timeout: float = 1.0) -> bool:
        self.request_stop()
        if self._poll_thread:
            self._poll_thread.join(timeout=max(0.0, timeout))
        return self._poll_thread is None or not self._poll_thread.is_alive()

    def close(self, timeout: float = 1.0) -> bool:
        """Confirm polling stopped and native close requested, not loop exit."""
        if not self.stop_polling(timeout=timeout):
            return False
        for client in (self._native_write, self._native):
            if client is not None:
                client.close()
        return True

    def _set_signals_healthy(self, value: bool) -> None:
        """Update subscription flag; log each healthy<->unhealthy flip once."""
        if value == self._signal_paths_subscribed:
            return
        self._signal_paths_subscribed = value
        if value:
            logger.info("Fast signal path healthy: subscriptions armed")
        else:
            logger.warning("Fast signal path unhealthy: tree polling fallback engaged")

    def _on_fast_signal(self, service: str | None, path: str, raw: str | None):
        """BusItem change handler: routes one payload into the caches."""
        self._apply_fast_value(service, path, raw)

    def _apply_fast_value(self, service: str | None, path: str, raw: str | None):
        """Apply one fast-input reading (signal or seed fetch) to the caches.

        Routing is by (service, path), never path alone: vebus's bulk
        ItemsChanged snapshot carries its own /Dc/0/{Power,Current,Voltage}
        items whose values are the Multi's coarse DC accounting, not the
        SmartShunt's bank truth — a path-only route let them overwrite bp/bc/bv
        every snapshot and made battery power flicker between two realities.
        """
        if service == SETTINGS_SERVICE and path == TIME_ZONE_PATH:
            self._set_grid_energy_timezone(raw)
            return
        with self._shunt_lock:
            if self._apply_shunt_value_locked(service, path, raw):
                return
        meter_updated = self._update_grid_fast_value(service, path, raw)
        if raw is None or meter_updated:
            return
        if service == SYSTEM_SERVICE:
            key = SYSTEM_SIGNAL_PATHS.get(path)
        elif service is not None and service == self._shunt_service:
            key = SHUNT_SIGNAL_PATHS.get(path)
        elif service is not None and service == self._vebus_service:
            self._apply_vebus_fast_value(path, raw)
            # Observed traffic proves the signal path alive; see _poll_all.
            self._last_signal_ok_monotonic = time.monotonic()
            return
        elif service is not None and self._apply_group_value(service, path, raw):
            # Polled-group value (MPPT/PV/acload) routed; observed traffic
            # proves the signal path alive; see _poll_all.
            self._last_signal_ok_monotonic = time.monotonic()
            return
        else:
            return  # unknown sender: not a subscribed fast input, ignore
        if key is None:
            return
        self._apply_numeric_system_value(key, raw)

    def _seed_fast_target(self, service: str, path: str) -> None:
        """Apply a seed only while its SmartShunt generation is still current."""
        if service == SYSTEM_SERVICE and path in GRID_PATHS:
            return
        token = self._shunt_token() if service == self._shunt_service else None
        raw = self._native.get_value(service, path)
        if token is None:
            self._apply_fast_value(service, path, raw)
        else:
            with self._shunt_lock:
                if token == self._shunt_token():
                    self._apply_fast_value(service, path, raw)

    def _apply_shunt_value_locked(self, service, path, raw) -> bool:
        """Apply SmartShunt readings while the caller holds the observation lock."""
        if service is None or service != self._shunt_service:
            return False
        if path == CONNECTED_PATH:
            self._shunt_generation += 1
            self._shunt_connected = self._optional_float(raw) == 1
            if not self._shunt_connected:
                self._clear_shunt_data()
            return True
        key = SHUNT_SIGNAL_PATHS.get(path)
        if key:
            self._shunt_generation += 1
            if self._shunt_connected is False:
                return True
            value = self._optional_float(raw)
            if key == "bv" and value is not None and value <= 0:
                value = None
            self._system_data[key] = round(value) if key == "bp" and value is not None else value
            self._shunt_read_times[key] = time.monotonic()
            self._system_data["_last_update"] = time.time()
            self._last_signal_ok_monotonic = time.monotonic()
            return True
        return False

    def _update_grid_fast_value(self, service, path, raw) -> bool:
        """Update grid data and energy validity under the existing timezone lock."""
        meter_updated = False
        with self._grid_energy_timezone_lock:
            generation = self._grid_telemetry.generation
            if service == SYSTEM_SERVICE and path in GRID_PATHS:
                old_meter = self._grid_telemetry.selected_meter()
                self._grid_telemetry.update(path, raw)
                if self._grid_telemetry.selected_meter() != old_meter:
                    self._discovery_requested.set()
            else:
                meter_updated = self._grid_telemetry.update_meter(service, path, raw)
            if self._grid_telemetry.generation != generation:
                self._grid_energy.invalidate()
        return meter_updated

    def _apply_vebus_fast_value(self, path: str, raw) -> None:
        """Update the inverter cache from one recognized VE.Bus path."""
        if path == VEBUS_STATE_PATH:
            code = int(float(raw))
            self._cached_inverter_state = (code, INVERTER_STATES.get(code, f"? ({code})"))
            self._last_inverter_state_time = time.time()
        elif path == VEBUS_INV_POWER_PATH:
            self._system_data["inv_power"] = int(float(raw))

    def _apply_numeric_system_value(self, key: str, raw) -> None:
        """Store a numeric system reading and refresh its derived totals."""
        # Observed traffic proves the signal path alive; see _poll_all.
        self._last_signal_ok_monotonic = time.monotonic()
        now = time.time()
        try:
            val = float(raw)
            if not math.isfinite(val):
                return
            self._system_data[key] = round(val) if key not in ("bv", "bc") else val
            self._system_data["gt"] = int(
                self._system_data.get("g1", 0) + self._system_data.get("g2", 0)
            )
            self._system_data["tt"] = int(
                self._system_data.get("t1", 0) + self._system_data.get("t2", 0)
            )
            self._system_data["_last_update"] = now
        except (ValueError, TypeError):
            pass  # non-numeric payload (e.g. NULL variant); next event fixes it

    def _battery_observation(self, data: dict, key: str, now: float):
        """Normalize one reading without changing the aggregate availability reason."""
        value = self._optional_float(data.get(key))
        observed = self._shunt_read_times.get(key)
        age = now - observed if observed is not None else None
        stale = age is not None and not 0 <= age <= SHUNT_READ_MAX_AGE
        if stale:
            value = None
        if key == "bv" and value is not None and value <= 0:
            value = None
        return value, age, stale

    def _cached_system_snapshot(self) -> dict[str, Any]:
        """Pair cached readings with their current battery and grid validity."""
        # The signal path can update _system_data one key at a time, so on
        # the very first cycle the cached dict may hold only a subset of
        # keys. Merge over full defaults so hot-path consumers (which index
        # g1/g2/t1/t2/gt/tt/bv/bc/bp directly) never KeyError on startup.
        data = dict(self._system_data)
        for k in _SYSTEM_DATA_KEYS:
            data.setdefault(k, None if k in SHUNT_SIGNAL_PATHS.values() else 0)
        self._merge_battery_status(data)
        self._merge_grid_status(data)
        return data

    def _ess_mode_description(self, hub4_mode, bl_state) -> tuple[str, bool]:
        """Describe the observed ESS profile without issuing additional reads."""
        if hub4_mode == 3:
            mode_name = "External control"
            is_external = True
        elif hub4_mode in (1, 2):
            is_external = False
            if bl_state in (0, 10, 11, 12):
                mode_name = "Optimized without BatteryLife"
            elif bl_state == 9:
                mode_name = "Keep batteries charged"
            elif bl_state in range(1, 9):
                mode_name = "Optimized (BatteryLife)"
            else:
                mode_name = "Unknown ESS profile"
        else:
            mode_name = f"Unknown ({hub4_mode})"
            is_external = False

        return mode_name, is_external

    def _ess_mode_writes(self, mode: str, battery_life_path: str) -> list[tuple[str, str, int]]:
        """Validate and plan ESS writes while the selection lock is held."""
        if mode in ("off", "on"):
            service = self._vebus_service
            if not service or self._dbus_get(service, "/ModeIsAdjustable") != "1":
                raise RuntimeError("Inverter switch is unavailable or not adjustable")
            writes = [(service, "/Mode", 4 if mode == "off" else 3)]
        else:
            raw = self._dbus_get(SETTINGS_SERVICE, HUB4_MODE_PATH)
            if raw not in ("1", "2", "3"):
                raise RuntimeError("Current ESS settings are unavailable")
            if mode == "external_control":
                writes = [(SETTINGS_SERVICE, HUB4_MODE_PATH, 3)]
            else:
                value = {
                    "optimized_with_battery_life": 1,
                    "optimized_without_battery_life": 10,
                    "keep_batteries_charged": 9,
                }[mode]
                # Preserve phase compensation mode 2 when already selected.
                # Write the profile first; a rejection must not enable another profile.
                writes = [
                    (SETTINGS_SERVICE, battery_life_path, value),
                    (SETTINGS_SERVICE, HUB4_MODE_PATH, 2 if raw == "2" else 1),
                ]
        return writes

    def _query_battery(self, service: str, name: str) -> dict[str, Any]:
        quality = self._battery_source_status(service)
        if not quality["available"]:
            return {
                "name": name,
                "voltage": None,
                "current": None,
                "power": None,
                "soc": None,
                "state": "Unknown",
                "time_to_go": "",
                "time_to_go_sec": None,
                **quality,
            }
        current = self._optional_float(self._dbus_get(service, DC_CURRENT_PATH))
        state = self._battery_state(current)
        ttg_sec = None
        # Native-only: these chain/virtual battery services do not export
        # /TimeToGo, so a dbus-send fallback would fail too — but at 0.5s x
        # chain under _dbus_lock, causing the update_state tail spikes.
        ttg_raw = self._dbus_get_native_only(service, "/TimeToGo")
        if ttg_raw is not None:
            try:
                ttg_sec = max(0, int(float(ttg_raw)))
            except (TypeError, ValueError, OverflowError):
                ttg_sec = None
        voltage = self._optional_float(self._dbus_get(service, "/Dc/0/Voltage"))
        voltage = voltage if voltage is not None and voltage > 0 else None
        soc = self._optional_float(self._dbus_get(service, "/Soc"))
        soc = soc if soc is not None and 0 <= soc <= 100 else None
        if voltage is None or current is None:
            quality.update(available=False, reason="incomplete")
        return {
            "name": name,
            "voltage": voltage,
            "current": current,
            "power": self._optional_float(self._dbus_get(service, "/Dc/0/Power")),
            "soc": soc,
            "state": state,
            "time_to_go": self._format_time_to_go(ttg_sec or 0, state),
            "time_to_go_sec": ttg_sec,
            **quality,
        }

    def _apply_group_value(self, service: str | None, path: str, raw: str) -> bool:
        """Route one polled-group reading (MPPT/PV/acload) into its cache.

        Returns False for senders outside these groups so the caller ignores
        them; True means routed — even for unparseable payloads, which still
        prove the sender's match rules are alive."""
        if service is None or not self._known_group_service(service):
            return False
        if service in self._acload_services and path == ACLOAD_NAME_PATH:
            self._acload_names[service] = raw.strip()
            return True  # string payload; handled before the numeric parse below
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return True  # NULL variant etc.; next event carries a real value
        if service in self._mppt_services and path in MPPT_SIGNAL_PATHS:
            self._apply_mppt_value(service, path, val)
        elif service in self._pv_inverter_services and path in PV_SIGNAL_PATHS:
            self._apply_pv_value(service, val)
        elif service in self._acload_services and path == AC_POWER_PATH:
            self._apply_acload_value(service, raw, val)
        else:
            return False  # subscribed sender, but a path we don't track
        return True

    def _known_group_service(self, service: str) -> bool:
        """Whether a sender belongs to one of the polled MPPT/PV/acload groups."""
        return (
            service in self._mppt_services
            or service in self._pv_inverter_services
            or service in self._acload_services
        )

    def _apply_mppt_value(self, service: str, path: str, val: float) -> None:
        slot = self._cached_mppt_data.setdefault(
            f"mppt{self._mppt_services.index(service)}", {"w": 0.0, "a": 0.0}
        )
        slot[MPPT_SIGNAL_PATHS[path]] = val
        self._last_mppt_time = time.time()

    def _apply_pv_value(self, service: str, val: float) -> None:
        idx = self._pv_inverter_services.index(service)
        powers = list(self._cached_pv_powers)
        while len(powers) <= idx:
            powers.append(0.0)
        powers[idx] = val
        self._cached_pv_powers = powers[: len(self._pv_inverter_services)]
        self._last_pv_time = time.time()

    def _apply_acload_value(self, service: str, raw, val: float) -> None:
        if isinstance(raw, bool) or not math.isfinite(val):
            return
        with self._acload_lock:
            self._acload_signal_generation[service] = (
                self._acload_signal_generation.get(service, 0) + 1
            )
            self._acload_powers_by_service[service] = val
            self._acload_retry_state.pop(service, None)
            self._last_acload_time = time.time()

    def _compose_acload_powers(self) -> dict[str, float]:
        """Named {CustomName: power} view of the per-service acload caches."""
        return {
            self._acload_names[svc]: self._acload_powers_by_service[svc]
            for svc in self._acload_services
            if svc in self._acload_names and svc in self._acload_powers_by_service
        }

    def _discover_services(self):
        """Discover VE.Bus, MPPT, acload, and PV inverter services.

        Runs a blocking `dbus -y` subprocess (bounded by DISCOVERY_TIMEOUT) that
        takes the discovery lock; concurrent callers (startup, NameOwnerChanged,
        poll-thread rescan) are skipped rather than queued so a slow daemon never
        piles up overlapping subprocesses. Must NOT be called while holding
        _dbus_lock."""

        if not self._discovery_lock.acquire(blocking=False):
            # Another discovery is already in flight; skip rather than queue so
            # a loaded daemon can't trigger a backlog of duplicate scans.
            return
        try:
            self._last_scan_time = time.time()
            result = self._run_discovery_command()
            if result is None:
                return

            self._apply_discovery(result.stdout)
            self._consecutive_errors = 0

            if self._native is not None:
                # Service set changed: re-arm subscriptions and force an
                # immediate reconcile so fresh services seed their caches.
                self._last_signal_reconcile = 0.0
                self._setup_fast_signals()
        except Exception as e:
            self._log_discovery_failure(e)
        finally:
            self._discovery_lock.release()

    def _run_discovery_command(self):
        """Run `dbus -y`; returns the completed process or None on failure."""
        try:
            # Repository-controlled argv; no shell interpolation or external command text.
            return subprocess.run(  # nosec B603
                ["/usr/bin/dbus", "-y"],
                capture_output=True,
                text=True,
                timeout=self.DISCOVERY_TIMEOUT,
                check=False,
            )
        except Exception as e:
            self._log_discovery_failure(e)
            return None

    def _apply_discovery(self, stdout: str):
        """Update the service maps from a `dbus -y` listing and log changes."""
        old_vebus = self._vebus_service
        old_shunt = self._shunt_service
        lines = stdout.strip().split("\n")
        self._service_names = tuple(sorted(line.strip() for line in lines if line.strip()))

        (
            self._vebus_service,
            self._mppt_services,
            self._acload_services,
            self._pv_inverter_services,
            battery_candidates,
        ) = self._process_discovered_lines(lines)
        self._mppt_services.sort()
        self._acload_services.sort()
        self._pv_inverter_services.sort()

        # The SmartShunt's bus-name suffix (ttyUSB4 today) can change
        # across GX reboots, so match by ProductName, never by instance.
        selected_shunt = None
        for candidate in battery_candidates:
            if "shunt" in self._read_product_name(candidate).lower():
                selected_shunt = candidate
                break
        with self._shunt_lock:
            self._shunt_service = selected_shunt
            if old_shunt != self._shunt_service:
                self._clear_shunt_data()
                self._shunt_connected = None
        self._log_service_changes(old_vebus, old_shunt)

    def get_service_names(self) -> tuple[str, ...]:
        """Return the current background-discovery snapshot without bus I/O."""
        return self._service_names

    def _log_service_changes(self, old_vebus, old_shunt):
        """Print service discovery changes to the console."""
        if old_vebus and self._vebus_service and old_vebus != self._vebus_service:
            print(f"  [D-Bus] VE.Bus service changed: {old_vebus} -> {self._vebus_service}")
        elif not old_vebus and self._vebus_service:
            print(f"  [D-Bus] VE.Bus service found: {self._vebus_service}")

        if old_shunt != self._shunt_service:
            if self._shunt_service:
                print(f"  [D-Bus] SmartShunt service found: {self._shunt_service}")
            else:
                print("  [D-Bus] SmartShunt service not found")

        if self._acload_services:
            print(f"  [D-Bus] acload services found: {len(self._acload_services)}")

        if self._pv_inverter_services:
            print(f"  [D-Bus] PV inverters found: {self._pv_inverter_services}")

    def _log_discovery_failure(self, e):
        """Throttled discovery-failure log (once per minute)."""
        now = time.time()
        if now - self._last_discovery_failed_log >= 60.0:
            logger.debug("D-Bus service discovery failed: %s", e)
            self._last_discovery_failed_log = now

    def _process_discovered_lines(self, lines):
        """Process the lines from dbus -y to discover services."""
        vebus_service = None
        mppt_services = []
        acload_services = []
        pv_inverter_services = []
        battery_candidates = []
        for line in lines:
            if "com.victronenergy.vebus" in line:
                vebus_service = line.strip()
            elif "com.victronenergy.solarcharger" in line:
                mppt_services.append(line.strip())
            elif "com.victronenergy.acload" in line:
                acload_services.append(line.strip())
            elif "com.victronenergy.pvinverter." in line:
                pv_inverter_services.append(line.strip())
            elif "com.victronenergy.battery." in line:
                battery_candidates.append(line.strip())
        return (
            vebus_service,
            mppt_services,
            acload_services,
            pv_inverter_services,
            battery_candidates,
        )

    def _check_rescan_needed(self) -> bool:
        """Check if D-Bus rescan is needed and perform it if so.
        IMPORTANT: This must NOT be called while holding _dbus_lock,
        as _discover_services() runs a blocking subprocess (dbus -y)
        that would prevent the main control loop from acquiring the lock."""

        now = time.time()

        if self._discovery_requested.is_set():
            self._discovery_requested.clear()
            self._discover_services()
            return True

        # Rescan if too many consecutive errors (with cooldown to prevent storm)
        if self._consecutive_errors >= self.RESCAN_ERROR_THRESHOLD:
            if now - self._last_rescan_time < self.RESCAN_COOLDOWN_SECONDS:
                return False  # Too soon for another error-triggered rescan
            print(f"  [D-Bus] Rescanning after {self._consecutive_errors} errors...")
            self._last_rescan_time = now
            self._discover_services()
            return True

        # Periodic rescan
        if now - self._last_scan_time > self.RESCAN_INTERVAL_SECONDS:
            self._discover_services()
            return True

        return False

    def _on_name_owner_changed(self, service_name: str, old_owner: str, new_owner: str):
        """Handle NameOwnerChanged signals to trigger service discovery when services appear/disappear.

        This replaces the periodic RESCAN_INTERVAL_SECONDS timer with event-driven discovery.
        We trigger discovery when:
        - A service gains an owner (appears on the bus)
        - A service loses its owner (disappears from the bus)
        """
        with self._shunt_lock:
            if service_name == self._shunt_service:
                self._shunt_connected = False
                self._clear_shunt_data()
        with self._grid_energy_timezone_lock:
            grid_changed = self._grid_telemetry.owner_changed(service_name)
            if grid_changed:
                self._grid_energy.invalidate()
        if service_name == SETTINGS_SERVICE:
            self._set_grid_energy_timezone(None)
        if self._grid_backup and service_name == self._grid_backup.service:
            self._grid_backup.invalidate()
        # Only trigger discovery for services we care about
        tracked_services = {
            SYSTEM_SERVICE,
            SETTINGS_SERVICE,
            BATTERY_CHAIN_1,
            BATTERY_CHAIN_2,
        }

        # Also check for any ve bus, mptt, ac load, or pv inverter services
        if service_name.startswith(
            (
                "com.victronenergy.vebus",
                "com.victronenergy.solarcharger",
                "com.victronenergy.acload",
                "com.victronenergy.pvinverter.",
                "com.victronenergy.battery.",
                "com.victronenergy.ev.",
                "com.victronenergy.evcharger.",
            )
        ):
            tracked_services.add(service_name)

        if service_name in tracked_services or grid_changed:
            logger.debug(f"NameOwnerChanged: {service_name} {old_owner} -> {new_owner}")
            # Discovery performs synchronous reads; never block the D-Bus loop.
            self._discovery_requested.set()

    def _start_background_polling(self):
        """Start background polling thread to keep D-Bus data fresh"""
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return

        self._poll_stop_event.clear()
        self._poll_thread = threading.Thread(
            target=self._poll_loop, daemon=True, name="VictronDBusPoll"
        )
        self._poll_thread.start()
        logger.debug("Background D-Bus polling started")

    def _poll_loop(self):
        """Background polling loop - fetches all D-Bus data periodically"""
        while not self._poll_stop_event.is_set():
            start = time.monotonic()
            try:
                # Check for rescan OUTSIDE the lock to avoid blocking main thread
                self._check_rescan_needed()
                self._poll_all()
            except Exception as e:
                logger.debug("Background poll error: %s", e)

            elapsed = time.monotonic() - start
            sleep_time = max(0.0, self._poll_interval - elapsed)
            if sleep_time > 0:
                self._poll_stop_event.wait(sleep_time)

    def _poll_all(self):
        """Poll all D-Bus data in one pass"""
        self._poll_grid_backup()

        # A healthy-flagged path that has gone silent is lying: match rules
        # can vanish on a daemon restart without any error surfacing. Re-derive
        # the flag from observed traffic so repair (and the health metric)
        # engage during mid-run outages, not only after boot failures.
        if (
            self._signals_healthy()
            and self._last_signal_ok_monotonic is not None
            and time.monotonic() - self._last_signal_ok_monotonic > SIGNAL_SILENCE_TIMEOUT
        ):
            logger.warning("No fast-signal data for %.0fs - resubscribing", SIGNAL_SILENCE_TIMEOUT)
            self._set_signals_healthy(False)

        # Fast inputs (grid/battery/inverter) arrive via PropertiesChanged
        # signals while subscriptions are healthy; tree polls then only
        # reconcile every SIGNAL_RECONCILE_INTERVAL against missed events.
        if self._signals_healthy():
            if time.monotonic() - self._last_signal_reconcile >= SIGNAL_RECONCILE_INTERVAL:
                self._poll_system_data()
                self._poll_shunt_data()
                self._poll_inverter_power()
                self._reconcile_mppt_data()
                self._reconcile_pv_power()
                self._reconcile_acload_power()
                self._last_signal_reconcile = time.monotonic()
            elif self._next_grid_retry is not None and time.monotonic() >= self._next_grid_retry:
                # A failed authoritative read latches grid invalid even while
                # signals continue. Recover the full snapshot promptly, with
                # the same service backoff as ordinary reconciliation.
                self._poll_system_data()
        else:
            if (
                self._native is not None
                and time.time() - self._last_signal_setup_try > SIGNAL_SETUP_RETRY_INTERVAL
            ):
                self._setup_fast_signals()  # retry failed subscriptions (e.g. boot)
            # Tree polls, throttled: a dbus-send spawn per 5Hz pass was the
            # storm behind the watchdog restart loop. Native-first reconciles
            # ride along so no cache goes stale while signals are down.
            now_mono = time.monotonic()
            if now_mono >= self._next_unhealthy_poll:
                self._next_unhealthy_poll = now_mono + UNHEALTHY_POLL_INTERVAL
                self._poll_system_data()
                self._poll_shunt_data()
                self._poll_inverter_power()
                self._reconcile_mppt_data()
                self._reconcile_pv_power()
                self._reconcile_acload_power()

        # Poll battery chain SoCs (already fork-free native reads)
        self._poll_battery_chain_socs()

        # Poll inverter state (native-first; keeps the main-thread getter pure-cache)
        self._poll_inverter_state()

        # Gated group reconciles (MPPT/PV/acload) run every pass in the
        # BACKGROUND thread. Signals keep _last_*_time fresh while responsive;
        # the gate skips redundant work then. When signals are quiet, the cache
        # timestamp goes stale and this refresh happens HERE instead of the main
        # control thread falling into a synchronous reconcile in a getter.
        self._reconcile_groups_if_stale()

        # Poll battery chain cell data (throttled to every 30s)
        self._poll_battery_cell_data_tree()

        # Poll daily yields and battery energy (throttled to every 5s)
        self._poll_daily_yields()
        self._poll_battery_daily_energy()

    def _poll_grid_backup(self):
        """One coherent, bounded submeter read per second, off the control thread."""
        backup = self._grid_backup
        if backup is None or time.monotonic() < self._next_backup_poll:
            return
        self._next_backup_poll = time.monotonic() + 1.0
        generation = backup.generation
        if self._native is not None:
            fields = self._native.get_items_values(backup.service, timeout=0.5)
        else:
            output = self._safe_subprocess(
                [
                    "dbus-send",
                    "--system",
                    "--print-reply",
                    f"--dest={backup.service}",
                    "/",
                    "com.victronenergy.BusItem.GetItems",
                ],
                timeout=0.5,
            )
            fields = parse_backup_snapshot(output) if output else None
        backup.replace(fields, generation)

    def _reconcile_groups_if_stale(self):
        """Refresh MPPT/PV/acload/ESS/battery caches in the poll thread when their
        getter cache TTL has lapsed. Keeps the control loop getters pure-cache:
        the main thread never performs a synchronous reconcile."""
        now = time.time()
        if self._mppt_services and now - self._last_mppt_time >= GROUP_CACHE_TTL:
            self._reconcile_mppt_data()
        if self._pv_inverter_services and now - self._last_pv_time >= GROUP_CACHE_TTL:
            self._reconcile_pv_power()
        # A healthy sibling's signals must not postpone an offline channel's probe.
        retry_now = time.monotonic()
        with self._acload_lock:
            acload_retry_due = any(
                retry_now >= retry[0] for retry in self._acload_retry_state.values()
            )
        if self._acload_services and (
            now - self._last_acload_time >= GROUP_CACHE_TTL or acload_retry_due
        ):
            self._reconcile_acload_power()
        if self._ess_mode_cache and now - self._ess_mode_cache_time >= 5.0:
            self._reconcile_ess_mode()
        if (self._cached_all_batteries or self._last_all_batteries_time == 0) and (
            now - self._last_all_batteries_time >= 2.0
        ):
            self._reconcile_all_batteries()

    def _poll_system_data(self):
        """Reconcile one coherent snapshot without spawning a CLI on the native path."""
        self._read_system_snapshot()
        self._schedule_grid_retry()

    def _schedule_grid_retry(self):
        """Keep every authoritative-read path eligible for prompt grid recovery."""
        self._next_grid_retry = (
            None
            if self._grid_telemetry.snapshot()["_grid_valid"]
            else time.monotonic() + UNHEALTHY_POLL_INTERVAL
        )

    def _replace_grid_snapshot(self, fields, generation):
        """Record selection gaps immediately, even if no display read occurs between replies."""
        with self._grid_energy_timezone_lock:
            previous = self._grid_telemetry.selected_meter_identity()
            applied = self._grid_telemetry.replace(fields, generation)
            current = self._grid_telemetry.selected_meter_identity()
            if applied is not None and (current is None or current != previous):
                self._grid_energy.invalidate()
            return applied

    def _invalidate_grid_snapshot(self, generation, reason):
        """An old failed reply must not invalidate a newer accepted observation."""
        with self._grid_energy_timezone_lock:
            if generation == self._grid_telemetry.generation:
                self._grid_telemetry.unavailable(reason)
                self._grid_energy.invalidate()

    def _read_system_snapshot(self):
        generation = self._grid_telemetry.generation
        fields, deadline = self._native_reconciliation_read(SYSTEM_SERVICE)
        if fields is not None:
            parsed = dict.fromkeys(SYSTEM_SIGNAL_PATHS.values(), 0)
            parsed.update(
                {
                    key: int(value)
                    for key, value in self._snapshot_numbers(fields, SYSTEM_SIGNAL_PATHS).items()
                }
            )
            parsed["gt"] = parsed["g1"] + parsed["g2"]
            parsed["tt"] = parsed["t1"] + parsed["t2"]
            applied_generation = self._replace_grid_snapshot(fields, generation)
            if applied_generation is not None:
                self._refresh_grid_meter(applied_generation)
            self._system_data.update(parsed)
            self._system_data["_last_update"] = time.time()
            return
        output = self._reconciliation_fallback(
            [
                "dbus-send",
                "--system",
                "--print-reply",
                f"--dest={SYSTEM_SERVICE}",
                "/",
                GET_VALUE_METHOD,
            ],
            service=SYSTEM_SERVICE,
            deadline=deadline,
        )
        if output:
            self._parse_system_data(output, generation)
        elif generation == self._grid_telemetry.generation:
            self._invalidate_grid_snapshot(generation, "System grid read unavailable")

    def _parse_system_data(self, output: str, generation: int | None = None):
        """Parse system data from tree query output using shared parser"""
        parsed = parse_system_data_output(output)
        applied_generation = self._replace_grid_snapshot(parse_grid_snapshot(output), generation)
        if applied_generation is not None:
            self._refresh_grid_meter(applied_generation)
        self._system_data.update(parsed)
        self._system_data["_last_update"] = time.time()

    def _refresh_grid_meter(self, generation: int):
        """Revalidate the selected external meter without using inverter input flags."""
        meter = self._grid_telemetry.selected_meter()
        if not meter:
            with self._grid_energy_timezone_lock:
                if generation == self._grid_telemetry.generation:
                    self._grid_energy.invalidate()
            return
        fields, deadline = self._native_reconciliation_read(meter)
        if not isinstance(fields, dict):
            output = self._reconciliation_fallback(
                [
                    "dbus-send",
                    "--system",
                    "--print-reply",
                    f"--dest={meter}",
                    "/",
                    GET_VALUE_METHOD,
                ],
                service=meter,
                deadline=deadline,
            )
            fields = (
                (parse_grid_meter_snapshot(output) | parse_energy_snapshot(output))
                if output
                else None
            )
        # Timestamp the full reply, never individual change signals: unchanged
        # counters are fresh when read again. The existing generation guard
        # rejects replies acquired across owner or source changes.
        observed_at, observed_mono = time.time(), time.monotonic()
        with self._grid_energy_timezone_lock:
            current = generation == self._grid_telemetry.generation
            accepted = self._grid_telemetry.replace_meter(meter, fields, generation)
            source = parse_meter_source(meter, fields) if isinstance(fields, dict) else None
            identity_matches = (
                source is not None
                and self._grid_telemetry.selected_meter_identity()
                == (source["service"], source["device_instance"])
            )
            if accepted and identity_matches:
                self._grid_energy.observe(
                    meter,
                    fields,
                    self._grid_energy_timezone,
                    observed_at=observed_at,
                    observed_mono=observed_mono,
                )
                self._grid_energy_generation = generation + 1
            elif current:
                # Record the gap at acquisition time; waiting for a display getter
                # would allow an unchanged midnight bracket to span a failed read.
                self._grid_energy.invalidate()

    def _poll_shunt_data(self):
        """Poll bank V/I/P from the SmartShunt service (tree query)."""
        token = self._shunt_token()
        service, _generation = token
        if not service:
            self._commit_shunt_snapshot(token, None, {})
            return
        fields, deadline = self._native_reconciliation_read(service)
        if fields is not None:
            parsed = self._snapshot_numbers(fields, SHUNT_SIGNAL_PATHS)
            if "bp" in parsed:
                parsed["bp"] = int(parsed["bp"])
            connected = fields.get(CONNECTED_PATH)
            self._commit_shunt_snapshot(
                token, None if connected is None else self._optional_float(connected) == 1, parsed
            )
            return
        output = self._reconciliation_fallback(
            [
                "dbus-send",
                "--system",
                "--print-reply",
                f"--dest={service}",
                "/",
                GET_VALUE_METHOD,
            ],
            service=service,
            deadline=deadline,
        )
        if output:
            self._commit_shunt_snapshot(
                token, self._tree_bool(output, "Connected"), parse_shunt_data_output(output)
            )
        else:
            self._commit_shunt_snapshot(token, None, {})

    def _shunt_token(self) -> tuple[str | None, int]:
        """Identify the source and latest observation before starting a read."""
        with self._shunt_lock:
            return self._shunt_service, self._shunt_generation

    def _commit_shunt_snapshot(self, token, connected, values) -> bool:
        """Reject a reply superseded by a signal, disconnect, or source change."""
        with self._shunt_lock:
            if token != self._shunt_token():
                return False
            self._shunt_connected = connected
            if values:
                self._accept_shunt_data(values)
                self._system_data["_last_update"] = time.time()
            else:
                self._clear_shunt_data()
            return True

    def _clear_shunt_data(self) -> None:
        """Invalidate cached measurements and any in-flight older read."""
        with self._shunt_lock:
            self._shunt_generation += 1
            for key in SHUNT_SIGNAL_PATHS.values():
                self._system_data[key] = None
            self._shunt_read_times.clear()

    def _accept_shunt_data(self, values: dict) -> None:
        """Atomically replace one accepted snapshot and its local read ages."""
        with self._shunt_lock:
            if self._shunt_connected is False:
                self._clear_shunt_data()
                return
            self._shunt_generation += 1
            for key in SHUNT_SIGNAL_PATHS.values():
                self._system_data[key] = values.get(key)
                self._shunt_read_times[key] = time.monotonic()

    def _merge_battery_status(self, data: dict) -> None:
        """Expose local read quality without claiming a physical sample timestamp."""
        with self._shunt_lock:
            # A caller's copy may precede a signal. Pair current measurements
            # with their own connection state and timestamps, under one lock.
            data.update({key: self._system_data.get(key) for key in SHUNT_SIGNAL_PATHS.values()})
            self._merge_battery_status_locked(data)

    def _merge_battery_status_locked(self, data: dict) -> None:
        """Compose availability while the battery observation lock is held."""
        now = time.monotonic()
        reason = None
        if not self._shunt_service:
            reason = "missing_source"
        elif self._shunt_connected is False:
            reason = "disconnected"
        ages = []
        for key in SHUNT_SIGNAL_PATHS.values():
            value, age, stale = self._battery_observation(data, key, now)
            if age is not None:
                ages.append(age)
            if stale:
                reason = reason or "stale_read"
            data[key] = None if reason in ("missing_source", "disconnected") else value
        available = all(data.get(key) is not None for key in ("bv", "bc", "bp"))
        data["battery_data"] = {
            "available": available,
            "reason": reason or (None if available else "incomplete"),
            "source": self._shunt_service,
            "read_age_seconds": max(ages) if ages else None,
            "sample_age_seconds": None,
        }

    def _native_reconciliation_read(
        self, service: str, path: str | None = None
    ) -> tuple[dict | str | None, float | None]:
        """Reserve half of one 0.5s read budget for CLI; never reconnect here."""
        if self._native is None or not self._service_healthy(service):
            return None, None
        deadline = time.monotonic() + 0.5
        value = (
            self._native.get_values_connected(service, timeout=0.25)
            if path is None
            else self._native.get_value_connected(service, path, timeout=0.25)
        )
        valid = isinstance(value, dict) if path is None else value is not None
        if valid:
            self._record_service_success(service)
            return value, deadline
        return None, deadline

    def _reconciliation_fallback(
        self, cmd: list, service: str, deadline: float | None
    ) -> str | None:
        """Do not spend another deadline after a native timeout exhausted this read."""
        timeout = 0.5 if deadline is None else deadline - time.monotonic()
        if timeout <= 0:
            if self._service_healthy(service):
                self._record_service_failure(service)
            return None
        return self._safe_subprocess_tracked(cmd, service, timeout)

    @staticmethod
    def _snapshot_numbers(fields: dict, paths: dict[str, str]) -> dict[str, float]:
        """Extract finite readings; absent/invalid values are not measured zeroes."""
        result = {}
        for path, key in paths.items():
            try:
                value = float(fields[path])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(value):
                result[key] = value
        return result

    def _read_product_name(self, service: str) -> str:
        """Product name of a battery service ('' when unreadable)."""
        if self._native is not None:
            value = self._native.get_value(service, "/ProductName")
            if value:
                return str(value)
            logger.debug(
                "D-Bus native read failed, falling back to dbus-send: %s /ProductName", service
            )
        result = self._safe_subprocess(
            [
                "dbus-send",
                "--system",
                PRINT_REPLY_LITERAL,
                f"--dest={service}",
                "/ProductName",
                GET_VALUE_METHOD,
            ],
            timeout=0.5,
        )
        match = re.search(r'string\s+"([^"]*)"', result or "")
        return match.group(1) if match else ""

    def _reconcile_mppt_data(self):
        """Refresh MPPT power/current via native-first single-value reads.

        Signals carry live updates while subscriptions are healthy; this slow
        pass (30s reconcile / fallback polling) rebuilds the map against
        missed or dropped events."""
        data = {}
        for i, service in enumerate(self._mppt_services):
            data[f"mppt{i}"] = {
                "w": self._get_float_nolock(service, YIELD_POWER_PATH),
                "a": self._get_float_nolock(service, DC_CURRENT_PATH),
            }
        self._cached_mppt_data = data
        self._last_mppt_time = time.time()

    def _reconcile_pv_power(self):
        """Refresh PV inverter powers (native-first; see _reconcile_mppt_data)."""
        self._cached_pv_powers = [
            self._get_float_nolock(service, AC_POWER_PATH) for service in self._pv_inverter_services
        ]
        self._last_pv_time = time.time()

    def _reconcile_acload_power(self):
        """Refresh available Vue channels and probe failed channels less frequently.

        This auxiliary display cache keeps its existing zero-on-failure behavior.
        The independently timestamped grid-backup reader is not throttled here.
        """
        services = tuple(self._acload_services)
        self._prune_acload_caches(set(services))
        for service in services:
            self._poll_acload_service(service)
        self._last_acload_time = time.time()

    def _prune_acload_caches(self, active_services: set[str]) -> None:
        """Drop cache entries for services that are no longer subscribed."""
        with self._acload_lock:
            for cache in (
                self._acload_retry_state,
                self._acload_signal_generation,
                self._acload_powers_by_service,
            ):
                for service in tuple(cache):
                    if service not in active_services:
                        cache.pop(service, None)

    def _poll_acload_service(self, service: str) -> None:
        """Probe one Vue channel unless its failed-poll backoff is active."""
        with self._acload_lock:
            previous = self._acload_retry_state.get(service)
            if previous is not None and time.monotonic() < previous[0]:
                return
            generation = self._acload_signal_generation.get(service, 0)
        name = self._dbus_get(service, ACLOAD_NAME_PATH)
        if name:
            self._acload_names[service] = name.strip()
        raw = self._dbus_get(service, AC_POWER_PATH)
        try:
            value = float(raw) if not isinstance(raw, bool) else math.nan
        except (TypeError, ValueError, OverflowError):
            value = math.nan
        with self._acload_lock:
            # A newer valid signal wins over an in-flight poll's late reply.
            if generation != self._acload_signal_generation.get(service, 0):
                return
            if math.isfinite(value):
                self._acload_powers_by_service[service] = value
                self._acload_retry_state.pop(service, None)
                return
            self._acload_powers_by_service[service] = 0.0
            delay = (
                VUE_RETRY_INITIAL_SECONDS
                if previous is None
                else min(previous[1] * 2, VUE_RETRY_MAX_SECONDS)
            )
            self._acload_retry_state[service] = (time.monotonic() + delay, delay)

    def _query_battery_chain_socs(self) -> list[float | None]:
        """Query all battery chain services for SoC (shared by poll and fallback).

        Goes through the native-first _dbus_get helper on purpose: the
        mqtt-chain battery services never answer a plain dbus-send call, so
        the previous CLI-only read here failed every cycle, accumulated
        per-service failures and tripped the backoff that zeroed out
        get_all_batteries().
        """
        socs = []
        for service in (BATTERY_CHAIN_1, BATTERY_CHAIN_2):
            if not self._battery_source_status(service)["available"]:
                socs.append(None)
                continue
            val = self._dbus_get(service, "/Soc")
            try:
                soc = float(val) if val is not None else None
            except (TypeError, ValueError):
                logger.debug("Battery chain SoC parse failed: %s", val)
                soc = None
            socs.append(soc if soc is not None and math.isfinite(soc) and 0 <= soc <= 100 else None)
        return socs

    def _poll_battery_chain_socs(self):
        """Poll battery chain SoCs"""
        self._cached_battery_chain_socs = self._query_battery_chain_socs()
        self._last_battery_chain_soc_time = time.time()

    def _poll_battery_cell_data_tree(self):
        """Poll battery chain cell data via one tree query per chain."""
        if time.time() - self._last_battery_cell_data_time < CELL_DATA_POLL_INTERVAL:
            return

        for service in BATTERY_CELL_SERVICES:
            fields, deadline = self._native_reconciliation_read(service)
            if fields is not None:
                self._cache_chain_snapshot(service, fields)
                continue
            output = self._reconciliation_fallback(
                [
                    "dbus-send",
                    "--system",
                    "--print-reply",
                    f"--dest={service}",
                    "/",
                    GET_VALUE_METHOD,
                ],
                service=service,
                deadline=deadline,
            )
            if not output:
                continue

            self._parse_and_cache_chain_data(service, output)

        self._last_battery_cell_data_time = time.time()

    def _cache_chain_snapshot(self, service: str, fields: dict) -> None:
        """Cache the same contiguous voltages/sparse temperatures as the CLI tree."""
        paths = {
            **{f"/Cell/{i}/Voltage": f"v{i}" for i in range(1, 17)},
            **{f"/Cell/{i}/Temperature": f"t{i}" for i in range(1, 17)},
            "/Soc": "soc",
            "/Info/AllowCharge": "allow_charge",
            "/Info/AllowDischarge": "allow_discharge",
        }
        values = self._snapshot_numbers(fields, paths)
        voltages = []
        max_cell = min(self._chain_cell_counts.get(service, 16) + 1, 16)
        for i in range(1, max_cell + 1):
            if f"v{i}" not in values:
                break
            voltages.append(values[f"v{i}"])
        if voltages:
            self._chain_cell_counts[service] = len(voltages)
        result = self._cached_battery_cell_data.setdefault(service, {})
        result.update(
            voltages=voltages,
            temps=[values[f"t{i}"] for i in range(1, 17) if f"t{i}" in values],
            soc=values.get("soc"),
            allow_charge=int(values["allow_charge"]) == 1 if "allow_charge" in values else None,
            allow_discharge=int(values["allow_discharge"]) == 1
            if "allow_discharge" in values
            else None,
        )

    def _parse_and_cache_chain_data(self, service: str, output: str) -> None:
        """Parse tree query output and cache chain data."""
        chain_voltages = self._parse_chain_voltages(service, output)
        if chain_voltages:
            self._chain_cell_counts[service] = len(chain_voltages)

        chain_temps = self._parse_chain_temps(output)
        chain_soc = self._parse_chain_soc(output)
        allow_c = self._tree_bool(output, "Info/AllowCharge")
        allow_d = self._tree_bool(output, "Info/AllowDischarge")

        result = self._cached_battery_cell_data.setdefault(service, {})
        result["voltages"] = chain_voltages
        result["temps"] = chain_temps
        result["soc"] = chain_soc
        result["allow_charge"] = allow_c
        result["allow_discharge"] = allow_d

    def _parse_chain_voltages(self, service: str, output: str) -> list[float]:
        """Parse cell voltages from tree output, stopping at first gap."""
        chain_voltages = []
        known_count = self._chain_cell_counts.get(service, 16)
        max_cell = min(known_count + 1, 16)

        for i in range(1, max_cell + 1):
            match = re.search(
                rf'string "Cell/{i}/Voltage"[^\n]*\n[^\n]*variant\s+\S+\s+([-0-9.]+)',
                output,
            )
            if not match:
                break
            chain_voltages.append(float(match.group(1)))
        return chain_voltages

    def _parse_chain_temps(self, output: str) -> list[float]:
        """Parse cell temperatures from tree output (may be sparse)."""
        chain_temps = []
        for i in range(1, 17):
            match = re.search(
                rf'string "Cell/{i}/Temperature"[^\n]*\n[^\n]*variant\s+\S+\s+([-0-9.]+)',
                output,
            )
            if match:
                chain_temps.append(float(match.group(1)))
        return chain_temps

    def _parse_chain_soc(self, output: str) -> float | None:
        """Parse chain SoC from tree output."""
        soc_match = re.search(r'string "Soc"[^\n]*\n[^\n]*variant\s+\S+\s+([-0-9.]+)', output)
        return float(soc_match.group(1)) if soc_match else None

    @staticmethod
    def _tree_bool(output: str, path: str) -> bool | None:
        """Parse a 0/1 variant value for a path from a tree query reply."""
        match = re.search(
            rf'string "{re.escape(path)}"[^\n]*\n[^\n]*variant\s+\S+\s+([-0-9.]+)',
            output,
        )
        if not match:
            return None
        try:
            return int(float(match.group(1))) == 1
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _parse_inverter_state_code(raw: str) -> tuple[int, str]:
        """Parse inverter state code from raw D-Bus output."""
        # Extract integer from literal output, e.g., "variant       uint32 3"
        parts = raw.strip().split()
        if not parts:
            raise ValueError(f"Empty inverter state output: {raw!r}")
        try:
            code = int(parts[-1])
        except ValueError:
            raise ValueError(f"No integer found in inverter state output: {raw!r}")
        return code, INVERTER_STATES.get(code, f"? ({code})")

    def _poll_inverter_state(self):
        """Poll inverter state (native-first read; refreshes the cache each pass)

        Runs every 5Hz poll pass so the main-thread getter never has to do a
        synchronous D-Bus read (or subprocess) for /State."""
        if not self._vebus_service:
            self._cached_inverter_state = (0, "Unknown")
            self._last_inverter_state_time = time.time()
            return

        val = self._dbus_get_native_only(self._vebus_service, VEBUS_STATE_PATH)
        if val:
            try:
                result = self._parse_inverter_state_code(val)
                self._cached_inverter_state = result
                self._consecutive_errors = 0
            except (ValueError, TypeError) as e:
                logger.debug("Inverter state parse failed: %s", e)
                self._consecutive_errors += 1
        self._last_inverter_state_time = time.time()

    def _poll_inverter_power(self):
        """Reconcile inverter power on the persistent reader, with bounded CLI fallback."""
        if not self._vebus_service:
            return
        output, deadline = self._native_reconciliation_read(
            self._vebus_service, VEBUS_INV_POWER_PATH
        )
        if output is None:
            output = self._reconciliation_fallback(
                [
                    "dbus-send",
                    "--system",
                    PRINT_REPLY_LITERAL,
                    f"--dest={self._vebus_service}",
                    VEBUS_INV_POWER_PATH,
                    GET_VALUE_METHOD,
                ],
                service=self._vebus_service,
                deadline=deadline,
            )
        if output:
            try:
                parts = output.strip().split()
                if parts:
                    self._system_data["inv_power"] = int(float(parts[-1]))
                    self._consecutive_errors = 0
            except (ValueError, TypeError, OverflowError) as e:
                logger.debug("Inverter power parse failed: %s", e)
                self._consecutive_errors += 1
        else:
            self._consecutive_errors += 1

    def _poll_daily_yields(self):
        """Poll daily/yesterday yields for MPPT chargers and PV inverters (throttled to 5s)"""
        now = time.time()
        if now - self._last_daily_yields_time < 5.0:
            return

        # MPPT: /History/Daily/0 is today, /1 is yesterday (no lock - background thread)
        self._cached_mppt_daily_yields = [
            self._get_float_nolock(service, "/History/Daily/0/Yield")
            for service in self._mppt_services
        ]
        self._cached_mppt_yesterday_yields = [
            self._get_float_nolock(service, "/History/Daily/1/Yield")
            for service in self._mppt_services
        ]

        # PV publishers expose both counters directly on D-Bus. For example,
        # dbus-tasmota-pv maps ENERGY.Today / ENERGY.Yesterday; no arithmetic here.
        self._cached_pv_inverter_daily_yields = [
            self._get_float_nolock(s, PV_INVERTER_ENERGY_DAILY_PATH)
            for s in self._pv_inverter_services
        ]
        self._cached_pv_inverter_yesterday_yields = [
            self._get_float_nolock(s, PV_INVERTER_ENERGY_YESTERDAY_PATH)
            for s in self._pv_inverter_services
        ]
        self._last_daily_yields_time = now

    def _local_now(self) -> datetime:
        """Now in the user's timezone (/Settings/System/TimeZone).
        Falls back to system localtime (UTC on Venus) if setting is missing."""
        if not self._tz_name:
            self._tz_name = self._dbus_get(SETTINGS_SERVICE, TIME_ZONE_PATH) or ""
        if self._tz_name:
            try:
                return datetime.now(ZoneInfo(self._tz_name))
            except Exception as e:
                logger.warning("Timezone %s unavailable (%s), using system local", self._tz_name, e)
                self._tz_name = ""
        return datetime.fromtimestamp(time.time()).astimezone()

    def get_configured_timezone(self) -> ZoneInfo | None:
        """Refresh the GX timezone on a background caller; unknown blocks TOU charge."""
        name = self._dbus_get(SETTINGS_SERVICE, TIME_ZONE_PATH)
        if not name:
            return None
        try:
            return ZoneInfo(name)
        except (ValueError, KeyError):
            return None

    @staticmethod
    def _tou_setting_int(raw: str | None) -> int | None:
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    def get_tou_setting(self, path: str) -> int | None:
        """Read an integer InverterControl setting (None if missing/unreadable)."""
        return self._tou_setting_int(self._dbus_get(SETTINGS_SERVICE, path))

    def _dbus_add_setting(
        self, group: str, name: str, value: int, min_val: int = -1, max_val: int = 24
    ) -> bool:
        """Create a localsettings entry via com.victronenergy.Settings.AddSetting.

        SetValue on a nonexistent path is rejected - new settings must be
        registered through AddSetting (group, name, default variant:int32,
        type 'i', min/max variant:int32). Returns True on completion code 0.
        Defaults min/max (-1/24) match the TOU hour range; 0/1 flags pass 0/1.
        """
        with self._dbus_lock:
            result = self._safe_subprocess(
                [
                    "dbus-send",
                    "--system",
                    "--type=method_call",
                    "--print-reply",
                    f"--dest={SETTINGS_SERVICE}",
                    "/Settings",
                    "com.victronenergy.Settings.AddSetting",
                    f"string:{group}",
                    f"string:{name}",
                    f"variant:int32:{value}",
                    "string:i",
                    f"variant:int32:{min_val}",
                    f"variant:int32:{max_val}",
                ],
                timeout=0.5,
            )
        if not result:
            return False
        try:
            return int(result.split()[-1]) == 0
        except ValueError:
            return False

    def ensure_tou_settings(self, default_start: int, default_end: int) -> None:
        """Create the GUI-editable TOU settings with defaults if missing.
        Existing values are never overwritten, so user edits and reinstalls
        via PackageManager both survive."""
        for path, default in (
            (TOU_START_SETTING, default_start),
            (TOU_END_SETTING, default_end),
        ):
            if self._dbus_get(SETTINGS_SERVICE, path) is not None:
                continue
            group, name = path.rstrip("/").rsplit("/", 1)
            group = group.removeprefix(_SETTINGS_PREFIX)
            if self._dbus_add_setting(group, name, default):
                logger.info("Created TOU setting %s = %d", path, default)

    def get_control_flag(self, key: str) -> int | None:
        """Read a 0/1 InverterControl flag (None if missing/unreadable)."""
        path = CONTROL_FLAG_SETTINGS.get(key)
        if not path:
            return None
        return self.get_tou_setting(path)

    def set_control_flag(self, key: str, value: int) -> bool:
        """Write a 0/1 InverterControl flag, creating it if missing."""
        path = CONTROL_FLAG_SETTINGS.get(key)
        if not path:
            return False
        value = 1 if value else 0
        if self._dbus_get(SETTINGS_SERVICE, path) is None:
            group, name = path.rstrip("/").rsplit("/", 1)
            group = group.removeprefix(_SETTINGS_PREFIX)
            if self._dbus_add_setting(group, name, value, min_val=0, max_val=1):
                logger.info("Created control flag setting %s = %d", path, value)
                return True
            logger.warning("Failed to create control flag setting %s", path)
            return False
        return self._dbus_set(SETTINGS_SERVICE, path, value, "int32")

    def ensure_control_flag_settings(self, defaults: dict[str, int] | None = None) -> list[str]:
        """Create missing 0/1 control-flag settings. Returns keys that were created.

        Existing values are never overwritten (same rule as TOU hours). When
        D-Bus/localsettings is unavailable the AddSetting calls no-op (False)
        and the process keeps running.
        """
        created: list[str] = []
        defaults = defaults or {}
        for key, path in CONTROL_FLAG_SETTINGS.items():
            if self._dbus_get(SETTINGS_SERVICE, path) is not None:
                continue
            default = 1 if defaults.get(key) else 0
            group, name = path.rstrip("/").rsplit("/", 1)
            group = group.removeprefix(_SETTINGS_PREFIX)
            if self._dbus_add_setting(group, name, default, min_val=0, max_val=1):
                logger.info("Created control flag setting %s = %d", path, default)
                created.append(key)
            else:
                logger.warning("Could not create control flag setting %s", path)
        return created

    def _local_today(self) -> int:
        """Day-of-year in the user's timezone (/Settings/System/TimeZone).
        Falls back to system localtime (UTC on Venus) if setting is missing."""
        return self._local_now().timetuple().tm_yday

    def _poll_battery_daily_energy(self):
        """Integrate battery power over time into daily charge/discharge kWh (5s tick).
        com.victronenergy.system has no /History/Daily paths on dbus-systemcalc-py
        systems, so we accumulate bp ourselves and reset at midnight."""
        now = time.time()
        if now - self._last_battery_daily_energy_time < 5.0:
            return

        today = self._local_today()
        if today != self._battery_energy_date:
            # Promote today's totals to "yesterday" before resetting at midnight
            self._battery_energy_yesterday = self._cached_battery_daily_energy
            self._cached_battery_daily_energy = (0.0, 0.0)
            self._battery_energy_date = today
            self._persist_battery_daily_energy(now)

        bp = self._system_data.get("bp") or 0.0
        dt = now - self._battery_energy_last_time if self._battery_energy_last_time else 0.0
        if 0 < dt < 30:  # skip first sample and long gaps (restart/suspend)
            charge, discharge = self._cached_battery_daily_energy
            kwh = abs(bp) * dt / 3600000.0  # W*s -> kWh
            if bp > 0:
                charge += kwh
            else:
                discharge += kwh
            self._cached_battery_daily_energy = (round(charge, 4), round(discharge, 4))

        self._battery_energy_last_time = now
        if now - self._battery_energy_last_persist >= BATTERY_ENERGY_PERSIST_INTERVAL:
            self._persist_battery_daily_energy(now)
        self._last_battery_daily_energy_time = now

    def _persist_battery_daily_energy(self, now: float | None = None):
        """Save battery daily energy accumulators so a restart keeps today's totals."""
        self._battery_energy_last_persist = now if now is not None else time.time()
        try:
            with open(self._battery_energy_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "date": self._battery_energy_date,
                        "date_iso": self._local_now().date().isoformat(),
                        "charge": self._cached_battery_daily_energy[0],
                        "discharge": self._cached_battery_daily_energy[1],
                        "y_charge": self._battery_energy_yesterday[0],
                        "y_discharge": self._battery_energy_yesterday[1],
                    },
                    f,
                )
        except OSError as e:
            logger.debug("Battery energy persist failed: %s", e)

    def _load_battery_daily_energy(self):
        """Load battery daily energy accumulators from a previous run.
        Same-day file restores today's totals; a file stamped with yesterday's
        date is promoted to the 'yesterday' slot (restart across midnight)."""
        try:
            with open(self._battery_energy_file, encoding="utf-8") as f:
                data = json.load(f)
            charge = float(data.get("charge", 0.0))
            discharge = float(data.get("discharge", 0.0))
            today = self._local_today()
            today_date = self._local_now().date()
            date_iso = data.get("date_iso")
            if isinstance(date_iso, str):
                # Calendar dates from this version; a day-of-year alone cannot
                # distinguish 1 January from the same date in a prior year.
                if date_iso == today_date.isoformat():
                    self._cached_battery_daily_energy = (charge, discharge)
                    self._battery_energy_date = today
                    self._battery_energy_yesterday = (
                        float(data.get("y_charge", 0.0)),
                        float(data.get("y_discharge", 0.0)),
                    )
                elif date_iso == (today_date - timedelta(days=1)).isoformat():
                    self._battery_energy_yesterday = (charge, discharge)
                    self._battery_energy_date = today  # skip rollover (would zero yesterday)
                # Older files are ignored rather than misread as yesterday.
                return
            # Legacy files store only the day-of-year; keep reading them.
            date = int(data.get("date", 0))
            if date == today:
                self._cached_battery_daily_energy = (charge, discharge)
                self._battery_energy_date = date
                self._battery_energy_yesterday = (
                    float(data.get("y_charge", 0.0)),
                    float(data.get("y_discharge", 0.0)),
                )
            elif date == (today_date - timedelta(days=1)).timetuple().tm_yday:
                self._battery_energy_yesterday = (charge, discharge)
                self._battery_energy_date = today  # skip rollover (would zero yesterday)
        except (OSError, ValueError, TypeError):
            pass  # Missing or corrupt file -> start from zero

    @property
    def vebus_service(self) -> str | None:
        return self._vebus_service

    @property
    def mppt_services(self) -> list:
        return self._mppt_services

    def _safe_subprocess(
        self, cmd: list, timeout: float = 0.5, *, write_diagnostic: bool = False
    ) -> str | None:
        """Run subprocess with strict timeout and error handling"""
        self.subprocess_calls += 1
        try:
            # Only the system D-Bus clients are allowed in the privileged daemon.
            # Never resolve them through an inherited or operator-modified PATH.
            executables = {"dbus": "/usr/bin/dbus", "dbus-send": "/usr/bin/dbus-send"}
            cmd = [executables[cmd[0]], *cmd[1:]]
            # Isolate the client from daemon signals. subprocess.run kills and
            # reaps the D-Bus client itself before raising TimeoutExpired.
            # Repository-controlled argv; no shell interpolation or external command text.
            result = subprocess.run(  # nosec B603
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                start_new_session=True,
                check=False,
            )
            if result.returncode == 0:
                return (result.stdout or "").strip()
        except subprocess.TimeoutExpired:
            pass  # Timeout is expected sometimes
        except Exception as e:
            if write_diagnostic:
                self._record_write_diagnostic("cli_exception", error_type=type(e).__name__)
            else:
                logger.debug("D-Bus subprocess failed: %s", e)
        return None

    def _service_healthy(self, service: str) -> bool:
        """Check if a D-Bus service is healthy (not in backoff period)."""
        backoff_until = self._service_backoff_until.get(service, 0.0)
        return time.time() >= backoff_until

    def _record_service_success(self, service: str) -> None:
        """Record a successful D-Bus response for a service."""
        self._service_consecutive_fails[service] = 0
        self._service_backoff_until[service] = 0.0

    def _record_service_failure(self, service: str) -> None:
        """Record a timeout/failure for a service, applying exponential backoff."""
        fails = self._service_consecutive_fails.get(service, 0) + 1
        self._service_consecutive_fails[service] = fails
        if fails >= self.SERVICE_FAIL_THRESHOLD:
            backoff = min(
                self.SERVICE_BACKOFF_BASE * (2 ** (fails - self.SERVICE_FAIL_THRESHOLD)),
                self.SERVICE_BACKOFF_MAX,
            )
            control_critical = service == SYSTEM_SERVICE or service.startswith(
                "com.victronenergy.grid."
            )
            if control_critical:
                backoff = self.CONTROL_CRITICAL_BACKOFF_MAX
                logger.debug(
                    "D-Bus control service %s unresponsive (%d failures); retrying in %.0fs",
                    service,
                    fails,
                    backoff,
                )
            else:
                logger.warning(
                    "D-Bus service %s unresponsive (%d failures), backing off %.0fs",
                    service,
                    fails,
                    backoff,
                )
            self._service_backoff_until[service] = time.time() + backoff

    def _safe_subprocess_tracked(self, cmd: list, service: str, timeout: float = 0.5) -> str | None:
        """Run subprocess with service health tracking (for background poll).
        Returns None immediately if service is in backoff period."""
        if not self._service_healthy(service):
            return None
        result = self._safe_subprocess(cmd, timeout=timeout)
        if result is not None:
            self._record_service_success(service)
        else:
            self._record_service_failure(service)
        return result

    def dbus_get(self, service: str, path: str) -> str | None:
        """Public single-value read (native connection, CLI fallback)."""
        return self._dbus_get(service, path)

    def dbus_get_connected(self, service: str, path: str, timeout: float = 0.25) -> str | None:
        """Read on the existing telemetry connection; never reconnect or fork CLI."""
        if self._native is None:
            return None
        return self._native.get_value_connected(service, path, timeout=timeout)

    def _dbus_get(self, service: str, path: str) -> str | None:
        """Get a single value from D-Bus (native connection, CLI fallback).
        Skips known-unresponsive services to avoid blocking the caller."""
        if not self._service_healthy(service):
            return None

        if self._native is not None:
            value = self._native.get_value(service, path)
            if value is not None:
                self._consecutive_errors = 0
                self._last_success_time = time.time()
                self._record_service_success(service)
                return value
            logger.debug(
                "D-Bus native read failed, falling back to dbus-send: %s %s", service, path
            )

        result = self._safe_subprocess(
            [
                "dbus-send",
                "--system",
                PRINT_REPLY_LITERAL,
                f"--dest={service}",
                path,
                GET_VALUE_METHOD,
            ],
            timeout=0.5,
        )
        if result:
            parts = result.split()
            if parts:
                self._consecutive_errors = 0
                self._last_success_time = time.time()
                self._record_service_success(service)
                return parts[-1]

        # Track error
        self._consecutive_errors += 1
        self._record_service_failure(service)
        return None

    def _dbus_get_native_only(self, service: str, path: str) -> str | None:
        """Best-effort native read with NO dbus-send fallback.

        For optional, display-only paths (e.g. /TimeToGo on the mqtt-chain and
        virtual batteries that simply do not export it): native is a full bus
        client, so if it returns ``None`` the path is absent. Spawning a
        dbus-send subprocess that also fails (0.5 s x N under _dbus_lock) is
        pure waste — this was the per-cycle source of the update_state tail
        spikes observed on 2026-08-27."""
        if self._native is not None and self._service_healthy(service):
            return self._native.get_value(service, path)
        return None

    def _dbus_set(self, service: str, path: str, value: int, value_type: str = "int16") -> bool:
        """Set a value on the write-only native connection, then CLI fallback.
        Keep both attempts under one lock so a later write cannot be
        overwritten by an older caller's delayed CLI fallback."""

        native_failed = False
        lock_requested = time.monotonic()
        with self._set_lock:
            self._record_write_lock_timing(lock_requested, time.monotonic())
            if self._native_write is not None:
                ok = self._native_write.set_value(service, path, value, value_type)
                if ok:
                    self._consecutive_errors = 0
                    self._last_success_time = time.time()
                    return True
                native_failed = True

            result = self._safe_subprocess(
                [
                    "dbus-send",
                    "--system",
                    "--type=method_call",
                    "--print-reply",
                    f"--dest={service}",
                    path,
                    "com.victronenergy.BusItem.SetValue",
                    f"variant:{value_type}:{value}",
                ],
                timeout=0.5,
                write_diagnostic=True,
            )
            # BusItem.SetValue returns zero on acceptance, nonzero on rejection.
            # A successful dbus-send dispatch with no reply proves nothing.
            accepted = isinstance(result, str) and bool(
                re.search(r"^\s*u?int32\s+0\s*$", result, re.MULTILINE)
            )
            if accepted:
                self._consecutive_errors = 0
                self._last_success_time = time.time()
            else:
                self._consecutive_errors += 1

        # Callers can still hold a hardware/watchdog lock after _set_lock exits.
        # Never execute synchronous logging handlers anywhere on this write path.
        if native_failed:
            self._record_write_diagnostic(
                "native_fallback",
                service=service,
                path=path,
                value_type=value_type,
                accepted=accepted,
            )
        if not accepted:
            self._record_write_diagnostic(
                "fallback_rejected", service=service, path=path, value_type=value_type
            )
        return accepted

    def get_system_data(self) -> dict[str, Any]:
        """
        Get all system data - now returns instantly from background-poll cache.
        """
        # Return cached data from background polling. While signal-driven,
        # values are current by construction even without recent changes.
        cache_fresh = self._system_data and (
            time.time() - self._system_data.get("_last_update", 0) < 1.0
            or (self._signals_healthy() and self._system_data.get("_last_update", 0) > 0)
        )
        if cache_fresh:
            return self._cached_system_snapshot()

        # Fallback: synchronous call if cache stale (should rarely happen)
        data = {
            "g1": 0,
            "g2": 0,
            "gt": 0,
            "t1": 0,
            "t2": 0,
            "tt": 0,
            "bv": None,
            "bc": None,
            "bp": None,
            "pv_total": 0,
        }

        generation = self._grid_telemetry.generation
        output = self._safe_subprocess(
            [
                "dbus-send",
                "--system",
                "--print-reply",
                f"--dest={SYSTEM_SERVICE}",
                "/",
                GET_VALUE_METHOD,
            ],
            timeout=0.5,
        )

        if not output:
            if generation == self._grid_telemetry.generation:
                self._invalidate_grid_snapshot(generation, "System grid read unavailable")
            self._schedule_grid_retry()
            self._merge_grid_status(data)
            self._merge_battery_status(data)
            return data

        parsed = parse_system_data_output(output)
        applied_generation = self._replace_grid_snapshot(parse_grid_snapshot(output), generation)
        if applied_generation is not None:
            self._refresh_grid_meter(applied_generation)
        self._schedule_grid_retry()
        data.update(parsed)

        # Bank V/I/P from the SmartShunt only (see SHUNT_SIGNAL_PATHS note).
        token = self._shunt_token()
        service, _generation = token
        if service:
            shunt_output = self._safe_subprocess(
                [
                    "dbus-send",
                    "--system",
                    "--print-reply",
                    f"--dest={service}",
                    "/",
                    GET_VALUE_METHOD,
                ],
                timeout=0.5,
            )
            if shunt_output:
                self._commit_shunt_snapshot(
                    token,
                    self._tree_bool(shunt_output, "Connected"),
                    parse_shunt_data_output(shunt_output),
                )
            else:
                self._commit_shunt_snapshot(token, None, {})
        self._merge_battery_status(data)
        self._merge_grid_status(data)
        return data

    def _merge_grid_status(self, data: dict[str, Any]) -> None:
        status = self.get_grid_status()
        # Keep display data on an outage, but never label it valid for control.
        data.update(
            {
                key: value
                for key, value in status.items()
                if status["_grid_valid"] or key.startswith("_grid")
            }
        )

    def get_grid_status(self) -> dict[str, Any]:
        """Read control validity without triggering synchronous device I/O."""
        primary = self._grid_telemetry.snapshot()
        return self._grid_backup.select(primary) if self._grid_backup else primary

    def get_inverter_state(self) -> tuple[int, str]:
        """Get inverter state code and description - pure background-cache read.

        The 5Hz poll thread refreshes _cached_inverter_state every pass via
        _poll_inverter_state. A main-thread read here would contend with the
        poll on the same native bus (a per-2s source of update_state tail
        spikes); the only synchronous read is a one-shot on startup before the
        poll thread has populated the cache."""
        if self._last_inverter_state_time > 0:
            return self._cached_inverter_state

        if not self._vebus_service:
            self._cached_inverter_state = (0, "Unknown")
            self._last_inverter_state_time = time.time()
            return self._cached_inverter_state

        val = self._dbus_get_native_only(self._vebus_service, VEBUS_STATE_PATH)
        if val:
            try:
                self._cached_inverter_state = self._parse_inverter_state_code(val)
            except (ValueError, TypeError):
                # Keep the last known state when a transient sample is malformed.
                pass
        self._last_inverter_state_time = time.time()
        return self._cached_inverter_state

    def get_battery_soc_local(self, sys_data: dict[str, Any] | None = None) -> float | None:
        """
        Calculate battery SOC locally from D-Bus voltage (HA "Battery %" paradigm).
        Replaces the shunt's own SoC, which reads bogus 100% while charging.
        Returns SOC percentage (0-100).
        """
        if sys_data is None:
            sys_data = self.get_system_data()
        voltage = sys_data.get("bv")

        return calculate_battery_soc_from_voltage(voltage)

    def get_inverter_power(self) -> int:
        """Get current inverter AC output power - instant from background cache"""
        return self._system_data.get("inv_power", 0)

    def get_ac_in_power(self) -> int | None:
        """Get valid grid power for the filter; unavailable input is not zero."""
        data = self.get_grid_status()
        return data["gt"] if data["_grid_valid"] else None

    def set_grid_setpoint(self, watts: int) -> bool:
        """Set the grid power setpoint (Hub4/L1/AcPowerSetpoint)"""
        if not self._vebus_service:
            return False

        return self._dbus_set(self._vebus_service, "/Hub4/L1/AcPowerSetpoint", watts, "int32")

    def get_mppt_data(self) -> dict[str, dict[str, float]]:
        """Get power and current from all MPPT chargers - pure background-cache read.

        The 5Hz poll thread refreshes via _reconcile_groups_if_stale every
        GROUP_CACHE_TTL pass. A main-thread reconcile here would contend with
        the poll on the same native bus, which was a source of the
        calculate_setpoint tail spikes. The only synchronous reconcile is a
        one-shot on startup before the poll thread first populates the map."""
        if self._last_mppt_time > 0:
            return self._cached_mppt_data
        if not self._mppt_services:
            return {}
        self._reconcile_mppt_data()
        return self._cached_mppt_data

    def get_pv_power(self) -> list:
        """Get power from PV inverters (Tasmota, ESPHome, etc.) - pure cache."""
        if self._last_pv_time > 0:
            return self._cached_pv_powers
        if not self._pv_inverter_services:
            return []
        self._reconcile_pv_power()
        return self._cached_pv_powers

    def get_acload_powers(self) -> dict[str, float]:
        """Get power from Emporia Vue channels (acload services) - pure cache.

        Reconcile happens only in the background poll thread; this is a read
        of the per-service cache so the control loop never blocks on D-Bus."""
        if not self._acload_services:
            return {}
        if self._last_acload_time == 0:
            self._reconcile_acload_power()
        # Compose on read: signals update the per-service layer directly.
        return self._compose_acload_powers()

    def get_battery_soc(self) -> float | None:
        """Get battery SoC from system"""
        val = self._dbus_get("com.victronenergy.system", "/Dc/Battery/Soc")
        if val:
            try:
                return float(val)
            except (ValueError, TypeError) as e:
                logger.debug("Battery SoC parse failed: %s", e)
        return None

    def get_battery_chain_socs(self) -> list:
        """Get SoC for each battery chain - pure background-cache read.

        The 5Hz poll thread refreshes _cached_battery_chain_socs every pass
        (_poll_battery_chain_socs); a main-thread read here is redundant and
        contended with the poll on the same native bus, which was a per-2s
        source of the update_state tail spikes. The only synchronous read is a
        one-shot on startup before the poll thread has populated the cache."""
        if self._last_battery_chain_soc_time > 0:
            return self._cached_battery_chain_socs

        socs = self._query_battery_chain_socs()
        self._cached_battery_chain_socs = socs
        self._last_battery_chain_soc_time = time.time()
        return socs

    def get_cell_counts(self) -> dict[str, int]:
        """Get discovered cell counts per battery chain service."""
        return dict(self._chain_cell_counts)

    def get_ess_mode(self) -> dict[str, Any]:
        """Get current ESS mode - pure background-cache read.

        The 5Hz poll thread refreshes via _reconcile_ess_mode every 5s; a
        main-thread native read here contended with the poll on the same bus,
        contributing to the update_state tail spikes. The only synchronous
        read is a one-shot on startup."""
        # Keep the normal 5Hz control-loop read independent of slow settings
        # reconciliation. Only an empty cache (startup or explicit write) waits.
        with self._dbus_lock:
            if self._ess_mode_cache is not None and self._ess_mode_cache_time > 0:
                return dict(self._ess_mode_cache)
        with self._ess_selection_lock:
            with self._dbus_lock:
                if self._ess_mode_cache is not None and self._ess_mode_cache_time > 0:
                    return dict(self._ess_mode_cache)
            self._reconcile_ess_mode()
            with self._dbus_lock:
                return dict(self._ess_mode_cache)

    def _reconcile_ess_mode(self) -> None:
        """Refresh the ESS mode cache from settings (poll thread only)."""
        with self._ess_selection_lock:
            self._read_ess_mode()

    def _read_ess_mode(self) -> None:
        hub4_mode = None
        bl_state = None

        val = self._dbus_get(SETTINGS_SERVICE, HUB4_MODE_PATH)
        if val:
            try:
                hub4_mode = int(val)
            except (ValueError, TypeError) as e:
                logger.debug("Hub4 mode parse failed: %s", e)

        val = self._dbus_get(SETTINGS_SERVICE, "/Settings/CGwacs/BatteryLife/State")
        if val:
            try:
                bl_state = int(val)
            except (ValueError, TypeError) as e:
                logger.debug("BatteryLife state parse failed: %s", e)

        mode_name, is_external = self._ess_mode_description(hub4_mode, bl_state)

        from .ess_modes import selected_mode

        vebus_mode = None
        if self._vebus_service:
            raw = self._dbus_get_native_only(self._vebus_service, "/Mode")
            try:
                vebus_mode = int(raw) if raw is not None else None
            except (ValueError, TypeError):
                vebus_mode = None
        result = {
            "selected": selected_mode(hub4_mode, bl_state, vebus_mode),
            "vebus_mode": vebus_mode,
            "hub4_mode": hub4_mode,
            "battery_life_state": bl_state,
            "mode_name": mode_name,
            "is_external": is_external,
        }
        with self._dbus_lock:
            self._ess_mode_cache = result
            self._ess_mode_cache_time = time.time()

    def set_ess_mode(self, external: bool) -> bool:
        """Legacy toggle setter, serialized with explicit selections and observations."""
        with self._ess_selection_lock:
            return self._set_legacy_ess_mode(external)

    def _set_legacy_ess_mode(self, external: bool) -> bool:
        if external:
            result = self._dbus_set(SETTINGS_SERVICE, HUB4_MODE_PATH, 3, "int32")
        else:
            success1 = self._dbus_set(SETTINGS_SERVICE, HUB4_MODE_PATH, 1, "int32")
            success2 = self._dbus_set(
                SETTINGS_SERVICE,
                "/Settings/CGwacs/BatteryLife/State",
                0,
                "int32",
            )
            result = success1 and success2
        with self._dbus_lock:
            self._ess_mode_cache = None
            self._ess_mode_cache_time = 0.0
        return result

    def select_ess_mode(self, mode: str) -> None:
        """Apply an absolute choice; never turn power on as a side effect of ESS selection."""
        from .ess_modes import BATTERY_LIFE_PATH, MODES

        if mode not in MODES:
            raise ValueError("Unknown ESS mode")
        with self._ess_selection_lock:
            writes = self._ess_mode_writes(mode, BATTERY_LIFE_PATH)
            try:
                for service, path, value in writes:
                    if not self._dbus_set(service, path, value, "int32"):
                        raise RuntimeError(
                            "ESS change unconfirmed; check the current mode before retrying"
                        )
            finally:
                with self._dbus_lock:
                    self._ess_mode_cache = None
                    self._ess_mode_cache_time = 0.0

    @staticmethod
    def _optional_float(raw) -> float | None:
        try:
            value = float(raw)
            return value if math.isfinite(value) else None
        except (TypeError, ValueError, OverflowError):
            return None

    def _read_battery_status_fields(self, service: str) -> tuple[object, object, object]:
        """Read completeness and sample-age metadata, preferring one Info tree."""
        fields = ("/DataComplete", "/LastMeasurementMonotonic", "/DataTimeout")
        metadata = (
            self._native.get_values(service, path="/Info") if self._native is not None else None
        )
        if metadata is None:
            # Older producers may expose individual items without an Info tree.
            return tuple(self._dbus_get_native_only(service, "/Info" + field) for field in fields)
        # A working tree reports absent optional items without repeated errors.
        return tuple(metadata.get(field) for field in fields)

    def _battery_source_status(self, service: str) -> dict:
        """Check upstream readiness; only upstream timestamps describe sample age."""
        status = {
            "available": False,
            "reason": "disconnected",
            "source": service,
            "sample_age_seconds": None,
        }
        if (
            not self._service_healthy(service)
            or self._optional_float(self._dbus_get(service, CONNECTED_PATH)) != 1
        ):
            return status
        complete_raw, sampled_raw, timeout_raw = self._read_battery_status_fields(service)
        if complete_raw is not None:
            self._complete_battery_sources.add(service)
        if sampled_raw is not None or timeout_raw is not None:
            self._timestamped_battery_sources.add(service)
        complete = self._optional_float(complete_raw)
        sampled = self._optional_float(sampled_raw)
        timeout = self._optional_float(timeout_raw)
        # A failed native metadata read must not downgrade an observed contract
        # to a legacy source merely because CLI Connected/Soc reads still work.
        if service in self._complete_battery_sources and complete != 1:
            status["reason"] = "incomplete"
            return status
        if service in self._timestamped_battery_sources:
            status["reason"] = "incomplete"
            if sampled is None or timeout is None or timeout <= 0:
                return status
            age = time.monotonic() - sampled
            status["sample_age_seconds"] = age
            if not 0 <= age < timeout:
                status["reason"] = "stale_sample"
                return status
        status.update(available=True, reason=None)
        return status

    @staticmethod
    def _parse_float_or_zero(raw: str) -> float:
        """Parse a float from raw output, returning 0.0 on failure or non-finite."""
        try:
            f = float(raw)
            return f if math.isfinite(f) else 0.0
        except (ValueError, TypeError):
            return 0.0

    def _get_float(self, service: str, path: str) -> float:
        """Read a D-Bus path and return its float value, or 0.0 on failure."""
        val = self._dbus_get(service, path)
        if val:
            try:
                f = float(val)
                return f if math.isfinite(f) else 0.0
            except (ValueError, TypeError) as e:
                logger.debug("D-Bus float read failed for %s/%s: %s", service, path, e)
        return 0.0

    def _get_float_nolock(self, service: str, path: str) -> float:
        """Read a D-Bus path as float for the background thread.

        Native connection first (lock-free pipelined call); the dbus-send
        subprocess fallback keeps working when the native client is down."""
        if self._native is not None and self._service_healthy(service):
            val = self._native.get_value(service, path)
            if val is not None:
                try:
                    return float(val)
                except (TypeError, ValueError):
                    return 0.0
            logger.debug(
                "D-Bus native read failed, falling back to dbus-send: %s %s", service, path
            )
        output = self._safe_subprocess_tracked(
            [
                "dbus-send",
                "--system",
                PRINT_REPLY_LITERAL,
                f"--dest={service}",
                path,
                GET_VALUE_METHOD,
            ],
            service=service,
            timeout=0.5,
        )
        if output is None:
            return 0.0
        # dbus-send --print-reply=literal prints "variant double <val>"; take last token
        parts = output.split()
        return self._parse_float_or_zero(parts[-1]) if parts else 0.0

    @staticmethod
    def _battery_state(current: float | None) -> str:
        if current is None:
            return "Unknown"
        if current > 0.5:
            return "Charging"
        if current < -0.5:
            return "Discharging"
        return "Idle"

    @staticmethod
    def _format_time_to_go(ttg_sec: int, state: str) -> str:
        max_reasonable = 86400 * 14
        if state not in ("Charging", "Discharging") or not 0 < ttg_sec < max_reasonable:
            return ""
        hours, remaining_seconds = divmod(ttg_sec, 3600)
        minutes = remaining_seconds // 60
        return f"{hours}h {minutes:02d}m" if hours > 0 else f"{minutes}m"

    def get_all_batteries(self) -> list:
        """Get detailed data for all battery chains - pure background-cache read.

        The 5Hz poll thread refreshes via _reconcile_all_batteries every 2s;
        querying services in parallel on the main thread caused multi-hundred-ms
        update_state tail spikes. The only synchronous query is a one-shot on
        startup before the poll thread first populates the cache."""
        if self._cached_all_batteries:
            return self._cached_all_batteries
        self._reconcile_all_batteries()
        return self._cached_all_batteries

    def _reconcile_all_batteries(self) -> None:
        """Refresh all-battery-chain detail (poll thread only)."""
        battery_services = [
            (BATTERY_CHAIN_1, "JBD Chain 1"),
            (BATTERY_CHAIN_2, "JBD Chain 2"),
            ("com.victronenergy.battery.virtual_chain", "Virtual Battery"),
        ]

        with ThreadPoolExecutor(max_workers=len(battery_services)) as pool:
            futures = [
                pool.submit(self._query_battery, svc, name) for svc, name in battery_services
            ]
            batteries = [f.result() for f in futures]

        self._cached_all_batteries = batteries
        self._last_all_batteries_time = time.time()

    def _read_chain_cell_voltages(self, service: str, offset: int) -> list[tuple[float, int]]:
        """Probe cell voltage paths for a chain, updating the cached cell count."""
        known_count = self._chain_cell_counts.get(service, 16)
        max_cell_index = min(known_count + 1, 16)
        discovered_count = 0
        voltages = []

        for i in range(1, max_cell_index + 1):
            val = self._dbus_get(service, f"/Cell/{i}/Voltage")
            if val is None:
                break
            discovered_count = i
            try:
                v = float(val)
                if v > 0:
                    voltages.append((v, offset + len(voltages)))
            except (ValueError, TypeError):
                # Ignore nonnumeric cells while retaining valid cells in this chain.
                continue

        if discovered_count > 0:
            self._chain_cell_counts[service] = discovered_count

        return voltages

    def _read_chain_cell_temps(self, service: str) -> list[float]:
        """Probe cell temperature paths for a chain (may be sparse / non-contiguous)."""
        temps = []
        for i in range(1, 17):
            val = self._dbus_get(service, f"/Cell/{i}/Temperature")
            if val is None:
                continue
            try:
                t = float(val)
                if -50 <= t <= 100:
                    temps.append(t)
            except (ValueError, TypeError):
                # Ignore unavailable sensors while retaining valid temperatures.
                continue
        return temps

    def _read_chain_soc(self, service: str) -> float | None:
        soc_val = self._dbus_get(service, "/Soc")
        if soc_val is None:
            return None
        try:
            return float(soc_val)
        except (ValueError, TypeError):
            return None

    def _read_chain_allow_flag(self, service: str, path: str) -> bool | None:
        val = self._dbus_get(service, path)
        if val is None:
            return None
        try:
            return int(float(val)) == 1
        except (ValueError, TypeError):
            return None

    def get_battery_cell_data(self) -> dict[str, Any]:
        """Get detailed cell data from battery chains for DVCC calculation."""
        self._maybe_refresh_cell_cache()
        cached = self._build_from_cache()
        if cached:
            return cached
        if getattr(self, "_poll_thread", None) and self._poll_thread.is_alive():
            return {}
        return self._get_battery_cell_data_live()

    def _maybe_refresh_cell_cache(self) -> None:
        """Refresh cache if stale. Non-blocking: skips if background thread will handle it."""
        if time.time() - self._last_battery_cell_data_time >= CELL_DATA_POLL_INTERVAL:
            if getattr(self, "_poll_thread", None) and self._poll_thread.is_alive():
                return
            self._poll_battery_cell_data_tree()

    def _build_from_cache(self) -> dict[str, Any] | None:
        """Build result from cached data. Returns None if cache empty/invalid."""
        if not self._cached_battery_cell_data:
            return None

        voltages, temps, total_soc, soc_count, allow_charge, allow_discharge = (
            self._aggregate_cached_chains()
        )

        if not (voltages or temps or soc_count):
            return None

        return self._build_cell_result(
            voltages, temps, total_soc, soc_count, allow_charge, allow_discharge
        )

    def _aggregate_cached_chains(self) -> tuple:
        """Aggregate data from all cached battery chains."""
        voltages: list[tuple[float, int]] = []
        temps: list[float] = []
        total_soc = 0.0
        soc_count = 0
        allow_charge = True
        allow_discharge = True

        for service in BATTERY_CELL_SERVICES:
            entry = self._cached_battery_cell_data.get(service)
            if not entry:
                continue
            voltages, temps, total_soc, soc_count, allow_charge, allow_discharge = (
                self._accumulate_chain_data(
                    entry, voltages, temps, total_soc, soc_count, allow_charge, allow_discharge
                )
            )

        return voltages, temps, total_soc, soc_count, allow_charge, allow_discharge

    def _accumulate_chain_data(
        self,
        entry: dict,
        voltages: list,
        temps: list,
        total_soc: float,
        soc_count: int,
        allow_charge: bool,
        allow_discharge: bool,
    ) -> tuple:
        """Accumulate single chain's data into aggregate."""
        for v in entry.get("voltages", []):
            if v > 0:
                voltages.append((v, len(voltages)))
        temps.extend(entry.get("temps", []))

        soc = entry.get("soc")
        if soc is not None:
            total_soc += soc
            soc_count += 1

        if entry.get("allow_charge") is not None:
            allow_charge = allow_charge and entry["allow_charge"]
        if entry.get("allow_discharge") is not None:
            allow_discharge = allow_discharge and entry["allow_discharge"]

        return voltages, temps, total_soc, soc_count, allow_charge, allow_discharge

    def _get_battery_cell_data_live(self) -> dict[str, Any]:
        """Legacy live per-path D-Bus read (fallback when cache is stale)."""
        return self._build_cell_result(*self._collect_live_cell_data())

    def _collect_live_cell_data(self) -> tuple:
        """Collect all live cell data from battery chains."""
        all_cell_voltages: list[tuple[float, int]] = []
        all_cell_temps: list[float] = []
        total_soc = 0.0
        soc_count = 0
        allow_charge = True
        allow_discharge = True

        for service in BATTERY_CELL_SERVICES:
            all_cell_voltages.extend(
                self._read_chain_cell_voltages(service, len(all_cell_voltages))
            )
            all_cell_temps.extend(self._read_chain_cell_temps(service))

            total_soc, soc_count, allow_charge, allow_discharge = self._accumulate_live_chain_data(
                service, total_soc, soc_count, allow_charge, allow_discharge
            )

        return (
            all_cell_voltages,
            all_cell_temps,
            total_soc,
            soc_count,
            allow_charge,
            allow_discharge,
        )

    def _accumulate_live_chain_data(
        self,
        service: str,
        total_soc: float,
        soc_count: int,
        allow_charge: bool,
        allow_discharge: bool,
    ) -> tuple:
        """Accumulate live chain SOC and allow flags."""
        soc = self._read_chain_soc(service)
        if soc is not None:
            total_soc += soc
            soc_count += 1

        allow_c = self._read_chain_allow_flag(service, "/Info/AllowCharge")
        if allow_c is not None:
            allow_charge = allow_charge and allow_c

        allow_d = self._read_chain_allow_flag(service, "/Info/AllowDischarge")
        if allow_d is not None:
            allow_discharge = allow_discharge and allow_d

        return total_soc, soc_count, allow_charge, allow_discharge

    @staticmethod
    def _build_cell_result(
        all_cell_voltages: list[tuple[float, int]],
        all_cell_temps: list[float],
        total_soc: float,
        soc_count: int,
        allow_charge: bool,
        allow_discharge: bool,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "max_cell": None,
            "max_cell_id": None,
            "min_cell": None,
            "min_cell_id": None,
            "max_temp": None,
            "min_temp": None,
            "soc": round(total_soc / soc_count, 1) if soc_count else None,
            "allow_charge": allow_charge,
            "allow_discharge": allow_discharge,
        }

        if all_cell_voltages:
            all_cell_voltages.sort(key=lambda x: x[0], reverse=True)
            result["max_cell"] = round(all_cell_voltages[0][0], 3)
            result["max_cell_id"] = all_cell_voltages[0][1]
            result["min_cell"] = round(all_cell_voltages[-1][0], 3)
            result["min_cell_id"] = all_cell_voltages[-1][1]

        if all_cell_temps:
            result["max_temp"] = round(max(all_cell_temps), 1)
            result["min_temp"] = round(min(all_cell_temps), 1)

        return result

    def get_mppt_chargers(self) -> list:
        """Get detailed data for all MPPT chargers.
        Cached for 2s, queries services in parallel."""
        now = time.time()
        if not self._mppt_services:
            return self._cached_mppt_chargers
        if self._cached_mppt_chargers and now - self._last_mppt_chargers_time < 2.0:
            return self._cached_mppt_chargers

        def _query_mppt_charger(i: int, service: str) -> dict[str, Any]:
            parts = service.split(":")
            name = f"MPPT-{parts[1]}" if len(parts) > 1 else f"MPPT-{i}"
            return {
                "name": name,
                "pv_voltage": self._get_float(service, "/Pv/V"),
                "current": self._get_float(service, DC_CURRENT_PATH),
                "power": self._get_float(service, YIELD_POWER_PATH),
            }

        with ThreadPoolExecutor(max_workers=len(self._mppt_services)) as pool:
            futures = [
                pool.submit(_query_mppt_charger, i, svc)
                for i, svc in enumerate(self._mppt_services)
            ]
            chargers = [f.result() for f in futures]

        self._cached_mppt_chargers = chargers
        self._last_mppt_chargers_time = now
        return chargers

    def get_mppt_daily_yields(self) -> list[float]:
        """Get daily yield (kWh) for each MPPT charger - instant from background cache"""
        return list(self._cached_mppt_daily_yields)

    def get_pv_inverter_daily_yields(self) -> list[float]:
        """Get daily yield (kWh) for each PV inverter - instant from background cache"""
        return list(self._cached_pv_inverter_daily_yields)

    def get_mppt_yesterday_yields(self) -> list[float]:
        """Get yesterday's yield (kWh) for each MPPT charger - instant from background cache"""
        return list(self._cached_mppt_yesterday_yields)

    def get_pv_inverter_yesterday_yields(self) -> list[float]:
        """Get yesterday's yield (kWh) for each PV inverter - instant from cache"""
        return list(self._cached_pv_inverter_yesterday_yields)

    def get_grid_daily_energy(self) -> dict:
        """Daily physical-meter kWh from memory only; no D-Bus or filesystem I/O."""
        if self._native is not None and not self._native.optional_subscriptions_healthy():
            self._grid_energy.invalidate("timezone_unavailable")
        result = self._grid_energy.snapshot()
        source = result["source"]
        identity = self._grid_telemetry.selected_meter_identity()
        if source and (
            self._grid_energy_generation != self._grid_telemetry.generation
            or identity != (source["service"], source["device_instance"])
        ):
            self._grid_energy.invalidate("meter_unavailable")
            result = self._grid_energy.snapshot()
        return result

    def persist_grid_energy(self) -> None:
        """Called only by the display snapshot worker, separate from grid control."""
        self._maintain_timezone_subscriptions()
        self._grid_energy.persist()

    def get_battery_daily_energy(self) -> tuple[float, float]:
        """Get battery daily charge/discharge energy (kWh) - instant from background cache"""
        return self._cached_battery_daily_energy

    def get_battery_yesterday_energy(self) -> tuple[float, float]:
        """Get yesterday's battery charge/discharge energy (kWh) - instant from cache.
        Promoted from today's totals at the local-midnight rollover."""
        return self._battery_energy_yesterday

    def get_total_solar_yield_today(self) -> float:
        """Get total solar production today (kWh) from all sources"""
        mppt_yields = self.get_mppt_daily_yields()
        pv_yields = self.get_pv_inverter_daily_yields()
        return sum(mppt_yields) + sum(pv_yields)


# Singleton instance
_victron: VictronDBus | None = None
_victron_lock = threading.Lock()


def get_victron(test_mode: bool = False) -> VictronDBus:
    """Get or create Victron D-Bus interface"""
    global _victron  # pylint: disable=global-statement
    with _victron_lock:
        if _victron is None:
            _victron = VictronDBus(test_mode=test_mode)
        return _victron


def reset_victron_for_testing() -> None:
    """Reset singleton for testing purposes"""
    global _victron  # pylint: disable=global-statement
    with _victron_lock:
        if _victron is not None:
            _victron._poll_stop_event.set()
            if _victron._poll_thread:
                _victron._poll_thread.join(timeout=1.0)
        _victron = None
