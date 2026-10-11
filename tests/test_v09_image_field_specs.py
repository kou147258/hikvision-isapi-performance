"""v0.9 批次4：图像字段规格表（展示层）的完整性验证。

这张表的风险不是「写错会崩」，而是「漏了不报错」：
  * 漏一个 path 的标签 → HA 界面显示 "NoiseReduce/GeneralMode/generalLevel"
    这样的原始路径，难看但能用，没人会发现
  * 漏一个 enum token 的映射 → 下拉框显示 "IrisFirst" 而不是"光圈优先"

所以本文件的测试全部拿真机抓包枚举出的 path / token 去对照表，
确保零遗漏；分层数量与实测矩阵对齐。

真机依据（2026-10-11 核实，dump_v09_image_paths.py）：
  * 11 台设备共 65 个不同 path 有可写值域
  * ≥6 台支持的 28 个 → 默认启用；<6 台的 37 个 → 默认禁用
  * 阈值 6 落在 SupplementLight/supplementLightMode(6) 与
    Color/grayScale/grayScaleMode(5) 之间，是实测切分点
  * BLC/enabled 的 kind 跨设备不一致：9 台 bool、1 台（176.18）enum
    且该设备把 true 拼成 'ture'
  * Exposure/OverexposeSuppress/hightLightDistanceLevel 的 'hight' 是
    设备自己的拼写，是线格式，不得"修正"
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import tests.conftest  # noqa: F401  installs the HA stubs

from custom_components.hikvision_isapi_performance import (  # noqa: E402
    capabilities as cap,
)
from custom_components.hikvision_isapi_performance import image_fields as spec  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures_v09"


def _domains(host_dir: str) -> dict[str, dict]:
    files = sorted(FIX.glob(f"{host_dir}__I_imgcaps__*.xml"))
    assert files, f"missing imgcaps for {host_dir}"
    root = ET.fromstring(
        cap._strip_xmlns(files[0].read_text(encoding="utf-8", errors="replace"))
    )
    return cap.parse_image_capabilities(root) or {}


def _all_hosts() -> list[str]:
    return sorted({f.name.split("__")[0] for f in FIX.glob("*__I_imgcaps__*.xml")})


def _all_paths() -> Counter:
    support: Counter[str] = Counter()
    for h in _all_hosts():
        for p in _domains(h):
            support[p] += 1
    return support


# ── 1. 零遗漏：真机出现的每个 path 都必须有标签 ──────────────────


def test_every_real_path_has_a_chinese_label():
    """65 个真机 path 全部有标签，且不等于原始路径（否则等于没标）。"""
    support = _all_paths()
    assert len(support) == 65, f"path 数变化了: {len(support)}"
    missing = []
    for p in support:
        label = spec.image_field_label(p)
        if label == p or label == p.rsplit("/", 1)[-1] and p in spec.known_image_paths():
            missing.append(p)
    assert not missing, f"这些 path 只有回退标签，缺中文标签: {missing}"


def test_every_real_path_is_in_the_spec_table():
    """不允许靠回退兜底：真机 path 必须显式登记。"""
    support = _all_paths()
    known = set(spec.known_image_paths())
    untabled = sorted(set(support) - known)
    assert not untabled, f"未登记的 path: {untabled}"


def test_every_real_path_has_an_icon():
    support = _all_paths()
    no_icon = [p for p in support if not spec.image_field_icon(p)]
    assert not no_icon, f"缺图标: {no_icon}"


def test_spec_table_has_no_stale_entries():
    """表里不得有真机不存在的 path——那是旧固件残留，会误导维护者。"""
    support = _all_paths()
    stale = sorted(set(spec.known_image_paths()) - set(support))
    assert not stale, f"表中多余（真机未出现）的 path: {stale}"


# ── 2. 分层：与实测支持台数对齐 ───────────────────────────────────


def test_tier_split_matches_measured_support():
    """28 core / 37 extra，且分界线就是 6 台。"""
    support = _all_paths()
    core = [p for p, n in support.items() if spec.is_core_image_field(p)]
    extra = [p for p, n in support.items() if not spec.is_core_image_field(p)]
    assert len(core) == 28, f"core 数变化: {len(core)}"
    assert len(extra) == 37, f"extra 数变化: {len(extra)}"


def test_threshold_is_a_real_cut_not_arbitrary():
    """阈值 6 必须真的落在两台设备之间：
    有 path 恰好 6 台（core），也有恰好 5 台（extra）。"""
    assert spec.CORE_SUPPORT_THRESHOLD == 6
    support = _all_paths()
    assert any(n == 6 for n in support.values()), "没有恰好 6 台的 path，阈值可疑"
    assert any(n == 5 for n in support.values()), "没有恰好 5 台的 path，阈值可疑"


def test_recorded_support_matches_recounted_fleet():
    """表里记录的 support 数必须与重新统计的真机数一致。

    这条防止表被手改后与真机脱节：标签错了能看见，support 数错了
    只会让分层悄悄错位，实体默认启用/禁用状态与预期不符。
    """
    support = _all_paths()
    for p in spec.known_image_paths():
        assert spec.image_field_support(p) == support[p], (
            f"{p}: 表记录 {spec.image_field_support(p)} 台，真机 {support[p]} 台"
        )


def test_is_core_respects_explicit_support_argument():
    """未登记 path 用实测支持数判定，不因缺标签就被隐藏。"""
    assert spec.is_core_image_field("Unknown/field", support=11) is True
    assert spec.is_core_image_field("Unknown/field", support=2) is False
    # 未登记且无 support → 0 → extra
    assert spec.is_core_image_field("Unknown/field") is False


def test_core_paths_are_all_genuinely_widely_supported():
    """反向核对：每个 core path 至少 6 台支持。"""
    support = _all_paths()
    for p in support:
        if spec.is_core_image_field(p):
            assert support[p] >= 6, f"{p} 只有 {support[p]} 台却是 core"


# ── 3. enum 显示映射：零遗漏 ─────────────────────────────────────


def test_every_real_enum_option_has_display_text():
    """真机所有 enum token 都要有映射，否则下拉框显示原始英文。

    先前用 ``isalpha()``/``islower()`` 猜"疑似漏映射"，结果漏报了三个真实
    缺失项：auto1/auto2（含数字，被 isalpha 排除）、Region（大写开头，被
    islower 排除）。启发式猜不准，改成显式白名单：只有本身可读的 token
    （快门分数、倍率、纯数值、分辨率串）才允许原样透传，其余未映射即失败。
    """
    # 本身可读、按约定不翻译的 token 形态
    def is_readable_passthrough(token: str) -> bool:
        # 快门速度 1/25、1/1000
        if re.fullmatch(r"\d+/\d+", token):
            return True
        # DSS 倍率 *2、*1.25
        if re.fullmatch(r"\*\d+(\.\d+)?", token):
            return True
        # 纯数值：对焦限制 600、光圈 160、变倍 32、日夜等级 1..7
        if re.fullmatch(r"\d+", token):
            return True
        # 抓拍分辨率串 1920*1080@30fps
        if re.fullmatch(r"\d+\*\d+@\d+fps", token):
            return True
        return False

    problems = []
    for h in _all_hosts():
        for p, d in _domains(h).items():
            if d["kind"] != "enum":
                continue
            for opt in d["options"]:
                label = spec.enum_option_label(opt)
                assert label, f"{p} 的选项 {opt!r} 显示文本为空"
                if label == opt and not is_readable_passthrough(opt):
                    problems.append(f"{p}: {opt!r}")
    assert not problems, f"漏映射的 token: {sorted(set(problems))}"


def test_enum_labels_preserve_order_and_are_complete():
    """批量映射保序且逐项覆盖。"""
    options = ["close", "open", "auto"]
    labels = spec.enum_option_labels(options)
    assert list(labels) == options
    assert labels == {"close": "关闭", "open": "开启", "auto": "自动"}


def test_readable_tokens_pass_through_unchanged():
    """快门/倍率/数值类 token 本就可读，不得被强行翻译。"""
    for opt in ("1/25", "1/1000", "*2", "600", "10"):
        assert spec.enum_option_label(opt) == opt


def test_known_mode_tokens_are_translated():
    cases = {
        "close": "关闭",
        "IrisFirst": "光圈优先",
        "ShutterFirst": "快门优先",
        "LEFTRIGHT": "左右翻转",
        "UPDOWN": "上下翻转",
        "50hz": "50 Hz",
        "irLight": "红外灯",
        "colorVuWhiteLight": "白光",
        "eventIntelligence": "智能",
        "SEMIAUTOMATIC": "半自动",
        "sodiumlight": "钠灯",
        "eventTrigger": "事件触发",
    }
    for token, expected in cases.items():
        assert spec.enum_option_label(token) == expected, token


# ── 4. 固件拼写错误：显示与线格式必须分离 ────────────────────────


def test_blc_typo_option_displays_correct_word():
    """176.18 把 true 拼成 'ture'：界面显示"开启"，不显示拼错的词。"""
    domains = _domains("10_18_176_18")
    blc = domains["BLC/enabled"]
    assert blc["kind"] == "enum"
    assert "ture" in blc["options"]
    assert spec.enum_option_label("ture") == "开启"
    assert "ture" not in spec.enum_option_label("ture")


def test_blc_typo_option_writes_back_verbatim():
    """但写回必须原样发 'ture'——设备只认这个拼写。

    这是显示层与线格式唯一故意分歧的地方。若这里"顺手修正"成 true，
    该设备的背光补偿开关会永远写失败。
    """
    files = sorted(FIX.glob("10_18_176_18__H_img__*.xml"))
    assert files
    raw = files[0].read_text(encoding="utf-8", errors="replace")
    body = cap.build_image_channel_body(raw, "BLC/enabled", "ture")
    assert "ture" in body
    img = cap.parse_image_channel(ET.fromstring(body))
    assert img["BLC/enabled"] == "ture"


def test_blc_kind_differs_across_devices_so_dispatch_must_be_runtime():
    """BLC/enabled 在 9 台是 bool、1 台是 enum → 实体类型必须运行时按
    domain.kind 分派，静态表决定不了。这条把这个约束钉住。"""
    kinds: defaultdict[str, Counter] = defaultdict(Counter)
    for h in _all_hosts():
        d = _domains(h).get("BLC/enabled")
        if d is not None:
            kinds["BLC/enabled"][d["kind"]] += 1
    assert kinds["BLC/enabled"]["bool"] == 9
    assert kinds["BLC/enabled"]["enum"] == 1


def test_hight_spelling_is_preserved_as_wire_path():
    """'hightLightDistanceLevel' 的拼写是设备线格式，不得修正。"""
    wire = "Exposure/OverexposeSuppress/hightLightDistanceLevel"
    assert wire in spec.known_image_paths()
    # 有中文标签，说明它被当作正常字段对待而非当成笔误忽略
    assert spec.image_field_label(wire) == "高光距离等级"
    # 修正拼写后的 path 不在表里——防止有人"顺手改对"
    assert "Exposure/OverexposeSuppress/highLightDistanceLevel" not in (
        spec.known_image_paths()
    )


def test_hight_path_exists_on_the_device_that_advertises_it():
    """核实它确实是真机 path，不是我们凭空造的。"""
    found = [h for h in _all_hosts() if "Exposure/OverexposeSuppress/hightLightDistanceLevel" in _domains(h)]
    assert len(found) == 1


# ── 5. 回退行为 ──────────────────────────────────────────────────


def test_unknown_path_falls_back_to_last_segment():
    """新固件字段不该产生无名实体，回退到末段可读名。"""
    assert spec.image_field_label("SomeNew/nested/field") == "field"
    assert spec.image_field_icon("SomeNew/nested/field") is None
    assert spec.image_field_support("SomeNew/nested/field") == 0


def test_unknown_enum_token_falls_back_to_raw():
    assert spec.enum_option_label("brandNewToken") == "brandNewToken"


def test_labels_are_unique_within_tier():
    """同一层级内标签重复会让 HA 里出现两个同名控件，无法区分。

    跨层级允许重名（core 与 extra 不会同时默认可见），但同层内必须唯一。
    """
    for tier in (True, False):
        labels = [
            spec.image_field_label(p)
            for p in spec.known_image_paths()
            if spec.is_core_image_field(p) is tier
        ]
        dupes = [x for x, n in Counter(labels).items() if n > 1]
        assert not dupes, f"{'core' if tier else 'extra'} 层标签重复: {dupes}"


def test_table_covers_both_tiers():
    """两层都要有内容，否则分层设计形同虚设。"""
    core = [p for p in spec.known_image_paths() if spec.is_core_image_field(p)]
    extra = [p for p in spec.known_image_paths() if not spec.is_core_image_field(p)]
    assert len(core) == 28
    assert len(extra) == 37
    assert len(spec.known_image_paths()) == 65
