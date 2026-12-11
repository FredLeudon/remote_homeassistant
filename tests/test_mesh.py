"""Several instances importing each other: what this fork adds to keep them from looping.

Each instance imports the others with its own entity prefix and excludes the
prefixes of every instance, so an entity never comes back to where it started.
Subscribed events carry their context: one already seen here is not fired again.
YAML instances get their options before connecting, even when the remote is down.
"""
from __future__ import annotations

from homeassistant import data_entry_flow
from homeassistant.setup import async_setup_component

from custom_components.remote_homeassistant.const import DOMAIN

from .conftest import TOKEN, setup_entry, state_of, wait_for


def _entry_with_options(config_entry, hass, **options):
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, options={**config_entry.options, **options})
    return config_entry


async def _push_event(remote, event_type, data, context_id):
    """Send a subscribed event with the given context, as a remote that relays it would."""
    for ws, subscriptions in list(remote._subscriptions.items()):
        if (sub_id := subscriptions.get(event_type)) is None:
            continue
        await ws.send_json(
            {
                "id": sub_id,
                "type": "event",
                "event": {
                    "event_type": event_type,
                    "data": data,
                    "origin": "REMOTE",
                    "time_fired": "2026-12-11T12:00:00+00:00",
                    "context": {"id": context_id, "user_id": None, "parent_id": None},
                },
            }
        )


async def test_entities_with_an_excluded_prefix_are_not_relayed(hass, remote, config_entry):
    """With or without the domain; a blank prefix must not exclude everything."""
    remote.states.update(
        {
            "sensor.temp": {"state": "20", "attributes": {}},
            "switch.pump": {"state": "on", "attributes": {}},
            "sensor.remote_leudon_temp": {"state": "18", "attributes": {}},
            "light.remote_bry_desk": {"state": "on", "attributes": {}},
            "switch.remote_bry_pump": {"state": "off", "attributes": {}},
        }
    )
    _entry_with_options(config_entry, hass, exclude_entity_prefixes=["remote_leudon_", "light.remote_bry_", "  "])
    await setup_entry(hass, config_entry)
    await wait_for(lambda: state_of(hass, "switch.garage_remote_bry_pump") == "off")

    assert state_of(hass, "sensor.garage_temp") == "20"
    assert state_of(hass, "switch.garage_pump") == "on"
    assert hass.states.get("sensor.garage_remote_leudon_temp") is None
    assert hass.states.get("light.garage_remote_bry_desk") is None

    # nor later, when they change
    await remote.set_state("sensor.remote_leudon_temp", "19")
    await remote.set_state("sensor.temp", "21")
    await wait_for(lambda: state_of(hass, "sensor.garage_temp") == "21")
    assert hass.states.get("sensor.garage_remote_leudon_temp") is None

    # still offered in the options form, to be excluded one by one if wanted
    assert "sensor.remote_leudon_temp" in config_entry.runtime_data._all_entity_names


async def test_update_entities_are_not_relayed_by_default(hass, remote, config_entry):
    """They would show here as updates to install, for software of the remote."""
    remote.states["update.frigate"] = {"state": "on", "attributes": {"installed_version": "1"}}
    remote.states["switch.pump"] = {"state": "on", "attributes": {}}
    await setup_entry(hass, config_entry)
    await wait_for(lambda: state_of(hass, "switch.garage_pump") == "on")
    assert hass.states.get("update.garage_frigate") is None


async def test_update_entities_are_relayed_when_asked_for(hass, remote, config_entry):
    remote.states["update.frigate"] = {"state": "on", "attributes": {"installed_version": "1"}}
    _entry_with_options(config_entry, hass, import_updates=True)
    await setup_entry(hass, config_entry)
    await wait_for(lambda: state_of(hass, "update.garage_frigate") == "on")


async def test_a_subscribed_event_sent_back_is_not_fired_again(hass, remote, config_entry):
    """Both instances subscribe to the event: without this, it would bounce between them forever."""
    _entry_with_options(config_entry, hass, subscribe_events=["my_event"])
    await setup_entry(hass, config_entry)
    await wait_for(lambda: any("my_event" in subs for subs in remote._subscriptions.values()))

    fired = []
    hass.bus.async_listen("my_event", lambda event: fired.append(event.context.id))
    hass.bus.async_fire("my_event", {"n": 1})
    await hass.async_block_till_done()
    local_id = fired[0]

    # the remote got it from us and sends it back: ignored
    await _push_event(remote, "my_event", {"n": 1}, local_id)
    # an event of the remote itself: fired here once
    await _push_event(remote, "my_event", {"n": 2}, "remote-context")
    await wait_for(lambda: len(fired) == 2)
    # the same one again, e.g. through a third instance: ignored
    await _push_event(remote, "my_event", {"n": 2}, "remote-context")
    await _push_event(remote, "my_event", {"n": 3}, "another-context")
    await wait_for(lambda: len(fired) == 3)

    assert fired == [local_id, "remote-context", "another-context"]


def _yaml(remote, **options):
    return {DOMAIN: {"instances": [{"host": "127.0.0.1", "port": remote.server.port, "access_token": TOKEN, **options}]}}


async def test_yaml_options_apply_before_connecting_even_with_the_remote_down(hass, remote, config_entry):
    """Instances restarted together: the YAML of a known remote must not wait for it to answer."""
    remote.states["sensor.temp"] = {"state": "20", "attributes": {}}
    remote.states["sensor.remote_leudon_temp"] = {"state": "18", "attributes": {}}
    config_entry.add_to_hass(hass)
    remote.available = False

    assert await async_setup_component(
        hass,
        DOMAIN,
        _yaml(remote, entity_prefix="yaml_", exclude={"entity_prefixes": ["remote_leudon_"]}),
    )
    # the entry is set up, and its link retrying: no wait for the remote
    assert config_entry.options["entity_prefix"] == "yaml_"
    assert config_entry.options["exclude_entity_prefixes"] == ["remote_leudon_"]
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1

    remote.available = True
    await wait_for(lambda: state_of(hass, "sensor.yaml_temp") == "20")
    assert hass.states.get("sensor.yaml_remote_leudon_temp") is None


async def test_a_new_yaml_instance_is_imported_once_its_remote_answers(hass, remote, caplog):
    remote.states["sensor.temp"] = {"state": "20", "attributes": {}}
    remote.available = False

    assert await async_setup_component(
        hass, DOMAIN, _yaml(remote, entity_prefix="garage_", exclude={"entity_prefixes": ["remote_"]})
    )
    await wait_for(lambda: remote.discovery_count >= 2)  # tried again
    assert not hass.config_entries.async_entries(DOMAIN)
    assert "YAML remote instance #1 is not reachable (ApiProblem: HTTP 503)" in caplog.text

    remote.available = True
    await wait_for(lambda: state_of(hass, "sensor.garage_temp") == "20")
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.title == "Garage (YAML)"
    assert entry.options["exclude_entity_prefixes"] == ["remote_"]
    assert "YAML remote instance #1 answered" in caplog.text


async def test_the_options_form_sets_and_clears_the_excluded_prefixes(hass, remote, config_entry):
    remote.states["switch.pump"] = {"state": "on", "attributes": {}}
    await setup_entry(hass, config_entry)
    await wait_for(lambda: len(config_entry.runtime_data._all_entity_names) == 1)

    async def _save(filters):
        result = await hass.config_entries.options.async_init(config_entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"entity_prefix": "garage_", "service_prefix": "garage_"}
        )
        assert result["step_id"] == "domain_entity_filters"
        result = await hass.config_entries.options.async_configure(result["flow_id"], filters)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
        assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY

    await _save({"exclude_entity_prefixes": ["remote_bry_", "remote_leudon_"], "import_updates": True})
    assert config_entry.options["exclude_entity_prefixes"] == ["remote_bry_", "remote_leudon_"]
    assert config_entry.options["import_updates"] is True
    await wait_for(lambda: remote.connection_count == 2)  # saving reloads the entry

    await _save({"import_updates": False})  # every prefix removed from the list; a checkbox is always sent
    assert "exclude_entity_prefixes" not in config_entry.options
    assert config_entry.options["import_updates"] is False
    await wait_for(lambda: remote.connection_count == 3)
