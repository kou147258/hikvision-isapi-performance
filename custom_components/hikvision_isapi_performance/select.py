"""Select platform for Hikvision ISAPI (v0.9 batch 4).

One ``select`` entity per image field the device exposes as an ENUMERATION —
116 of the fleet's 296 writable image controls. These are the settings whose
value is a choice among device-advertised tokens: WDR mode (close/open/auto),
white-balance style (13 real tokens across the fleet), shutter speed (21
speeds from 1/3 to 1/30000), noise-reduction mode, image-flip style,
supplemental-light mode, and so on.

WHY A NEW PLATFORM
------------------
The integration had switch / number / button but no select, so enum-valued
image settings had nowhere to go. A number entity cannot represent "1/25" and
a switch cannot represent seven back-light regions.

DISPLAY TEXT VS WIRE TOKENS
---------------------------
Options are shown in Chinese (``关闭`` / ``开启`` / ``自动``) but the value
written back is always the device's own token (``close`` / ``open`` /
``auto``). image_fields.enum_option_label supplies the display text; the
entity keeps a label->token map for the write path.

Tokens that are already human-readable are deliberately NOT translated —
shutter speeds (``1/25``), DSS multipliers (``*2``) and focus limits
(``600``) pass through unchanged, so the dropdown reads naturally instead of
inventing a Chinese name for a fraction.

THE MISSPELLED FIRMWARE
-----------------------
176.18 advertises ``BLC/enabled`` as an enum whose options are literally
``ture`` and ``false`` — its firmware misspells "true". Nine other devices
expose the same path as a plain bool. So:

  * the dropdown shows 开启 / 关闭, never the typo;
  * selecting 开启 writes back ``ture``, because sending ``true`` to a
    firmware that expects ``ture`` would be rejected.

This is the one place where display text and wire format deliberately
diverge, and it is pinned by tests in test_v09_image_entities.py.

CURRENT VALUE MATCHING
----------------------
``current_option`` must be one of ``options`` or HA renders the entity empty.
The parsed current value and the advertised options do not always share a
type: ``parse_image_channel`` coerces leaves (int 5), while capabilities list
options as strings (``["1"..."6"]``). Measured across the fleet that affects
18 fields, all of them purely an int-vs-str artifact — plus the boolean/enum
conflict on 176.18 above. ``capabilities.match_option_token`` normalises both
sides and returns the original token, so the match works and the write-back
stays device-legal.

When no option matches, ``current_option`` is None rather than a default:
picking the first option would display a setting the device does not have.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import capabilities as _caps
from . import image_entities as _ie
from . import image_fields as _specs
from .const import DOMAIN, ISAPI_IMAGE_CHANNELS
from .coordinator import HikvisionISAPICoordinator
from .entity import HikvisionISAPIEntity
from .isapi_client import ISAPIConnectionError, ISAPIClient, ISAPIError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up image enum selects once the probe has landed.

    ``coordinator.image_config`` is filled by a deferred background task, so
    it is normally empty here and the listener does the registering.
    """
    coordinator: HikvisionISAPICoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = _build_image_entities(coordinator, entry)
    async_add_entities(entities)

    if not getattr(
        coordinator, "_hikvision_isapi_performance_image_select_added", False
    ):
        coordinator.async_add_listener(
            _make_image_select_listener(coordinator, entry, async_add_entities)
        )


def _build_image_entities(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
) -> list[SelectEntity]:
    """Build one select per enum-valued image field on each probed channel.

    Returns ``[]`` while the probe has not completed — the normal state when
    platforms are first set up.
    """
    entities: list[SelectEntity] = []
    for channel_id in _ie.iter_probed_channels(coordinator):
        for cid, path, domain, core in _ie.iter_image_controls(
            coordinator, channel_id, _ie.KIND_SELECT
        ):
            entities.append(
                HikvisionISAPIImageSelect(
                    coordinator, entry, cid, path, domain, core
                )
            )
    return entities


def _make_image_select_listener(
    coordinator: HikvisionISAPICoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """One-shot listener: register enum selects after the probe.

    Must stay a plain sync function: HA's ``async_add_listener`` expects
    ``Callable[[], None]`` and calls callbacks synchronously, discarding the
    return value, so an ``async def`` here would never run its body (the
    v0.7.3 dead-listener defect). Latches only after registering something.
    """

    def _on_update() -> None:
        if getattr(
            coordinator, "_hikvision_isapi_performance_image_select_added", False
        ):
            return
        new_entities = _build_image_entities(coordinator, entry)
        if not new_entities:
            return
        coordinator._hikvision_isapi_performance_image_select_added = True  # type: ignore[attr-defined]
        async_add_entities(new_entities)

    return _on_update


class HikvisionISAPIImageSelect(HikvisionISAPIEntity, SelectEntity):
    """One writable image field whose domain is an enumeration.

    Writes through the whole-document PUT so the user's other 30+ image
    settings survive — see HikvisionISAPIImageRangeNumber for why emitting a
    minimal body is destructive.

    No ``translation_key``: up to 40 image controls exist per device and a
    shared key would make real HA render every one of them under an identical
    label (the v0.8 per-channel shadowing defect).
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: HikvisionISAPICoordinator,
        entry: ConfigEntry,
        channel_id: str,
        path: str,
        domain: dict[str, Any],
        core: bool,
    ) -> None:
        super().__init__(coordinator, entry)
        self._channel_id = str(channel_id)
        self._path = path
        self._domain = domain
        self._attr_unique_id = _ie.control_unique_id(
            entry.entry_id, self._channel_id, path
        )
        self._attr_name = _ie.control_label(coordinator, self._channel_id, path)
        icon = _ie.control_icon(path)
        if icon:
            self._attr_icon = icon
        # Long-tail fields (supported by <6 devices) are registered but stay
        # off the device page until the user enables them.
        self._attr_entity_registry_enabled_default = core

        # Display text -> wire token. Built from the device's own options so
        # the map can never offer a token this firmware does not accept.
        tokens = list(domain.get("options") or [])
        self._tokens = tokens
        self._attr_options = [_specs.enum_option_label(t) for t in tokens]
        self._label_to_token = dict(zip(self._attr_options, tokens))

    @property
    def current_option(self) -> str | None:
        """Current selection as DISPLAY text, or None when unmatched.

        Matched through ``match_option_token`` because the parsed value and
        the advertised options may differ in type (int 5 vs "5"), and on
        176.18 the value is a bool while the options are the misspelled
        strings ``ture``/``false``. Never falls back to a default: showing
        the first option would claim a setting the device does not have.
        """
        value = self.coordinator.image_field_value(self._channel_id, self._path)
        token = _caps.match_option_token(value, self._tokens)
        if token is None:
            return None
        return _specs.enum_option_label(token)

    async def async_select_option(self, option: str) -> None:
        """Write the wire token behind the chosen display label."""
        token = self._label_to_token.get(option)
        if token is None:
            # Not one of this device's advertised options. HA validates this
            # too, but a service call can pass anything, and writing an
            # unknown token would be rejected by the device.
            _LOGGER.warning(
                "Refusing to write image %s=%r: not an advertised option",
                self._path, option,
            )
            return

        coordinator = self.coordinator
        try:
            body = _caps.build_image_channel_body(
                coordinator.image_config_raw(self._channel_id),
                self._path,
                token,
            )
        except ValueError as exc:
            _LOGGER.warning(
                "Refusing to write image field %s: %s", self._path, exc
            )
            return

        path = ISAPI_IMAGE_CHANNELS.format(id=self._channel_id)
        try:
            async with ISAPIClient(
                host=coordinator._host,
                port=coordinator._port,
                username=coordinator._username,
                password=coordinator._password,
                verify_ssl=coordinator._verify_ssl,
                use_https=coordinator._use_https,
                timeout=10,
            ) as client:
                await client.put_xml(path, body)
        except (ISAPIConnectionError, ISAPIError) as exc:
            _LOGGER.warning(
                "Failed to set image %s=%s on channel %s: %s",
                self._path, token, self._channel_id, exc,
            )
            return

        entry_cache = coordinator.image_channel_entry(self._channel_id)
        if entry_cache:
            # Store the wire token verbatim — including 176.18's "ture" — so
            # current_option keeps matching options after the optimistic
            # update and before the read-back completes.
            entry_cache.setdefault("values", {})[self._path] = token
        self.async_write_ha_state()
        refresh = getattr(coordinator, "async_refresh_image_config", None)
        if refresh is not None:
            await refresh(self._channel_id)
        else:
            await coordinator.async_request_refresh()
