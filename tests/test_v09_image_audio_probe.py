"""v0.9 批次4：coordinator 的图像配置与双向语音探测层。

覆盖 ``async_probe_image_config`` / ``_probe_image_channel`` /
``async_refresh_image_config`` / ``image_channel_entry`` /
``image_field_domain`` / ``image_field_value`` / ``image_config_raw`` /
``async_probe_two_way_audio`` / ``async_refresh_two_way_audio`` /
``two_way_audio_channels`` / ``two_way_audio_raw``。

设计约束（与 motion / network 同源的 probe-once 模式）：
  * 不进 30 秒轮询：图像是逐通道两个文档，13 通道 NVR 每周期会多 26 次请求。
  * **配对门控**：config（当前值）与 capabilities（允许值域）必须都成功才缓存。
    只有 config → 控件会提供设备拒绝的值域；只有 capabilities → 不知道当前值。
    半个配对无法驱动任何控件，所以一律不缓存。
  * 双向语音 12/12 可用，但字段分三层（见 test_v09_image_audio.py 的矩阵），
    缓存解析结果让平台按通道+字段双维度门控。

⚠️ 全部离线：假客户端绝不联网，绝不下发写请求。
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
    coordinator as coord_mod,
)
from custom_components.hikvision_isapi_performance.capabilities import (  # noqa: E402
    _strip_xmlns,
)
from custom_components.hikvision_isapi_performance.const import (  # noqa: E402
    ISAPI_IMAGE_CHANNELS,
    ISAPI_IMAGE_CHANNELS_CAPABILITIES,
    ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS,
)
from custom_components.hikvision_isapi_performance.isapi_client import (  # noqa: E402
    ISAPIAuthError,
    ISAPIError,
)

FIX = Path(__file__).resolve().parent / "fixtures_v09"

IPC = "10.18.176.10"
NVR_IMG = "10.18.176.64"


def _fixture_xml(host: str, code: str) -> str:
    files = sorted(FIX.glob(f"{host.replace('.', '_')}__{code}__*.xml"))
    assert files, f"missing fixture {host} {code}"
    return files[0].read_text(encoding="utf-8", errors="replace")


def _img_path(cid: str = "1") -> str:
    return ISAPI_IMAGE_CHANNELS.format(id=cid)


def _caps_path(cid: str = "1") -> str:
    return ISAPI_IMAGE_CHANNELS_CAPABILITIES.format(id=cid)


class _FakeClient:
    """按路径返回预置 XML 或抛异常。忠实复刻 get_xml 的命名空间剥离。"""

    def __init__(
        self,
        routes: dict[str, str] | None = None,
        *,
        fail_all: Exception | None = None,
        missing_exc: Exception | None = None,
    ):
        self._routes = routes or {}
        self._fail_all = fail_all
        self._missing_exc = missing_exc or ISAPIError(
            "404 Not Found", status_code=404
        )
        self.gets: list[str] = []
        self.overrides: dict[str, str] = {}

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *a: Any) -> bool:
        return False

    async def get_xml(self, path: str) -> ET.Element:
        self.gets.append(path)
        if self._fail_all is not None:
            raise self._fail_all
        text = self.overrides.get(path) or self._routes.get(path)
        if text is None:
            raise self._missing_exc
        return ET.fromstring(_strip_xmlns(text))


def _make_coord(client: Any = None, channels: list[dict] | None = None):
    c = coord_mod.HikvisionISAPICoordinator.__new__(
        coord_mod.HikvisionISAPICoordinator
    )
    c._host = IPC
    c.channels = channels if channels is not None else [{"id": "1", "name": "ch1"}]
    c.image_config = {}
    c._image_probe_done = False
    c.audio_config = {}
    c._audio_probe_done = False
    c.listener_wakes = 0
    c.async_update_listeners = lambda: setattr(
        c, "listener_wakes", c.listener_wakes + 1
    )
    if client is not None:
        c._make_client = lambda: client
    return c


def _img_routes(host: str = IPC) -> dict[str, str]:
    """一对配齐的图像文档。"""
    return {
        _img_path(): _fixture_xml(host, "H_img"),
        _caps_path(): _fixture_xml(host, "I_imgcaps"),
    }


# ── 1. 图像：配对门控（最关键的设计约束）─────────────────────────


@pytest.mark.asyncio
async def test_probe_caches_when_both_documents_present():
    c = _make_coord(_FakeClient(_img_routes()))
    await c.async_probe_image_config()
    assert set(c.image_config) == {"1"}
    entry = c.image_config["1"]
    assert entry["values"]["Sharpness/SharpnessLevel"] == 50
    assert entry["domains"]  # 值域映射非空
    assert entry["_raw_xml"].strip() != ""


@pytest.mark.asyncio
async def test_probe_skips_channel_when_capabilities_missing():
    """只有 config 没有 capabilities → 不缓存。

    半配对会让控件提供设备可能拒绝的值域（批次2实测 WhiteBalanceRed
    在 IPC 是 max=255、NVR 是 max=100），所以宁可不建。
    """
    routes = {_img_path(): _fixture_xml(IPC, "H_img")}
    c = _make_coord(_FakeClient(routes))
    await c.async_probe_image_config()
    assert c.image_config == {}


@pytest.mark.asyncio
async def test_probe_skips_channel_when_config_missing():
    """只有 capabilities 没有 config → 不知道当前值，同样不缓存。"""
    routes = {_caps_path(): _fixture_xml(IPC, "I_imgcaps")}
    c = _make_coord(_FakeClient(routes))
    await c.async_probe_image_config()
    assert c.image_config == {}


@pytest.mark.asyncio
async def test_probe_skips_channel_when_config_is_error_document():
    """设备回一个 ResponseStatus 错误体 → 解析器拒认 → 不缓存。"""
    routes = {
        _img_path(): "<ResponseStatus><statusCode>4</statusCode>"
                    "<subStatusCode>notSupport</subStatusCode></ResponseStatus>",
        _caps_path(): _fixture_xml(IPC, "I_imgcaps"),
    }
    c = _make_coord(_FakeClient(routes))
    await c.async_probe_image_config()
    assert c.image_config == {}


@pytest.mark.asyncio
async def test_probe_survives_403_without_caching():
    """176.65 完全没有 Image 端点：探测必须静默返回、不留缓存键。"""
    c = _make_coord(
        _FakeClient(missing_exc=ISAPIError("403 Forbidden", status_code=403))
    )
    await c.async_probe_image_config()
    assert c.image_config == {}
    assert c._image_probe_done is True


@pytest.mark.asyncio
async def test_probe_is_idempotent():
    client = _FakeClient(_img_routes())
    c = _make_coord(client)
    await c.async_probe_image_config()
    first = len(client.gets)
    await c.async_probe_image_config()
    assert len(client.gets) == first


@pytest.mark.asyncio
async def test_probe_requests_both_documents_once_per_channel():
    client = _FakeClient(_img_routes())
    c = _make_coord(client)
    await c.async_probe_image_config()
    assert client.gets.count(_img_path()) == 1
    assert client.gets.count(_caps_path()) == 1


@pytest.mark.asyncio
async def test_probe_no_channels_is_noop():
    """channels 还没落地时不得发请求，也不得把自己标记为已完成。"""
    client = _FakeClient(_img_routes())
    c = _make_coord(client, channels=[])
    await c.async_probe_image_config()
    assert client.gets == []


@pytest.mark.asyncio
async def test_probe_wakes_listeners_only_on_success():
    c = _make_coord(_FakeClient(_img_routes()))
    await c.async_probe_image_config()
    assert c.listener_wakes == 1

    empty = _make_coord(_FakeClient({}))
    await empty.async_probe_image_config()
    assert empty.listener_wakes == 0


@pytest.mark.asyncio
async def test_probe_multiple_channels_cached_separately():
    """多通道设备逐通道缓存：176.64 有 13 个通道，不能只存通道 1。"""
    routes = {
        _img_path("1"): _fixture_xml(IPC, "H_img"),
        _caps_path("1"): _fixture_xml(IPC, "I_imgcaps"),
        _img_path("2"): _fixture_xml(NVR_IMG, "H_img"),
        _caps_path("2"): _fixture_xml(NVR_IMG, "I_imgcaps"),
    }
    c = _make_coord(
        _FakeClient(routes),
        channels=[{"id": "1", "name": "a"}, {"id": "2", "name": "b"}],
    )
    await c.async_probe_image_config()
    assert set(c.image_config) == {"1", "2"}
    # 两个通道的字段集不同：IPC 有 Sharpness，NVR 只有 Color
    assert "Sharpness/SharpnessLevel" in c.image_config["1"]["values"]
    assert "Sharpness/SharpnessLevel" not in c.image_config["2"]["values"]
    assert "Color/brightnessLevel" in c.image_config["2"]["values"]


@pytest.mark.asyncio
async def test_probe_survives_total_connection_failure():
    c = _make_coord(_FakeClient(fail_all=ISAPIError("timeout", status_code=0)))
    await c.async_probe_image_config()
    assert c.image_config == {}
    assert c._image_probe_done is True


@pytest.mark.asyncio
async def test_probe_survives_auth_failure():
    c = _make_coord(_FakeClient(fail_all=ISAPIAuthError("401")))
    await c.async_probe_image_config()
    assert c.image_config == {}


# ── 2. 图像访问器 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_image_field_domain_and_value_use_same_path_key():
    """批次2 的值域与批次4 的当前值必须用同一个 path 键，
    否则「按值域建控件、按 path 读当前值」对不上。"""
    c = _make_coord(_FakeClient(_img_routes()))
    await c.async_probe_image_config()
    path = "Sharpness/SharpnessLevel"
    domain = c.image_field_domain("1", path)
    assert domain is not None
    assert domain["kind"] == "range"
    assert c.image_field_value("1", path) == 50
    assert domain["min"] <= 50 <= domain["max"]


@pytest.mark.asyncio
async def test_image_field_domain_none_for_field_device_lacks():
    """NVR 176.64 没有 Sharpness → domain 与 value 都必须是 None，
    平台据此不建控件。"""
    routes = {
        _img_path(): _fixture_xml(NVR_IMG, "H_img"),
        _caps_path(): _fixture_xml(NVR_IMG, "I_imgcaps"),
    }
    c = _make_coord(_FakeClient(routes))
    await c.async_probe_image_config()
    assert c.image_field_domain("1", "Sharpness/SharpnessLevel") is None
    assert c.image_field_value("1", "Sharpness/SharpnessLevel") is None
    # 但 Color 三项是有的
    assert c.image_field_value("1", "Color/brightnessLevel") == 50


def test_accessors_on_unprobed_coordinator():
    c = _make_coord()
    assert c.image_channel_entry("1") is None
    assert c.image_field_domain("1", "Color/brightnessLevel") is None
    assert c.image_field_value("1", "Color/brightnessLevel") is None
    assert c.image_config_raw("1") == ""


@pytest.mark.asyncio
async def test_image_config_raw_enables_write_back():
    """写回必须能拿到整块原文，否则 build_image_channel_body 会抛错。"""
    c = _make_coord(_FakeClient(_img_routes()))
    await c.async_probe_image_config()
    raw = c.image_config_raw("1")
    body = coord_mod._caps.build_image_channel_body(
        raw, "Sharpness/SharpnessLevel", 88
    )
    img = coord_mod._caps.parse_image_channel(ET.fromstring(body))
    assert img["Sharpness/SharpnessLevel"] == 88


# ── 3. 图像写后回读 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_refresh_rereads_single_channel_both_documents():
    client = _FakeClient(_img_routes())
    c = _make_coord(client)
    await c.async_probe_image_config()
    client.gets.clear()

    new_cfg = coord_mod._caps.build_image_channel_body(
        _fixture_xml(IPC, "H_img"), "Sharpness/SharpnessLevel", 88
    )
    client.overrides[_img_path()] = new_cfg

    await c.async_refresh_image_config("1")
    assert set(client.gets) == {_img_path(), _caps_path()}
    assert c.image_field_value("1", "Sharpness/SharpnessLevel") == 88


@pytest.mark.asyncio
async def test_refresh_never_probes_unprobed_channel():
    """回读不得给没探测成功的通道凭空建缓存——那会绕过配对门控。"""
    client = _FakeClient(_img_routes())
    c = _make_coord(client)
    await c.async_probe_image_config()
    client.gets.clear()
    await c.async_refresh_image_config("99")  # 从未缓存
    assert c.image_field_domain("99", "Color/brightnessLevel") is None
    assert "99" not in c.image_config


@pytest.mark.asyncio
async def test_refresh_noop_when_nothing_cached():
    client = _FakeClient({})
    c = _make_coord(client)
    await c.async_refresh_image_config()
    assert client.gets == []


@pytest.mark.asyncio
async def test_refresh_survives_device_going_away():
    client = _FakeClient(_img_routes())
    c = _make_coord(client)
    await c.async_probe_image_config()
    client._fail_all = ISAPIError("gone", status_code=503)
    await c.async_refresh_image_config("1")
    # 旧值保留，且仍然唤醒一次让实体重读
    assert c.image_field_value("1", "Sharpness/SharpnessLevel") == 50
    assert c.listener_wakes == 2


@pytest.mark.asyncio
async def test_refresh_all_channels_by_default():
    routes = {
        _img_path("1"): _fixture_xml(IPC, "H_img"),
        _caps_path("1"): _fixture_xml(IPC, "I_imgcaps"),
        _img_path("2"): _fixture_xml(NVR_IMG, "H_img"),
        _caps_path("2"): _fixture_xml(NVR_IMG, "I_imgcaps"),
    }
    client = _FakeClient(routes)
    c = _make_coord(
        client, channels=[{"id": "1", "name": "a"}, {"id": "2", "name": "b"}]
    )
    await c.async_probe_image_config()
    client.gets.clear()
    await c.async_refresh_image_config()
    assert set(client.gets) == {
        _img_path("1"), _caps_path("1"), _img_path("2"), _caps_path("2")
    }


# ── 4. 双向语音 ───────────────────────────────────────────────────


def _audio_routes(host: str = IPC) -> dict[str, str]:
    return {
        ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS: _fixture_xml(host, "J_audio")
    }


@pytest.mark.asyncio
async def test_audio_probe_caches_all_channels():
    c = _make_coord(_FakeClient(_audio_routes()))
    await c.async_probe_two_way_audio()
    chans = c.two_way_audio_channels()
    assert len(chans) == 1
    assert chans[0]["speaker_volume"] == 50
    assert chans[0]["microphone_volume"] == 100


@pytest.mark.asyncio
async def test_audio_probe_recorder_has_no_volumes():
    """176.64 有 2 通道但无音量字段——门控依据。"""
    c = _make_coord(_FakeClient(_audio_routes("10.18.176.64")))
    await c.async_probe_two_way_audio()
    chans = c.two_way_audio_channels()
    assert len(chans) == 2
    assert all(ch["speaker_volume"] is None for ch in chans)
    assert all(ch["enabled"] is not None for ch in chans)


@pytest.mark.asyncio
async def test_audio_probe_three_channel_device():
    c = _make_coord(_FakeClient(_audio_routes("192.168.10.17")))
    await c.async_probe_two_way_audio()
    assert len(c.two_way_audio_channels()) == 3


@pytest.mark.asyncio
async def test_audio_probe_is_idempotent():
    client = _FakeClient(_audio_routes())
    c = _make_coord(client)
    await c.async_probe_two_way_audio()
    first = len(client.gets)
    await c.async_probe_two_way_audio()
    assert len(client.gets) == first


@pytest.mark.asyncio
async def test_audio_probe_survives_failure():
    c = _make_coord(_FakeClient(fail_all=ISAPIError("403", status_code=403)))
    await c.async_probe_two_way_audio()
    assert c.two_way_audio_channels() == []
    assert c.two_way_audio_raw() == ""
    assert c._audio_probe_done is True


@pytest.mark.asyncio
async def test_audio_probe_rejects_unrelated_document():
    c = _make_coord(
        _FakeClient({ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS: "<Audio><x>1</x></Audio>"})
    )
    await c.async_probe_two_way_audio()
    assert c.audio_config == {}


@pytest.mark.asyncio
async def test_audio_probe_wakes_listeners():
    c = _make_coord(_FakeClient(_audio_routes()))
    await c.async_probe_two_way_audio()
    assert c.listener_wakes == 1


def test_audio_accessors_on_unprobed_coordinator():
    c = _make_coord()
    assert c.two_way_audio_channels() == []
    assert c.two_way_audio_raw() == ""


@pytest.mark.asyncio
async def test_audio_refresh_rereads_and_wakes():
    client = _FakeClient(_audio_routes())
    c = _make_coord(client)
    await c.async_probe_two_way_audio()
    client.gets.clear()
    c.listener_wakes = 0

    new = coord_mod._caps.build_two_way_audio_body(
        _fixture_xml(IPC, "J_audio"), channel_id="1", speaker_volume=75
    )
    client.overrides[ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS] = new
    await c.async_refresh_two_way_audio()

    assert client.gets == [ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS]
    assert c.two_way_audio_channels()[0]["speaker_volume"] == 75
    assert c.listener_wakes == 1


@pytest.mark.asyncio
async def test_audio_refresh_survives_failure_keeping_old_value():
    client = _FakeClient(_audio_routes())
    c = _make_coord(client)
    await c.async_probe_two_way_audio()
    client._fail_all = ISAPIError("gone", status_code=503)
    await c.async_refresh_two_way_audio()
    assert c.two_way_audio_channels()[0]["speaker_volume"] == 50


@pytest.mark.asyncio
async def test_audio_raw_enables_write_back():
    c = _make_coord(_FakeClient(_audio_routes()))
    await c.async_probe_two_way_audio()
    body = coord_mod._caps.build_two_way_audio_body(
        c.two_way_audio_raw(), channel_id="1", enabled=True
    )
    parsed = coord_mod._caps.parse_two_way_audio(ET.fromstring(body))
    assert parsed[0]["enabled"] is True
    assert parsed[0]["speaker_volume"] == 50  # 音量保留
