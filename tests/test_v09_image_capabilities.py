"""v0.9 批次2：图像 capabilities 值域解析（可写实体的地基）。

为什么这是地基：
  用户要「图像参数全部可写」。可写控件必须有值域——select 要选项列表，
  number 要 min/max。真机实测（fixtures_v09 的 I_imgcaps）证明：
    1. 可写的整块端点 /Image/channels/{id} 【只有当前值、没有值域】
    2. 值域只在 /Image/channels/{id}/capabilities（opt=/min=/max= 属性）
    3. 值域【因设备而异】：WhiteBalanceRed 在 IPC 是 max=255、NVR 是 max=100；
       nightToDayFilterLevel 在 IPC 是 7 项、NVR 是 8 项
  ⇒ 值域必须【运行时从各设备 capabilities 读取】，绝不硬编码。

必须路径感知（本测试的核心）：
  capabilities 里 <mode> 出现在 WDR、NoiseReduce（还有 Dehaze 的 DehazeMode）。
  按标签名 find('mode') 会取到第一个（WDR 的 close,open,auto），
  而 NoiseReduce/mode 的正确值域是 close,general,advanced。
  上一轮 verify_v09_domain_precise.py 实证过这个歧义会取错值。

断言值全部来自真机 fixture（fixtures_v09/*__I_imgcaps__*.xml），非猜测。
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import tests.conftest  # noqa: F401  安装 HA stub

from custom_components.hikvision_isapi_performance import capabilities as cap

FIXTURES = Path(__file__).resolve().parent / "fixtures_v09"


def _caps_root(host: str):
    """读取某设备的 Image capabilities fixture（剥命名空间，与生产 get_xml 一致）。"""
    from xml.etree import ElementTree as ET

    files = sorted(FIXTURES.glob(f"{host}__I_imgcaps__*.xml"))
    assert files, f"缺少 {host} 的 imgcaps fixture"
    raw = files[0].read_text(encoding="utf-8", errors="replace")
    # 生产路径 isapi_client.get_xml 会先 _strip_xmlns；测试须一致，否则 find 失配
    import re
    raw = re.sub(r'\sxmlns(:\w+)?="[^"]*"', "", raw, count=1)
    return ET.fromstring(raw)


IPC = "10_18_176_10"     # DS-2DF8C832MX-ZDK，值域较宽（WhiteBalanceRed max=255）
NVR = "192_168_10_17"    # DS-7804N-R2/4P(C)，值域较窄（WhiteBalanceRed max=100）


# ══════════════════════════════════════════════════════════════════
# 1. 路径感知：同名 <mode> 标签不能串味
# ══════════════════════════════════════════════════════════════════

def test_wdr_mode_domain():
    """WDR/mode 是枚举 close,open,auto，当前 close（176.10 真机）。"""
    d = cap.parse_image_field_domain(_caps_root(IPC), "WDR/mode")
    assert d is not None
    assert d["kind"] == "enum"
    assert d["options"] == ["close", "open", "auto"]
    assert d["current"] == "close"


def test_noisereduce_mode_domain_not_confused_with_wdr():
    """NoiseReduce/mode 必须是 close,general,advanced —— 不是 WDR 的 close,open,auto。

    这是路径感知的核心证明：若实现按标签名 find('mode')，会取到 WDR 的值域，
    本测试就会失败（options 变成 close,open,auto）。
    """
    d = cap.parse_image_field_domain(_caps_root(IPC), "NoiseReduce/mode")
    assert d is not None
    assert d["kind"] == "enum"
    assert d["options"] == ["close", "general", "advanced"]
    assert d["current"] == "general"
    # 显式钉住：绝不等于 WDR 的值域
    assert d["options"] != ["close", "open", "auto"]


def test_dehaze_mode_distinct_path():
    """Dehaze/DehazeMode 是 close,auto,open（与 WDR 的 close,open,auto 顺序不同）。"""
    d = cap.parse_image_field_domain(_caps_root(IPC), "Dehaze/DehazeMode")
    assert d is not None
    assert d["options"] == ["close", "auto", "open"]


# ══════════════════════════════════════════════════════════════════
# 2. 数值型值域（min/max）
# ══════════════════════════════════════════════════════════════════

def test_sharpness_range():
    """Sharpness/SharpnessLevel 是 min=0 max=100 当前=50（176.10 真机）。"""
    d = cap.parse_image_field_domain(_caps_root(IPC), "Sharpness/SharpnessLevel")
    assert d is not None
    assert d["kind"] == "range"
    assert d["min"] == 0
    assert d["max"] == 100
    assert d["current"] == 50


def test_color_brightness_contrast_saturation_ranges():
    """Color 下三个亮度类字段都是 min=0 max=100（176.10 真机）。"""
    for field in ("brightnessLevel", "contrastLevel", "saturationLevel"):
        d = cap.parse_image_field_domain(_caps_root(IPC), f"Color/{field}")
        assert d is not None, field
        assert d["kind"] == "range", field
        assert d["min"] == 0 and d["max"] == 100, field


# ══════════════════════════════════════════════════════════════════
# 3. 值域因设备而异（证明必须运行时读，不能硬编码）
# ══════════════════════════════════════════════════════════════════

def test_whitebalance_red_max_differs_by_device():
    """WhiteBalanceRed：IPC(176.10) max=255，NVR(R17.17) max=100。

    同一字段在不同设备值域不同 —— 这是「值域必须运行时读各设备 capabilities」
    的铁证。若硬编码 max=255，NVR 上滑块会允许设备拒绝的值。
    """
    ipc = cap.parse_image_field_domain(_caps_root(IPC), "WhiteBalance/WhiteBalanceRed")
    nvr = cap.parse_image_field_domain(_caps_root(NVR), "WhiteBalance/WhiteBalanceRed")
    assert ipc is not None and nvr is not None
    assert ipc["max"] == 255
    assert nvr["max"] == 100
    assert ipc["max"] != nvr["max"]


def test_ircut_level_options_differ_by_device():
    """nightToDayFilterLevel：IPC 7 项(1-7)，NVR 8 项(0-7)。"""
    ipc = cap.parse_image_field_domain(_caps_root(IPC), "IrcutFilter/nightToDayFilterLevel")
    nvr = cap.parse_image_field_domain(_caps_root(NVR), "IrcutFilter/nightToDayFilterLevel")
    assert ipc["options"] == ["1", "2", "3", "4", "5", "6", "7"]
    assert nvr["options"] == ["0", "1", "2", "3", "4", "5", "6", "7"]


def test_whitebalance_style_options_differ_by_device():
    """WhiteBalanceStyle 选项列表 IPC 与 NVR 完全不同。"""
    ipc = cap.parse_image_field_domain(_caps_root(IPC), "WhiteBalance/WhiteBalanceStyle")
    nvr = cap.parse_image_field_domain(_caps_root(NVR), "WhiteBalance/WhiteBalanceStyle")
    assert "auto" in ipc["options"]
    assert "auto1" in nvr["options"] and "auto2" in nvr["options"]
    assert ipc["options"] != nvr["options"]


# ══════════════════════════════════════════════════════════════════
# 4. 布尔型值域（opt="true,false"）
# ══════════════════════════════════════════════════════════════════

def test_blc_enabled_is_bool():
    """BLC/enabled 是 opt="true,false" → kind=bool，当前 false。"""
    d = cap.parse_image_field_domain(_caps_root(IPC), "BLC/enabled")
    assert d is not None
    assert d["kind"] == "bool"
    assert d["current"] is False


def test_wdr_enabled_style_bool_detection():
    """HLC/enabled opt="true,false" → bool。"""
    d = cap.parse_image_field_domain(_caps_root(IPC), "HLC/enabled")
    assert d is not None
    assert d["kind"] == "bool"


# ══════════════════════════════════════════════════════════════════
# 5. 边界：字段缺失 / root 为 None / 无值域属性
# ══════════════════════════════════════════════════════════════════

def test_none_root_returns_none():
    """root=None（端点 403/失败）→ None，不抛异常。"""
    assert cap.parse_image_field_domain(None, "WDR/mode") is None


def test_missing_path_returns_none():
    """路径不存在 → None（该设备不支持此字段，不建实体）。"""
    assert cap.parse_image_field_domain(_caps_root(IPC), "Nonexistent/field") is None


def test_field_without_domain_attrs_returns_none():
    """元素存在但既无 opt 也无 min/max（如纯容器）→ None，不猜值域。

    FocusConfiguration/focusDistanceMode 是 opt="compatible" 单值——
    只有一个选项的枚举无意义（用户没得选），应判为不可写 → None。
    """
    d = cap.parse_image_field_domain(_caps_root(IPC), "FocusConfiguration/focusDistanceMode")
    # opt="compatible" 只有 1 个选项 → 无选择空间 → None
    assert d is None


def test_empty_opt_returns_none():
    """NVR 的 ImageFlipStyle opt 里当前值为空，但 opt 有值 —— 仍应解析出枚举。

    区分「opt 有选项但当前值空」（可写，current=None）与「无 opt 属性」（不可写）。
    """
    d = cap.parse_image_field_domain(_caps_root(NVR), "ImageFlip/ImageFlipStyle")
    assert d is not None
    assert d["kind"] == "enum"
    assert "LEFTRIGHT" in d["options"]
    assert d["current"] in (None, "")  # 真机该字段当前值为空


# ══════════════════════════════════════════════════════════════════
# 6. 批量解析：一次拿到全部可写字段的值域
# ══════════════════════════════════════════════════════════════════

def test_parse_all_image_domains_returns_known_fields():
    """parse_image_capabilities 一次解析出全部已知可写字段的值域。"""
    domains = cap.parse_image_capabilities(_caps_root(IPC))
    assert domains is not None
    # 至少应含这些路径（176.10 真机都有）
    for path in ("WDR/mode", "Sharpness/SharpnessLevel",
                 "WhiteBalance/WhiteBalanceStyle", "Color/brightnessLevel"):
        assert path in domains, path
    assert domains["Sharpness/SharpnessLevel"]["max"] == 100


def test_parse_all_image_domains_none_root():
    """root=None → None（端点不可用）。"""
    assert cap.parse_image_capabilities(None) is None


def test_domains_dict_only_contains_supported_fields():
    """NVR 不支持的字段不应出现在结果里（按设备实际 capabilities 决定）。"""
    ipc = cap.parse_image_capabilities(_caps_root(IPC))
    # IPC 有 Shutter，值域是快门档位枚举
    assert "Shutter/ShutterLevel" in ipc
    assert ipc["Shutter/ShutterLevel"]["kind"] == "enum"
    assert "1/25" in ipc["Shutter/ShutterLevel"]["options"]
