"""Pytest config — stub homeassistant modules so unit tests can import the
integration without a full HA install.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import types

# Ensure the project root (where ``custom_components/`` lives) is on
# sys.path so the test file's absolute imports work. Pytest's default
# sys.path[0] is the tests/ directory; without this insert Python
# can't find ``custom_components.<integration_domain>``.
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


def _install_stub(name: str, attrs: dict[str, object] | None = None) -> None:
    if name in sys.modules:
        return
    module = types.ModuleType(name)
    for k, v in (attrs or {}).items():
        setattr(module, k, v)
    sys.modules[name] = module


# Top-level homeassistant namespace
_install_stub("homeassistant")
# Parent sub-namespace so ``from homeassistant.helpers import X`` works
_install_stub("homeassistant.helpers")

# Core HA constants
_install_stub("homeassistant.const", {
    "CONF_HOST": "host",
    "CONF_PASSWORD": "password",
    "CONF_PORT": "port",
    "CONF_SCAN_INTERVAL": "scan_interval",
    "CONF_USERNAME": "username",
    "PERCENTAGE": "%",
    "Platform": types.SimpleNamespace(
        CAMERA="camera",
        SENSOR="sensor",
        BINARY_SENSOR="binary_sensor",
        SWITCH="switch",
        BUTTON="button",
        # v0.8: motion-detection sensitivity number entities.
        NUMBER="number",
        # v0.9 batch 4: image enum controls (WDR mode, white-balance style,
        # shutter speed). Without this member the integration's PLATFORMS list
        # raises AttributeError at import time, so no test could even collect.
        SELECT="select",
    ),
    "UnitOfTime": types.SimpleNamespace(SECONDS="s", HOURS="h"),
    "UnitOfInformation": types.SimpleNamespace(MEGABYTES="MB", GIGABYTES="GB"),
    "ATTR_DEVICE_ID": "device_id",
})

# Core
_install_stub("homeassistant.core", {
    "HomeAssistant": object,
    "ServiceCall": object,
    "callback": lambda f: f,
})

# Config entries
class _StubConfigFlow:
    """Stub base class for ConfigFlow subclasses.

    Real HA ConfigFlow.__init_subclass__ accepts a `domain=` keyword
    argument. Our stub needs to accept arbitrary kwargs without
    forwarding them to object.__init_subclass__.
    """

    def __init_subclass__(cls, **kwargs):
        # Silently accept and discard kwargs (domain=, etc.) so
        # `class HikvisionISAPIConfigFlow(ConfigFlow, domain=DOMAIN):`
        # works in unit tests without a real HA install.
        pass


_install_stub("homeassistant.config_entries", {
    "ConfigEntry": object,
    "ConfigFlow": _StubConfigFlow,
    "ConfigFlowResult": dict,
    "OptionsFlow": type("OptionsFlow", (), {}),
})

# Components — camera
#
# v0.8: real HA's ``Entity`` base defines the class-level default
# ``_attr_entity_registry_enabled_default = True``, inherited by every
# entity. The bare ``type()`` stubs lacked it, so a test asserting a
# non-duplicate channel's entity is "not disabled" raised AttributeError
# instead of seeing the True default. Give the command-style entity stubs
# (camera / sensor / switch / binary_sensor) a shared base carrying that
# default, faithfully mirroring HA rather than loosening the assertion.
class _EntityRegistryDefaultStub:
    _attr_entity_registry_enabled_default = True

    # v0.9 batch 3: real HA's ``Entity`` base derives these public
    # properties from the ``_attr_*`` class/instance defaults. The bare
    # ``type()`` stubs lacked them, so a test written against HA's actual
    # API (``e.entity_category``) raised AttributeError even though the
    # entity was correct — which is exactly the trap the ``_number_attr``
    # helpers below already avoid for NumberEntity.
    #
    # Deriving rather than loosening the assertion keeps tests honest:
    # an entity that forgot ``_attr_entity_category`` now reads as None
    # (a real defect) instead of silently passing.

    @property
    def unique_id(self):
        return getattr(self, "_attr_unique_id", None)

    @property
    def name(self):
        # HA falls back to the description's ``name`` when the entity sets
        # no _attr_name (the description-dataclass pattern sensor.py uses).
        value = getattr(self, "_attr_name", None)
        if value is None:
            desc = getattr(self, "entity_description", None)
            value = getattr(desc, "name", None) if desc is not None else None
        return value

    @property
    def entity_category(self):
        value = getattr(self, "_attr_entity_category", None)
        if value is None:
            desc = getattr(self, "entity_description", None)
            value = getattr(desc, "entity_category", None) if desc is not None else None
        return value

    @property
    def device_class(self):
        value = getattr(self, "_attr_device_class", None)
        if value is None:
            desc = getattr(self, "entity_description", None)
            value = getattr(desc, "device_class", None) if desc is not None else None
        return value

    @property
    def translation_key(self):
        value = getattr(self, "_attr_translation_key", None)
        if value is None:
            desc = getattr(self, "entity_description", None)
            value = (
                getattr(desc, "translation_key", None) if desc is not None else None
            )
        return value

    @property
    def icon(self):
        value = getattr(self, "_attr_icon", None)
        if value is None:
            desc = getattr(self, "entity_description", None)
            value = getattr(desc, "icon", None) if desc is not None else None
        return value


_install_stub("homeassistant.components.camera", {
    "Camera": type("Camera", (_EntityRegistryDefaultStub,), {}),
})

# Components — sensor
# Real HA declares ``SensorEntityDescription`` as a frozen dataclass, and
# the integration subclasses it with ``@dataclass(frozen=True,
# kw_only=True)``. A plain-class stub broke that: the subclass's
# ``@dataclass`` could not inherit ``key`` / ``translation_key`` / etc.
# from a non-dataclass base, so importing sensor.py raised
# ``TypeError: __init__() got an unexpected keyword argument 'key'``.
# The old tests never hit this because they read sensor.py with regex
# instead of importing it.
@dataclasses.dataclass(frozen=True, kw_only=True)
class _SensorEntityDescriptionStub:
    key: str = ""
    name: str | None = None
    translation_key: str | None = None
    icon: str | None = None
    device_class: object = None
    state_class: object = None
    native_unit_of_measurement: object = None
    suggested_display_precision: int | None = None
    options: object = None
    entity_category: object = None
    has_entity_name: bool | None = None
    # v0.8: entities that would otherwise show a permanently-misleading
    # value (storage free/usage on quota-mode devices) are registered
    # but disabled by default. HA reads this off the description.
    entity_registry_enabled_default: bool = True


_install_stub("homeassistant.components.sensor", {
    "SensorDeviceClass": types.SimpleNamespace(
        DURATION="duration",
        FREQUENCY="frequency",
        DATA_RATE="data_rate",
        DATA_SIZE="data_size",
        PERCENTAGE="percentage",
        # v0.8: last_boot_time (TIMESTAMP) and HDD status / codec
        # (ENUMERATION) entities.
        TIMESTAMP="timestamp",
        ENUMERATION="enum",
    ),
    "SensorEntity": type("SensorEntity", (_EntityRegistryDefaultStub,), {}),
    "SensorEntityDescription": _SensorEntityDescriptionStub,
    "SensorStateClass": types.SimpleNamespace(
        MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing"
    ),
})

# Components — switch
_install_stub("homeassistant.components.switch", {
    "SwitchEntity": type("SwitchEntity", (_EntityRegistryDefaultStub,), {}),
})

# Components — button
_install_stub("homeassistant.components.button", {
    "ButtonEntity": type("ButtonEntity", (_EntityRegistryDefaultStub,), {}),
})

# Components — binary sensor
# ``_EntityRegistryDefaultStub`` (defined above, before the camera stub)
# carries real HA's class-level ``_attr_entity_registry_enabled_default``
# default; see the note there.
_install_stub("homeassistant.components.binary_sensor", {
    "BinarySensorDeviceClass": types.SimpleNamespace(
        CONNECTIVITY="connectivity",
        RUNNING="running",
        MOTION="motion",
        # v0.6.26: device_time_abnormal binary sensor uses PROBLEM
        # device class so HA renders it red on the device card.
        PROBLEM="problem",
        # v0.8: tamper (遮挡) event binary sensor from alertStream.
        TAMPER="tamper",
    ),
    "BinarySensorEntity": type(
        "BinarySensorEntity", (_EntityRegistryDefaultStub,), {}
    ),
})

# Components — number (v0.8: motion-detection sensitivity slider)
# Real HA's ``NumberEntity`` derives ``native_min_value`` /
# ``native_max_value`` / ``native_step`` properties from the ``_attr_*``
# class defaults, and ``native_value`` is overridden by the entity. A
# bare ``type()`` stub lacks those properties, so tests reading
# ``n.native_min_value`` would fail even though the entity is correct.
def _number_attr(name, default):
    def _get(self):
        return getattr(self, f"_attr_native_{name}", default)
    return property(_get)


class _NumberEntityStub(_EntityRegistryDefaultStub):
    # v0.9 batch 3: inherits _EntityRegistryDefaultStub so NumberEntity gets
    # the same HA-derived properties (unique_id / name / entity_category /
    # device_class / translation_key / icon) that the camera / sensor /
    # switch / binary_sensor stubs already had. Without it, a test written
    # against HA's real API (``e.entity_category``) raised AttributeError on
    # number entities specifically, even though the entity set _attr_* right.
    native_min_value = _number_attr("min_value", 0.0)
    native_max_value = _number_attr("max_value", 100.0)
    native_step = _number_attr("step", 1.0)

    @property
    def native_value(self):
        return getattr(self, "_attr_native_value", None)

    async def async_set_native_value(self, value):
        self._attr_native_value = value


_install_stub("homeassistant.components.number", {
    "NumberEntity": _NumberEntityStub,
    "NumberMode": types.SimpleNamespace(BOX="box", SLIDER="slider"),
})


# Components — select (v0.9 batch 4: image enum controls such as
# WhiteBalanceStyle / WDR mode / Shutter speed).
# Mirrors real HA's ``SelectEntity``: ``options`` and ``current_option`` are
# properties derived from the ``_attr_*`` defaults, and HA validates that
# ``current_option`` is either None or one of ``options``. The stub exposes
# the same surface so tests can assert that invariant without a real HA
# install.
class _SelectEntityStub(_EntityRegistryDefaultStub):
    @property
    def options(self):
        return getattr(self, "_attr_options", [])

    @property
    def current_option(self):
        return getattr(self, "_attr_current_option", None)

    async def async_select_option(self, option):
        self._attr_current_option = option


_install_stub("homeassistant.components.select", {
    "SelectEntity": _SelectEntityStub,
})

# Helpers — entity (v0.8: entity_category for diagnostic/config split)
_install_stub("homeassistant.helpers.entity", {
    "EntityCategory": types.SimpleNamespace(
        DIAGNOSTIC="diagnostic",
        CONFIG="config",
    ),
})

# Exceptions
_install_stub("homeassistant.exceptions", {
    "ConfigEntryNotReady": Exception,
})

# Helpers — update coordinator
async def _stub_async_added_to_hass(self):
    """Default async_added_to_hass for stub CoordinatorEntity."""
    return None


def _stub_async_write_ha_state(self):
    """Record that the entity asked HA to re-render its state.

    Real HA's ``Entity.async_write_ha_state`` schedules a state push. The
    recording switch and the v0.8 motion switch/number all call it after
    an optimistic update. Tests assert it was invoked (so a write path that
    forgets to refresh the UI is caught) rather than driving the real HA
    state machine.
    """
    self._ha_state_writes = getattr(self, "_ha_state_writes", 0) + 1


async def _stub_async_shutdown(self):
    """Default async_shutdown for stub DataUpdateCoordinator.

    Real HA's ``DataUpdateCoordinator.async_shutdown`` cancels the
    scheduled refresh task. The integration overrides it in v0.8 to stop
    the alertStream reader and then chains to ``super()``, so the stub
    must provide the method or that chain raises AttributeError.
    """
    return None


_install_stub("homeassistant.helpers.update_coordinator", {
    "DataUpdateCoordinator": type(
        "DataUpdateCoordinator",
        (),
        {
            "__class_getitem__": classmethod(lambda cls, _x: cls),
            "async_shutdown": _stub_async_shutdown,
        },
    ),
    "CoordinatorEntity": type(
        "CoordinatorEntity",
        (),
        {
            "__class_getitem__": classmethod(lambda cls, _x: cls),
            "__init__": lambda self, coordinator: setattr(self, "coordinator", coordinator),
            "async_added_to_hass": _stub_async_added_to_hass,
            "_handle_coordinator_update": lambda self: None,
            # v0.8: real HA defines this on the Entity base class, which
            # CoordinatorEntity inherits. The recording switch already
            # called it, but no test had ever exercised a switch PUT path,
            # so the gap stayed hidden until the motion switch tests.
            "async_write_ha_state": _stub_async_write_ha_state,
        },
    ),
    "UpdateFailed": type("UpdateFailed", (Exception,), {}),
})

# Helpers — entity platform
_install_stub("homeassistant.helpers.entity_platform", {
    "AddEntitiesCallback": object,
})

# Helpers — aiohttp client
_install_stub("homeassistant.helpers.aiohttp_client", {
    "async_get_clientsession": lambda hass: None,
})

# Helpers — device registry
_install_stub("homeassistant.helpers.device_registry", {
    "async_get": lambda hass: types.SimpleNamespace(
        async_get=lambda device_id: None,
    ),
    # DeviceInfo is a TypedDict in real HA. The integration only reads
    # fields from the dict it builds, so a plain dict class is enough
    # for our unit tests.
    "DeviceInfo": dict,
})

# Helpers — config validation
_install_stub("homeassistant.helpers.config_validation", {
    "string": str,
})

# Helpers — selector
_ = sys.modules  # silence linter unused-import for sys
selector = types.ModuleType("homeassistant.helpers.selector")
selector.BooleanSelector = lambda: None
selector.NumberSelector = lambda *a, **k: None
selector.NumberSelectorConfig = lambda **k: None
selector.NumberSelectorMode = types.SimpleNamespace(BOX="box")
sys.modules["homeassistant.helpers.selector"] = selector


# ---- v0.6.12: pytest-asyncio fixture ----
# The httpx-based ISAPIClient tests need an event loop. Configure
# auto mode so we can write ``async def test_...`` without explicit
# ``@pytest.mark.asyncio`` decoration on each test.
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402


def pytest_collection_modifyitems(config, items):
    """Auto-mark async tests with asyncio mode."""
    for item in items:
        if isinstance(item, pytest.Function):
            if item.get_closest_marker("asyncio") is None:
                if hasattr(item, "obj") and hasattr(item.obj, "__code__"):
                    if item.obj.__code__.co_flags & 0x100:  # CO_COROUTINE
                        item.add_marker(pytest.mark.asyncio)


@pytest.fixture
def event_loop_policy():
    """Default policy; tests share the loop pytest-asyncio manages."""
    import asyncio as _asyncio
    return _asyncio.DefaultEventLoopPolicy()
