"""Constants for the Hikvision ISAPI integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "hikvision_isapi_performance"
MANUFACTURER: Final = "Hikvision"

# ---- Polling defaults ----

# v0.6.11: changed default port 443 → 80. Most V5.x firmware serves
# ISAPI on plain HTTP at 80 by default; 443 + HTTPS is opt-in via the
# device's web-server settings. Users who already have it working on
# 443 + HTTPS can re-configure (the value is persisted per-entry).
DEFAULT_PORT: Final = 80
DEFAULT_SCAN_INTERVAL: Final = 30  # seconds
MIN_SCAN_INTERVAL: Final = 5
MAX_SCAN_INTERVAL: Final = 300

# ---- Network ----

# Connection timeout for a single HTTP request (seconds)
DEFAULT_REQUEST_TIMEOUT: Final = 10

# ---- Config flow fields ----

CONF_HOST: Final = "host"
CONF_PORT: Final = "port"
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"
CONF_VERIFY_SSL: Final = "verify_ssl"
# v0.6.10: explicit HTTP/HTTPS selector. Pre-v0.6.10 we guessed based
# on port (443 → https, anything else → http), but some Hikvision
# firmware serves ISAPI over HTTP on port 443 and others serve over
# HTTPS on a non-standard port. Let the user pick explicitly.
CONF_USE_HTTPS: Final = "use_https"
CONF_SCAN_INTERVAL: Final = "scan_interval"

# ---- ISAPI paths ----

ISAPI_SYSTEM_DEVICE_INFO: Final = "/ISAPI/System/deviceInfo"
ISAPI_SYSTEM_STATUS: Final = "/ISAPI/System/status"
ISAPI_SYSTEM_TIME: Final = "/ISAPI/System/time"
ISAPI_SYSTEM_NETWORK_INTERFACES: Final = (
    "/ISAPI/System/Network/interfaces"
)
ISAPI_SYSTEM_REBOOT: Final = "/ISAPI/System/reboot"
# v0.6.28: capability probe endpoint. Returns the device's
# supported ISAPI features and its canonical ``SupportDeviceType``
# list. Cross-checks the ``deviceType`` string returned by
# ``deviceInfo`` so we can detect new / unrecognised device types
# (helpful for IPC/NVR/DVR edge cases on obscure firmware).
ISAPI_SYSTEM_CAPABILITIES: Final = "/ISAPI/System/capabilities"

# Channel / camera streams
ISAPI_INPUT_PROXY_CHANNELS: Final = (
    "/ISAPI/ContentMgmt/InputProxy/channels"
)
ISAPI_INPUT_PROXY_CHANNELS_STATUS: Final = (
    "/ISAPI/ContentMgmt/InputProxy/channels/{id}/status"
)
ISAPI_STREAMING_CHANNELS: Final = "/ISAPI/Streaming/channels"
# Per-channel status for IPCs (streaming-side). NVRs use the
# ContentMgmt/InputProxy variant instead.
ISAPI_STREAMING_CHANNELS_STATUS: Final = (
    "/ISAPI/Streaming/channels/{id}/status"
)
# NVR-side: proxy endpoint to grab a snapshot of a mounted IPC
# channel. IPC's own /Streaming/channels/{id}/picture returns
# HTTP 400 on NVRs (verified against DS-7708-I4 / DS-8632-I8 in
# the user fleet). Use this proxy endpoint on NVRs.
ISAPI_CONTENT_MGMT_STREAMING_PROXY_CHANNELS: Final = (
    "/ISAPI/ContentMgmt/StreamingProxy/channels"
)
ISAPI_CONTENT_MGMT_STREAMING_PROXY_CHANNELS_PICTURE: Final = (
    "/ISAPI/ContentMgmt/StreamingProxy/channels/{id}/picture"
)

# Storage (NVR / DVR) — Hikvision has TWO storage endpoints
ISAPI_CONTENT_MGMT_STORAGE: Final = "/ISAPI/ContentMgmt/storage"
# Old V4 NVRs (DS-7708-I4 / DS-8632-I8) don't implement
# /ContentMgmt/storage; they only expose the legacy
# /System/Storage/hardDisks. We try ContentMgmt first, fall
# back to System on 404.
ISAPI_SYSTEM_STORAGE_HARDDISKS: Final = (
    "/ISAPI/System/Storage/hardDisks"
)

# Event streaming
ISAPI_EVENT_ALERT_STREAM: Final = (
    "/ISAPI/Event/notification/alertStream"
)

# v0.8: recording-segment search. POST a CMSearchDescription, get back
# CMSearchResult with <searchMatchItem> per recording segment. This is
# the ONLY endpoint on the fleet that reports real per-channel recording
# activity — ``/ContentMgmt/Recording/channels/{i}/status`` returns
# 403/404 on all 12 devices. See capabilities.build_search_body for the
# request shape and derive_recording_status for the interpretation.
ISAPI_CONTENT_MGMT_SEARCH: Final = "/ISAPI/ContentMgmt/search"

# v0.8: per-channel motion-detection configuration. GET returns
# <enabled> plus <sensitivityLevel> (nested under MotionDetectionLayout on
# the fleet's firmware, flat on some variants); PUT writes it back.
# 11/12 devices support it — 176.65 (DS-7708N-I4 V4.1.18) returns 403,
# so it is probed once and then skipped instead of retried every poll.
#
# NOTE: this is the only endpoint the integration *writes configuration*
# to besides the existing recording switch and reboot button. The motion
# switch / sensitivity number are therefore opt-in entities.
ISAPI_SYSTEM_VIDEO_INPUTS_CHANNELS_MOTION_DETECTION: Final = (
    "/ISAPI/System/Video/inputs/channels/{id}/motionDetection"
)

# PTZ
ISAPI_PTZ_CTRL_CHANNELS: Final = "/ISAPI/PTZCtrl/channels"

# v0.9 batch 3: network / security configuration.
#
# All six describe configuration that changes rarely, so they are probed
# once in a background task after the first refresh (the motion-detection
# pattern) instead of adding six GETs to every 30 s cycle. Coverage below
# is measured across the 12-device fleet, not taken from documentation:
#
#   QoS          9/12   DSCPList, three traffic classes
#   ddns         7/12   DDNSList, one or two entries
#   SNMP         6/12   v1c / v2c / advanced sections + listenPort
#   RTSP         3/12   RTSPCertificate — a certificate, NOT a port
#   httpHosts   12/12   one to three push destinations
#
# These endpoints carry credentials and the user's own network identity
# (SNMP communities, DDNS account, push-host addresses). The parsers in
# capabilities.py never return those fields, so no entity can display them.
#
# /System/network/upnp is deliberately absent: only 1 of 12 devices has a
# capture (the fleet scan recorded 7 available), which is too little to
# establish the variant matrix. Re-probe before implementing it.
ISAPI_SYSTEM_NETWORK_QOS: Final = "/ISAPI/System/network/QoS"
ISAPI_SYSTEM_NETWORK_DDNS: Final = "/ISAPI/System/network/ddns"
ISAPI_SYSTEM_NETWORK_SNMP: Final = "/ISAPI/System/network/SNMP"
ISAPI_SECURITY_RTSP: Final = "/ISAPI/Security/RTSP"
ISAPI_EVENT_NOTIFICATION_HTTP_HOSTS: Final = (
    "/ISAPI/Event/notification/httpHosts"
)

# v0.9 batch 4: writable image configuration + two-way audio.
#
# Image config is read and written as a WHOLE document, not per field. The
# write probe measured why: eleven per-field sub-endpoints (/Brightness,
# /Contrast, /Saturation, /Hue, /exposureParam, /BacklightCompensation,
# /NoiseRemoval, /defog, /osd, /PrivacyMask, /DayNight) returned 403 on 8 of
# the fleet's IPCs, while the whole-document endpoint accepted PUT on 9 of 11
# devices. Going whole-document is also the only way to reach
# brightness/contrast/saturation on those 8.
#
# The value DOMAIN of each writable field must be read at runtime from the
# capabilities document — it differs per device (WhiteBalanceRed max=255 on
# IPC vs max=100 on NVR; NVR R17.17 has no Shutter section at all). See
# capabilities.parse_image_capabilities. Never hard-code a range.
#
# Coverage on the fleet: image config 11/12 (176.65 has no Image endpoint),
# capabilities 11/12, two-way audio 12/12.
ISAPI_IMAGE_CHANNELS: Final = "/ISAPI/Image/channels/{id}"
ISAPI_IMAGE_CHANNELS_CAPABILITIES: Final = (
    "/ISAPI/Image/channels/{id}/capabilities"
)
ISAPI_SYSTEM_TWO_WAY_AUDIO_CHANNELS: Final = (
    "/ISAPI/System/TwoWayAudio/channels"
)

# ---- Device type strings returned by deviceInfo.deviceType ----
# Used to route snapshot / recording endpoints to the right path
# (IPC → /Streaming/channels/..., NVR → /ContentMgmt/InputProxy/...
# for the channel list, /ContentMgmt/StreamingProxy/... for the
# snapshot of a mounted IPC).
DEVICE_TYPE_IPCAMERA: Final = "ipcamera"
DEVICE_TYPE_NETWORK_VIDEO_RECORDER: Final = "networkvideorecorder"
DEVICE_TYPE_DVR: Final = "dvr"
