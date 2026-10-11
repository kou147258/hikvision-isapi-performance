"""Sensor platform for Hikvision ISAPI.

Exposes device_info and system_status as sensors. The mapping is
fixed in ``SENSORS`` — the user can rename / re-unit / hide any of
them in the HA UI.

v0.6.19 cleanup (per user feedback after v0.6.18):

- ``_or_none`` helper normalises empty strings (``""``) to ``None`` so
  the entity shows "unknown" instead of a blank cell. V5 IPC firmware
  returns ``<encoderVersion></encoderVersion>`` for fields it
  doesn't support — pre-v0.6.19 these came through as empty strings.
- ``device_status`` no longer reads ``systemStatus.deviceStatus``
  (which is "Unknown" on V4 NVR because that XML field doesn't
  exist there). It now derives from coordinator data: "在线" when
  the coordinator has parsed device_info, "离线" when it doesn't.
  Coordinator failure already takes the entity unavailable in HA.
- ``mtu`` sensor exposes the interface MTU (parsed for V4 direct
  schema and V5 ``<Link>``-nested schema).
- ``time_mode`` sensor exposes NTP vs manual from ``/ISAPI/System/time``.
- ``encoder_release_date`` removed — V4-specific, only populated on
  some firmwares, of low operational value vs ``encoder_version``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfInformation, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import HikvisionISAPIData, HikvisionISAPICoordinator
from .entity import (
    HikvisionISAPIEntity,
    channel_entities_disabled_by_default,
    network_config_entries,
    network_config_scalar,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class HikvisionISAPISensorDescription(SensorEntityDescription):
    """A sensor description for ISAPI-derived values."""

    value_fn: Any  # Callable[[HikvisionISAPIData], Any]


SENSORS: tuple[HikvisionISAPISensorDescription, ...] = (
    # ---- device identity (from /ISAPI/System/deviceInfo) ----
    # v0.8 step 12: these are read-only identity/diagnostic telemetry, so
    # they carry entity_category=DIAGNOSTIC and stay out of the
    # auto-generated dashboard (which should show state, not part numbers).
    HikvisionISAPISensorDescription(
        key="model",
        translation_key="model",
        name="型号",
        icon="mdi:information-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _or_none(d.device_info.get("model")),
    ),
    HikvisionISAPISensorDescription(
        key="serial_number",
        translation_key="serial_number",
        name="序列号",
        icon="mdi:barcode",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _or_none(d.device_info.get("serialNumber")),
    ),
    HikvisionISAPISensorDescription(
        key="firmware_version",
        translation_key="firmware_version",
        name="固件版本",
        icon="mdi:chip",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _or_none(d.device_info.get("firmwareVersion")),
    ),
    HikvisionISAPISensorDescription(
        key="firmware_release_date",
        translation_key="firmware_release_date",
        name="固件发布日期",
        icon="mdi:calendar",
        entity_category=EntityCategory.DIAGNOSTIC,
        # V5 firmware: "build 240522"; V4: same format.
        value_fn=lambda d: _or_none(d.device_info.get("firmwareReleasedDate")),
    ),
    HikvisionISAPISensorDescription(
        key="device_type",
        translation_key="device_type",
        name="设备类型",
        icon="mdi:devices",
        entity_category=EntityCategory.DIAGNOSTIC,
        # Direct from deviceInfo; values like "IPCamera",
        # "NetworkVideoRecorder", "DVR". (V5.x IPC may return
        # "IPZoom" or other product-line-specific strings.)
        value_fn=lambda d: _or_none(d.device_info.get("deviceType")),
    ),
    HikvisionISAPISensorDescription(
        key="device_id",
        translation_key="device_id",
        name="设备 ID",
        icon="mdi:identifier",
        entity_category=EntityCategory.DIAGNOSTIC,
        # UUID-style device ID from <deviceID>. Useful for
        # distinguishing physically-identical units in dashboards.
        value_fn=lambda d: _or_none(d.device_info.get("deviceID")),
    ),
    HikvisionISAPISensorDescription(
        key="device_mac",
        translation_key="device_mac",
        name="设备 MAC",
        icon="mdi:network",
        entity_category=EntityCategory.DIAGNOSTIC,
        # Direct from deviceInfo, distinct from the per-NIC MAC
        # reported by /System/Network/interfaces. On the user's
        # dual-NIC NVR these may differ; the deviceInfo MAC is
        # the canonical hardware address.
        value_fn=lambda d: _or_none(d.device_info.get("macAddress")),
    ),
    HikvisionISAPISensorDescription(
        key="encoder_version",
        translation_key="encoder_version",
        name="编码器版本",
        icon="mdi:codec",
        entity_category=EntityCategory.DIAGNOSTIC,
        # V4 firmware has this; V5 may omit (returns "").
        value_fn=lambda d: _or_none(d.device_info.get("encoderVersion")),
    ),
    # ---- system status (from /ISAPI/System/status) ----
    HikvisionISAPISensorDescription(
        key="device_status",
        translation_key="device_status",
        name="设备状态",
        icon="mdi:check-circle",
        # v0.6.19: derived from coordinator data, not from
        # ``<deviceStatus>``. V4 NVR firmware doesn't emit
        # ``<deviceStatus>`` in its ``/System/status`` XML, so the
        # pre-v0.6.19 read always returned "Unknown" on V4 NVRs.
        # Coordinator success means the device responded; coordinator
        # failure already takes the entity unavailable in HA.
        value_fn=lambda d: _device_status_text(d),
    ),
    HikvisionISAPISensorDescription(
        key="cpu_usage",
        translation_key="cpu_usage",
        name="CPU 使用率",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:chip",
        # v0.6.17 fix: reads ``cpuUtilization`` (matching the key
        # the coordinator stores). Pre-v0.6.17 this was the wrong
        # key ``cpuUsage`` and the sensor always showed "unknown".
        value_fn=lambda d: _safe_int(d.system_status.get("cpuUtilization")),
    ),
    HikvisionISAPISensorDescription(
        key="memory_usage_percent",
        translation_key="memory_usage",
        name="内存使用率",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:memory",
        # v0.6.17 fix: was reading raw MB (728.234375 on V4 NVR)
        # and HA rendered it as PERCENTAGE → "728%". Now compute
        # percentage from ``memoryUsage / (memoryUsage +
        # memoryAvailable)``. Pre-v0.6.17 this was the
        # misnamed-and-miscomputed ``memory_usage`` sensor.
        value_fn=lambda d: _memory_usage_percent(d),
    ),
    HikvisionISAPISensorDescription(
        key="memory_available_mb",
        translation_key="memory_available",
        name="内存剩余 (MB)",
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:memory",
        # Raw available memory in MB, useful for monitoring
        # trend (capacity-constrained IPCs). v0.6.22: dropped the
        # ``DATA_SIZE`` device class and the
        # ``UnitOfTime.SECONDS`` unit — both were a v0.6.17-era
        # copy-paste bug. The value is in MB, not bytes; using
        # DATA_SIZE made HA treat the raw integer as bytes (and
        # render it as "402 s" because the native_unit was
        # ``UnitOfTime.SECONDS``). Plain MEGABYTES native_unit
        # with no device_class gives "402 MB" cleanly.
        value_fn=lambda d: _safe_int(d.system_status.get("memoryAvailable")),
    ),
    HikvisionISAPISensorDescription(
        key="uptime_hours",
        translation_key="uptime",
        name="运行时长",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfTime.HOURS,
        icon="mdi:clock-outline",
        # v0.6.17: only sensor exposing runtime. Hours, rounded
        # to 1 decimal. Pre-v0.6.17 there were two seconds-based
        # sensors (``uptime`` / ``device_uptime``) which were
        # deleted because human-readable values are more useful
        # for runtime tracking.
        value_fn=lambda d: _uptime_hours(d.system_status.get("uptime")),
    ),
    # v0.8: last boot time = host_clock - deviceUpTime.
    #
    # ``totalRebootCount`` is only returned by 6/12 fleet devices (all
    # three NVRs and three IPCs lack the field entirely), so the reboot
    # count sensor is permanently "unknown" on half the fleet. Every
    # device does report ``deviceUpTime``, so deriving *when* the device
    # last booted is both broader-coverage and more directly useful —
    # it answers "did the NVR reboot overnight?" without needing a
    # counter. Anchored on the HA host clock, NOT the device clock:
    # 10.18.176.65 reports 2004-05-05 (dead CMOS battery), which would
    # otherwise poison the result. See ``_last_boot_time``.
    HikvisionISAPISensorDescription(
        key="last_boot_time",
        translation_key="last_boot_time",
        name="上次启动时间",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:clock-start",
        value_fn=lambda d: _last_boot_time(d),
    ),
    # ---- channels (only populates if device exposes channel list) ----
    HikvisionISAPISensorDescription(
        key="channel_count",
        translation_key="channel_count",
        name="通道数",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:counter",
        value_fn=lambda d: len(d.channels),
    ),
    # v0.6.28: cross-check channel count from the device's own
    # capability probe (``/ISAPI/System/capabilities``,
    # ``<VideoInputChannelNums>``). IPCs report 1; NVRs report the
    # number of camera channels they support. Useful for spotting
    # new / obscure device types whose ``deviceType`` string the
    # integration doesn't recognise — if the live channel count
    # doesn't match the device's own claim, the dashboard surfaces
    # the discrepancy. ``None`` when the endpoint isn't reachable.
    HikvisionISAPISensorDescription(
        key="capability_video_input_channels",
        translation_key="capability_video_input_channels",
        name="能力 — 视频输入通道数",
        icon="mdi:counter",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.system_capabilities.get("video_input_channels"),
    ),
    # ---- network (first interface) ----
    HikvisionISAPISensorDescription(
        key="network_ip",
        translation_key="network_ip",
        name="IP 地址",
        icon="mdi:ip",
        value_fn=lambda d: _first_iface(d, "ip_address"),
    ),
    HikvisionISAPISensorDescription(
        key="network_subnet",
        translation_key="network_subnet",
        name="子网掩码",
        icon="mdi:subnet",
        value_fn=lambda d: _first_iface(d, "subnet_mask"),
    ),
    HikvisionISAPISensorDescription(
        key="network_gateway",
        translation_key="network_gateway",
        name="默认网关",
        icon="mdi:router-network",
        value_fn=lambda d: _first_iface(d, "default_gateway"),
    ),
    HikvisionISAPISensorDescription(
        key="network_mac",
        translation_key="network_mac",
        name="网卡 MAC",
        icon="mdi:network",
        # v0.6.17 fix: V4 NVR nests MAC inside <Link>, V5 puts
        # it directly. coord's _parse_network_interfaces now
        # tries both paths so this sensor populates on both
        # firmware generations.
        value_fn=lambda d: _first_iface(d, "mac_address"),
    ),
    HikvisionISAPISensorDescription(
        key="network_mtu",
        translation_key="network_mtu",
        name="网卡 MTU",
        icon="mdi:network",
        state_class=SensorStateClass.MEASUREMENT,
        # v0.6.27: drop the trailing "B" suffix. MTU is a unitless
        # byte count — HA displays raw integers without unit if
        # ``native_unit_of_measurement`` isn't set, which is what
        # the user asked for ("just a number, no B").
        # v0.6.19: read first interface MTU. V5 wraps MTU inside
        # ``<Link>`` (alongside MAC), V4 puts it directly on the
        # interface. _parse_network_interfaces handles both.
        value_fn=lambda d: _first_iface(d, "mtu"),
    ),
    # ---- NIC 2 (v0.6.23) — only registered when device has >= 2
    # network interfaces. Hikvision V4 NVRs (DS-7708N-I4 / DS-8632-I8)
    # ship with 2 NICs by default; users on these devices previously
    # saw only the first NIC's data. See async_setup_entry for the
    # conditional registration logic.
    #
    # ``translation_key`` is distinct from NIC 1's because the
    # entity's i18n string ("Network 2 IP Address") differs from
    # NIC 1's ("Network IP Address"). Reusing NIC 1's key would
    # trip HA's i18n uniqueness check and surface both NICs as
    # "Network IP Address" in the user's language.
    # ----
    HikvisionISAPISensorDescription(
        key="network_2_ip",
        translation_key="network_2_ip",
        name="网卡 2 IP 地址",
        icon="mdi:ip",
        value_fn=lambda d: _second_iface(d, "ip_address"),
    ),
    HikvisionISAPISensorDescription(
        key="network_2_subnet",
        translation_key="network_2_subnet",
        name="网卡 2 子网掩码",
        icon="mdi:subnet",
        value_fn=lambda d: _second_iface(d, "subnet_mask"),
    ),
    HikvisionISAPISensorDescription(
        key="network_2_gateway",
        translation_key="network_2_gateway",
        name="网卡 2 默认网关",
        icon="mdi:router-network",
        value_fn=lambda d: _second_iface(d, "default_gateway"),
    ),
    HikvisionISAPISensorDescription(
        key="network_2_mac",
        translation_key="network_2_mac",
        name="网卡 2 MAC",
        icon="mdi:network",
        value_fn=lambda d: _second_iface(d, "mac_address"),
    ),
    HikvisionISAPISensorDescription(
        key="network_2_mtu",
        translation_key="network_2_mtu",
        name="网卡 2 MTU",
        icon="mdi:network",
        state_class=SensorStateClass.MEASUREMENT,
        # v0.6.27: same as network_mtu — drop the trailing "B"
        # suffix so HA displays the raw integer.
        value_fn=lambda d: _second_iface(d, "mtu"),
    ),
    # ---- device clock (from /ISAPI/System/time, v0.6.19) ----
    HikvisionISAPISensorDescription(
        key="time_mode",
        translation_key="time_mode",
        name="时间同步模式",
        icon="mdi:clock-check",
        # Returns ``"NTP"`` / ``"manual"`` from
        # ``/ISAPI/System/time``. Useful to detect devices whose
        # time drifted because NTP is misconfigured. The
        # coordinator's _fetch_time is best-effort: on V4 firmware
        # that doesn't expose the endpoint this stays "unknown".
        value_fn=lambda d: _or_none(d.time_info.get("time_mode")),
    ),
    # ---- storage (re-added in v0.6.18) ----
    # Storage endpoints are 4xx on the user's V4 NVR
    # (DS-7708N-I4 V4.1.18) but work on V5 NVRs and modern
    # Hikvision DVRs. Keep these sensors so users with working
    # firmware see real values; V4 users continue to see
    # "unknown" gracefully.
    HikvisionISAPISensorDescription(
        key="storage_total_gb",
        translation_key="storage_total",
        name="存储总量 (GB)",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        icon="mdi:harddisk",
        # Display in GB (HA's preferred unit for HDD sizes);
        # MB internally for cross-firmware compatibility.
        value_fn=lambda d: _mb_to_gb(d.storage.get("total_mb")),
    ),
    HikvisionISAPISensorDescription(
        key="storage_used_gb",
        translation_key="storage_used",
        name="存储已用 (GB)",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        icon="mdi:harddisk",
        value_fn=lambda d: _mb_to_gb(d.storage.get("used_mb")),
    ),
    HikvisionISAPISensorDescription(
        key="storage_free_gb",
        translation_key="storage_free",
        name="存储剩余 (GB)",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        icon="mdi:harddisk",
        entity_category=EntityCategory.DIAGNOSTIC,
        # v0.8 decision 3: every device with disks on the fleet reports
        # ``freeSpace=0`` (workMode=quota, circular-overwrite), so this
        # sensor would sit at "0 GB" forever — a misleading value. Keep it
        # (the user chose "retain but disabled") but register it disabled
        # by default; enable from the entity registry on firmware that
        # does report real free space.
        entity_registry_enabled_default=False,
        value_fn=lambda d: _mb_to_gb(d.storage.get("free_mb")),
    ),
    HikvisionISAPISensorDescription(
        key="storage_usage_percent",
        translation_key="storage_usage",
        name="存储使用率",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        icon="mdi:harddisk",
        entity_category=EntityCategory.DIAGNOSTIC,
        # v0.8 decision 3: derived from free_mb/total_mb, so it reads a
        # constant 100% whenever freeSpace=0 (the whole fleet). Disabled
        # by default for the same reason as storage_free_gb.
        entity_registry_enabled_default=False,
        value_fn=lambda d: _storage_usage_pct(d.storage),
    ),
    # ---- per-channel streaming detail (v0.6.18 / v0.6.27) ----
    # Per-channel codec, resolution, frame rate, bitrate, audio codec,
    # AND channel name. Populated from
    # ``/ISAPI/Streaming/channels`` (V5 IPCs and V5+ NVRs). V4 NVR
    # firmware usually returns 4 on this endpoint so these sensors
    # stay "unknown" on V4 NVRs — that's fine, V4 NVRs expose the
    # info via different endpoints we don't poll yet.
    #
    # v0.6.27: previously only ``channel_1_*`` sensors were emitted
    # (5 entities for the first channel only). Users with NVRs that
    # have 8/16/32 channels only saw channel 1's codec/resolution.
    # Now all detected channels get the same 6 sensors. The dynamic
    # generation happens in ``async_setup_entry`` below — the static
    # ``channel_1_*`` entries are gone, but the new generator emits
    # the SAME key for channel id="1" so users' existing entity
    # registry entries (created under v0.6.18–v0.6.26) match
    # seamlessly without orphaned-entity cleanup.
    # ----
    # ---- reboot count (V4 NVR doesn't return this; V5 IPC does) ----
    HikvisionISAPISensorDescription(
        key="reboot_count",
        translation_key="reboot_count",
        name="重启次数",
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:restart",
        value_fn=lambda d: _safe_int(d.system_status.get("rebootCount")),
    ),
)


# ---- helpers ----


def _safe_int(value: Any) -> int | None:
    """Best-effort int parsing; returns ``None`` for missing / non-int."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _or_none(value: Any) -> str | None:
    """Normalise empty/whitespace strings to ``None``.

    v0.6.19: V5 IPC firmware returns ``<encoderVersion></encoderVersion>``
    for fields it doesn't populate. Pre-v0.6.19 these came through as
    ``""`` and the HA entity rendered a blank cell instead of
    "unknown". Returning ``None`` lets HA display the standard
    "unknown" state.
    """
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def _device_status_text(data: HikvisionISAPIData) -> str | None:
    """v0.6.19: derive device status from data availability.

    Pre-v0.6.19 this read ``systemStatus.deviceStatus`` which is
    "Unknown" on V4 NVR (the field doesn't exist in V4 XML). We
    can't fall back to coordinator failure for unavailable (HA
    already handles that), so the only meaningful states are
    "在线" (data parsed) and "离线" (no data — unreachable).

    Empty ``device_info`` dict means the coordinator's deviceInfo
    fetch returned None / 4xx. Treat that as unreachable.
    """
    if not data.device_info:
        return "离线"
    return "在线"


def _mb_to_gb(mb: Any) -> float | None:
    """Convert MB → GB (decimal, 1 GB = 10^3 MB) for HDD display.

    Pre-v0.6.17 this existed. v0.6.18 re-adds it for the storage
    sensors. Returns ``None`` for missing / non-numeric MB so the
    entity shows "unknown" rather than "0 GB" with no data.
    """
    if mb is None:
        return None
    try:
        return round(float(mb) / 1024.0, 1)
    except (TypeError, ValueError):
        return None


def _storage_usage_pct(storage: dict[str, Any]) -> float | None:
    """Compute used/total percentage for storage.

    Returns ``None`` when total/used aren't both populated (e.g.
    the device doesn't expose storage endpoints) so the entity
    shows "unknown" rather than "0%" placeholder values.
    """
    total = storage.get("total_mb")
    used = storage.get("used_mb")
    if total is None or used is None or total <= 0:
        return None
    return round(used * 100 / total, 1)


def _memory_usage_percent(data: HikvisionISAPIData) -> float | None:
    """Compute memory usage percentage from ``memoryUsage`` and
    ``memoryAvailable``.

    Both fields are in MB. Memory percentage isn't a Hikvision
    device-reported metric — it's ``used / (used + available) * 100``
    rounded to 1 decimal. Returns ``None`` if either field is
    missing (sensor shows "unknown" instead of "0%" with no data).
    """
    used = _safe_int(data.system_status.get("memoryUsage"))
    available = _safe_int(data.system_status.get("memoryAvailable"))
    if used is None or available is None:
        return None
    total = used + available
    if total <= 0:
        return None
    return round(used * 100 / total, 1)


def _uptime_hours(value: Any) -> float | None:
    """Convert uptime seconds to hours, rounded to 1 decimal.

    Pre-v0.6.17 this was hidden behind a seconds-based sensor
    pair the user didn't want. Now it's the only uptime sensor,
    presented in human-friendly hours.
    """
    secs = _safe_int(value)
    if secs is None:
        return None
    return round(secs / 3600, 1)


def _last_boot_time(
    data: HikvisionISAPIData,
    now: datetime | None = None,
) -> datetime | None:
    """Derive the device's last boot time as ``now - deviceUpTime``.

    **Why host time and not device time.** Probed on the fleet:
    ``10.18.176.65`` (DS-7708N-I4 V4.1.18) reports
    ``<currentDeviceTime>2004-05-05T22:43:44+08:00</currentDeviceTime>``
    — its CMOS battery has failed and the clock is 8179 days off. Its
    ``deviceUpTime`` (317884 s) is still correct, because that is a
    monotonic counter since boot, independent of the wall clock.

    Computing ``currentDeviceTime - deviceUpTime`` on that device would
    yield ``2004-05-02`` — a plausible-looking but completely wrong
    timestamp. So we anchor on the HA host clock instead:
    ``utcnow() - deviceUpTime``. 11/12 fleet devices have correct clocks
    anyway, and the one that doesn't now still gets a right answer.

    Returns ``None`` when uptime is missing, non-numeric, zero or
    negative — a zero/negative uptime means the device just booted or
    never reported, and showing "1970" or a future date would be worse
    than showing "unknown".

    ``now`` is injectable for deterministic tests.
    """
    secs = _safe_int((data.system_status or {}).get("uptime"))
    if secs is None or secs <= 0:
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        # HA's TIMESTAMP device class requires tz-aware datetimes.
        now = now.replace(tzinfo=timezone.utc)
    return now - timedelta(seconds=secs)



def _first_iface(data: HikvisionISAPIData, field: str) -> Any:
    """Return ``field`` from the first network interface, or None.

    v0.6.19: returns ``None`` for empty strings too, so network
    sensors don't render blank cells.
    """
    ifaces = data.network_interfaces
    if not ifaces:
        return None
    return _or_none(ifaces[0].get(field))


def _second_iface(data: HikvisionISAPIData, field: str) -> Any:
    """v0.6.23: return ``field`` from the second network interface.

    Hikvision V4 NVRs (e.g. ``DS-7708N-I4``) ship with two NICs.
    The first refresh's ``network_interfaces`` list usually has
    both. Used by the ``network_2_*`` sensor set below; returns
    ``None`` for single-NIC devices or when the second interface
    is missing the field.
    """
    ifaces = data.network_interfaces
    if len(ifaces) < 2:
        return None
    return _or_none(ifaces[1].get(field))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up static ISAPI sensors (model, firmware, cpu, memory, etc.).

    v0.6.22: storage sensors (4 entities) are registered only when
    ``coordinator.device_type`` is NVR or DVR. IPCs have no HDD,
    so the storage endpoints return 4 "Invalid Operation" on the
    user's V5 IPC (``DS-FB2127``) — registering the sensors on IPC
    showed 3-4 permanently-unknown entities cluttering the device
    card. NVR/DVR storage sensors remain registered even on
    firmware that 4xx's the endpoints (V4 NVR users still see
    "unknown" — gracefully degraded, not a hard error).

    v0.6.23: NIC 2 sensors (5 entities: ip / subnet / gateway /
    mac / mtu) are registered only when the coordinator reports
    ``len(network_interfaces) >= 2``. Most V4 NVRs ship with two
    NICs (e.g. ``DS-7708N-I4`` exposes 10.18.176.65 and
    192.168.10.10). Single-NIC devices and IPCs don't get the
    NIC 2 sensors at all. Late-arriving NIC 2 data is handled by
    a one-shot coordinator listener (mirrors the per-channel
    pattern in ``binary_sensor.py``).
    """
    from .const import (
        DEVICE_TYPE_DVR,
        DEVICE_TYPE_NETWORK_VIDEO_RECORDER,
    )

    coordinator: HikvisionISAPICoordinator = hass.data[DOMAIN][entry.entry_id]
    device_type = coordinator.device_type
    # Storage sensors are useful only on NVR/DVR. Skip on IPC.
    is_recorder = device_type in (
        DEVICE_TYPE_NETWORK_VIDEO_RECORDER, DEVICE_TYPE_DVR,
    )

    # v0.6.27: only suppress the ``cpu_usage`` sensor on V4
    # firmware NVR/DVR. Pre-v0.6.26 this was suppressed on every
    # NVR/DVR, but V5/V6/V7 NVR firmware reports the NVR's own
    # CPU correctly — only the V4 firmware family has the
    # documented ``cpuUtilization=0`` bug. Detect via the
    # ``firmwareVersion`` field (e.g. "V4.1.18" → V4, "V5.2.2"
    # → keep, "V4.62.000" → V4). The check is ``startswith("V4")``
    # case-insensitive; we tolerate leading whitespace from the
    # device's XML.
    firmware_version = (
        coordinator.device_info.get("firmwareVersion", "") or ""
    ).strip().upper()
    is_v4_recorder = is_recorder and firmware_version.startswith("V4")

    # NIC 2 sensors are useful only when the device has >=2
    # network interfaces. Check synchronously first (data may
    # already be available from a previous coordinator refresh);
    # otherwise listen for late arrival.
    nic2_descs = tuple(d for d in SENSORS if d.key.startswith("network_2_"))
    # v0.7.3: storage descriptors, needed by the late-arrival listener
    # (see the storage listener registration below).
    storage_descs = tuple(d for d in SENSORS if d.key.startswith("storage_"))

    # Per-channel streaming detail + name sensors (v0.6.27).
    # v0.6.18 added 5 static ``channel_1_*`` sensors; users with
    # NVRs (8/16/32 channels) only saw channel 1's codec/
    # resolution/etc. Now we generate the same 6 entities per
    # channel dynamically. The static entries for channel 1 are
    # gone (the dynamic generator emits identical keys for
    # ``id == "1"`` so existing entity registry entries match
    # without orphaned-entity cleanup).
    per_channel_entities: list[HikvisionISAPISensor] = []
    for ch in coordinator.channels:
        per_channel_entities.extend(
            _build_per_channel_entities(coordinator, entry, ch)
        )
    # Track which channels we already registered so the late-
    # arrival listener doesn't duplicate them.
    coordinator._hikvision_isapi_performance_channel_added_ids = [
        ch.get("id", "") for ch in coordinator.channels
    ]  # type: ignore[attr-defined]

    # v0.8: per-channel "最近录像时间" sensors. Built synchronously when
    # ``recording_status`` is already populated (reload case), otherwise
    # the dedicated listener below adds them on the first refresh that
    # carries recording data. Returns [] when the device has no usable
    # recording-search endpoint (IPCs without storage, 176.51/52/53's 403).
    per_channel_entities.extend(
        _build_last_recording_time_entities(
            coordinator, entry, coordinator.channels
        )
    )
    coordinator._hikvision_isapi_performance_recording_added_ids = [  # type: ignore[attr-defined]
        cid for cid in (getattr(coordinator, "recording_status", None) or {})
    ]

    # NIC 1 = everything except network_2_* and per-channel
    # sensors (channel_{N}_video_codec / _resolution / etc. for
    # N >= 1). The per-channel entries are emitted by
    # ``_build_per_channel_entities`` below.
    #
    # v0.6.30: the previous filter was
    #   ``not d.key.startswith("channel_")``
    # which incorrectly matched ``channel_count`` (a static
    # entry that should always register). Result: HA showed
    # the channel-count sensor as "unknown" forever — entity
    # was never registered in the first place. New filter uses
    # a regex to match the per-channel pattern only
    # (channel_<digits>_*), so ``channel_count`` survives.
    nic1_descs = tuple(
        d for d in SENSORS
        if not d.key.startswith("network_2_")
        and not re.match(r"^channel_\d+_", d.key)
        # v0.8: ``reboot_count`` is capability-gated, not static. Only
        # 6/12 fleet devices return ``<totalRebootCount>`` — all three
        # NVRs and three IPCs omit the field entirely, so registering it
        # unconditionally left half the fleet with a permanently
        # "unknown" entity (the user's reported symptom). It is now
        # registered by ``_make_reboot_count_listener`` once a refresh
        # proves the device actually reports it.
        and d.key != "reboot_count"
    )

    entities: list[HikvisionISAPISensor] = [
        HikvisionISAPISensor(coordinator, entry, desc)
        for desc in nic1_descs
        if (
            # storage filter: storage sensors only on NVR/DVR
            (is_recorder or not desc.key.startswith("storage_"))
            # cpu_usage filter: only suppress on V4 firmware NVR/DVR
            and (not is_v4_recorder or desc.key != "cpu_usage")
        )
    ]
    # Append per-channel entities (built above).
    entities.extend(per_channel_entities)

    # v0.8: per-disk health sensors. Disk count is fixed by hardware but
    # the storage endpoint may not have answered yet at setup time (the
    # first refresh runs as a background task), so build synchronously
    # when data is already present and otherwise rely on the listener
    # below. ``_build_per_hdd_entities`` returns [] when there are no
    # disks, which covers every IPC.
    entities.extend(_build_per_hdd_entities(coordinator, entry))
    coordinator._hikvision_isapi_performance_hdd_added = bool(  # type: ignore[attr-defined]
        getattr(coordinator, "storage", None)
        and (coordinator.storage or {}).get("hdds")
    )

    # v0.9 batch 1: dome lifetime / lens counters / memory type / CPU model
    # / battery / SD-rewrite sensors, all parsed from the already-fetched
    # /System/status response. Same late-arrival situation as the disk
    # sensors: at setup time ``system_status`` is usually still {} because
    # the first refresh runs as a background task, so build synchronously
    # (covers the reload case) and let the listener below fill it in.
    status_extras = _build_status_extras_entities(coordinator, entry)
    entities.extend(status_extras)
    coordinator._hikvision_isapi_performance_status_extras_added = bool(  # type: ignore[attr-defined]
        status_extras
    )

    # Add NIC 2 entities synchronously if the coordinator already
    # has the second interface data.
    if coordinator.network_interfaces and len(coordinator.network_interfaces) >= 2:
        entities.extend(
            HikvisionISAPISensor(coordinator, entry, desc) for desc in nic2_descs
        )
        coordinator._hikvision_isapi_performance_nic2_added = True  # type: ignore[attr-defined]
    else:
        coordinator._hikvision_isapi_performance_nic2_added = False  # type: ignore[attr-defined]

    async_add_entities(entities)

    # Late-arrival listener: if the first refresh hasn't populated
    # the second NIC yet, register it on the next update that has
    # >= 2 interfaces.
    if not coordinator._hikvision_isapi_performance_nic2_added:  # type: ignore[attr-defined]
        coordinator.async_add_listener(
            _make_nic2_listener(hass, entry, coordinator, async_add_entities, nic2_descs),
        )

    # Late-arrival listener for per-channel sensors. If the first
    # coordinator refresh didn't yet return channel data, register
    # the entities on the next refresh that does.
    coordinator.async_add_listener(
        _make_per_channel_listener(hass, entry, coordinator, async_add_entities),
    )

    # v0.7.3: late-arrival listener for storage sensors.
    #
    # ``__init__.py`` forwards platforms BEFORE kicking off the first
    # refresh as a background task, so this function runs while
    # ``coordinator.device_type`` is still ``""``. ``is_recorder`` is
    # therefore False at setup time, the storage_* descriptors get
    # filtered out above, and — unlike NIC 2 and per-channel — nothing
    # ever added them back. That is why the user's NVR/DVR showed no
    # storage entities at all despite the parser returning
    # ``{'total_mb': 953869, ...}`` correctly.
    if not is_recorder:
        coordinator.async_add_listener(
            _make_storage_listener(
                hass, entry, coordinator, async_add_entities, storage_descs,
            ),
        )

    # v0.8: late-arrival listener for per-disk health sensors. Unlike
    # storage totals (gated on device_type), the disk list has its own
    # arrival timing, so this listener waits for ``storage.hdds``
    # specifically. Registered unconditionally; the listener itself
    # no-ops when there are no disks (every IPC) or when the
    # synchronous path already registered them.
    if not getattr(coordinator, "_hikvision_isapi_performance_hdd_added", False):
        coordinator.async_add_listener(
            _make_hdd_listener(coordinator, entry, async_add_entities),
        )

    # v0.8: late-arrival + capability gate for ``reboot_count``. The
    # entity is excluded from the static pass above and registered here
    # only once a refresh proves the device returns
    # ``<totalRebootCount>``. Six of twelve fleet devices (all three
    # NVRs) never report it, so without this gate they would carry a
    # permanently-"unknown" sensor. Registered unconditionally; the
    # listener itself no-ops until the field shows up.
    coordinator.async_add_listener(
        _make_reboot_count_listener(coordinator, entry, async_add_entities),
    )

    # v0.8: late-arrival listener for the per-channel "最近录像时间"
    # sensors. Kept separate from the per-channel listener, whose
    # ``already_ids`` latch would otherwise skip these forever once the
    # channels have been registered. Capability-gated: no entity is
    # created for a channel absent from ``recording_status``, so devices
    # without recording data (all IPCs, and the 403-ing 176.51/52/53)
    # get no permanently-"unknown" timestamp.
    coordinator.async_add_listener(
        _make_recording_listener(coordinator, entry, async_add_entities),
    )

    # v0.9 batch 1: late-arrival listener for the /System/status extras
    # (dome lifetime, lens counters, memory type, CPU model, battery, SD
    # rewrites). ``__init__.py`` forwards platforms BEFORE the first
    # refresh completes as a background task, so ``system_status`` is still
    # {} here and the synchronous build above returned [] — without this
    # listener the entities would never appear. Registered unconditionally;
    # the listener no-ops for non-dome devices and latches after one
    # successful registration.
    if not getattr(
        coordinator, "_hikvision_isapi_performance_status_extras_added", False
    ):
        coordinator.async_add_listener(
            _make_status_extras_listener(
                coordinator, entry, async_add_entities
            ),
        )

    # v0.9 batch 3: late-arrival listener for the network / security config
    # sensors (push-host count, SNMP listen port, RTSP certificate). The
    # one-shot background probe fills ``coordinator.network_config`` well
    # after platforms are forwarded, so the synchronous build at setup time
    # returns []. Registered unconditionally; each sensor is individually
    # gated inside the builder, and the listener latches only after
    # registering something.
    if not getattr(
        coordinator, "_hikvision_isapi_performance_network_sensor_added", False
    ):
        coordinator.async_add_listener(
            _make_network_config_listener(
                coordinator, entry, async_add_entities
            ),
        )


def _make_nic2_listener(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: HikvisionISAPICoordinator,
    async_add_entities: AddEntitiesCallback,
    nic2_descs,
):
    """One-shot listener: register NIC 2 sensors when network_interfaces
    reaches 2+ entries.

    v0.7.3: this was ``async def`` and therefore never ran. HA's
    ``async_add_listener`` expects ``Callable[[], None]`` and
    ``async_update_listeners`` calls each callback synchronously,
    discarding the result — an ``async def`` here produced a coroutine
    that nobody awaited, so NIC 2 sensors never appeared on the user's
    dual-NIC NVR. The body contains no ``await``, so dropping ``async``
    is the whole fix.
    """

    def _on_update() -> None:
        if getattr(coordinator, "_hikvision_isapi_performance_nic2_added", False):
            return
        ifaces = coordinator.network_interfaces
        if not ifaces or len(ifaces) < 2:
            return
        coordinator._hikvision_isapi_performance_nic2_added = True  # type: ignore[attr-defined]
        async_add_entities(
            [HikvisionISAPISensor(coordinator, entry, d) for d in nic2_descs],
        )

    return _on_update


def _make_storage_listener(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: HikvisionISAPICoordinator,
    async_add_entities: AddEntitiesCallback,
    storage_descs,
):
    """One-shot listener: register storage sensors once device_type is known.

    ``async_setup_entry`` runs before the first refresh completes, so
    ``coordinator.device_type`` is ``""`` and the NVR/DVR gate rejects the
    storage_* descriptors. This listener re-checks on the next update and
    adds them if the device turns out to be a recorder.

    Must stay a plain sync function: HA's ``async_update_listeners``
    calls callbacks synchronously and discards the result, so an
    ``async def`` here would never execute (the defect fixed for the
    NIC 2 / per-channel listeners in the same release).

    IPCs never satisfy the gate, so they keep no storage entities —
    an IPC has no HDD and those sensors would only ever read "unknown".
    """
    from .const import (
        DEVICE_TYPE_DVR,
        DEVICE_TYPE_NETWORK_VIDEO_RECORDER,
    )

    def _on_update() -> None:
        if getattr(coordinator, "_hikvision_isapi_performance_storage_added", False):
            return
        if coordinator.device_type not in (
            DEVICE_TYPE_NETWORK_VIDEO_RECORDER, DEVICE_TYPE_DVR,
        ):
            return
        coordinator._hikvision_isapi_performance_storage_added = True  # type: ignore[attr-defined]
        async_add_entities(
            [HikvisionISAPISensor(coordinator, entry, d) for d in storage_descs],
        )

    return _on_update


def _make_reboot_count_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register ``reboot_count`` only if the device
    actually reports ``<totalRebootCount>``.

    v0.8. Probed on the fleet: 6/12 devices return the field
    (176.10=41, 176.12=1, 176.13/51/52/53=0); the three NVRs and three
    IPCs never do. Registering the sensor unconditionally left those six
    with a permanent "unknown" entity — the user's reported symptom.

    The gate is ``"rebootCount" in system_status`` (presence, not truthy):
    a device reporting ``0`` has genuinely rebooted zero times and gets
    the entity; a device omitting the field does not. ``last_boot_time``
    (derived from the universally-present ``deviceUpTime``) stays a static
    entity and is the broader-coverage replacement.

    Must stay a plain sync function: HA calls ``async_add_listener``
    callbacks synchronously and discards the result, so an ``async def``
    here would never run its body (the v0.7.3 dead-listener defect).
    """
    desc = next(
        (d for d in SENSORS if d.key == "reboot_count"), None
    )

    def _on_update() -> None:
        if getattr(coordinator, "_hikvision_isapi_performance_reboot_added", False):
            return
        if desc is None:
            return
        status = getattr(coordinator, "system_status", None) or {}
        if "rebootCount" not in status:
            return
        coordinator._hikvision_isapi_performance_reboot_added = True  # type: ignore[attr-defined]
        async_add_entities([HikvisionISAPISensor(coordinator, entry, desc)])

    return _on_update


def _make_hdd_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register per-disk sensors once disks are known.

    v0.8. Per-disk health is a *separate* late-arrival from storage
    totals: a recorder's ``device_type`` may resolve on the first
    refresh while ``storage.hdds`` only fills in once the storage
    endpoint answers. Gating per-disk entities on ``device_type`` (as
    the storage listener does) could register them before the disk
    list exists, yielding zero entities that never come back.

    So this listener fires only when ``storage.hdds`` is non-empty,
    and is guarded by ``_hdd_added`` (set by the synchronous path when
    disks were already present at setup). IPCs never satisfy the
    condition — their ``hdds`` is always empty — so they get nothing.

    Must stay a plain sync function: HA calls ``async_add_listener``
    callbacks synchronously and discards the result, so an ``async def``
    here would never run its body (the v0.7.3 dead-listener defect).
    """

    def _on_update() -> None:
        if getattr(coordinator, "_hikvision_isapi_performance_hdd_added", False):
            return
        storage = getattr(coordinator, "storage", None) or {}
        if not storage.get("hdds"):
            return
        new_entities = _build_per_hdd_entities(coordinator, entry)
        if not new_entities:
            return
        coordinator._hikvision_isapi_performance_hdd_added = True  # type: ignore[attr-defined]
        async_add_entities(new_entities)

    return _on_update


# v0.6.27: per-channel streaming-detail + name sensors.
#
# Builds the 6 sensors for one channel (codec, resolution, frame
# rate, bitrate, audio codec, name). The keys all carry the channel
# id (``channel_<id>_video_codec`` etc.) so users with NVRs that
# have 8/16/32 channels get the same set of entities for each
# channel — not just channel 1 like v0.6.18–v0.6.26 did.
#
# ``value_fn`` closures capture ``channel_id`` so each sensor only
# reads its own channel's data from ``streaming_channel_detail``.
# On devices that don't expose the streaming endpoint (V4 NVRs
# usually 4xx on ``/ISAPI/Streaming/channels``), the fields stay
# ``None`` and the entities render "unknown".


def _streaming_id_candidates(channel_id: str) -> list[str]:
    """Return the streaming-channel ids that may carry ``channel_id``'s data.

    Hikvision numbers streaming channels as ``{channel}{stream}`` — the
    main stream is ``01``, sub ``02``, third ``04``. So NVR channel 2's
    main stream is id ``"201"``.

    But ``coordinator.channels`` is populated from *different* sources
    depending on device type:

    - **IPC** — channels come from ``/Streaming/channels``, so their ids
      already match the streaming ids exactly (``"1"``, ``"2"``, ``"3"``).
    - **NVR/DVR** — channels come from ``InputProxyChannelList``, whose ids
      are plain ``"1".."N"`` and never match.

    Trying the id verbatim first keeps the IPC path exact and lets an
    explicit ``"1"`` entry win over a coincidental ``"101"``, then falls
    back to the ``{channel}01`` convention for recorders.
    """
    candidates = [channel_id]
    stripped = channel_id.strip()
    if stripped.isdigit():
        candidates.append(f"{int(stripped)}01")
    return candidates


# v0.7.5: stream tiers. Hikvision gives no explicit tier field — probed
# on both DS-8632N-I8 and DS-FB2127, ``/ISAPI/Streaming/channels`` carries
# no ``streamType``-style element. The tier is only derivable from the
# stream id, and the two device families number ids differently:
#
#   NVR  DS-8632N-I8: id "101"/"102"/"104", owning channel in
#                     Video/dynVideoInputChannelID = 1
#                     → tier = id - channel*100
#   IPC  DS-FB2127:   id "1"/"2"/"3",       owning channel in
#                     Video/videoInputChannelID = 1
#                     → tier = id
TIER_LABELS: dict[int, str] = {1: "主码流", 2: "子码流", 3: "第三码流", 4: "第四码流"}
# User-chosen scope: main + sub stream only.
ACTIVE_TIERS: tuple[int, ...] = (1, 2)


def _stream_tier(stream_id: str | None, owner_channel: int | None) -> int | None:
    """Derive a stream's tier from its id and the channel that owns it.

    ``owner_channel`` comes from ``dynVideoInputChannelID`` (NVR) or
    ``videoInputChannelID`` (IPC). Returns ``None`` when the owner is
    unknown — guessing would mislabel streams.
    """
    if stream_id is None or owner_channel is None:
        return None
    sid = str(stream_id).strip()
    if not sid.isdigit():
        return None
    n = int(sid)
    base = int(owner_channel) * 100
    if n > base:
        return n - base
    return n


def _tier_id_candidates(channel_id: str, tier: int) -> list[str]:
    """Fallback ids when the XML omits both channel-id fields.

    Hikvision's recorder convention is ``{channel}{tier:02d}``:
    channel 2 tier 1 → ``"201"``, tier 2 → ``"202"``, tier 4 → ``"204"``.
    This preserves the v0.7.3 behaviour for firmware that reports no
    owner field.
    """
    stripped = channel_id.strip()
    if not stripped.isdigit():
        return []
    return [f"{int(stripped)}{tier:02d}"]


def _channel_tier_field(channel_id: str, tier: int, field: str):
    """Build a ``value_fn`` reading ``field`` from one channel's one tier.

    Matching prefers the explicit owner field over the id convention:
    owner data is authoritative, while the ``{channel}{tier}`` guess is
    only a fallback for firmware that omits it.
    """
    string_fields = {"video_codec", "video_resolution", "audio_codec"}
    use_or_none = field in string_fields

    def _pick(value):
        return _or_none(value) if use_or_none else value

    def _fn(data) -> Any:
        if data is None:
            return None
        channels = data.streaming_channel_detail.get("channels", []) or []

        # 1. Authoritative: match on the reported owning channel + tier.
        for ch in channels:
            owner = ch.get("dyn_video_input_channel_id")
            if owner is None:
                owner = ch.get("video_input_channel_id")
            if owner is None:
                continue
            if str(owner) != str(channel_id):
                continue
            if _stream_tier(ch.get("id"), owner) == tier:
                return _pick(ch.get(field))

        # 2. Fallback: the {channel}{tier:02d} id convention.
        for candidate in _tier_id_candidates(channel_id, tier):
            for ch in channels:
                if ch.get("id") == candidate:
                    return _pick(ch.get(field))

        # 3. IPC-style: ids are bare "1"/"2"/"3" and equal the tier.
        for ch in channels:
            sid = str(ch.get("id") or "").strip()
            if sid.isdigit() and int(sid) == tier:
                owner = ch.get("video_input_channel_id")
                if owner is not None and str(owner) == str(channel_id):
                    return _pick(ch.get(field))
        return None

    return _fn


def _channel_streaming_field(channel_id: str, field: str):
    """Build a ``value_fn`` that reads ``field`` from a specific channel.

    v0.6.27: applies ``_or_none`` to string-typed fields so empty
    / whitespace XML cells render as ``None`` (→ "unknown") in HA
    rather than as a blank cell — the v0.6.19 audit test pins this
    behaviour for the original ``channel_1_*`` static sensors and
    we want the dynamic per-channel generator to do the same.
    Numeric fields (frame_rate / bitrate_kbps) pass through
    unchanged because ``_or_none`` is type-checked for strings.
    """
    string_fields = {"video_codec", "video_resolution", "audio_codec"}
    use_or_none = field in string_fields

    def _fn(data) -> Any:
        if data is None:
            return None
        channels = data.streaming_channel_detail.get("channels", []) or []
        # v0.7.3: match against every candidate id, in priority order.
        # Pre-fix this compared ``ch["id"] == channel_id`` only, so on
        # NVRs ("1" vs "101") every channel except the first — which the
        # legacy fallback below happened to cover — rendered unknown.
        for candidate in _streaming_id_candidates(channel_id):
            for ch in channels:
                if ch.get("id") == candidate:
                    value = ch.get(field)
                    return _or_none(value) if use_or_none else value
        # Fallback: if the per-channel list doesn't include this
        # id (e.g. the parser collapsed it), the legacy
        # ``first_channel`` shape is still useful for channel 1
        # only.
        if channel_id == "1" or str(channel_id) == str(
            data.streaming_channel_detail.get("first_channel_id")
        ):
            value = data.streaming_channel_detail.get(field)
            return _or_none(value) if use_or_none else value
        return None
    return _fn


def _channel_name_value(channel_id: str):
    """Read the human-readable name of a channel from coordinator data."""
    def _fn(data) -> Any:
        if data is None:
            return None
        for ch in data.channels:
            if ch.get("id") == channel_id:
                name = ch.get("name")
                return _or_none(name) or f"Channel {channel_id}"
        return f"Channel {channel_id}"
    return _fn


def _channel_session_count(channel_id: str):
    """Read the active streaming-session count for one channel.

    v0.8. Sourced from the IPC per-channel status endpoint, which answers
    with a ``StreamingSessionStatusList`` rather than a channel status —
    the discovery that also exposed the "every IPC shows offline" bug.
    See ``capabilities.parse_streaming_sessions`` for the fleet probe:
    9 IPCs report 2–7 sessions, all 3 NVR/DVRs report none, and the
    device-level ``/Streaming/sessions`` endpoint fails on 12/12.

    NVR/DVR channels carry no ``streaming_sessions`` key at all and their
    entity is never created, so None here means "the channel disappeared
    from the data", not "zero sessions". Zero is a real reading (nobody is
    pulling the stream) and is surfaced as 0.
    """
    def _fn(data) -> Any:
        if data is None:
            return None
        for ch in data.channels:
            if ch.get("id") == channel_id:
                return ch.get("streaming_sessions")
        return None
    return _fn


def _build_per_channel_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    channel: dict[str, Any],
) -> list[HikvisionISAPISensor]:
    """Build the 6 per-channel sensors for one channel dict.

    Returns HikvisionISAPISensor instances (not descriptions) so
    callers can append directly to ``async_add_entities``.

    Channel name comes from the coordinator's ``channels`` list
    (which already has the friendly name from the deviceInfo
    endpoint); codec/resolution/etc. come from
    ``streaming_channel_detail["channels"]``.
    """
    channel_id = str(channel.get("id", "")).strip() or "1"
    # Default-name fallback when the device doesn't return one.
    default_name = channel.get("name") or f"Channel {channel_id}"
    # v0.8 dedup: a channel that is the same physical camera as another
    # separately-configured entry (9 of NVR 176.64's 13 channels match 9
    # standalone IPCs by serial number) gets its entities registered
    # disabled by default. Descriptions are frozen dataclasses, so the
    # flag must be supplied at construction time.
    enabled_default = not channel_entities_disabled_by_default(
        coordinator, channel_id
    )

    # v0.7.5: per-stream entities named after the camera and the stream
    # tier — "摄像机12 主码流 视频编码" / "摄像机12 子码流 视频编码" — so a
    # multi-stream NVR no longer shows one ambiguous value per channel.
    #
    # translation_key is deliberately None here. In real HA a
    # translation_key takes precedence over ``name``, and every channel
    # shares the same key, so all channels would render one identical
    # label and the camera names would never surface. The literal name
    # must be authoritative for these dynamic entities.
    #
    # Main-stream keys stay exactly as v0.7.4 emitted them
    # (``channel_{id}_<field>``) so upgrading does not orphan entities
    # already in the user's entity registry; the sub stream is the new
    # ``channel_{id}_sub_<field>``.
    field_specs = (
        ("video_codec", "视频编码", "mdi:codec", None, None, None),
        ("video_resolution", "分辨率", "mdi:aspect-ratio", None, None, None),
        (
            "video_frame_rate", "帧率", "mdi:speedometer",
            SensorDeviceClass.FREQUENCY, SensorStateClass.MEASUREMENT, "fps",
        ),
        # The parser's field is video_bitrate_kbps; the entity key keeps
        # the pre-v0.7.5 spelling video_bitrate for registry continuity.
        (
            "video_bitrate_kbps", "码率", "mdi:video",
            SensorDeviceClass.DATA_RATE, SensorStateClass.MEASUREMENT, "kbps",
        ),
        ("audio_codec", "音频编码", "mdi:music-clef", None, None, None),
    )
    # Entity-key segment per tier: main keeps the legacy (unsuffixed) form.
    tier_key_segment = {1: "", 2: "_sub"}
    # Parser field name → entity key field name (bitrate differs).
    key_field = {"video_bitrate_kbps": "video_bitrate"}

    descs: list[HikvisionISAPISensorDescription] = []
    for tier in ACTIVE_TIERS:
        segment = tier_key_segment[tier]
        tier_label = TIER_LABELS.get(tier, f"{tier}码流")
        for field, label, icon, dev_class, state_class, unit in field_specs:
            descs.append(
                HikvisionISAPISensorDescription(
                    key=f"channel_{channel_id}{segment}_{key_field.get(field, field)}",
                    translation_key=None,
                    name=f"{default_name} {tier_label} {label}",
                    icon=icon,
                    device_class=dev_class,
                    state_class=state_class,
                    native_unit_of_measurement=unit,
                    entity_registry_enabled_default=enabled_default,
                    value_fn=_channel_tier_field(channel_id, tier, field),
                )
            )

    # One name sensor per channel (not per tier) — the tier is already in
    # every other entity's name.
    descs.append(
        HikvisionISAPISensorDescription(
            key=f"channel_{channel_id}_name",
            translation_key=None,
            name=f"{default_name} 名称",
            icon="mdi:tag",
            entity_registry_enabled_default=enabled_default,
            value_fn=_channel_name_value(channel_id),
        )
    )

    # v0.8: active streaming-session count, created ONLY when this channel
    # actually carries session data. The key is absent on NVR/DVR channels
    # (their status endpoint returns InputProxyChannelStatus, not a session
    # list — probed 3/3), so those devices get no session sensor at all
    # instead of a permanently-empty one. ``streaming_sessions == 0`` is a
    # real reading (nobody is pulling the stream) and DOES get an entity.
    #
    # Count only — never the client IPs inside the session list, which
    # would publish the user's LAN topology. See
    # capabilities.parse_streaming_sessions.
    if "streaming_sessions" in channel:
        descs.append(
            HikvisionISAPISensorDescription(
                key=f"channel_{channel_id}_streaming_sessions",
                translation_key=None,
                name=f"{default_name} 活动流会话数",
                icon="mdi:lan-connect",
                state_class=SensorStateClass.MEASUREMENT,
                entity_category=EntityCategory.DIAGNOSTIC,
                entity_registry_enabled_default=enabled_default,
                value_fn=_channel_session_count(channel_id),
            )
        )

    return [
        HikvisionISAPISensor(coordinator, entry, desc) for desc in descs
    ]


# v0.8: per-disk health sensors.
#
# The fleet probe found that a bay count varies per device
# (DS-8632N-I8 = 5 bays of which one is empty, DS-7708N-I4 = 1,
# the nine IPCs = none at all), so these must be generated from the
# parsed disk list rather than declared statically.
#
# ``notexist`` bays never reach here — ``_parse_storage`` drops them.
# Devices with no disks get NO entities at all: a permanently-0
# "fault count" on an IPC is noise, not information.
_HDD_STATUS_OPTIONS = (
    "ok", "normal", "idle", "unformatted",
    "error", "reparing", "formatting", "unknown",
)


def _hdd_field(hdd_id: str, field: str):
    """Return ``field`` for the disk with ``hdd_id``, else None."""

    def _fn(data: HikvisionISAPIData) -> Any:
        for h in (data.storage or {}).get("hdds", []):
            if str(h.get("id", "")) == str(hdd_id):
                return h.get(field)
        return None

    return _fn


def _hdd_count(data: HikvisionISAPIData) -> int | None:
    return (data.storage or {}).get("hdd_error_count")


def _build_per_hdd_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[HikvisionISAPISensor]:
    """Build per-disk status sensors + one aggregate fault-count sensor.

    Returns an empty list for devices without disks (all IPCs in the
    fleet, and any recorder whose storage endpoint is rejected).
    """
    storage = getattr(coordinator, "storage", None) or {}
    hdds = storage.get("hdds") or []
    if not hdds:
        return []

    descs: list[HikvisionISAPISensorDescription] = []
    for h in hdds:
        hid = str(h.get("id", ""))
        label = h.get("name") or f"硬盘 {hid}"
        # translation_key stays None: every disk would share one key and
        # HA would render identical labels, hiding which bay is which.
        descs.append(
            HikvisionISAPISensorDescription(
                key=f"hdd_{hid}_status",
                translation_key=None,
                name=f"{label} 状态",
                icon="mdi:harddisk",
                device_class=SensorDeviceClass.ENUMERATION,
                entity_category=EntityCategory.DIAGNOSTIC,
                options=list(_HDD_STATUS_OPTIONS),
                value_fn=_hdd_field(hid, "status"),
            )
        )
    descs.append(
        HikvisionISAPISensorDescription(
            key="hdd_error_count",
            translation_key="hdd_error_count",
            name="硬盘异常数",
            icon="mdi:harddisk-remove",
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_hdd_count,
        )
    )
    return [
        HikvisionISAPISensor(coordinator, entry, desc) for desc in descs
    ]


def _last_recording_time_value(channel_id: str):
    """Read the derived last-recording timestamp for one channel."""

    def _fn(data: HikvisionISAPIData) -> Any:
        rec = getattr(data, "recording_status", None) or {}
        derived = rec.get(str(channel_id))
        if derived is None:
            return None
        return derived.get("last_recording_time")

    return _fn


def _build_last_recording_time_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    channels: list[dict[str, Any]],
) -> list[HikvisionISAPISensor]:
    """Build a "最近录像时间" TIMESTAMP sensor per channel with recording data.

    v0.8. Companion to the recording binary sensor: it shows *when* the
    device last wrote a recording segment, so the user can judge how fresh
    the derived "recording active" verdict is (the binary sensor can lag a
    real stop by up to one segment length).

    Capability-gated: channels absent from ``recording_status`` (IPCs with
    no storage, devices whose search endpoint 403'd) get no entity, so
    there's no permanently-"unknown" timestamp cluttering the device card.
    """
    rec_status = getattr(coordinator, "recording_status", None) or {}
    if not rec_status:
        return []
    descs: list[HikvisionISAPISensorDescription] = []
    for ch in channels:
        cid = str(ch.get("id", ""))
        if cid not in rec_status:
            continue
        name = ch.get("name") or f"Channel {cid}"
        descs.append(
            HikvisionISAPISensorDescription(
                key=f"channel_{cid}_last_recording",
                translation_key=None,
                name=f"{name} 最近录像时间",
                icon="mdi:record-rec",
                device_class=SensorDeviceClass.TIMESTAMP,
                entity_category=EntityCategory.DIAGNOSTIC,
                # v0.8 dedup: the NVR-side copy of a camera that is also
                # configured directly is registered disabled.
                entity_registry_enabled_default=(
                    not channel_entities_disabled_by_default(coordinator, cid)
                ),
                value_fn=_last_recording_time_value(cid),
            )
        )
    return [
        HikvisionISAPISensor(coordinator, entry, desc) for desc in descs
    ]


# ── v0.9 batch 1: /System/status fields the pre-v0.9 parser discarded ──
#
# ``/ISAPI/System/status`` is fetched on EVERY poll, but pre-v0.9 only 8
# fields were extracted and the rest of the response was thrown away. The
# fleet probe (12 devices, 2026-10-04) found three more groups of real
# telemetry in that same payload — so these entities cost ZERO extra
# network requests.
#
# Fleet coverage (real captures):
#   dome_info / camera_usage  6/12  dome IPCs only
#                                 (176.10/12/13/51/52/53)
#   memoryDescription        12/12  "DDR Memory"
#   cpuDescription           11/12  R17.17 has no <CPUList>
#   batteryAllowance          1/12  176.10 only — value 0 is a real reading
#   videoRewritingTimes       1/12  176.10 only (SD-card rewrite count)
#
# Every entity below is gated on PRESENCE in ``system_status``: a device
# that doesn't report the field gets no entity at all. That is the direct
# countermeasure for the user's "part of them still show unknown"
# complaint — no data source ⇒ no entity, rather than an entity that can
# never resolve.
#
# Unit proof (not an assumption): on all six dome devices the three
# temperature-bucket runtimes sum EXACTLY to domeRunTotalTime
# (176.10: 0 + 248171 + 360134 = 608305), and cameraRunTotalTime equals
# domeRunTotalTime on the same six — so these counters are seconds, and
# are presented in hours to match the existing ``uptime_hours`` entity.
#
# These are per-device SINGLETON entities, so they DO carry
# translation_key. That is deliberately different from the per-channel
# entities fixed in v0.8, where sharing one key made every channel render
# the same label and hid the camera names.

# (key, translation_key, name, icon, source field) — seconds → hours
_DOME_DURATION_SPECS: tuple[tuple[str, str, str, str, str], ...] = (
    ("dome_run_time", "dome_run_time", "云台累计运行时长",
     "mdi:rotate-right", "dome_run_total_time"),
    ("dome_runtime_below_neg20", "dome_runtime_below_neg20",
     "低于 -20°C 运行时长", "mdi:snowflake", "run_time_under_neg20"),
    ("dome_runtime_normal", "dome_runtime_normal", "-20~40°C 运行时长",
     "mdi:thermometer", "run_time_between_neg20_pos40"),
    # translation_key reuses the pre-existing (previously orphaned)
    # "dome_high_temp_runtime" entry: same concept — cumulative runtime
    # above +40°C — so adding a second key would leave the old one
    # orphaned forever and give users two labels for one thing.
    ("dome_runtime_above_pos40", "dome_high_temp_runtime",
     "高于 40°C 运行时长", "mdi:fire", "run_time_over_pos40"),
)

# (key, translation_key, name, icon, source field) — plain cumulative counts
_DOME_COUNT_SPECS: tuple[tuple[str, str, str, str, str], ...] = (
    ("dome_pan_rounds", "dome_pan_rounds", "水平累计转动圈数",
     "mdi:rotate-3d-variant", "pan_total_rounds"),
    ("dome_tilt_rounds", "dome_tilt_rounds", "垂直累计转动圈数",
     "mdi:axis-arrow", "tilt_total_rounds"),
)

_CAMERA_DURATION_SPECS: tuple[tuple[str, str, str, str, str], ...] = (
    ("camera_run_time", "camera_run_time", "镜头累计运行时长",
     "mdi:camera-iris", "camera_run_total_time"),
)

# Lens actuation totals — the closest thing ISAPI exposes to lens wear.
# ``camera_focus_reverse_times`` is the practically useful one: a high
# value means the autofocus is hunting back and forth.
_CAMERA_COUNT_SPECS: tuple[tuple[str, str, str, str, str], ...] = (
    ("camera_zoom_steps", "camera_zoom_steps", "变焦累计步数",
     "mdi:magnify-plus-outline", "zoom_total_steps"),
    ("camera_focus_steps", "camera_focus_steps", "对焦累计步数",
     "mdi:focus-auto", "focus_total_steps"),
    ("camera_iris_steps", "camera_iris_steps", "光圈累计步数",
     "mdi:circle-opacity", "iris_total_steps"),
    ("camera_icr_steps", "camera_icr_steps", "ICR 累计切换次数",
     "mdi:swap-horizontal-bold", "icr_total_steps"),
    ("camera_focus_reverse_times", "camera_focus_reverse_times",
     "对焦往返次数", "mdi:arrow-left-right", "focus_reverse_times"),
)


def _status_sub_value(sub: str, field: str):
    """value_fn factory: read ``system_status[sub][field]``.

    Returns ``None`` (→ HA "unknown") when the block is missing, which is
    why the builder gates on presence instead of relying on this.
    """

    def _fn(data: HikvisionISAPIData) -> Any:
        block = (getattr(data, "system_status", None) or {}).get(sub)
        if not isinstance(block, dict):
            return None
        return block.get(field)

    return _fn


def _status_sub_hours(sub: str, field: str):
    """value_fn factory: ``system_status[sub][field]`` seconds → hours."""
    inner = _status_sub_value(sub, field)

    def _fn(data: HikvisionISAPIData) -> Any:
        return _uptime_hours(inner(data))

    return _fn


def _status_extra_value(field: str):
    """value_fn factory: read a top-level ``system_status`` key."""

    def _fn(data: HikvisionISAPIData) -> Any:
        return (getattr(data, "system_status", None) or {}).get(field)

    return _fn


def _build_status_extras_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[HikvisionISAPISensor]:
    """Build the v0.9 batch-1 sensors the device actually reports.

    Returns ``[]`` when ``system_status`` is still empty (platforms are
    forwarded before the first refresh finishes, so this is the normal
    case at setup time — the listener below fills it in).
    """
    status = getattr(coordinator, "system_status", None) or {}
    if not status:
        return []

    descs: list[HikvisionISAPISensorDescription] = []

    if status.get("dome_info"):
        for key, tkey, name, icon, field in _DOME_DURATION_SPECS:
            descs.append(
                HikvisionISAPISensorDescription(
                    key=key,
                    translation_key=tkey,
                    name=name,
                    icon=icon,
                    device_class=SensorDeviceClass.DURATION,
                    state_class=SensorStateClass.TOTAL_INCREASING,
                    native_unit_of_measurement=UnitOfTime.HOURS,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=_status_sub_hours("dome_info", field),
                )
            )
        for key, tkey, name, icon, field in _DOME_COUNT_SPECS:
            descs.append(
                HikvisionISAPISensorDescription(
                    key=key,
                    translation_key=tkey,
                    name=name,
                    icon=icon,
                    state_class=SensorStateClass.TOTAL_INCREASING,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=_status_sub_value("dome_info", field),
                )
            )

    if status.get("camera_usage"):
        for key, tkey, name, icon, field in _CAMERA_DURATION_SPECS:
            descs.append(
                HikvisionISAPISensorDescription(
                    key=key,
                    translation_key=tkey,
                    name=name,
                    icon=icon,
                    device_class=SensorDeviceClass.DURATION,
                    state_class=SensorStateClass.TOTAL_INCREASING,
                    native_unit_of_measurement=UnitOfTime.HOURS,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=_status_sub_hours("camera_usage", field),
                )
            )
        for key, tkey, name, icon, field in _CAMERA_COUNT_SPECS:
            descs.append(
                HikvisionISAPISensorDescription(
                    key=key,
                    translation_key=tkey,
                    name=name,
                    icon=icon,
                    state_class=SensorStateClass.TOTAL_INCREASING,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=_status_sub_value("camera_usage", field),
                )
            )

    # 12/12 devices report the memory type string.
    if status.get("memoryDescription") is not None:
        descs.append(
            HikvisionISAPISensorDescription(
                key="memory_type",
                translation_key="memory_type",
                name="内存类型",
                icon="mdi:memory",
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=_status_extra_value("memoryDescription"),
            )
        )
    # 11/12 — R17.17 has no <CPUList>, so no cpuDescription.
    if status.get("cpuDescription") is not None:
        descs.append(
            HikvisionISAPISensorDescription(
                key="cpu_description",
                # Reuses the pre-existing (previously orphaned)
                # "cpu_model" translation slot, renamed to
                # "cpu_description" so the key matches the entity.
                #
                # Label is deliberately "CPU 描述", NOT "CPU 型号":
                # fleet verification found 176.65 (DS-7708N-I4 V4.1.18)
                # returns <cpuDescription>2786.91</cpuDescription> —
                # a bare number, not a model name — while the other 11
                # devices return "ARM926EJ-Sid(wb)…" / "ARMv7 Processor
                # rev 1 (v7l)". Two captures (3 days apart) agree, so it
                # is stable firmware behaviour, not a transient glitch.
                # Calling that value a "model" would mislead.
                #
                # Equally, we do NOT label it MHz: a single value cannot
                # prove its unit, and guessing wrong is worse than
                # showing the raw field. "描述" is the literal meaning of
                # the XML tag and is truthful for both shapes.
                translation_key="cpu_description",
                name="CPU 描述",
                icon="mdi:cpu-64-bit",
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=_status_extra_value("cpuDescription"),
            )
        )
    # Gate on None, not truthiness: 176.10 reports batteryAllowance=0
    # (this model has no battery), and 0 is a genuine reading.
    if status.get("batteryAllowance") is not None:
        descs.append(
            HikvisionISAPISensorDescription(
                key="battery_allowance",
                translation_key="battery_allowance",
                name="电池余量",
                icon="mdi:battery-outline",
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=_status_extra_value("batteryAllowance"),
            )
        )
    if status.get("videoRewritingTimes") is not None:
        descs.append(
            HikvisionISAPISensorDescription(
                key="sd_card_rewrite_times",
                # Reuses the pre-existing orphaned "sd_card_writes"
                # translation key: same concept (SD-card rewrite cycles).
                # The entity ``key`` stays distinct because it is also the
                # unique_id suffix, and a clearer name there helps when
                # reading the entity registry.
                translation_key="sd_card_writes",
                name="SD 卡重写次数",
                icon="mdi:sd",
                state_class=SensorStateClass.TOTAL_INCREASING,
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=_status_extra_value("videoRewritingTimes"),
            )
        )

    return [
        HikvisionISAPISensor(coordinator, entry, desc) for desc in descs
    ]


def _make_status_extras_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register the v0.9 batch-1 sensors on first data.

    Needed because ``__init__.py`` forwards platforms BEFORE the first
    refresh completes as a background task, so ``system_status`` is an
    empty dict at setup time and the synchronous build returns [].

    Must stay a plain sync function: HA calls ``async_add_listener``
    callbacks synchronously and discards the result, so an ``async def``
    here would never run its body (the v0.7.3 dead-listener defect).
    """

    def _on_update() -> None:
        if getattr(
            coordinator,
            "_hikvision_isapi_performance_status_extras_added",
            False,
        ):
            return
        new_entities = _build_status_extras_entities(coordinator, entry)
        if not new_entities:
            return
        coordinator._hikvision_isapi_performance_status_extras_added = (  # type: ignore[attr-defined]
            True
        )
        async_add_entities(new_entities)

    return _on_update


def _make_per_channel_listener(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: HikvisionISAPICoordinator,
    async_add_entities: AddEntitiesCallback,
):
    """Listener: register per-channel sensors when channels arrive late.

    Mirrors the NIC 2 listener pattern. Tracks the channel ids we
    already registered so we don't double-register after a reload
    or duplicate the sync block.

    v0.7.3: was ``async def`` and never ran (see ``_make_nic2_listener``
    for the full explanation). Body has no ``await``; dropping ``async``
    is the fix.
    """
    already_ids: set[str] = set(
        getattr(
            coordinator,
            "_hikvision_isapi_performance_channel_added_ids",
            [],
        ) or []
    )

    def _on_update() -> None:
        current_ids = {
            str(ch.get("id", "")) for ch in coordinator.channels
        }
        new_ids = current_ids - already_ids
        if not new_ids:
            return
        new_entities: list[HikvisionISAPISensor] = []
        for ch in coordinator.channels:
            if str(ch.get("id", "")) in new_ids:
                new_entities.extend(
                    _build_per_channel_entities(coordinator, entry, ch)
                )
        if new_entities:
            already_ids.update(new_ids)
            coordinator._hikvision_isapi_performance_channel_added_ids = (
                list(already_ids)
            )  # type: ignore[attr-defined]
            async_add_entities(new_entities)

    return _on_update


def _make_recording_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Listener: register per-channel "最近录像时间" sensors when data arrives.

    v0.8. ``recording_status`` is filled by the segment-search POST in the
    same refresh as ``channels``, but this cannot piggy-back on
    ``_make_per_channel_listener``: that one latches on
    ``already_ids`` (channels registered) and returns early afterwards, so
    recording entities would be skipped forever on any refresh after the
    channels first appeared. A separate one-shot-per-channel set is used.

    Capability-gated by construction: only channels present in
    ``recording_status`` get an entity, so IPCs with no storage and devices
    whose search endpoint 403'd (176.51/52/53) get nothing instead of a
    permanently-"unknown" timestamp.

    Must stay a plain sync function: HA's ``async_add_listener`` expects
    ``Callable[[], None]`` and calls callbacks synchronously, discarding
    the return value — an ``async def`` here would never execute its body
    (the v0.7.3 dead-listener defect).
    """
    already: set[str] = set(
        getattr(
            coordinator,
            "_hikvision_isapi_performance_recording_added_ids",
            [],
        ) or []
    )

    def _on_update() -> None:
        rec_status = getattr(coordinator, "recording_status", None) or {}
        if not rec_status:
            return
        new_ids = set(rec_status) - already
        if not new_ids:
            return
        channels = [
            ch for ch in coordinator.channels
            if str(ch.get("id", "")) in new_ids
        ]
        new_entities = _build_last_recording_time_entities(
            coordinator, entry, channels
        )
        if not new_entities:
            return
        already.update(new_ids)
        coordinator._hikvision_isapi_performance_recording_added_ids = (  # type: ignore[attr-defined]
            list(already)
        )
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPISensor(HikvisionISAPIEntity, SensorEntity):
    """Static ISAPI sensor entity."""

    entity_description: HikvisionISAPISensorDescription

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        description: HikvisionISAPISensorDescription,
    ) -> None:
        super().__init__(coordinator, entry)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"

    @property
    def native_value(self) -> Any:
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)


# ── v0.9 batch 3: network / security configuration sensors ───────────
#
# These read ``coordinator.network_config`` (the probe-once cache) rather
# than ``coordinator.data``, so they need their own entity class: the
# ``value_fn`` signature is ``(coordinator) -> value``, not ``(data) ->
# value``. They are single-instance device-level sensors, so unlike the
# per-host / per-entry entities elsewhere in this batch they DO carry a
# translation_key (the v0.8 shadowing defect only bites multi-instance
# entities that share one key).


def _http_hosts_count(coordinator: HikvisionISAPICoordinator) -> int | None:
    hosts = network_config_entries(coordinator, "http_hosts")
    return None if hosts is None else len(hosts)


def _snmp_listen_port(coordinator: HikvisionISAPICoordinator) -> int | None:
    snmp = network_config_scalar(coordinator, "snmp")
    return None if snmp is None else snmp.get("listen_port")


def _rtsp_certificate_type(coordinator: HikvisionISAPICoordinator) -> str | None:
    rtsp = network_config_scalar(coordinator, "rtsp")
    return None if rtsp is None else rtsp.get("certificate_type")


def _rtsp_algorithm(coordinator: HikvisionISAPICoordinator) -> str | None:
    rtsp = network_config_scalar(coordinator, "rtsp")
    return None if rtsp is None else rtsp.get("algorithm_type")


_NETWORK_SENSOR_SPECS: tuple[HikvisionISAPISensorDescription, ...] = (
    HikvisionISAPISensorDescription(
        key="http_hosts_count",
        translation_key="http_hosts_count",
        name="事件推送主机数",
        icon="mdi:lan-connect",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_http_hosts_count,
    ),
    HikvisionISAPISensorDescription(
        key="snmp_listen_port",
        translation_key="snmp_listen_port",
        name="SNMP 监听端口",
        icon="mdi:lan",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_snmp_listen_port,
    ),
    HikvisionISAPISensorDescription(
        key="rtsp_certificate_type",
        translation_key="rtsp_certificate_type",
        name="RTSP 认证方式",
        icon="mdi:certificate",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_rtsp_certificate_type,
    ),
    HikvisionISAPISensorDescription(
        key="rtsp_algorithm",
        translation_key="rtsp_algorithm",
        name="RTSP 摘要算法",
        icon="mdi:shield-key",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_rtsp_algorithm,
    ),
)


def _build_network_config_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[SensorEntity]:
    """Build the read-only network/security config sensors.

    Each sensor is gated on its own endpoint having been probed AND the
    specific field being present, so a device gets only the sensors it can
    actually populate:

      * http_hosts_count  — httpHosts answered (12/12 on the fleet)
      * snmp_listen_port  — SNMP answered with a listenPort (6/12)
      * rtsp_certificate_type / rtsp_algorithm — RTSP answered (3/12), and
        the algorithm sensor is skipped on 176.65, which reports a
        certificate type but no SecurityAlgorithm child.

    Returns ``[]`` while ``network_config`` is still empty (normal at setup
    time, since the probe is a deferred background task) so the listener
    below does the registering.
    """
    descs: list[HikvisionISAPISensorDescription] = []

    if network_config_entries(coordinator, "http_hosts") is not None:
        descs.append(_NETWORK_SENSOR_SPECS[0])  # http_hosts_count

    snmp = network_config_scalar(coordinator, "snmp")
    if snmp and snmp.get("listen_port") is not None:
        descs.append(_NETWORK_SENSOR_SPECS[1])  # snmp_listen_port

    rtsp = network_config_scalar(coordinator, "rtsp")
    if rtsp:
        if rtsp.get("certificate_type") is not None:
            descs.append(_NETWORK_SENSOR_SPECS[2])  # rtsp_certificate_type
        if rtsp.get("algorithm_type") is not None:
            descs.append(_NETWORK_SENSOR_SPECS[3])  # rtsp_algorithm

    return [
        HikvisionISAPINetworkSensor(coordinator, entry, d) for d in descs
    ]


def _make_network_config_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register network config sensors after the probe.

    ``network_config`` is filled by ``async_probe_network_config`` in a
    background task, so it is empty when platforms are first forwarded.
    Without this the sensors would never appear — the same late-arrival
    race v0.7.3 hit with storage sensors.

    Must stay a plain sync function (v0.7.3 dead-listener defect). Only
    latches once something was actually registered, so a device with none
    of these endpoints keeps being re-evaluated instead of locking out a
    later probe result.
    """

    def _on_update() -> None:
        if getattr(
            coordinator, "_hikvision_isapi_performance_network_sensor_added", False
        ):
            return
        new_entities = _build_network_config_entities(coordinator, entry)
        if not new_entities:
            return
        coordinator._hikvision_isapi_performance_network_sensor_added = True  # type: ignore[attr-defined]
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPINetworkSensor(HikvisionISAPIEntity, SensorEntity):
    """Sensor reading ``coordinator.network_config`` (v0.9 batch 3).

    Differs from ``HikvisionISAPISensor`` only in what ``value_fn``
    receives: the coordinator (for the probe-once cache) instead of
    ``coordinator.data``. Gated by construction, so it never renders a
    permanent unknown for an endpoint the device does not expose.
    """

    entity_description: HikvisionISAPISensorDescription

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        description: HikvisionISAPISensorDescription,
    ) -> None:
        super().__init__(coordinator, entry)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator)