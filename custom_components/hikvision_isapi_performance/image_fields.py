"""v0.9 batch 4: image field presentation specs.

Pure data — no imports from the integration, so it can be loaded by any
platform module without a circular import.

WHY THIS TABLE EXISTS
---------------------
``capabilities.parse_image_capabilities`` discovers, at runtime and per
device, which image fields are writable and what values each accepts. That
answers "can I build a control here, and what is its range". It cannot answer
"what should the control be called in the user's language" — the device
returns only machine paths such as ``NoiseReduce/GeneralMode/generalLevel``.

So this module supplies the presentation layer: a Chinese label and an icon
per path, plus display text for the enumeration values that are otherwise
opaque tokens (``close``, ``IrisFirst``, ``LEFTRIGHT``...).

TWO TIERS, per the user's decision (2026-10-11)
-----------------------------------------------
Building a control for every discovered domain would create 296 entities
across the fleet (up to 36 on one device, after the config-document gate in
image_entities.py drops domains whose path the channel does not actually
carry), swamping HA's device page — the same objection that cut batch 3's QoS
controls from six to one. Measured support across the 11 devices with an Image
endpoint (path-level counts; the gate trims device instances, not paths):

    28 paths are supported by >= 6 devices  -> tier "core", enabled by default
    37 paths are supported by <  6 devices  -> tier "extra", registered but
                                               disabled by default

Both tiers ARE created, so nothing the device exposes is lost; the long tail
simply does not occupy the device page until the user enables it. That is HA's
standard mechanism (``entity_registry_enabled_default=False``), already used in
v0.8 for duplicated NVR channels.

The 6-device threshold is a measured cut, not an arbitrary one: it falls
exactly between ``SupplementLight/supplementLightMode`` (6 devices) and
``Color/grayScale/grayScaleMode`` (5 devices). See
``analyze_v09_image_entity_count.py`` for the full matrix.

WHAT MUST NOT BE "FIXED" HERE
-----------------------------
Two device-side misspellings are reproduced verbatim on purpose:

  * ``Exposure/OverexposeSuppress/hightLightDistanceLevel`` — the device spells
    it "hight", not "high". The path is the wire format; renaming it would make
    every read and write miss.
  * 176.18 advertises ``BLC/enabled`` as an ENUM with options ``ture|false``
    (not ``true``). See ``_BLC_TYPO_OPTION`` below.

A path absent from this table still gets a control — the label falls back to
the last path segment — so adding a firmware field does not silently produce an
entity with no name. That is deliberate: missing presentation data should
degrade to an ugly-but-working label, not to a missing control.
"""

from __future__ import annotations

from typing import Any

# Support threshold separating the two tiers. Measured across the fleet:
# 28 paths at or above it, 37 below. See module docstring.
CORE_SUPPORT_THRESHOLD = 6

# path -> (label, icon, support_count)
#
# ``support_count`` is the measured number of devices (out of the 11 that
# answer /Image/channels/1/capabilities) advertising a domain for this path.
# It is recorded so the tier split stays auditable against the real fleet
# instead of living only in a comment.
_PATH_SPECS: dict[str, tuple[str, str, int]] = {
    # ── tier: core (>= 6 devices) ────────────────────────────────────
    "Color/brightnessLevel": ("亮度", "mdi:brightness-6", 11),
    "Color/contrastLevel": ("对比度", "mdi:contrast", 11),
    "Color/saturationLevel": ("饱和度", "mdi:water-percent", 11),
    "Shutter/ShutterLevel": ("快门速度", "mdi:camera-shutter", 11),
    "WDR/WDRLevel": ("宽动态等级", "mdi:contrast-circle", 11),
    "WDR/mode": ("宽动态模式", "mdi:contrast-circle", 11),
    "BLC/BLCMode": ("背光补偿区域", "mdi:lightbulb-on-outline", 10),
    "BLC/enabled": ("背光补偿", "mdi:lightbulb-on-outline", 10),
    "HLC/enabled": ("强光抑制", "mdi:lightbulb-off-outline", 10),
    "IrcutFilter/IrcutFilterType": ("日夜切换模式", "mdi:theme-light-dark", 10),
    "IrcutFilter/nightToDayFilterLevel": ("日夜切换灵敏度", "mdi:theme-light-dark", 10),
    "NoiseReduce/AdvancedMode/FrameNoiseReduceLevel": (
        "帧内降噪等级", "mdi:grain", 10,
    ),
    "NoiseReduce/AdvancedMode/InterFrameNoiseReduceLevel": (
        "帧间降噪等级", "mdi:grain", 10,
    ),
    "NoiseReduce/GeneralMode/generalLevel": ("降噪等级", "mdi:grain", 10),
    "NoiseReduce/mode": ("降噪模式", "mdi:grain", 10),
    "Sharpness/SharpnessLevel": ("锐度", "mdi:image-filter-center-focus", 10),
    "WhiteBalance/WhiteBalanceBlue": ("白平衡蓝增益", "mdi:palette", 10),
    "WhiteBalance/WhiteBalanceRed": ("白平衡红增益", "mdi:palette", 10),
    "WhiteBalance/WhiteBalanceStyle": ("白平衡模式", "mdi:palette", 10),
    "Exposure/OverexposeSuppress/enabled": ("过曝抑制", "mdi:weather-sunny", 9),
    "Dehaze/DehazeMode": ("去雾模式", "mdi:weather-fog", 7),
    "HLC/HLCLevel": ("强光抑制等级", "mdi:lightbulb-off-outline", 7),
    "ImageFlip/enabled": ("画面翻转", "mdi:flip-horizontal", 7),
    "IrcutFilter/nightToDayFilterTime": ("日夜切换延时", "mdi:timer-outline", 7),
    "Dehaze/DehazeLevel": ("去雾等级", "mdi:weather-fog", 6),
    "ImageFlip/ImageFlipStyle": ("翻转方式", "mdi:flip-horizontal", 6),
    "SupplementLight/mixedLightBrightnessRegulatMode": (
        "混合补光调节模式", "mdi:flashlight", 6,
    ),
    "SupplementLight/supplementLightMode": ("补光模式", "mdi:flashlight", 6),
    # ── tier: extra (< 6 devices), registered but disabled by default ──
    "Color/grayScale/grayScaleMode": ("灰度模式", "mdi:gradient-vertical", 5),
    "FocusConfiguration/focusStyle": ("对焦方式", "mdi:focus-auto", 4),
    "Shutter/maxShutterLevelLimit": ("快门速度上限", "mdi:camera-shutter", 4),
    "Shutter/minShutterLevelLimit": ("快门速度下限", "mdi:camera-shutter", 4),
    "SupplementLight/irLightBrightness": ("红外灯亮度", "mdi:flashlight", 4),
    "SupplementLight/whiteLightBrightness": ("白光灯亮度", "mdi:flashlight", 4),
    "DSS/DSSLevel": ("慢快门等级", "mdi:speedometer-slow", 3),
    "DSS/enabled": ("慢快门", "mdi:speedometer-slow", 3),
    "Exposure/ExposureType": ("曝光模式", "mdi:camera-metering-matrix", 3),
    "FocusConfiguration/focusLimited": ("对焦范围限制", "mdi:focus-auto", 3),
    "Gain/GainLimit": ("增益上限", "mdi:amplifier", 3),
    "IrcutFilter/Schedule/scheduleType": ("日夜计划类型", "mdi:calendar-clock", 3),
    "powerLineFrequency/powerLineFrequencyMode": ("电源频率", "mdi:current-ac", 3),
    "ImageFreeze/enabled": ("画面冻结", "mdi:snowflake", 2),
    "Iris/IrisLevel": ("光圈等级", "mdi:camera-iris", 2),
    "Iris/maxIrisLevelLimit": ("光圈上限", "mdi:camera-iris", 2),
    "Iris/minIrisLevelLimit": ("光圈下限", "mdi:camera-iris", 2),
    "LensDistortionCorrection/accurateLevel": ("畸变校正精度", "mdi:lens", 2),
    "LensInitialization/enabled": ("镜头初始化", "mdi:lens", 2),
    "SupplementLight/EventIntelligenceModeCfg/brightnessRegulatMode": (
        "智能补光调节模式", "mdi:flashlight-auto", 2,
    ),
    "SupplementLight/EventIntelligenceModeCfg/irLightBrightness": (
        "智能红外灯亮度", "mdi:flashlight-auto", 2,
    ),
    "SupplementLight/EventIntelligenceModeCfg/whiteLightBrightness": (
        "智能白光灯亮度", "mdi:flashlight-auto", 2,
    ),
    "SupplementLight/irLightbrightnessLimit": (
        "补光红外亮度上限", "mdi:flashlight", 2,
    ),
    "SupplementLight/whiteLightbrightnessLimit": ("白光灯亮度上限", "mdi:flashlight", 2),
    "ZoomLimit/ZoomLimitRatio": ("变倍限制", "mdi:magnify-plus-outline", 2),
    "proportionalpan/enabled": ("比例云台", "mdi:rotate-3d-variant", 2),
    "CaptureMode/mode": ("抓拍模式", "mdi:camera-burst", 1),
    "EIS/enabled": ("电子防抖", "mdi:image-filter-tilt-shift", 1),
    "Exposure/OverexposeSuppress/Type": ("过曝抑制类型", "mdi:weather-sunny", 1),
    # NOTE: "hight" is the device's own spelling. It is the wire path — do
    # not correct it, or reads and writes will both miss.
    "Exposure/OverexposeSuppress/hightLightDistanceLevel": (
        "高光距离等级", "mdi:weather-sunny-alert", 1,
    ),
    "Exposure/OverexposeSuppress/lowLightDistanceLevel": (
        "低光距离等级", "mdi:weather-night", 1,
    ),
    "Gain/GainLevel": ("增益", "mdi:amplifier", 1),
    "IrLight/brightnessLimit": ("红外灯亮度上限", "mdi:flashlight", 1),
    "LensDistortionCorrection/enabled": ("畸变校正", "mdi:lens", 1),
    "corridor/enabled": ("走廊模式", "mdi:view-agenda-outline", 1),
    "enableImageLossDetection": ("图像丢失检测", "mdi:image-off-outline", 1),
    "smartNoiseReduce/level": ("智能降噪等级", "mdi:grain", 1),
}

# Shared display text for enumeration options. Keyed by the raw token the
# device uses; the value is what HA shows. Applied to any enum field, so one
# table covers ``WDR/mode``, ``Dehaze/DehazeMode`` and ``NoiseReduce/mode``
# which all offer ``close``.
#
# Raw tokens are never altered on write — this is display only.
_ENUM_LABELS: dict[str, str] = {
    # modes
    "close": "关闭",
    "open": "开启",
    "auto": "自动",
    "manual": "手动",
    "AUTO": "自动",
    "MANUAL": "手动",
    "SEMIAUTOMATIC": "半自动",
    # exposure / iris
    "IrisFirst": "光圈优先",
    "ShutterFirst": "快门优先",
    # white balance
    "locked": "锁定",
    "auto1": "自动 1",
    "auto2": "自动 2",
    "autotrace": "自动跟踪",
    "naturallight": "自然光",
    "warmlight": "暖光",
    "outdoor": "室外",
    "indoor": "室内",
    "daylightLamp": "日光",
    "sodiumlight": "钠灯",
    "incandescentlight": "白炽灯",
    "fluorescentlight": "荧光灯",
    # IR-cut
    "day": "白天",
    "night": "夜晚",
    "schedule": "计划",
    "eventTrigger": "事件触发",
    # noise reduction
    "general": "普通",
    "advanced": "高级",
    # image flip
    "LEFTRIGHT": "左右翻转",
    "UPDOWN": "上下翻转",
    "CENTER": "居中",
    # back-light compensation regions
    "CLOSE": "关闭",
    "UP": "上",
    "DOWN": "下",
    "LEFT": "左",
    "RIGHT": "右",
    # ``Region`` is the mixed-case outlier in this otherwise all-caps value
    # set (5 devices: 176.13/51/52/53, R17.17). It is a real option meaning
    # "a user-drawn area" rather than a fixed side of the frame, so it needs
    # its own display text — the raw token would otherwise show in HA.
    "Region": "自定义区域",
    # ``false`` appears only in 176.18's misspelled BLC/enabled enum
    # (``ture|false``). Its counterpart ``ture`` is mapped next to the note
    # below. Without this entry the same dropdown would show "关闭"-next-to-
    # a raw English word.
    "false": "关闭",
    # supplemental light
    "irLight": "红外灯",
    "colorVuWhiteLight": "白光",
    "eventIntelligence": "智能",
    # power line frequency
    "50hz": "50 Hz",
    "60hz": "60 Hz",
}

# 176.18's firmware advertises ``BLC/enabled`` as an ENUM whose options are
# literally ``ture`` and ``false`` — "true" misspelled on the device. Nine
# other devices expose the same path as a proper bool. So:
#   * the option is displayed as the correct word,
#   * and written back exactly as the device spelled it,
# because sending "true" to a firmware that expects "ture" would be rejected.
# This is the one place where display and wire format deliberately diverge.
_BLC_TYPO_OPTION = "ture"
_ENUM_LABELS[_BLC_TYPO_OPTION] = "开启"


def image_field_label(path: str) -> str:
    """Chinese label for an image field path.

    Falls back to the last path segment for a path this table does not know,
    so a new firmware field still yields a working (if plain) control rather
    than an entity with no name.
    """
    spec = _PATH_SPECS.get(path)
    if spec is not None:
        return spec[0]
    return path.rsplit("/", 1)[-1]


def image_field_icon(path: str) -> str | None:
    """Icon for an image field path, or None to let HA pick its default."""
    spec = _PATH_SPECS.get(path)
    return spec[1] if spec is not None else None


def image_field_support(path: str) -> int:
    """Measured device count for this path (0 when unknown)."""
    spec = _PATH_SPECS.get(path)
    return spec[2] if spec is not None else 0


def is_core_image_field(path: str, support: int | None = None) -> bool:
    """True when the field belongs in the default-enabled tier.

    An untabled path is treated as core when its measured support clears the
    threshold, so a newly discovered widely-supported field is not hidden by
    default merely because nobody has labelled it yet.
    """
    if support is None:
        support = image_field_support(path)
    return support >= CORE_SUPPORT_THRESHOLD


def enum_option_label(option: str) -> str:
    """Display text for an enumeration option, falling back to the raw token.

    Shutter speeds (``1/25``), DSS multipliers (``*2``), focus limits
    (``600``) and similar are already human-readable, so they pass through
    unchanged.
    """
    return _ENUM_LABELS.get(option, option)


def enum_option_labels(options: list[str]) -> dict[str, str]:
    """Display text for a whole option list, preserving order."""
    return {o: enum_option_label(o) for o in options}


def known_image_paths() -> tuple[str, ...]:
    """Every path this table has presentation data for."""
    return tuple(_PATH_SPECS)
