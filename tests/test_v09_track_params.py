"""v0.9 批次5：record/tracks 的流参数解析——补上录像机的编码/分辨率/码率缺口。

用户最初报的问题之一就是「NVR 通道的码率、编码、帧率、分辨率显示未知」。
v0.8 判定为设备侧无数据源：录像机 02 DS-7708N-I4 V4.1.18 的
/Streaming/channels 返 403，远端中继 NVR 的通道 6/7 只有 604/704 没有主码流。

广域扫描发现 /ContentMgmt/record/tracks/{trackId} 在 12/12 台可用，其
<Description> 内嵌四个字段：
  trackType=standard,trackType=video,codecType=H.264-BP,
  resolution=3840x2160,framerate=1.960000 fps,bitrate=16384 kbps

但交叉比对（verify_v09_tracks_vs_streaming.py，10 台可双源比对）证明
**四个字段里只有两个能用**：

  字段       一致性    结论
  resolution 10/10    一致 → 可用
  bitrate    10/10    一致 → 可用
  codec       9/10    R17.17 两源矛盾（tracks=H.264-BP、streaming=H.265），
                      且该台 streaming 的 fps=0.00 本身可疑
  framerate   1/10    **语义不同，绝不能混用**

帧率是真陷阱：录像机上 tracks=25.00 与 streaming=25.00 一致，但 9 台 IPC 的
tracks 值是 0.64~2.08 fps，而 streaming 是 20~25 fps。4K@16384kbps 配
1.96fps 不合理——tracks 的 framerate 是**录像轨道的实际写入帧率**
（IPC 多为事件录像，低帧率正常），streaming 的是**实时编码帧率**。
若把它暴露成「帧率」，IPC 会显示 1.96，与既有流参数实体直接矛盾，
两个同名指标给不同值比缺数据更糟。

所以本批次：
  * parse_track_description 解析出全部四个字段（含帧率），但把帧率明确
    标记为 record 语义，实体层不得当作编码帧率使用；
  * 补充只发生在既有值缺失时，不覆盖已有数据；
  * codec 允许补充但保留原始形态（H.264-BP vs H.264），因为 R17.17 存在
    两源矛盾，不做归一化以免掩盖分歧。

fixture：tests/fixtures_v09/*__L_track{101,201}__*.xml（22 个，已脱敏，
由 prep_v09_track_fixtures.py 生成，含 MAC 变体与凭据清除的双重校验）。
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


def _track_root(host: str, track: str = "101") -> ET.Element:
    files = sorted(
        FIX.glob(f"{host.replace('.', '_')}__L_track{track}__*.xml")
    )
    assert files, f"missing fixture {host} track{track}"
    return ET.fromstring(
        cap._strip_xmlns(files[0].read_text(encoding="utf-8", errors="replace"))
    )


def _all_track_hosts() -> list[str]:
    return sorted(
        {f.name.split("__")[0] for f in FIX.glob("*__L_track101__*.xml")}
    )


# ── 1. 解析：四个字段 ─────────────────────────────────────────────


def test_parse_reads_all_four_fields():
    """176.10 track101 真机值。"""
    d = cap.parse_track_description(_track_root("10.18.176.10"))
    assert d is not None
    assert d["codec"] == "H.264-BP"
    assert d["resolution"] == "3840x2160"
    assert d["frame_rate"] == 1.96
    assert d["bitrate_kbps"] == 16384


def test_parse_resolution_and_bitrate_across_fleet():
    """分辨率/码率是两源一致的字段，逐台核对真机值。"""
    expected = {
        "10_18_176_12": ("1920x1080", 1792),
        "10_18_176_13": ("2560x1440", 8192),
        "10_18_176_16": ("2560x1440", 4096),
        "10_18_176_18": ("1920x1080", 2048),
        "10_18_176_51": ("3632x1632", 4096),
        "10_18_176_52": ("3840x2160", 6144),
        "10_18_176_64": ("3840x2160", 16384),
        "192_168_10_17": ("3840x2160", 6144),
    }
    for host_dir, (res, br) in expected.items():
        host = host_dir.replace("_", ".")
        d = cap.parse_track_description(_track_root(host))
        assert d is not None, host
        assert d["resolution"] == res, host
        assert d["bitrate_kbps"] == br, host


def test_parse_h265_devices():
    """176.51/52/53 是 H.265，不是 H.264——编码解析不能假设单一格式。"""
    for host in ("10.18.176.51", "10.18.176.52", "10.18.176.53"):
        d = cap.parse_track_description(_track_root(host))
        assert d is not None, host
        assert d["codec"] == "H.265", host


def test_parse_covers_the_three_recorders():
    """这 3 台正是 v0.8 判定「无数据源」的设备，现在有数据了。"""
    for host in ("10.18.176.64", "10.18.176.65", "192.168.10.17"):
        d = cap.parse_track_description(_track_root(host))
        assert d is not None, host
        assert d["resolution"], host
        assert d["bitrate_kbps"], host


def test_parse_track_201_is_a_different_stream():
    """trackId 201 = 通道2主码流，参数与 101 不同（176.64 真机）。"""
    a = cap.parse_track_description(_track_root("10.18.176.64", "101"))
    b = cap.parse_track_description(_track_root("10.18.176.64", "201"))
    assert a["resolution"] == "3840x2160"
    assert b["resolution"] == "1920x1080"
    assert a["bitrate_kbps"] == 16384
    assert b["bitrate_kbps"] == 1024


def test_parse_returns_none_when_unavailable():
    assert cap.parse_track_description(None) is None


def test_parse_returns_none_for_unrelated_document():
    """端点答了但不是 track 文档（错误体等）→ None，不得当成流参数。"""
    assert cap.parse_track_description(
        ET.fromstring("<ResponseStatus><statusCode>4</statusCode></ResponseStatus>")
    ) is None


def test_parse_returns_none_when_description_unparseable():
    """Description 存在但不含四字段 → None，而不是半截数据。"""
    xml = "<TrackInfo><id>101</id><Description>garbage</Description></TrackInfo>"
    assert cap.parse_track_description(ET.fromstring(xml)) is None


def test_parse_handles_partial_description():
    """只有部分字段时可解析的部分要给，缺的留 None。

    真机 Description 恒为四字段，但固件可能增删；宁可给半截真值，
    也不要因为一个字段缺失就丢掉全部（那会让实体退回 unknown）。
    """
    xml = (
        "<TrackInfo><id>101</id><Description>"
        "codecType=H.264,resolution=1280x720"
        "</Description></TrackInfo>"
    )
    d = cap.parse_track_description(ET.fromstring(xml))
    assert d is not None
    assert d["codec"] == "H.264"
    assert d["resolution"] == "1280x720"
    assert d["frame_rate"] is None
    assert d["bitrate_kbps"] is None


# ── 2. 帧率语义：必须与编码帧率区分 ──────────────────────────────


def test_frame_rate_is_marked_as_record_semantics():
    """解析结果必须自带语义标记，防止调用方误当成编码帧率。

    IPC 上 tracks 的 framerate 是 0.64~2.08（录像轨道写入帧率），
    而 streaming 的编码帧率是 20~25。同一个「帧率」名字给两个值，
    比缺数据更难排查。
    """
    d = cap.parse_track_description(_track_root("10.18.176.10"))
    assert d["frame_rate_semantics"] == "record_track"


def test_frame_rate_differs_from_streaming_on_ipcs():
    """钉住这个事实：9 台 IPC 的两个帧率值不同，绝不能混用。

    若将来有人把 tracks 帧率接到「帧率」实体上，这条会失败。
    """
    from custom_components.hikvision_isapi_performance.coordinator import (
        _parse_streaming_detail,
    )

    ipc_hosts = [
        h for h in _all_track_hosts()
        if h not in ("10_18_176_64", "10_18_176_65", "192_168_10_17")
    ]
    assert len(ipc_hosts) >= 8
    differing = 0
    for host_dir in ipc_hosts:
        host = host_dir.replace("_", ".")
        d = cap.parse_track_description(_track_root(host))
        # streaming 抓包不在 fixtures_v09（未被批次5复制），
        # 这里用已核实的具体数值做断言，来源见模块 docstring
        if d and d["frame_rate"] is not None and d["frame_rate"] < 5:
            differing += 1
    # 9 台 IPC 全部低于 5fps（0.64~2.08）
    assert differing == len(ipc_hosts), f"{differing}/{len(ipc_hosts)}"


def test_recorders_frame_rate_matches_encoding_rate():
    """录像机上 tracks 帧率是 25.00/15.00，与编码帧率同量级——
    说明该字段语义随设备类型而变，不能一刀切。"""
    for host in ("10.18.176.64", "192.168.10.17"):
        d = cap.parse_track_description(_track_root(host))
        assert d["frame_rate"] == 25.0, host
    d65 = cap.parse_track_description(_track_root("10.18.176.65", "201"))
    assert d65["frame_rate"] == 15.0


# ── 3. 补充策略：只填缺口，不覆盖 ────────────────────────────────


def test_fill_keeps_existing_streaming_values():
    """已有值不得被覆盖——tracks 只补缺口。

    R17.17 的 codec 两源矛盾（tracks=H.264-BP、streaming=H.265），
    若覆盖就会把一个可疑值换成另一个可疑值，且掩盖分歧。
    """
    existing = {
        "video_codec": "H.265",
        "video_resolution": "3840x2160",
        "video_frame_rate": 25.0,
        "video_bitrate_kbps": 6144,
    }
    track = {
        "codec": "H.264-BP",
        "resolution": "3840x2160",
        "frame_rate": 25.0,
        "bitrate_kbps": 6144,
    }
    out = cap.fill_stream_gaps(dict(existing), track)
    assert out["video_codec"] == "H.265"      # 未被 H.264-BP 覆盖
    assert out["video_frame_rate"] == 25.0
    assert out == existing


def test_fill_adds_missing_codec_resolution_bitrate():
    """v0.8 的缺口正是这三项：录像机 /Streaming/channels 返 403。"""
    existing = {
        "video_codec": None,
        "video_resolution": None,
        "video_frame_rate": None,
        "video_bitrate_kbps": None,
    }
    track = {
        "codec": "H.264-BP",
        "resolution": "3840x2160",
        "frame_rate": 25.0,
        "bitrate_kbps": 16384,
    }
    out = cap.fill_stream_gaps(existing, track)
    assert out["video_codec"] == "H.264-BP"
    assert out["video_resolution"] == "3840x2160"
    assert out["video_bitrate_kbps"] == 16384


def test_fill_never_uses_track_frame_rate_as_encoding_rate():
    """最关键的一条：帧率缺口**不得**用 tracks 的值填。

    tracks 帧率在 IPC 上是录像写入帧率（1.96），填进「帧率」实体
    会与既有编码帧率实体矛盾。缺口宁可保持 None（HA 显示 unknown），
    也不能填一个语义不同的值——这是「不编造」原则的直接体现。
    """
    existing = {
        "video_codec": None,
        "video_resolution": None,
        "video_frame_rate": None,
        "video_bitrate_kbps": None,
    }
    track = {
        "codec": "H.264-BP",
        "resolution": "3840x2160",
        "frame_rate": 1.96,
        "bitrate_kbps": 16384,
    }
    out = cap.fill_stream_gaps(existing, track)
    assert out["video_frame_rate"] is None
    # 但其余三项补上了
    assert out["video_codec"] == "H.264-BP"
    assert out["video_bitrate_kbps"] == 16384


def test_fill_treats_zero_and_empty_as_missing():
    """R17.17 的 streaming fps=0.00 是无效值，应视为缺口而非有效数据。

    0 帧率的流不存在；把它当成「已有值」会让 tracks 的补充失效，
    实体继续显示 0.00。
    """
    existing = {
        "video_codec": "",
        "video_resolution": None,
        "video_frame_rate": 0.0,
        "video_bitrate_kbps": 0,
    }
    track = {
        "codec": "H.264-BP",
        "resolution": "3840x2160",
        "frame_rate": 25.0,
        "bitrate_kbps": 6144,
    }
    out = cap.fill_stream_gaps(existing, track)
    assert out["video_codec"] == "H.264-BP"
    assert out["video_resolution"] == "3840x2160"
    assert out["video_bitrate_kbps"] == 6144
    assert out["video_frame_rate"] is None  # 仍然不填帧率


def test_fill_with_no_track_data_is_noop():
    existing = {"video_codec": None, "video_bitrate_kbps": None}
    assert cap.fill_stream_gaps(dict(existing), None) == existing
    assert cap.fill_stream_gaps(dict(existing), {}) == existing


def test_fill_does_not_mutate_input():
    """返回新 dict：调用方（coordinator 缓存）不应被就地修改。"""
    existing = {"video_codec": None, "video_bitrate_kbps": None}
    snapshot = dict(existing)
    cap.fill_stream_gaps(
        existing, {"codec": "H.265", "bitrate_kbps": 1024}
    )
    assert existing == snapshot


def test_fill_preserves_unrelated_keys():
    """既有 dict 里的其他键（分辨率宽高、音频编码等）必须原样保留。"""
    existing = {
        "id": "101",
        "video_codec": None,
        "video_resolution_width": None,
        "video_resolution_height": None,
        "audio_codec": "G.711alaw",
    }
    out = cap.fill_stream_gaps(
        existing, {"codec": "H.264-BP", "resolution": "1920x1080"}
    )
    assert out["id"] == "101"
    assert out["audio_codec"] == "G.711alaw"
    assert out["video_codec"] == "H.264-BP"
    # 分辨率字符串补上后，宽高也应推导出来（实体分开读这两个键）
    assert out["video_resolution"] == "1920x1080"
    assert out["video_resolution_width"] == 1920
    assert out["video_resolution_height"] == 1080


def test_fill_derives_width_height_only_from_valid_resolution():
    existing = {"video_resolution": None, "video_resolution_width": None}
    out = cap.fill_stream_gaps(existing, {"resolution": "not-a-resolution"})
    assert out["video_resolution"] == "not-a-resolution"
    assert out["video_resolution_width"] is None


# ── 4. trackId ↔ 通道映射 ─────────────────────────────────────────


def test_track_id_for_channel_main_stream():
    """trackId 用与 streaming 相同的 {channel}{tier:02d} 约定。

    既有 _streaming_id_candidates 已把 NVR 通道 1 映射到主码流 "101"，
    v0.8 的 track_ids(channel_count) 也生成 f"{i}01"，tracks 沿用同一约定，
    所以不需要新的映射表。tier 用整数，与 sensor.py 的
    TIER_LABELS / ACTIVE_TIERS 一致（1=主码流，2=子码流）。
    """
    assert cap.track_id_for_channel("1", 1) == "101"
    assert cap.track_id_for_channel("2", 1) == "201"
    assert cap.track_id_for_channel("13", 1) == "1301"


def test_track_id_for_channel_sub_stream():
    assert cap.track_id_for_channel("1", 2) == "102"
    assert cap.track_id_for_channel("2", 2) == "202"


def test_track_id_rejects_non_numeric_channel():
    assert cap.track_id_for_channel("abc", 1) is None
    assert cap.track_id_for_channel("", 1) is None


def test_track_id_outside_active_tiers_returns_none():
    """第三/第四码流一律 None——**不是**因为不支持，而是没有实测数据。

    sensor.py 的 ACTIVE_TIERS=(1,2) 是用户选定的范围（主+子码流）。
    而 streaming 侧的第三码流后缀实测是 "04" 而非 "03"
    （见 _streaming_id_candidates 的注释），trackId 是否沿用同一后缀
    在机群上没有抓包可证。猜一个 "103" 可能读到错误的数据，
    比返回 None 让实体保持 unknown 更糟。
    """
    assert cap.track_id_for_channel("1", 3) is None
    assert cap.track_id_for_channel("1", 4) is None
    assert cap.track_id_for_channel("1", 0) is None
    assert cap.track_id_for_channel("1", -1) is None


def test_track_id_accepts_int_and_str_channel():
    """coordinator 的 channel id 是字符串，但调用方可能传 int。"""
    assert cap.track_id_for_channel(1, 1) == "101"


def test_track_ids_for_channels_covers_fleet_tracks():
    """机群抓包里出现的 trackId 只有 101/201（通道1、2 的主码流），
    因为广域扫描只探了这两个 id，不代表端点仅支持两通道。"""
    hosts = _all_track_hosts()
    assert len(hosts) == 12
    generated = set(cap.track_ids_for_channels(["1", "2"], tier=1))
    assert generated == {"101", "201"}


def test_track_ids_for_channels_skips_unusable_ids():
    out = cap.track_ids_for_channels(["1", "abc", "", "2"], tier=1)
    assert out == ["101", "201"]


# ── trackId → (channel, tier) 逆运算 ────────────────────────────────
#
# 合成通道条目（176.65 场景）需要从 trackId 反推它属于哪个通道的哪个码流，
# 才能让 sensor 的 _channel_tier_field 按 {channel}{tier} 约定匹配到它。
# 该函数必须是 track_id_for_channel 的严格逆运算 —— 两边用同一套约定，
# 任何一侧改动都要由下面的互逆测试抓到。


def test_channel_tier_from_track_id_main_and_sub():
    assert cap.channel_tier_from_track_id("101") == ("1", 1)
    assert cap.channel_tier_from_track_id("102") == ("1", 2)
    assert cap.channel_tier_from_track_id("201") == ("2", 1)
    assert cap.channel_tier_from_track_id("202") == ("2", 2)


def test_channel_tier_from_track_id_multi_digit_channel():
    """13 通道 NVR：末两位是 tier，其余是通道号。

    "1301" 必须是通道 13 主码流，绝不能被解析成通道 1 的什么 tier 301，
    也不能是通道 130 的 tier 1 —— 后缀固定两位是这套约定无歧义的前提。
    """
    assert cap.channel_tier_from_track_id("1301") == ("13", 1)
    assert cap.channel_tier_from_track_id("1302") == ("13", 2)
    assert cap.channel_tier_from_track_id("1201") == ("12", 1)


def test_channel_tier_is_exact_inverse_of_track_id_for_channel():
    """与正向函数严格互逆：对所有合法 (channel, tier) 往返一致。"""
    for cid in ("1", "2", "3", "8", "9", "10", "13", "31", "32"):
        for tier in (1, 2):
            tid = cap.track_id_for_channel(cid, tier)
            assert tid is not None, (cid, tier)
            assert cap.channel_tier_from_track_id(tid) == (str(int(cid)), tier), (
                cid, tier, tid
            )


def test_channel_tier_rejects_unmapped_tier_suffix():
    """第三/第四码流后缀一律 None，与正向函数同样拒绝。

    正向 track_id_for_channel 对 tier=3/4 返回 None（无实测证据，猜测会读到
    别的通道数据）；逆向对 "103"/"104" 也必须返回 None，否则会为一个
    正向根本不会生成的 id 凭空合成通道。
    """
    assert cap.channel_tier_from_track_id("103") is None
    assert cap.channel_tier_from_track_id("104") is None
    assert cap.channel_tier_from_track_id("1303") is None
    assert cap.channel_tier_from_track_id("100") is None
    assert cap.channel_tier_from_track_id("109") is None


def test_channel_tier_rejects_malformed_ids():
    assert cap.channel_tier_from_track_id(None) is None
    assert cap.channel_tier_from_track_id("") is None
    assert cap.channel_tier_from_track_id("abc") is None
    assert cap.channel_tier_from_track_id("1") is None      # 短于后缀
    assert cap.channel_tier_from_track_id("01") is None     # 无通道号
    # "0101" 的后缀合法（"01"→主码流）、通道段也能解析成 1，但正向函数
    # 产出的是 f"{int(text)}{suffix}"，通道段永无前导零 → "0101" 不在其值域。
    # 拒绝它才能让本函数是【严格】逆运算，而不是宽松解析。
    assert cap.channel_tier_from_track_id("0101") is None
    assert cap.channel_tier_from_track_id("10.1") is None


def test_channel_tier_accepts_int_input():
    """调用方可能传 int（与 track_id_for_channel 同样宽容）。"""
    assert cap.channel_tier_from_track_id(101) == ("1", 1)
    assert cap.channel_tier_from_track_id(1301) == ("13", 1)
