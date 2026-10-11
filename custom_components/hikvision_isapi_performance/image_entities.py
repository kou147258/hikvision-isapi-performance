"""v0.9 batch 4: dispatch of image controls to the right HA platform.

``capabilities.parse_image_capabilities`` answers, per device and per field,
what kind of control a field wants:

    bool   -> switch      (48 controls across the fleet)
    enum   -> select      (116)
    range  -> number      (132)

Three platform modules each need to walk the same nested structure —
probed channels x discovered domains — and each needs the same tier decision.
Left to themselves they drift: one platform forgets that ``kind`` is
device-specific, another forgets the disabled-by-default tier, and the three
end up disagreeing about which fields exist. So the walk lives here once, and
platforms only decide what to build from each yielded item.

WHY KIND MUST BE READ AT RUNTIME
--------------------------------
``BLC/enabled`` is a bool on 9 devices and an ENUM on 176.18, whose firmware
advertises the options as ``ture|false`` (it misspells "true"). A static table
mapping path -> platform would build a switch on that device and then have no
way to represent a choice between two options. Dispatching on
``domain["kind"]`` means the same path becomes a switch on nine devices and a
select on the tenth, which is what the hardware actually offers.

TIERS
-----
221 of the 296 controls are supported by >= 6 devices and are enabled by
default; the other 75 are registered but disabled
(``entity_registry_enabled_default=False``) so they do not crowd HA's device
page. The user asked for everything the device exposes to be added, and it is
— both tiers are created. See image_fields.py for the measured support counts.

Both totals are counted AFTER the config-document gate described in
``iter_image_controls``. Counting capabilities alone gives 340; the 44 extra
have no path in their channel's config and would read as permanent "unknown".

A channel is yielded only when the probe stored a complete pair of documents
(config + capabilities). Half a pair is never cached by the coordinator, so
nothing here needs to defend against it beyond the empty check.
"""

from __future__ import annotations

from typing import Any, Iterator

from . import image_fields as _specs

# The three kinds a device can advertise, mapped to the platform that should
# render them. Kept here so the set of supported kinds is defined once.
KIND_SWITCH = "bool"
KIND_SELECT = "enum"
KIND_NUMBER = "range"

SUPPORTED_KINDS = (KIND_SWITCH, KIND_SELECT, KIND_NUMBER)


def iter_image_controls(
    coordinator: Any, channel_id: str, kind: str
) -> Iterator[tuple[str, str, dict[str, Any], bool]]:
    """Yield ``(channel_id, path, domain, is_core)`` for one control kind.

    ``kind`` is one of ``bool`` / ``enum`` / ``range``; anything else yields
    nothing rather than raising, so a platform asking for a kind this module
    does not model simply builds no entities.

    Domains with no usable definition are skipped: ``parse_image_capabilities``
    only returns fields the device advertises a domain for, so an absent path
    means the device lacks that feature — building a control for it would
    produce an entity that can never read or write.

    A domain is ALSO skipped when the config document does not carry that
    path at all. This is the gate that was missing in the first cut, and it
    is why a real-device re-verification matters: capabilities is a
    *model-level* statement ("this firmware supports WDR"), while the config
    document is what *this channel* actually exposes. On NVR 176.64 the two
    diverge hard — capabilities advertises 11 writable domains but the mounted
    channel's config carries only Color (4 of the 11 paths). Building from
    capabilities alone produced 7 controls that could never read a value:
    permanent "unknown", exactly the complaint this whole effort set out to
    fix. Across the fleet the same gap affects 44 of 340 controls.

    The gate is deliberately ``path in values``, never ``values[path] is not
    None``. ``parse_image_channel`` maps empty element text to ``None``, so a
    config document that carries ``<SomeField></SomeField>`` yields
    ``path in values == True`` with a ``None`` value — the device exposes the
    field and has simply nothing selected yet, so the control must still be
    built and stay writable. No such case exists on the current fleet (0 of
    296 kept controls), but writing the gate as ``is not None`` would silently
    drop those devices the moment one appears.

    Careful reading the other way round: R17.17's ``ImageFlip/ImageFlipStyle``
    is NOT such a case. Its empty ``<ImageFlipStyle opt="...">`` block lives in
    the *capabilities* document only; the channel's config document has no
    ``ImageFlipStyle`` child at all, so the path is correctly excluded here
    rather than kept. Batch 2's test for that field reads its ``current`` value
    from capabilities, which is why the two documents are easy to conflate.

    Yields nothing while ``image_config`` is empty, which is the normal state
    when platforms are first set up: the probe is a deferred background task,
    so the platform listeners do the registering.
    """
    if kind not in SUPPORTED_KINDS:
        return

    getter = getattr(coordinator, "image_channel_entry", None)
    if getter is None:
        return
    entry = getter(channel_id)
    if not entry:
        return

    domains = entry.get("domains") or {}
    values = entry.get("values") or {}
    for path, domain in domains.items():
        if not isinstance(domain, dict) or domain.get("kind") != kind:
            continue
        # Gate on the config document actually carrying this path. A domain
        # the model advertises but this channel's config omits can never read
        # a value — see the docstring for the measured NVR case.
        if path not in values:
            continue
        yield (
            str(channel_id),
            path,
            domain,
            _specs.is_core_image_field(path),
        )


def iter_probed_channels(coordinator: Any) -> Iterator[str]:
    """Channel ids the probe stored a complete document pair for.

    Sorted for stable entity ordering, so a reload produces the same
    unique_ids in the same sequence rather than depending on dict insertion
    order from concurrent probes.
    """
    config = getattr(coordinator, "image_config", None) or {}
    return iter(sorted(str(cid) for cid in config))


def control_label(coordinator: Any, channel_id: str, path: str) -> str:
    """Human label for one image control: ``<channel name> <field>``.

    Includes the channel name because an NVR can have 13 channels, each with
    up to 40 image controls; without the prefix every channel would offer an
    identical "亮度" entity. Falls back to ``通道 N`` when the channel list has
    not landed yet, matching the convention used by the per-channel streaming
    sensors.
    """
    name = None
    for ch in getattr(coordinator, "channels", None) or []:
        if str(ch.get("id", "")) == str(channel_id):
            name = ch.get("name")
            break
    if not name:
        data = getattr(coordinator, "data", None)
        for ch in (getattr(data, "channels", None) or []):
            if str(ch.get("id", "")) == str(channel_id):
                name = ch.get("name")
                break
    prefix = name or f"通道 {channel_id}"
    return f"{prefix} {_specs.image_field_label(path)}"


def control_icon(path: str) -> str | None:
    """Icon for one image control, or None to let HA choose."""
    return _specs.image_field_icon(path)


def control_unique_id(entry_id: str, channel_id: str, path: str) -> str:
    """Stable unique_id encoding channel and field path.

    Slashes are replaced so the id stays readable in the entity registry and
    cannot collide with a path that merely contains a slash elsewhere.
    """
    slug = path.replace("/", "_")
    return f"{entry_id}_image_ch{channel_id}_{slug}"
