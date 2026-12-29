import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from naiad.config import AppConfig
from naiad.domain.models import (
    DeferredCronRun,
    Plan,
    QueuedNotification,
    SequenceOverride,
    SkippedRun,
    UserPreference,
)
from naiad.domain.sequences import SequenceRunner, zone_run_id
from naiad.scheduler import (
    _consume_skip,
    _evening_reminder,
    _notification_queue,
    _on_rain,
    _plan_tick,
    _retry_deferred_cron_runs,
    _run_cron_sequence_job,
    flush_notification_queue,
    push_notification,
    refresh_et0_balance,
    refresh_rain_confirmed_peak,
    refresh_rain_forecast_max,
    run_sequence_job,
)
from tests.conftest import MINIMAL_CONFIG_DATA


class FakeDriver:
    def __init__(self) -> None:
        self.on_calls: list[str] = []
        self.off_calls: list[str] = []

    async def turn_on(self, zone: Any) -> None:
        self.on_calls.append(zone.switch)

    async def turn_off(self, zone: Any) -> None:
        self.off_calls.append(zone.switch)

    def subscribe_state(self, zone: Any, cb: Any) -> None:
        pass


class FakeHA:
    """Sensor cache that keeps the season on and the weather neutral."""

    def __init__(
        self, season: str = "on", *, prec_prob_today: str = "0", prec_today: str = "0"
    ) -> None:
        self._states = {
            "binary_sensor.jahreszeit": season,
            "binary_sensor.windalarm": "off",
            "binary_sensor.regen": "off",
            "sensor.temperature": "20.0",
            "sensor.prec_prob_today": prec_prob_today,
            "sensor.prec_prob_tomorrow": "0",
            "sensor.prec_today": prec_today,
            "sensor.prec_tomorrow": "0",
        }

    def get_state_value(self, entity_id: str) -> str | None:
        return self._states.get(entity_id)

    def get_cached_daily_max(self, entity_id: str) -> float | None:
        return None

    def get_rain_confirmed_peak(self, entity_id: str) -> float | None:
        return None

    def get_et0_balance(self) -> float | None:
        return None

    def get_et0_zonal_aggregate(self, zone_ids: list[str] | None = None) -> float | None:
        return None

    def get_recent_rain_credit(self, entity_id: str) -> float | None:
        return None

    @property
    def is_connected(self) -> bool:
        return True


@pytest.fixture
def engine():
    eng = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(eng)
    return eng


@pytest.fixture
def fast_config(minimal_config: AppConfig) -> AppConfig:
    data = minimal_config.model_dump()
    for seq in data["sequences"].values():
        seq["basis_min_per_zone"] = 0.001
        seq["range"] = [0.0, 0.01]
    return AppConfig.model_validate(data)


async def testrun_sequence_job_status_transitions(fast_config: AppConfig, engine) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    ha = FakeHA()

    assert await run_sequence_job("seq_1", runner, ha, fast_config, sf) == "started"
    # Second start while running → transient conflict.
    assert await run_sequence_job("seq_1", runner, ha, fast_config, sf) == "conflict"
    await runner.stop("seq_1")


async def test_cron_busy_is_deduplicated_as_short_lived_retry(
    fast_config: AppConfig, engine
) -> None:
    """Safety cleanup retains at most one short-lived retry per sequence."""
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    runner.require_initial_recovery()

    assert await _run_cron_sequence_job("seq_1", runner, FakeHA(), fast_config, sf) == "busy"
    assert await _run_cron_sequence_job("seq_1", runner, FakeHA(), fast_config, sf) == "busy"
    with Session(engine) as session:
        deferred = list(session.exec(select(DeferredCronRun)).all())
        plans = list(session.exec(select(Plan)).all())
    assert len(deferred) == 1
    assert deferred[0].sequence_id == "seq_1"
    assert plans == []  # internal retries never leak into user-visible plans


async def test_expired_deferred_cron_retry_is_dropped(fast_config: AppConfig, engine) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    with Session(engine) as session:
        session.add(
            DeferredCronRun(
                sequence_id="seq_1",
                expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1),
            )
        )
        session.commit()

    await _retry_deferred_cron_runs(runner, FakeHA(), fast_config, sf)

    with Session(engine) as session:
        assert list(session.exec(select(DeferredCronRun)).all()) == []


async def testrun_sequence_job_skips_when_master_off(fast_config: AppConfig, engine) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    with Session(engine) as s:
        s.add(UserPreference(key="master_on", value="0"))
        s.commit()
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    assert await run_sequence_job("seq_1", runner, FakeHA(), fast_config, sf) == "skipped"


async def testrun_sequence_job_skips_when_factor_zero(fast_config: AppConfig, engine) -> None:
    """Heavy forecast rain drives the factor to 0 % → the run is skipped, not
    floored to the range minimum."""
    sf = lambda: Session(engine)  # noqa: E731
    driver = FakeDriver()
    runner = SequenceRunner(fast_config, driver, sf)
    # prob >= threshold_prob (70) and mm >= zero_above_mm (20) → rain factor 0.
    ha = FakeHA(prec_prob_today="100", prec_today="50")
    result = await run_sequence_job("seq_1", runner, ha, fast_config, sf, triggered_by="cron")
    assert result == "skipped"
    assert driver.on_calls == []  # no valve was opened
    assert not runner.any_running()


async def testrun_sequence_job_skips_when_season_off(fast_config: AppConfig, engine) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    result = await run_sequence_job("seq_1", runner, FakeHA(season="off"), fast_config, sf)
    assert result == "skipped"


async def test_plan_kept_on_conflict_then_consumed(fast_config: AppConfig, engine) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    ha = FakeHA()
    runner = SequenceRunner(fast_config, FakeDriver(), sf)

    # A plan for seq_1 is due now.
    with Session(engine) as s:
        s.add(
            Plan(
                id=str(uuid.uuid4()),
                sequence_id="seq_1",
                scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        s.commit()

    # Block with a running seq_1 so the plan tick hits a conflict.
    await runner.start("seq_1")
    await _plan_tick(runner, ha, fast_config, sf)
    with Session(engine) as s:
        assert len(list(s.exec(select(Plan)).all())) == 1  # plan retained on conflict

    # Free the runner; the next tick consumes the plan.
    await runner.stop("seq_1")
    await _plan_tick(runner, ha, fast_config, sf)
    with Session(engine) as s:
        assert list(s.exec(select(Plan)).all()) == []  # plan consumed
    await runner.stop("seq_1")


async def test_zone_plan_runs_only_that_zone(fast_config: AppConfig, engine) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    ha = FakeHA()
    driver = FakeDriver()
    runner = SequenceRunner(fast_config, driver, sf)

    with Session(engine) as s:
        s.add(
            Plan(
                id=str(uuid.uuid4()),
                zone_id="zone_b",
                duration_min=1,
                scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        s.commit()

    await _plan_tick(runner, ha, fast_config, sf)
    await asyncio.sleep(0)  # let the run open its zone
    assert "switch.zone_b" in driver.on_calls
    assert "switch.zone_a" not in driver.on_calls
    with Session(engine) as s:
        assert list(s.exec(select(Plan)).all()) == []  # plan consumed
    await runner.stop(zone_run_id("zone_b"))


async def test_zone_plan_skipped_when_master_off(fast_config: AppConfig, engine) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    with Session(engine) as s:
        s.add(UserPreference(key="master_on", value="0"))
        s.add(
            Plan(
                id=str(uuid.uuid4()),
                zone_id="zone_b",
                duration_min=1,
                scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        s.commit()
    driver = FakeDriver()
    runner = SequenceRunner(fast_config, driver, sf)

    await _plan_tick(runner, FakeHA(), fast_config, sf)
    assert driver.on_calls == []  # master off → nothing opened
    with Session(engine) as s:
        assert list(s.exec(select(Plan)).all()) == []  # plan consumed (deterministic skip)


async def test_cron_run_skipped_when_occurrence_marked(fast_config: AppConfig, engine) -> None:
    """A user-skipped scheduled occurrence is consumed and suppresses that run."""
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    ha = FakeHA()

    now = datetime.now(UTC).replace(tzinfo=None, second=0, microsecond=0)
    with Session(engine) as s:
        s.add(SkippedRun(sequence_id="seq_1", scheduled_at=now))
        s.commit()

    result = await run_sequence_job("seq_1", runner, ha, fast_config, sf, triggered_by="cron")
    assert result == "skipped"
    # The skip record is consumed (one-off), so the next run is unaffected.
    with Session(engine) as s:
        assert list(s.exec(select(SkippedRun)).all()) == []


async def test_manual_trigger_ignores_skip(fast_config: AppConfig, engine) -> None:
    """A skip only suppresses the matching cron fire, not a manual/plan start."""
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    ha = FakeHA()

    now = datetime.now(UTC).replace(tzinfo=None, second=0, microsecond=0)
    with Session(engine) as s:
        s.add(SkippedRun(sequence_id="seq_1", scheduled_at=now))
        s.commit()

    result = await run_sequence_job("seq_1", runner, ha, fast_config, sf, triggered_by="plan")
    assert result == "started"
    await runner.stop("seq_1")


async def test_rain_discards_paused_run(fast_config: AppConfig, engine) -> None:
    """Rain while a run is paused drops the resume snapshot so it can't resume."""
    from naiad.domain.resume import load_snapshot, save_pause_snapshot

    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    with Session(engine) as s:
        save_pause_snapshot(s, "seq_1", "zone_a", 0, 5.0)

    await _on_rain("binary_sensor.regen", {"state": "on"}, runner, fast_config, FakeHA())

    with Session(engine) as s:
        assert load_snapshot(s, "seq_1") is None


async def test_rain_aborts_all_live_runs(minimal_config: AppConfig, engine) -> None:
    """Rain aborts every live run, not just one."""
    data = minimal_config.model_dump()
    for seq in data["sequences"].values():
        seq["basis_min_per_zone"] = 5.0
        seq["range"] = [0.0, 10.0]
        seq["watchdog_min"] = 60
    config = AppConfig.model_validate(data)
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(config, FakeDriver(), sf)

    await runner.start("seq_1")
    await runner.start("seq_wind")
    await asyncio.sleep(0)
    assert len(runner.running_run_ids()) == 2

    await _on_rain("binary_sensor.regen", {"state": "on"}, runner, config, FakeHA())
    assert not runner.any_running()


async def test_rain_noop_when_nothing_running_or_paused(fast_config: AppConfig, engine) -> None:
    """Rain with no live or paused run is a harmless no-op."""
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    # Must not raise even though there is no run and no snapshot.
    await _on_rain("binary_sensor.regen", {"state": "on"}, runner, fast_config, FakeHA())


class _ConfirmRecordingHA:
    """Records the entities passed to refresh_rain_confirmed_peak."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []

    async def refresh_rain_confirmed_peak(
        self,
        forecast_entities: list[str],
        rain_entity: str,
        start: datetime,
        end: datetime,
        *,
        valid_until: datetime | None = None,
    ) -> None:
        assert start <= end
        self.calls.append((forecast_entities, rain_entity))


async def test_refresh_rain_confirmed_peak_passes_today_sensors(minimal_config: AppConfig) -> None:
    """The confirmed-peak refresh correlates only today's forecast sensors with the
    rain sensor (tomorrow has not happened yet)."""
    ha = _ConfirmRecordingHA()
    await refresh_rain_confirmed_peak(minimal_config, ha)  # type: ignore[arg-type]
    assert ha.calls == [(["sensor.prec_today", "sensor.prec_prob_today"], "binary_sensor.regen")]


async def test_refresh_rain_confirmed_peak_skips_without_rain_sensor(
    minimal_config: AppConfig,
) -> None:
    data = minimal_config.model_dump()
    data["sensors"]["rain"] = ""
    cfg = AppConfig.model_validate(data)
    ha = _ConfirmRecordingHA()
    await refresh_rain_confirmed_peak(cfg, ha)  # type: ignore[arg-type]
    assert ha.calls == []


class _Et0RecordingHA:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.zonal_calls: list[dict[str, Any]] = []
        self._zone_balances: dict[str, float] = {}

    async def refresh_et0_balance(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    async def refresh_et0_zonal_balance(self, **kwargs: Any) -> None:
        self.zonal_calls.append(kwargs)
        # Echo a deterministic balance back so the persistence path has data.
        self._zone_balances = {z.zone_id: 5.0 for z in kwargs["zones"]}

    def get_zone_balance(self, zone_id: str) -> float | None:
        return self._zone_balances.get(zone_id)


async def test_refresh_et0_balance_skipped_outside_et0_mode(minimal_config: AppConfig) -> None:
    """The extra recorder fetches only happen when the et0 mode is in use."""
    ha = _Et0RecordingHA()
    await refresh_et0_balance(minimal_config, ha)  # type: ignore[arg-type]
    assert ha.calls == []


async def test_refresh_et0_balance_builds_local_day_windows(minimal_config: AppConfig) -> None:
    from zoneinfo import ZoneInfo

    data = minimal_config.model_dump()
    data["factors"]["rain"]["mode"] = "et0"
    data["sensors"]["precipitation_actual"] = "sensor.actual_rain"
    data["sensors"]["et0"] = "sensor.et0"
    cfg = AppConfig.model_validate(data)

    ha = _Et0RecordingHA()
    await refresh_et0_balance(cfg, ha)  # type: ignore[arg-type]

    assert len(ha.calls) == 1
    call = ha.calls[0]
    assert call["rain_entity"] == "sensor.actual_rain"
    assert call["et0_entity"] == "sensor.et0"
    assert call["temperature_entity"] == "sensor.temperature"
    assert call["reservoir_mm"] == cfg.factors.rain.et0_reservoir_mm
    # confirm_with_rain_sensor is off by default → no gating entity.
    assert call["confirm_rain_entity"] is None

    bounds = call["day_bounds"]
    assert len(bounds) == cfg.factors.rain.water_balance_days
    assert len(call["days_of_year"]) == len(bounds)
    # Consecutive local-day windows; the last one is today's partial day.
    for (_s1, e1), (s2, _e2) in zip(bounds, bounds[1:], strict=False):
        assert e1 == s2
    today = datetime.now(ZoneInfo(cfg.timezone)).date()
    assert call["days_of_year"][-1] == today.timetuple().tm_yday


async def test_refresh_et0_zonal_balance_skipped_outside_mode(
    minimal_config: AppConfig,
) -> None:
    from naiad.scheduler import refresh_et0_zonal_balance

    ha = _Et0RecordingHA()
    await refresh_et0_zonal_balance(minimal_config, ha)  # type: ignore[arg-type]
    assert ha.zonal_calls == []


async def test_refresh_et0_zonal_balance_builds_zone_inputs(
    minimal_config: AppConfig, engine
) -> None:
    from naiad.domain.models import ZoneWaterBalance
    from naiad.scheduler import refresh_et0_zonal_balance

    data = minimal_config.model_dump()
    data["factors"]["rain"]["mode"] = "et0_zonal"
    data["sensors"]["precipitation_actual"] = "sensor.actual_rain"
    data["zones"]["zone_a"]["soil_type"] = "clay"
    data["zones"]["zone_a"]["crop_coefficient"] = 0.8
    cfg = AppConfig.model_validate(data)
    sf = lambda: Session(engine)  # noqa: E731

    ha = _Et0RecordingHA()
    await refresh_et0_zonal_balance(cfg, ha, sf)  # type: ignore[arg-type]

    assert len(ha.zonal_calls) == 1
    zones = {z.zone_id: z for z in ha.zonal_calls[0]["zones"]}
    assert set(zones) == {"zone_a", "zone_b"}
    assert zones["zone_a"].crop_coefficient == 0.8
    # Clay reservoir derived from soil type/root depth is larger than loam's.
    assert zones["zone_a"].reservoir_mm > zones["zone_b"].reservoir_mm
    # The echoed balances are persisted for inspection.
    with Session(engine) as session:
        assert session.get(ZoneWaterBalance, "zone_a").balance_mm == pytest.approx(5.0)


async def test_refresh_et0_zonal_reconstructs_irrigation_from_history(
    minimal_config: AppConfig, engine
) -> None:
    from datetime import UTC, datetime, timedelta

    from naiad.domain.models import RunHistory
    from naiad.scheduler import refresh_et0_zonal_balance

    data = minimal_config.model_dump()
    data["factors"]["rain"]["mode"] = "et0_zonal"
    data["zones"]["zone_a"]["area_m2"] = 20.0  # 200 L → 10 mm
    cfg = AppConfig.model_validate(data)
    sf = lambda: Session(engine)  # noqa: E731

    # A completed run yesterday on zone_a delivering 200 liters.
    yesterday = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=20)
    with Session(engine) as session:
        session.add(
            RunHistory(
                zone_id="zone_a",
                sequence_id="seq_a",
                started_at=yesterday,
                ended_at=yesterday + timedelta(minutes=24),
                duration_min=24.0,
                liters=200.0,
                triggered_by="cron",
            )
        )
        session.commit()

    ha = _Et0RecordingHA()
    await refresh_et0_zonal_balance(cfg, ha, sf)  # type: ignore[arg-type]

    zones = {z.zone_id: z for z in ha.zonal_calls[0]["zones"]}
    # 200 L / 20 m² = 10 mm applied on yesterday's window (second-to-last day).
    assert sum(zones["zone_a"].irrigation_mm) == pytest.approx(10.0)
    # zone_b has no area configured → no irrigation feedback.
    assert sum(zones["zone_b"].irrigation_mm) == pytest.approx(0.0)


def test_consume_skip_prunes_stale(engine) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    now = datetime.now(UTC)
    stale = now.replace(tzinfo=None) - timedelta(days=2)
    with Session(engine) as s:
        s.add(SkippedRun(sequence_id="seq_1", scheduled_at=stale))
        s.commit()

    # No match for "now", but the stale record is pruned.
    assert _consume_skip(sf, "seq_1", now) is False
    with Session(engine) as s:
        assert list(s.exec(select(SkippedRun)).all()) == []


# ── Notifications: gating + quiet (push_notification) ──────────────────────────


class _RecordingHA:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call_service(self, domain: str, service: str, **data: Any) -> None:
        self.calls.append((domain, service, data))


def _cfg_targets(targets: list[Any]) -> AppConfig:
    import copy

    data = copy.deepcopy(MINIMAL_CONFIG_DATA)
    data["ha"]["notify_targets"] = targets
    return AppConfig.model_validate(data)


async def test_push_sends_to_subscribed_target() -> None:
    ha = _RecordingHA()
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    await push_notification(ha, cfg, "hi", category="start")
    assert ha.calls == [("notify", "a", {"message": "hi"})]


async def test_push_skips_unsubscribed_target() -> None:
    ha = _RecordingHA()
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["reminder"]}])
    await push_notification(ha, cfg, "hi", category="start")
    assert ha.calls == []


async def test_push_quiet_android_sets_importance() -> None:
    ha = _RecordingHA()
    cfg = _cfg_targets(
        [{"service": "notify.a", "categories": ["abort"], "quiet": True, "platform": "android"}]
    )
    await push_notification(ha, cfg, "hi", category="abort")
    assert ha.calls[0][2]["data"] == {"importance": "low"}


async def test_push_quiet_ios_sets_passive() -> None:
    ha = _RecordingHA()
    cfg = _cfg_targets(
        [{"service": "notify.a", "categories": ["abort"], "quiet": True, "platform": "ios"}]
    )
    await push_notification(ha, cfg, "hi", category="abort")
    assert ha.calls[0][2]["data"]["push"]["interruption-level"] == "passive"


async def test_push_info_category_sends_regardless_of_subscriptions() -> None:
    ha = _RecordingHA()
    cfg = _cfg_targets([{"service": "notify.a", "categories": []}])
    await push_notification(ha, cfg, "hi", category="info")
    assert len(ha.calls) == 1


async def test_push_legacy_string_target_gets_all_categories() -> None:
    ha = _RecordingHA()
    cfg = _cfg_targets(["notify.a"])  # back-compat: plain string
    await push_notification(ha, cfg, "hi", category="reminder")
    assert ha.calls == [("notify", "a", {"message": "hi"})]


async def test_push_no_targets_is_noop() -> None:
    ha = _RecordingHA()
    await push_notification(ha, _cfg_targets([]), "hi", category="start")
    assert ha.calls == []


# ── Notifications: offline queue + reconnect flush ─────────────────────────────


class _ToggleHA:
    """Mock HA whose connection can be flipped; call_service fails while offline."""

    def __init__(self, connected: bool = True) -> None:
        self.is_connected = connected
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call_service(self, domain: str, service: str, **data: Any) -> None:
        if not self.is_connected:
            raise RuntimeError("Not connected to Home Assistant")
        self.calls.append((domain, service, data))


@pytest.fixture(autouse=True)
def _queue_db() -> Any:
    """Back the module-level notification queue with a throwaway in-memory DB so the
    persistent queue can be exercised without touching the real database."""
    eng = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(eng)
    _notification_queue.bind(lambda: Session(eng))
    yield
    _notification_queue.bind(None)


async def test_push_queues_when_disconnected() -> None:
    ha = _ToggleHA(connected=False)
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    await push_notification(ha, cfg, "hi", category="start")
    assert ha.calls == []  # nothing delivered while offline
    assert _notification_queue.pending_count() == 1


async def test_flush_delivers_queued_on_reconnect() -> None:
    ha = _ToggleHA(connected=False)
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    await push_notification(ha, cfg, "hi", category="start")
    assert _notification_queue.pending_count() == 1

    ha.is_connected = True
    await flush_notification_queue(ha, cfg)
    assert ha.calls == [("notify", "a", {"message": "hi"})]
    assert _notification_queue.pending_count() == 0


async def test_flush_keeps_items_when_still_offline() -> None:
    ha = _ToggleHA(connected=False)
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    await push_notification(ha, cfg, "hi", category="start")
    # Reconnect callback fired but HA dropped again before the flush completed.
    await flush_notification_queue(ha, cfg)
    assert ha.calls == []
    assert _notification_queue.pending_count() == 1  # retained for the next reconnect


async def test_queue_survives_rebind_simulating_restart() -> None:
    """A row written before a 'restart' is still delivered after rebinding the queue
    to the same database — this is the whole point of persistence."""
    eng = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(eng)
    sf = lambda: Session(eng)  # noqa: E731
    _notification_queue.bind(sf)

    ha = _ToggleHA(connected=False)
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    await push_notification(ha, cfg, "hi", category="start")
    assert _notification_queue.pending_count() == 1

    # Simulate a process restart: a fresh queue object bound to the same DB file.
    _notification_queue.bind(None)
    _notification_queue.bind(sf)
    ha.is_connected = True
    await flush_notification_queue(ha, cfg)
    assert ha.calls == [("notify", "a", {"message": "hi"})]
    assert _notification_queue.pending_count() == 0


async def test_flush_drops_stale_items() -> None:
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(
        hours=cfg.notifications.queue_max_hours + 1
    )
    # Insert a stale row directly through the bound session factory.
    sf = _notification_queue._session_factory
    assert sf is not None
    with sf() as session:
        session.add(
            QueuedNotification(service="notify.a", message="old", category="start", enqueued_at=old)
        )
        session.commit()

    ha = _ToggleHA(connected=True)
    await flush_notification_queue(ha, cfg)
    assert ha.calls == []  # too old → dropped, not delivered late
    assert _notification_queue.pending_count() == 0


async def test_queue_disabled_when_max_hours_zero() -> None:
    ha = _ToggleHA(connected=False)
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    cfg.notifications.queue_max_hours = 0
    await push_notification(ha, cfg, "hi", category="start")
    assert _notification_queue.pending_count() == 0  # queuing off → dropped immediately


async def test_real_service_error_is_not_queued() -> None:
    # Connected, but the notify service itself raises → permanent error, not queued.
    class _FailingHA:
        is_connected = True

        async def call_service(self, domain: str, service: str, **data: Any) -> None:
            raise RuntimeError("Unknown service notify.a")

    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    await push_notification(_FailingHA(), cfg, "hi", category="start")
    assert _notification_queue.pending_count() == 0


async def test_queue_caps_total_items() -> None:
    from naiad.scheduler import _QUEUE_MAX_ITEMS

    cfg = _cfg_targets([{"service": "notify.a", "categories": ["start"]}])
    target = cfg.ha.notify_targets[0]
    for i in range(_QUEUE_MAX_ITEMS + 10):
        _notification_queue.enqueue(target, f"m{i}", "start", cfg)
    assert _notification_queue.pending_count() == _QUEUE_MAX_ITEMS


class _RefreshRecordingHA:
    """Records the entity ids passed to refresh_daily_max / refresh_rain_confirmed_peak."""

    def __init__(self) -> None:
        self.refreshed: list[str] = []
        self.confirmed_peak_calls: list[tuple[list[str], str]] = []

    async def refresh_daily_max(
        self,
        entity_id: str,
        start: datetime,
        end: datetime,
        *,
        include_start_state: bool = True,
        valid_until: datetime | None = None,
    ) -> None:
        # The window must cover today (local midnight up to now), not yesterday.
        assert start <= end
        # Yesterday's carried-over forecast must not count, and today's peak expires
        # at the coming local midnight.
        assert include_start_state is False
        assert valid_until is not None and valid_until > end
        self.refreshed.append(entity_id)

    async def refresh_rain_confirmed_peak(
        self,
        forecast_entities: list[str],
        rain_entity: str,
        start: datetime,
        end: datetime,
        *,
        valid_until: datetime | None = None,
    ) -> None:
        assert start <= end
        self.confirmed_peak_calls.append((forecast_entities, rain_entity))


async def test_refresh_rain_forecast_max_covers_all_precipitation_sensors(
    minimal_config: AppConfig,
) -> None:
    ha = _RefreshRecordingHA()
    await refresh_rain_forecast_max(minimal_config, ha)  # type: ignore[arg-type]
    assert set(ha.refreshed) == {
        "sensor.prec_today",
        "sensor.prec_tomorrow",
        "sensor.prec_prob_today",
        "sensor.prec_prob_tomorrow",
    }
    # The rain forecast refresh also recomputes the rain-confirmed peak for today.
    assert ha.confirmed_peak_calls == [
        (["sensor.prec_today", "sensor.prec_prob_today"], "binary_sensor.regen")
    ]


# ── Sustained-wind abort ───────────────────────────────────────────────────────


def _wind_config(
    minimal_config: AppConfig, *, basis_min: float, abort_after_min: float
) -> AppConfig:
    data = minimal_config.model_dump()
    for seq in data["sequences"].values():
        seq["basis_min_per_zone"] = basis_min
        seq["range"] = [0.0, max(0.1, basis_min * 2)]
    data["wind"] = {"abort_after_min": abort_after_min}
    return AppConfig.model_validate(data)


async def test_sustained_wind_aborts_wind_blocked_run(minimal_config: AppConfig, engine) -> None:
    """A wind alarm that outlasts the threshold aborts a running wind-blocked
    sequence with abort_reason 'wind'."""
    from naiad.domain.models import RunHistory
    from naiad.scheduler import WindAbortMonitor

    # ~3s zone, ~30ms sustained-alarm threshold.
    config = _wind_config(minimal_config, basis_min=0.05, abort_after_min=0.0005)
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(config, FakeDriver(), sf)
    ha = FakeHA()
    ha._states["binary_sensor.windalarm"] = "on"  # alarm holds through the re-check
    monitor = WindAbortMonitor(runner, config, ha)  # type: ignore[arg-type]

    await runner.start("seq_wind")
    await asyncio.sleep(0)  # let the run open its valve
    await monitor.on_wind_state(True)
    await asyncio.sleep(0.4)  # past the threshold

    assert "seq_wind" not in runner.running_run_ids()
    with Session(engine) as session:
        aborted = [h for h in session.exec(select(RunHistory)).all() if h.aborted]
    assert len(aborted) == 1
    assert aborted[0].abort_reason == "wind"


async def test_gust_does_not_abort_run(minimal_config: AppConfig, engine) -> None:
    """Wind clearing before the threshold cancels the pending abort — a brief
    gust must not stop the watering."""
    from naiad.scheduler import WindAbortMonitor

    # Long zone (2 min) so 10% of the run (12s) doesn't undercut the 3s threshold.
    config = _wind_config(minimal_config, basis_min=2.0, abort_after_min=0.05)
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(config, FakeDriver(), sf)
    ha = FakeHA()
    monitor = WindAbortMonitor(runner, config, ha)  # type: ignore[arg-type]

    await runner.start("seq_wind")
    await asyncio.sleep(0)
    await monitor.on_wind_state(True)
    await asyncio.sleep(0.05)  # gust — well under the 3s threshold
    await monitor.on_wind_state(False)
    await asyncio.sleep(0.1)

    assert "seq_wind" in runner.running_run_ids()
    await runner.stop("seq_wind")


async def test_wind_ignores_non_wind_blocked_runs(minimal_config: AppConfig, engine) -> None:
    """Sequences without wind_blocks keep running through a sustained alarm."""
    from naiad.scheduler import WindAbortMonitor

    config = _wind_config(minimal_config, basis_min=2.0, abort_after_min=0.0005)
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(config, FakeDriver(), sf)
    ha = FakeHA()
    ha._states["binary_sensor.windalarm"] = "on"
    monitor = WindAbortMonitor(runner, config, ha)  # type: ignore[arg-type]

    await runner.start("seq_1")  # wind_blocks is False for seq_1
    await asyncio.sleep(0)
    await monitor.on_wind_state(True)
    await asyncio.sleep(0.2)

    assert "seq_1" in runner.running_run_ids()
    await runner.stop("seq_1")


# ── Notifications: per-target enable switch ────────────────────────────────────


def test_notify_target_enabled_by_default() -> None:
    cfg = _cfg_targets([{"service": "notify.a"}, "notify.b"])
    assert all(tgt.enabled for tgt in cfg.ha.notify_targets)


async def test_push_skips_disabled_target() -> None:
    ha = _RecordingHA()
    cfg = _cfg_targets(
        [
            {"service": "notify.a", "enabled": False},
            {"service": "notify.b"},
        ]
    )
    await push_notification(ha, cfg, "hi", category="start")
    assert ha.calls == [("notify", "b", {"message": "hi"})]


async def test_push_disabled_target_gets_no_info_either() -> None:
    ha = _RecordingHA()
    cfg = _cfg_targets([{"service": "notify.a", "enabled": False}])
    await push_notification(ha, cfg, "hi", category="info")
    assert ha.calls == []


async def test_push_disabled_target_is_not_queued_offline() -> None:
    ha = _ToggleHA(connected=False)
    cfg = _cfg_targets([{"service": "notify.a", "enabled": False}])
    await push_notification(ha, cfg, "hi", category="start")
    assert _notification_queue.pending_count() == 0


async def test_flush_drops_items_of_target_disabled_meanwhile() -> None:
    ha = _ToggleHA(connected=False)
    cfg = _cfg_targets([{"service": "notify.a"}])
    await push_notification(ha, cfg, "hi", category="start")
    assert _notification_queue.pending_count() == 1

    ha.is_connected = True
    await flush_notification_queue(ha, _cfg_targets([{"service": "notify.a", "enabled": False}]))
    assert ha.calls == []
    assert _notification_queue.pending_count() == 0


# ── Evening reminder: only runs that will actually be attempted ────────────────


class _FakeTrigger:
    def get_next_fire_time(self, previous: datetime | None, now: datetime) -> datetime | None:
        return None


class _FakeJob:
    def __init__(self, seq_id: str, when: datetime, idx: int = 0) -> None:
        self.id = f"cron-{seq_id}#{idx}"
        self.args = [seq_id]
        self.next_run_time = when
        self.trigger = _FakeTrigger()


class _FakeScheduler:
    def __init__(self, jobs: list[_FakeJob]) -> None:
        self._jobs = jobs

    def get_jobs(self) -> list[_FakeJob]:
        return self._jobs


def _tomorrow_at(cfg: AppConfig, hour: int) -> datetime:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(cfg.timezone)
    day = datetime.now(tz).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, hour, 0, tzinfo=tz)


def _reminder_cfg() -> AppConfig:
    return _cfg_targets([{"service": "notify.a", "categories": ["reminder"]}])


async def test_reminder_lists_tomorrows_runs(engine) -> None:
    cfg = _reminder_cfg()
    ha = _RecordingHA()
    sched = _FakeScheduler([_FakeJob("seq_1", _tomorrow_at(cfg, 6))])
    await _evening_reminder(sched, cfg, ha, lambda: Session(engine))  # type: ignore[arg-type]
    assert len(ha.calls) == 1
    assert "Sequence 1" in ha.calls[0][2]["message"]


async def test_reminder_not_sent_when_master_off(engine) -> None:
    cfg = _reminder_cfg()
    with Session(engine) as s:
        s.add(UserPreference(key="master_on", value="0"))
        s.commit()
    ha = _RecordingHA()
    sched = _FakeScheduler([_FakeJob("seq_1", _tomorrow_at(cfg, 6))])
    await _evening_reminder(sched, cfg, ha, lambda: Session(engine))  # type: ignore[arg-type]
    assert ha.calls == []


async def test_reminder_not_sent_when_target_disabled(engine) -> None:
    cfg = _cfg_targets([{"service": "notify.a", "categories": ["reminder"], "enabled": False}])
    ha = _RecordingHA()
    sched = _FakeScheduler([_FakeJob("seq_1", _tomorrow_at(cfg, 6))])
    await _evening_reminder(sched, cfg, ha, lambda: Session(engine))  # type: ignore[arg-type]
    assert ha.calls == []


async def test_reminder_omits_user_skipped_run(engine) -> None:
    cfg = _reminder_cfg()
    skipped_at = _tomorrow_at(cfg, 6)
    with Session(engine) as s:
        s.add(
            SkippedRun(
                sequence_id="seq_1",
                scheduled_at=skipped_at.astimezone(UTC).replace(tzinfo=None),
            )
        )
        s.commit()
    ha = _RecordingHA()
    sched = _FakeScheduler(
        [
            _FakeJob("seq_1", skipped_at, 0),
            _FakeJob("seq_1", _tomorrow_at(cfg, 18), 1),
        ]
    )
    await _evening_reminder(sched, cfg, ha, lambda: Session(engine))  # type: ignore[arg-type]
    assert len(ha.calls) == 1
    message = ha.calls[0][2]["message"]
    assert "18:00" in message  # the later, non-skipped run is still announced
    assert "06:00" not in message


async def test_reminder_not_sent_when_only_run_is_skipped(engine) -> None:
    cfg = _reminder_cfg()
    when = _tomorrow_at(cfg, 6)
    with Session(engine) as s:
        s.add(
            SkippedRun(sequence_id="seq_1", scheduled_at=when.astimezone(UTC).replace(tzinfo=None))
        )
        s.commit()
    ha = _RecordingHA()
    sched = _FakeScheduler([_FakeJob("seq_1", when)])
    await _evening_reminder(sched, cfg, ha, lambda: Session(engine))  # type: ignore[arg-type]
    assert ha.calls == []


async def test_reminder_omits_paused_sequence(engine) -> None:
    cfg = _reminder_cfg()
    with Session(engine) as s:
        s.add(SequenceOverride(sequence_id="seq_1", paused=True))
        s.add(
            Plan(
                id=str(uuid.uuid4()),
                sequence_id="seq_1",
                scheduled_at=_tomorrow_at(cfg, 8).astimezone(UTC).replace(tzinfo=None),
            )
        )
        s.commit()
    ha = _RecordingHA()
    sched = _FakeScheduler([_FakeJob("seq_1", _tomorrow_at(cfg, 6))])
    await _evening_reminder(sched, cfg, ha, lambda: Session(engine))  # type: ignore[arg-type]
    assert ha.calls == []


async def test_expired_deferred_cron_not_notified_when_master_off(
    fast_config: AppConfig, engine
) -> None:
    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(fast_config, FakeDriver(), sf)
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=30)
    with Session(engine) as s:
        s.add(UserPreference(key="master_on", value="0"))
        s.add(DeferredCronRun(sequence_id="seq_1", created_at=past, expires_at=past))
        s.commit()
    ha = _RecordingHA()
    await _retry_deferred_cron_runs(runner, ha, fast_config, sf)  # type: ignore[arg-type]
    assert ha.calls == []


async def test_plan_conflict_is_notified_only_once(
    minimal_config: AppConfig, engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan blocked by a long run is retried every tick, but the conflict
    warning must be pushed once — not once per minute until the blocker ends."""
    import naiad.scheduler as scheduler_mod

    pushed: list[str] = []

    async def fake_push(_ha: Any, _cfg: Any, message: str, *, category: str = "info") -> None:
        pushed.append(message)

    async def fake_broadcast(_message: str, level: str = "info") -> None:
        return None

    monkeypatch.setattr(scheduler_mod, "push_notification", fake_push)
    monkeypatch.setattr(scheduler_mod, "broadcast_notification", fake_broadcast)

    sf = lambda: Session(engine)  # noqa: E731
    runner = SequenceRunner(minimal_config, FakeDriver(), sf)
    plan_id = str(uuid.uuid4())
    with Session(engine) as s:
        s.add(
            Plan(
                id=plan_id,
                sequence_id="seq_1",
                scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        s.commit()

    await runner.start("seq_1")  # 30-minute run keeps the zone reserved
    try:
        for _ in range(3):
            await _plan_tick(runner, FakeHA(), minimal_config, sf)
    finally:
        await runner.stop("seq_1")

    conflict_pushes = [m for m in pushed if "Sequence 1" in m and "conflict" in m.lower()]
    assert len(conflict_pushes) == 1
    with Session(engine) as s:
        assert s.get(Plan, plan_id) is not None  # still retried

    # Once the blocker is gone the plan starts and its conflict marker is cleared.
    await _plan_tick(runner, FakeHA(), minimal_config, sf)
    assert plan_id not in scheduler_mod._conflict_notified
    await runner.stop("seq_1")


async def test_wind_clearing_during_the_abort_does_not_leave_the_valve_open(
    minimal_config: AppConfig, engine
) -> None:
    from naiad.domain.models import RunHistory
    from naiad.scheduler import WindAbortMonitor

    closing, release = asyncio.Event(), asyncio.Event()

    class SlowOffDriver(FakeDriver):
        closed = False

        async def turn_off(self, zone: Any) -> None:
            closing.set()
            await release.wait()
            self.closed = True

    config = _wind_config(minimal_config, basis_min=5, abort_after_min=0.0005)
    driver = SlowOffDriver()
    runner = SequenceRunner(config, driver, lambda: Session(engine))
    ha = FakeHA()
    ha._states["binary_sensor.windalarm"] = "on"
    monitor = WindAbortMonitor(runner, config, ha)  # type: ignore[arg-type]
    await runner.start("seq_wind")
    await asyncio.sleep(0)
    await monitor.on_wind_state(True)
    await asyncio.wait_for(closing.wait(), timeout=2.0)
    await monitor.on_wind_state(False)  # the alarm clears while the valve is closing
    release.set()
    await asyncio.sleep(0.05)

    assert driver.closed
    assert runner.running_run_ids() == []
    with Session(engine) as session:
        assert session.exec(select(RunHistory)).one().abort_reason == "wind"


def test_late_cron_fire_still_consumes_its_skip(engine) -> None:
    """A run started within its misfire grace is still the skipped occurrence."""
    sf = lambda: Session(engine)  # noqa: E731
    now = datetime(2026, 6, 1, 6, 4, tzinfo=UTC)
    with sf() as session:
        session.add(SkippedRun(sequence_id="seq_1", scheduled_at=datetime(2026, 6, 1, 6, 0)))
        session.add(SkippedRun(sequence_id="seq_1", scheduled_at=datetime(2026, 6, 1, 6, 30)))
        session.commit()
    assert _consume_skip(sf, "seq_1", now) is True
    assert _consume_skip(sf, "seq_1", now) is False  # 06:30 is a different occurrence
