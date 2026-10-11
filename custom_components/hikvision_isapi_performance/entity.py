"""Shared base / helpers for the ISAPI entity platforms.

Kept separate from ``__init__.py`` to avoid circular imports — the
platform modules (camera / sensor / switch / button / binary_sensor)
need access to ``build_device_info`` but the integration's
``__init__.py`` is what HA loads first.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_HOST, DOMAIN, MANUFACTURER
from .coordinator import HikvisionISAPICoordinator


def build_device_info(
    entry: ConfigEntry, device_info: dict[str, Any]
) -> DeviceInfo:
    """Build a Home Assistant DeviceInfo for the ISAPI device.

    Used by every platform (camera / sensor / switch / button /
    binary_sensor) so all entities for one device group under a single
    "device" tile in HA's UI. Without this, entities show up orphaned
    in the entities list with no device parent — which is what v0.6.1
    did and what we fix in v0.6.2.
    """
    host = entry.data.get(CONF_HOST, entry.entry_id)
    mac = (device_info.get("macAddress") or "").strip()
    model = device_info.get("model", "Hikvision Device")
    name = device_info.get("deviceName") or f"Hikvision {host}"
    connections: set[tuple[str, str]] = set()
    if mac:
        connections.add(("mac", mac.lower()))
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        connections=connections,
        manufacturer=MANUFACTURER,
        model=model,
        name=name,
        sw_version=device_info.get("firmwareVersion", ""),
        configuration_url=f"https://{host}",
    )


class HikvisionISAPIEntity(CoordinatorEntity[HikvisionISAPICoordinator]):
    """Base class for all ISAPI entities (camera / sensor / switch / button).

    Adds automatic ``device_info`` binding: when the coordinator's
    first refresh populates device info, the entity picks it up and
    re-publishes its state so HA groups it under the device.

    Subclasses must still define their own ``_attr_unique_id`` /
    ``_attr_name`` / entity-specific properties.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_device_info = None  # filled by _refresh_device_info

    async def async_added_to_hass(self) -> None:
        """Refresh device_info from the coordinator when the entity joins HA."""
        await super().async_added_to_hass()
        self._refresh_device_info()

    def _refresh_device_info(self) -> None:
        """Pull device_info from the latest coordinator data, if present."""
        coordinator = self.coordinator
        if coordinator.data is not None and coordinator.data.device_info:
            self._attr_device_info = build_device_info(
                self._entry, coordinator.data.device_info
            )

    def _handle_coordinator_update(self) -> None:
        """Re-bind device_info when the coordinator's data refreshes."""
        self._refresh_device_info()
        super()._handle_coordinator_update()


def network_config_entries(
    coordinator: HikvisionISAPICoordinator, key: str
) -> list[dict[str, Any]] | None:
    """v0.9 batch 3: list-valued configuration for one probed endpoint.

    ``network_config`` lives on the **coordinator**, not on ``coordinator.data``
    — it is filled by a one-shot background probe rather than the 30 s poll
    (see ``async_probe_network_config``). So the usual
    ``HikvisionISAPISensorDescription.value_fn(data)`` signature cannot reach
    it, and every platform needs the same three-way distinction:

      * endpoint never answered          -> None   (build no entity)
      * endpoint answered, nothing there -> []     (build no entity)
      * endpoint answered with entries   -> [...]  (build one entity each)

    Centralising it here means sensor / switch / number / binary_sensor all
    gate identically, instead of four slightly different spellings of the
    same missing-key dance drifting apart.
    """
    parsed = getattr(coordinator, "network_config_value", None)
    if parsed is None:
        return None
    value = parsed(key)
    if value is None:
        return None
    # Type-guard: ``list(dict)`` silently yields the KEYS, so passing a
    # dict-valued endpoint here would produce a list of field names that
    # looks plausible and breaks downstream. Refuse instead.
    if not isinstance(value, list):
        return None
    return list(value)


def network_config_scalar(
    coordinator: HikvisionISAPICoordinator, key: str
) -> dict[str, Any] | None:
    """v0.9 batch 3: dict-valued configuration for one probed endpoint.

    For endpoints whose parser returns a single mapping (SNMP, RTSP
    certificate) rather than a list of blocks. Same None-vs-missing
    contract as ``network_config_entries``.
    """
    getter = getattr(coordinator, "network_config_value", None)
    if getter is None:
        return None
    value = getter(key)
    if value is None:
        return None
    # Type-guard, symmetric with network_config_entries: a list-valued
    # endpoint (httpHosts, QoS, DDNS) passed here must not be coerced.
    if not isinstance(value, dict):
        return None
    return dict(value)


def two_way_audio_channels(coordinator: HikvisionISAPICoordinator) -> list[dict[str, Any]]:
    """v0.9 batch 4: parsed two-way audio channels, defensively.

    Same contract as the network-config helpers above: the coordinator
    method may not exist yet (an older coordinator under test, or a platform
    listener firing before the probe wired everything up), and a listener that
    raises would take down every other entity's registration for that device.
    Returning [] means "no audio channels known", which builders already treat
    as "build nothing".
    """
    getter = getattr(coordinator, "two_way_audio_channels", None)
    if getter is None:
        return []
    value = getter()
    return list(value) if isinstance(value, list) else []


def two_way_audio_raw(coordinator: HikvisionISAPICoordinator) -> str:
    """v0.9 batch 4: captured two-way audio XML, or "" when unavailable.

    Defensive for the same reason as :func:`two_way_audio_channels`: the
    write path builds its PUT body from this raw document, and a missing
    accessor must yield an empty string (which ``build_two_way_audio_body``
    rejects with ValueError, handled by the caller) rather than raising here.
    """
    getter = getattr(coordinator, "two_way_audio_raw", None)
    if getter is None:
        return ""
    value = getter()
    return value if isinstance(value, str) else ""


def channel_entities_disabled_by_default(
    coordinator: HikvisionISAPICoordinator, channel_id: Any
) -> bool:
    """v0.8: should this channel's entities be registered disabled?

    True when the channel is the same physical camera as another
    separately-configured entry (probed: 9 of NVR 176.64's 13 channels
    match 9 standalone IPCs by serial number). Keeping both sides but
    disabling the NVR-side copy avoids two full entity sets per camera,
    while still letting the user enable the NVR view — which is the only
    place that sees all 13 channels' recording state.

    Shared by every per-channel platform (sensor / binary_sensor / switch
    / camera) so the policy lives in one place. Defensive against a
    coordinator that has not computed duplicates yet, and against device
    -level callers passing an empty channel id.
    """
    from . import dedup as _dedup

    duplicates = getattr(coordinator, "duplicate_channels", None) or set()
    if not duplicates:
        return False
    cid = "" if channel_id is None else str(channel_id).strip()
    if not cid:
        return False
    return _dedup.should_disable_channel(cid, duplicates)