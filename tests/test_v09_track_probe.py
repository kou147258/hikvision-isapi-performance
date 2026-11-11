"""v0.9 批次5：coordinator 的 record-track 探测层与流参数合并。

覆盖 ``async_probe_track_params`` / ``_probe_one_track`` /
``track_params_for_channel`` / ``apply_track_params``，以及
coordinator._TRACK_PROBE_TIERS 与 sensor.ACTIVE_TIERS 的一致性。

设计约束（与 image / audio 同源的 probe-once 模式）：
  * 不进 30 秒轮询：编码/分辨率/码率是静态配置，但 13 通道 NVR 每周期
    会多 26 次请求（主+子码流 × 13 通道）。
  * **每轮 refresh 都要重新合并**：streaming_channel_detail 每轮由
    _parse_streaming_detail 从头重建，而 track_params 只探测一次。
    若只合并一次，第二轮刷新就会把填补结果冲掉，录像机实体退回 unknown。
    这是本批次最容易写错的地方，test_refresh_reapplies_fill 专门钉住它。
  * 帧率绝不参与填补（tracks 的是录像写入帧率，不是编码帧率）。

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
    capabilities as cap,
)
from custom_components.hikvision_isapi_performance import (  # noqa: E402
    coordinator as coord_mod,
)
from custom_components.hikvision_isapi_performance import sensor as sensor_mod  # noqa: E402
from custom_components.hikvision_isapi_performance.capabilities import (  # noqa: E402
    _strip_xmlns,
)
from custom_components.hikvision_isapi_performance.const import (  # noqa: E402
    ISAPI_CONTENT_MGMT_RECORD_TRACKS,
)
from custom_components.hikvision_isapi_performance.isapi_client import (  # noqa: E402
    ISAPIAuthError,
    ISAPIError,
)

FIX = Path(__file__).resolve().parent / "fixtures_v09"


def _fixture_xml(host: str, track: str) -> str:
    files = sorted(
        FIX.glob(f"{host.replace('.', '_')}__L_track{track}__*.xml")
    )
    assert files, f"missing fixture {host} track{track}"
    return files[0].read_text(encoding="utf-8", errors="replace")


class _FakeClient:
    """按路径返回预置 XML，忠实复刻 get_xml 的命名空间剥离。"""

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

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *a: Any) -> bool:
        return False

    async def get_xml(self, path: str) -> ET.Element:
        self.gets.append(path)
        if self._fail_all is not None:
            raise self._fail_all
        text = self._routes.get(path)
        if text is None:
            raise self._missing_exc
        return ET.fromstring(_strip_xmlns(text))


def _make_coord(client: Any = None, channels: list[dict] | None = None):
    c = coord_mod.HikvisionISAPICoordinator.__new__(
        coord_mod.HikvisionISAPICoordinator
    )
    c._host = "10.18.176.64"
    c.channels = (
        channels if channels is not None
        else [{"id": "1", "name": "ch1"}, {"id": "2", "name": "ch2"}]
    )
    c.track_params = {}
    c._track_probe_done = False
    c.listener_wakes = 0
    c.async_update_listeners = lambda: setattr(
        c, "listener_wakes", c.listener_wakes + 1
    )
    if client is not None:
        c._make_client = lambda: client
    return c


def _nvr_routes(host: str = "10.18.176.64") -> dict[str, str]:
    """176.64 的两条 track（101 主码流 / 201 通道2主码流）。"""
    return {
        ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="101"): _fixture_xml(host, "101"),
        ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="201"): _fixture_xml(host, "201"),
    }


# ── 1. tier 常量不得与 sensor 层漂移 ──────────────────────────────


def test_probe_tiers_match_sensor_active_tiers():
    """coordinator._TRACK_PROBE_TIERS 与 sensor.ACTIVE_TIERS 必须一致。

    两处重复定义是刻意的（coordinator 被平台导入，反向导入会成环），
    所以必须有测试钉住。若漂移，会给用户没选的码流层级建实体，
    或漏掉用户选了的层级——两种都很难从界面上发现。
    """
    assert coord_mod._TRACK_PROBE_TIERS == sensor_mod.ACTIVE_TIERS
    assert coord_mod._TRACK_PROBE_TIERS == (1, 2)


@pytest.mark.asyncio
async def test_probe_requests_only_active_tiers():
    """只请求主/子码流，不猜第三码流的 trackId 后缀。"""
    client = _FakeClient(_nvr_routes())
    c = _make_coord(client)
    c.channels = [{"id": "1", "name": "ch1"}]
    await c.async_probe_track_params()
    # 只请求了 101 和 102，没有 103/104
    assert set(client.gets) == {
        ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="101"),
        ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="102"),
    }


# ── 2. 探测：缓存与门控 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_probe_caches_available_tracks():
    c = _make_coord(_FakeClient(_nvr_routes()))
    await c.async_probe_track_params()
    assert set(c.track_params) == {"101", "201"}
    assert c.track_params["101"]["resolution"] == "3840x2160"
    assert c.track_params["101"]["bitrate_kbps"] == 16384


@pytest.mark.asyncio
async def test_probe_is_idempotent():
    client = _FakeClient(_nvr_routes())
    c = _make_coord(client)
    await c.async_probe_track_params()
    first = len(client.gets)
    await c.async_probe_track_params()
    assert len(client.gets) == first


@pytest.mark.asyncio
async def test_probe_requests_each_track_exactly_once():
    client = _FakeClient(_nvr_routes())
    c = _make_coord(client)
    await c.async_probe_track_params()
    assert client.gets.count(
        ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="101")
    ) == 1


@pytest.mark.asyncio
async def test_probe_13_channel_nvr_requests_26_tracks():
    """13 通道 NVR × 2 层级 = 26 个 trackId，且通道号到 trackId 映射正确。

    这正是「不进 30 秒轮询」的原因：每周期多 26 次请求。
    """
    client = _FakeClient({})
    c = _make_coord(
        client, channels=[{"id": str(i), "name": f"ch{i}"} for i in range(1, 14)]
    )
    await c.async_probe_track_params()
    assert len(client.gets) == 26
    assert ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="1301") in client.gets
    assert ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="1302") in client.gets


@pytest.mark.asyncio
async def test_probe_no_channels_is_noop():
    """channels 未落地时不得发请求（listener 会在之后重新触发）。"""
    client = _FakeClient(_nvr_routes())
    c = _make_coord(client, channels=[])
    await c.async_probe_track_params()
    assert client.gets == []
    # 未标记完成，channels 落地后仍可探测
    assert c._track_probe_done is True  # latch 仍置位，靠 listener 幂等
    assert c.track_params == {}


@pytest.mark.asyncio
async def test_probe_skips_non_numeric_channel_ids():
    client = _FakeClient(_nvr_routes())
    c = _make_coord(client, channels=[{"id": "abc", "name": "x"}])
    await c.async_probe_track_params()
    assert client.gets == []


@pytest.mark.asyncio
async def test_probe_survives_403_without_caching():
    """设备无该端点时静默返回，不留缓存键（实体保持 unknown）。"""
    c = _make_coord(
        _FakeClient(missing_exc=ISAPIError("403 Forbidden", status_code=403))
    )
    await c.async_probe_track_params()
    assert c.track_params == {}
    assert c._track_probe_done is True


@pytest.mark.asyncio
async def test_probe_survives_total_connection_failure():
    c = _make_coord(_FakeClient(fail_all=ISAPIError("timeout", status_code=0)))
    await c.async_probe_track_params()
    assert c.track_params == {}


@pytest.mark.asyncio
async def test_probe_survives_auth_failure():
    c = _make_coord(_FakeClient(fail_all=ISAPIAuthError("401")))
    await c.async_probe_track_params()
    assert c.track_params == {}


@pytest.mark.asyncio
async def test_probe_partial_success_caches_what_answered():
    """只有 101 可用、102 返 404 → 缓存 101，不因一个失败放弃全部。"""
    routes = {
        ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="101"):
            _fixture_xml("10.18.176.64", "101"),
    }
    c = _make_coord(_FakeClient(routes), channels=[{"id": "1", "name": "ch1"}])
    await c.async_probe_track_params()
    assert set(c.track_params) == {"101"}


@pytest.mark.asyncio
async def test_probe_does_not_cache_error_status_body():
    """端点答了但返回 ResponseStatus 错误体 → 不缓存。"""
    routes = {
        ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id="101"):
            "<ResponseStatus><statusCode>4</statusCode>"
            "<subStatusCode>notSupport</subStatusCode></ResponseStatus>",
    }
    c = _make_coord(_FakeClient(routes), channels=[{"id": "1", "name": "ch1"}])
    await c.async_probe_track_params()
    assert c.track_params == {}


@pytest.mark.asyncio
async def test_probe_does_not_wake_listeners():
    """探测完成不唤醒平台：数据由下一轮 refresh 的合并发布，
    那时 refresh 自己会唤醒。在这里唤醒只会发布一个未变的
    streaming_channel_detail，造成无意义的实体重绘。"""
    c = _make_coord(_FakeClient(_nvr_routes()))
    await c.async_probe_track_params()
    assert c.listener_wakes == 0


# ── 3. 访问器 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_track_params_for_channel_maps_tier():
    c = _make_coord(_FakeClient(_nvr_routes()))
    await c.async_probe_track_params()
    got = c.track_params_for_channel("1", 1)
    assert got is not None
    assert got["resolution"] == "3840x2160"


@pytest.mark.asyncio
async def test_track_params_for_channel_distinguishes_channels():
    """通道1 与通道2 参数不同（176.64 真机：3840x2160 vs 1920x1080）。"""
    c = _make_coord(_FakeClient(_nvr_routes()))
    await c.async_probe_track_params()
    a = c.track_params_for_channel("1", 1)
    b = c.track_params_for_channel("2", 1)
    assert a["resolution"] == "3840x2160"
    assert b["resolution"] == "1920x1080"
    assert a["bitrate_kbps"] == 16384
    assert b["bitrate_kbps"] == 1024


def test_track_params_for_channel_unprobed_is_none():
    c = _make_coord()
    assert c.track_params_for_channel("1", 1) is None


def test_track_params_for_channel_unsupported_tier_is_none():
    c = _make_coord()
    c.track_params = {"103": {"resolution": "1280x720"}}
    assert c.track_params_for_channel("1", 3) is None


# ── 4. 合并：填补录像机缺口 ──────────────────────────────────────


def test_apply_fills_recorder_gaps():
    """v0.8 的缺口场景：/Streaming/channels 返 403，四项全空。"""
    c = _make_coord()
    c.track_params = {
        "101": cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("10.18.176.64", "101")))
        )
    }
    detail = {
        "channels": [{
            "id": "101",
            "video_codec": None,
            "video_resolution": None,
            "video_resolution_width": None,
            "video_resolution_height": None,
            "video_frame_rate": None,
            "video_bitrate_kbps": None,
        }],
    }
    out = c.apply_track_params(detail)
    ch = out["channels"][0]
    assert ch["video_codec"] == "H.264-BP"
    assert ch["video_resolution"] == "3840x2160"
    assert ch["video_resolution_width"] == 3840
    assert ch["video_resolution_height"] == 2160
    assert ch["video_bitrate_kbps"] == 16384


def test_apply_never_fills_frame_rate():
    """最关键的一条：帧率不得从 tracks 填补。

    IPC 上 tracks 的 framerate 是 1.96（录像写入帧率），
    填进「帧率」实体会与既有编码帧率 25 矛盾。
    """
    c = _make_coord()
    c.track_params = {
        "101": cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("10.18.176.10", "101")))
        )
    }
    assert c.track_params["101"]["frame_rate"] == 1.96
    detail = {"channels": [{
        "id": "101",
        "video_codec": None,
        "video_frame_rate": None,
        "video_bitrate_kbps": None,
    }]}
    out = c.apply_track_params(detail)
    ch = out["channels"][0]
    assert ch["video_frame_rate"] is None
    # 但其余项补上了
    assert ch["video_codec"] == "H.264-BP"
    assert ch["video_bitrate_kbps"] == 16384


def test_apply_does_not_overwrite_existing_values():
    """R17.17 两源 codec 矛盾（H.264-BP vs H.265）：保留 streaming 的值。"""
    c = _make_coord()
    c.track_params = {
        "101": cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("192.168.10.17", "101")))
        )
    }
    assert c.track_params["101"]["codec"] == "H.264-BP"
    detail = {"channels": [{
        "id": "101",
        "video_codec": "H.265",
        "video_resolution": "3840x2160",
        "video_bitrate_kbps": 6144,
    }]}
    out = c.apply_track_params(detail)
    assert out["channels"][0]["video_codec"] == "H.265"


def test_apply_treats_zero_frame_rate_as_missing():
    """R17.17 的 streaming fps=0.00 是无效值 → 归一化为 None（unknown），
    而不是保留一个错的 0.00，也不是填 tracks 的值。"""
    c = _make_coord()
    c.track_params = {
        "101": cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("192.168.10.17", "101")))
        )
    }
    detail = {"channels": [{
        "id": "101",
        "video_codec": None,
        "video_frame_rate": 0.0,
        "video_bitrate_kbps": None,
    }]}
    out = c.apply_track_params(detail)
    assert out["channels"][0]["video_frame_rate"] is None


def test_apply_noop_when_nothing_probed():
    """探测未落地（或全部 403）→ 原样返回，不得破坏既有数据。"""
    c = _make_coord()
    detail = {"channels": [{"id": "101", "video_codec": "H.265"}]}
    snapshot = {"channels": [dict(detail["channels"][0])]}
    assert c.apply_track_params(detail) == snapshot


def test_apply_matches_by_stream_id_only():
    """只填 id 能对上的流；通道 2 的 track 不得填给通道 1。"""
    c = _make_coord()
    c.track_params = {
        "201": cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("10.18.176.64", "201")))
        )
    }
    detail = {"channels": [
        {"id": "101", "video_codec": None, "video_resolution": None},
    ]}
    out = c.apply_track_params(detail)
    assert out["channels"][0]["video_codec"] is None
    assert out["channels"][0]["video_resolution"] is None


def test_apply_updates_top_level_mirrors():
    """顶层便捷键（镜像首个通道）也要同步，否则设备级实体与逐通道实体不一致。"""
    c = _make_coord()
    c.track_params = {
        "101": cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("10.18.176.64", "101")))
        )
    }
    detail = {
        "first_channel_id": "101",
        "video_codec": None,
        "video_resolution": None,
        "video_bitrate_kbps": None,
        "channels": [{
            "id": "101",
            "video_codec": None,
            "video_resolution": None,
            "video_frame_rate": None,
            "video_bitrate_kbps": None,
        }],
    }
    out = c.apply_track_params(detail)
    assert out["video_codec"] == "H.264-BP"
    assert out["video_resolution"] == "3840x2160"
    assert out["video_bitrate_kbps"] == 16384


def test_apply_survives_malformed_detail():
    """detail 结构异常时不得抛——refresh 里任何异常都会让整个设备不可用。

    注意 ``{"channels": []}`` 不在此列：v0.9 起它是「streaming 端点不可用」
    的合法形态（176.65 的真实输入），会触发 track 合成而非原样返回。
    见 test_synthesize_when_streaming_channels_empty。
    """
    c = _make_coord()
    c.track_params = {"101": {"codec": "H.264-BP"}}
    assert c.apply_track_params({}) == {}
    assert c.apply_track_params({"channels": [None, "x"]}) == {
        "channels": [None, "x"]
    }
    assert c.apply_track_params({"channels": [{"no_id": 1}]}) == {
        "channels": [{"no_id": 1}]
    }


def test_apply_channels_empty_without_known_channels_is_noop():
    """``channels == []`` 但 coordinator 不知道任何通道 → 不合成。

    合成只认 ``self.channels`` 里真实存在的通道，宁可保持 unknown 也不凭
    track 缓存凭空造通道（探测的 id 本来就由 self.channels 派生，生产上
    不会走到这里；这是对脏缓存的防御）。
    """
    c = _make_coord(channels=[])
    c.track_params = {
        "101": cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("10.18.176.65", "101")))
        )
    }
    assert c.apply_track_params({"channels": []}) == {"channels": []}


@pytest.mark.asyncio
async def test_refresh_reapplies_fill_every_cycle():
    """每轮 refresh 都要重新合并——这是本批次最容易写错的地方。

    streaming_channel_detail 每轮由 _parse_streaming_detail 从头重建，
    而 track_params 只探测一次。若合并只做一次，第二轮刷新就会把
    填补结果冲掉，录像机的编码/分辨率/码率实体退回 unknown——
    而且只在第二次刷新后才出现，很难复现。

    这里模拟连续两轮 refresh 的输入，断言两轮都填上了。
    """
    c = _make_coord(_FakeClient(_nvr_routes()))
    await c.async_probe_track_params()

    def fresh_detail() -> dict[str, Any]:
        """模拟 _parse_streaming_detail 对 403 设备的输出：每轮都是空的。"""
        return {
            "first_channel_id": "101",
            "video_codec": None,
            "video_resolution": None,
            "video_bitrate_kbps": None,
            "channels": [{
                "id": "101",
                "video_codec": None,
                "video_resolution": None,
                "video_frame_rate": None,
                "video_bitrate_kbps": None,
            }],
        }

    for cycle in (1, 2, 3):
        out = c.apply_track_params(fresh_detail())
        ch = out["channels"][0]
        assert ch["video_codec"] == "H.264-BP", f"第 {cycle} 轮丢失"
        assert ch["video_resolution"] == "3840x2160", f"第 {cycle} 轮丢失"
        assert ch["video_bitrate_kbps"] == 16384, f"第 {cycle} 轮丢失"
        assert out["video_codec"] == "H.264-BP", f"第 {cycle} 轮顶层键丢失"


def test_apply_is_idempotent_on_already_filled_detail():
    """合并两次结果相同（refresh 可能被并发触发）。"""
    c = _make_coord()
    c.track_params = {
        "101": cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("10.18.176.64", "101")))
        )
    }
    detail = {"channels": [{
        "id": "101",
        "video_codec": None,
        "video_resolution": None,
        "video_bitrate_kbps": None,
    }]}
    once = c.apply_track_params(detail)
    twice = c.apply_track_params(once)
    assert once == twice


# ── 5. 合成：streaming 端点整体不可用时，用 tracks 造出通道条目 ─────────
#
# 176.65（DS-7708N-I4 V4.1.18）的实测形态：
#   * /Streaming/channels 返回 403 → _parse_streaming_detail(None) 产出
#     empty dict：键齐全但 channels == []
#   * /ContentMgmt/record/tracks/{101,201} 正常返回，Description 里有
#     codecType=H.264-BP,resolution=3840x2160,bitrate=16384 kbps
#
# 修复前的 apply_track_params 在 channels 为空时提前返回，track 数据
# 无处可填 → 8 个通道的编码/分辨率/码率实体全部永久 unknown。
# 这正是用户最初报的「NVR 显示不出编码/分辨率/码率」在 176.65 上的成因。
#
# 修复：streaming 无通道但 track_params 有数据时，按 track_id 反推
# (channel_id, tier) 合成通道条目。合成复用 fill_stream_gaps（建只含 id
# 的骨架喂给它），因此字段映射、宽高派生、「帧率绝不填补」全部与既有
# 路径一致，不需要第二套规则。


def _empty_streaming_detail() -> dict[str, Any]:
    """_parse_streaming_detail(None) 的输出：键齐全、channels 为空。"""
    return {
        "first_channel_id": None,
        "video_codec": None,
        "video_resolution": None,
        "video_frame_rate": None,
        "video_bitrate_kbps": None,
        "video_resolution_width": None,
        "video_resolution_height": None,
        "video_input_channel_id": None,
        "audio_codec": None,
        "channels": [],
    }


def _coord_with_65_tracks(channels: int = 8):
    """176.65 场景：8 通道、track 101/201 可用、streaming 端点 403。"""
    c = _make_coord(
        channels=[{"id": str(i), "name": f"ch{i}"} for i in range(1, channels + 1)]
    )
    c.track_params = {
        t: cap.parse_track_description(
            ET.fromstring(_strip_xmlns(_fixture_xml("10.18.176.65", t)))
        )
        for t in ("101", "201")
    }
    return c


def test_synthesize_when_streaming_channels_empty():
    """核心场景：176.65 的 streaming detail 为空，但 track 有数据。"""
    c = _coord_with_65_tracks()
    assert c.track_params["101"]["codec"] == "H.264-BP"

    out = c.apply_track_params(_empty_streaming_detail())
    by_id = {ch["id"]: ch for ch in out["channels"]}

    assert "101" in by_id, f"未合成 101，实得 {sorted(by_id)}"
    assert by_id["101"]["video_codec"] == "H.264-BP"
    assert by_id["101"]["video_resolution"] == "3840x2160"
    assert by_id["101"]["video_bitrate_kbps"] == 16384

    assert "201" in by_id
    assert by_id["201"]["video_resolution"] == "1696x1696"
    assert by_id["201"]["video_bitrate_kbps"] == 2048


def test_synthesized_entries_are_readable_by_sensor():
    """端到端：合成的条目必须能被 sensor 的 value_fn 真正读到。

    这是本次修复最容易「看起来对了却没效果」的地方 —— 合成条目的字段
    形状若与 sensor._channel_tier_field 的匹配策略不合，实体照样 unknown。
    该函数按三种策略匹配（owner+tier / {channel}{tier} id 约定 / IPC 裸 id），
    这里同时钉住主码流与子码流、以及两个不同通道。
    """
    c = _coord_with_65_tracks()
    out = c.apply_track_params(_empty_streaming_detail())

    class _Data:
        streaming_channel_detail = out

    data = _Data()

    # 通道 1 主码流：编码 / 分辨率 / 码率
    assert sensor_mod._channel_tier_field("1", 1, "video_codec")(data) == "H.264-BP"
    assert sensor_mod._channel_tier_field("1", 1, "video_resolution")(data) == "3840x2160"
    assert sensor_mod._channel_tier_field("1", 1, "video_bitrate_kbps")(data) == 16384

    # 通道 2 主码流：必须是它自己的值，不能串到通道 1
    assert sensor_mod._channel_tier_field("2", 1, "video_resolution")(data) == "1696x1696"
    assert sensor_mod._channel_tier_field("2", 1, "video_bitrate_kbps")(data) == 2048

    # 通道 3 没有 track → 必须仍是 None，不得借用别的通道
    assert sensor_mod._channel_tier_field("3", 1, "video_codec")(data) is None


def test_synthesize_maps_track_id_to_channel_and_tier():
    """track_id 反推 (channel, tier)：末两位是 tier，其余是通道号。

    13 通道 NVR 的 "1301" 必须归到通道 13 主码流，而不是通道 1 的 tier 301。
    """
    c = _make_coord(channels=[{"id": str(i), "name": f"ch{i}"} for i in range(1, 14)])
    track = cap.parse_track_description(
        ET.fromstring(_strip_xmlns(_fixture_xml("10.18.176.64", "101")))
    )
    c.track_params = {"1301": track, "1302": track}

    out = c.apply_track_params(_empty_streaming_detail())

    class _Data:
        streaming_channel_detail = out

    data = _Data()
    assert sensor_mod._channel_tier_field("13", 1, "video_codec")(data) == "H.264-BP"
    assert sensor_mod._channel_tier_field("13", 2, "video_codec")(data) == "H.264-BP"
    # 通道 1 不得拿到通道 13 的数据
    assert sensor_mod._channel_tier_field("1", 1, "video_codec")(data) is None


def test_synthesize_never_fills_frame_rate():
    """帧率纪律对合成条目同样生效。

    176.65 的 track framerate 是 25.0 / 15.0（录像写入帧率），
    绝不能当成编码帧率填进「帧率」实体 —— 与 test_apply_never_fills_frame_rate
    同一条纪律，只是数据路径换成了合成。
    """
    c = _coord_with_65_tracks()
    assert c.track_params["101"]["frame_rate"] == 25.0

    out = c.apply_track_params(_empty_streaming_detail())
    by_id = {ch["id"]: ch for ch in out["channels"]}

    assert by_id["101"]["video_frame_rate"] is None
    assert by_id["201"]["video_frame_rate"] is None
    # 其余字段确实补上了（证明不是整体没填）
    assert by_id["101"]["video_codec"] == "H.264-BP"


def test_synthesize_derives_width_and_height():
    """分辨率被合成时，宽高必须一并派生（逐通道传感器分别读这三个键）。"""
    c = _coord_with_65_tracks()
    out = c.apply_track_params(_empty_streaming_detail())
    by_id = {ch["id"]: ch for ch in out["channels"]}

    assert by_id["101"]["video_resolution_width"] == 3840
    assert by_id["101"]["video_resolution_height"] == 2160
    assert by_id["201"]["video_resolution_width"] == 1696
    assert by_id["201"]["video_resolution_height"] == 1696


def test_synthesize_updates_top_level_mirrors():
    """顶层便捷键也要同步，否则设备级实体与逐通道实体不一致。"""
    c = _coord_with_65_tracks()
    out = c.apply_track_params(_empty_streaming_detail())

    assert out["video_codec"] == "H.264-BP"
    assert out["video_resolution"] == "3840x2160"
    assert out["video_bitrate_kbps"] == 16384


def test_synthesize_noop_without_channels_key():
    """畸形输入 {} 不得被合成 —— 保留原有的防崩溃保护。

    真实流程里 apply_track_params 收到的永远是 _parse_streaming_detail 的
    输出（键齐全，403 时 channels=[]），不会是完全空的 {}。对 {} 保持原样
    返回，避免把「结构异常」误当成「设备无通道」而凭空造实体。
    """
    c = _coord_with_65_tracks()
    assert c.apply_track_params({}) == {}


def test_synthesize_preserves_malformed_channel_entries():
    """channels 里的畸形条目不得被破坏，也不得触发合成。"""
    c = _coord_with_65_tracks()
    weird = {"channels": [None, "x"]}
    assert c.apply_track_params(weird) == {"channels": [None, "x"]}

    no_id = {"channels": [{"no_id": 1}]}
    out = c.apply_track_params(no_id)
    # 原有条目必须原样保留
    assert out["channels"][0] == {"no_id": 1}


def test_no_synthesis_when_streaming_channels_present():
    """channels 非空时【只填补、绝不合成】——176.64 这类两源都在的设备。

    这是与「channels 为空才合成」互补的另一半语义，也是最容易写错的地方：
    若不加此约束，176.64（streaming 有 35 条流、track 有 24 条）会被凭空造出
    streaming 端点根本没报的通道，产生本不该存在的实体。

    正确行为：streaming 报了什么通道，就只有什么通道；track 只负责往
    已存在的通道里补 codec/resolution/bitrate，不负责发明通道。
    """
    c = _coord_with_65_tracks()
    detail = _empty_streaming_detail()
    detail["channels"] = [{
        "id": "101",
        "video_codec": None,
        "video_resolution": None,
        "video_frame_rate": None,
        "video_bitrate_kbps": None,
    }]

    out = c.apply_track_params(detail)
    ids = [ch.get("id") for ch in out["channels"] if isinstance(ch, dict)]

    # 已有的 101 被填补，且没有被复制
    assert ids.count("101") == 1, f"101 被重复: {ids}"
    assert out["channels"][0]["video_codec"] == "H.264-BP"
    # 201 虽有 track 数据，但 streaming 没报这个通道 → 绝不合成
    assert "201" not in ids, f"不应凭空造出 streaming 未报的通道: {ids}"


def test_synthesize_is_idempotent():
    """连续两轮合并结果相同（refresh 可能被并发触发，且每轮都要重合并）。"""
    c = _coord_with_65_tracks()
    once = c.apply_track_params(_empty_streaming_detail())
    twice = c.apply_track_params(once)
    assert once == twice
    ids = [ch["id"] for ch in twice["channels"]]
    assert len(ids) == len(set(ids)), f"第二轮出现重复: {ids}"


@pytest.mark.asyncio
async def test_refresh_reapplies_synthesis_every_cycle():
    """176.65 的真实循环：streaming 每轮都是空的，合成必须每轮重现。

    这是修复能否落地的关键 —— streaming_channel_detail 每轮由
    _parse_streaming_detail 从头重建（对 403 设备永远是空的），
    若合成只做一次，第二轮刷新就会把结果冲掉，实体退回 unknown，
    而且只在第二次刷新后才出现，极难复现。
    """
    routes = {
        ISAPI_CONTENT_MGMT_RECORD_TRACKS.format(id=t):
            _fixture_xml("10.18.176.65", t)
        for t in ("101", "201")
    }
    c = _make_coord(
        _FakeClient(routes),
        channels=[{"id": str(i), "name": f"ch{i}"} for i in range(1, 9)],
    )
    await c.async_probe_track_params()
    assert c.track_params, "176.65 的 track 探测失败"

    for cycle in (1, 2, 3):
        out = c.apply_track_params(_empty_streaming_detail())
        by_id = {ch["id"]: ch for ch in out["channels"] if isinstance(ch, dict)}
        assert "101" in by_id, f"第 {cycle} 轮合成丢失"
        assert by_id["101"]["video_codec"] == "H.264-BP", f"第 {cycle} 轮编码丢失"
        assert by_id["101"]["video_resolution"] == "3840x2160", f"第 {cycle} 轮分辨率丢失"
        assert by_id["101"]["video_bitrate_kbps"] == 16384, f"第 {cycle} 轮码率丢失"
        assert out["video_codec"] == "H.264-BP", f"第 {cycle} 轮顶层键丢失"
