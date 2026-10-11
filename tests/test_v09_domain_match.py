"""v0.9 批次4：enum 当前值 ↔ 值域 token 的类型归一化匹配。

为什么需要这个纯函数（真机实测，verify_v09_domain_mismatch.py）：

  * 18 处「当前值不在值域内」全部是 int vs str 的比较伪影。
    例：176.10 的 IrcutFilter/nightToDayFilterLevel 当前值是 int 5，
    而 capabilities 声明的 options 是字符串 ['1','2','3','4','5','6']。
    归一化后 18/18 全部命中，0 处残留。

  * 176.18 的 BLC/enabled 是**真实类型冲突**：capabilities 把它声明为
    enum，options=['ture','false']（设备把 true 拼成 ture）；而整块配置
    文档里 <enabled>false</enabled> 被 _typed_value 转成了布尔 False。
    直接比较 False in ['ture','false'] 恒为 False → select 实体的
    current_option 永远匹配不上 options，HA 会显示为空或报错。

所以 select 实体不能拿解析后的值直接比，必须先归一化再匹配。
写入时仍发原始 token（'ture'/'false'），与显示层的中文映射分离。

纯函数，无网络。
"""

from __future__ import annotations

import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import tests.conftest  # noqa: F401  installs the HA stubs

from custom_components.hikvision_isapi_performance import capabilities as cap

FIX = Path(__file__).resolve().parent / "fixtures_v09"


def _root(host: str, code: str) -> ET.Element:
    files = sorted(FIX.glob(f"{host.replace('.', '_')}__{code}__*.xml"))
    assert files, f"missing fixture {host} {code}"
    return ET.fromstring(
        cap._strip_xmlns(files[0].read_text(encoding="utf-8", errors="replace"))
    )


# ── 1. 归一化本身 ─────────────────────────────────────────────────


def test_normalize_bool_to_wire_spelling():
    """布尔必须归一化成 'true'/'false'，不能是 'True'/'False'。

    设备用小写；Python 的 str(False) 是 'False'，直接比会失败。
    """
    assert cap.normalize_token(False) == "false"
    assert cap.normalize_token(True) == "true"


def test_normalize_bool_before_int():
    """isinstance(True, int) 为真，顺序错了会得到 '1'/'0'。"""
    assert cap.normalize_token(True) != "1"
    assert cap.normalize_token(False) != "0"


def test_normalize_numbers_strip_trailing_zeros():
    """160 与 '160'、160.0 都要归一化成同一串。"""
    assert cap.normalize_token(160) == "160"
    assert cap.normalize_token("160") == "160"
    assert cap.normalize_token(160.0) == "160"


def test_normalize_strips_whitespace():
    assert cap.normalize_token("  close  ") == "close"
    assert cap.normalize_token("\n1/25\n") == "1/25"


def test_normalize_none_and_empty():
    assert cap.normalize_token(None) == ""
    assert cap.normalize_token("") == ""


def test_normalize_preserves_case_of_real_tokens():
    """不得统一大小写：真机同时存在 'close'（WDR/mode）与
    'CLOSE'（BLC/BLCMode），它们是不同设备的不同 token，
    统一大小写会让写回发出设备不认的值。"""
    assert cap.normalize_token("close") == "close"
    assert cap.normalize_token("CLOSE") == "CLOSE"
    assert cap.normalize_token("Region") == "Region"


# ── 2. 匹配：int 当前值 vs str 值域（18 处伪影的根因）───────────


def test_match_int_current_against_str_options():
    assert cap.match_option_token(5, ["1", "2", "3", "4", "5", "6"]) == "5"
    assert cap.match_option_token(160, ["160", "200", "240"]) == "160"
    assert cap.match_option_token(600, ["10", "30", "600"]) == "600"


def test_match_str_current_against_str_options():
    assert cap.match_option_token("close", ["close", "open"]) == "close"
    assert cap.match_option_token("1/25", ["1/25", "1/50"]) == "1/25"


def test_match_returns_none_when_absent():
    assert cap.match_option_token(99, ["1", "2", "3"]) is None
    assert cap.match_option_token(None, ["close", "open"]) is None
    assert cap.match_option_token("", ["close", "open"]) is None


def test_match_empty_options():
    assert cap.match_option_token("x", []) is None


def test_match_bool_current_against_spelled_options():
    """176.18 BLC/enabled 的真实情形：当前值是布尔，options 是字符串。"""
    assert cap.match_option_token(False, ["ture", "false"]) == "false"
    assert cap.match_option_token(True, ["ture", "false"]) is None  # 设备拼的是 ture
    assert cap.match_option_token("ture", ["ture", "false"]) == "ture"


def test_match_bool_string_current():
    """当前值也可能是字符串 'true'/'false'（未被 _typed_value 转换时）。"""
    assert cap.match_option_token("true", ["true", "false"]) == "true"
    assert cap.match_option_token("false", ["true", "false"]) == "false"


# ── 3. 用真机 fixture 证明 18 处伪影全部可解 ─────────────────────


def test_all_fleet_enum_currents_match_their_options():
    """11 台设备、所有 enum 字段：归一化后当前值必须命中自己的值域。

    这条是上一轮核实的回归保护：先前报的 18 处「越界」在归一化后
    全部命中。若将来有人把匹配改回裸比较，这里会立刻失败。
    """
    hosts = sorted(
        {f.name.split("__")[0] for f in FIX.glob("*__I_imgcaps__*.xml")}
    )
    assert len(hosts) == 11
    checked = 0
    unmatched = []
    for h in hosts:
        domains = cap.parse_image_capabilities(_root(h, "I_imgcaps")) or {}
        values = cap.parse_image_channel(_root(h, "H_img")) or {}
        for path, d in domains.items():
            if d["kind"] != "enum":
                continue
            current = values.get(path)
            if current is None:
                continue  # 设备未选择，属正常（6 处）
            checked += 1
            if cap.match_option_token(current, d["options"]) is None:
                unmatched.append((h, path, current, d["options"]))
    assert checked >= 40, f"覆盖过少，只检查了 {checked} 个字段"
    assert not unmatched, f"归一化后仍不匹配: {unmatched}"


def test_blc_typo_field_matches_on_the_affected_device():
    """176.18 的 BLC/enabled：布尔 False 必须匹配到 'false' token。"""
    domains = cap.parse_image_capabilities(_root("10.18.176.18", "I_imgcaps"))
    values = cap.parse_image_channel(_root("10.18.176.18", "H_img"))
    d = domains["BLC/enabled"]
    assert d["kind"] == "enum"
    assert d["options"] == ["ture", "false"]
    current = values["BLC/enabled"]
    assert current is False
    token = cap.match_option_token(current, d["options"])
    assert token == "false"


def test_blc_typo_field_writes_back_verbatim():
    """匹配到 token 后写回，必须原样发 'false'/'ture'，不是布尔。"""
    files = sorted(FIX.glob("10_18_176_18__H_img__*.xml"))
    raw = files[0].read_text(encoding="utf-8", errors="replace")
    body = cap.build_image_channel_body(raw, "BLC/enabled", "ture")
    assert "<enabled>ture</enabled>" in body.replace("\n", "").replace(" ", "")
    parsed = cap.parse_image_channel(ET.fromstring(body))
    # 解析回来仍是布尔（_typed_value 不认识 'ture'，保持字符串）
    assert parsed["BLC/enabled"] == "ture"


# ── 4. range 越界：设备自相矛盾时的处理 ──────────────────────────


def test_range_domain_widened_to_include_current():
    """176.18 的 Gain/GainLevel：capabilities 声明 0..15，配置里却是 60。

    设备自己的值域与配置矛盾。若照声明建 0..15 的滑块，HA 会拿到一个
    越界的 native_value（60），渲染与写入都不可预期。
    effective_range 必须把当前值纳入，返回 0..60。
    """
    domains = cap.parse_image_capabilities(_root("10.18.176.18", "I_imgcaps"))
    d = domains["Gain/GainLevel"]
    assert d["kind"] == "range"
    assert d["min"] == 0 and d["max"] == 15
    assert d["current"] == 60
    lo, hi = cap.effective_range(d, current=60)
    assert (lo, hi) == (0, 60)


def test_range_domain_unchanged_when_current_inside():
    """正常情况（当前值在值域内）不得扩大范围。"""
    domains = cap.parse_image_capabilities(_root("10.18.176.10", "I_imgcaps"))
    d = domains["Color/brightnessLevel"]
    assert d["kind"] == "range"
    lo, hi = cap.effective_range(d, current=50)
    assert (lo, hi) == (d["min"], d["max"])


def test_range_domain_unchanged_when_current_none():
    domains = cap.parse_image_capabilities(_root("10.18.176.10", "I_imgcaps"))
    d = domains["Sharpness/SharpnessLevel"]
    lo, hi = cap.effective_range(d, current=None)
    assert (lo, hi) == (d["min"], d["max"])


def test_range_domain_widened_downward_too():
    """当前值低于下限时同样纳入（不只处理超限一侧）。"""
    d = {"kind": "range", "min": 10, "max": 20, "current": None}
    lo, hi = cap.effective_range(d, current=3)
    assert (lo, hi) == (3, 20)


def test_range_domain_uses_declared_current_when_arg_omitted():
    """不传 current 时回落到值域自带的 current 字段。"""
    domains = cap.parse_image_capabilities(_root("10.18.176.18", "I_imgcaps"))
    d = domains["Gain/GainLimit"]
    assert d["current"] == 100
    assert cap.effective_range(d) == (0, 100)


def test_effective_range_on_non_range_domain_returns_none():
    """bool/enum 域没有数值范围，返回 None 让调用方跳过 number 实体。"""
    assert cap.effective_range({"kind": "bool", "current": True}) is None
    assert cap.effective_range({"kind": "enum", "options": ["a"]}) is None
    assert cap.effective_range({}) is None


def test_fleet_range_domains_are_sane_apart_from_gain():
    """除 176.18 的 Gain 两项外，全体设备 range 当前值都在声明值域内。

    把「设备自相矛盾」的范围钉住：只有这 2 处，将来若出现新的越界，
    这条会失败并要求确认是设备问题还是解析问题。
    """
    hosts = sorted(
        {f.name.split("__")[0] for f in FIX.glob("*__I_imgcaps__*.xml")}
    )
    out_of_range = []
    for h in hosts:
        domains = cap.parse_image_capabilities(_root(h, "I_imgcaps")) or {}
        values = cap.parse_image_channel(_root(h, "H_img")) or {}
        for path, d in domains.items():
            if d["kind"] != "range":
                continue
            cur = values.get(path)
            if cur is None:
                continue
            if not (d["min"] <= cur <= d["max"]):
                out_of_range.append((h, path, cur, d["min"], d["max"]))
    assert out_of_range == [
        ("10_18_176_18", "Gain/GainLevel", 60, 0, 15),
        ("10_18_176_18", "Gain/GainLimit", 100, 0, 15),
    ]
