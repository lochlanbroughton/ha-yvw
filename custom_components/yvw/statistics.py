"""Import metered readings into Home Assistant's long-term statistics.

The portal publishes consumption a day or so after the fact, so the readings can
never be recorded as they happen. Instead they are written straight into the
statistics tables as external statistics, timestamped with the hour they
actually belong to. That is what makes past usage show up on the Water
dashboard, and it is what lets the integration heal gaps after Home Assistant
has been offline.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_conversion import VolumeConverter

from .api import UsageReading
from .const import (
    CONF_ACCOUNT_ID,
    CONF_STATISTIC_ID,
    DOMAIN,
    MAX_HISTORY_DAYS,
    PORTAL_TIMEZONE,
)

_LOGGER = logging.getLogger(__name__)

_UNSAFE_ID_CHARS = re.compile(r"[^a-z0-9_]")

# Prices change on dates in Melbourne, which is where the readings are taken.
_PORTAL_TZ = ZoneInfo(PORTAL_TIMEZONE)


def statistic_id_for(identifier: str) -> str:
    """Return the external statistic id an identifier gives.

    The identifier is the account's, for anything new. The series is a record
    of water used at a property, which continues across the meter being
    replaced, and a swap must not start a second one: the sum is cumulative, so
    a new series would begin again at zero and the Water dashboard would have
    to be pointed somewhere else to see it.

    It still takes whatever it is given, because the migration needs it to work
    out the name an older entry was using when the serial was the identifier.
    """
    slug = _UNSAFE_ID_CHARS.sub("_", identifier.lower())
    return f"{DOMAIN}:water_consumption_{slug}"


def statistic_id_in(data: Mapping[str, Any]) -> str:
    """Return the series an entry records to.

    Normally the account's, which is what a new entry gets. An entry set up
    before identity moved off the meter serial names the series it has been
    writing to all along, and that is used instead so its history continues
    where it is.
    """
    return data.get(CONF_STATISTIC_ID) or statistic_id_for(data[CONF_ACCOUNT_ID])


def cost_statistic_id_for(consumption_id: str) -> str:
    """Return the cost series that sits beside a consumption series.

    Derived from the consumption id rather than the account, so an entry that
    kept an older serial-based series gets a cost series that matches it.
    """
    return consumption_id.replace(":water_consumption_", ":water_cost_", 1)


def _metadata(statistic_id: str, address: str) -> StatisticMetaData:
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"{address} water consumption",
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=VolumeConverter.UNIT_CLASS,
        unit_of_measurement=UnitOfVolume.LITERS,
    )


async def async_insert_statistics(
    hass: HomeAssistant,
    statistic_id: str,
    address: str,
    readings: list[UsageReading],
) -> list[UsageReading]:
    """Record readings into the meter's statistics and return the ones added.

    Normally this only appends: readings at or before the newest stored hour are
    skipped, so a poll overlapping what is already recorded costs nothing.

    But the portal is re-read over a rolling window every time, which means a
    stretch of history that went in wrong can be put right rather than left
    there. If any hour in the window disagrees with what is stored, or is
    missing from it, everything from that hour onwards is written again with the
    running total recalculated. Appending alone could never repair that, because
    a sum that is short stays short for every hour that follows it.
    """
    if not readings:
        return []

    last_stats = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )

    if last_stats and last_stats.get(statistic_id):
        last_row = last_stats[statistic_id][0]
        running_sum = float(last_row.get("sum") or 0.0)
        last_start = last_row["start"]
    else:
        _LOGGER.debug("No existing statistics for %s; starting a new series", statistic_id)
        running_sum = 0.0
        last_start = None

    ordered = sorted(readings, key=lambda item: item.start)
    repair_from = await _async_first_disagreement(hass, statistic_id, ordered)

    if repair_from is not None:
        running_sum, last_start = await _async_total_before(hass, statistic_id, repair_from)
        _LOGGER.warning(
            "Rewriting %s from %s: the stored history disagrees with the portal there",
            statistic_id,
            repair_from,
        )

    statistics: list[StatisticData] = []
    added: list[UsageReading] = []
    for reading in ordered:
        if last_start is not None and reading.start.timestamp() <= last_start:
            continue
        running_sum += reading.litres
        added.append(reading)
        statistics.append(StatisticData(start=reading.start, state=reading.litres, sum=running_sum))

    if not statistics:
        return []

    _LOGGER.debug(
        "Adding %s hourly statistics to %s (through %s)",
        len(statistics),
        statistic_id,
        statistics[-1]["start"],
    )
    async_add_external_statistics(hass, _metadata(statistic_id, address), statistics)
    return added


def _cost_metadata(statistic_id: str, address: str, currency: str) -> StatisticMetaData:
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"{address} water cost",
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=None,
        unit_of_measurement=currency,
    )


def parse_price_list(text: str) -> list[tuple[date, float]]:
    """Read a dated price list, as "YYYY-MM-DD=price; ...", in date order.

    Raises ValueError with a short reason for anything it cannot read, so the
    options form can refuse it rather than store something unusable.
    """
    prices: dict[date, float] = {}
    for part in text.replace("\n", ";").replace(",", ";").split(";"):
        part = part.strip()
        if not part:
            continue
        when, sep, amount = part.partition("=")
        if not sep:
            raise ValueError(f"'{part}' needs a date and a price, like 2026-07-01=3.8313")
        try:
            day = date.fromisoformat(when.strip())
        except ValueError as err:
            raise ValueError(f"'{when.strip()}' is not a date like 2026-07-01") from err
        try:
            price = float(amount.strip().lstrip("$"))
        except ValueError as err:
            raise ValueError(f"'{amount.strip()}' is not a price") from err
        if price < 0 or price > 100:
            raise ValueError(f"{price} is not a plausible price per kilolitre")
        if day in prices:
            raise ValueError(f"{day} is listed twice")
        prices[day] = price
    return sorted(prices.items())


def normalise_price_list(prices: list[tuple[date, float]]) -> str:
    """Write a price list back out in one canonical form."""
    return "; ".join(f"{day.isoformat()}={price:g}" for day, price in prices)


def price_on(prices: list[tuple[date, float]], day: date) -> float | None:
    """Return the price in force on a day, or None before the first one."""
    current = None
    for since, price in prices:
        if since > day:
            break
        current = price
    return current


async def async_insert_cost_statistics(
    hass: HomeAssistant,
    consumption_id: str,
    address: str,
    added: list[UsageReading],
    prices: list[tuple[date, float]],
    *,
    rebuild: bool = False,
) -> int:
    """Record what water cost, hour for hour, and return how many hours were written.

    The Energy dashboard can only price an external statistic through a cost
    statistic of its own, so one is kept beside the consumption series. Each
    hour is costed at the price in force on its date in Melbourne.

    Normally only the hours just written to consumption are costed. Their
    litres come from the readings themselves, not read back from the
    consumption series, because those were only just queued for the recorder and
    may not be stored yet.

    The whole series is built from scratch instead when there is none yet, or
    when ``rebuild`` says the price list has changed. That costs every hour of
    stored consumption, plus the ones just added, so the series always matches
    the prices as they now stand.
    """
    cost_id = cost_statistic_id_for(consumption_id)
    recorder = get_instance(hass)

    if not prices:
        if rebuild:
            recorder.async_clear_statistics([cost_id])
        return 0

    last_cost = await recorder.async_add_executor_job(
        get_last_statistics, hass, 1, cost_id, True, {"sum"}
    )
    last_row = last_cost[cost_id][0] if last_cost and last_cost.get(cost_id) else None
    from_scratch = rebuild or last_row is None

    litres_by_hour: dict[float, float] = {}
    if from_scratch:
        until = min((r.start for r in added), default=datetime.now(UTC))
        for row in await _async_stored_rows(
            hass, consumption_id, until - timedelta(days=365 * 10), until
        ):
            if row.get("state") is not None:
                litres_by_hour[row["start"]] = float(row["state"])
    elif added:
        # Anything consumption gained while costs were not being kept, such as
        # while the price list was empty, is filled in from what is stored.
        gap_from = datetime.fromtimestamp(last_row["start"], UTC) + timedelta(hours=1)
        gap_until = min(r.start for r in added)
        if gap_from < gap_until:
            for row in await _async_stored_rows(hass, consumption_id, gap_from, gap_until):
                if row.get("state") is not None:
                    litres_by_hour[row["start"]] = float(row["state"])

    for reading in added:
        litres_by_hour[reading.start.timestamp()] = reading.litres

    priced: list[tuple[float, float]] = []
    for start in sorted(litres_by_hour):
        day = datetime.fromtimestamp(start, UTC).astimezone(_PORTAL_TZ).date()
        price = price_on(prices, day)
        if price is not None:
            priced.append((start, round(litres_by_hour[start] / 1000 * price, 6)))

    if from_scratch:
        # Clearing first means hours that are no longer priced, because the
        # list now starts later, do not linger from the previous build.
        recorder.async_clear_statistics([cost_id])
        running_sum = 0.0
    elif not priced:
        return 0
    elif priced[0][0] == last_row["start"] + 3600:
        running_sum = float(last_row.get("sum") or 0.0)
    else:
        running_sum, _ = await _async_total_before(
            hass, cost_id, datetime.fromtimestamp(priced[0][0], UTC)
        )

    if not priced:
        return 0

    statistics: list[StatisticData] = []
    for start, cost in priced:
        running_sum += cost
        statistics.append(
            StatisticData(
                start=datetime.fromtimestamp(start, UTC), state=cost, sum=round(running_sum, 6)
            )
        )

    async_add_external_statistics(
        hass, _cost_metadata(cost_id, address, hass.config.currency), statistics
    )
    return len(statistics)


async def _async_stored_rows(
    hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime
) -> list[dict]:
    """Return the hourly rows already stored for a window."""
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return rows.get(statistic_id, [])


async def _async_first_disagreement(
    hass: HomeAssistant, statistic_id: str, ordered: list[UsageReading]
) -> datetime | None:
    """Return the first hour the stored history does not match the portal.

    Only hours the portal has actually reported are compared. A stored hour with
    nothing against it is left alone: the meter not reporting an hour is normal
    and is not the same as the record being wrong.
    """
    first = ordered[0].start
    # The window end is exclusive, so reach past the last hour to see it.
    last = ordered[-1].start + timedelta(hours=1)
    stored = await _async_stored_rows(hass, statistic_id, first, last)
    if not stored:
        return None

    by_start = {row["start"]: row for row in stored}
    for reading in ordered:
        row = by_start.get(reading.start.timestamp())
        if row is None:
            # Nothing stored yet for this hour. Only a problem if later hours
            # are stored, which would mean this one was skipped rather than
            # simply not reached yet.
            if reading.start.timestamp() < max(by_start):
                return reading.start
            continue
        state = row.get("state")
        if state is None or abs(float(state) - reading.litres) > 0.001:
            return reading.start
    return None


async def _async_total_before(
    hass: HomeAssistant, statistic_id: str, moment: datetime
) -> tuple[float, float | None]:
    """Return the running total and hour immediately before a point in time."""
    window_start = moment - timedelta(days=MAX_HISTORY_DAYS + 1)
    rows = await _async_stored_rows(hass, statistic_id, window_start, moment)
    earlier = [row for row in rows if row["start"] < moment.timestamp()]
    if not earlier:
        return 0.0, None
    last = max(earlier, key=lambda row: row["start"])
    return float(last.get("sum") or 0.0), last["start"]
