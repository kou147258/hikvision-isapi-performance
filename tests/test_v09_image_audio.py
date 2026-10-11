"""v0.9 批次4：整块图像配置的读写 + 双向语音配置解析。

真机实测依据（11 台有 Image/channels/1，12 台有 TwoWayAudio）：

Image/channels/{id} 整块文档
  IPC（176.10）4405 字节，含 30+ 个可调字段：ImageFlip / IrcutFilter /
  Exposure / powerLineFrequency / PTZ / FocusConfiguration /
  LensInitialization / DSS / ZoomLimit / Iris / CaptureMode / ImageFreeze /
  proportionalpan / LaserLight / WDR / BLC / NoiseReduce / WhiteBalance /
  Sharpness / Gain / Shutter / Color / Dehaze / HLC / EIS / SupplementLight。
  NVR 176.64 只有 363 字节：id / inputPort / Color 三项 /
  enableImageLossDetection。
  → 解析必须按字段存在性门控，NVR 只有 Color 三个滑块，绝不能建出 30 个
    永远读不到值的控件。

  为什么走整块而不是子端点：广域写探测实测，
  /Image/channels/1/Brightness、/Contrast、/Saturation、/Hue、
  /exposureParam、/BacklightCompensation、/NoiseRemoval、/defog、/osd、
  /PrivacyMask、/DayNight 在 8 台 IPC 上返回 403（176.13/18 明确 403），
  只有 /Sharpness、/WhiteBalance、/IrCutFilter 三个子端点广泛可用。
  而整块端点 9/11 台可写（176.51 返 PUT_403）。所以可写控件统一走整块。

  子端点各自带独立 xmlns，且每个子块在整块文档里也重复声明
  xmlns（见 fixture 第 6/9/17 行），剥离命名空间后才能用普通标签查找。

TwoWayAudio（12/12 全覆盖）
  root=<TwoWayAudioChannelList> → <TwoWayAudioChannel>
  id=1 / enabled=false / audioCompressionType=G.711alaw /
  speakerVolume=50 / microphoneVolume=100 / noisereduce=false /
  audioInputType=LineIn
  → speakerVolume 与 microphoneVolume 是两个独立音量，实体必须分开。

写回契约（最关键的一条）
  整块文档有 30+ 个字段，写回时必须只改目标 path，其余原值保留。
  手工拼一个最小文档会把用户的白平衡、曝光、降噪、补光等全部设置
  重置为设备默认值——这类破坏不可见且不可逆。
"""

from __future__ import annotations

import sys
from pathlib import Path
from xml.etree import ElementTree as ET

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import tests.conftest  # noqa: F401  installs the HA stubs

from custom_components.hikvision_isapi_performance import capabilities as cap

FIX = Path(__file__).resolve().parent / "fixtures_v09"

IPC = "10.18.176.10"
NVR = "10.18.176.64"


def _raw(host: str, code: str) -> str:
    files = sorted(FIX.glob(f"{host.replace('.', '_')}__{code}__*.xml"))
    assert files, f"missing fixture {host} {code}"
    return files[0].read_text(encoding="utf-8", errors="replace")


def _root(host: str, code: str) -> ET.Element:
    return ET.fromstring(cap._strip_xmlns(_raw(host, code)))


# ── 1. 整块图像配置读取 ───────────────────────────────────────────


def test_parse_image_channel_reads_ipc_fields():
    """176.10 真机值：锐度 50、白平衡红/蓝 50、WDRLevel 50、亮度 50。"""
    img = cap.parse_image_channel(_root(IPC, "H_img"))
    assert img is not None
    assert img["Sharpness/SharpnessLevel"] == 50
    assert img["WhiteBalance/WhiteBalanceRed"] == 50
    assert img["WhiteBalance/WhiteBalanceBlue"] == 50
    assert img["WDR/WDRLevel"] == 50
    assert img["Color/brightnessLevel"] == 50


def test_parse_image_channel_reads_enum_and_string_fields():
    """非数值字段按原文返回：模式类是字符串。"""
    img = cap.parse_image_channel(_root(IPC, "H_img"))
    assert img["WDR/mode"] == "close"
    assert img["WhiteBalance/WhiteBalanceStyle"] == "auto"
    assert img["IrcutFilter/IrcutFilterType"] == "auto"
    assert img["NoiseReduce/mode"] == "general"
    assert img["Dehaze/DehazeMode"] == "close"
    assert img["Shutter/ShutterLevel"] == "1/25"


def test_parse_image_channel_reads_bool_fields():
    img = cap.parse_image_channel(_root(IPC, "H_img"))
    assert img["BLC/enabled"] is False
    assert img["EIS/enabled"] is False
    assert img["PTZ/enabled"] is True
    assert img["ImageFlip/enabled"] is False


def test_parse_image_channel_nvr_has_only_color():
    """176.64 只有 Color 三项——这是实体门控的依据。"""
    img = cap.parse_image_channel(_root(NVR, "H_img"))
    assert img is not None
    assert img["Color/brightnessLevel"] == 50
    assert img["Color/contrastLevel"] == 50
    assert img["Color/saturationLevel"] == 50
    # NVR 完全没有这些块
    assert "Sharpness/SharpnessLevel" not in img
    assert "WhiteBalance/WhiteBalanceRed" not in img
    assert "WDR/WDRLevel" not in img


def test_parse_image_channel_keys_match_capabilities_paths():
    """整块文档的键必须与 parse_image_capabilities 的 path 同构，
    否则「按值域建控件、按 path 读当前值」这套设计对不上。"""
    img = cap.parse_image_channel(_root(IPC, "H_img"))
    domains = cap.parse_image_capabilities(_root(IPC, "I_imgcaps"))
    assert domains is not None
    # 值域里每个 path，只要能解析出当前值，就应在整块解析结果里
    overlap = [p for p in domains if p in img]
    assert len(overlap) >= 8, f"重叠过少: {sorted(domains)[:12]}"


def test_parse_image_channel_returns_none_when_unavailable():
    assert cap.parse_image_channel(None) is None


def test_parse_image_channel_rejects_unrelated_document():
    """端点答了但不是 ImageChannel → 不得当成图像配置解析。"""
    assert cap.parse_image_channel(
        ET.fromstring("<ResponseStatus><statusCode>4</statusCode></ResponseStatus>")
    ) is None


def test_parse_image_channel_zero_is_real_value():
    """176.10 真机：LaserLight/brightnessLevel=0、Gain/GainLevel=0、HLC/HLCLevel=0。
    0 是真实读数，不得当作缺失丢弃。"""
    img = cap.parse_image_channel(_root(IPC, "H_img"))
    assert img["LaserLight/brightnessLevel"] == 0
    assert img["Gain/GainLevel"] == 0
    assert img["HLC/HLCLevel"] == 0


def test_parse_image_channel_omits_empty_values():
    """空值标签应解析为 None（键存在、值未知），与「字段缺失」（键不存在）区分。

    真机核实（2026-10-11）：R17.17 的【整块】H_img 文档里没有任何空值标签，
    它只有 <ImageFlip><enabled>false</enabled></ImageFlip>；带 opt= 且值为空的
    <ImageFlipStyle> 只出现在【capabilities】文档里（那是批次2 parse_image_capabilities
    已覆盖的情形）。所以这里用构造 XML 测整块文档的空值语义，
    并如实断言 R17.17 的整块文档不含该字段。
    """
    img = cap.parse_image_channel(_root("192.168.10.17", "H_img"))
    assert img is not None
    assert "ImageFlip/ImageFlipStyle" not in img  # 整块文档确实没有它
    assert img["ImageFlip/enabled"] is False      # 但有 enabled

    # 空值语义：键存在但值为 None
    empty = ET.fromstring(
        "<ImageChannel><Color><brightnessLevel></brightnessLevel>"
        "<contrastLevel>50</contrastLevel></Color></ImageChannel>"
    )
    parsed = cap.parse_image_channel(empty)
    assert "Color/brightnessLevel" in parsed
    assert parsed["Color/brightnessLevel"] is None
    assert parsed["Color/contrastLevel"] == 50


# ── 2. 整块图像配置写回（最关键）─────────────────────────────────


def test_build_image_body_changes_only_target_numeric():
    """改锐度，其余 30+ 字段必须原值保留。"""
    raw = _raw(IPC, "H_img")
    body = cap.build_image_channel_body(
        raw, "Sharpness/SharpnessLevel", 88
    )
    img = cap.parse_image_channel(ET.fromstring(body))
    assert img["Sharpness/SharpnessLevel"] == 88
    # 其余字段不变
    assert img["WhiteBalance/WhiteBalanceRed"] == 50
    assert img["WDR/WDRLevel"] == 50
    assert img["Gain/GainLevel"] == 0
    assert img["Color/brightnessLevel"] == 50
    assert img["Dehaze/DehazeLevel"] == 50
    assert img["Shutter/ShutterLevel"] == "1/25"


def test_build_image_body_changes_only_target_enum():
    raw = _raw(IPC, "H_img")
    body = cap.build_image_channel_body(raw, "WDR/mode", "open")
    img = cap.parse_image_channel(ET.fromstring(body))
    assert img["WDR/mode"] == "open"
    assert img["WDR/WDRLevel"] == 50          # 同块内另一字段保留
    assert img["Dehaze/DehazeMode"] == "close"  # 另一块的同名语义字段不受影响


def test_build_image_body_changes_only_target_bool():
    raw = _raw(IPC, "H_img")
    body = cap.build_image_channel_body(raw, "BLC/enabled", True)
    img = cap.parse_image_channel(ET.fromstring(body))
    assert img["BLC/enabled"] is True
    assert img["EIS/enabled"] is False
    assert img["PTZ/enabled"] is True


def test_build_image_body_preserves_document_size():
    """写回不得丢字段：元素数量应与原文一致。"""
    raw_root = ET.fromstring(cap._strip_xmlns(_raw(IPC, "H_img")))
    before = len(list(raw_root.iter()))
    body = cap.build_image_channel_body(
        _raw(IPC, "H_img"), "Color/brightnessLevel", 70
    )
    after = len(list(ET.fromstring(body).iter()))
    assert after == before


def test_build_image_body_distinguishes_same_named_tags():
    """多个块都有 <mode>/<enabled>/<brightnessLevel>：必须按 path 精确定位。
    真机同时存在 WDR/mode、NoiseReduce/mode、Dehaze/DehazeMode、
    CaptureMode/mode、LaserLight/mode、SupplementLight/mode。"""
    raw = _raw(IPC, "H_img")
    body = cap.build_image_channel_body(raw, "NoiseReduce/mode", "expert")
    img = cap.parse_image_channel(ET.fromstring(body))
    assert img["NoiseReduce/mode"] == "expert"
    assert img["WDR/mode"] == "close"            # 未被误改
    assert img["Dehaze/DehazeMode"] == "close"
    assert img["CaptureMode/mode"] == "close"
    assert img["SupplementLight/mode"] == "auto"
    assert img["LaserLight/mode"] == "manual"


def test_build_image_body_preserves_laser_brightness_when_writing_color():
    """LaserLight/brightnessLevel 与 Color/brightnessLevel 同名标签，
    写一个不得影响另一个。"""
    raw = _raw(IPC, "H_img")
    body = cap.build_image_channel_body(raw, "Color/brightnessLevel", 90)
    img = cap.parse_image_channel(ET.fromstring(body))
    assert img["Color/brightnessLevel"] == 90
    assert img["LaserLight/brightnessLevel"] == 0


def test_build_image_body_rejects_missing_path():
    """设备没有该字段时不得凭空创建块（会被 400 拒绝，或悄悄加进配置）。"""
    import pytest
    raw = _raw(NVR, "H_img")  # NVR 没有 Sharpness 块
    with pytest.raises(ValueError):
        cap.build_image_channel_body(raw, "Sharpness/SharpnessLevel", 50)


def test_build_image_body_rejects_empty_document():
    import pytest
    with pytest.raises(ValueError):
        cap.build_image_channel_body("", "Color/brightnessLevel", 50)
    with pytest.raises(ValueError):
        cap.build_image_channel_body("not xml", "Color/brightnessLevel", 50)


def test_build_image_body_preserves_id_and_inputport():
    """整块文档的 id/inputPort 是设备身份，写回不得改动。"""
    body = cap.build_image_channel_body(
        _raw(IPC, "H_img"), "Sharpness/SharpnessLevel", 30
    )
    root = ET.fromstring(body)
    assert root.findtext("id") == "1"
    assert root.findtext("videoInputID") == "1"


def test_build_image_body_roundtrip_is_idempotent_for_same_value():
    """写入相同值应得到等价文档（不引入无意义变更）。"""
    raw = _raw(IPC, "H_img")
    body = cap.build_image_channel_body(raw, "Sharpness/SharpnessLevel", 50)
    img_before = cap.parse_image_channel(_root(IPC, "H_img"))
    img_after = cap.parse_image_channel(ET.fromstring(body))
    assert img_before == img_after


# ── 3. 双向语音解析 ───────────────────────────────────────────────


def test_two_way_audio_parses_real_values():
    """176.10 真机：喇叭 50、麦克风 100、enabled=false、降噪=false。"""
    a = cap.parse_two_way_audio(_root(IPC, "J_audio"))
    assert a is not None
    assert len(a) == 1
    ch = a[0]
    assert ch["id"] == "1"
    assert ch["enabled"] is False
    assert ch["speaker_volume"] == 50
    assert ch["microphone_volume"] == 100
    assert ch["noise_reduce"] is False
    assert ch["compression_type"] == "G.711alaw"
    assert ch["input_type"] == "LineIn"


def test_two_way_audio_available_on_all_twelve_devices():
    """12/12 端点可用——但字段覆盖分三层，必须逐字段门控。

    真机矩阵（2026-10-11 核实，verify_v09_audio_matrix.py）：
      9 台 IPC   ：1 通道，有 speakerVolume；其中仅 4 台（176.10/12/16/17）
                   还有 microphoneVolume
      176.64/65  ：各 2 通道，只有 id/enabled/compressionType
      R17.17     ：3 通道，同样无音量字段
    → 音量滑块只能在有该字段的通道上创建，录像机建开关不建滑块。
    """
    files = sorted(FIX.glob("*__J_audio__*.xml"))
    assert len(files) == 12
    for f in files:
        root = ET.fromstring(cap._strip_xmlns(f.read_text(encoding="utf-8", errors="replace")))
        parsed = cap.parse_two_way_audio(root)
        assert parsed, f.name
        # 每台每通道都必须有 id 与 compression_type（最低公共字段）
        for ch in parsed:
            assert ch["id"], f.name
            assert ch["compression_type"], f.name


def test_two_way_audio_channel_count_varies_by_device():
    """通道数：9 台 IPC=1，176.64/65=2，R17.17=3 → 实体必须逐通道生成。"""
    def n_channels(host: str) -> int:
        root = _root(host, "J_audio")
        return len(cap.parse_two_way_audio(root))

    assert n_channels(IPC) == 1
    assert n_channels("10.18.176.64") == 2
    assert n_channels("10.18.176.65") == 2
    assert n_channels("192.168.10.17") == 3


def test_two_way_audio_recorders_have_no_volume_fields():
    """3 台录像机完全没有音量字段——这是滑块门控的直接依据。

    若不看字段存在性就建滑块，这 3 台会得到永远 unknown 的控件，
    正是本项目反复修掉的那类缺陷。
    """
    for host in ("10.18.176.64", "10.18.176.65", "192.168.10.17"):
        for ch in cap.parse_two_way_audio(_root(host, "J_audio")):
            assert ch["speaker_volume"] is None, host
            assert ch["microphone_volume"] is None, host
            assert ch["noise_reduce"] is None, host
            assert ch["enabled"] is not None, host  # 开关仍可建


def test_two_way_audio_microphone_volume_only_on_four_devices():
    """microphoneVolume 比 speakerVolume 更稀有：仅 4/12 台。

    两个音量必须分别门控——只看「有没有音量」会让 5 台 IPC
    （176.13/18/51/52/53）得到读不到值的麦克风滑块。
    """
    with_mic = []
    with_speaker_only = []
    for f in sorted(FIX.glob("*__J_audio__*.xml")):
        host = f.name.split("__")[0]
        root = ET.fromstring(cap._strip_xmlns(f.read_text(encoding="utf-8", errors="replace")))
        ch = cap.parse_two_way_audio(root)[0]
        if ch["microphone_volume"] is not None:
            with_mic.append(host)
        elif ch["speaker_volume"] is not None:
            with_speaker_only.append(host)
    assert len(with_mic) == 4
    assert len(with_speaker_only) == 5


def test_two_way_audio_compression_type_varies():
    """压缩格式因设备而异：alaw / AAC / ulaw 三种都出现 → 值域不可硬编码。"""
    seen = set()
    for f in sorted(FIX.glob("*__J_audio__*.xml")):
        root = ET.fromstring(cap._strip_xmlns(f.read_text(encoding="utf-8", errors="replace")))
        for ch in cap.parse_two_way_audio(root):
            seen.add(ch["compression_type"])
    assert "G.711alaw" in seen
    assert "AAC" in seen          # 176.52
    assert "G.711ulaw" in seen    # 176.64 / 176.65


def test_two_way_audio_speaker_and_microphone_are_independent():
    """两个音量必须分开：真机上一个是 50、一个是 100。"""
    ch = cap.parse_two_way_audio(_root(IPC, "J_audio"))[0]
    assert ch["speaker_volume"] != ch["microphone_volume"]


def test_two_way_audio_returns_none_when_unavailable():
    assert cap.parse_two_way_audio(None) is None


def test_two_way_audio_rejects_unrelated_document():
    assert cap.parse_two_way_audio(
        ET.fromstring("<Audio><volume>1</volume></Audio>")
    ) is None


def test_two_way_audio_multiple_channels():
    """通道数因设备而异，解析必须返回列表而非单个。"""
    xml = """<TwoWayAudioChannelList>
      <TwoWayAudioChannel><id>1</id><enabled>true</enabled>
        <speakerVolume>30</speakerVolume><microphoneVolume>40</microphoneVolume>
      </TwoWayAudioChannel>
      <TwoWayAudioChannel><id>2</id><enabled>false</enabled>
        <speakerVolume>50</speakerVolume><microphoneVolume>60</microphoneVolume>
      </TwoWayAudioChannel>
    </TwoWayAudioChannelList>"""
    a = cap.parse_two_way_audio(ET.fromstring(xml))
    assert [c["id"] for c in a] == ["1", "2"]
    assert a[1]["speaker_volume"] == 50


def test_build_two_way_audio_body_changes_only_target_field():
    """改喇叭音量不得动麦克风音量、压缩格式、降噪开关。"""
    raw = _raw(IPC, "J_audio")
    body = cap.build_two_way_audio_body(raw, channel_id="1", speaker_volume=75)
    a = cap.parse_two_way_audio(ET.fromstring(body))
    assert a[0]["speaker_volume"] == 75
    assert a[0]["microphone_volume"] == 100
    assert a[0]["compression_type"] == "G.711alaw"
    assert a[0]["noise_reduce"] is False
    assert a[0]["enabled"] is False


def test_build_two_way_audio_body_toggles_enabled():
    raw = _raw(IPC, "J_audio")
    body = cap.build_two_way_audio_body(raw, channel_id="1", enabled=True)
    a = cap.parse_two_way_audio(ET.fromstring(body))
    assert a[0]["enabled"] is True
    assert a[0]["speaker_volume"] == 50  # 音量保留


def test_build_two_way_audio_body_toggles_noise_reduce():
    raw = _raw(IPC, "J_audio")
    body = cap.build_two_way_audio_body(raw, channel_id="1", noise_reduce=True)
    a = cap.parse_two_way_audio(ET.fromstring(body))
    assert a[0]["noise_reduce"] is True
    assert a[0]["enabled"] is False


def test_build_two_way_audio_body_targets_specific_channel():
    xml = """<TwoWayAudioChannelList>
      <TwoWayAudioChannel><id>1</id><enabled>true</enabled>
        <speakerVolume>30</speakerVolume><microphoneVolume>40</microphoneVolume>
      </TwoWayAudioChannel>
      <TwoWayAudioChannel><id>2</id><enabled>false</enabled>
        <speakerVolume>50</speakerVolume><microphoneVolume>60</microphoneVolume>
      </TwoWayAudioChannel>
    </TwoWayAudioChannelList>"""
    body = cap.build_two_way_audio_body(xml, channel_id="2", speaker_volume=99)
    a = {c["id"]: c for c in cap.parse_two_way_audio(ET.fromstring(body))}
    assert a["2"]["speaker_volume"] == 99
    assert a["1"]["speaker_volume"] == 30  # 通道1不受影响


def test_build_two_way_audio_body_needs_a_field():
    import pytest
    with pytest.raises(ValueError):
        cap.build_two_way_audio_body(_raw(IPC, "J_audio"), channel_id="1")


def test_build_two_way_audio_body_rejects_empty_document():
    import pytest
    with pytest.raises(ValueError):
        cap.build_two_way_audio_body("", channel_id="1", speaker_volume=10)


def test_two_way_audio_volume_domain_is_standard():
    """音量值域是海康标准 0..100，与 DSCP 的 0..63 不同。"""
    assert cap.TWO_WAY_AUDIO_VOLUME_MIN == 0
    assert cap.TWO_WAY_AUDIO_VOLUME_MAX == 100
