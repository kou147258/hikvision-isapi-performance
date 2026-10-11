"""Switch platform for Hikvision ISAPI.

One switch per channel that toggles recording on/off via
``/ISAPI/ContentMgmt/InputProxy/channels/{id}/capabilities?recording=On|Off``.

The switch is *optimistic*: it flips the local state immediately on
user toggle and then sends the ISAPI PUT. The coordinator's next
poll confirms / reverts if Hikvision rejected the change.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import capabilities as _caps
from . import image_entities as _ie
from .const import (
    DOMAIN,
    ISAPI_IMAGE_CHANNELS,
    ISAPI_INPUT_PROXY_CHANNELS,
    ISAPI_SYSTEM_NETWORK_DDNS,
    ISAPI_SYSTEM_NETWORK_SNMP,
    ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS,
    ISAPI_SYSTEM_VIDEO_INPUTS_CHANNELS_MOTION_DETECTION,
)
from .coordinator import HikvisionISAPICoordinator
from .entity import (
    HikvisionISAPIEntity,
    channel_entities_disabled_by_default,
    network_config_entries,
    network_config_scalar,
    two_way_audio_channels,
    two_way_audio_raw,
)
from .isapi_client import (
    ISAPIConnectionError,
    ISAPIClient,
    ISAPIError,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up per-channel recording + motion-detection switches."""
    coordinator: HikvisionISAPICoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = [
        HikvisionISAPIRecordingSwitch(coordinator, entry, ch)
        for ch in coordinator.channels
    ]
    # v0.8: motion-detection switches. Built from the probe cache, which is
    # normally still empty here (the probe is deferred until channels land),
    # so the dedicated listener below usually does the registering.
    motion_entities = _build_motion_detection_entities(coordinator, entry)
    entities.extend(motion_entities)
    coordinator._hikvision_isapi_performance_motion_switch_added = [  # type: ignore[attr-defined]
        e._channel_id for e in motion_entities
    ]
    async_add_entities(entities)

    if not getattr(coordinator, "_hikvision_isapi_performance_switch_added", False):
        coordinator._hikvision_isapi_performance_switch_added = False  # type: ignore[attr-defined]

        # v0.7.3: was ``async def`` and therefore never ran — HA calls
        # ``async_add_listener`` callbacks synchronously and discards the
        # result, so the coroutine was never awaited. Because platforms are
        # set up BEFORE the first refresh, ``coordinator.channels`` is empty
        # at setup time and this listener was the only path that could
        # register the per-channel recording switches. Body has no await.
        def _on_update() -> None:
            if getattr(coordinator, "_hikvision_isapi_performance_switch_added", False):
                return
            if coordinator.data is None:
                return
            new_entities = [
                HikvisionISAPIRecordingSwitch(coordinator, entry, ch)
                for ch in coordinator.channels
            ]
            if not new_entities:
                return
            coordinator._hikvision_isapi_performance_switch_added = True  # type: ignore[attr-defined]
            async_add_entities(new_entities)

        coordinator.async_add_listener(_on_update)

    # v0.8: separate listener for motion-detection switches. It cannot
    # share ``_switch_added`` above: that flag latches on the first refresh
    # that has channels, which happens BEFORE the motion probe completes,
    # so the motion switches would never be registered. It is also
    # incremental — channels whose probe succeeds later still get a switch.
    coordinator.async_add_listener(
        _make_motion_switch_listener(coordinator, entry, async_add_entities)
    )

    # v0.9 batch 3: DDNS / SNMP switches. Registered with its OWN flag —
    # ``_switch_added`` above latches on the first refresh that has
    # channels, which happens well before ``async_probe_network_config``
    # fills ``network_config``, so sharing it would mean these never
    # register. Registered unconditionally: the builder returns [] for
    # devices that answer neither endpoint (176.16/17 have no DDNS or SNMP
    # capture at all), and the listener only latches once something lands.
    if not getattr(
        coordinator, "_hikvision_isapi_performance_network_switch_added", False
    ):
        coordinator.async_add_listener(
            _make_network_switch_listener(coordinator, entry, async_add_entities)
        )

    # v0.9 batch 4: image bool switches (backlight compensation, highlight
    # suppression, image flip, EIS, PTZ enable, ...) and two-way audio enable
    # switches. Both read probe-once caches filled by deferred background
    # tasks, so each gets its own listener and neither can share the flags
    # above — ``_switch_added`` latches on the first refresh with channels,
    # long before either probe completes.
    if not getattr(
        coordinator, "_hikvision_isapi_performance_image_switch_added", False
    ):
        coordinator.async_add_listener(
            _make_image_switch_listener(coordinator, entry, async_add_entities)
        )

    coordinator.async_add_listener(
        _make_audio_switch_listener(coordinator, entry, async_add_entities)
    )


def _make_motion_switch_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Incremental listener: register motion switches as probes complete.

    Must stay a plain sync function: HA's ``async_add_listener`` expects
    ``Callable[[], None]`` and calls callbacks synchronously, discarding
    the return value — an ``async def`` here would never run its body
    (the v0.7.3 dead-listener defect).
    """
    already: set[str] = set(
        getattr(
            coordinator,
            "_hikvision_isapi_performance_motion_switch_added",
            None,
        ) or []
    )

    def _on_update() -> None:
        motion = getattr(coordinator, "motion_detection", None) or {}
        if not motion:
            return
        new_ids = set(motion) - already
        if not new_ids:
            return
        built = _build_motion_detection_entities(coordinator, entry)
        new_entities = [e for e in built if e._channel_id in new_ids]
        if not new_entities:
            return
        already.update(new_ids)
        coordinator._hikvision_isapi_performance_motion_switch_added = list(already)  # type: ignore[attr-defined]
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPIRecordingSwitch(HikvisionISAPIEntity, SwitchEntity):
    """A switch that toggles recording on/off for one channel."""

    _attr_translation_key = "recording"

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        channel: dict[str, Any],
    ) -> None:
        super().__init__(coordinator, entry)
        self._channel = channel
        self._attr_unique_id = f"{entry.entry_id}_record_{channel['id']}"
        self._attr_name = channel.get("name") or f"Channel {channel['id']}"

    @property
    def channel_id(self) -> str:
        return self._channel["id"]

    @property
    def is_on(self) -> bool | None:
        if self.coordinator.data is None:
            return None
        for ch in self.coordinator.data.channels:
            if ch["id"] == self.channel_id:
                # v0.7.4: ``recording`` is tri-state (see
                # coordinator._tri_record_status). ``None`` means no
                # endpoint reported <recordStatus>, so the switch must
                # render "unknown" instead of asserting "off" — the old
                # ``bool(ch.get("recording"))`` coerced None to False.
                recording = ch.get("recording")
                if recording is None:
                    return None
                return bool(recording)
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_recording(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_recording(False)

    async def _set_recording(self, on: bool) -> None:
        coordinator = self.coordinator
        path = (
            f"{ISAPI_INPUT_PROXY_CHANNELS}/{self.channel_id}/"
            f"capabilities?recording={'On' if on else 'Off'}"
        )
        try:
            async with ISAPIClient(
                host=coordinator._host,
                port=coordinator._port,
                username=coordinator._username,
                password=coordinator._password,
                verify_ssl=coordinator._verify_ssl,
                use_https=coordinator._use_https,
                timeout=10,
            ) as client:
                await client.put_text(path, "")
        except (ISAPIConnectionError, ISAPIError) as exc:
            _LOGGER.warning(
                "Failed to set recording=%s for channel %s: %s",
                "on" if on else "off",
                self.channel_id,
                exc,
            )
            # Trigger a refresh so the next poll re-reads the actual state.
            await coordinator.async_request_refresh()
        else:
            # Optimistic local state update.
            self._channel["recording"] = on
            self.async_write_ha_state()
            await coordinator.async_request_refresh()


# ── v0.8: motion-detection enable switch ────────────────────────────


def _motion_channel_name(
    coordinator: HikvisionISAPICoordinator, channel_id: str
) -> str:
    """Display name for a channel, preferring the camera's real name."""
    for ch in getattr(coordinator, "channels", None) or []:
        if str(ch.get("id", "")) == str(channel_id) and ch.get("name"):
            return str(ch["name"])
    data = getattr(coordinator, "data", None)
    for ch in (getattr(data, "channels", None) or []):
        if str(ch.get("id", "")) == str(channel_id) and ch.get("name"):
            return str(ch["name"])
    return f"通道 {channel_id}"


def _build_motion_detection_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[SwitchEntity]:
    """Build one motion-detection switch per probed channel.

    Gated on the probe result rather than ``coordinator.channels``: a
    device that answers 403 on motionDetection (176.65 / DS-7708N-I4
    V4.1.18) has no such setting to toggle, and creating one would leave a
    permanently-"unknown" switch.
    """
    motion = getattr(coordinator, "motion_detection", None) or {}
    entities = [
        HikvisionISAPIMotionDetectionSwitch(
            coordinator, entry, str(channel_id),
            _motion_channel_name(coordinator, channel_id),
        )
        for channel_id, cfg in motion.items()
        if cfg.get("enabled") is not None
    ]
    # v0.8 dedup: disable the NVR-side switch for a camera that is also
    # configured directly, matching the other per-channel platforms.
    for ent in entities:
        if channel_entities_disabled_by_default(coordinator, ent._channel_id):
            ent._attr_entity_registry_enabled_default = False
    return entities


class HikvisionISAPIMotionDetectionSwitch(HikvisionISAPIEntity, SwitchEntity):
    """Toggle per-channel motion detection (v0.8).

    This entity WRITES device configuration. It shares
    ``capabilities.build_motion_detection_body`` with the sensitivity
    number, which mutates only ``<enabled>`` on the captured document so
    the user's detection region (``gridMap``), sampling interval and
    trigger times survive the round trip — a hand-built minimal document
    would reset all of them.

    On PUT failure the cache is left untouched, so the switch snaps back
    to what the device actually holds instead of showing a rejected value.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:motion-sensor"

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        channel_id: str,
        channel_name: str,
    ) -> None:
        super().__init__(coordinator, entry)
        self._channel_id = channel_id
        self._attr_unique_id = (
            f"{entry.entry_id}_channel_{channel_id}_motion_detection"
        )
        self._attr_name = f"{channel_name} 移动侦测"

    @property
    def _cfg(self) -> dict[str, Any]:
        return (getattr(self.coordinator, "motion_detection", None) or {}).get(
            self._channel_id, {}
        )

    @property
    def is_on(self) -> bool | None:
        enabled = self._cfg.get("enabled")
        if enabled is None:
            return None
        return bool(enabled)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_enabled(False)

    async def _set_enabled(self, on: bool) -> None:
        coordinator = self.coordinator
        cfg = self._cfg
        body = _caps.build_motion_detection_body(
            cfg.get("_raw_xml", ""), enabled=on
        )
        path = ISAPI_SYSTEM_VIDEO_INPUTS_CHANNELS_MOTION_DETECTION.format(
            id=self._channel_id
        )
        try:
            async with ISAPIClient(
                host=coordinator._host,
                port=coordinator._port,
                username=coordinator._username,
                password=coordinator._password,
                verify_ssl=coordinator._verify_ssl,
                use_https=coordinator._use_https,
                timeout=10,
            ) as client:
                await client.put_xml(path, body)
        except (ISAPIConnectionError, ISAPIError) as exc:
            _LOGGER.warning(
                "Failed to set motionDetection enabled=%s for channel %s: %s",
                on, self._channel_id, exc,
            )
            return

        # Optimistic update, then read back to confirm the device took it.
        if cfg:
            cfg["enabled"] = on
        self.async_write_ha_state()
        refresh = getattr(
            coordinator, "async_refresh_motion_detection", None
        )
        if refresh is not None:
            await refresh(self._channel_id)
        else:
            await coordinator.async_request_refresh()


# ── v0.9 batch 3: DDNS / SNMP enable switches ─────────────────────────
#
# Both endpoints carry credentials the integration must never surface:
# DDNS has ``deviceDomainName``/``userName`` (account identity) and SNMP has
# ``readCommunity``/``writeCommunity`` (passwords — on 176.10 the write
# community is literally "publie", which is why no default may be assumed).
# The parsers in capabilities.py do not return those keys at all, so the
# only thing an entity here can expose is the enable flag.
#
# Because those fields exist in the raw document, write-back MUST mutate the
# captured XML rather than emit a minimal body: rebuilding
# <SNMP><SNMPv1c><enabled>..</enabled></SNMPv1c></SNMP> by hand would erase
# the user's community strings and trap receivers.


def _build_ddns_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[SwitchEntity]:
    """One switch per DDNS entry the device reports.

    Entry count is device-specific: 176.13 reports two entries, the other
    six report one. All are disabled on the fleet, which is a real state —
    ``False`` is rendered OFF, never skipped.

    The provider is carried in the entity name (DynDNS on six devices,
    HiDDNS on 176.18) rather than exposed as a separate low-value sensor.
    """
    entries = network_config_entries(coordinator, "ddns")
    if not entries:
        return []
    out: list[SwitchEntity] = []
    for index, ddns in enumerate(entries, start=1):
        enabled = ddns.get("enabled")
        if enabled is None:
            # Firmware reported the block but not its state — a switch that
            # can never read would be worse than no switch.
            continue
        entry_id = str(ddns.get("id") or index)
        out.append(
            HikvisionISAPIDdnsSwitch(
                coordinator, entry, entry_id, ddns.get("provider"), index
            )
        )
    return out


def _build_snmp_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[SwitchEntity]:
    """One switch per SNMP version the device actually reports.

    Sections absent from a firmware are omitted by the parser, so a device
    that only implements v1c gets one switch instead of three entities
    stuck on unknown. On 176.10 all three are present with v1c=false,
    v2c=true, advanced=false.
    """
    snmp = network_config_scalar(coordinator, "snmp")
    if not snmp:
        return []
    sections = snmp.get("sections") or {}
    out: list[SwitchEntity] = []
    for section in ("v1c", "v2c", "advanced"):
        cfg = sections.get(section)
        if not cfg or cfg.get("enabled") is None:
            continue
        out.append(HikvisionISAPISnmpSwitch(coordinator, entry, section))
    return out


def _make_network_switch_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Incremental listener: register DDNS / SNMP switches after the probe.

    Incremental rather than one-shot-latching: DDNS and SNMP are separate
    endpoints, and a global latch set by whichever registers first would
    lock out the other. Tracks registered ``_switch_key`` values so each
    entity is added exactly once while still allowing later probe results
    to add more.

    Must stay a plain sync function (v0.7.3 dead-listener defect).
    """
    already: set[str] = set(
        getattr(
            coordinator, "_hikvision_isapi_performance_network_switch_keys", []
        )
        or []
    )

    def _on_update() -> None:
        if getattr(
            coordinator, "_hikvision_isapi_performance_network_switch_added", False
        ):
            return
        candidates = _build_ddns_entities(
            coordinator, entry
        ) + _build_snmp_entities(coordinator, entry)
        new_entities = [e for e in candidates if e._switch_key not in already]
        if not new_entities:
            return
        already.update(e._switch_key for e in new_entities)
        coordinator._hikvision_isapi_performance_network_switch_keys = list(  # type: ignore[attr-defined]
            already
        )
        coordinator._hikvision_isapi_performance_network_switch_added = bool(  # type: ignore[attr-defined]
            already
        )
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPIDdnsSwitch(HikvisionISAPIEntity, SwitchEntity):
    """Toggle one DDNS entry (v0.9 batch 3).

    Writes device configuration via ``build_ddns_body``, which flips only
    the targeted entry's ``<enabled>`` — on 176.13 (two entries) enabling
    entry 2 leaves entry 1 alone, and the provider is preserved.

    Multi-instance (one per DDNS entry), therefore no ``translation_key``:
    in real HA a translation_key outranks ``_attr_name``, so both of
    176.13's entries would render under one identical label.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:wan"

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        entry_id: str,
        provider: str | None,
        index: int,
    ) -> None:
        super().__init__(coordinator, entry)
        self._entry_id = entry_id
        self._switch_key = f"ddns:{entry_id}"
        self._attr_unique_id = f"{entry.entry_id}_ddns_{entry_id}"
        # provider is the user's chosen DDNS service, not a secret; naming
        # it saves a separate single-value sensor.
        suffix = f" ({provider})" if provider else ""
        self._attr_name = f"DDNS {index}{suffix}"

    @property
    def _cfg(self) -> dict[str, Any] | None:
        for ddns in network_config_entries(self.coordinator, "ddns") or []:
            if str(ddns.get("id")) == self._entry_id:
                return ddns
        return None

    @property
    def is_on(self) -> bool | None:
        cfg = self._cfg
        if cfg is None:
            return None
        enabled = cfg.get("enabled")
        return None if enabled is None else bool(enabled)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_enabled(False)

    async def _set_enabled(self, on: bool) -> None:
        coordinator = self.coordinator
        try:
            body = _caps.build_ddns_body(
                coordinator.network_config_raw("ddns"),
                entry_id=self._entry_id,
                enabled=on,
            )
        except ValueError as exc:
            _LOGGER.warning(
                "Refusing to write DDNS entry %s: %s", self._entry_id, exc
            )
            return
        try:
            async with ISAPIClient(
                host=coordinator._host,
                port=coordinator._port,
                username=coordinator._username,
                password=coordinator._password,
                verify_ssl=coordinator._verify_ssl,
                use_https=coordinator._use_https,
                timeout=10,
            ) as client:
                await client.put_xml(ISAPI_SYSTEM_NETWORK_DDNS, body)
        except (ISAPIConnectionError, ISAPIError) as exc:
            _LOGGER.warning(
                "Failed to set DDNS entry %s enabled=%s: %s",
                self._entry_id, on, exc,
            )
            return

        cfg = self._cfg
        if cfg is not None:
            cfg["enabled"] = on
        self.async_write_ha_state()
        refresh = getattr(coordinator, "async_refresh_network_config", None)
        if refresh is not None:
            await refresh("ddns")
        else:
            await coordinator.async_request_refresh()


class HikvisionISAPISnmpSwitch(HikvisionISAPIEntity, SwitchEntity):
    """Toggle one SNMP version (v1c / v2c / v3-advanced).

    Writes device configuration via ``build_snmp_body``, which flips only the
    targeted section's ``<enabled>`` so the community strings and the trap
    receiver list survive — a hand-built minimal body would erase both.

    The community strings are deliberately unreachable here: the parser
    never returns them. Only the enable flag is exposed.

    Multi-instance (one per SNMP section), therefore no ``translation_key``.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:router-network"

    # section key -> user-facing label
    _SNMP_LABELS = {
        "v1c": "SNMP v1",
        "v2c": "SNMP v2c",
        "advanced": "SNMP v3",
    }

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        section: str,
    ) -> None:
        super().__init__(coordinator, entry)
        self._section = section
        self._switch_key = f"snmp:{section}"
        self._attr_unique_id = f"{entry.entry_id}_snmp_{section}"
        self._attr_name = self._SNMP_LABELS.get(section, f"SNMP {section}")

    @property
    def _cfg(self) -> dict[str, Any] | None:
        snmp = network_config_scalar(self.coordinator, "snmp")
        if not snmp:
            return None
        return (snmp.get("sections") or {}).get(self._section)

    @property
    def is_on(self) -> bool | None:
        cfg = self._cfg
        if cfg is None:
            return None
        enabled = cfg.get("enabled")
        return None if enabled is None else bool(enabled)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_enabled(False)

    async def _set_enabled(self, on: bool) -> None:
        coordinator = self.coordinator
        try:
            body = _caps.build_snmp_body(
                coordinator.network_config_raw("snmp"),
                section=self._section,
                enabled=on,
            )
        except ValueError as exc:
            _LOGGER.warning(
                "Refusing to write SNMP section %s: %s", self._section, exc
            )
            return
        try:
            async with ISAPIClient(
                host=coordinator._host,
                port=coordinator._port,
                username=coordinator._username,
                password=coordinator._password,
                verify_ssl=coordinator._verify_ssl,
                use_https=coordinator._use_https,
                timeout=10,
            ) as client:
                await client.put_xml(ISAPI_SYSTEM_NETWORK_SNMP, body)
        except (ISAPIConnectionError, ISAPIError) as exc:
            _LOGGER.warning(
                "Failed to set SNMP %s enabled=%s: %s",
                self._section, on, exc,
            )
            return

        cfg = self._cfg
        if cfg is not None:
            cfg["enabled"] = on
        self.async_write_ha_state()
        refresh = getattr(coordinator, "async_refresh_network_config", None)
        if refresh is not None:
            await refresh("snmp")
        else:
            await coordinator.async_request_refresh()


# ── v0.9 batch 4: image bool switches ─────────────────────────────────


def _build_image_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[SwitchEntity]:
    """Build one switch per image field the device exposes as a *bool*.

    48 of the fleet's 296 writable image controls are bools: BLC/enabled,
    HLC/enabled, ImageFlip/enabled, EIS/enabled, PTZ/enabled, DSS/enabled,
    corridor/enabled and so on. Dispatch goes through
    ``image_entities.iter_image_controls`` so this platform, the number
    platform and the select platform all agree on which fields exist.

    A field whose kind is enum on a particular device is NOT built here —
    176.18 advertises ``BLC/enabled`` as ``ture|false`` rather than a bool,
    so on that device it becomes a select. Dispatching on the runtime kind is
    what makes that work without a per-model table.
    """
    entities: list[SwitchEntity] = []
    for channel_id in _ie.iter_probed_channels(coordinator):
        for cid, path, domain, core in _ie.iter_image_controls(
            coordinator, channel_id, _ie.KIND_SWITCH
        ):
            entities.append(
                HikvisionISAPIImageBoolSwitch(
                    coordinator, entry, cid, path, domain, core
                )
            )
    return entities


def _make_image_switch_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register image bool switches after the probe.

    Plain sync function (v0.7.3 dead-listener defect); latches only after
    registering something.
    """

    def _on_update() -> None:
        if getattr(
            coordinator, "_hikvision_isapi_performance_image_switch_added", False
        ):
            return
        new_entities = _build_image_entities(coordinator, entry)
        if not new_entities:
            return
        coordinator._hikvision_isapi_performance_image_switch_added = True  # type: ignore[attr-defined]
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPIImageBoolSwitch(HikvisionISAPIEntity, SwitchEntity):
    """One writable image field whose domain is a boolean.

    Writes through the whole-document PUT so the other 30+ image settings
    survive; a minimal hand-built body would reset white balance, exposure and
    noise reduction to factory defaults.

    Tri-state: ``is_on`` is None when the device has not reported the field,
    rather than False. Claiming "off" for a field the firmware never mentioned
    is the defect v0.8 removed from the online/recording sensors.

    No ``translation_key`` — up to 40 image controls per device would all
    render under one identical label.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:image-outline"

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        channel_id: str,
        path: str,
        domain: dict[str, Any],
        core: bool,
    ) -> None:
        super().__init__(coordinator, entry)
        self._channel_id = str(channel_id)
        self._path = path
        self._domain = domain
        self._attr_unique_id = _ie.control_unique_id(
            entry.entry_id, self._channel_id, path
        )
        self._attr_name = _ie.control_label(coordinator, self._channel_id, path)
        icon = _ie.control_icon(path)
        if icon:
            self._attr_icon = icon
        self._attr_entity_registry_enabled_default = core

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.image_field_value(self._channel_id, self._path)
        if value is None:
            return None
        return bool(value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_enabled(False)

    async def _set_enabled(self, on: bool) -> None:
        coordinator = self.coordinator
        try:
            body = _caps.build_image_channel_body(
                coordinator.image_config_raw(self._channel_id),
                self._path,
                on,
            )
        except ValueError as exc:
            _LOGGER.warning(
                "Refusing to write image field %s: %s", self._path, exc
            )
            return

        path = ISAPI_IMAGE_CHANNELS.format(id=self._channel_id)
        try:
            async with ISAPIClient(
                host=coordinator._host,
                port=coordinator._port,
                username=coordinator._username,
                password=coordinator._password,
                verify_ssl=coordinator._verify_ssl,
                use_https=coordinator._use_https,
                timeout=10,
            ) as client:
                await client.put_xml(path, body)
        except (ISAPIConnectionError, ISAPIError) as exc:
            _LOGGER.warning(
                "Failed to set image %s=%s on channel %s: %s",
                self._path, on, self._channel_id, exc,
            )
            return

        entry_cache = coordinator.image_channel_entry(self._channel_id)
        if entry_cache:
            entry_cache.setdefault("values", {})[self._path] = on
        self.async_write_ha_state()
        refresh = getattr(coordinator, "async_refresh_image_config", None)
        if refresh is not None:
            await refresh(self._channel_id)
        else:
            await coordinator.async_request_refresh()


# ── v0.9 batch 4: two-way audio enable switches ───────────────────────


def _build_audio_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[SwitchEntity]:
    """Build one enable switch per two-way audio channel.

    All 12 devices answer this endpoint, but the channel count differs: 1 on
    the 9 IPCs, 2 on 176.64/65, 3 on R17.17. ``enabled`` is present on every
    channel of every device, so unlike the volume sliders this needs no
    per-field gating.
    """
    channels = two_way_audio_channels(coordinator)
    if not channels:
        return []
    total = len(channels)
    entities: list[SwitchEntity] = []
    for index, ch in enumerate(channels, start=1):
        channel_id = str(ch.get("id") or index)
        if ch.get("enabled") is None:
            # Device reported the channel but not its state — a switch that
            # can never read would be worse than no switch.
            continue
        from .number import audio_channel_prefix

        prefix = audio_channel_prefix(
            coordinator, index, total, channel_id
        )
        entities.append(
            HikvisionISAPIAudioSwitch(
                coordinator, entry, channel_id, f"{prefix} 开关"
            )
        )
    return entities


def _make_audio_switch_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Incremental listener: register audio switches as channels are probed.

    Incremental by unique_id rather than a single latch, so a multi-channel
    recorder whose channels land across refreshes still gets every switch.
    """
    already: set[str] = set()

    def _on_update() -> None:
        candidates = _build_audio_entities(coordinator, entry)
        new_entities = [e for e in candidates if e.unique_id not in already]
        if not new_entities:
            return
        already.update(e.unique_id for e in new_entities)
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPIAudioSwitch(HikvisionISAPIEntity, SwitchEntity):
    """Enable two-way audio (talk-back) on one channel.

    Writes via ``build_two_way_audio_body`` targeted at the channel id, so on
    a 3-channel recorder only that channel changes and the volumes /
    compression type survive the round trip.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:bullhorn-variant"

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        channel_id: str,
        name: str,
    ) -> None:
        super().__init__(coordinator, entry)
        self._channel_id = str(channel_id)
        self._switch_key = f"audio:{channel_id}"
        self._attr_unique_id = f"{entry.entry_id}_audio_{channel_id}_enabled"
        self._attr_name = name

    @property
    def _channel(self) -> dict[str, Any] | None:
        for ch in two_way_audio_channels(self.coordinator):
            if str(ch.get("id")) == self._channel_id:
                return ch
        return None

    @property
    def is_on(self) -> bool | None:
        ch = self._channel
        if ch is None:
            return None
        enabled = ch.get("enabled")
        return None if enabled is None else bool(enabled)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_enabled(False)

    async def _set_enabled(self, on: bool) -> None:
        coordinator = self.coordinator
        try:
            body = _caps.build_two_way_audio_body(
                two_way_audio_raw(coordinator),
                channel_id=self._channel_id,
                enabled=on,
            )
        except ValueError as exc:
            _LOGGER.warning(
                "Refusing to write two-way audio channel %s: %s",
                self._channel_id, exc,
            )
            return
        try:
            async with ISAPIClient(
                host=coordinator._host,
                port=coordinator._port,
                username=coordinator._username,
                password=coordinator._password,
                verify_ssl=coordinator._verify_ssl,
                use_https=coordinator._use_https,
                timeout=10,
            ) as client:
                await client.put_xml(
                    ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS, body
                )
        except (ISAPIConnectionError, ISAPIError) as exc:
            _LOGGER.warning(
                "Failed to set two-way audio channel %s enabled=%s: %s",
                self._channel_id, on, exc,
            )
            return

        ch = self._channel
        if ch is not None:
            ch["enabled"] = on
        self.async_write_ha_state()
        refresh = getattr(coordinator, "async_refresh_two_way_audio", None)
        if refresh is not None:
            await refresh()
        else:
            await coordinator.async_request_refresh()
