"""v0.9 批次3：coordinator 的网络配置探测层。

覆盖 ``async_probe_network_config`` / ``async_refresh_network_config`` /
``network_config_value`` / ``network_config_raw`` 四个新方法，以及
``__init__`` 里新增的探测接线。

设计约束（与 motion_detection 同源的 probe-once 模式）：
  * 不进 30 秒轮询：六个配置端点每周期都 GET 会在 12 台机群上产生
    72 次/周期的额外请求，而这些值几乎不变（机群上每个 DDNS 条目都是
    disabled）。
  * 探测结果驱动门控：端点没答 / 解析器不认 → 不写入缓存 → 该平台不建
    实体，而不是建出一堆永久 unknown。
  * 写后回读：PUT 之后重读，既让显示值反映设备实际接受的结果，也刷新
    _raw_xml 作为下次写入的基准文档。
  * 幂等：``_network_probe_done`` 闭锁，listener 每轮触发无害。

⚠️ 全部离线：假客户端绝不联网，也绝不下发写请求。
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
    ISAPI_EVENT_NOTIFICATION_HTTP_HOSTS,
    ISAPI_SECURITY_RTSP,
    ISAPI_SYSTEM_NETWORK_DDNS,
    ISAPI_SYSTEM_NETWORK_QOS,
    ISAPI_SYSTEM_NETWORK_SNMP,
)
from custom_components.hikvision_isapi_performance.isapi_client import (  # noqa: E402
    ISAPIAuthError,
    ISAPIError,
)

FIX = Path(__file__).resolve().parent / "fixtures_v09"


def _fixture_xml(host: str, code: str) -> str:
    files = sorted(FIX.glob(f"{host.replace('.', '_')}__{code}__*.xml"))
    assert files, f"missing fixture {host} {code}"
    return files[0].read_text(encoding="utf-8", errors="replace")


class _FakeClient:
    """按路径返回预置 XML，或抛异常。记录 GET 到的路径。

    ``routes``: path -> XML 文本；未列出的路径按 ``missing_exc`` 处理
    （默认 404），以复现「半数机群不支持该端点」的真实情况。
    """

    def __init__(
        self,
        routes: dict[str, str] | None = None,
        *,
        missing_exc: Exception | None = None,
        fail_all: Exception | None = None,
    ):
        self._routes = routes or {}
        self._missing_exc = missing_exc or ISAPIError("404 Not Found", status_code=404)
        self._fail_all = fail_all
        self.gets: list[str] = []
        # 每次 GET 后的可变返回，用于回读测试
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
        # 忠实复刻 isapi_client.get_xml（v0.6.13）：先剥离默认命名空间再解析，
        # 否则 root.find("DSCP") 会因命名空间前缀而全部落空。fixture 保留了真机
        # 的 xmlns，所以这里必须和真机走同一条路径。
        return ET.fromstring(_strip_xmlns(text))


def _make_coord(client: Any = None) -> coord_mod.HikvisionISAPICoordinator:
    """最小 coordinator（绕过 __init__ 的重逻辑），只注入探测所需字段。"""
    c = coord_mod.HikvisionISAPICoordinator.__new__(
        coord_mod.HikvisionISAPICoordinator
    )
    c._host = "10.18.176.10"
    c.network_config = {}
    c._network_probe_done = False
    c.listener_wakes = 0
    c.async_update_listeners = lambda: setattr(c, "listener_wakes", c.listener_wakes + 1)
    if client is not None:
        c._make_client = lambda: client
    return c


def _full_routes(host: str = "10.18.176.10") -> dict[str, str]:
    """176.10 的全部五个端点抓包（该设备除 SNMP 外都可用）。"""
    return {
        ISAPI_SYSTEM_NETWORK_QOS: _fixture_xml(host, "K_qos"),
        ISAPI_SYSTEM_NETWORK_DDNS: _fixture_xml(host, "K_ddns"),
        ISAPI_SYSTEM_NETWORK_SNMP: _fixture_xml(host, "K_snmp"),
        ISAPI_EVENT_NOTIFICATION_HTTP_HOSTS: _fixture_xml(host, "K_httphosts"),
    }


# ── 1. 探测：可用端点被缓存 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_probe_caches_available_endpoints():
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    # 176.10 没有 RTSP 抓包 → 该端点 404 → 不缓存
    assert set(c.network_config) == {"qos", "ddns", "snmp", "http_hosts"}
    assert "rtsp" not in c.network_config


@pytest.mark.asyncio
async def test_probe_stores_parsed_and_raw_xml():
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    entry = c.network_config["qos"]
    assert len(entry["parsed"]) == 3
    assert entry["_raw_xml"].strip() != ""
    # 原文可用于写回（含 DSCPList 根）
    assert "DSCP" in entry["_raw_xml"]


@pytest.mark.asyncio
async def test_probe_is_idempotent():
    """闭锁生效：第二次调用不再发任何请求。"""
    client = _FakeClient(_full_routes())
    c = _make_coord(client)
    await c.async_probe_network_config()
    first = len(client.gets)
    await c.async_probe_network_config()
    assert len(client.gets) == first


@pytest.mark.asyncio
async def test_probe_requests_each_endpoint_exactly_once():
    client = _FakeClient(_full_routes())
    c = _make_coord(client)
    await c.async_probe_network_config()
    assert client.gets.count(ISAPI_SYSTEM_NETWORK_QOS) == 1
    assert client.gets.count(ISAPI_SYSTEM_NETWORK_DDNS) == 1


@pytest.mark.asyncio
async def test_probe_wakes_listeners_only_when_something_landed():
    """探测到数据才唤醒平台，否则不触发无谓的实体注册尝试。"""
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    assert c.listener_wakes == 1

    empty = _make_coord(_FakeClient({}))
    await empty.async_probe_network_config()
    assert empty.listener_wakes == 0
    assert empty.network_config == {}


# ── 2. 能力门控：不可用端点不产生缓存键 ──────────────────────────


@pytest.mark.asyncio
async def test_probe_skips_endpoints_that_403():
    """真机：RTSP 在 9/12 台返 403。缺端点不得留下空键，否则实体层
    会误判为「端点可用但无数据」并建出永久 unknown 的实体。"""
    routes = {ISAPI_SYSTEM_NETWORK_QOS: _fixture_xml("10.18.176.10", "K_qos")}
    c = _make_coord(_FakeClient(routes))
    await c.async_probe_network_config()
    assert set(c.network_config) == {"qos"}


@pytest.mark.asyncio
async def test_probe_survives_total_connection_failure():
    """设备完全不可达时探测必须静默返回，不得让后台任务抛异常。"""
    c = _make_coord(
        _FakeClient(fail_all=ISAPIError("timeout", status_code=0))
    )
    await c.async_probe_network_config()
    assert c.network_config == {}
    assert c._network_probe_done is True


@pytest.mark.asyncio
async def test_probe_survives_auth_failure():
    c = _make_coord(_FakeClient(fail_all=ISAPIAuthError("401")))
    await c.async_probe_network_config()
    assert c.network_config == {}


@pytest.mark.asyncio
async def test_probe_caches_empty_list_when_endpoint_answers_without_data():
    """端点通了但不是预期文档（固件差异）→ 解析器返回 []，
    仍应缓存（键存在=端点可用），由实体层决定不建实体。"""
    routes = {ISAPI_SYSTEM_NETWORK_QOS: "<Other><x>1</x></Other>"}
    c = _make_coord(_FakeClient(routes))
    await c.async_probe_network_config()
    assert "qos" in c.network_config
    assert c.network_config["qos"]["parsed"] == []


@pytest.mark.asyncio
async def test_probe_does_not_cache_when_parser_rejects_document():
    """解析器返回 None（文档根本不是该端点的响应）→ 不缓存。"""
    routes = {ISAPI_SECURITY_RTSP: "<Port><rtsp>554</rtsp></Port>"}
    c = _make_coord(_FakeClient(routes))
    await c.async_probe_network_config()
    assert "rtsp" not in c.network_config


# ── 3. 访问器 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_network_config_value_returns_parsed():
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    hosts = c.network_config_value("http_hosts")
    assert isinstance(hosts, list) and len(hosts) == 3


def test_network_config_value_missing_key_is_none():
    c = _make_coord()
    assert c.network_config_value("snmp") is None
    assert c.network_config_value("nonexistent") is None


def test_network_config_raw_missing_key_is_empty():
    c = _make_coord()
    assert c.network_config_raw("snmp") == ""


@pytest.mark.asyncio
async def test_network_config_raw_enables_write_back():
    """回写必须能拿到原文，否则 build_* 会因缺文档而抛错。"""
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    raw = c.network_config_raw("ddns")
    body = coord_mod._caps.build_ddns_body(raw, entry_id="1", enabled=True)
    parsed = coord_mod._caps.parse_ddns(ET.fromstring(body))
    assert parsed[0]["enabled"] is True


# ── 4. 写后回读 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_refresh_rereads_single_key():
    client = _FakeClient(_full_routes())
    c = _make_coord(client)
    await c.async_probe_network_config()
    client.gets.clear()

    # 模拟设备接受了写入：QoS video 优先级变成 10
    new_qos = coord_mod._caps.build_qos_body(
        _fixture_xml("10.18.176.10", "K_qos"),
        traffic_type="video",
        priority_value=10,
    )
    client.overrides[ISAPI_SYSTEM_NETWORK_QOS] = new_qos

    await c.async_refresh_network_config("qos")
    assert client.gets == [ISAPI_SYSTEM_NETWORK_QOS]
    by_type = {
        q["traffic_type"]: q for q in c.network_config_value("qos")
    }
    assert by_type["video"]["priority_value"] == 10


@pytest.mark.asyncio
async def test_refresh_rereads_all_cached_keys_by_default():
    client = _FakeClient(_full_routes())
    c = _make_coord(client)
    await c.async_probe_network_config()
    client.gets.clear()
    await c.async_refresh_network_config()
    assert set(client.gets) == {
        ISAPI_SYSTEM_NETWORK_QOS,
        ISAPI_SYSTEM_NETWORK_DDNS,
        ISAPI_SYSTEM_NETWORK_SNMP,
        ISAPI_EVENT_NOTIFICATION_HTTP_HOSTS,
    }


@pytest.mark.asyncio
async def test_refresh_never_probes_a_key_that_was_absent():
    """回读只覆盖已缓存的键：不能因为回读而给一个 403 的端点
    凭空建出缓存，那会绕过能力门控。"""
    client = _FakeClient(_full_routes())
    c = _make_coord(client)
    await c.async_probe_network_config()
    assert "rtsp" not in c.network_config
    client.gets.clear()
    await c.async_refresh_network_config()
    assert ISAPI_SECURITY_RTSP not in client.gets
    assert "rtsp" not in c.network_config


@pytest.mark.asyncio
async def test_refresh_ignores_unknown_key():
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    before = dict(c.network_config)
    await c.async_refresh_network_config("nonexistent")
    assert set(c.network_config) == set(before)


@pytest.mark.asyncio
async def test_refresh_noop_when_nothing_cached():
    """空缓存时不得建立客户端连接（省掉一次无谓的连接开销）。"""
    client = _FakeClient({})
    c = _make_coord(client)
    await c.async_refresh_network_config()
    assert client.gets == []


@pytest.mark.asyncio
async def test_refresh_wakes_listeners():
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    c.listener_wakes = 0
    await c.async_refresh_network_config("qos")
    assert c.listener_wakes == 1


@pytest.mark.asyncio
async def test_refresh_survives_device_going_away():
    """回读失败必须静默：设备刚被重启/断网时不能抛到平台层。

    回读末尾仍会唤醒 listeners（wakes 从 1→2）：这与既有
    async_refresh_motion_detection 一致——异常被 _probe_network_source
    内部吞掉后循环正常结束，末尾无条件唤醒。失败时也唤醒是有意为之，
    它只是触发一次实体重读，而缓存里的旧值保持不变（下面断言）。
    """
    client = _FakeClient(_full_routes())
    c = _make_coord(client)
    await c.async_probe_network_config()
    assert c.listener_wakes == 1
    client._fail_all = ISAPIError("gone", status_code=503)
    await c.async_refresh_network_config("qos")
    assert c.listener_wakes == 2
    assert len(c.network_config_value("qos")) == 3  # 旧值保留


# ── 5. 凭据不得进入缓存 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_parsed_cache_never_contains_credentials():
    """解析层不返回凭据，但 _raw_xml 会保留原文——这条断言把边界钉住：
    任何被平台层当作「值」读取的东西都不得含 community / 账户名。"""
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    parsed_blob = repr({
        k: v["parsed"] for k, v in c.network_config.items()
    }).lower()
    assert "publie" not in parsed_blob       # 176.10 的真实 SNMP write community
    assert "community" not in parsed_blob
    assert "192.168.9.10" not in parsed_blob  # httpHosts 的目标地址


@pytest.mark.asyncio
async def test_raw_xml_retains_original_document_for_write_back():
    """与上一条对照：_raw_xml 确实保留原文（写回需要它），
    证明「不暴露凭据」是靠解析层过滤，而不是靠丢数据。"""
    c = _make_coord(_FakeClient(_full_routes()))
    await c.async_probe_network_config()
    assert "publie" in c.network_config_raw("snmp")
