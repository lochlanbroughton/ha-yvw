"""Tests for the options form's water price list."""

from __future__ import annotations

from homeassistant.components.recorder import Recorder
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.yvw.const import (
    CONF_ACCOUNT_ID,
    CONF_ADAPTIVE_START,
    CONF_CATCHUP_FROM_HOUR,
    CONF_CATCHUP_HOURS,
    CONF_INCLUDE_SESSION,
    CONF_KEEPALIVE_MINUTES,
    CONF_PROBE_ENABLED,
    CONF_PROBE_STEP_MINUTES,
    CONF_WATER_PRICES,
    DEFAULT_WATER_PRICES,
    DOMAIN,
)

SETTINGS = {
    CONF_CATCHUP_FROM_HOUR: 4,
    CONF_CATCHUP_HOURS: 6,
    CONF_ADAPTIVE_START: True,
    CONF_KEEPALIVE_MINUTES: 60,
    CONF_PROBE_ENABLED: False,
    CONF_PROBE_STEP_MINUTES: 5,
    CONF_INCLUDE_SESSION: False,
}


async def _open(hass: HomeAssistant):
    entry = MockConfigEntry(version=2, domain=DOMAIN, data={CONF_ACCOUNT_ID: "1"}, unique_id="1")
    entry.add_to_hass(hass)
    return entry, await hass.config_entries.options.async_init(entry.entry_id)


def _default_of(result, key: str):
    for marker in result["data_schema"].schema:
        if marker == key:
            return marker.description["suggested_value"]
    raise KeyError(key)


async def test_the_form_offers_the_published_prices(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    _, result = await _open(hass)
    assert result["type"] is FlowResultType.FORM
    assert _default_of(result, CONF_WATER_PRICES) == DEFAULT_WATER_PRICES


async def test_a_price_list_is_stored_tidied(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    entry, result = await _open(hass)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**SETTINGS, CONF_WATER_PRICES: "2026-07-01 = $3.8313, 2025-07-01=3.5724"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_WATER_PRICES] == "2025-07-01=3.5724; 2026-07-01=3.8313"


async def test_an_unreadable_price_list_is_sent_back(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    entry, result = await _open(hass)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**SETTINGS, CONF_WATER_PRICES: "July=3.8"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_WATER_PRICES: "invalid_prices"}
    assert "July" in result["description_placeholders"]["price_problem"]
    # What was typed stays in the box to be fixed.
    assert _default_of(result, CONF_WATER_PRICES) == "July=3.8"


async def test_clearing_the_list_turns_costs_off(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    entry, result = await _open(hass)
    result = await hass.config_entries.options.async_configure(result["flow_id"], SETTINGS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_WATER_PRICES] == ""
