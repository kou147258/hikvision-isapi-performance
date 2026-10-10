"""v0.9 批次3：网络/安全配置端点的解析与写回构造。

真机实测依据（12 台，2026-10-04 广域扫描抓包）：

/System/network/QoS（9/12 台可用）
  root=<DSCPList>，3 个 <DSCP> 块，每块 id/enabled/priorityValue/trafficType。
  trafficType 取值：devicemanagement / commandcontrol / video。
  enabled 是大写 'TRUE'（不是 'true'），布尔解析必须大小写无关。
  priorityValue 因设备而异：176.12/16/17 是 48/34/46，176.10/13/18/51 是 0/0/0。
  → 值域不可硬编码，DSCP 标准范围 0..63。

/System/network/ddns（7/12）
  root=<DDNSList>，<DDNS> 块数量因设备而异：176.13 有 2 个（id=1,2），其余 1 个。
  provider：DynDNS（多数）/ HiDDNS（176.18）。
  176.18 的 DDNS 块【没有 countryID 子元素】，其余有 → 解析不能假设该字段存在。
  全部 enabled=false。

/System/network/SNMP（6/12）
  root=<SNMP>，含 SNMPv1c / SNMPv2c / SNMPAdvanced 三段 + listenPort。
  176.10 的 writeCommunity='publie'（设备上的真实拼写，非笔误），176.12 是 'public'
  → 证明必须按值解析，不能假设默认值。
  community 字符串是【访问凭据】：解析函数可以返回它，但实体层绝不暴露。

/Security/RTSP（3/12）
  root=<RTSPCertificate>，不是端口配置（先前契约写错，已纠正）。
  certificateType：'digest'（176.64、R17.17）/ 'digest/basic'（176.65）。
  176.65【没有 SecurityAlgorithm 子节点】→ algorithmType 必须可为 None。

/Event/notification/httpHosts（12/12）
  root=<HttpHostNotificationList>，<HttpHostNotification> 块 1..3 个。
  httpBroken 字段存在性不一致：176.10/12/16/17 有（='true'），176.13 没有
  （取而代之是 ANPR/detectionUpLoadPicturesType）→ 三态：True/False/None。
  176.10 的 id=1 指向 /api/hikvision:8123（用户的 HA 主机）。

/System/time（12/12，v0.6.19 已解析但未暴露 local_time/time_zone）
  176.13 额外有 satelliteInterval/carrierInterval；R17.17 额外有 windowsZone。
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
from custom_components.hikvision_isapi_performance.capabilities import _strip_xmlns

FIX = Path(__file__).resolve().parent / "fixtures_v09"

# fixture 保留真机原始响应（带 xmlns），与生产一致地在加载时剥离 ——
# isapi_client.get_xml() 同样先 _strip_xmlns 再解析，否则 find("tag")
# 会因命名空间前缀而全部落空（批次1 test_v09_status_extras.py 同一处理）。


def _root(host: str, code: str) -> ET.Element:
    files = sorted(FIX.glob(f"{host.replace('.', '_')}__{code}__*.xml"))
    assert files, f"missing fixture {host} {code}"
    return ET.fromstring(
        _strip_xmlns(files[0].read_text(encoding="utf-8", errors="replace"))
    )


def _raw(host: str, code: str) -> str:
    """原始文本（含 xmlns），交给 build_* 自己剥离——与生产写回路径一致。"""
    files = sorted(FIX.glob(f"{host.replace('.', '_')}__{code}__*.xml"))
    assert files, f"missing fixture {host} {code}"
    return files[0].read_text(encoding="utf-8", errors="replace")


# ── 1. QoS ────────────────────────────────────────────────────────


def test_qos_parses_three_traffic_types():
    """真机：QoS 是 3 个 trafficType 的列表，不是单个开关。"""
    qos = cap.parse_qos_dscp(_root("10.18.176.10", "K_qos"))
    assert qos is not None
    assert len(qos) == 3
    types = {q["traffic_type"] for q in qos}
    assert types == {"devicemanagement", "commandcontrol", "video"}


def test_qos_priority_value_differs_per_device():
    """值域因设备而异：证明不能硬编码优先级。"""
    a = {q["traffic_type"]: q["priority_value"]
         for q in cap.parse_qos_dscp(_root("10.18.176.10", "K_qos"))}
    b = {q["traffic_type"]: q["priority_value"]
         for q in cap.parse_qos_dscp(_root("10.18.176.12", "K_qos"))}
    assert a["video"] == 0
    assert b["video"] == 46
    assert b["devicemanagement"] == 48
    assert b["commandcontrol"] == 34


def test_qos_enabled_uppercase_true_parsed_case_insensitively():
    """真机 enabled='TRUE'（大写），布尔解析必须大小写无关。"""
    for q in cap.parse_qos_dscp(_root("10.18.176.10", "K_qos")):
        assert q["enabled"] is True


def test_qos_keeps_id_for_write_back():
    """写回需要 id 定位目标 DSCP 块。"""
    qos = cap.parse_qos_dscp(_root("10.18.176.12", "K_qos"))
    assert {q["id"] for q in qos} == {"1", "2", "3"}


def test_qos_returns_none_when_endpoint_unavailable():
    assert cap.parse_qos_dscp(None) is None


def test_qos_returns_empty_list_for_unrelated_document():
    """端点通了但不是 DSCPList（固件差异）→ [] 而非 None，二者语义不同。"""
    assert cap.parse_qos_dscp(ET.fromstring("<Other><x>1</x></Other>")) == []


def test_build_qos_body_preserves_other_traffic_types():
    """只改目标块，其余 DSCP 块原值保留。"""
    raw = _raw("10.18.176.12", "K_qos")
    body = cap.build_qos_body(raw, traffic_type="video", priority_value=10)
    qos = cap.parse_qos_dscp(ET.fromstring(body))
    by_type = {q["traffic_type"]: q for q in qos}
    assert by_type["video"]["priority_value"] == 10
    assert by_type["devicemanagement"]["priority_value"] == 48
    assert by_type["commandcontrol"]["priority_value"] == 34


def test_build_qos_body_toggles_enabled_without_touching_priority():
    raw = _raw("10.18.176.12", "K_qos")
    body = cap.build_qos_body(raw, traffic_type="video", enabled=False)
    by_type = {q["traffic_type"]: q
               for q in cap.parse_qos_dscp(ET.fromstring(body))}
    assert by_type["video"]["enabled"] is False
    assert by_type["video"]["priority_value"] == 46
    assert by_type["devicemanagement"]["enabled"] is True


def test_build_qos_body_unknown_traffic_type_is_noop():
    """设备没有该流量类型时不得凭空创建块。

    对照基准必须用 _root()（已剥离 xmlns）而非原文：build_* 返回的是
    剥离命名空间后的文档，直接拿带 xmlns 的原文解析会得到 []，
    两者永不相等——那是测试自身的 bug，不是实现的问题。
    """
    raw = _raw("10.18.176.12", "K_qos")
    body = cap.build_qos_body(raw, traffic_type="nonexistent", priority_value=5)
    assert cap.parse_qos_dscp(ET.fromstring(body)) == cap.parse_qos_dscp(
        _root("10.18.176.12", "K_qos")
    )


# ── 2. DDNS ───────────────────────────────────────────────────────


def test_ddns_parses_single_entry():
    d = cap.parse_ddns(_root("10.18.176.10", "K_ddns"))
    assert d is not None and len(d) == 1
    assert d[0]["id"] == "1"
    assert d[0]["enabled"] is False
    assert d[0]["provider"] == "DynDNS"


def test_ddns_entry_count_varies_by_device():
    """176.13 有 2 个 DDNS 块，其余 1 个 → 实体数必须按设备生成。"""
    assert len(cap.parse_ddns(_root("10.18.176.13", "K_ddns"))) == 2
    assert len(cap.parse_ddns(_root("10.18.176.10", "K_ddns"))) == 1


def test_ddns_missing_countryid_is_none_not_error():
    """176.18 的 DDNS 块没有 countryID 子元素。"""
    d = cap.parse_ddns(_root("10.18.176.18", "K_ddns"))
    assert d[0]["provider"] == "HiDDNS"
    assert d[0]["country_id"] is None


def test_ddns_port_zero_is_real_value_not_missing():
    """真机 portNo=0，与「字段缺失」必须区分。"""
    d = cap.parse_ddns(_root("10.18.176.10", "K_ddns"))
    assert d[0]["port_no"] == 0


def test_ddns_credentials_not_leaked_into_parse_result():
    """deviceDomainName/userName 是账户信息：解析层不返回，从源头杜绝实体暴露。"""
    d = cap.parse_ddns(_root("10.18.176.10", "K_ddns"))[0]
    assert "device_domain_name" not in d
    assert "user_name" not in d


def test_ddns_returns_none_when_unavailable():
    assert cap.parse_ddns(None) is None


def test_build_ddns_body_toggles_only_target_entry():
    """176.13 有 2 块，改 id=2 不得影响 id=1。"""
    raw = _raw("10.18.176.13", "K_ddns")
    body = cap.build_ddns_body(raw, entry_id="2", enabled=True)
    d = {e["id"]: e for e in cap.parse_ddns(ET.fromstring(body))}
    assert d["2"]["enabled"] is True
    assert d["1"]["enabled"] is False


def test_build_ddns_body_preserves_provider():
    raw = _raw("10.18.176.18", "K_ddns")
    body = cap.build_ddns_body(raw, entry_id="1", enabled=True)
    d = cap.parse_ddns(ET.fromstring(body))
    assert d[0]["provider"] == "HiDDNS"


# ── 3. SNMP ───────────────────────────────────────────────────────


def test_snmp_parses_three_sections_and_listen_port():
    s = cap.parse_snmp(_root("10.18.176.10", "K_snmp"))
    assert s is not None
    assert s["listen_port"] == 161
    assert set(s["sections"]) == {"v1c", "v2c", "advanced"}


def test_snmp_v1c_disabled_v2c_enabled_on_real_device():
    """真机 176.10：v1c enabled=false、v2c enabled=true、advanced=false。"""
    s = cap.parse_snmp(_root("10.18.176.10", "K_snmp"))
    assert s["sections"]["v1c"]["enabled"] is False
    assert s["sections"]["v2c"]["enabled"] is True
    assert s["sections"]["advanced"]["enabled"] is False


def test_snmp_notification_enabled_parsed():
    s = cap.parse_snmp(_root("10.18.176.10", "K_snmp"))
    assert s["sections"]["v1c"]["notification_enabled"] is True
    assert s["sections"]["v2c"]["notification_enabled"] is True


def test_snmp_never_returns_community_strings():
    """community 等同密码：176.10 上真实存在 writeCommunity='publie'，
    解析结果里绝不能出现，否则会被实体层原样显示在 HA 界面。"""
    s = cap.parse_snmp(_root("10.18.176.10", "K_snmp"))
    blob = repr(s).lower()
    assert "publie" not in blob
    assert "community" not in blob


def test_snmp_trap_receiver_count_without_addresses():
    """陷阱接收者数量是有效诊断信息，但其 IP/端口不暴露。"""
    s = cap.parse_snmp(_root("10.18.176.10", "K_snmp"))
    assert s["sections"]["v1c"]["trap_receiver_count"] == 1
    assert s["sections"]["v2c"]["trap_receiver_count"] == 1


def test_snmp_advanced_user_count_without_names():
    s = cap.parse_snmp(_root("10.18.176.10", "K_snmp"))
    assert s["sections"]["advanced"]["user_count"] == 2


def test_snmp_returns_none_when_unavailable():
    assert cap.parse_snmp(None) is None


def test_snmp_missing_section_absent_from_result():
    """固件只支持部分版本时，缺失的段不得出现在结果里（门控依据）。"""
    xml = "<SNMP><SNMPv1c><enabled>true</enabled></SNMPv1c><listenPort>161</listenPort></SNMP>"
    s = cap.parse_snmp(ET.fromstring(xml))
    assert set(s["sections"]) == {"v1c"}


def test_build_snmp_body_toggles_only_target_section():
    raw = _raw("10.18.176.10", "K_snmp")
    body = cap.build_snmp_body(raw, section="v1c", enabled=True)
    s = cap.parse_snmp(ET.fromstring(body))
    assert s["sections"]["v1c"]["enabled"] is True
    assert s["sections"]["v2c"]["enabled"] is True
    assert s["sections"]["advanced"]["enabled"] is False


def test_build_snmp_body_preserves_listen_port():
    raw = _raw("10.18.176.10", "K_snmp")
    body = cap.build_snmp_body(raw, section="advanced", enabled=True)
    assert cap.parse_snmp(ET.fromstring(body))["listen_port"] == 161


# ── 4. RTSP certificate ──────────────────────────────────────────


def test_rtsp_is_certificate_not_port():
    """纠正先前契约的错误假设：/Security/RTSP 返回 RTSPCertificate。"""
    r = cap.parse_rtsp_certificate(_root("10.18.176.64", "K_rtsp"))
    assert r is not None
    assert r["certificate_type"] == "digest"
    assert r["algorithm_type"] == "MD5"


def test_rtsp_algorithm_none_when_section_absent():
    """176.65 没有 SecurityAlgorithm 子节点。"""
    r = cap.parse_rtsp_certificate(_root("10.18.176.65", "K_rtsp"))
    assert r["certificate_type"] == "digest/basic"
    assert r["algorithm_type"] is None


def test_rtsp_returns_none_when_unavailable():
    assert cap.parse_rtsp_certificate(None) is None


def test_rtsp_rejects_unrelated_document():
    assert cap.parse_rtsp_certificate(
        ET.fromstring("<Port><rtsp>554</rtsp></Port>")
    ) is None


# ── 5. httpHosts ─────────────────────────────────────────────────


def test_http_hosts_entry_count_varies():
    """真机：176.10/12 各 3 个主机，176.16 只有 1 个。"""
    assert len(cap.parse_http_hosts(_root("10.18.176.10", "K_httphosts"))) == 3
    assert len(cap.parse_http_hosts(_root("10.18.176.16", "K_httphosts"))) == 1


def test_http_hosts_broken_flag_tristate():
    """httpBroken 存在性不一致：176.10 有（true），176.13 没有（None）。"""
    hosts = cap.parse_http_hosts(_root("10.18.176.10", "K_httphosts"))
    assert hosts[0]["broken"] is True
    missing = cap.parse_http_hosts(_root("10.18.176.13", "K_httphosts"))
    assert missing[0]["broken"] is None


def test_http_hosts_never_returns_ip_or_username():
    """推送主机含用户内网地址与账户名：只暴露结构属性，不暴露地址。"""
    for h in cap.parse_http_hosts(_root("10.18.176.10", "K_httphosts")):
        assert "ip_address" not in h
        assert "user_name" not in h
        assert "address" not in h


def test_http_hosts_exposes_protocol_and_port_only():
    hosts = cap.parse_http_hosts(_root("10.18.176.10", "K_httphosts"))
    assert hosts[0]["id"] == "1"
    assert hosts[0]["protocol_type"] == "HTTP"
    assert hosts[0]["port_no"] == 8123
    assert hosts[0]["auth_method"] == "none"
    assert hosts[0]["parameter_format"] == "XML"


def test_http_hosts_counts_broken_entries():
    """推送断连计数：176.10 三个主机全部 httpBroken=true。"""
    hosts = cap.parse_http_hosts(_root("10.18.176.10", "K_httphosts"))
    assert sum(1 for h in hosts if h["broken"]) == 3


def test_http_hosts_returns_none_when_unavailable():
    assert cap.parse_http_hosts(None) is None


# ── 6. time 补全（v0.6.19 已解析 local_time/time_zone 但未暴露）──


def test_time_extra_fields_optional():
    """176.13 有 satelliteInterval/carrierInterval，R17.17 有 windowsZone。"""
    a = cap.parse_time_extras(_root("10.18.176.13", "K_time"))
    assert a["satellite_interval"] == 1440
    assert a["carrier_interval"] == 1440
    assert a["windows_zone"] is None

    b = cap.parse_time_extras(_root("192.168.10.17", "K_time"))
    assert b["windows_zone"] == "China Standard Time"
    assert b["satellite_interval"] is None


def test_time_extras_returns_none_when_unavailable():
    assert cap.parse_time_extras(None) is None


def test_time_extras_empty_when_plain_device():
    """176.10 只有基础三字段 → extras 全 None（不是报错）。"""
    a = cap.parse_time_extras(_root("10.18.176.10", "K_time"))
    assert a == {"satellite_interval": None, "carrier_interval": None,
                 "windows_zone": None}


# ── 7. 覆盖门控：fixture 存在性即端点可用性 ─────────────────────


def test_qos_fixture_coverage_matches_fleet_scan():
    """广域扫描记录 QoS 9/12 可用，fixture 数必须与之一致。"""
    assert len(list(FIX.glob("*__K_qos__*.xml"))) == 9


def test_ddns_fixture_coverage_matches_fleet_scan():
    assert len(list(FIX.glob("*__K_ddns__*.xml"))) == 7


def test_snmp_fixture_coverage_matches_fleet_scan():
    assert len(list(FIX.glob("*__K_snmp__*.xml"))) == 6


def test_rtsp_fixture_coverage_matches_fleet_scan():
    assert len(list(FIX.glob("*__K_rtsp__*.xml"))) == 3


def test_http_hosts_and_time_available_on_all_twelve():
    assert len(list(FIX.glob("*__K_httphosts__*.xml"))) == 12
    assert len(list(FIX.glob("*__K_time__*.xml"))) == 12


def test_upnp_fixture_insufficient_coverage():
    """UPnP 仅 1 台抓包（扫描记录 7 台可用），数据不足 → 本批次不实现。
    此断言把该决定钉住，避免后来者误以为已覆盖。"""
    assert len(list(FIX.glob("*__K_upnp__*.xml"))) == 1
