"""v0.9 批次3实体层：网络/安全配置实体 + 时间同步根因警告。

范围由用户三项决策锁定（2026-10-11）：
  * QoS 只暴露 video 类的 DSCP 优先级滑块（不做 3 类 ×2 = 6 个实体）
  * windowsZone / satelliteInterval / carrierInterval 不建实体
    （只在 1 台设备上有，语义重复或价值低；11 台会变永久 unknown）
  * 设备本地时间不做 TIMESTAMP 实体：176.65 的 CMOS 电池失效、时钟读
    2004-05，做成时间戳会在该设备上显示错误日期。改为暴露**根因**——
    timeMode=manual（9/12 台），即"时间不会自动同步"。

真机实测依据：
  timeMode      manual: 176.10/12/13/16/17/51/52/53/65（9台）
                NTP:    176.18/64、R17.17（3台）
  httpHosts     12/12 可用；块数 1..3（176.10/12 各 3，176.16/17 各 1）
                httpBroken 存在性不一致：176.13 没有该字段（改带 ANPR 子节点）
  QoS           9/12；video 优先级 176.10=0、176.12=46
  DDNS          7/12；全部 enabled=false；176.13 有 2 个条目；
                provider=DynDNS（6台）/HiDDNS（176.18）
  SNMP          6/12；176.10 的 v1c=false、v2c=true、advanced=false；listenPort=161
                writeCommunity 在 176.10 上是 'publie'（设备真实值，非笔误）
  RTSP          3/12；176.64/R17.17 certificateType=digest + algorithmType=MD5；
                176.65 certificateType=digest/basic 且**无** SecurityAlgorithm

⚠️ 全部离线。写路径用假客户端，绝不向真机下发 PUT。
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
    binary_sensor as bs_mod,
)
from custom_components.hikvision_isapi_performance import capabilities as cap  # noqa: E402
from custom_components.hikvision_isapi_performance import number as number_mod  # noqa: E402
from custom_components.hikvision_isapi_performance import sensor as sensor_mod  # noqa: E402
from custom_components.hikvision_isapi_performance import switch as switch_mod  # noqa: E402
from custom_components.hikvision_isapi_performance.const import (  # noqa: E402
    ISAPI_EVENT_NOTIFICATION_HTTP_HOSTS,
    ISAPI_SECURITY_RTSP,
    ISAPI_SYSTEM_NETWORK_DDNS,
    ISAPI_SYSTEM_NETWORK_QOS,
    ISAPI_SYSTEM_NETWORK_SNMP,
)
from custom_components.hikvision_isapi_performance.isapi_client import (  # noqa: E402
    ISAPIError,
)

FIX = Path(__file__).resolve().parent / "fixtures_v09"


def _fixture_xml(host: str, code: str) -> str:
    files = sorted(FIX.glob(f"{host.replace('.', '_')}__{code}__*.xml"))
    assert files, f"missing fixture {host} {code}"
    return files[0].read_text(encoding="utf-8", errors="replace")


def _parse(host: str, code: str, parser: str) -> Any:
    """按生产路径解析：先剥离 xmlns（isapi_client.get_xml 自 v0.6.13 如此）。"""
    text = cap._strip_xmlns(_fixture_xml(host, code))
    return getattr(cap, parser)(ET.fromstring(text))


class _FakeClient:
    """记录 PUT 的假客户端（绝不联网）。"""

    def __init__(self, *a: Any, fail: bool = False, **kw: Any):
        self.puts: list[tuple[str, str]] = []
        self._fail = fail

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *a: Any) -> bool:
        return False

    async def put_xml(self, path: str, body: str) -> ET.Element:
        self.puts.append((path, body))
        if self._fail:
            raise ISAPIError("403 Invalid Operation", status_code=403)
        return ET.fromstring(
            "<ResponseStatus><statusCode>1</statusCode></ResponseStatus>"
        )


class _Coord:
    """假 coordinator：注入 network_config 缓存与 time_info。"""

    def __init__(
        self,
        network_config: dict[str, dict[str, Any]] | None = None,
        time_mode: str | None = None,
        client: Any = None,
    ):
        self.network_config = network_config or {}
        self.time_info = {"time_mode": time_mode}
        self.data = _Data(time_mode)
        self.channels: list = []
        self.network_interfaces: list = []
        self.device_type = "ipcamera"
        self.device_info: dict = {}
        self.capabilities: dict = {}
        self.streaming_channel_detail: dict = {}
        self.storage: dict = {}
        self.system_status: dict = {}
        self.system_capabilities: dict = {}
        self.recording_status: dict = {}
        self.motion_detection: dict = {}
        self._host = "10.18.176.10"
        self._port = 80
        self._username = "admin"
        self._password = "pw"
        self._verify_ssl = False
        self._use_https = False
        self._client = client
        self._listeners: list = []
        self.refresh_calls = 0
        self.net_refresh_keys: list[str | None] = []

    # coordinator 上批次3新增的三个访问器，实体层依赖它们
    def network_config_value(self, key: str) -> Any:
        entry = self.network_config.get(key)
        return None if entry is None else entry.get("parsed")

    def network_config_raw(self, key: str) -> str:
        entry = self.network_config.get(key)
        return "" if entry is None else entry.get("_raw_xml", "")

    async def async_refresh_network_config(self, key: str | None = None) -> None:
        self.net_refresh_keys.append(key)

    async def async_request_refresh(self) -> None:
        self.refresh_calls += 1

    def async_add_listener(self, listener):
        self._listeners.append(listener)
        return lambda: None

    def fire(self):
        for listener in list(self._listeners):
            r = listener()
            if hasattr(r, "__await__") or type(r).__name__ == "coroutine":
                r.close()


class _Data:
    def __init__(self, time_mode):
        self.time_info = {"time_mode": time_mode}
        self.system_status: dict = {}
        self.device_info: dict = {}
        self.channels: list = []
        self.network_interfaces: list = []
        self.storage: dict = {}
        self.streaming_channel_detail: dict = {}
        self.system_capabilities: dict = {}
        self.recording_status: dict = {}
        self.device_type = "ipcamera"


def _entry():
    e = type("E", (), {})()
    e.entry_id = "net_entry"
    e.data = {"host": "10.18.176.10"}
    e.options = {}
    return e


def _cfg(host: str, code: str, parser: str, key: str) -> dict[str, dict[str, Any]]:
    """构造与 coordinator 探测后一致的缓存条目。"""
    return {key: {"parsed": _parse(host, code, parser),
                  "_raw_xml": _fixture_xml(host, code)}}


# ── 1. timeMode=manual 根因警告（12/12）────────────────────────────


@pytest.mark.parametrize("host", [
    "10.18.176.10", "10.18.176.12", "10.18.176.13", "10.18.176.16",
    "10.18.176.17", "10.18.176.51", "10.18.176.52", "10.18.176.53",
    "10.18.176.65",
])
def test_time_manual_is_problem_on_nine_fleet_devices(host):
    """9/12 台 timeMode=manual → ON。这是 176.65 时钟读 2004 的根因。"""
    mode = ET.fromstring(
        cap._strip_xmlns(_fixture_xml(host, "K_time"))
    ).findtext("timeMode")
    assert mode == "manual", host
    assert bs_mod._time_mode_is_manual(mode) is True


@pytest.mark.parametrize("host", ["10.18.176.18", "10.18.176.64", "192.168.10.17"])
def test_time_ntp_is_not_problem(host):
    mode = ET.fromstring(
        cap._strip_xmlns(_fixture_xml(host, "K_time"))
    ).findtext("timeMode")
    assert mode == "NTP", host
    assert bs_mod._time_mode_is_manual(mode) is False


def test_time_mode_unknown_is_none_not_false():
    """端点没答 → None（unknown），不得谎报"时间同步正常"。"""
    assert bs_mod._time_mode_is_manual(None) is None
    assert bs_mod._time_mode_is_manual("") is None


def test_time_mode_manual_entity_reads_coordinator():
    e = bs_mod.HikvisionISAPITimeModeManualBinarySensor(
        _Coord(time_mode="manual"), _entry()
    )
    assert e.is_on is True


def test_time_mode_ntp_entity_is_off():
    e = bs_mod.HikvisionISAPITimeModeManualBinarySensor(
        _Coord(time_mode="NTP"), _entry()
    )
    assert e.is_on is False


def test_time_mode_entity_unknown_without_data():
    c = _Coord()
    c.data = None
    e = bs_mod.HikvisionISAPITimeModeManualBinarySensor(c, _entry())
    assert e.is_on is None


def test_time_mode_entity_is_problem_class_and_named():
    e = bs_mod.HikvisionISAPITimeModeManualBinarySensor(
        _Coord(time_mode="manual"), _entry()
    )
    assert e.device_class == "problem"
    assert e.unique_id == "net_entry_time_mode_manual"
    assert e.name


def test_time_mode_entity_complements_dev_time_abnormal():
    """两者语义不同、必须共存：manual 是根因（不会自动同步），
    dev_time_abnormal 是症状（已漂移 >24h）。176.10 时钟正常但 manual，
    所以 manual=ON 而 abnormal=OFF——只建其一会漏掉这个真实状态。"""
    c = _Coord(time_mode="manual")
    c.data.system_status = {"currentDeviceTime": None}
    manual = bs_mod.HikvisionISAPITimeModeManualBinarySensor(c, _entry())
    abnormal = bs_mod.HikvisionISAPIDevTimeAbnormalBinarySensor(c, _entry())
    assert manual.is_on is True
    assert abnormal.is_on is None


# ── 2. httpHosts 推送断连诊断（12/12）──────────────────────────────


def test_push_broken_entities_built_per_host():
    """176.10 有 3 个推送主机且全部 httpBroken=true → 3 个实体。"""
    c = _Coord(_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"))
    ents = bs_mod._build_push_host_broken_entities(c, _entry())
    assert len(ents) == 3
    assert all(e.is_on is True for e in ents)


def test_push_broken_single_host_device():
    c = _Coord(_cfg("10.18.176.16", "K_httphosts", "parse_http_hosts", "http_hosts"))
    ents = bs_mod._build_push_host_broken_entities(c, _entry())
    assert len(ents) == 1


def test_push_broken_skipped_when_field_absent():
    """176.13 的 httpHosts 没有 httpBroken（改带 ANPR 子节点）。
    不得建出永久 unknown 的实体——这正是 v0.8 反复修掉的缺陷。"""
    c = _Coord(_cfg("10.18.176.13", "K_httphosts", "parse_http_hosts", "http_hosts"))
    assert c.network_config_value("http_hosts")[0]["broken"] is None
    assert bs_mod._build_push_host_broken_entities(c, _entry()) == []


def test_push_broken_no_entities_when_endpoint_unavailable():
    assert bs_mod._build_push_host_broken_entities(_Coord(), _entry()) == []


def test_push_broken_unique_ids_are_distinct():
    c = _Coord(_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"))
    ids = [e.unique_id for e in bs_mod._build_push_host_broken_entities(c, _entry())]
    assert len(set(ids)) == len(ids) == 3


def test_push_broken_multi_instance_has_no_translation_key():
    """v0.8 教训：多实例实体共享 translation_key 会让真机 HA 用同一个
    译名覆盖 _attr_name，三个主机会显示成完全相同的标签。"""
    c = _Coord(_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"))
    for e in bs_mod._build_push_host_broken_entities(c, _entry()):
        assert getattr(e, "translation_key", None) is None
        assert e.name


def test_push_broken_entity_is_problem_class():
    c = _Coord(_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"))
    e = bs_mod._build_push_host_broken_entities(c, _entry())[0]
    assert e.device_class == "problem"
    assert e.entity_category == "diagnostic"


def test_push_broken_never_exposes_target_address():
    """176.10 的 id=1 指向 :8123（用户自己的 HA 实例）。
    实体名与状态都不得含地址。"""
    c = _Coord(_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"))
    for e in bs_mod._build_push_host_broken_entities(c, _entry()):
        blob = f"{e.name}|{e.unique_id}|{e.is_on}".lower()
        assert "192.168" not in blob
        assert "hikvision" not in blob.replace("hikvisionisapi", "")


# ── 3. 只读配置传感器 ─────────────────────────────────────────────


def test_http_host_count_sensor():
    c = _Coord(_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"))
    ents = sensor_mod._build_network_config_entities(c, _entry())
    by_key = {e.entity_description.key: e for e in ents}
    assert by_key["http_hosts_count"].native_value == 3


def test_http_host_count_single_host_device():
    c = _Coord(_cfg("10.18.176.16", "K_httphosts", "parse_http_hosts", "http_hosts"))
    ents = sensor_mod._build_network_config_entities(c, _entry())
    by_key = {e.entity_description.key: e for e in ents}
    assert by_key["http_hosts_count"].native_value == 1


def test_snmp_listen_port_sensor():
    c = _Coord(_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"))
    ents = sensor_mod._build_network_config_entities(c, _entry())
    by_key = {e.entity_description.key: e for e in ents}
    assert by_key["snmp_listen_port"].native_value == 161


def test_rtsp_certificate_sensors():
    c = _Coord(_cfg("10.18.176.64", "K_rtsp", "parse_rtsp_certificate", "rtsp"))
    ents = sensor_mod._build_network_config_entities(c, _entry())
    by_key = {e.entity_description.key: e for e in ents}
    assert by_key["rtsp_certificate_type"].native_value == "digest"
    assert by_key["rtsp_algorithm"].native_value == "MD5"


def test_rtsp_algorithm_sensor_skipped_when_absent():
    """176.65 无 SecurityAlgorithm 子节点 → 只建证书类型，不建算法。"""
    c = _Coord(_cfg("10.18.176.65", "K_rtsp", "parse_rtsp_certificate", "rtsp"))
    ents = sensor_mod._build_network_config_entities(c, _entry())
    keys = {e.entity_description.key for e in ents}
    assert "rtsp_certificate_type" in keys
    assert "rtsp_algorithm" not in keys


def test_network_sensors_diagnostic_category():
    c = _Coord(_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"))
    for e in sensor_mod._build_network_config_entities(c, _entry()):
        assert e.entity_category == "diagnostic"


def test_network_sensors_none_when_nothing_probed():
    assert sensor_mod._build_network_config_entities(_Coord(), _entry()) == []


def test_network_sensors_have_unique_keys_and_ids():
    c = _Coord()
    c.network_config = {
        **_cfg("10.18.176.64", "K_rtsp", "parse_rtsp_certificate", "rtsp"),
        **_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"),
        **_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"),
    }
    ents = sensor_mod._build_network_config_entities(c, _entry())
    assert len(ents) >= 4
    ids = [e.unique_id for e in ents]
    assert len(set(ids)) == len(ids)


# ── 4. QoS video DSCP 滑块（9/12，可写）───────────────────────────


def test_qos_number_reads_video_priority():
    c = _Coord(_cfg("10.18.176.12", "K_qos", "parse_qos_dscp", "qos"))
    ents = number_mod._build_qos_priority_entities(c, _entry())
    assert len(ents) == 1  # 只 video 一类（用户决策）
    assert ents[0].native_value == 46


def test_qos_number_zero_priority_is_real_value():
    """176.10 的 video 优先级是 0——真实值，不得当作"无数据"跳过。"""
    c = _Coord(_cfg("10.18.176.10", "K_qos", "parse_qos_dscp", "qos"))
    ents = number_mod._build_qos_priority_entities(c, _entry())
    assert len(ents) == 1
    assert ents[0].native_value == 0


def test_qos_number_domain_is_dscp_standard():
    c = _Coord(_cfg("10.18.176.10", "K_qos", "parse_qos_dscp", "qos"))
    e = number_mod._build_qos_priority_entities(c, _entry())[0]
    assert e.native_min_value == 0
    assert e.native_max_value == 63
    assert e.native_step == 1


def test_qos_number_skipped_when_no_video_class():
    """设备没报 video 类 → 不建滑块（不得凭空创建会被 400 的写入目标）。"""
    raw = _fixture_xml("10.18.176.10", "K_qos")
    only_mgmt = cap.build_qos_body(raw, traffic_type="commandcontrol", enabled=False)
    stripped = ET.fromstring(cap._strip_xmlns(only_mgmt))
    for blk in list(stripped.findall("DSCP")):
        if blk.findtext("trafficType") == "video":
            stripped.remove(blk)
    c = _Coord({"qos": {"parsed": cap.parse_qos_dscp(stripped),
                        "_raw_xml": ET.tostring(stripped, encoding="unicode")}})
    assert number_mod._build_qos_priority_entities(c, _entry()) == []


def test_qos_number_none_when_endpoint_unavailable():
    assert number_mod._build_qos_priority_entities(_Coord(), _entry()) == []


@pytest.mark.asyncio
async def test_qos_number_writes_only_video_block(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.12", "K_qos", "parse_qos_dscp", "qos"), client=client)
    e = number_mod._build_qos_priority_entities(c, _entry())[0]
    await e.async_set_native_value(10)

    assert len(client.puts) == 1
    path, body = client.puts[0]
    assert path == ISAPI_SYSTEM_NETWORK_QOS
    by_type = {q["traffic_type"]: q for q in cap.parse_qos_dscp(ET.fromstring(body))}
    assert by_type["video"]["priority_value"] == 10
    # 另外两类必须原值保留
    assert by_type["devicemanagement"]["priority_value"] == 48
    assert by_type["commandcontrol"]["priority_value"] == 34


@pytest.mark.asyncio
async def test_qos_number_optimistic_update_then_readback(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.12", "K_qos", "parse_qos_dscp", "qos"), client=client)
    e = number_mod._build_qos_priority_entities(c, _entry())[0]
    await e.async_set_native_value(10)
    assert e.native_value == 10
    assert c.net_refresh_keys == ["qos"]
    assert e._ha_state_writes >= 1


@pytest.mark.asyncio
async def test_qos_number_rejects_out_of_range(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.12", "K_qos", "parse_qos_dscp", "qos"), client=client)
    e = number_mod._build_qos_priority_entities(c, _entry())[0]
    await e.async_set_native_value(99)  # DSCP 是 6 位字段，最大 63
    assert client.puts == []
    assert e.native_value == 46  # 原值保留


@pytest.mark.asyncio
async def test_qos_number_put_failure_leaves_cache_untouched(monkeypatch):
    client = _FakeClient(fail=True)
    monkeypatch.setattr(number_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.12", "K_qos", "parse_qos_dscp", "qos"), client=client)
    e = number_mod._build_qos_priority_entities(c, _entry())[0]
    await e.async_set_native_value(10)
    assert e.native_value == 46  # 回弹到设备真实值
    assert c.net_refresh_keys == []


def test_qos_number_entity_category_is_config():
    c = _Coord(_cfg("10.18.176.10", "K_qos", "parse_qos_dscp", "qos"))
    e = number_mod._build_qos_priority_entities(c, _entry())[0]
    assert e.entity_category == "config"
    assert getattr(e, "translation_key", None) is None


# ── 5. DDNS enabled 开关（7/12，可写）─────────────────────────────


def test_ddns_switch_off_on_all_fleet_devices():
    c = _Coord(_cfg("10.18.176.10", "K_ddns", "parse_ddns", "ddns"))
    ents = switch_mod._build_ddns_entities(c, _entry())
    assert len(ents) == 1
    assert ents[0].is_on is False


def test_ddns_switch_per_entry_on_two_entry_device():
    """176.13 有 2 个 DDNS 条目 → 2 个开关。"""
    c = _Coord(_cfg("10.18.176.13", "K_ddns", "parse_ddns", "ddns"))
    ents = switch_mod._build_ddns_entities(c, _entry())
    assert len(ents) == 2
    ids = [e.unique_id for e in ents]
    assert len(set(ids)) == 2


def test_ddns_switch_name_carries_provider():
    """provider 通过实体名暴露，省掉一个低价值的独立传感器。"""
    c = _Coord(_cfg("10.18.176.18", "K_ddns", "parse_ddns", "ddns"))
    e = switch_mod._build_ddns_entities(c, _entry())[0]
    assert "HiDDNS" in e.name

    c2 = _Coord(_cfg("10.18.176.10", "K_ddns", "parse_ddns", "ddns"))
    assert "DynDNS" in switch_mod._build_ddns_entities(c2, _entry())[0].name


def test_ddns_switch_none_when_endpoint_unavailable():
    assert switch_mod._build_ddns_entities(_Coord(), _entry()) == []


@pytest.mark.asyncio
async def test_ddns_switch_toggles_only_target_entry(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(switch_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.13", "K_ddns", "parse_ddns", "ddns"), client=client)
    ents = switch_mod._build_ddns_entities(c, _entry())
    target = next(e for e in ents if e._entry_id == "2")
    await target.async_turn_on()

    path, body = client.puts[0]
    assert path == ISAPI_SYSTEM_NETWORK_DDNS
    d = {e["id"]: e for e in cap.parse_ddns(ET.fromstring(body))}
    assert d["2"]["enabled"] is True
    assert d["1"]["enabled"] is False  # 另一条目不受影响


@pytest.mark.asyncio
async def test_ddns_switch_preserves_provider_on_write(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(switch_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.18", "K_ddns", "parse_ddns", "ddns"), client=client)
    await switch_mod._build_ddns_entities(c, _entry())[0].async_turn_on()
    d = cap.parse_ddns(ET.fromstring(client.puts[0][1]))
    assert d[0]["provider"] == "HiDDNS"


@pytest.mark.asyncio
async def test_ddns_switch_put_failure_leaves_state(monkeypatch):
    client = _FakeClient(fail=True)
    monkeypatch.setattr(switch_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.10", "K_ddns", "parse_ddns", "ddns"), client=client)
    e = switch_mod._build_ddns_entities(c, _entry())[0]
    await e.async_turn_on()
    assert e.is_on is False
    assert c.net_refresh_keys == []


# ── 6. SNMP 版本开关（6/12，可写）─────────────────────────────────


def test_snmp_switches_match_real_per_version_state():
    """176.10 真机：v1c=false、v2c=true、advanced=false。"""
    c = _Coord(_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"))
    ents = switch_mod._build_snmp_entities(c, _entry())
    by_section = {e._section: e for e in ents}
    assert set(by_section) == {"v1c", "v2c", "advanced"}
    assert by_section["v1c"].is_on is False
    assert by_section["v2c"].is_on is True
    assert by_section["advanced"].is_on is False


def test_snmp_switch_none_when_endpoint_unavailable():
    assert switch_mod._build_snmp_entities(_Coord(), _entry()) == []


def test_snmp_switches_never_expose_community():
    """community 等同密码（176.10 上是 'publie'）：名称/状态/unique_id 都不得含。"""
    c = _Coord(_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"))
    for e in switch_mod._build_snmp_entities(c, _entry()):
        blob = f"{e.name}|{e.unique_id}|{e.is_on}".lower()
        assert "publie" not in blob
        assert "community" not in blob


@pytest.mark.asyncio
async def test_snmp_switch_toggles_only_target_section(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(switch_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"), client=client)
    ents = switch_mod._build_snmp_entities(c, _entry())
    await next(e for e in ents if e._section == "v1c").async_turn_on()

    path, body = client.puts[0]
    assert path == ISAPI_SYSTEM_NETWORK_SNMP
    s = cap.parse_snmp(ET.fromstring(body))
    assert s["sections"]["v1c"]["enabled"] is True
    assert s["sections"]["v2c"]["enabled"] is True
    assert s["sections"]["advanced"]["enabled"] is False
    assert s["listen_port"] == 161


@pytest.mark.asyncio
async def test_snmp_write_preserves_trap_receivers_and_community(monkeypatch):
    """写回必须保住陷阱接收者与 community——这是不手工拼文档的原因。"""
    client = _FakeClient()
    monkeypatch.setattr(switch_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"), client=client)
    await switch_mod._build_snmp_entities(c, _entry())[0].async_turn_on()
    body = client.puts[0][1]
    assert "publie" in body            # community 原文保留
    assert body.count("SNMPTrapReceiver") >= 2  # 接收者未被抹掉


@pytest.mark.asyncio
async def test_snmp_switch_put_failure_leaves_state(monkeypatch):
    client = _FakeClient(fail=True)
    monkeypatch.setattr(switch_mod, "ISAPIClient", lambda **kw: client)
    c = _Coord(_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"), client=client)
    e = next(x for x in switch_mod._build_snmp_entities(c, _entry())
             if x._section == "v2c")
    await e.async_turn_off()
    assert e.is_on is True
    assert c.net_refresh_keys == []


# ── 7. 迟到监听器：探测完成前不得建实体，之后必须补建 ──────────────


def test_listeners_register_nothing_before_probe():
    """平台在首次刷新前 setup，此时 network_config 为空。"""
    c = _Coord()
    assert bs_mod._build_push_host_broken_entities(c, _entry()) == []
    assert sensor_mod._build_network_config_entities(c, _entry()) == []
    assert number_mod._build_qos_priority_entities(c, _entry()) == []
    assert switch_mod._build_ddns_entities(c, _entry()) == []
    assert switch_mod._build_snmp_entities(c, _entry()) == []


def test_listener_is_plain_sync_function():
    """v0.7.3 教训：async def 监听器永远不会执行体（HA 同步调用并丢弃返回值）。"""
    import inspect

    for maker in (
        bs_mod._make_network_binary_listener,
        sensor_mod._make_network_config_listener,
        number_mod._make_qos_listener,
        switch_mod._make_network_switch_listener,
    ):
        cb = maker(_Coord(), _entry(), lambda ents: None)
        assert not inspect.iscoroutinefunction(cb), maker.__name__
        assert inspect.iscoroutinefunction(cb) is False


def test_binary_listener_adds_entities_after_probe():
    added: list = []
    c = _Coord()
    cb = bs_mod._make_network_binary_listener(c, _entry(), added.extend)
    cb()  # 探测前：无实体
    assert added == []

    c.network_config = _cfg(
        "10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"
    )
    cb()
    assert len(added) == 3
    # 闭锁：再触发不重复注册
    cb()
    assert len(added) == 3


def test_sensor_listener_adds_entities_after_probe():
    added: list = []
    c = _Coord()
    cb = sensor_mod._make_network_config_listener(c, _entry(), added.extend)
    cb()
    assert added == []
    c.network_config = _cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp")
    cb()
    assert len(added) == 1
    cb()
    assert len(added) == 1


def test_number_listener_adds_entities_after_probe():
    added: list = []
    c = _Coord()
    cb = number_mod._make_qos_listener(c, _entry(), added.extend)
    cb()
    assert added == []
    c.network_config = _cfg("10.18.176.12", "K_qos", "parse_qos_dscp", "qos")
    cb()
    assert len(added) == 1


def test_switch_listener_adds_both_ddns_and_snmp():
    added: list = []
    c = _Coord()
    cb = switch_mod._make_network_switch_listener(c, _entry(), added.extend)
    cb()
    assert added == []
    c.network_config = {
        **_cfg("10.18.176.10", "K_ddns", "parse_ddns", "ddns"),
        **_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"),
    }
    cb()
    assert len(added) == 4  # 1 DDNS + 3 SNMP


def test_switch_listener_noops_for_device_without_either():
    """176.16/17 既无 DDNS 也无 SNMP 抓包 → 永远不注册，且不得闭锁。"""
    added: list = []
    c = _Coord()
    cb = switch_mod._make_network_switch_listener(c, _entry(), added.extend)
    cb()
    cb()
    assert added == []
    assert not getattr(c, "_hikvision_isapi_performance_network_switch_added", False)


# ── 8. 全局约束 ──────────────────────────────────────────────────


def test_no_batch3_entity_uses_translation_key_for_multi_instance():
    """多实例实体（每主机 / 每 DDNS 条目 / 每 SNMP 版本）一律不得设
    translation_key，否则真机 HA 会用同一译名覆盖 _attr_name。"""
    c = _Coord()
    c.network_config = {
        **_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"),
        **_cfg("10.18.176.13", "K_ddns", "parse_ddns", "ddns"),
        **_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"),
    }
    multi = (
        bs_mod._build_push_host_broken_entities(c, _entry())
        + switch_mod._build_ddns_entities(c, _entry())
        + switch_mod._build_snmp_entities(c, _entry())
    )
    assert len(multi) >= 6
    for e in multi:
        assert getattr(e, "translation_key", None) is None
        assert e.name


def test_single_instance_sensors_do_use_translation_key():
    """单实例设备级传感器应当有 translation_key（HA 约定），
    与多实例实体的规则正好相反——两条都要钉住。"""
    c = _Coord(_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"))
    for e in sensor_mod._build_network_config_entities(c, _entry()):
        assert e.entity_description.translation_key


def test_all_batch3_entities_have_unique_ids():
    c = _Coord()
    c.network_config = {
        **_cfg("10.18.176.10", "K_httphosts", "parse_http_hosts", "http_hosts"),
        **_cfg("10.18.176.64", "K_rtsp", "parse_rtsp_certificate", "rtsp"),
        **_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"),
        **_cfg("10.18.176.13", "K_ddns", "parse_ddns", "ddns"),
        **_cfg("10.18.176.12", "K_qos", "parse_qos_dscp", "qos"),
    }
    ents = (
        bs_mod._build_push_host_broken_entities(c, _entry())
        + sensor_mod._build_network_config_entities(c, _entry())
        + number_mod._build_qos_priority_entities(c, _entry())
        + switch_mod._build_ddns_entities(c, _entry())
        + switch_mod._build_snmp_entities(c, _entry())
    )
    ids = [e.unique_id for e in ents]
    assert len(ids) >= 12
    assert len(set(ids)) == len(ids)


def test_writable_entities_are_config_category_not_diagnostic():
    """可写实体必须是 CONFIG（HA 折叠到设备页"配置"区），
    只读遥测才是 DIAGNOSTIC——混用会让开关混进诊断列表。"""
    c = _Coord()
    c.network_config = {
        **_cfg("10.18.176.13", "K_ddns", "parse_ddns", "ddns"),
        **_cfg("10.18.176.10", "K_snmp", "parse_snmp", "snmp"),
        **_cfg("10.18.176.12", "K_qos", "parse_qos_dscp", "qos"),
    }
    writable = (
        switch_mod._build_ddns_entities(c, _entry())
        + switch_mod._build_snmp_entities(c, _entry())
        + number_mod._build_qos_priority_entities(c, _entry())
    )
    assert writable
    for e in writable:
        assert e.entity_category == "config"
