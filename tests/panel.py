"""A reference panel, served through the SPAN library as the integration runs it."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from ebus_panel_sim import load_reference_capture
from ebus_sdk import encode_empty_string
from span_panel_api.adapters import resolve_adapter
from span_panel_api.dispatch import select_adapter_key
from span_panel_api.models import V2HomieSchema


def adapter(name: str = "r202645-a") -> Any:
    """The library's adapter, holding everything the captured panel published."""
    tree = load_reference_capture(name).tree
    root = next(
        one
        for one, device in tree.items()
        if device.description["type"].endswith("distribution-enclosure")
    )
    version = tree[root].properties["info/data-model-version"]
    schema = V2HomieSchema(
        firmware_version="", types_schema_hash="", types={}, data_model_version=version
    )
    found = resolve_adapter(*select_adapter_key(version))(root, schema)
    for device_id in sorted(tree, key=lambda one: one != root):
        device = tree[device_id]
        topics = {"$description": json.dumps(dict(device.description)), "$state": "ready"}
        topics |= {
            topic: value or encode_empty_string(value) for topic, value in device.properties.items()
        }
        for topic, payload in topics.items():
            found.handle_message(f"ebus/5/{device_id}/{topic}", payload)
    assert found.is_ready()
    return found


def runtime(one: Any) -> Any:
    """The runtime data the SPAN integration keeps for a panel."""
    return SimpleNamespace(
        coordinator=SimpleNamespace(client=SimpleNamespace(adapter=one), data=None)
    )


def publish(one: Any, value: str) -> None:
    """The panel reports its first circuit's power."""
    circuit = next(
        device
        for device in one._children()
        if device.description["type"].endswith(".circuit") and device.get_property("info", "spaces")
    )
    one.handle_message(f"ebus/5/{circuit.device_id}/meter/active-power", value)
