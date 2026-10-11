"""Number platform for Hikvision ISAPI (v0.8).

One ``number`` entity per channel whose motion-detection configuration the
device actually exposes: the detection sensitivity (0–100).

Probed on the 12-device fleet, ``GET /ISAPI/System/Video/inputs/channels/
{id}/motionDetection`` returns ``<sensitivityLevel>60</sensitivityLevel>``
on 11 of 12 devices; 176.65 (DS-7708N-I4 V4.1.18) answers 403. The entity
is therefore created only for channels present in
``coordinator.motion_detection`` — a device that 403s gets nothing instead
of a permanently-"unknown" slider.

This entity WRITES to the device on change. It shares
``capabilities.build_motion_detection_body`` with the motion-detection
switch, which mutates only the targeted field so the user's detection
region (``gridMap``) and timings survive the round trip.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import capabilities as _caps
from . import image_entities as _ie
from .const import (
    DOMAIN,
    ISAPI_IMAGE_CHANNELS,
    ISAPI_SYSTEM_NETWORK_QOS,
    ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS,
    ISAPI_SYSTEM_VIDEO_INPUTS_CHANNELS_MOTION_DETECTION,
)
from .coordinator import HikvisionISAPICoordinator
from .entity import (
    HikvisionISAPIEntity,
    network_config_entries,
    two_way_audio_channels,
    two_way_audio_raw,
)
from .isapi_client import ISAPIConnectionError, ISAPIClient, ISAPIError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up motion-sensitivity numbers once the config has been probed.

    ``coordinator.motion_detection`` is filled by a one-shot background
    probe (not the 30 s poll), so it is normally empty at setup time and
    the listener below does the registering.
    """
    coordinator: HikvisionISAPICoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = _build_motion_sensitivity_entities(coordinator, entry)
    async_add_entities(entities)
    coordinator._hikvision_isapi_performance_number_added = bool(entities)  # type: ignore[attr-defined]

    if not entities:
        coordinator.async_add_listener(
            _make_number_listener(coordinator, entry, async_add_entities)
        )

    # v0.9 batch 3: QoS video DSCP priority slider. Registered
    # unconditionally with its OWN flag — it cannot share
    # ``_number_added`` above, because that one is latched by the motion
    # entities, which typically exist at setup time on the 11 devices that
    # support motionDetection. Sharing the flag (or nesting this inside
    # ``if not entities``) would mean the QoS listener never gets
    # registered at all, and the slider would never appear even though the
    # probe succeeded later.
    #
    # ``network_config`` is filled by a deferred background probe, so it is
    # empty here and the listener does the registering.
    if not getattr(
        coordinator, "_hikvision_isapi_performance_qos_number_added", False
    ):
        coordinator.async_add_listener(
            _make_qos_listener(coordinator, entry, async_add_entities)
        )

    # v0.9 batch 4: image range sliders (up to 40 per device) and two-way
    # audio volume sliders. Both read probe-once caches filled by deferred
    # background tasks, so each needs its own listener — neither can share
    # ``_number_added`` (latched by the motion entities) or the QoS flag.
    if not getattr(
        coordinator, "_hikvision_isapi_performance_image_number_added", False
    ):
        coordinator.async_add_listener(
            _make_image_number_listener(coordinator, entry, async_add_entities)
        )

    # Audio volumes are incremental rather than one-shot: speaker and
    # microphone volumes are gated per field, and a partial probe result
    # should not permanently lock out the second one.
    coordinator.async_add_listener(
        _make_audio_number_listener(coordinator, entry, async_add_entities)
    )


def _make_number_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register sensitivity numbers after the probe.

    Must stay a plain sync function: HA's ``async_add_listener`` expects
    ``Callable[[], None]`` and calls callbacks synchronously, discarding
    the return value — an ``async def`` here would never run its body
    (the v0.7.3 dead-listener defect).
    """

    def _on_update() -> None:
        if getattr(coordinator, "_hikvision_isapi_performance_number_added", False):
            return
        new_entities = _build_motion_sensitivity_entities(coordinator, entry)
        if not new_entities:
            return
        coordinator._hikvision_isapi_performance_number_added = True  # type: ignore[attr-defined]
        async_add_entities(new_entities)

    return _on_update


def _build_motion_sensitivity_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[NumberEntity]:
    """Build one sensitivity number per probed channel.

    Gated on the probe result, not on ``coordinator.channels``: a channel
    the device refused (403) has no sensitivity to show.
    """
    motion = getattr(coordinator, "motion_detection", None) or {}
    entities: list[NumberEntity] = []
    for channel_id, cfg in motion.items():
        if cfg.get("sensitivity_level") is None:
            # Device exposed motionDetection but not the sensitivity
            # field — don't create a slider that can never read a value.
            continue
        entities.append(
            HikvisionISAPIMotionSensitivityNumber(
                coordinator, entry, str(channel_id),
                _channel_display_name(coordinator, channel_id),
            )
        )
    return entities


def _channel_display_name(
    coordinator: HikvisionISAPICoordinator, channel_id: str
) -> str:
    for ch in getattr(coordinator, "channels", None) or []:
        if str(ch.get("id", "")) == str(channel_id) and ch.get("name"):
            return str(ch["name"])
    data = getattr(coordinator, "data", None)
    for ch in (getattr(data, "channels", None) or []):
        if str(ch.get("id", "")) == str(channel_id) and ch.get("name"):
            return str(ch["name"])
    return f"通道 {channel_id}"


class HikvisionISAPIMotionSensitivityNumber(HikvisionISAPIEntity, NumberEntity):
    """Motion-detection sensitivity slider (0–100) for one channel.

    Writes on change and reads back from the coordinator cache, which the
    PUT updates optimistically and the device refresh confirms.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = _caps.MOTION_SENSITIVITY_MIN
    _attr_native_max_value = _caps.MOTION_SENSITIVITY_MAX
    _attr_native_step = 1
    _attr_icon = "mdi:tune-variant"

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
            f"{entry.entry_id}_channel_{channel_id}_motion_sensitivity"
        )
        self._attr_name = f"{channel_name} 移动侦测灵敏度"

    @property
    def _cfg(self) -> dict[str, Any]:
        return (getattr(self.coordinator, "motion_detection", None) or {}).get(
            self._channel_id, {}
        )

    @property
    def native_value(self) -> int | None:
        value = self._cfg.get("sensitivity_level")
        return None if value is None else int(value)

    async def async_set_native_value(self, value: float) -> None:
        """PUT the new sensitivity, preserving all other config.

        On failure the cache is left untouched so the slider snaps back to
        what the device actually holds, rather than showing a value that
        was rejected (a 403 on 176.65-class firmware).
        """
        target = int(value)
        coordinator = self.coordinator
        cfg = self._cfg
        raw = cfg.get("_raw_xml", "")
        try:
            body = _caps.build_motion_detection_body(
                raw, sensitivity_level=target
            )
        except ValueError as exc:
            _LOGGER.warning(
                "Refusing to write motion sensitivity %s for channel %s: %s",
                target, self._channel_id, exc,
            )
            return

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
                "Failed to set motion sensitivity=%s for channel %s: %s",
                target, self._channel_id, exc,
            )
            return

        # Optimistic cache update, then read back to confirm the device
        # accepted it (matches the recording switch's semantics).
        if cfg:
            cfg["sensitivity_level"] = target
        self.async_write_ha_state()
        refresh = getattr(
            coordinator, "async_refresh_motion_detection", None
        )
        if refresh is not None:
            await refresh(self._channel_id)
        else:
            await coordinator.async_request_refresh()


# ── v0.9 batch 3: QoS DSCP priority ───────────────────────────────────
#
# ``/System/network/QoS`` reports a LIST of three traffic classes
# (devicemanagement / commandcontrol / video), each with its own
# ``enabled`` flag and ``priorityValue``. Exposing all three as
# enabled+priority pairs would be 6 writable entities per device (54
# across the 9 fleet devices that answer), so per the user's decision only
# the **video** class gets a slider — it is the one that actually matters
# for stream quality. The other two remain readable through the raw probe
# if ever needed.
#
# The DSCP domain itself is 0..63 by definition (RFC 2474, a 6-bit field)
# and does not vary per device, unlike the image value domains in batch 2
# which had to be read at runtime. The *current value* does vary:
# 176.10/13/18/51 sit at 0 while 176.12/16/17 use 48/34/46.

_QOS_VIDEO_TRAFFIC_TYPE = "video"


def _build_qos_priority_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[NumberEntity]:
    """Build the video-class DSCP slider, only where the device reports it.

    Gated three ways, because each corresponds to a real fleet condition:
      * no ``qos`` key      → endpoint did not answer (3 of 12 devices)
      * no ``video`` class  → firmware advertises other classes only;
        inventing a block it never reported would invite a 400 on PUT
      * priority_value None → class present but value unreported

    A reported **0 is a real value** (176.10/13/18/51 all sit at 0) and
    must produce an entity — gating on truthiness instead would silently
    drop those four devices.
    """
    classes = network_config_entries(coordinator, "qos")
    if not classes:
        return []
    for cls in classes:
        if cls.get("traffic_type") != _QOS_VIDEO_TRAFFIC_TYPE:
            continue
        if cls.get("priority_value") is None:
            return []
        return [
            HikvisionISAPIQosPriorityNumber(
                coordinator, entry, _QOS_VIDEO_TRAFFIC_TYPE
            )
        ]
    return []


def _make_qos_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register the QoS slider after the probe.

    ``network_config`` is filled by a deferred background task, so it is
    empty when platforms are forwarded. Must stay a plain sync function
    (v0.7.3 dead-listener defect), and latches only after registering
    something so devices without QoS keep being re-evaluated.
    """

    def _on_update() -> None:
        if getattr(
            coordinator, "_hikvision_isapi_performance_qos_number_added", False
        ):
            return
        new_entities = _build_qos_priority_entities(coordinator, entry)
        if not new_entities:
            return
        coordinator._hikvision_isapi_performance_qos_number_added = True  # type: ignore[attr-defined]
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPIQosPriorityNumber(HikvisionISAPIEntity, NumberEntity):
    """DSCP priority (0–63) for one QoS traffic class.

    This entity WRITES device configuration. The builder uses
    ``capabilities.build_qos_body``, which mutates only the targeted
    ``<DSCP>`` block on the captured document so the other two traffic
    classes keep their real values — a hand-built minimal body would reset
    them.

    Single instance per device, but still no ``translation_key``: the label
    names the traffic class, and a future second class would share the key
    and shadow both names (the v0.8 per-channel defect).

    On PUT failure the cache is left untouched, so the slider snaps back to
    what the device actually holds rather than displaying a rejected value.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = _caps.QOS_DSCP_MIN
    _attr_native_max_value = _caps.QOS_DSCP_MAX
    _attr_native_step = 1
    _attr_icon = "mdi:speedometer"

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        traffic_type: str,
    ) -> None:
        super().__init__(coordinator, entry)
        self._traffic_type = traffic_type
        self._attr_unique_id = f"{entry.entry_id}_qos_{traffic_type}_priority"
        self._attr_name = "视频流 DSCP 优先级"

    @property
    def _class_entry(self) -> dict[str, Any] | None:
        classes = network_config_entries(self.coordinator, "qos") or []
        for cls in classes:
            if cls.get("traffic_type") == self._traffic_type:
                return cls
        return None

    @property
    def native_value(self) -> int | None:
        cls = self._class_entry
        if cls is None:
            return None
        value = cls.get("priority_value")
        return None if value is None else int(value)

    async def async_set_native_value(self, value: float) -> None:
        """PUT the new DSCP value for this traffic class only."""
        target = int(value)
        if not (_caps.QOS_DSCP_MIN <= target <= _caps.QOS_DSCP_MAX):
            # HA normally clamps to native_min/max, but a service call or a
            # restored state can bypass the UI. Refuse rather than PUT a
            # value the device will reject or truncate.
            _LOGGER.warning(
                "Refusing to write QoS DSCP %s: outside %s..%s",
                target, _caps.QOS_DSCP_MIN, _caps.QOS_DSCP_MAX,
            )
            return

        coordinator = self.coordinator
        raw = coordinator.network_config_raw("qos")
        try:
            body = _caps.build_qos_body(
                raw, traffic_type=self._traffic_type, priority_value=target
            )
        except ValueError as exc:
            _LOGGER.warning(
                "Refusing to write QoS DSCP for %s: %s",
                self._traffic_type, exc,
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
                await client.put_xml(ISAPI_SYSTEM_NETWORK_QOS, body)
        except (ISAPIConnectionError, ISAPIError) as exc:
            _LOGGER.warning(
                "Failed to set QoS DSCP=%s for %s: %s",
                target, self._traffic_type, exc,
            )
            return

        # Optimistic cache update, then read back to confirm the device
        # accepted it (matches the motion-sensitivity number's semantics).
        cls = self._class_entry
        if cls is not None:
            cls["priority_value"] = target
        self.async_write_ha_state()
        refresh = getattr(coordinator, "async_refresh_network_config", None)
        if refresh is not None:
            await refresh("qos")
        else:
            await coordinator.async_request_refresh()


# ── v0.9 batch 4: image range controls + two-way audio volumes ────────


def _build_image_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[NumberEntity]:
    """Build one slider per image field the device exposes as a *range*.

    132 of the fleet's 296 writable image controls are ranges (brightness,
    sharpness, white-balance gains, WDR level...). Dispatch goes through
    ``image_entities.iter_image_controls`` so all three platforms agree on
    which fields exist and which tier each belongs to.

    Returns ``[]`` while the probe has not completed, which is the normal
    state at setup time.
    """
    entities: list[NumberEntity] = []
    for channel_id in _ie.iter_probed_channels(coordinator):
        for cid, path, domain, core in _ie.iter_image_controls(
            coordinator, channel_id, _ie.KIND_NUMBER
        ):
            entities.append(
                HikvisionISAPIImageRangeNumber(
                    coordinator, entry, cid, path, domain, core
                )
            )
    return entities


def _make_image_number_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register image sliders after the probe lands.

    Must stay a plain sync function (the v0.7.3 dead-listener defect), and
    latches only after registering something so a device with no range
    fields keeps being re-evaluated.
    """

    def _on_update() -> None:
        if getattr(
            coordinator, "_hikvision_isapi_performance_image_number_added", False
        ):
            return
        new_entities = _build_image_entities(coordinator, entry)
        if not new_entities:
            return
        coordinator._hikvision_isapi_performance_image_number_added = True  # type: ignore[attr-defined]
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPIImageRangeNumber(HikvisionISAPIEntity, NumberEntity):
    """One writable image field whose domain is a numeric range.

    This entity WRITES device configuration, through the whole-document PUT:
    ``build_image_channel_body`` mutates only the targeted leaf so the user's
    other 30+ image settings survive. A minimal hand-built body would reset
    white balance, exposure, noise reduction and supplemental light to
    factory defaults — invisible in HA and effectively irreversible.

    ``native_min_value`` / ``native_max_value`` are recomputed on every read
    from the device's own capabilities document rather than fixed at
    construction. Two reasons:

      * the domain is device-specific — WhiteBalanceRed is 0..255 on an IPC
        and 0..100 on NVR R17.17, so nothing may be hard-coded (batch 2);
      * 176.18 contradicts itself, declaring ``min=0 max=15`` for GainLevel
        while its config holds 60. ``effective_range`` widens the bounds to
        include the current value; recomputing keeps that true even after a
        refresh brings a new out-of-range reading, where stale bounds would
        hand HA a ``native_value`` outside its own min/max.

    No ``translation_key``: up to 40 of these exist per device, and in real HA
    a shared key outranks ``_attr_name`` so every slider would render under one
    identical label (the v0.8 per-channel shadowing defect).
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_step = 1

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
        # Long-tail fields (supported by <6 devices) are registered but stay
        # off the device page until the user enables them.
        self._attr_entity_registry_enabled_default = core

    @property
    def _bounds(self) -> tuple[int, int]:
        rng = _caps.effective_range(self._domain, current=self.native_value)
        if rng is None:
            rng = _caps.effective_range(self._domain)
        return rng if rng is not None else (0, 100)

    @property
    def native_min_value(self) -> float:
        return self._bounds[0]

    @property
    def native_max_value(self) -> float:
        return self._bounds[1]

    @property
    def native_value(self) -> int | None:
        value = self.coordinator.image_field_value(self._channel_id, self._path)
        return None if value is None else int(value)

    async def async_set_native_value(self, value: float) -> None:
        """PUT the new value for this one field."""
        target = int(value)
        lo, hi = self._bounds
        if not (lo <= target <= hi):
            # HA normally clamps to the slider bounds, but a service call or a
            # restored state can bypass the UI. Refuse rather than write
            # something the device will reject or silently truncate.
            _LOGGER.warning(
                "Refusing to write image %s=%s: outside %s..%s",
                self._path, target, lo, hi,
            )
            return

        coordinator = self.coordinator
        try:
            body = _caps.build_image_channel_body(
                coordinator.image_config_raw(self._channel_id),
                self._path,
                target,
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
                self._path, target, self._channel_id, exc,
            )
            return

        entry_cache = coordinator.image_channel_entry(self._channel_id)
        if entry_cache:
            entry_cache.setdefault("values", {})[self._path] = target
        self.async_write_ha_state()
        refresh = getattr(coordinator, "async_refresh_image_config", None)
        if refresh is not None:
            await refresh(self._channel_id)
        else:
            await coordinator.async_request_refresh()


# ── two-way audio volumes ─────────────────────────────────────────────

# field -> (wire tag, Chinese label, builder kwarg)
_AUDIO_VOLUME_FIELDS = (
    ("speaker_volume", "speakerVolume", "喇叭音量", "speaker_volume"),
    ("microphone_volume", "microphoneVolume", "麦克风音量", "microphone_volume"),
)


def audio_channel_prefix(coordinator: HikvisionISAPICoordinator, index: int,
                         total: int, channel_id: str) -> str:
    """Label prefix for one two-way audio channel.

    Channel count varies by device (1 on the 9 IPCs, 2 on 176.64/65, 3 on
    R17.17), so the id is included only when there is more than one — a
    single-channel camera gets "对讲" while a three-channel recorder gets
    "对讲通道 1/2/3". Without that, a multi-channel device would show three
    identically-named switches.
    """
    return "对讲" if total <= 1 else f"对讲通道 {channel_id or index}"


def _build_audio_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[NumberEntity]:
    """Build speaker / microphone volume sliders where the device reports them.

    Gated per field, not per device. Measured across the fleet:

      * 9 IPCs report ``speakerVolume``; only 4 of those (176.10/12/16/17)
        also report ``microphoneVolume``
      * the 3 recorders (176.64/65, R17.17) report neither

    So gating on "this device has audio" would give the recorders sliders that
    can never read a value, and gating on speakerVolume alone would give 5 IPCs
    an unreadable microphone slider. Each field is checked on each channel.
    """
    channels = two_way_audio_channels(coordinator)
    if not channels:
        return []
    total = len(channels)
    entities: list[NumberEntity] = []
    for index, ch in enumerate(channels, start=1):
        channel_id = str(ch.get("id") or index)
        prefix = audio_channel_prefix(coordinator, index, total, channel_id)
        for field, _tag, label, kwarg in _AUDIO_VOLUME_FIELDS:
            if ch.get(field) is None:
                continue
            entities.append(
                HikvisionISAPIAudioVolumeNumber(
                    coordinator, entry, channel_id, field, label, kwarg,
                    f"{prefix} {label}",
                )
            )
    return entities


def _make_audio_number_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register audio volume sliders after the probe.

    Incremental by field key rather than a single latch, because speaker and
    microphone volumes can land on different refreshes if the device answers
    partially — a global latch set by the first would lock out the second.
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


class HikvisionISAPIAudioVolumeNumber(HikvisionISAPIEntity, NumberEntity):
    """Speaker or microphone volume for one two-way audio channel.

    Volume is 0..100 on every fleet device — a constant, unlike the image
    ranges which are device-specific and read from capabilities.

    Writes go through ``build_two_way_audio_body`` with the channel id, so on
    a multi-channel recorder only the targeted channel changes, and setting the
    speaker volume cannot reset the microphone volume or the compression type.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = _caps.TWO_WAY_AUDIO_VOLUME_MIN
    _attr_native_max_value = _caps.TWO_WAY_AUDIO_VOLUME_MAX
    _attr_native_step = 1
    _attr_icon = "mdi:volume-high"

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        channel_id: str,
        field: str,
        label: str,
        kwarg: str,
        name: str,
    ) -> None:
        super().__init__(coordinator, entry)
        self._channel_id = str(channel_id)
        self._field = field
        self._kwarg = kwarg
        self._attr_unique_id = f"{entry.entry_id}_audio_{channel_id}_{field}"
        self._attr_name = name

    @property
    def _channel(self) -> dict[str, Any] | None:
        for ch in two_way_audio_channels(self.coordinator):
            if str(ch.get("id")) == self._channel_id:
                return ch
        return None

    @property
    def native_value(self) -> int | None:
        ch = self._channel
        if ch is None:
            return None
        value = ch.get(self._field)
        return None if value is None else int(value)

    async def async_set_native_value(self, value: float) -> None:
        target = int(value)
        if not (
            _caps.TWO_WAY_AUDIO_VOLUME_MIN
            <= target
            <= _caps.TWO_WAY_AUDIO_VOLUME_MAX
        ):
            _LOGGER.warning(
                "Refusing to write audio %s=%s: outside %s..%s",
                self._field, target,
                _caps.TWO_WAY_AUDIO_VOLUME_MIN,
                _caps.TWO_WAY_AUDIO_VOLUME_MAX,
            )
            return

        coordinator = self.coordinator
        try:
            body = _caps.build_two_way_audio_body(
                two_way_audio_raw(coordinator),
                channel_id=self._channel_id,
                **{self._kwarg: target},
            )
        except ValueError as exc:
            _LOGGER.warning(
                "Refusing to write audio %s: %s", self._field, exc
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
                "Failed to set audio %s=%s on channel %s: %s",
                self._field, target, self._channel_id, exc,
            )
            return

        ch = self._channel
        if ch is not None:
            ch[self._field] = target
        self.async_write_ha_state()
        refresh = getattr(coordinator, "async_refresh_two_way_audio", None)
        if refresh is not None:
            await refresh()
        else:
            await coordinator.async_request_refresh()
