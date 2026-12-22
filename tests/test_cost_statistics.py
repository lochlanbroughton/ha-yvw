"""Tests for the water cost series kept beside the consumption series.

The Energy dashboard can only price an external statistic through a cost
statistic, so every hour of consumption needs a matching hour of cost, priced
at the rate in force on its date, with a running sum that never double counts.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.yvw.api import UsageReading
from custom_components.yvw.const import DEFAULT_WATER_PRICES
from custom_components.yvw.statistics import (
    async_insert_cost_statistics,
    async_insert_statistics,
    cost_statistic_id_for,
    normalise_price_list,
    parse_price_list,
    price_on,
)

MELBOURNE = ZoneInfo("Australia/Melbourne")
SERIES = "yvw:water_consumption_1234567890"
COST = "yvw:water_cost_1234567890"
ADDRESS = "1 Example St, Suburb, Vic, 3000"

# $4/kL from 1 August 2026, so a litre costs $0.004; $5/kL from 21 August.
FOUR = [(date(2026, 8, 1), 4.0)]
FOUR_THEN_FIVE = [(date(2026, 8, 1), 4.0), (date(2026, 8, 21), 5.0)]


def readings(start: datetime, litres: list[float]) -> list[UsageReading]:
    return [
        UsageReading(start=start + timedelta(hours=index), litres=value)
        for index, value in enumerate(litres)
    ]


async def _stored(hass: HomeAssistant, statistic_id: str) -> list[dict]:
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return stats.get(statistic_id, [])


async def _poll(
    hass: HomeAssistant,
    batch: list[UsageReading],
    prices: list[tuple[date, float]] = FOUR,
    *,
    rebuild: bool = False,
) -> int:
    """Do what a poll does: consumption first, then cost for what was added."""
    added = await async_insert_statistics(hass, SERIES, ADDRESS, batch)
    written = await async_insert_cost_statistics(
        hass, SERIES, ADDRESS, added, prices, rebuild=rebuild
    )
    await async_wait_recording_done(hass)
    return written


# --- The price list ----------------------------------------------------------


def test_the_default_list_is_valid_and_in_force_now() -> None:
    prices = parse_price_list(DEFAULT_WATER_PRICES)
    assert prices == [(date(2025, 7, 1), 3.5724), (date(2026, 7, 1), 3.8313)]
    assert price_on(prices, date(2026, 12, 22)) == 3.8313
    assert price_on(prices, date(2026, 6, 30)) == 3.5724
    assert price_on(prices, date(2025, 6, 30)) is None


@pytest.mark.parametrize(
    "text",
    [
        "2026-07-01=3.8313; 2025-07-01=3.5724",
        "2025-07-01 = $3.5724 ,2026-07-01=3.8313",
        "2025-07-01=3.5724\n2026-07-01=3.8313;",
    ],
)
def test_the_list_is_forgiving_about_order_and_punctuation(text: str) -> None:
    assert normalise_price_list(parse_price_list(text)) == (
        "2025-07-01=3.5724; 2026-07-01=3.8313"
    )


def test_an_empty_list_means_no_prices() -> None:
    assert parse_price_list("") == []
    assert parse_price_list(" ; ") == []


@pytest.mark.parametrize(
    "text",
    [
        "3.8313",
        "2026-13-01=3.8313",
        "2026-07-01=cheap",
        "2026-07-01=-1",
        "2026-07-01=380",
        "2026-07-01=3.8; 2026-07-01=3.9",
    ],
)
def test_an_unreadable_list_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        parse_price_list(text)


def test_cost_series_sits_beside_the_consumption_series() -> None:
    assert cost_statistic_id_for(SERIES) == COST
    assert cost_statistic_id_for("yvw:water_consumption_yaw0000001") == "yvw:water_cost_yaw0000001"


# --- Costing -----------------------------------------------------------------


async def test_each_hour_is_costed_at_the_price(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)

    assert await _poll(hass, readings(start, [100, 250, 0])) == 3

    rows = await _stored(hass, COST)
    assert [row["state"] for row in rows] == pytest.approx([0.4, 1.0, 0.0])
    assert [row["sum"] for row in rows] == pytest.approx([0.4, 1.4, 1.4])


async def test_each_hour_uses_the_price_in_force_on_its_melbourne_date(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The price changes at midnight in Melbourne, not in UTC."""
    start = datetime(2026, 8, 20, 23, 0, tzinfo=MELBOURNE)

    await _poll(hass, readings(start, [100, 100]), FOUR_THEN_FIVE)

    rows = await _stored(hass, COST)
    assert [row["state"] for row in rows] == pytest.approx([0.4, 0.5])


async def test_hours_before_the_first_price_are_not_costed(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    start = datetime(2026, 7, 31, 23, 0, tzinfo=MELBOURNE)

    assert await _poll(hass, readings(start, [100, 100])) == 1

    rows = await _stored(hass, COST)
    assert [row["sum"] for row in rows] == pytest.approx([0.4])


async def test_later_polls_continue_the_running_sum(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    await _poll(hass, readings(start, [100, 100]))

    # The portal re-serves the whole window; only the new hour is costed.
    assert await _poll(hass, readings(start, [100, 100, 50])) == 1

    rows = await _stored(hass, COST)
    assert [row["sum"] for row in rows] == pytest.approx([0.4, 0.8, 1.0])


async def test_a_poll_with_nothing_new_writes_no_cost(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    await _poll(hass, readings(start, [100]))

    assert await _poll(hass, readings(start, [100])) == 0
    assert len(await _stored(hass, COST)) == 1


async def test_existing_consumption_history_is_costed_on_first_run(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Installing this onto an entry with history prices that history too."""
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    await async_insert_statistics(hass, SERIES, ADDRESS, readings(start, [100, 200, 300]))
    await async_wait_recording_done(hass)

    # A poll that brings nothing new, as after a restart, still starts the series.
    assert await async_insert_cost_statistics(hass, SERIES, ADDRESS, [], FOUR) == 3
    await async_wait_recording_done(hass)

    rows = await _stored(hass, COST)
    assert [row["state"] for row in rows] == pytest.approx([0.4, 0.8, 1.2])
    assert [row["sum"] for row in rows] == pytest.approx([0.4, 1.2, 2.4])


async def test_first_run_with_new_hours_costs_history_and_new_hours_together(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    await async_insert_statistics(hass, SERIES, ADDRESS, readings(start, [100, 200]))
    await async_wait_recording_done(hass)

    assert await _poll(hass, readings(start, [100, 200, 300])) == 3

    rows = await _stored(hass, COST)
    assert [row["sum"] for row in rows] == pytest.approx([0.4, 1.2, 2.4])


async def test_a_changed_list_recosts_all_history(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """Entering a price late, or correcting one, fixes every hour it covers."""
    day_one = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    day_two = datetime(2026, 8, 21, 1, 0, tzinfo=MELBOURNE)
    await _poll(hass, readings(day_one, [100]))
    await _poll(hass, readings(day_two, [100]))

    # Nothing new from the portal, but the list now has the 21 August price.
    assert await _poll(hass, readings(day_two, [100]), FOUR_THEN_FIVE, rebuild=True) == 2

    rows = await _stored(hass, COST)
    assert [row["state"] for row in rows] == pytest.approx([0.4, 0.5])
    assert [row["sum"] for row in rows] == pytest.approx([0.4, 0.9])


async def test_a_rebuild_drops_hours_the_list_no_longer_covers(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    await _poll(hass, readings(start, [100, 100]))

    later_start = [(date(2026, 8, 21), 4.0)]
    assert await _poll(hass, readings(start, [100, 100]), later_start, rebuild=True) == 0
    assert await _stored(hass, COST) == []


async def test_emptying_the_list_clears_the_costs(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    await _poll(hass, readings(start, [100]))

    assert await _poll(hass, readings(start, [100, 100]), [], rebuild=True) == 0
    assert await _stored(hass, COST) == []


async def test_hours_missed_while_costs_were_off_are_filled_in(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    await _poll(hass, readings(start, [100]))
    # An empty list without a rebuild: as if costing were skipped for a poll.
    await _poll(hass, readings(start, [100, 200]), [])

    await _poll(hass, readings(start, [100, 200, 300]))

    rows = await _stored(hass, COST)
    assert [row["state"] for row in rows] == pytest.approx([0.4, 0.8, 1.2])
    assert [row["sum"] for row in rows] == pytest.approx([0.4, 1.2, 2.4])


async def test_a_corrected_hour_is_recosted_without_double_counting(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """When the portal corrects an hour, consumption is rewritten from there on."""
    start = datetime(2026, 8, 20, 1, 0, tzinfo=MELBOURNE)
    await _poll(hass, readings(start, [100, 999, 300]))

    await _poll(hass, readings(start, [100, 200, 300]))

    rows = await _stored(hass, COST)
    assert [row["state"] for row in rows] == pytest.approx([0.4, 0.8, 1.2])
    assert [row["sum"] for row in rows] == pytest.approx([0.4, 1.2, 2.4])
