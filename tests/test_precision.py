"""Relayed sensors show the decimals the remote shows them with.

A remote sensor's state can be a raw float ("16.3999996185303"): the remote
shows it rounded because of its entity registry (precision suggested by the
integration, or chosen by a user). Only states are relayed, so the integration
asks the remote for these precisions and writes them as the suggested
precision of the local entities. A precision chosen here still wins.
"""
from __future__ import annotations

import asyncio

from homeassistant.helpers import entity_registry as er

from .conftest import setup_entry, state_of, wait_for

SUGGESTED = "suggested_display_precision"


def _sensor_options(hass, entity_id):
    entry = er.async_get(hass).async_get(entity_id)
    return dict(entry.options.get("sensor") or {}) if entry else None


def _suggested(hass, entity_id):
    return (_sensor_options(hass, entity_id) or {}).get(SUGGESTED)


def _shown_precision(hass, entity_id):
    """What the frontend formats the state with (the "dp" of the registry display list)."""
    return er.async_get(hass).async_get(entity_id)._as_display_dict.get("dp")


async def _registry_event(remote, action, entity_id, changes=None):
    data = {"action": action, "entity_id": entity_id}
    if changes is not None:
        data["changes"] = changes
    await remote.push_event(data, event_type="entity_registry_updated")


async def test_relayed_sensors_get_the_precision_of_the_remote(hass, remote, config_entry):
    remote.states.update(
        {
            "sensor.temp": {"state": "16.3999996185303", "attributes": {"unit_of_measurement": "°C"}},
            "sensor.counter": {"state": "12", "attributes": {}},
            "switch.pump": {"state": "on", "attributes": {}},
        }
    )
    remote.precisions["sensor.temp"] = 1
    await setup_entry(hass, config_entry)
    await wait_for(lambda: _suggested(hass, "sensor.garage_temp") == 1)

    assert state_of(hass, "sensor.garage_temp") == "16.3999996185303"  # the state is relayed as it is
    assert _shown_precision(hass, "sensor.garage_temp") == 1
    assert _suggested(hass, "sensor.garage_counter") is None  # the remote shows it as it is
    assert _shown_precision(hass, "sensor.garage_counter") is None
    # only sensors are asked for, when the remote can filter the list
    assert remote.display_requests[0]["include_domains"] == ["sensor"]


async def test_a_precision_chosen_here_wins(hass, remote, config_entry):
    remote.states["sensor.temp"] = {"state": "16.3999996185303", "attributes": {}}
    remote.precisions["sensor.temp"] = 1
    await setup_entry(hass, config_entry)
    await wait_for(lambda: _suggested(hass, "sensor.garage_temp") == 1)

    registry = er.async_get(hass)
    registry.async_update_entity_options(
        "sensor.garage_temp", "sensor", {**_sensor_options(hass, "sensor.garage_temp"), "display_precision": 3}
    )
    remote.precisions["sensor.temp"] = 2
    await _registry_event(remote, "update", "sensor.temp", {"options": {}})
    await wait_for(lambda: _suggested(hass, "sensor.garage_temp") == 2)

    assert _sensor_options(hass, "sensor.garage_temp")["display_precision"] == 3
    assert _shown_precision(hass, "sensor.garage_temp") == 3


async def test_precisions_follow_the_remote_registry(hass, remote, config_entry):
    """Changed, removed, or set on a sensor added later (a new ESPHome device)."""
    remote.states["sensor.temp"] = {"state": "16.3999996185303", "attributes": {}}
    remote.precisions["sensor.temp"] = 1
    await setup_entry(hass, config_entry)
    await wait_for(lambda: _suggested(hass, "sensor.garage_temp") == 1)

    remote.precisions["sensor.temp"] = 2
    await _registry_event(remote, "update", "sensor.temp", {"options": {}})
    await wait_for(lambda: _suggested(hass, "sensor.garage_temp") == 2)

    del remote.precisions["sensor.temp"]
    await _registry_event(remote, "update", "sensor.temp", {"options": {"sensor": {SUGGESTED: 2}}})
    await wait_for(lambda: _suggested(hass, "sensor.garage_temp") is None)
    assert "sensor" not in er.async_get(hass).async_get("sensor.garage_temp").options

    # a new sensor: created in the registry, then its first state
    remote.precisions["sensor.humidity"] = 0
    await _registry_event(remote, "create", "sensor.humidity")
    await remote.set_state("sensor.humidity", "61.2999992370605")
    await wait_for(lambda: _suggested(hass, "sensor.garage_humidity") == 0)


async def test_registry_changes_that_cannot_change_a_precision_are_ignored(hass, remote, config_entry):
    """A rename, another domain, or an entity this link never relays: no new request."""
    remote.states["sensor.temp"] = {"state": "16.3999996185303", "attributes": {}}
    remote.precisions["sensor.temp"] = 1
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "exclude_entity_prefixes": ["remote_leudon_"]}
    )
    await setup_entry(hass, config_entry)
    await wait_for(lambda: _suggested(hass, "sensor.garage_temp") == 1)
    requests = len(remote.display_requests)

    await _registry_event(remote, "update", "sensor.temp", {"name": None})
    await _registry_event(remote, "update", "switch.pump", {"options": {}})
    await _registry_event(remote, "remove", "sensor.temp")
    # in a mesh, the precision the remote writes on its copy of one of our sensors
    await _registry_event(remote, "update", "sensor.remote_leudon_temp", {"options": {}})
    await asyncio.sleep(0.3)

    assert len(remote.display_requests) == requests


async def test_registry_changes_in_a_burst_make_one_request(hass, remote, config_entry):
    remote.states["sensor.temp"] = {"state": "16.3999996185303", "attributes": {}}
    await setup_entry(hass, config_entry)
    await wait_for(lambda: len(remote.display_requests) == 1)

    for entity in ("sensor.a", "sensor.b", "sensor.c"):
        await _registry_event(remote, "create", entity)
    await wait_for(lambda: len(remote.display_requests) == 2)
    await asyncio.sleep(0.3)
    assert len(remote.display_requests) == 2


async def test_older_remotes(hass, remote, config_entry):
    """Without the filter the whole list is asked for; without the list nothing changes."""
    remote.states["sensor.temp"] = {"state": "16.3999996185303", "attributes": {}}
    remote.precisions["sensor.temp"] = 1
    remote.display_list = "unfiltered"
    await setup_entry(hass, config_entry)
    await wait_for(lambda: _suggested(hass, "sensor.garage_temp") == 1)
    assert "include_domains" not in remote.display_requests[-1]

    # a remote that has no such list (or a drop before it answers): what is known stays
    remote.display_list = "missing"
    connections = remote.connection_count
    await remote.drop()
    await wait_for(lambda: remote.connection_count > connections and len(remote.display_requests) >= 4)
    await remote.set_state("sensor.temp", "16.5")
    await wait_for(lambda: state_of(hass, "sensor.garage_temp") == "16.5")
    assert _suggested(hass, "sensor.garage_temp") == 1


async def test_a_remote_without_the_list_still_relays(hass, remote, config_entry):
    remote.states["sensor.temp"] = {"state": "16.3999996185303", "attributes": {}}
    remote.display_list = "missing"
    await setup_entry(hass, config_entry)
    await wait_for(lambda: len(remote.display_requests) == 2)  # filtered, then whole
    await wait_for(lambda: state_of(hass, "sensor.garage_temp") == "16.3999996185303")
    assert _sensor_options(hass, "sensor.garage_temp") == {}
