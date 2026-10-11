"""v0.9 批次4：图像控件的分派层（kind → 平台）与实体构建。

设计依据（真机实测，analyze_v09_image_entity_count.py / verify_v09_select_safety.py）：
  * 11 台设备共 296 个可写域：bool 48 → switch，enum 116 → select，range 132 → number
  * 分层：221 个 core（≥6 台支持，默认启用）、75 个 extra（默认禁用但已注册）
  * 单台最多 40 个（176.18），最少 11 个（NVR 176.64）
  * BLC/enabled 的 kind 跨设备不一致（9 台 bool、1 台 enum）→ 必须运行时按
    domain.kind 分派，不能用静态表决定平台

为什么三个平台要共用一个分派器：
  switch/select/number 各自都要「遍历已探测通道 × 遍历 domains × 按 kind 筛选 ×
  按分层决定默认启用」，四处重复必然漂移（比如某个平台忘了处理 kind 不一致）。
  image_entities.iter_image_controls() 是唯一事实来源。

⚠️ 全部离线，写路径用假客户端，绝不向真机下发 PUT。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import tests.conftest  # noqa: F401  installs the HA stubs

from custom_components.hikvision_isapi_performance import (  # noqa: E402
    capabilities as cap,
)
from custom_components.hikvision_isapi_performance import (  # noqa: E402
    image_entities as ie,
)
from custom_components.hikvision_isapi_performance.const import (  # noqa: E402
    ISAPI_IMAGE_CHANNELS,
    ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS,
)
from custom_components.hikvision_isapi_performance.isapi_client import (  # noqa: E402
    ISAPIError,
)

FIX = Path(__file__).resolve().parent / "fixtures_v09"

IPC = "10.18.176.10"
WIDEST = "10.18.176.18"   # 40 个域，最多
NVR = "10.18.176.64"      # 11 个域，最少
TYPO_HOST = "10.18.176.18"  # BLC/enabled 是 enum('ture'|'false')


def _raw(host: str, code: str) -> str:
    files = sorted(FIX.glob(f"{host.replace('.', '_')}__{code}__*.xml"))
    assert files, f"missing fixture {host} {code}"
    return files[0].read_text(encoding="utf-8", errors="replace")


def _parsed_pair(host: str) -> dict[str, Any]:
    """构造与 coordinator 探测结果同构的缓存条目。"""
    return {
        "values": cap.parse_image_channel(
            ET.fromstring(cap._strip_xmlns(_raw(host, "H_img")))
        ),
        "domains": cap.parse_image_capabilities(
            ET.fromstring(cap._strip_xmlns(_raw(host, "I_imgcaps")))
        ),
        "_raw_xml": _raw(host, "H_img"),
    }


class _Coord:
    """假 coordinator：只提供实体层用到的接口。"""

    def __init__(self, image_config=None, audio_config=None, client=None):
        self.image_config = image_config or {}
        self.audio_config = audio_config or {}
        self.channels: list = [{"id": "1", "name": "摄像机01"}]
        self.data = None
        self._host = IPC
        self._port = 80
        self._username = "admin"
        self._password = "pw"
        self._verify_ssl = False
        self._use_https = False
        self._listeners: list = []
        self.img_refresh: list[str | None] = []
        self.audio_refresh = 0

    # coordinator 批次4访问器
    def image_channel_entry(self, channel_id):
        return self.image_config.get(str(channel_id))

    def image_field_domain(self, channel_id, path):
        e = self.image_config.get(str(channel_id))
        return None if e is None else (e.get("domains") or {}).get(path)

    def image_field_value(self, channel_id, path):
        e = self.image_config.get(str(channel_id))
        if e is None:
            return None
        return (e.get("values") or {}).get(path)

    def image_config_raw(self, channel_id):
        e = self.image_config.get(str(channel_id))
        return "" if e is None else e.get("_raw_xml", "")

    def two_way_audio_channels(self):
        p = self.audio_config.get("parsed")
        return list(p) if isinstance(p, list) else []

    def two_way_audio_raw(self):
        return self.audio_config.get("_raw_xml", "")

    async def async_refresh_image_config(self, channel_id=None):
        self.img_refresh.append(channel_id)

    async def async_refresh_two_way_audio(self):
        self.audio_refresh += 1

    def async_add_listener(self, listener):
        self._listeners.append(listener)
        return lambda: None


class _FakeClient:
    def __init__(self, *a: Any, fail: bool = False, **kw: Any):
        self.puts: list[tuple[str, str]] = []
        self._fail = fail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def put_xml(self, path: str, body: str):
        self.puts.append((path, body))
        if self._fail:
            raise ISAPIError("403", status_code=403)
        return ET.fromstring(
            "<ResponseStatus><statusCode>1</statusCode></ResponseStatus>"
        )


def _entry():
    e = type("E", (), {})()
    e.entry_id = "img_entry"
    e.data = {"host": IPC}
    e.options = {}
    return e


# ── 1. 分派器：kind → 平台 ────────────────────────────────────────


def test_dispatch_splits_296_controls_by_kind():
    """11 台合计 296 个可写域：bool 48 / enum 116 / range 132。

    340 是加门控前的旧计数。image_entities.iter_image_controls 的门控要求
    域路径必须实际存在于该通道的 config 文档中，剔除了 44 个
    capabilities 声称可写、但 config 里根本没有该路径的控件——建出来
    就是永久 unknown，正是本次扩展要消除的症状。296 = 340 - 44，
    bool 类不受影响（48 不变）。数字经独立遍历原始 XML 交叉核对。
    """
    hosts = sorted({f.name.split("__")[0] for f in FIX.glob("*__I_imgcaps__*.xml")})
    counts = {"bool": 0, "enum": 0, "range": 0}
    for h in hosts:
        pair = _parsed_pair(h)
        c = _Coord(image_config={"1": pair})
        for kind in counts:
            counts[kind] += len(list(ie.iter_image_controls(c, "1", kind)))
    assert counts == {"bool": 48, "enum": 116, "range": 132}
    assert sum(counts.values()) == 296


def test_dispatch_single_device_counts():
    """单台：176.18 最多（36），NVR 176.64 最少（4）。

    旧值 40/11 是加门控前的计数。176.64 是门控价值的直接证据：它的
    capabilities 声称 11 个可写域，但挂载通道的 config 只带 Color 块
    （4 个路径），其余 7 个建出来必然永久 unknown。
    """
    c = _Coord(image_config={"1": _parsed_pair(WIDEST)})
    total = sum(
        len(list(ie.iter_image_controls(c, "1", k)))
        for k in ("bool", "enum", "range")
    )
    assert total == 36

    c2 = _Coord(image_config={"1": _parsed_pair(NVR)})
    total2 = sum(
        len(list(ie.iter_image_controls(c2, "1", k)))
        for k in ("bool", "enum", "range")
    )
    assert total2 == 4


def test_dispatch_blc_kind_differs_by_device():
    """BLC/enabled 在 9 台是 bool、176.18 是 enum → 同一 path 分派到不同平台。

    这是必须运行时按 kind 分派的直接证据：静态表决定不了。
    """
    c_normal = _Coord(image_config={"1": _parsed_pair(IPC)})
    normal = {p for _, p, _, _ in ie.iter_image_controls(c_normal, "1", "bool")}
    assert "BLC/enabled" in normal

    c_typo = _Coord(image_config={"1": _parsed_pair(TYPO_HOST)})
    typo_bool = {p for _, p, _, _ in ie.iter_image_controls(c_typo, "1", "bool")}
    typo_enum = {p for _, p, _, _ in ie.iter_image_controls(c_typo, "1", "enum")}
    assert "BLC/enabled" not in typo_bool
    assert "BLC/enabled" in typo_enum


def test_dispatch_yields_path_domain_and_core_flag():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    items = list(ie.iter_image_controls(c, "1", "range"))
    assert items
    for channel_id, path, domain, core in items:
        assert channel_id == "1"
        assert domain["kind"] == "range"
        assert isinstance(core, bool)
        assert path


def test_dispatch_core_flag_matches_spec_tier():
    from custom_components.hikvision_isapi_performance import image_fields as spec

    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    for kind in ("bool", "enum", "range"):
        for _, path, _d, core in ie.iter_image_controls(c, "1", kind):
            assert core is spec.is_core_image_field(path), f"{kind} {path}"


def test_dispatch_tier_counts_match_fleet():
    """221 core / 75 extra（实测分层数，合计 296）。

    旧值 257/83 是加门控前的计数。门控剔除的 44 个控件按 core/extra 分摊后，
    core 减 36、extra 减 8。数字经独立遍历原始 XML 交叉核对。
    """
    hosts = sorted({f.name.split("__")[0] for f in FIX.glob("*__I_imgcaps__*.xml")})
    core = extra = 0
    for h in hosts:
        c = _Coord(image_config={"1": _parsed_pair(h)})
        for kind in ("bool", "enum", "range"):
            for _cid, _p, _d, is_core in ie.iter_image_controls(c, "1", kind):
                if is_core:
                    core += 1
                else:
                    extra += 1
    assert core == 221, f"core 数变化: {core}"
    assert extra == 75, f"extra 数变化: {extra}"


def test_dispatch_no_probe_yields_nothing():
    """探测未完成（缓存空）→ 零控件。平台 setup 时就是这个状态。"""
    c = _Coord()
    for kind in ("bool", "enum", "range"):
        assert list(ie.iter_image_controls(c, "1", kind)) == []


def test_dispatch_unknown_kind_yields_nothing():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    assert list(ie.iter_image_controls(c, "1", "nonexistent")) == []


def test_dispatch_skips_channel_with_no_documents():
    c = _Coord(image_config={"1": {"values": {}, "domains": {}, "_raw_xml": ""}})
    for kind in ("bool", "enum", "range"):
        assert list(ie.iter_image_controls(c, "1", kind)) == []


def test_dispatch_multiple_channels():
    """多通道设备逐通道分派，channel_id 必须带出来。"""
    c = _Coord(image_config={
        "1": _parsed_pair(IPC),
        "2": _parsed_pair(NVR),
    })
    cids = {cid for cid, _p, _d, _c
            in ie.iter_image_controls(c, "1", "range")} | {
        cid for cid, _p, _d, _c
        in ie.iter_image_controls(c, "2", "range")}
    assert cids == {"1", "2"}


# ── 2. 图像 number 实体（range）───────────────────────────────────


def _numbers(c, entry=None):
    from custom_components.hikvision_isapi_performance import number as number_mod
    return number_mod._build_image_entities(c, entry or _entry())


def test_number_entity_reads_current_value():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    ents = _numbers(c)
    by_path = {e._path: e for e in ents}
    assert by_path["Sharpness/SharpnessLevel"].native_value == 50
    assert by_path["Color/brightnessLevel"].native_value == 50


def test_number_entity_uses_device_domain_not_hardcoded():
    """值域必须来自设备的 capabilities：IPC 白平衡 0..255。"""
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    by_path = {e._path: e for e in _numbers(c)}
    wb = by_path["WhiteBalance/WhiteBalanceRed"]
    assert wb.native_min_value == 0
    assert wb.native_max_value == 255


def test_number_entity_domain_differs_on_nvr():
    """NVR 176.64 的同一字段值域不同（批次2 实测 max=100）。"""
    c_ipc = _Coord(image_config={"1": _parsed_pair(IPC)})
    c_nvr = _Coord(image_config={"1": _parsed_pair(NVR)})
    ipc = {e._path: e for e in _numbers(c_ipc)}
    nvr = {e._path: e for e in _numbers(c_nvr)}
    # NVR 只有 Color 三项是 range
    assert "Color/brightnessLevel" in nvr
    assert ipc["Color/brightnessLevel"].native_max_value == 100
    assert nvr["Color/brightnessLevel"].native_max_value == 100


def test_number_entity_widens_range_for_contradictory_device():
    """176.18 的 Gain：声明 0..15 但当前 60 → 滑块必须能显示 60。"""
    c = _Coord(image_config={"1": _parsed_pair(TYPO_HOST)})
    by_path = {e._path: e for e in _numbers(c)}
    gain = by_path["Gain/GainLevel"]
    assert gain.native_value == 60
    assert gain.native_min_value == 0
    assert gain.native_max_value == 60


def test_number_entity_labels_are_chinese():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    labels = {e._path: e.name for e in _numbers(c)}
    # 标签必须带通道名前缀：NVR 可有 13 个通道、每通道最多 40 个图像控件，
    # 没有前缀就会出现 13 个都叫"亮度"的实体，无法区分。
    assert labels["Color/brightnessLevel"] == "摄像机01 亮度"
    assert labels["Sharpness/SharpnessLevel"] == "摄像机01 锐度"


def test_number_entity_extra_tier_disabled_by_default():
    """37 个长尾域的实体要注册但默认禁用，不占设备页。"""
    from custom_components.hikvision_isapi_performance import image_fields as spec

    c = _Coord(image_config={"1": _parsed_pair(WIDEST)})
    ents = _numbers(c)
    core = [e for e in ents if spec.is_core_image_field(e._path)]
    extra = [e for e in ents if not spec.is_core_image_field(e._path)]
    assert core and extra
    assert all(e._attr_entity_registry_enabled_default for e in core)
    assert all(not e._attr_entity_registry_enabled_default for e in extra)


def test_number_entity_unique_ids_distinct():
    c = _Coord(image_config={"1": _parsed_pair(WIDEST)})
    ids = [e.unique_id for e in _numbers(c)]
    assert len(set(ids)) == len(ids)
    assert len(ids) >= 10


def test_number_entity_multi_instance_has_no_translation_key():
    """多实例实体共享 translation_key 会让真机 HA 显示同名（v0.8 教训）。"""
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    for e in _numbers(c):
        assert getattr(e, "translation_key", None) is None


def test_number_entity_is_config_category():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    for e in _numbers(c):
        assert e.entity_category == "config"


@pytest.mark.asyncio
async def test_number_entity_writes_only_target_field(monkeypatch):
    from custom_components.hikvision_isapi_performance import number as number_mod

    client = _FakeClient()
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    e = {x._path: x for x in _numbers(c)}["Sharpness/SharpnessLevel"]
    await e.async_set_native_value(88)

    assert len(client.puts) == 1
    path, body = client.puts[0]
    assert path == ISAPI_IMAGE_CHANNELS.format(id="1")
    img = cap.parse_image_channel(ET.fromstring(body))
    assert img["Sharpness/SharpnessLevel"] == 88
    # 其余 30+ 字段保留
    assert img["WhiteBalance/WhiteBalanceRed"] == 50
    assert img["WDR/mode"] == "close"
    assert img["Gain/GainLevel"] == 0


@pytest.mark.asyncio
async def test_number_entity_refreshes_after_write(monkeypatch):
    from custom_components.hikvision_isapi_performance import number as number_mod

    client = _FakeClient()
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    e = {x._path: x for x in _numbers(c)}["Color/brightnessLevel"]
    await e.async_set_native_value(70)
    assert c.img_refresh == ["1"]
    assert e._ha_state_writes >= 1


@pytest.mark.asyncio
async def test_number_entity_rejects_out_of_range(monkeypatch):
    from custom_components.hikvision_isapi_performance import number as number_mod

    client = _FakeClient()
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    e = {x._path: x for x in _numbers(c)}["Sharpness/SharpnessLevel"]
    await e.async_set_native_value(999)   # 值域 0..100
    assert client.puts == []
    assert e.native_value == 50


@pytest.mark.asyncio
async def test_number_entity_put_failure_keeps_old_value(monkeypatch):
    from custom_components.hikvision_isapi_performance import number as number_mod

    client = _FakeClient(fail=True)
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    e = {x._path: x for x in _numbers(c)}["Sharpness/SharpnessLevel"]
    await e.async_set_native_value(88)
    assert e.native_value == 50
    assert c.img_refresh == []


def test_number_entity_none_when_unprobed():
    assert _numbers(_Coord()) == []


# ── 3. 图像 select 实体（enum）────────────────────────────────────


def _selects(c, entry=None):
    from custom_components.hikvision_isapi_performance import select as select_mod
    return select_mod._build_image_entities(c, entry or _entry())


def test_select_entity_options_are_chinese_labels():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    by_path = {e._path: e for e in _selects(c)}
    wdr = by_path["WDR/mode"]
    assert wdr.options == ["关闭", "开启", "自动"]


def test_select_entity_current_option_is_label_not_token():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    by_path = {e._path: e for e in _selects(c)}
    assert by_path["WDR/mode"].current_option == "关闭"


def test_select_entity_current_option_always_in_options():
    """HA 要求 current_option ∈ options，否则实体渲染异常。

    18 处 int/str 类型伪影与 176.18 的布尔冲突都必须被归一化解决。
    """
    hosts = sorted({f.name.split("__")[0] for f in FIX.glob("*__I_imgcaps__*.xml")})
    checked = 0
    for h in hosts:
        c = _Coord(image_config={"1": _parsed_pair(h)})
        for e in _selects(c):
            cur = e.current_option
            if cur is None:
                continue
            checked += 1
            assert cur in e.options, f"{h} {e._path}: {cur!r} 不在 {e.options}"
    assert checked >= 30, f"覆盖过少: {checked}"


def test_select_entity_blc_typo_displays_correct_word():
    """176.18 的 BLC/enabled：界面显示"开启/关闭"，不显示 'ture'。"""
    c = _Coord(image_config={"1": _parsed_pair(TYPO_HOST)})
    by_path = {e._path: e for e in _selects(c)}
    blc = by_path["BLC/enabled"]
    assert blc.options == ["开启", "关闭"]
    assert "ture" not in blc.options
    assert blc.current_option == "关闭"


@pytest.mark.asyncio
async def test_select_entity_writes_back_device_spelling(monkeypatch):
    """选"开启"必须写回设备认的 'ture'，不是 'true'。"""
    from custom_components.hikvision_isapi_performance import select as select_mod

    client = _FakeClient()
    monkeypatch.setattr(select_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(image_config={"1": _parsed_pair(TYPO_HOST)})
    e = {x._path: x for x in _selects(c)}["BLC/enabled"]
    await e.async_select_option("开启")
    assert "ture" in client.puts[0][1]


@pytest.mark.asyncio
async def test_select_entity_rejects_unknown_option(monkeypatch):
    from custom_components.hikvision_isapi_performance import select as select_mod

    client = _FakeClient()
    monkeypatch.setattr(select_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    e = {x._path: x for x in _selects(c)}["WDR/mode"]
    await e.async_select_option("不存在的选项")
    assert client.puts == []
    assert e.current_option == "关闭"


def test_select_entity_labels_from_real_tokens():
    """白平衡模式：真机 13 个 token 全部要有中文标签，不能显示原始英文。"""
    c = _Coord(image_config={"1": _parsed_pair("10.18.176.13")})
    by_path = {e._path: e for e in _selects(c)}
    wb = by_path["WhiteBalance/WhiteBalanceStyle"]
    assert len(wb.options) == 8
    for opt in wb.options:
        assert not opt.isascii(), f"未翻译的 token: {opt}"


def test_select_entity_shutter_speeds_not_translated():
    """快门速度本身可读，不得强行翻译。"""
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    by_path = {e._path: e for e in _selects(c)}
    sh = by_path["Shutter/ShutterLevel"]
    assert "1/25" in sh.options
    assert sh.current_option == "1/25"


def test_select_entity_none_when_unprobed():
    assert _selects(_Coord()) == []


def test_select_entity_multi_instance_no_translation_key():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    for e in _selects(c):
        assert getattr(e, "translation_key", None) is None
        assert e.entity_category == "config"


@pytest.mark.asyncio
async def test_select_entity_writes_only_target_field(monkeypatch):
    from custom_components.hikvision_isapi_performance import select as select_mod

    client = _FakeClient()
    monkeypatch.setattr(select_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    e = {x._path: x for x in _selects(c)}["WDR/mode"]
    await e.async_select_option("开启")
    img = cap.parse_image_channel(ET.fromstring(client.puts[0][1]))
    assert img["WDR/mode"] == "open"
    # 同名 <mode> 的其他块不受影响
    assert img["NoiseReduce/mode"] == "general"
    assert img["Dehaze/DehazeMode"] == "close"
    assert img["CaptureMode/mode"] == "close"


# ── 4. 图像 switch 实体（bool）────────────────────────────────────


def _switches(c, entry=None):
    from custom_components.hikvision_isapi_performance import switch as switch_mod
    return switch_mod._build_image_entities(c, entry or _entry())


def test_switch_entity_reads_current_bool():
    """176.10 真机声明的 6 个 bool 域（verify_v09_bool_domains.py 核实）。"""
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    by_path = {e._path: e for e in _switches(c)}
    assert set(by_path) == {
        "BLC/enabled",
        "DSS/enabled",
        "EIS/enabled",
        "Exposure/OverexposeSuppress/enabled",
        "HLC/enabled",
        "ImageFreeze/enabled",
    }
    assert by_path["BLC/enabled"].is_on is False
    assert by_path["DSS/enabled"].is_on is True   # 唯一的 True


def test_switch_entity_not_built_for_unadvertised_field():
    """配置文档里有值，但 capabilities 未声明 → 不建控件。

    PTZ/enabled 在 176.10 和 176.18 的配置文档里都是
    <PTZ><enabled>true</enabled></PTZ>，但 capabilities 里的 <PTZ><enabled>
    没有 opt= 属性，设备没把它声明为可写域。

    这正是批次2「按设备声明的值域建控件」的目的：为未声明的字段建控件，
    写入会被设备拒绝，而实体看起来完全正常——最难排查的一类缺陷。
    """
    for host in (IPC, TYPO_HOST):
        c = _Coord(image_config={"1": _parsed_pair(host)})
        assert c.image_field_value("1", "PTZ/enabled") is True
        assert c.image_field_domain("1", "PTZ/enabled") is None
        paths = {e._path for e in _switches(c)}
        assert "PTZ/enabled" not in paths, host


def test_switch_entity_names():
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    labels = {e._path: e.name for e in _switches(c)}
    assert "背光补偿" in labels["BLC/enabled"]
    assert "摄像机01" in labels["BLC/enabled"]


@pytest.mark.asyncio
async def test_switch_entity_writes_only_target_field(monkeypatch):
    from custom_components.hikvision_isapi_performance import switch as switch_mod

    client = _FakeClient()
    monkeypatch.setattr(switch_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(image_config={"1": _parsed_pair(IPC)})
    e = {x._path: x for x in _switches(c)}["BLC/enabled"]
    await e.async_turn_on()
    img = cap.parse_image_channel(ET.fromstring(client.puts[0][1]))
    assert img["BLC/enabled"] is True
    assert img["EIS/enabled"] is False   # 其他 bool 不受影响
    assert img["PTZ/enabled"] is True


def test_switch_entity_excludes_blc_on_typo_device():
    """176.18 的 BLC/enabled 是 enum → 不该出现在 switch 里。"""
    c = _Coord(image_config={"1": _parsed_pair(TYPO_HOST)})
    paths = {e._path for e in _switches(c)}
    assert "BLC/enabled" not in paths


def test_switch_entity_none_when_unprobed():
    assert _switches(_Coord()) == []


# ── 5. 双向语音实体（12/12）───────────────────────────────────────


def _audio_switches(c, entry=None):
    from custom_components.hikvision_isapi_performance import switch as switch_mod
    return switch_mod._build_audio_entities(c, entry or _entry())


def _audio_numbers(c, entry=None):
    from custom_components.hikvision_isapi_performance import number as number_mod
    return number_mod._build_audio_entities(c, entry or _entry())


def _audio_coord(host=IPC):
    return _Coord(audio_config={
        "parsed": cap.parse_two_way_audio(
            ET.fromstring(cap._strip_xmlns(_raw(host, "J_audio")))
        ),
        "_raw_xml": _raw(host, "J_audio"),
    })


def test_audio_switch_on_ipc():
    c = _audio_coord()
    ents = _audio_switches(c)
    assert len(ents) == 1
    assert ents[0].is_on is False
    assert "对讲" in ents[0].name or "语音" in ents[0].name


def test_audio_switches_on_recorder_two_channels():
    """176.64 有 2 个通道 → 2 个开关。"""
    c = _audio_coord("10.18.176.64")
    assert len(_audio_switches(c)) == 2


def test_audio_switches_three_channel_device():
    c = _audio_coord("192.168.10.17")
    assert len(_audio_switches(c)) == 3


def test_audio_numbers_only_where_volume_exists():
    """IPC 有音量 → 建滑块；录像机没有 → 不建（否则永久 unknown）。"""
    c = _audio_coord()
    nums = _audio_numbers(c)
    labels = {e.name for e in nums}
    assert len(nums) == 2
    assert any("喇叭" in x for x in labels)
    assert any("麦克风" in x for x in labels)


def test_audio_numbers_absent_on_recorder():
    c = _audio_coord("10.18.176.64")
    assert _audio_numbers(c) == []


def test_audio_microphone_slider_only_on_four_devices():
    """microphoneVolume 仅 4/12 台有 → 逐字段门控。"""
    with_mic = []
    for f in sorted(FIX.glob("*__J_audio__*.xml")):
        host = f.name.split("__")[0].replace("_", ".")
        c = _audio_coord(host)
        names = {e.name for e in _audio_numbers(c)}
        if any("麦克风" in n for n in names):
            with_mic.append(host)
    assert len(with_mic) == 4, with_mic


def test_audio_number_domain_is_0_100():
    c = _audio_coord()
    for e in _audio_numbers(c):
        assert e.native_min_value == 0
        assert e.native_max_value == 100


def test_audio_number_reads_real_values():
    c = _audio_coord()
    by_name = {e.name: e for e in _audio_numbers(c)}
    speaker = next(v for k, v in by_name.items() if "喇叭" in k)
    mic = next(v for k, v in by_name.items() if "麦克风" in k)
    assert speaker.native_value == 50
    assert mic.native_value == 100


@pytest.mark.asyncio
async def test_audio_switch_write_toggles_only_enabled(monkeypatch):
    from custom_components.hikvision_isapi_performance import switch as switch_mod

    client = _FakeClient()
    monkeypatch.setattr(switch_mod, "ISAPIClient", lambda **kw: client)
    c = _audio_coord()
    await _audio_switches(c)[0].async_turn_on()
    path, body = client.puts[0]
    assert path == ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS
    parsed = cap.parse_two_way_audio(ET.fromstring(body))
    assert parsed[0]["enabled"] is True
    assert parsed[0]["speaker_volume"] == 50  # 音量保留


@pytest.mark.asyncio
async def test_audio_number_write_keeps_microphone(monkeypatch):
    from custom_components.hikvision_isapi_performance import number as number_mod

    client = _FakeClient()
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _audio_coord()
    speaker = next(
        e for e in _audio_numbers(c) if "喇叭" in e.name
    )
    await speaker.async_set_native_value(75)
    parsed = cap.parse_two_way_audio(ET.fromstring(client.puts[0][1]))
    assert parsed[0]["speaker_volume"] == 75
    assert parsed[0]["microphone_volume"] == 100  # 未被抹掉
    assert parsed[0]["compression_type"] == "G.711alaw"


@pytest.mark.asyncio
async def test_audio_number_rejects_out_of_range(monkeypatch):
    from custom_components.hikvision_isapi_performance import number as number_mod

    client = _FakeClient()
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _audio_coord()
    speaker = next(e for e in _audio_numbers(c) if "喇叭" in e.name)
    await speaker.async_set_native_value(150)
    assert client.puts == []


def test_audio_entities_none_when_unprobed():
    assert _audio_switches(_Coord()) == []
    assert _audio_numbers(_Coord()) == []


def test_audio_multi_channel_names_are_distinct():
    """3 通道设备的实体名必须能区分，否则 HA 里三个同名开关。"""
    c = _audio_coord("192.168.10.17")
    ents = _audio_switches(c)
    names = [e.name for e in ents]
    assert len(set(names)) == 3
    ids = [e.unique_id for e in ents]
    assert len(set(ids)) == 3
