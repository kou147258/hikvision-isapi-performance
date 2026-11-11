"""Entity-level capability gating for Hikvision ISAPI (v0.8).

Answers one question: **does this device actually provide the data an
entity would show?** Platforms consult this module so they only create
entities that have a real data source — eliminating the permanently
"unknown" entities the user reported (reboot count on NVRs, recording
state, motion config on devices that 403 the endpoint).

This is deliberately separate from ``coordinator._parse_capabilities``,
which parses ``/System/capabilities`` for *device classification*
(IPC/NVR/DVR cross-check, channel-count validation). This module gates
*individual entities* across many endpoints.

Every function is pure — XML/dict in, structured result out, no network
I/O — so the whole surface is covered by tests driven with real device
captures (``tests/fixtures_v08``).

Fleet facts this encodes (12 devices probed 2026-09-27):
  * ``totalRebootCount`` — 6/12 return it; 3 IPCs + all 3 NVRs lack it.
    A value of 0 is distinct from an absent field.
  * ``InputProxyChannelList`` ``size`` attribute is **unreliable**:
    176.64 declares size=19 (13 real), 176.65 declares size=0 (8 real).
    Always count ``<InputProxyChannel>`` blocks.
  * trackID = ``{channel}01`` (101, 201, … 1301). Out-of-range trackIDs
    cause a whole-request 400 on some devices, so generate exactly the
    channels present.
  * ``searchResultPosition=0`` returns the *earliest* segments, so the
    search window must stay short or stale data is returned.
  * ``maxResults`` truncates (``responseStatusStrg=MORE``) below
    ``2 × channels`` — 13 tracks with maxResults=13 covered only 12.
  * motionDetection — 11/12 usable (176.65 → 403). ``sensitivityLevel``
    may be nested under ``MotionDetectionLayout`` or flat.
  * recording search — endpoint usable on 9/12, real data on 4/12.

⚠️ **``/Event/triggers`` must NOT gate event sensors.** The catalog it
returns is not what the device actually pushes. Probed on the fleet:
176.18, 176.12, 176.13 and 176.52 all list ``VMD`` + ``tamperdetection``
but **none lists ``videoloss``** — while alertStream delivers
``videoloss`` events on 10 of 11 devices. Gating on the catalog would
therefore never create a video_loss sensor on any device. ``parse_event_types``
is a *diagnostic* only (which smart features the firmware advertises);
event sensors are created from what alertStream is observed to emit.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from xml.etree import ElementTree as ET

__all__ = [
    "SEARCH_WINDOW_MINUTES",
    "has_reboot_count",
    "reboot_count_value",
    "count_proxy_channels",
    "track_ids",
    "search_max_results",
    "parse_motion_detection",
    "build_motion_detection_body",
    "MOTION_SENSITIVITY_MIN",
    "MOTION_SENSITIVITY_MAX",
    "parse_event_types",
    "event_types_to_sensor_keys",
    "recording_available",
    "parse_recording_segments",
    "derive_recording_status",
    "DEFAULT_RECORDING_TOLERANCE_SECONDS",
    "build_search_body",
    "parse_streaming_sessions",
    # v0.9 batch 1: fields already present in the /System/status response
    # the integration fetches on every poll, but which the pre-v0.9 parser
    # discarded. Zero extra network cost.
    "parse_dome_info",
    "parse_camera_usage",
    "parse_status_extras",
    # v0.9 batch 2: runtime value-domain discovery for writable image
    # controls. Domains differ per device (probed: WhiteBalanceRed max=255
    # on IPC vs max=100 on NVR), so they must be read from each device's
    # /Image/channels/{id}/capabilities and never hard-coded.
    "parse_image_field_domain",
    "parse_image_capabilities",
    # v0.9 batch 3 — network / security configuration
    "parse_qos_dscp",
    "build_qos_body",
    "QOS_DSCP_MIN",
    "QOS_DSCP_MAX",
    "parse_ddns",
    "build_ddns_body",
    "parse_snmp",
    "build_snmp_body",
    "parse_rtsp_certificate",
    "parse_http_hosts",
    "parse_time_extras",
    # v0.9 batch 4 — whole-document image config + two-way audio
    "parse_image_channel",
    "build_image_channel_body",
    "parse_two_way_audio",
    "build_two_way_audio_body",
    "TWO_WAY_AUDIO_VOLUME_MIN",
    "TWO_WAY_AUDIO_VOLUME_MAX",
    # v0.9 batch 4 — enum token matching + range reconciliation
    "normalize_token",
    "match_option_token",
    "effective_range",
    # v0.9 batch 5 — record-track stream parameters (fills the recorder
    # codec/resolution/bitrate gap). Frame rate is parsed but must not be
    # used to fill the encoding frame rate; see parse_track_description.
    "parse_track_description",
    "fill_stream_gaps",
    "track_id_for_channel",
    "track_ids_for_channels",
    # v0.9: strict inverse of track_id_for_channel, needed to synthesize
    # channel entries from track data when /Streaming/channels is unavailable.
    "channel_tier_from_track_id",
]

# Search window for recording-segment queries. Kept short on purpose:
# ``searchResultPosition=0`` returns the *earliest* matching segments, so
# a long window (probed: 24 h) returns stale data from the start of the
# window and hides the current recording position. 5 minutes reliably
# surfaces the segment being written right now without ever tripping the
# whole-request 400 seen with larger window+maxResults combinations.
SEARCH_WINDOW_MINUTES = 5

_TRUE = frozenset({"true", "1", "yes", "on"})
_FALSE = frozenset({"false", "0", "no", "off"})

# alertStream / Event-triggers eventType → binary_sensor key we build.
# Both the trigger-catalog spelling (``tamperdetection``) and the
# alertStream spelling (``tamper``) map to the same key. Anything not
# listed produces no sensor — we never create an entity for an event
# type we don't model.
_EVENT_TO_SENSOR_KEY = {
    "vmd": "motion",
    "motion": "motion",
    "videoloss": "video_loss",
    "video_loss": "video_loss",
    "tamper": "tamper",
    "tamperdetection": "tamper",
}

# ``<eventType>facedetection-1</eventType>`` → base type ``facedetection``.
_SUFFIX_RE = re.compile(r"-\d+$")

# Hikvision documents carry a default namespace. Stripping it lets plain
# tag names match in ``find``/``findall`` — the same trick
# ``isapi_client._strip_xmlns`` applies to fetched responses. Kept local
# so this module stays free of client imports (it is pure parsing).
_XMLNS_RE = re.compile(r'\s+xmlns(?::\w+)?\s*=\s*["\'][^"\']*["\']')


def _strip_xmlns(text: str) -> str:
    return _XMLNS_RE.sub("", text)


def _text(el: ET.Element | None, *path: str) -> str | None:
    if el is None:
        return None
    node = el
    for tag in path:
        node = node.find(tag)
        if node is None:
            return None
    return node.text


def _as_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    s = raw.strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    return None


def _as_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except (TypeError, ValueError):
        return None


def _parse_dt(raw: str | None) -> datetime | None:
    """Parse an ISAPI timestamp to a tz-aware datetime.

    Accepts both ``...Z`` and ``...+08:00`` forms (the fleet shows both
    across endpoints). Returns None on anything unparseable so callers
    show "unknown" rather than a wrong date.
    """
    if not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ── 1. reboot_count gating ─────────────────────────────────────────


def has_reboot_count(root: ET.Element | None) -> bool:
    """True only when ``<totalRebootCount>`` is actually present.

    A reported ``0`` counts as present (the device did answer, "rebooted
    0 times" is real data). An absent field returns False so the entity
    is not created — otherwise the six NVRs/older IPCs would show a
    permanent "unknown".
    """
    if root is None:
        return False
    node = root.find(".//totalRebootCount")
    return node is not None and node.text is not None


def reboot_count_value(root: ET.Element | None) -> int | None:
    """The integer reboot count, or None when absent/non-numeric."""
    if root is None:
        return None
    return _as_int(_text(root, ".//totalRebootCount"))


# ── 2. channel count (size attribute is a trap) ────────────────────


def count_proxy_channels(root: ET.Element | None) -> int:
    """Count ``<InputProxyChannel>`` blocks — never trust ``size``.

    Real firmware disagrees with its own ``size`` attribute:
    176.64 says size=19 but lists 13 channels; 176.65 says size=0 but
    lists 8. ``findall`` matches by tag name regardless of the optional
    ``version`` attribute some firmwares add to the open tag.
    """
    if root is None:
        return 0
    return len(root.findall(".//InputProxyChannel"))


# ── 3. recording-search parameters ─────────────────────────────────


def track_ids(channel_count: int) -> list[str]:
    """Build the trackID list for a recording search.

    Convention: ``{channel}01`` (main stream). Probed on 176.64:
    trackIDs 101, 201, … 1301 all return that channel's recordings.
    Generating more trackIDs than the device has channels makes some
    firmwares reject the *whole* request with 400 "Invalid track id",
    so callers must pass the exact count.
    """
    if channel_count <= 0:
        return []
    return [f"{i}01" for i in range(1, channel_count + 1)]


def search_max_results(channel_count: int) -> int:
    """``maxResults`` large enough that no channel is truncated away.

    The device caps returned segments at ``maxResults`` and flags
    ``responseStatusStrg=MORE`` when there are more. Probed: 13 tracks
    with maxResults=13 returned only 12 distinct trackIDs (one channel
    lost to truncation); maxResults=20 returned all 13. Two per channel
    is the safe margin (a channel being written spans the previous and
    current segment), with a floor of 10 for single-channel devices.
    """
    return max(2 * channel_count, 10)


# ── 4. motion detection config ─────────────────────────────────────


def parse_motion_detection(root: ET.Element | None) -> dict[str, Any] | None:
    """Extract ``enabled`` + ``sensitivity_level`` from motionDetection.

    Returns None when the endpoint failed (root is None — e.g. 176.65's
    403), so no switch/number entity is created there. When the endpoint
    answered, returns a dict whose fields may individually be None (the
    device may omit one) — never a fabricated default.

    ``sensitivityLevel`` appears nested under ``MotionDetectionLayout``
    on the fleet's firmware but some variants put it flat on the root;
    both are read.
    """
    if root is None:
        return None
    enabled = _as_bool(_text(root, "enabled"))
    sens = _as_int(_text(root, ".//sensitivityLevel"))
    return {"enabled": enabled, "sensitivity_level": sens}


# Sensitivity domain is 0..100 on every fleet device (``sensitivityLevel``).
MOTION_SENSITIVITY_MIN = 0
MOTION_SENSITIVITY_MAX = 100


def build_motion_detection_body(
    raw_xml: str,
    *,
    enabled: bool | None = None,
    sensitivity_level: int | None = None,
) -> str:
    """Build a motionDetection PUT body that changes ONLY what was asked.

    This is the one place the integration writes camera *configuration*, so
    it must not be destructive. The real document carries the user's
    detection region and timings:

        <regionType>grid</regionType>
        <Grid><rowGranularity>18</rowGranularity>
              <columnGranularity>22</columnGranularity></Grid>
        <samplingInterval>5</samplingInterval>
        <startTriggerTime>1000</startTriggerTime><endTriggerTime>1000</endTriggerTime>
        <MotionDetectionLayout><sensitivityLevel>60</sensitivityLevel>
          <layout><gridMap>fffffc...</gridMap></layout></MotionDetectionLayout>

    Sending a hand-built ``<MotionDetection><enabled>false</enabled>
    </MotionDetection>`` would reset every field we omitted — wiping the
    gridMap the user drew and forcing them to re-mask the scene. So we
    parse the captured document, mutate only the targeted nodes, and
    serialize it back with everything else byte-identical.

    ``enabled`` and ``sensitivity_level`` may both be given (the caller is
    writing a value it just read back) but at least one is required —
    passing neither is a caller bug, and silently PUTting an unchanged
    document would hide it.
    """
    if enabled is None and sensitivity_level is None:
        raise ValueError(
            "build_motion_detection_body needs enabled and/or sensitivity_level"
        )
    if sensitivity_level is not None and not (
        MOTION_SENSITIVITY_MIN <= sensitivity_level <= MOTION_SENSITIVITY_MAX
    ):
        raise ValueError(
            f"sensitivity_level {sensitivity_level} outside "
            f"{MOTION_SENSITIVITY_MIN}..{MOTION_SENSITIVITY_MAX}"
        )

    root = None
    if raw_xml and raw_xml.strip():
        try:
            root = ET.fromstring(_strip_xmlns(raw_xml).strip())
        except ET.ParseError:
            root = None

    if root is None:
        # No usable captured document (probe failed to retain raw XML).
        # Emit a minimal document with only the requested field rather
        # than guessing the device's defaults.
        root = ET.Element("MotionDetection")

    if enabled is not None:
        node = root.find("enabled")
        if node is None:
            # Insert as the first child: firmware is order-tolerant on
            # read but the canonical document has <enabled> first.
            node = ET.Element("enabled")
            root.insert(0, node)
        node.text = "true" if enabled else "false"

    if sensitivity_level is not None:
        node = root.find(".//sensitivityLevel")
        if node is None:
            layout = root.find("MotionDetectionLayout")
            if layout is None:
                layout = ET.SubElement(root, "MotionDetectionLayout")
            node = ET.SubElement(layout, "sensitivityLevel")
        node.text = str(sensitivity_level)

    return ET.tostring(root, encoding="unicode")


# ── 5. event-type catalog ──────────────────────────────────────────


def parse_event_types(root: ET.Element | None) -> set[str]:
    """Collect supported event types from ``/Event/triggers``.

    Strips per-channel numeric suffixes (``facedetection-1`` →
    ``facedetection``) so the set describes *which kinds* of events the
    device can emit, not how many channels. Returns an empty set when
    the endpoint is unavailable (3/12 devices) — callers then fall back
    to the event types actually seen on alertStream.
    """
    if root is None:
        return set()
    out: set[str] = set()
    for node in root.findall(".//eventType"):
        raw = (node.text or "").strip()
        if not raw:
            continue
        out.add(_SUFFIX_RE.sub("", raw))
    return out


def event_types_to_sensor_keys(event_types: set[str]) -> set[str]:
    """Map device event types to the binary-sensor keys we build.

    Only VMD (motion), videoloss (video_loss) and tamper are modelled;
    everything else (diskfull, ipconflict, …) yields no sensor. This is
    what keeps a device that advertises 18 event types from sprouting
    18 entities, 15 of which we can't render meaningfully.
    """
    keys: set[str] = set()
    for et in event_types or ():
        key = _EVENT_TO_SENSOR_KEY.get((et or "").strip().lower())
        if key:
            keys.add(key)
    return keys


# ── 6. recording-search results ────────────────────────────────────


def recording_available(root: ET.Element | None) -> bool:
    """True when the search returned at least one recording segment.

    ``NO MATCHES`` (device has no storage / recording not configured)
    and a failed endpoint (root is None — 176.51/52/53 return 403) both
    yield False, so no recording entity is created. This is the gate
    that replaces the old always-"unknown" recording binary sensor.
    """
    if root is None:
        return False
    return bool(root.findall(".//searchMatchItem"))


def parse_recording_segments(root: ET.Element | None) -> list[dict[str, Any]]:
    """Parse each ``<searchMatchItem>`` into a structured segment.

    Fields per segment: ``track_id``, ``start``/``end`` (tz-aware
    datetimes), ``codec_type``, ``lock_status``, ``record_type``. The
    caller derives "recording active" (latest end >= now - tolerance)
    and "last recording time" from these — see the v0.8 design doc for
    why the end time is a *planned* segment boundary, not the live
    write position.
    """
    if root is None:
        return []
    segments: list[dict[str, Any]] = []
    for item in root.findall(".//searchMatchItem"):
        track = _text(item, "trackID")
        start = _parse_dt(_text(item, ".//startTime"))
        end = _parse_dt(_text(item, ".//endTime"))
        if track is None or start is None or end is None:
            continue
        codec = _text(item, ".//codecType")
        lock = _text(item, ".//lockStatus")
        # metadataDescriptor looks like
        # "recordType.meta.hikvision.com/timing" → record_type "timing".
        meta = _text(item, ".//metadataDescriptor") or ""
        record_type = meta.rsplit("/", 1)[-1] if meta else None
        segments.append({
            "track_id": track.strip(),
            "start": start,
            "end": end,
            "codec_type": (codec or "").strip() or None,
            "lock_status": (lock or "").strip() or None,
            "record_type": record_type,
        })
    return segments


# ── 7. recording-activity derivation ───────────────────────────────

# Default tolerance for "is this channel recording right now?".
#
# The device pre-allocates each segment's *planned* end time, so the
# newest segment's ``end`` normally sits at or slightly after "now".
# Probed on 176.10: a fresh segment's end was 3 seconds *before* the
# sample instant (the next segment had not yet been written to the
# index), which made a strict ``end >= now`` test flip to False at every
# segment boundary. 60 s absorbs that boundary jitter without being so
# loose that a genuinely-stopped channel looks active for long.
DEFAULT_RECORDING_TOLERANCE_SECONDS = 60


def _channel_from_track(track_id: str) -> str | None:
    """``101`` → ``"1"``, ``1301`` → ``"13"``; None if not derivable.

    trackID is ``{channel}{stream}`` with a 2-digit stream suffix, so the
    channel number is everything but the last two characters. A trackID
    that doesn't fit that shape (too short, non-numeric) is skipped
    rather than guessed.
    """
    t = (track_id or "").strip()
    if len(t) < 3 or not t.isdigit():
        return None
    return t[:-2]


def derive_recording_status(
    segments: list[dict[str, Any]],
    now: datetime | None = None,
    tolerance_seconds: int = DEFAULT_RECORDING_TOLERANCE_SECONDS,
) -> dict[str, dict[str, Any]]:
    """Map recording segments to per-channel recording activity.

    Returns ``{channel_id: {recording_active, last_recording_time,
    codec_type, record_type}}``. Empty dict when there are no segments
    (NO MATCHES, or an endpoint that 403'd) so no recording entity is
    created.

    **This is a derived value, not a device-reported status bit.** The
    device gives us segment *planned* end times, not a live
    "recording=true" flag (``Recording/channels/*/status`` is 403/404 on
    all 12 fleet devices). The rule is:

        recording_active = (newest segment end >= now - tolerance)

    Consequences the user must know (documented in v0.8-design.md):
      * A channel that just stopped recording stays ``True`` until its
        last pre-allocated segment's planned end passes — detection lag
        ≈ one segment length (17–358 min observed on the fleet).
      * ``last_recording_time`` is always the newest segment end, so the
        user can see how stale the "active" verdict is.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    # Newest end per channel, plus that segment's codec/recordType.
    latest: dict[str, dict[str, Any]] = {}
    for seg in segments:
        end = seg.get("end")
        if end is None:
            continue
        ch = _channel_from_track(seg.get("track_id", ""))
        if ch is None:
            continue
        cur = latest.get(ch)
        if cur is None or end > cur["end"]:
            latest[ch] = {
                "end": end,
                "codec_type": seg.get("codec_type"),
                "record_type": seg.get("record_type"),
            }

    out: dict[str, dict[str, Any]] = {}
    cutoff = now - timedelta(seconds=tolerance_seconds)
    for ch, info in latest.items():
        out[ch] = {
            "recording_active": info["end"] >= cutoff,
            "last_recording_time": info["end"],
            "codec_type": info["codec_type"],
            "record_type": info["record_type"],
        }
    return out


# ── 8. recording-search request body ───────────────────────────────


def build_search_body(
    track_ids: list[str],
    window_minutes: int = SEARCH_WINDOW_MINUTES,
    max_results: int = 20,
    now: datetime | None = None,
    search_id: str | None = None,
) -> str:
    """Build the ``POST /ISAPI/ContentMgmt/search`` request body.

    The exact shape was validated against the fleet (returns 200 on all
    devices that support the endpoint). Notes encoded from probing:

      * ``searchResultPosition=0`` returns the *earliest* segments in the
        window, so ``window_minutes`` must stay short (default 5) — a long
        window returns stale data and hides the current recording position.
      * ``max_results`` must be >= 2 × channel count (see
        ``search_max_results``); too small truncates channels away.
      * ``searchID`` must be unique per query — the device deduplicates
        and paginates on it. Callers omit it in production (a UUID is
        generated); tests inject a fixed one.
      * ``now`` is injectable so tests are deterministic; naive datetimes
        are treated as UTC.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    start = (now - timedelta(minutes=window_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    sid = search_id if search_id is not None else str(uuid.uuid4()).upper()
    ids = "".join(f"<trackID>{t}</trackID>" for t in track_ids)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<CMSearchDescription>\n"
        f"<searchID>{sid}</searchID>\n"
        f"<trackIDList>{ids}</trackIDList>\n"
        "<timeSpanList><timeSpan>"
        f"<startTime>{start}</startTime><endTime>{end}</endTime>"
        "</timeSpan></timeSpanList>\n"
        f"<maxResults>{max_results}</maxResults>\n"
        "<searchResultPosition>0</searchResultPosition>\n"
        "<metadataList><metadataDescriptor>"
        "//recordType.meta.std-cgi.com"
        "</metadataDescriptor></metadataList>\n"
        "</CMSearchDescription>"
    )


# ── 8. active streaming sessions ──────────────────────────────────


def parse_streaming_sessions(root: ET.Element | None) -> int | None:
    """Count active streaming sessions, or None if this isn't a session list.

    Discovered while fixing the v0.8 ``online`` tri-state bug: the IPC
    per-channel status endpoint ``/ISAPI/Streaming/channels/{id}/status``
    does **not** return a channel status. It returns a
    ``StreamingSessionStatusList`` — the set of currently-active streaming
    sessions. Probed across the 12-device fleet (probe_sessions.py,
    2026-10-04):

    ==================  ==================================  ========
    Device              status endpoint response            sessions
    ==================  ==================================  ========
    9 IPCs              ``StreamingSessionStatusList``      2–7
    176.64 NVR          ``InputProxyChannelStatus``         —
    176.65 DVR          ``InputProxyChannelStatus``         —
    192.168.10.17 NVR   ``InputProxyChannelStatus``         —
    ==================  ==================================  ========

    The device-level ``/ISAPI/Streaming/sessions`` endpoint fails on
    **12/12** devices, so this per-channel response is the only source.

    Returns:
      * ``int`` — session count, when the response really is a session
        list. **``0`` is a valid, meaningful reading** (nobody is pulling
        the stream right now) and must not be conflated with ``None``.
      * ``None`` — any other response shape (the NVR/DVR
        ``InputProxyChannelStatus``, or a failed endpoint). Callers use
        this to skip entity creation entirely, rather than building a
        permanently-empty sensor on devices that never report sessions.

    Privacy: the only payload inside each ``<StreamingSessionStatus>`` is
    ``clientAddress/ipAddress`` — probed, there is no sessionId, stream
    type, or transport info. So this function deliberately returns a bare
    count and **never** the addresses: exposing them would publish the
    user's LAN topology (who is watching which camera) for no monitoring
    benefit. See test_session_parser_never_exposes_client_ips.
    """
    if root is None:
        return None
    tag = root.tag.split("}")[-1]  # strip any XML namespace
    if tag != "StreamingSessionStatusList":
        return None
    return len(root.findall(".//StreamingSessionStatus"))


# ── 9. v0.9: /System/status fields the pre-v0.9 parser discarded ──
#
# ``/ISAPI/System/status`` is fetched on EVERY poll and already parsed by
# ``coordinator._parse_system_status`` — but that parser only extracted 8
# fields and threw the rest of the response away. Probing the full
# response across the 12-device fleet (probe_captures/v09_wide, captured
# 2026-10-04) showed three more groups of real telemetry sitting in the
# same payload, at ZERO extra network cost:
#
#   DomeInfoList  PTZ/dome lifetime counters   6/12 devices (dome IPCs only)
#   CameraList    lens actuation counters      6/12 devices (same six)
#   memoryDescription / cpuDescription         12/12 and 11/12
#   batteryAllowance / videoRewritingTimes     1/12 (176.10 only)
#
# Fleet split (real captures):
#   dome + camera present : 176.10, 176.12, 176.13, 176.51, 176.52, 176.53
#   absent entirely       : 176.16, 176.17, 176.18 (fixed-lens IPCs),
#                           176.64, 176.65, R17.17 (recorders)
#
# Unit proof (not an assumption): on all six dome devices the three
# temperature-bucket runtimes sum EXACTLY to domeRunTotalTime, e.g.
# 176.10: 0 + 248171 + 360134 = 608305. cameraRunTotalTime equals
# domeRunTotalTime on the same six, and both are the same order of
# magnitude as deviceUpTime (762399 s) — so these are seconds.


def _block(root: ET.Element | None, tag: str) -> ET.Element | None:
    """Return the first descendant element named ``tag``, or None."""
    if root is None:
        return None
    return root.find(f".//{tag}")


# DomeInfo XML tag → result key. Kept as a table so the mapping is
# reviewable in one place and so adding a field cannot silently drift.
_DOME_FIELDS: dict[str, str] = {
    "domeRunTotalTime": "dome_run_total_time",
    "panTotalRounds": "pan_total_rounds",
    "tiltTotalRounds": "tilt_total_rounds",
    "heatState": "heat_state",
    "fanState": "fan_state",
    "runTimeUnderNegativetwenty": "run_time_under_neg20",
    "runTimeBetweenNtwentyPforty": "run_time_between_neg20_pos40",
    "runtimeOverPositiveforty": "run_time_over_pos40",
    "panFrecRecord": "pan_freq_record",   # firmware typo "Frec" is real
    "tiltFrecRecord": "tilt_freq_record",
}

# CameraList XML tag → result key.
_CAMERA_FIELDS: dict[str, str] = {
    "cameraRunTotalTime": "camera_run_total_time",
    "zoomTotalSteps": "zoom_total_steps",
    "focusTotalSteps": "focus_total_steps",
    "irisTotalSteps": "iris_total_steps",
    "icrTotalSteps": "icr_total_steps",
    "zoomReverseTimes": "zoom_reverse_times",
    "focusReverseTimes": "focus_reverse_times",
    "irisShiftTimes": "iris_shift_times",
    "icrShiftTimes": "icr_shift_times",
    "lensIntirTimes": "lens_init_times",  # firmware typo "Intir" is real
}


def parse_dome_info(root: ET.Element | None) -> dict[str, int | None] | None:
    """Parse ``<DomeInfo>`` (PTZ/dome lifetime counters), or None if absent.

    Returns:
      * ``dict`` — when the device reports a ``<DomeInfo>`` block.
        **A value of ``0`` is real data, not absence**: 176.13/51/52/53
        report every counter as 0 because the dome has never moved.
        Conflating 0 with missing would render those four as "unknown" —
        exactly the symptom the user reported.
      * ``None`` — no ``<DomeInfo>`` block (fixed-lens IPCs, all recorders),
        or a failed endpoint. Callers skip entity creation entirely.
    """
    block = _block(root, "DomeInfo")
    if block is None:
        return None
    out: dict[str, int | None] = {}
    for tag, key in _DOME_FIELDS.items():
        out[key] = _as_int(_text(block, tag))
    return out


def parse_camera_usage(root: ET.Element | None) -> dict[str, int | None] | None:
    """Parse ``<Camera>`` (lens actuation counters), or None if absent.

    Same tri-state contract as :func:`parse_dome_info`: ``0`` is a real
    reading (a brand-new lens that has never zoomed), absence is ``None``.

    These counters are the closest thing Hikvision exposes to lens wear —
    zoom/focus/iris/ICR actuation totals. Useful for spotting a camera
    whose autofocus is hunting (high focus_reverse_times).
    """
    block = _block(root, "Camera")
    if block is None:
        return None
    out: dict[str, int | None] = {}
    for tag, key in _CAMERA_FIELDS.items():
        out[key] = _as_int(_text(block, tag))
    return out


def parse_status_extras(root: ET.Element | None) -> dict[str, Any]:
    """Parse the remaining ``/System/status`` fields worth exposing.

    Always returns a dict (never None) so callers can use ``.get()``
    unconditionally; individual keys are absent/None when the device
    doesn't report them.

    Fleet coverage (12 devices):
      ``memory_description``     12/12  "DDR Memory"
      ``cpu_description``        11/12  R17.17 has no ``<CPUList>``
      ``battery_allowance``       1/12  176.10 only — value 0 is real
      ``video_rewriting_times``   1/12  176.10 only (SD card rewrite count)

    Note ``batteryAllowance=0`` on 176.10 is a genuine reading (this model
    has no battery), distinct from the other 11 devices where the field is
    simply absent.
    """
    out: dict[str, Any] = {
        "memory_description": None,
        "cpu_description": None,
        "battery_allowance": None,
        "video_rewriting_times": None,
    }
    if root is None:
        return out

    mem = _text(root, ".//memoryDescription")
    if mem is not None:
        mem = mem.strip() or None
    cpu = _text(root, ".//cpuDescription")
    if cpu is not None:
        cpu = cpu.strip() or None

    out["memory_description"] = mem
    out["cpu_description"] = cpu
    out["battery_allowance"] = _as_int(_text(root, ".//batteryAllowance"))
    out["video_rewriting_times"] = _as_int(_text(root, ".//videoRewritingTimes"))
    return out


# ── v0.9 batch 2: image value domains (writable-control groundwork) ──
#
# Why this exists: the user asked for image parameters to be *writable*.
# A writable control needs a value domain — a select needs its option
# list, a number needs min/max. Probed against the fleet
# (fixtures_v09/*__I_imgcaps__*.xml):
#
#   1. The writable bulk endpoint ``/Image/channels/{id}`` carries only
#      CURRENT values, no domains.
#   2. Domains live ONLY in ``/Image/channels/{id}/capabilities``, as
#      ``opt=`` / ``min=`` / ``max=`` attributes.
#   3. Domains are DEVICE-SPECIFIC:
#        WhiteBalanceRed        IPC max=255   vs   NVR max=100
#        nightToDayFilterLevel  IPC 7 opts    vs   NVR 8 opts
#        WhiteBalanceStyle      IPC "auto"    vs   NVR "auto1"/"auto2"
#        ShutterLevel           IPC 21 stops  vs   NVR 22 stops
#      ⇒ domains must be read from each device at runtime, never
#        hard-coded. Hard-coding max=255 would offer NVR users values
#        their device rejects.
#
# Path-awareness is essential: ``<mode>`` appears under WDR,
# NoiseReduce and SupplementLight with DIFFERENT domains
#   WDR/mode            close,open,auto
#   NoiseReduce/mode    close,general,advanced
#   SupplementLight/mode auto
# A tag-name lookup (``.//mode``) would silently return whichever comes
# first — which is exactly why ``_block`` above must NOT be reused here.

# opt token sets that mean "this is a boolean", not an enumeration.
_BOOL_TOKENS = frozenset({"true", "false"})


def _domain_from_element(el: ET.Element) -> dict[str, Any] | None:
    """Derive a value domain from one capabilities element, or None.

    Returns None (meaning "not writable — do not build a control") when
    the element carries no domain attributes, or when the domain offers
    no real choice. Both cases were probed on the fleet:
      * ``<focusDistanceMode opt="compatible"/>`` — a single option.
        Building a select with one item is noise, not a control.
      * ``<PTZ><enabled>true</enabled></PTZ>`` — no attributes at all.
    """
    opt = el.get("opt")
    raw_min = el.get("min")
    raw_max = el.get("max")

    current_text = (el.text or "").strip()

    if opt:
        options = [o.strip() for o in opt.split(",") if o.strip()]
        # A one-option "enumeration" leaves the user nothing to choose.
        if len(options) < 2:
            return None
        lowered = {o.lower() for o in options}
        if lowered <= _BOOL_TOKENS and lowered == _BOOL_TOKENS:
            return {
                "kind": "bool",
                "current": _as_bool(current_text),
            }
        return {
            "kind": "enum",
            "options": options,
            # Empty current value is legitimate: probed on NVR R17.17,
            # ``<ImageFlipStyle opt="LEFTRIGHT,UPDOWN,CENTER"></ImageFlipStyle>``
            # has a domain but no current selection. That is still a
            # writable control (current=None), NOT an unwritable one.
            "current": current_text or None,
        }

    if raw_min is not None and raw_max is not None:
        lo = _as_int(raw_min)
        hi = _as_int(raw_max)
        if lo is None or hi is None or hi < lo:
            return None
        return {
            "kind": "range",
            "min": lo,
            "max": hi,
            "current": _as_int(current_text),
        }

    return None


def parse_image_field_domain(
    root: ET.Element | None, path: str
) -> dict[str, Any] | None:
    """Resolve ONE image field's domain by its exact path.

    ``path`` is relative to the ``<ImageChannel>`` root, e.g.
    ``"WDR/mode"``, ``"Sharpness/SharpnessLevel"``,
    ``"NoiseReduce/GeneralMode/generalLevel"``.

    Path-aware by construction: ``root.find("WDR/mode")`` cannot return
    NoiseReduce's ``<mode>``, so the two same-named tags never get
    confused (see the module-level note above).

    Returns None when root is None (endpoint 403/failed), when the path
    does not exist on this device (it simply lacks that feature), or when
    the element offers no usable domain. Callers skip entity creation in
    all three cases rather than building a control that cannot work.
    """
    if root is None or not path:
        return None
    el = root.find(path)
    if el is None:
        return None
    return _domain_from_element(el)


def parse_image_capabilities(
    root: ET.Element | None,
) -> dict[str, dict[str, Any]] | None:
    """Parse EVERY writable image field's domain in one pass.

    Keyed by the same paths :func:`parse_image_field_domain` accepts, so
    a caller can either ask for one field or take the whole map.

    Deliberately a *generic* walk rather than a hard-coded field list:
    the result contains exactly the fields THIS device advertises a
    domain for. Probed consequence — NVR R17.17 lacks the whole Shutter
    section that IPC 176.10 has, so it simply does not appear in the
    map. No per-model field table to maintain, and no risk of building a
    control for a field the device does not have.

    Returns None when root is None (endpoint unavailable). An empty dict
    is a legitimate result for a device whose capabilities expose no
    writable domains at all.
    """
    if root is None:
        return None

    out: dict[str, dict[str, Any]] = {}

    def walk(el: ET.Element, prefix: str) -> None:
        for child in el:
            tag = child.tag.split("}")[-1]  # strip namespace defensively
            path = f"{prefix}{tag}"
            domain = _domain_from_element(child)
            if domain is not None:
                out[path] = domain
            # Descend regardless: domains live at various depths
            # (NoiseReduce/GeneralMode/generalLevel is three levels down).
            walk(child, path + "/")

    walk(root, "")
    return out


# ── 8. v0.9 batch 3: network / security configuration ───────────────
#
# These endpoints describe configuration that changes rarely, so the
# coordinator probes them once in a background task (the motion-detection
# pattern) instead of adding six GETs to every 30 s refresh.
#
# Two rules apply to every parser below:
#
#   * Credentials are never returned. SNMP readCommunity/writeCommunity are
#     passwords, and DDNS deviceDomainName/userName plus httpHosts
#     ipAddress/userName identify the user's own network. Omitting them at
#     the parse layer means no entity can ever display them. The fleet makes
#     this concrete: 176.10 has writeCommunity='publie' (a real value on the
#     device, not a typo of 'public' — 176.12 has 'public').
#   * None means "the endpoint did not report this", which is distinct from
#     a reported 0/false. The tri-state discipline from v0.8 applies: a
#     missing field must render unknown, never a fabricated default.
#
# Write-back builders follow build_motion_detection_body: parse the captured
# document, mutate only the targeted node, serialize everything else back
# unchanged. A hand-built minimal document would reset every omitted field.


def _parsed_root(raw_xml: str) -> ET.Element | None:
    """Parse a captured document, stripping the default namespace.

    Mirrors isapi_client.get_xml(): production responses carry
    ``xmlns="http://www.hikvision.com/ver20/XMLSchema"`` and plain tag
    lookup only works after it is removed.
    """
    if not raw_xml or not raw_xml.strip():
        return None
    try:
        return ET.fromstring(_strip_xmlns(raw_xml).strip())
    except ET.ParseError:
        return None


def _local_tag(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1] if "}" in el.tag else el.tag


# ── 8a. QoS / DSCP ──────────────────────────────────────────────────

# DSCP is a 6-bit field by definition (RFC 2474). The fleet shows real
# values of 0 (176.10/13/18/51) and 48/34/46 (176.12/16/17), so the domain
# is not device-specific — but the *current* value is, hence parse-then-write.
QOS_DSCP_MIN = 0
QOS_DSCP_MAX = 63


def parse_qos_dscp(root: ET.Element | None) -> list[dict[str, Any]] | None:
    """Parse ``/System/network/QoS`` into one entry per traffic type.

    Real shape (9 of 12 devices answer; 176.16/17/64/65/R17.17 do not)::

        <DSCPList>
          <DSCP><id>1</id><enabled>TRUE</enabled>
                <priorityValue>0</priorityValue>
                <trafficType>devicemanagement</trafficType></DSCP>
          <DSCP>... commandcontrol ...</DSCP>
          <DSCP>... video ...</DSCP>
        </DSCPList>

    This is a *list*, not a single toggle — three independent traffic
    classes. ``enabled`` arrives as uppercase ``TRUE`` on every fleet
    device; _as_bool is case-insensitive so both spellings parse.

    Returns None when the endpoint failed, [] when it answered with
    something other than a DSCPList (firmware variance). Callers gate on
    None; an empty list legitimately yields no entities.
    """
    if root is None:
        return None
    out: list[dict[str, Any]] = []
    for block in root.findall("DSCP"):
        out.append({
            "id": _text(block, "id"),
            "traffic_type": _text(block, "trafficType"),
            "enabled": _as_bool(_text(block, "enabled")),
            "priority_value": _as_int(_text(block, "priorityValue")),
        })
    return out


def build_qos_body(
    raw_xml: str,
    *,
    traffic_type: str,
    priority_value: int | None = None,
    enabled: bool | None = None,
) -> str:
    """Change one DSCP block, leaving the other traffic classes untouched.

    Writes uppercase ``TRUE``/``FALSE`` because that is the spelling this
    endpoint itself emits (DDNS and SNMP use lowercase — each builder
    matches its own endpoint's convention rather than imposing one).

    A ``traffic_type`` the device does not report is a no-op: creating a
    block the firmware never advertised would invite a 400 on PUT.
    """
    if priority_value is None and enabled is None:
        raise ValueError(
            "build_qos_body needs priority_value and/or enabled"
        )
    if priority_value is not None and not (
        QOS_DSCP_MIN <= priority_value <= QOS_DSCP_MAX
    ):
        raise ValueError(
            f"priority_value {priority_value} outside "
            f"{QOS_DSCP_MIN}..{QOS_DSCP_MAX}"
        )
    root = _parsed_root(raw_xml)
    if root is None:
        raise ValueError("build_qos_body needs the captured QoS document")

    for block in root.findall("DSCP"):
        if _text(block, "trafficType") != traffic_type:
            continue
        if priority_value is not None:
            node = block.find("priorityValue")
            if node is None:
                node = ET.SubElement(block, "priorityValue")
            node.text = str(priority_value)
        if enabled is not None:
            node = block.find("enabled")
            if node is None:
                node = ET.Element("enabled")
                block.insert(0, node)
            node.text = "TRUE" if enabled else "FALSE"

    return ET.tostring(root, encoding="unicode")


# ── 8b. DDNS ────────────────────────────────────────────────────────


def parse_ddns(root: ET.Element | None) -> list[dict[str, Any]] | None:
    """Parse ``/System/network/ddns`` into one entry per DDNS block.

    Block count is device-specific: 176.13 reports two (id=1,2), the other
    six report one. ``provider`` is DynDNS on six devices and HiDDNS on
    176.18. 176.18's block has **no** ``countryID`` child at all, so that
    field must stay optional.

    ``portNo`` is 0 on every fleet device — a real reported value, and
    _as_int keeps it distinct from a missing field (None).

    ``deviceDomainName`` and ``userName`` are deliberately absent from the
    result: they are the user's DDNS account identity.
    """
    if root is None:
        return None
    out: list[dict[str, Any]] = []
    for block in root.findall("DDNS"):
        out.append({
            "id": _text(block, "id"),
            "enabled": _as_bool(_text(block, "enabled")),
            "provider": _text(block, "provider"),
            "port_no": _as_int(_text(block, "portNo")),
            "country_id": _as_int(_text(block, "countryID")),
        })
    return out


def build_ddns_body(raw_xml: str, *, entry_id: str, enabled: bool) -> str:
    """Toggle one DDNS entry, preserving provider/address/credentials.

    176.13 has two entries, so targeting by ``entry_id`` matters: flipping
    entry 2 must not touch entry 1.
    """
    root = _parsed_root(raw_xml)
    if root is None:
        raise ValueError("build_ddns_body needs the captured DDNS document")
    for block in root.findall("DDNS"):
        if _text(block, "id") != entry_id:
            continue
        node = block.find("enabled")
        if node is None:
            node = ET.Element("enabled")
            block.insert(0, node)
        node.text = "true" if enabled else "false"
    return ET.tostring(root, encoding="unicode")


# ── 8c. SNMP ────────────────────────────────────────────────────────

# section key -> element tag, in document order
_SNMP_SECTIONS = (
    ("v1c", "SNMPv1c"),
    ("v2c", "SNMPv2c"),
    ("advanced", "SNMPAdvanced"),
)


def parse_snmp(root: ET.Element | None) -> dict[str, Any] | None:
    """Parse ``/System/network/SNMP`` into per-version sections.

    Real shape (6 of 12 devices)::

        <SNMP>
          <SNMPv1c><notificationEnabled>true</notificationEnabled>
            <SNMPTrapReceiverList><SNMPTrapReceiver>...
            <enabled>false</enabled>
            <writeCommunity>publie</writeCommunity>
            <readCommunity>public</readCommunity></SNMPv1c>
          <SNMPv2c>...<enabled>true</enabled>...</SNMPv2c>
          <SNMPAdvanced><localEngineID>...</localEngineID>
            <SNMPUserList><SNMPUser/>...</SNMPUserList>
            <enabled>false</enabled></SNMPAdvanced>
          <listenPort>161</listenPort>
        </SNMP>

    ``readCommunity``/``writeCommunity`` are **access credentials** and are
    never returned — see the module-level rule. Only their existence is
    implied, through counts. On 176.10 the write community is literally
    ``publie``, which is why nothing here may assume a default value.

    Sections absent from a firmware are omitted from the result, so entity
    creation is gated per device rather than producing permanent unknowns.
    """
    if root is None:
        return None
    sections: dict[str, dict[str, Any]] = {}
    for key, tag in _SNMP_SECTIONS:
        block = root.find(tag)
        if block is None:
            continue
        entry: dict[str, Any] = {"enabled": _as_bool(_text(block, "enabled"))}
        if key == "advanced":
            entry["user_count"] = len(block.findall(".//SNMPUser"))
        else:
            entry["notification_enabled"] = _as_bool(
                _text(block, "notificationEnabled")
            )
            entry["trap_receiver_count"] = len(
                block.findall(".//SNMPTrapReceiver")
            )
        sections[key] = entry
    return {
        "sections": sections,
        "listen_port": _as_int(_text(root, "listenPort")),
    }


def build_snmp_body(raw_xml: str, *, section: str, enabled: bool) -> str:
    """Toggle one SNMP version, preserving communities and trap receivers.

    Rebuilding this document by hand would wipe the user's trap receiver
    list and community strings, so only the targeted ``enabled`` node is
    touched.
    """
    tag = dict(_SNMP_SECTIONS).get(section)
    if tag is None:
        raise ValueError(f"unknown SNMP section {section!r}")
    root = _parsed_root(raw_xml)
    if root is None:
        raise ValueError("build_snmp_body needs the captured SNMP document")
    block = root.find(tag)
    if block is None:
        raise ValueError(f"device does not report SNMP section {section!r}")
    node = block.find("enabled")
    if node is None:
        node = ET.Element("enabled")
        block.insert(0, node)
    node.text = "true" if enabled else "false"
    return ET.tostring(root, encoding="unicode")


# ── 8d. RTSP certificate ────────────────────────────────────────────


def parse_rtsp_certificate(root: ET.Element | None) -> dict[str, Any] | None:
    """Parse ``/Security/RTSP``, which returns **RTSPCertificate**.

    Corrects an earlier assumption that this endpoint exposes an RTSP port.
    The real payload is the streaming authentication mode (3 of 12 devices)::

        <RTSPCertificate>
          <certificateType>digest</certificateType>
          <SecurityAlgorithm><algorithmType>MD5</algorithmType></SecurityAlgorithm>
        </RTSPCertificate>

    176.65 reports ``certificateType=digest/basic`` and has **no**
    SecurityAlgorithm child, so algorithm_type must stay optional.

    Returns None both when the endpoint failed and when it answered with an
    unrelated document — a caller must not build a certificate sensor from
    something that is not a certificate.
    """
    if root is None:
        return None
    if _local_tag(root) != "RTSPCertificate":
        return None
    return {
        "certificate_type": _text(root, "certificateType"),
        "algorithm_type": _text(root, ".//algorithmType"),
    }


# ── 8e. event push hosts ────────────────────────────────────────────


def parse_http_hosts(root: ET.Element | None) -> list[dict[str, Any]] | None:
    """Parse ``/Event/notification/httpHosts`` (all 12 devices answer).

    Entry count varies: 176.10 and 176.12 report three hosts, 176.16/17 one.
    On 176.10 the first entry points at ``:8123`` — the user's own Home
    Assistant instance — so ``ipAddress``/``userName`` are never returned.

    ``httpBroken`` is the valuable field here: it reports whether the device
    considers this push destination unreachable. It is **inconsistently
    present** — 176.10/12/16/17 have it, 176.13 has an ``ANPR`` child
    instead — hence the tri-state: True/False when reported, None when the
    firmware does not expose it at all. Conflating None with False would
    claim "push healthy" on a device that never said so.
    """
    if root is None:
        return None
    out: list[dict[str, Any]] = []
    for block in root.findall("HttpHostNotification"):
        broken_node = block.find("httpBroken")
        out.append({
            "id": _text(block, "id"),
            "protocol_type": _text(block, "protocolType"),
            "port_no": _as_int(_text(block, "portNo")),
            "auth_method": _text(block, "httpAuthenticationMethod"),
            "parameter_format": _text(block, "parameterFormatType"),
            "broken": (
                _as_bool(broken_node.text)
                if broken_node is not None else None
            ),
        })
    return out


# ── 8f. /System/time extras ─────────────────────────────────────────


def parse_time_extras(root: ET.Element | None) -> dict[str, Any] | None:
    """Parse the ``/System/time`` fields v0.6.19 read but never exposed.

    ``_parse_time`` in the coordinator already handles timeMode/localTime/
    timeZone; these three are additional and inconsistently present:
    176.13 alone reports satelliteInterval/carrierInterval (both 1440),
    R17.17 alone reports windowsZone ("China Standard Time").

    All three stay None on the other devices — an empty result is normal,
    not an error, and each entity is gated on the field being present.
    """
    if root is None:
        return None
    return {
        "satellite_interval": _as_int(_text(root, "satelliteInterval")),
        "carrier_interval": _as_int(_text(root, "carrierInterval")),
        "windows_zone": _text(root, "windowsZone"),
    }


# ── 9. v0.9 batch 4: whole-document image config ──────────────────────
#
# Writable image controls go through the WHOLE ``/Image/channels/{id}``
# document rather than the per-field sub-endpoints. Probed reason: the
# sub-endpoints are widely refused — /Brightness, /Contrast, /Saturation,
# /Hue, /exposureParam, /BacklightCompensation, /NoiseRemoval, /defog,
# /osd, /PrivacyMask and /DayNight all returned 403 on 8 of the fleet's
# IPCs, while only /Sharpness, /WhiteBalance and /IrCutFilter were broadly
# writable. The whole-document endpoint accepted PUT on 9 of 11 devices.
#
# The document carries 30+ fields on an IPC (176.10 is 4405 bytes:
# ImageFlip, IrcutFilter, Exposure, powerLineFrequency, PTZ,
# FocusConfiguration, LensInitialization, DSS, ZoomLimit, Iris, CaptureMode,
# ImageFreeze, proportionalpan, LaserLight, WDR, BLC, NoiseReduce,
# WhiteBalance, Sharpness, Gain, Shutter, Color, Dehaze, HLC, EIS,
# SupplementLight) but only 4 on NVR 176.64 (363 bytes: id, inputPort,
# Color's three levels, enableImageLossDetection). So both parsing and
# entity creation are gated per field — building all 30 controls for the
# NVR would produce controls that can never read a value.
#
# Same-named tags are the hazard here: <mode> appears under WDR,
# NoiseReduce, CaptureMode, LaserLight and SupplementLight; <enabled> under
# a dozen blocks; <brightnessLevel> under both Color and LaserLight. Every
# lookup is therefore by exact path, never by tag name.


def _typed_value(raw: str | None) -> Any:
    """Coerce a leaf's text to bool / int / str / None.

    Order matters: bool before int (``True`` is an ``int`` subclass), and
    int before str so ``50`` stays numeric for slider entities. Anything
    non-numeric stays a string — ``Shutter/ShutterLevel`` is ``"1/25"``, a
    legitimate enum-like value that must not be mangled into a number.

    An empty tag yields None (field present, value unreported), which is
    distinct from the key being absent.
    """
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    flag = _as_bool(s)
    if flag is not None:
        return flag
    num = _as_int(s)
    if num is not None:
        return num
    return s


def parse_image_channel(root: ET.Element | None) -> dict[str, Any] | None:
    """Flatten ``<ImageChannel>`` into ``{"Block/Field": value}``.

    Keys use the same slash paths as :func:`parse_image_field_domain` and
    :func:`parse_image_capabilities`, so a caller can read one field's
    domain (what the device allows) and its current value (what it is set
    to) with the same key. That alignment is what makes batch 2's runtime
    value domains usable by batch 4's writable controls.

    Returns None when root is None or when the document is not an
    ImageChannel (an error status body must not be mistaken for config).
    An empty dict would mean a real ImageChannel with no leaves, which does
    not occur on the fleet but is handled without special-casing.
    """
    if root is None:
        return None
    if _local_tag(root) != "ImageChannel":
        return None

    out: dict[str, Any] = {}

    def walk(el: ET.Element, prefix: str) -> None:
        for child in el:
            path = f"{prefix}{_local_tag(child)}"
            if len(child):
                walk(child, path + "/")
            else:
                out[path] = _typed_value(child.text)

    walk(root, "")
    return out


def _format_leaf(value: Any) -> str:
    """Serialize a Python value back to ISAPI leaf text.

    bool is checked before int because ``isinstance(True, int)`` is True —
    the wrong order would write ``1``/``0`` where the device expects
    ``true``/``false`` and the PUT would be rejected or misread.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def build_image_channel_body(
    raw_xml: str, path: str, value: Any
) -> str:
    """Change ONE image field, leaving the other 30+ fields untouched.

    This is the batch-4 write path, and the reason it mutates the captured
    document instead of emitting a minimal one: a hand-built
    ``<ImageChannel><Sharpness><SharpnessLevel>88</SharpnessLevel></Sharpness>
    </ImageChannel>`` would reset the user's white balance, exposure, noise
    reduction, supplemental light and every other setting to device
    defaults. That damage is invisible in HA and effectively irreversible.

    ``path`` is relative to ``<ImageChannel>``, e.g. ``"WDR/mode"``. It is
    resolved one segment at a time with ``find``, so it can never land on a
    same-named tag in a different block.

    Raises ValueError when the document is unusable or when the device does
    not report that path — creating a block the firmware never advertised
    would invite a 400 and would silently add configuration the user did not
    ask for.
    """
    root = _parsed_root(raw_xml)
    if root is None:
        raise ValueError("build_image_channel_body needs the captured image document")
    if not path:
        raise ValueError("build_image_channel_body needs a non-empty path")

    node = root
    for segment in path.split("/"):
        node = node.find(segment)
        if node is None:
            raise ValueError(
                f"device does not report image field {path!r}"
            )
    node.text = _format_leaf(value)
    return ET.tostring(root, encoding="unicode")


# ── 10. v0.9 batch 4: two-way audio ──────────────────────────────────

# Volume is 0..100 on every fleet device — unlike DSCP (0..63) and unlike
# the image value domains, which are device-specific and must be read at
# runtime (batch 2). Probed: 176.10 has speakerVolume=50 and
# microphoneVolume=100, so the two are independent and both need a control.
TWO_WAY_AUDIO_VOLUME_MIN = 0
TWO_WAY_AUDIO_VOLUME_MAX = 100


def parse_two_way_audio(root: ET.Element | None) -> list[dict[str, Any]] | None:
    """Parse ``/System/TwoWayAudio/channels`` (all 12 fleet devices answer).

    Real shape::

        <TwoWayAudioChannelList>
          <TwoWayAudioChannel>
            <id>1</id><enabled>false</enabled>
            <audioCompressionType>G.711alaw</audioCompressionType>
            <speakerVolume>50</speakerVolume>
            <microphoneVolume>100</microphoneVolume>
            <noisereduce>false</noisereduce>
            <audioInputType>LineIn</audioInputType>
          </TwoWayAudioChannel>
        </TwoWayAudioChannelList>

    Returns a list because the channel count is device-specific. Tri-state
    throughout: an absent ``noisereduce`` yields None rather than False, so
    a firmware that does not report it is not claimed to have noise
    reduction off.
    """
    if root is None:
        return None
    if _local_tag(root) != "TwoWayAudioChannelList":
        return None
    out: list[dict[str, Any]] = []
    for block in root.findall("TwoWayAudioChannel"):
        out.append({
            "id": _text(block, "id"),
            "enabled": _as_bool(_text(block, "enabled")),
            "speaker_volume": _as_int(_text(block, "speakerVolume")),
            "microphone_volume": _as_int(_text(block, "microphoneVolume")),
            "noise_reduce": _as_bool(_text(block, "noisereduce")),
            "compression_type": _text(block, "audioCompressionType"),
            "input_type": _text(block, "audioInputType"),
        })
    return out


def build_two_way_audio_body(
    raw_xml: str,
    *,
    channel_id: str,
    enabled: bool | None = None,
    speaker_volume: int | None = None,
    microphone_volume: int | None = None,
    noise_reduce: bool | None = None,
) -> str:
    """Change one channel's audio settings, preserving everything else.

    Targets by ``channel_id`` so a multi-channel device is not disturbed
    elsewhere, and mutates only the fields actually passed — writing the
    speaker volume must not reset the microphone volume or the compression
    type.

    At least one field is required; passing none is a caller bug and
    silently PUTting an unchanged document would hide it (same contract as
    ``build_motion_detection_body``).
    """
    changes = {
        "enabled": enabled,
        "speakerVolume": speaker_volume,
        "microphoneVolume": microphone_volume,
        "noisereduce": noise_reduce,
    }
    if all(v is None for v in changes.values()):
        raise ValueError(
            "build_two_way_audio_body needs at least one field to change"
        )
    for name in ("speakerVolume", "microphoneVolume"):
        vol = changes[name]
        if vol is not None and not (
            TWO_WAY_AUDIO_VOLUME_MIN <= vol <= TWO_WAY_AUDIO_VOLUME_MAX
        ):
            raise ValueError(
                f"{name} {vol} outside "
                f"{TWO_WAY_AUDIO_VOLUME_MIN}..{TWO_WAY_AUDIO_VOLUME_MAX}"
            )

    root = _parsed_root(raw_xml)
    if root is None:
        raise ValueError(
            "build_two_way_audio_body needs the captured two-way-audio document"
        )

    for block in root.findall("TwoWayAudioChannel"):
        if _text(block, "id") != channel_id:
            continue
        for tag, value in changes.items():
            if value is None:
                continue
            node = block.find(tag)
            if node is None:
                # Flat document, so appending the field is safe here —
                # unlike the nested image document, where inventing a block
                # the firmware never advertised would be rejected.
                node = ET.SubElement(block, tag)
            node.text = _format_leaf(value)

    return ET.tostring(root, encoding="unicode")


# ── 11. v0.9 batch 4: enum token matching + range reconciliation ──────
#
# A select entity must report a ``current_option`` that is one of its
# ``options``, or HA renders it empty. Two measured facts make the naive
# comparison fail on this fleet:
#
#   1. Type mismatch. ``parse_image_channel`` coerces leaves via
#      ``_typed_value`` (50 becomes int 50), while the capabilities document
#      lists options as strings (["1","2",...,"6"]). Across the 11 devices
#      that produces 18 fields whose current value "is not in its domain" —
#      every one of them purely an int-vs-str artifact. Normalising both sides
#      resolves all 18 with zero residue.
#
#   2. A genuine spelling conflict. 176.18 declares ``BLC/enabled`` as an
#      ENUM with options ["ture","false"] (its firmware misspells "true"),
#      while the config document's ``<enabled>false</enabled>`` is coerced to
#      the boolean False. ``False in ["ture","false"]`` is always False, so
#      without normalisation that select could never show a current value.


def normalize_token(value: Any) -> str:
    """Normalise one value to the string form the device uses on the wire.

    Bool must be tested before int — ``isinstance(True, int)`` is True, and
    the wrong order yields "1"/"0" where the device expects "true"/"false".
    The same ordering hazard ``_format_leaf`` documents.

    Case is deliberately NOT folded: the fleet really does contain both
    ``close`` (WDR/mode) and ``CLOSE`` (BLC/BLCMode) as distinct tokens.
    Lowercasing would make a write-back send a value the device does not
    accept.

    Numbers drop trailing zeros so 160, "160" and 160.0 all compare equal.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        # 160.0 -> "160"; keep real decimals intact
        if value.is_integer():
            return str(int(value))
        return str(value)
    return str(value).strip()


def match_option_token(
    current: Any, options: list[str]
) -> str | None:
    """Return the option token that matches ``current``, or None.

    Returns the ORIGINAL token from ``options`` rather than the normalised
    form, because that original is what must be written back — on 176.18 it
    is "ture", and sending "true" would be rejected.

    None means "no option matches", which a caller must treat as
    ``current_option=None`` (HA renders it empty) rather than picking a
    default. Silently defaulting to the first option would display a setting
    the device does not have.
    """
    target = normalize_token(current)
    if not target or not options:
        return None
    for option in options:
        if normalize_token(option) == target:
            return option
    return None


def effective_range(
    domain: dict[str, Any], current: Any = None
) -> tuple[int, int] | None:
    """Reconcile a range domain's declared bounds with its actual value.

    Returns ``(min, max)`` widened to include ``current``, or None when the
    domain is not a range (bool / enum have no numeric bounds, so the caller
    must not build a number entity).

    Why widen instead of clamp: 176.18's capabilities declare
    ``<GainLevel min="0" max="15">60</GainLevel>`` — the device contradicts
    itself in one response, current 60 against a declared ceiling of 15
    (``GainLimit`` does the same with 100). Building a 0..15 slider would
    hand HA a ``native_value`` of 60 that lies outside ``native_min_value``/
    ``native_max_value``, which HA treats as invalid: the control renders
    oddly and a write may be rejected before it ever reaches the device.
    Widening keeps the state truthful and still lets the user move the value.

    ``current=None`` falls back to the domain's own ``current`` field, and a
    value already inside the bounds leaves the range untouched — widening must
    not silently enlarge every slider on the fleet.
    """
    if not isinstance(domain, dict) or domain.get("kind") != "range":
        return None
    lo = domain.get("min")
    hi = domain.get("max")
    if lo is None or hi is None:
        return None
    value = domain.get("current") if current is None else current
    if value is None:
        return (lo, hi)
    return (min(lo, value), max(hi, value))


# ── 12. v0.9 batch 5: record-track stream parameters ──────────────────
#
# ``/ContentMgmt/record/tracks/{trackId}`` is available on all 12 fleet
# devices and embeds stream parameters in its ``<Description>``:
#
#   trackType=standard,trackType=video,codecType=H.264-BP,
#   resolution=3840x2160,framerate=1.960000 fps,bitrate=16384 kbps
#
# This matters because it fills the gap the user reported at the start of
# this work: NVR channels showing no codec / resolution / bitrate. v0.8
# concluded there was no data source, since the local NVR (DS-7708N-I4
# V4.1.18) returns 403 on /Streaming/channels. The three recorders
# (176.64, 176.65, 192.168.10.17) all answer this endpoint.
#
# BUT only two of the four fields may be used to fill that gap. A
# cross-comparison of both sources on the 10 devices that answer each
# (verify_v09_tracks_vs_streaming.py) measured:
#
#   resolution  10/10 agree  -> safe
#   bitrate     10/10 agree  -> safe
#   codec        9/10 agree  -> usable, but kept verbatim: 192.168.10.17
#                               reports H.264-BP here and H.265 from
#                               /Streaming/channels, and that same device
#                               reports fps=0.00 there, so neither source is
#                               clearly authoritative. Normalising or
#                               preferring one would hide the disagreement.
#   framerate     1/10 agree -> DIFFERENT MEANING, must never be mixed
#
# The frame-rate divergence is the trap. On the recorders both sources say
# 25.00, but on all 9 IPCs this endpoint says 0.64–2.08 while
# /Streaming/channels says 20–25. A 4K stream at 16384 kbps is not encoded at
# 1.96 fps — this field is the rate frames were actually written to the
# recording track, and the IPCs record on events. Exposing it as "frame rate"
# would put 1.96 next to the existing 25 fps entity: two values under one
# name, which is worse than the gap it was meant to close.
#
# So the parse keeps the value (it is real data about recording) but labels
# its semantics, and the gap-filler refuses to use it.

_TRACK_CODEC_RE = re.compile(r"codecType=([^,]+)")
_TRACK_RES_RE = re.compile(r"resolution=([^,]+)")
_TRACK_FPS_RE = re.compile(r"framerate=([\d.]+)\s*fps")
_TRACK_BITRATE_RE = re.compile(r"bitrate=(\d+)\s*kbps")

_RESOLUTION_RE = re.compile(r"^(\d+)x(\d+)$")

# trackId suffix per stream tier. Only the two tiers the user selected
# (sensor.ACTIVE_TIERS = main + sub) are mapped. Third/fourth stream are
# deliberately absent: /Streaming/channels uses suffix "04" for the third
# stream (see _streaming_id_candidates), and there is no fleet capture
# proving record/tracks uses the same suffix. Guessing "103" could silently
# return another channel's parameters, which is worse than no entity.
_TRACK_TIER_SUFFIX = {1: "01", 2: "02"}


def parse_track_description(root: ET.Element | None) -> dict[str, Any] | None:
    """Extract stream parameters from a record-track ``<Description>``.

    Tolerates the real firmware variance found in the captures: the root
    element is ``<Track version="2.0">`` on 18 of 22 files and
    ``version="1.0"`` on 4, and the second Description field is
    ``contentType=video`` on the recorders but ``trackType=video`` on the
    IPCs. Neither affects the four fields wanted here, so the description is
    located by tag name and the fields are matched independently rather than
    by one positional pattern.

    Independent matching also means a partial description still yields what it
    has: a firmware that dropped ``bitrate`` would give codec/resolution with
    ``bitrate_kbps=None`` instead of losing everything and falling back to
    unknown.

    Returns None when there is no Description at all (an error-status body
    must not be mistaken for track data) or when none of the four fields can
    be recognised.

    ``frame_rate_semantics`` is always ``"record_track"`` — see the
    module-level note. Callers must not treat that number as an encoding rate.
    """
    if root is None:
        return None

    desc: str | None = None
    for el in root.iter():
        if _local_tag(el) == "Description":
            desc = el.text or ""
            break
    if not desc or not desc.strip():
        return None

    codec_m = _TRACK_CODEC_RE.search(desc)
    res_m = _TRACK_RES_RE.search(desc)
    fps_m = _TRACK_FPS_RE.search(desc)
    bitrate_m = _TRACK_BITRATE_RE.search(desc)
    if not (codec_m or res_m or fps_m or bitrate_m):
        return None

    fps: float | None = None
    if fps_m is not None:
        try:
            fps = float(fps_m.group(1))
        except ValueError:
            fps = None

    return {
        "codec": codec_m.group(1).strip() if codec_m else None,
        "resolution": res_m.group(1).strip() if res_m else None,
        "frame_rate": fps,
        "bitrate_kbps": _as_int(bitrate_m.group(1)) if bitrate_m else None,
        "frame_rate_semantics": "record_track",
    }


# (track key, streaming-detail key) for the fields this may fill.
# ``frame_rate`` is intentionally absent — see parse_track_description.
_STREAM_GAP_FIELDS = (
    ("codec", "video_codec"),
    ("resolution", "video_resolution"),
    ("bitrate_kbps", "video_bitrate_kbps"),
)


def _is_missing(value: Any) -> bool:
    """True for None, blank string, or zero — all "no usable reading".

    Zero counts as missing because a stream at 0 fps / 0 kbps does not exist.
    Measured: 192.168.10.17 reports ``video_frame_rate=0.00`` from
    /Streaming/channels. Treating that as a real value would both block the
    fill and leave the entity displaying 0.00.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (int, float)):
        return value == 0
    return False


def fill_stream_gaps(
    existing: dict[str, Any] | None, track: dict[str, Any] | None
) -> dict[str, Any]:
    """Return ``existing`` with codec/resolution/bitrate filled from ``track``.

    Fills only gaps — a value already present is never overwritten. That is
    what keeps 192.168.10.17's contradictory codec honest: its
    /Streaming/channels says H.265 and this endpoint says H.264-BP, and
    replacing one with the other would silently pick a side.

    Frame rate is never filled from a track, for the reason documented above.
    An existing invalid frame rate (0.0) is normalised to None so the entity
    renders unknown rather than a wrong 0.00 — the tri-state discipline from
    v0.8: "device never reported this" is not the same as a value.

    When ``video_resolution`` is filled, width/height are derived too, because
    the per-channel sensors read those keys separately. Derivation happens only
    on a well-formed ``WxH`` string, so an unexpected value fills the string
    and leaves the numbers alone.

    Returns a new dict; the input is not mutated (the coordinator caches it).
    """
    out = dict(existing or {})
    if not track:
        return out

    for src, dst in _STREAM_GAP_FIELDS:
        if src not in track:
            continue
        new_value = track[src]
        if _is_missing(new_value) or not _is_missing(out.get(dst)):
            continue
        out[dst] = new_value
        if dst == "video_resolution":
            m = _RESOLUTION_RE.match(str(new_value).strip())
            if m:
                out["video_resolution_width"] = int(m.group(1))
                out["video_resolution_height"] = int(m.group(2))

    if "video_frame_rate" in out and _is_missing(out["video_frame_rate"]):
        out["video_frame_rate"] = None

    return out


def track_id_for_channel(channel_id: Any, tier: Any) -> str | None:
    """Build the record-track id for one channel and stream tier.

    Uses the same ``{channel}{tier:02d}`` convention as
    ``_streaming_id_candidates`` in sensor.py and ``track_ids`` above (v0.8's
    recording search), so NVR channel 1's main stream is ``"101"`` and channel
    13's is ``"1301"``. No separate mapping table is needed.

    Returns None for a non-numeric channel id and for any tier outside
    ``_TRACK_TIER_SUFFIX`` — guessing a suffix would read another channel's
    parameters, which is worse than leaving the entity unknown.
    """
    text = "" if channel_id is None else str(channel_id).strip()
    if not text.isdigit():
        return None
    try:
        tier_num = int(tier)
    except (TypeError, ValueError):
        return None
    suffix = _TRACK_TIER_SUFFIX.get(tier_num)
    if suffix is None:
        return None
    return f"{int(text)}{suffix}"


def track_ids_for_channels(
    channel_ids: Any, tier: Any = 1
) -> list[str]:
    """Track ids for a list of channels, skipping unusable ones."""
    out: list[str] = []
    for cid in channel_ids or []:
        tid = track_id_for_channel(cid, tier)
        if tid is not None:
            out.append(tid)
    return out


# Reverse of _TRACK_TIER_SUFFIX. Built from it rather than written out again so
# the two cannot drift (a test also pins the round-trip).
_TRACK_SUFFIX_TO_TIER: dict[str, int] = {
    suffix: tier for tier, suffix in _TRACK_TIER_SUFFIX.items()
}


def channel_tier_from_track_id(track_id: Any) -> tuple[str, int] | None:
    """Split a record-track id back into ``(channel_id, tier)``.

    Exact inverse of :func:`track_id_for_channel`: ``"101" → ("1", 1)``,
    ``"1302" → ("13", 2)``. Needed when the streaming endpoint is unavailable
    and channel entries must be synthesized from track data — sensor.py matches
    a stream to its channel by the same ``{channel}{tier:02d}`` convention
    (see ``_tier_id_candidates``), so a synthesized entry has to carry an id
    that lookup can resolve.

    Returns None rather than guessing when the id cannot be a track id this
    integration would have generated:
      * not all digits, or shorter than channel + 2-digit suffix
      * the last two digits are not a mapped tier suffix ("03"/"04" are
        unmapped for the same reason ``track_id_for_channel`` refuses tier 3/4:
        no fleet capture proves record/tracks uses streaming's "04" spelling,
        and guessing could attribute another channel's parameters)
      * the channel part has a leading zero, so it is not what the forward
        function would have produced

    The last case is enforced by round-tripping through
    ``track_id_for_channel`` instead of hand-checking, which keeps this the
    *strict* inverse: anything the forward function would not emit is rejected
    here, so a synthesized entry can never disagree with a real one.
    """
    text = "" if track_id is None else str(track_id).strip()
    if not text.isdigit() or len(text) < 3:
        return None
    suffix = text[-2:]
    tier = _TRACK_SUFFIX_TO_TIER.get(suffix)
    if tier is None:
        return None
    channel_part = text[:-2]
    if not channel_part or int(channel_part) < 1:
        return None
    if track_id_for_channel(channel_part, tier) != text:
        # e.g. "0101": parses as channel 1 + suffix "01", but the forward
        # function would have produced "101". Not ours to interpret.
        return None
    return channel_part, tier
