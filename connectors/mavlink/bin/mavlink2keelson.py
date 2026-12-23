#!/usr/bin/env python3

"""
Direct MAVLink -> Keelson uplink.

Reads MAVLink messages from a UDP/serial/TLog endpoint via pymavlink and
republishes them as typed keelson Envelopes on the well-known subjects used
today by ``keelson-connector-blueos``.

Designed as a drop-in replacement for the
``BlueOS -> blueos-gateway -> keelson-connector-blueos`` chain on the
telemetry path.

Subject contract is intentionally identical to ``keelson-connector-blueos``
so existing consumers (MCAP recording, Foxglove, autonomy stacks) keep
working unchanged.
"""

import argparse
import functools
import hashlib
import json
import logging
import math
import os
import queue
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Tuple

import importlib.util as _ic_util
import sys as _sys
from importlib.machinery import SourceFileLoader as _ICLoader

import zenoh
from google.protobuf.empty_pb2 import Empty

# pymavlink dialect — ArduPilot superset of common.
from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as mavlink_dialect

import keelson
from keelson import enclose
from keelson.helpers import (
    enclose_from_float,
    enclose_from_integer,
    enclose_from_string,
)
from keelson.payloads.Decomposed3DVector_pb2 import Decomposed3DVector
from keelson.payloads.Primitives_pb2 import (
    TimestampedBool,
    TimestampedFloat,
    TimestampedQuaternion,
)
from keelson.payloads.SensorStatus_pb2 import SensorStatus
from keelson.payloads.VehicleState_pb2 import VehicleState
from keelson.payloads.Coordinate_pb2 import Coordinate
from keelson.payloads.Altitude_pb2 import Altitude, VerticalReference
from keelson.interfaces.ErrorResponse_pb2 import ErrorResponse
from keelson.interfaces.VehicleCommon_pb2 import CommandResult
from keelson.interfaces.VehicleNavigation_pb2 import (
    NavigationTarget,
    NavigationTargetResponse,
    SetCruiseSpeedRequest,
    SetCruiseSpeedResponse,
    SetSteeringOrderRequest,
    SetSteeringOrderResponse,
    SpeedFrame,
    TurnDirection,
)
from keelson.interfaces.VehicleLifecycle_pb2 import (
    ArmRequest,
    ArmResponse,
    SetModeRequest,
    SetModeResponse,
    EmergencyStopRequest,
    EmergencyStopResponse,
)
from keelson.interfaces.VehicleParam_pb2 import (
    ParamGetRequest,
    ParamSetRequest,
    ParamValueResponse,
    ParamListResponse,
    ParamSetBulkRequest,
    ParamSetBulkResponse,
    ParamSetBulkResult,
    SaveParamsRequest,
    SaveParamsResponse,
)
from keelson.payloads.Mission_pb2 import (
    ChangeSpeed,
    CurrentMissionItem,
    Delay,
    Loiter,
    Mission,
    MissionItem,
    ReturnHome,
    SetHome,
    MissionWaypoint,
)
from keelson.interfaces.VehicleMission_pb2 import (
    ClearMissionRequest,
    ClearMissionResponse,
    MissionUploadResponse,
    SetCurrentWaypointRequest,
    SetCurrentWaypointResponse,
)
from keelson.interfaces.VehicleFlight_pb2 import (
    HoldRequest,
    HoldResponse,
    LandRequest,
    LandResponse,
    ReturnToLaunchRequest,
    ReturnToLaunchResponse,
    TakeoffRequest,
    TakeoffResponse,
)
from keelson.interfaces.VehicleGeofence_pb2 import (
    EnableGeofenceRequest,
    EnableGeofenceResponse,
    FenceZone,
    Geofence,
    GeofenceUploadResponse,
)
from keelson.interfaces.VehicleControl_pb2 import (
    ControlAxis,
    ControlAxisMapping,
    ControlAxisMappingAck,
)
from keelson.interfaces.MavlinkCommand_pb2 import (
    SetMessageIntervalRequest,
    SetMessageIntervalResponse,
    CommandLongRequest,
    CommandLongResponse,
)
from keelson.payloads.foxglove.LocationFix_pb2 import LocationFix
from keelson.payloads.LocationFixQuality_pb2 import LocationFixQuality
from keelson.payloads.ControlOwnershipState_pb2 import ControlOwnershipState
from keelson.scaffolding import (
    ControlConfig,
    ControlConfigError,
    ControlOwnership,
    EmergencyStopLatch,
    GracefulShutdown,
    RpcOp,
    add_common_arguments,
    check_exact_mapping,
    load_control_config,
    create_zenoh_config,
    declare_liveliness,
    declare_publisher,
    serve_rpc,
    setup_logging,
)

# Injection wiring uses skarv as the per-MAVLink-message state machine:
# subscribe-to-vault for companions, fire on the trigger subject, emit one
# MAVLink frame per trigger. injection_config is colocated in bin/ — load
# it via importlib so the connector is still a standalone executable.
import skarv
import skarv.middlewares
import skarv.utilities
from skarv.utilities.zenoh import mirror as skarv_mirror


# ---------------------------------------------------------------------------
# pymavlink monkey-patch
#
# pymavlink 2.4.49 (and master at time of writing) crashes in add_message
# when a message type is first seen without an instance-field value, then
# later arrives with one — the "simple case" branch stores the message
# without initializing ._instances, so the next call dereferences None.
# Real ArduPilot Rover hits this; SITL does not.
#
# The patch only needs to be installed before any MAVLink message parsing
# happens (i.e. before the connector's main recv loop). Defining + applying
# it here, after imports, keeps the imports E402-clean and still runs the
# patch well before runtime.
# ---------------------------------------------------------------------------


def _pymavlink_add_message_is_broken() -> bool:
    """Probe whether pymavlink's add_message crashes on the (no-instance,
    then-instance) sequence. Returns True if it still has the bug we need
    to patch around; False if pymavlink has fixed it upstream.
    """

    class _FakeMsg:
        # Mimic enough of a pymavlink message instance for add_message to
        # exercise both branches. _instance_field names the attribute
        # add_message uses to switch between simple / instanced storage.
        _instance_field = "compass_id"

        def __init__(self, compass_id):
            self.compass_id = compass_id

        def get_type(self):
            return "FAKE"

    messages: dict = {}
    try:
        # Step 1: simple-case branch — instance field unset.
        mavutil.add_message(messages, "FAKE", _FakeMsg(compass_id=None))
        # Step 2: instanced branch — bug surfaces when reading _instances
        # from the previously-stored message.
        mavutil.add_message(messages, "FAKE", _FakeMsg(compass_id=1))
    except (AttributeError, TypeError):
        return True
    return False


def _patch_pymavlink_add_message() -> None:
    import copy as _copy

    def add_message(messages, mtype, msg):  # type: ignore[no-redef]
        if (
            msg._instance_field is None
            or getattr(msg, msg._instance_field, None) is None
        ):
            prev = messages.get(mtype)
            messages[mtype] = msg
            messages[mtype]._instances = (
                getattr(prev, "_instances", None) if prev is not None else None
            )
            return
        instance_value = getattr(msg, msg._instance_field)
        prev = messages.get(mtype)
        prev_instances = getattr(prev, "_instances", None) if prev is not None else None
        if prev_instances is None:
            prev_instances = {}
        prev_instances[instance_value] = msg
        messages[mtype] = _copy.copy(msg)
        messages[mtype]._instances = prev_instances
        messages["%s[%s]" % (mtype, str(instance_value))] = _copy.copy(msg)

    mavutil.add_message = add_message


# Only apply the patch if the installed pymavlink actually still has the
# bug — if upstream has been fixed, leave their implementation alone.
if _pymavlink_add_message_is_broken():
    _patch_pymavlink_add_message()


# ---------------------------------------------------------------------------
# injection_config loader (sibling module in bin/, not a package)
# ---------------------------------------------------------------------------

# Sibling-module lookup: bin/injection_config.py in the source tree, or
# bin/injection_config (no extension) inside the Docker image, where the
# Dockerfile strips .py from every file copied into /usr/local/bin/.
_bin_dir = Path(__file__).resolve().parent
for _name in ("injection_config.py", "injection_config"):
    _candidate = _bin_dir / _name
    if _candidate.is_file():
        _ic_path = _candidate
        break
else:
    raise ImportError(
        f"Could not locate injection_config helper next to {__file__}; "
        f"checked: {_bin_dir / 'injection_config.py'}, "
        f"{_bin_dir / 'injection_config'}"
    )
if "injection_config" not in _sys.modules:
    _ic_loader = _ICLoader("injection_config", str(_ic_path))
    _ic_spec = _ic_util.spec_from_loader(_ic_loader.name, _ic_loader)
    _ic_mod = _ic_util.module_from_spec(_ic_spec)
    _sys.modules["injection_config"] = _ic_mod
    _ic_spec.loader.exec_module(_ic_mod)
import injection_config  # noqa: E402


# ---------------------------------------------------------------------------
# Module state
# ---------------------------------------------------------------------------

PUBLISHERS: dict[Tuple[str, str], "zenoh.Publisher"] = {}

logger = logging.getLogger("mavlink2keelson")


# ---------------------------------------------------------------------------
# Small enclose-helpers not in keelson.helpers
# ---------------------------------------------------------------------------


def enclose_from_bool(value: bool, timestamp: Optional[int] = None) -> bytes:
    payload = TimestampedBool()
    payload.timestamp.FromNanoseconds(timestamp or time.time_ns())
    payload.value = value
    return enclose(payload.SerializeToString())


def enclose_from_sensor_status(
    mode: "SensorStatus.OperatingMode.V", timestamp: Optional[int] = None
) -> bytes:
    payload = SensorStatus()
    payload.timestamp.FromNanoseconds(timestamp or time.time_ns())
    payload.mode = mode
    return enclose(payload.SerializeToString())


def enclose_from_vehicle_state(
    state: "VehicleState.State.V", timestamp: Optional[int] = None
) -> bytes:
    payload = VehicleState()
    payload.timestamp.FromNanoseconds(timestamp or time.time_ns())
    payload.state = state
    return enclose(payload.SerializeToString())


def enclose_from_quaternion(
    w: float, x: float, y: float, z: float, timestamp: Optional[int] = None
) -> bytes:
    payload = TimestampedQuaternion()
    payload.timestamp.FromNanoseconds(timestamp or time.time_ns())
    payload.value.w = w
    payload.value.x = x
    payload.value.y = y
    payload.value.z = z
    return enclose(payload.SerializeToString())


def enclose_from_decomposed_vector(
    x: float,
    y: float,
    z: float,
    frame_id: str,
    timestamp: Optional[int] = None,
) -> bytes:
    payload = Decomposed3DVector()
    payload.timestamp.FromNanoseconds(timestamp or time.time_ns())
    payload.frame_id = frame_id
    payload.vector.x = x
    payload.vector.y = y
    payload.vector.z = z
    return enclose(payload.SerializeToString())


def enclose_from_location_fix(
    latitude: float,
    longitude: float,
    altitude: Optional[float] = None,
    h_acc_m: Optional[float] = None,
    v_acc_m: Optional[float] = None,
    frame_id: str = "",
    timestamp: Optional[int] = None,
) -> bytes:
    # Name the measurement frame in frame_transforms. Empty means unknown
    # (spec §2.2.1, "Where a fix is measured").
    payload = LocationFix()
    payload.timestamp.FromNanoseconds(timestamp or time.time_ns())
    payload.frame_id = frame_id
    payload.latitude = latitude
    payload.longitude = longitude
    if altitude is not None:
        payload.altitude = altitude
    if h_acc_m is not None and v_acc_m is not None:
        # 3x3 row-major ENU covariance, diagonal only.
        cov_e = h_acc_m * h_acc_m
        cov_n = h_acc_m * h_acc_m
        cov_u = v_acc_m * v_acc_m
        payload.position_covariance[:] = [
            cov_e,
            0.0,
            0.0,
            0.0,
            cov_n,
            0.0,
            0.0,
            0.0,
            cov_u,
        ]
        payload.position_covariance_type = LocationFix.APPROXIMATED
    return enclose(payload.SerializeToString())


# MAVLink GPS_FIX_TYPE (GPS_RAW_INT.fix_type) -> LocationFixQuality enums.
# MAVLink reports a single enum that conflates the fix dimension (2D/3D)
# with the augmentation method (DGPS/RTK/PPP); LocationFixQuality splits
# that into fix dimension (FixType), GNSS solution type (PosType) and RTK
# correction status (RtkStatus). MAVLink carries no integrity signal, so
# `integrity` is left at INTEGRITY_UNKNOWN.
_MAVLINK_GPS_FIX_TYPE_TO_QUALITY: dict[int, tuple[int, int, int]] = {
    0: (  # NO_GPS — no GPS connected
        LocationFixQuality.FIX_NO,
        LocationFixQuality.POS_TYPE_NO_SOLUTION,
        LocationFixQuality.RTK_STATUS_NONE,
    ),
    1: (  # NO_FIX — GPS connected, no position
        LocationFixQuality.FIX_NO,
        LocationFixQuality.POS_TYPE_NO_SOLUTION,
        LocationFixQuality.RTK_STATUS_NONE,
    ),
    2: (  # 2D_FIX
        LocationFixQuality.FIX_2D,
        LocationFixQuality.POS_TYPE_SINGLE,
        LocationFixQuality.RTK_STATUS_NONE,
    ),
    3: (  # 3D_FIX
        LocationFixQuality.FIX_3D,
        LocationFixQuality.POS_TYPE_SINGLE,
        LocationFixQuality.RTK_STATUS_NONE,
    ),
    4: (  # DGPS — DGPS/SBAS-aided 3D position
        LocationFixQuality.FIX_3D,
        LocationFixQuality.POS_TYPE_PSRDIFF,
        LocationFixQuality.RTK_STATUS_DIFFERENTIAL,
    ),
    5: (  # RTK_FLOAT
        LocationFixQuality.FIX_3D,
        LocationFixQuality.POS_TYPE_RTK_FLOAT,
        LocationFixQuality.RTK_STATUS_FLOAT,
    ),
    6: (  # RTK_FIXED
        LocationFixQuality.FIX_3D,
        LocationFixQuality.POS_TYPE_RTK_INT,
        LocationFixQuality.RTK_STATUS_FIXED,
    ),
    7: (  # STATIC — surveyed fixed position (base station)
        LocationFixQuality.FIX_3D,
        LocationFixQuality.POS_TYPE_FIXED,
        LocationFixQuality.RTK_STATUS_NONE,
    ),
    8: (  # PPP — Precise Point Positioning
        LocationFixQuality.FIX_3D,
        LocationFixQuality.POS_TYPE_PPP_FLOAT,
        LocationFixQuality.RTK_STATUS_NONE,
    ),
}


def enclose_from_location_fix_quality(
    fix_type: int,
    pos_type: int,
    rtk_status: int,
    timestamp: Optional[int] = None,
) -> bytes:
    payload = LocationFixQuality()
    payload.timestamp.FromNanoseconds(timestamp or time.time_ns())
    payload.fix_type = fix_type
    payload.pos_type = pos_type
    payload.rtk_status = rtk_status
    return enclose(payload.SerializeToString())


# ---------------------------------------------------------------------------
# MAVLink message -> (subject, source_id_suffix, envelope_bytes) mappers
#
# Each mapper is a pure function: takes a parsed mavlink message and a
# timestamp, returns an iterable of (subject, source_id_suffix, envelope_bytes).
#
# The source_id_suffix is appended to the connector's --source-id; "" means
# "no suffix" (publish under the base source-id).
# ---------------------------------------------------------------------------


Mapping = Iterable[Tuple[str, str, bytes]]


# MAVLink HEARTBEAT MAV_STATE -> vehicle-agnostic VehicleState.State. 1:1; an
# unrecognised value falls back to STATE_UNKNOWN.
_MAV_STATE_TO_VEHICLE_STATE = {
    mavlink_dialect.MAV_STATE_UNINIT: VehicleState.STATE_UNKNOWN,
    mavlink_dialect.MAV_STATE_BOOT: VehicleState.STATE_BOOTING,
    mavlink_dialect.MAV_STATE_CALIBRATING: VehicleState.STATE_CALIBRATING,
    mavlink_dialect.MAV_STATE_STANDBY: VehicleState.STATE_STANDBY,
    mavlink_dialect.MAV_STATE_ACTIVE: VehicleState.STATE_ACTIVE,
    mavlink_dialect.MAV_STATE_CRITICAL: VehicleState.STATE_CRITICAL,
    mavlink_dialect.MAV_STATE_EMERGENCY: VehicleState.STATE_EMERGENCY,
    mavlink_dialect.MAV_STATE_POWEROFF: VehicleState.STATE_SHUTDOWN,
    mavlink_dialect.MAV_STATE_FLIGHT_TERMINATION: VehicleState.STATE_TERMINATED,
}


# The MAV_AUTOPILOT each autopilot component reports in its HEARTBEAT, keyed by
# (system, component), for mappers whose message means different things on
# different firmware. Written and read only on the recv thread, by dispatch().
_AUTOPILOT_BY_COMPONENT: dict[Tuple[int, int], int] = {}

# The flight mode and armed flag each autopilot component reports, kept the
# same way. RPC handlers read these too; a single dict read is atomic.
_MODE_BY_COMPONENT: dict[Tuple[int, int], str] = {}
_ARMED_BY_COMPONENT: dict[Tuple[int, int], bool] = {}


def _component_of(msg) -> Tuple[int, int]:
    return msg.get_srcSystem(), msg.get_srcComponent()


def _is_ardupilot(msg) -> bool:
    return (
        _AUTOPILOT_BY_COMPONENT.get(_component_of(msg))
        == mavlink_dialect.MAV_AUTOPILOT_ARDUPILOTMEGA
    )


def map_heartbeat(msg, ts: int) -> Mapping:
    # Only the autopilot's HEARTBEAT defines the vehicle's mode / armed state.
    # Other components on the same system (a GCS, companion computer, gimbal,
    # MAVProxy forward) also emit HEARTBEAT at ~1 Hz, and with the default
    # --target-component 0 ("any component") they reach us too. Mapping them
    # onto the same source_id makes vehicle_mode / vehicle_armed flip-flop every
    # second between the real autopilot and the impostor. Per the MAVLink spec a
    # non-flight-controller sets autopilot = MAV_AUTOPILOT_INVALID, so we use
    # that to keep only the real autopilot — the same predicate
    # _wait_boot_heartbeat() uses to pick the autopilot out of a shared system.
    if msg.autopilot == mavlink_dialect.MAV_AUTOPILOT_INVALID:
        return
    _AUTOPILOT_BY_COMPONENT[_component_of(msg)] = msg.autopilot
    mode_name = mavutil.mode_string_v10(msg)
    _MODE_BY_COMPONENT[_component_of(msg)] = mode_name
    armed = bool(msg.base_mode & mavlink_dialect.MAV_MODE_FLAG_SAFETY_ARMED)
    _ARMED_BY_COMPONENT[_component_of(msg)] = armed
    state = _MAV_STATE_TO_VEHICLE_STATE.get(
        msg.system_status, VehicleState.STATE_UNKNOWN
    )
    yield "vehicle_mode", "", enclose_from_string(mode_name, timestamp=ts)
    yield "vehicle_armed", "", enclose_from_bool(armed, timestamp=ts)
    yield "vehicle_state", "", enclose_from_vehicle_state(state, timestamp=ts)


# SYS_STATUS subsystem bits we surface as per-sensor `sensor_status`, keyed by
# the source_id suffix the subject publishes under (e.g.
# sensor_status/<source-id>/gps). This is a curated subset relevant to a
# surface / autonomous vehicle, not the full ~30-bit MAV_SYS_STATUS_SENSOR
# space. NB the dialect constant names are inconsistent — some carry the
# `_SENSOR_` infix, some (AHRS, PREARM_CHECK, GEOFENCE, LOGGING) don't — so the
# table lists each explicitly rather than walking a name prefix.
SENSOR_STATUS_BITS: Tuple[Tuple[str, int], ...] = (
    ("attitude_estimator", mavlink_dialect.MAV_SYS_STATUS_AHRS),
    ("gps", mavlink_dialect.MAV_SYS_STATUS_SENSOR_GPS),
    ("arming_checks", mavlink_dialect.MAV_SYS_STATUS_PREARM_CHECK),
    ("remote_control", mavlink_dialect.MAV_SYS_STATUS_SENSOR_RC_RECEIVER),
    ("compass", mavlink_dialect.MAV_SYS_STATUS_SENSOR_3D_MAG),
    ("gyroscope", mavlink_dialect.MAV_SYS_STATUS_SENSOR_3D_GYRO),
    ("accelerometer", mavlink_dialect.MAV_SYS_STATUS_SENSOR_3D_ACCEL),
    ("geofence", mavlink_dialect.MAV_SYS_STATUS_GEOFENCE),
    ("data_logging", mavlink_dialect.MAV_SYS_STATUS_LOGGING),
)


def map_sys_status(msg, ts: int) -> Mapping:
    # SYS_STATUS also reports battery — but BATTERY_STATUS is more complete,
    # so we let that handler own those subjects.
    #
    # Geofence enforcement state. ArduPilot reflects the *effective* fence
    # state in the SYS_STATUS sensor bitmask: MAV_SYS_STATUS_GEOFENCE is set
    # in `present` when a fence subsystem is configured and in `enabled` when
    # the fence is currently being enforced (`fence.enabled()`, which folds in
    # the FENCE_ENABLE param plus any RC-switch / auto-enable override). This
    # is the autopilot's real state, not an echo of the last enable_geofence
    # RPC. We only surface `fence_enabled` for vehicles that actually have a
    # fence subsystem (the `present` bit), so a consumer can tell "fence
    # disabled" (subject present, value False) apart from "no fence at all"
    # (subject never appears).
    present = msg.onboard_control_sensors_present
    enabled = msg.onboard_control_sensors_enabled
    health = msg.onboard_control_sensors_health

    geofence_bit = mavlink_dialect.MAV_SYS_STATUS_GEOFENCE
    if present & geofence_bit:
        enforced = bool(enabled & geofence_bit)
        yield "fence_enabled", "", enclose_from_bool(enforced, timestamp=ts)

    # Per-subsystem health as `sensor_status`, fanned out by source_id suffix.
    # One subject per *present* subsystem; a missing suffix means the vehicle
    # doesn't have it (same "absence is a signal" convention as fence_enabled).
    # We only translate the autopilot's present/enabled/health bits to an
    # OperatingMode — we do NOT assign a health verdict (nominal/critical); that
    # policy lives in the entity_health connector's config. The geofence
    # sensor_status is the subsystem *health*; fence_enabled above is the
    # orthogonal *enforcement* state — both intentionally coexist.
    for suffix, bit in SENSOR_STATUS_BITS:
        if not (present & bit):
            continue
        if enabled & bit:
            mode = SensorStatus.RUNNING if (health & bit) else SensorStatus.ERROR
        else:
            mode = SensorStatus.STANDBY
        yield "sensor_status", f"/{suffix}", enclose_from_sensor_status(mode, ts)


def map_global_position_int(msg, ts: int, frame_id: str = "") -> Mapping:
    # The EKF estimate, already at the vehicle's body origin: its frame is
    # the body frame (--frame-id), not the antenna's.
    lat = msg.lat / 1e7
    lon = msg.lon / 1e7
    alt_msl_m = msg.alt / 1000.0
    yield "location_fix", "", enclose_from_location_fix(
        latitude=lat,
        longitude=lon,
        altitude=alt_msl_m,
        frame_id=frame_id,
        timestamp=ts,
    )
    yield "altitude_above_msl_m", "", enclose_from_float(alt_msl_m, timestamp=ts)
    if msg.hdg != 65535:  # UINT16_MAX = unknown
        yield "heading_true_north_deg", "", enclose_from_float(
            msg.hdg / 100.0, timestamp=ts
        )
    yield "ned_velocity_mps", "", enclose_from_decomposed_vector(
        x=msg.vx / 100.0,
        y=msg.vy / 100.0,
        z=msg.vz / 100.0,
        frame_id="ned",
        timestamp=ts,
    )


def map_vfr_hud(msg, ts: int) -> Mapping:
    yield "speed_over_ground_knots", "", enclose_from_float(
        msg.groundspeed * 1.94384, timestamp=ts
    )
    yield "climb_rate_mps", "", enclose_from_float(msg.climb, timestamp=ts)
    # The autopilot's throttle output: the engine's reference, held by the
    # autopilot, so a setpoint (subjects.yaml), not a measurement.
    yield "engine_throttle_pct_setpoint", "", enclose_from_float(
        float(msg.throttle), timestamp=ts
    )


def map_gps_raw_int(msg, ts: int, frame_id: str = "") -> Mapping:
    # The raw receiver fix, measured at the antenna (--gps-raw-frame-id).
    lat = msg.lat / 1e7
    lon = msg.lon / 1e7
    alt_m = msg.alt / 1000.0
    h_acc = msg.eph / 100.0 if msg.eph != 65535 else None
    v_acc = msg.epv / 100.0 if msg.epv != 65535 else None
    yield "location_fix", "/gps_raw", enclose_from_location_fix(
        latitude=lat,
        longitude=lon,
        altitude=alt_m,
        h_acc_m=h_acc,
        v_acc_m=v_acc,
        frame_id=frame_id,
        timestamp=ts,
    )
    fix_type, pos_type, rtk_status = _MAVLINK_GPS_FIX_TYPE_TO_QUALITY.get(
        int(msg.fix_type),
        (
            LocationFixQuality.UNKNOWN,
            LocationFixQuality.POS_TYPE_UNKNOWN,
            LocationFixQuality.RTK_STATUS_UNKNOWN,
        ),
    )
    yield "location_fix_quality", "", enclose_from_location_fix_quality(
        fix_type=fix_type,
        pos_type=pos_type,
        rtk_status=rtk_status,
        timestamp=ts,
    )
    yield "location_fix_satellites_visible", "", enclose_from_integer(
        int(msg.satellites_visible), timestamp=ts
    )
    if h_acc is not None:
        yield "location_fix_hdop", "", enclose_from_float(h_acc, timestamp=ts)
    if v_acc is not None:
        yield "location_fix_vdop", "", enclose_from_float(v_acc, timestamp=ts)
    if msg.cog != 65535:
        yield "course_over_ground_deg", "", enclose_from_float(
            msg.cog / 100.0, timestamp=ts
        )


def map_attitude(msg, ts: int) -> Mapping:
    yield "roll_deg", "", enclose_from_float(math.degrees(msg.roll), timestamp=ts)
    yield "pitch_deg", "", enclose_from_float(math.degrees(msg.pitch), timestamp=ts)
    yield "yaw_deg", "", enclose_from_float(math.degrees(msg.yaw), timestamp=ts)
    yield "roll_rate_degps", "", enclose_from_float(
        math.degrees(msg.rollspeed), timestamp=ts
    )
    yield "pitch_rate_degps", "", enclose_from_float(
        math.degrees(msg.pitchspeed), timestamp=ts
    )
    yield "yaw_rate_degps", "", enclose_from_float(
        math.degrees(msg.yawspeed), timestamp=ts
    )


def map_attitude_quaternion(msg, ts: int) -> Mapping:
    # MAVLink: q1=w, q2=x, q3=y, q4=z
    yield "orientation_quaternion", "", enclose_from_quaternion(
        w=msg.q1, x=msg.q2, y=msg.q3, z=msg.q4, timestamp=ts
    )


def map_local_position_ned(msg, ts: int) -> Mapping:
    # MAVLink LOCAL_POSITION_NED is in NED; map to body-frame surge/sway/heave
    # under the documented assumption that origin frame is aligned with vehicle
    # heading. Operators with a different frame configuration should map this
    # downstream.
    yield "surge_m", "", enclose_from_float(msg.x, timestamp=ts)
    yield "sway_m", "", enclose_from_float(msg.y, timestamp=ts)
    yield "heave_m", "", enclose_from_float(msg.z, timestamp=ts)


def map_raw_imu(msg, ts: int) -> Mapping:
    # RAW_IMU units: accel in mg, gyro in mrad/s, mag in mGauss.
    yield "linear_acceleration_mpss", "", enclose_from_decomposed_vector(
        x=msg.xacc * 9.80665e-3,
        y=msg.yacc * 9.80665e-3,
        z=msg.zacc * 9.80665e-3,
        frame_id="body",
        timestamp=ts,
    )
    yield "angular_velocity_radps", "", enclose_from_decomposed_vector(
        x=msg.xgyro * 1e-3,
        y=msg.ygyro * 1e-3,
        z=msg.zgyro * 1e-3,
        frame_id="body",
        timestamp=ts,
    )
    yield "magnetic_field_gauss", "", enclose_from_decomposed_vector(
        x=msg.xmag * 1e-3,
        y=msg.ymag * 1e-3,
        z=msg.zmag * 1e-3,
        frame_id="body",
        timestamp=ts,
    )


def map_vibration(msg, ts: int) -> Mapping:
    # VIBRATION: ArduPilot's vibration levels (the standard deviation of the
    # high-passed accelerometer signal, m/s^2, per body axis) and each
    # accelerometer's cumulative clipping count -- the inputs behind a
    # "vibration too high" EKF warning. Streams in ArduPilot's default set
    # (SITL: as often as RAW_IMU, with nobody asking). Ported from the
    # standalone keelson-connector-mavlink, which published it whole as an
    # experimental payload (keelson #247).
    #
    # The levels are published for ArduPilot only. PX4 fills the same fields
    # "not to mavlink spec" (its VIBRATION.hpp): x and y are gyro metrics, so
    # they are not a body-axis acceleration vector. Until the component's
    # HEARTBEAT says which firmware it is, they are not published either.
    if _is_ardupilot(msg):
        yield "vibration_mpss", "", enclose_from_decomposed_vector(
            x=msg.vibration_x,
            y=msg.vibration_y,
            z=msg.vibration_z,
            frame_id="body",
            timestamp=ts,
        )
    # One stream per accelerometer instance: the instance is the last chunk of
    # source_id (protocol-specification.md section 2.1.2).
    for instance, count in enumerate((msg.clipping_0, msg.clipping_1, msg.clipping_2)):
        yield "accelerometer_clipping_count", f"/{instance}", enclose_from_integer(
            int(count), timestamp=ts
        )


def map_scaled_imu(msg, ts: int) -> Mapping:
    # SCALED_IMU units: accel in mg, gyro in mrad/s, mag in mGauss.
    yield "linear_acceleration_mpss", "", enclose_from_decomposed_vector(
        x=msg.xacc * 9.80665e-3,
        y=msg.yacc * 9.80665e-3,
        z=msg.zacc * 9.80665e-3,
        frame_id="body",
        timestamp=ts,
    )
    yield "angular_velocity_radps", "", enclose_from_decomposed_vector(
        x=msg.xgyro * 1e-3,
        y=msg.ygyro * 1e-3,
        z=msg.zgyro * 1e-3,
        frame_id="body",
        timestamp=ts,
    )
    yield "magnetic_field_gauss", "", enclose_from_decomposed_vector(
        x=msg.xmag * 1e-3,
        y=msg.ymag * 1e-3,
        z=msg.zmag * 1e-3,
        frame_id="body",
        timestamp=ts,
    )


def map_battery_status(msg, ts: int) -> Mapping:
    # voltages[0] is millivolts; -1 means "unknown". Skip if unknown.
    if msg.voltages and msg.voltages[0] != -1:
        yield "battery_voltage_v", "", enclose_from_float(
            msg.voltages[0] / 1000.0, timestamp=ts
        )
    if msg.current_battery != -1:
        # current_battery is in 10*mA units (cA).
        yield "battery_current_a", "", enclose_from_float(
            msg.current_battery / 100.0, timestamp=ts
        )
    if msg.battery_remaining != -1:
        yield "battery_state_of_charge_pct", "", enclose_from_float(
            float(msg.battery_remaining), timestamp=ts
        )
    if msg.temperature != 32767:  # INT16_MAX = unknown
        yield "battery_temperature_celsius", "", enclose_from_float(
            msg.temperature / 100.0, timestamp=ts
        )


def map_position_target_global_int(msg, ts: int) -> Mapping:
    # The autopilot's reported active navigation target (the goto point in
    # GUIDED-style modes) — the read-side counterpart to the
    # set_navigation_target RPC. Republished as a LocationFix so a UI can render
    # "where the autopilot is steering to". Only the geographic target (lat/lon)
    # is published: velocity / accel / yaw are dropped, and so is `alt` — its
    # frame depends on `coordinate_frame` (relative-to-home for ArduPilot GUIDED
    # targets, not WGS84), so a single LocationFix.altitude would be mislabelled
    # and is meaningless for a surface vessel anyway.
    #
    # This message is not in ArduPilot's default stream set: set_navigation_target
    # requests a single instance to confirm a goto (via MAV_CMD_REQUEST_MESSAGE),
    # and an operator who wants a continuous feed streams it via
    # set_message_interval. A target of exactly (0, 0) means "no active position
    # target" (the type_mask is ignoring the position fields) and is skipped.
    if msg.lat_int == 0 and msg.lon_int == 0:
        return
    yield "navigation_target", "", enclose_from_location_fix(
        latitude=msg.lat_int / 1e7,
        longitude=msg.lon_int / 1e7,
        timestamp=ts,
    )


# ---------------------------------------------------------------------------
# Active-mission cache
# ---------------------------------------------------------------------------
#
# The connector is the only bus participant that sees the mission cross the
# wire (upload_mission / download_mission RPCs), so it caches the latest
# known mission and resolves the autopilot's MISSION_CURRENT seq against it
# to publish `current_mission_item` — the resolved step, not a bare index.
# The cache holds the *wire view* (item i ↔ wire seq i, the numbering both
# upload and download use), so MISSION_CURRENT.seq indexes it directly.
#
# The cache can go stale if the mission changes behind our back (another
# GCS uploads, mission edited onboard). MISSION_CURRENT's `total` extension
# field (zero on firmware that predates it) is used as a guard: when it
# disagrees with the cached length, we publish nothing rather than a wrong
# step.

_MISSION_CACHE_LOCK = threading.Lock()
_CACHED_MISSION: Optional[Mission] = None


def _expected_mission_totals(msg, n_items: int) -> set:
    """The MISSION_CURRENT.total values consistent with a cached mission of
    ``n_items`` wire items.

    ArduPilot keeps its home location as mission item 0, and `total` excludes
    it: in SITL a 4-item upload (home + 3 waypoints) downloads as 4 and streams
    total=3 (keelson #177). PX4 keeps home outside the mission, so `total`
    counts every item. Until the component's HEARTBEAT says which firmware it
    is, either is accepted.
    """
    if _component_of(msg) not in _AUTOPILOT_BY_COMPONENT:
        return {n_items, n_items - 1}
    return {n_items - 1} if _is_ardupilot(msg) else {n_items}


def _set_cached_mission(mission: Optional[Mission]) -> None:
    global _CACHED_MISSION
    with _MISSION_CACHE_LOCK:
        _CACHED_MISSION = mission


def map_mission_current(msg, ts: int) -> Mapping:
    with _MISSION_CACHE_LOCK:
        mission = _CACHED_MISSION
    if mission is None or not mission.items:
        return
    total = getattr(msg, "total", 0)
    if total and total not in _expected_mission_totals(msg, len(mission.items)):
        logger.debug(
            "MISSION_CURRENT total=%d disagrees with cached mission length %d "
            "— cache stale, skipping current_mission_item",
            total,
            len(mission.items),
        )
        return
    if msg.seq >= len(mission.items):
        logger.debug(
            "MISSION_CURRENT seq=%d out of range of cached mission (%d items) "
            "— cache stale, skipping current_mission_item",
            msg.seq,
            len(mission.items),
        )
        return
    payload = CurrentMissionItem(seq=msg.seq, total_items=len(mission.items))
    payload.timestamp.FromNanoseconds(ts)
    payload.item.CopyFrom(mission.items[msg.seq])
    yield "current_mission_item", "", enclose(payload.SerializeToString())


# ArduPilot's NAV_CONTROLLER_OUTPUT.xtrack_error is positive to PORT of the
# track. Measured in SITL (Rover 4.5, a 90 deg starboard turn into an eastbound
# leg, the overshoot north of the track): xtrack_error was +2.19 m where the
# geometric cross-track from GLOBAL_POSITION_INT was 2.20 m to port, and the two
# were equal and opposite on every sample of the leg. keelson's convention,
# shared with RouteExecution.xtd_m, is +starboard / -port, so the value is
# negated. A sign-flipped cross-track on a track-keeping display is actively
# dangerous rather than merely wrong: change this only against a new SITL run.
ARDUPILOT_XTRACK_SIGN_TO_STARBOARD = -1.0


def map_nav_controller_output(msg, ts: int) -> Mapping:
    # The autopilot's own view of mission progress: the authoritative versions of
    # values a consumer would otherwise recompute from position and the route.
    # ArduPilot sends none in HOLD or MANUAL, even when requested with
    # set_message_interval, and a steady stream in AUTO with nobody asking.
    #
    # ArduPilot only: PX4 sends the message too, but the sign of its
    # xtrack_error has not been checked.
    if not _is_ardupilot(msg):
        return
    # ArduPilot's way of saying "no waypoint", e.g. in GUIDED before a target is
    # set, or steering by heading (measured in SITL). Published as is, it would
    # read as "on the track, at the waypoint".
    if msg.xtrack_error == msg.wp_dist == msg.target_bearing == 0:
        return
    # In CIRCLE, xtrack_error is the unsigned distance to the circle, and the
    # distance and bearing are to its centre, where the vessel never goes.
    if _MODE_BY_COMPONENT.get(_component_of(msg)) == "CIRCLE":
        return
    # `nav_bearing` is deliberately NOT published: it is the heading the
    # controller is commanding, not a bearing to the waypoint, and it is not
    # what a track display wants. `alt_error`, `aspd_error` and the roll/pitch
    # demands are irrelevant to a surface vessel.
    yield "cross_track_distance_m", "", enclose_from_float(
        ARDUPILOT_XTRACK_SIGN_TO_STARBOARD * msg.xtrack_error, timestamp=ts
    )
    yield "waypoint_distance_m", "", enclose_from_float(
        float(msg.wp_dist), timestamp=ts
    )
    yield "waypoint_bearing_north_deg", "", enclose_from_float(
        float(msg.target_bearing) % 360.0, timestamp=ts
    )


# Dispatch table. Keyed by MAVLink message-name string (msg.get_type()).
MESSAGE_HANDLERS: dict[str, Callable[..., Mapping]] = {
    "HEARTBEAT": map_heartbeat,
    "SYS_STATUS": map_sys_status,
    "GLOBAL_POSITION_INT": map_global_position_int,
    "VFR_HUD": map_vfr_hud,
    "GPS_RAW_INT": map_gps_raw_int,
    "ATTITUDE": map_attitude,
    "ATTITUDE_QUATERNION": map_attitude_quaternion,
    "LOCAL_POSITION_NED": map_local_position_ned,
    "RAW_IMU": map_raw_imu,
    "SCALED_IMU": map_scaled_imu,
    "SCALED_IMU2": map_scaled_imu,
    "SCALED_IMU3": map_scaled_imu,
    "VIBRATION": map_vibration,
    "BATTERY_STATUS": map_battery_status,
    "POSITION_TARGET_GLOBAL_INT": map_position_target_global_int,
    "MISSION_CURRENT": map_mission_current,
    "NAV_CONTROLLER_OUTPUT": map_nav_controller_output,
}

# Static, parser-supported subject vocabulary — every subject any MESSAGE_HANDLERS
# entry can possibly yield, regardless of which MAVLink messages the connected
# autopilot actually streams. Declared unconditionally per capability
# semantics. Kept in sync manually with the `yield` sites in `map_*` above.
MAVLINK_SUPPORTED_SUBJECTS = (
    "emergency_stop_state",  # published by the emergency stop latch, not a map_* site
    "vehicle_mode",
    "vehicle_armed",
    "vehicle_state",
    "fence_enabled",
    "sensor_status",
    "location_fix",
    "altitude_above_msl_m",
    "heading_true_north_deg",
    "ned_velocity_mps",
    "speed_over_ground_knots",
    "climb_rate_mps",
    "engine_throttle_pct_setpoint",
    "location_fix_quality",
    "location_fix_satellites_visible",
    "location_fix_hdop",
    "location_fix_vdop",
    "course_over_ground_deg",
    "roll_deg",
    "pitch_deg",
    "yaw_deg",
    "roll_rate_degps",
    "pitch_rate_degps",
    "yaw_rate_degps",
    "orientation_quaternion",
    "surge_m",
    "sway_m",
    "heave_m",
    "linear_acceleration_mpss",
    "angular_velocity_radps",
    "magnetic_field_gauss",
    "vibration_mpss",
    "accelerometer_clipping_count",
    "battery_voltage_v",
    "battery_current_a",
    "battery_state_of_charge_pct",
    "battery_temperature_celsius",
    "navigation_target",
    "current_mission_item",
    "cross_track_distance_m",
    "waypoint_distance_m",
    "waypoint_bearing_north_deg",
)


# ---------------------------------------------------------------------------
# Publisher cache + dispatch
# ---------------------------------------------------------------------------


def _get_or_create_publisher(
    session: zenoh.Session,
    realm: str,
    entity_id: str,
    subject: str,
    source_id: str,
) -> "zenoh.Publisher":
    cache_key = (subject, source_id)
    pub = PUBLISHERS.get(cache_key)
    if pub is None:
        key_expr = keelson.construct_pubsub_key(realm, entity_id, subject, source_id)
        pub = declare_publisher(session, key_expr)
        PUBLISHERS[cache_key] = pub
        logger.info("Declared publisher: %s", key_expr)
    return pub


def set_location_fix_frames(fused: str = "", gps_raw: str = "") -> None:
    """Bind the sensor frame of each location_fix stream (spec §2.2.1).

    ``fused`` is the frame of the unsuffixed GLOBAL_POSITION_INT fix (the
    EKF's body origin), ``gps_raw`` that of ``/gps_raw`` (the antenna).
    An empty value indicates an unknown frame."""
    MESSAGE_HANDLERS["GLOBAL_POSITION_INT"] = functools.partial(
        map_global_position_int, frame_id=fused
    )
    MESSAGE_HANDLERS["GPS_RAW_INT"] = functools.partial(
        map_gps_raw_int, frame_id=gps_raw
    )


def dispatch(
    msg,
    session: zenoh.Session,
    realm: str,
    entity_id: str,
    base_source_id: str,
) -> int:
    """Run the appropriate mapper for ``msg`` and publish each output. Returns
    the number of envelopes published."""
    handler = MESSAGE_HANDLERS.get(msg.get_type())
    if handler is None:
        logger.debug("Unmapped MAVLink message: %s", msg.get_type())
        return 0

    ts = time.time_ns()
    published = 0
    try:
        for subject, suffix, envelope_bytes in handler(msg, ts):
            source_id = f"{base_source_id}{suffix}" if suffix else base_source_id
            pub = _get_or_create_publisher(
                session, realm, entity_id, subject, source_id
            )
            pub.put(envelope_bytes)
            published += 1
    except Exception:  # noqa: BLE001 — never let a single bad msg kill the loop
        logger.exception("Failed to dispatch %s", msg.get_type())
    return published


# ---------------------------------------------------------------------------
# pymavlink message_hooks: subscribe helper + dispatch hook
# ---------------------------------------------------------------------------
#
# Pymavlink fires `mav.message_hooks` for every parsed frame (see
# mavutil.mavfile.post_message). It iterates the list in place without
# copying, so register/deregister must be serialised against ourselves —
# the recv thread does not take this lock, it just iterates.
#
# Mid-iteration list mutation is a benign race: `list.append` from another
# thread shows up on the next iteration, and `list.remove` may cause one
# element to be skipped or yielded twice. Either outcome is tolerable —
# a missed-once telemetry frame is already the steady-state failure mode
# of the underlying transport.

_HOOK_LOCK = threading.Lock()


class _ReplySubscription:
    """Context-managed pymavlink message_hooks entry that fans matching
    frames into a bounded queue.

    Use via the :func:`subscribe` helper. The hook closure swallows
    every exception (predicate errors, queue overflow, anything) so a
    buggy waiter can never kill the recv loop.
    """

    def __init__(
        self,
        mav,
        *,
        types: Optional[Iterable[str]] = None,
        predicate: Optional[Callable[[Any], bool]] = None,
        maxsize: int = 64,
        name: str = "",
    ) -> None:
        self._mav = mav
        self._types = frozenset(types) if types is not None else None
        self._predicate = predicate
        self.queue: "queue.Queue[Any]" = queue.Queue(maxsize=maxsize)
        self._name = name or f"sub-{id(self):x}"
        self._installed = False
        self._dropped = 0

    def _hook(self, _mav_conn, msg) -> None:
        try:
            if self._types is not None and msg.get_type() not in self._types:
                return
            if self._predicate is not None and not self._predicate(msg):
                return
            self.queue.put_nowait(msg)
        except queue.Full:
            self._dropped += 1
            if self._dropped == 1 or self._dropped % 100 == 0:
                logger.warning(
                    "subscribe(%s): queue full, dropped %d frames",
                    self._name,
                    self._dropped,
                )
        except Exception:  # noqa: BLE001
            logger.exception("subscribe(%s): hook raised", self._name)

    def __enter__(self) -> "_ReplySubscription":
        with _HOOK_LOCK:
            self._mav.message_hooks.append(self._hook)
            self._installed = True
        return self

    def __exit__(self, *_exc) -> None:
        with _HOOK_LOCK:
            if self._installed:
                try:
                    self._mav.message_hooks.remove(self._hook)
                except ValueError:
                    pass
                self._installed = False

    def get(self, timeout: float) -> Any:
        """Block up to ``timeout`` seconds for the next matching frame.
        Raises :class:`queue.Empty` on timeout — same contract as
        :meth:`queue.Queue.get`."""
        return self.queue.get(timeout=timeout)


def subscribe(
    mav,
    *,
    types: Optional[Iterable[str]] = None,
    predicate: Optional[Callable[[Any], bool]] = None,
    maxsize: int = 64,
    name: str = "",
) -> _ReplySubscription:
    """Open a context-managed reply subscription on ``mav``.

    Matching frames (filtered first by ``types`` if set, then by
    ``predicate`` if set) land in ``sub.queue``; call ``sub.get(timeout)``
    to await one. The hook is removed on context exit even if the body
    raises."""
    return _ReplySubscription(
        mav, types=types, predicate=predicate, maxsize=maxsize, name=name
    )


def _run_recv_loop(
    mav, shutdown, recv_timeout: float, link_dead: list, is_tlog: bool = False
) -> None:
    """Drive ``mav.recv_match`` until shutdown. Runs on its own thread —
    every parsed frame fans out through ``mav.message_hooks`` to the
    dispatch hook (telemetry) and any active subscriptions (RPC waiters).

    Frames are pulled with ``recv_match(blocking=False)``: one ``recv()``
    syscall per call. The connector never hands pymavlink a *blocking*
    timeout, because pymavlink's blocking ``recv_match`` busy-spins on a
    dead TCP socket — ``select()`` reports a half-closed FD readable, so it
    re-polls (and re-prints "EOF on TCP socket") as fast as the CPU allows.
    The loop instead waits itself:

      - drained a frame    → re-drain immediately (more may be buffered);
      - link reported EOF  → short sleep; the main-thread watchdog owns
        the restart decision and trips on ``link_dead`` within ~1 s;
      - ``recv_match`` raised, or a drained ``tlog:`` replay (a regular
        file always selects readable) → short sleep, same reasoning;
      - live but quiet     → park in ``mav.select(recv_timeout)`` so an
        idle link costs no CPU and shutdown still wakes within
        ``recv_timeout``.

    Per-iteration errors are logged with rate-limiting; an exception that
    escapes the loop requests global shutdown so the main thread exits
    cleanly rather than blocking on ``shutdown.wait()`` against a dead
    recv thread."""
    recv_error_count = 0
    try:
        while not shutdown.is_requested():
            got_frame = False
            raised = False
            try:
                # Drain everything currently buffered in one pass.
                while not shutdown.is_requested():
                    if mav.recv_match(blocking=False) is None:
                        break
                    got_frame = True
            except Exception as exc:  # noqa: BLE001
                raised = True
                recv_error_count += 1
                if recv_error_count <= 5 or recv_error_count % 100 == 0:
                    logger.warning(
                        "pymavlink recv_match raised %s: %s (count=%d)",
                        type(exc).__name__,
                        exc,
                        recv_error_count,
                    )
            if got_frame:
                continue  # there may be more buffered — re-drain at once
            if raised or link_dead[0] or is_tlog:
                # A raised recv(), a TCP EOF, or a drained tlog file —
                # re-polling tightly would spin. Back off; the link-loss
                # watchdog (main thread) ends the process.
                time.sleep(0.1)
                continue
            # Live socket/serial, quiet right now: block until the
            # transport is readable or recv_timeout elapses.
            try:
                mav.select(recv_timeout)
            except Exception:  # noqa: BLE001
                time.sleep(min(recv_timeout, 0.1))
    except BaseException:  # noqa: BLE001 — keep shutdown propagation visible
        logger.exception("recv loop died; requesting shutdown")
        shutdown.request()
        raise


def _make_dispatch_hook(
    session: zenoh.Session,
    realm: str,
    entity_id: str,
    source_id: str,
    target_system: int,
    target_component: int,
    last_frame_at: Optional[list] = None,
):
    """Build the long-lived message hook that drives telemetry publishing.

    Folds the BAD_DATA / target-system / target-component filtering that
    used to live in the main loop into the hook itself, so the recv loop
    becomes a pure ``recv_match`` driver.

    ``last_frame_at`` is a one-element list whose [0] slot is refreshed to
    the current monotonic time on *every* parsed frame — BAD_DATA and
    wrong-target frames included, since they still prove the link is
    alive. The main thread reads it for the link-loss watchdog. A fresh
    list is created when the caller passes None (keeps the hook usable in
    isolation, e.g. tests)."""
    counter = [0]
    envelope_total = [0]
    envelope_at_last_log = [0]
    if last_frame_at is None:
        last_frame_at = [time.monotonic()]

    def _hook(_mav_conn, msg) -> None:
        last_frame_at[0] = time.monotonic()
        try:
            if msg.get_type() == "BAD_DATA":
                return
            src_sys = msg.get_srcSystem()
            if src_sys not in (0, target_system):
                return
            if target_component != 0 and msg.get_srcComponent() not in (
                0,
                target_component,
            ):
                return
            published = dispatch(msg, session, realm, entity_id, source_id)
            counter[0] += 1
            envelope_total[0] += published
            if counter[0] % 200 == 0:
                # Report the running envelope total plus the delta since
                # the last line — the previous "+N" only counted the
                # 200th message's envelopes, badly under-reporting output.
                logger.info(
                    "Processed %d MAVLink messages, published %d envelopes "
                    "(%d in the last 200; last=%s)",
                    counter[0],
                    envelope_total[0],
                    envelope_total[0] - envelope_at_last_log[0],
                    msg.get_type(),
                )
                envelope_at_last_log[0] = envelope_total[0]
        except Exception:  # noqa: BLE001
            logger.exception(
                "dispatch hook raised on %s",
                msg.get_type() if msg is not None else "<none>",
            )

    return _hook


# ---------------------------------------------------------------------------
# Outgoing HEARTBEAT
#
# Most autopilots (notably ArduPilot) expect ~1 Hz HEARTBEAT from any peer
# whose sysid is configured as SYSID_MYGCS — both for GCS-failsafe keep-alive
# and for "is this peer alive?" UI bookkeeping in QGC/MP. The connector sits
# in that role whenever its --source-system matches SYSID_MYGCS, so it has
# to heartbeat too. Scheduling goes through skarv.utilities.call_every —
# same pattern as the AIS connector's periodic Message 5 (see
# connectors/ais/bin/keelson2ais.py).
#
# MAV_TYPE selection is purely cosmetic (controls how QGC labels the peer
# in its vehicle tree). Failsafe + RC_OVERRIDE acceptance key on sysid, not
# MAV_TYPE — see comment on --heartbeat-mav-type.
# ---------------------------------------------------------------------------


_HEARTBEAT_MAV_TYPES: dict[str, int] = {
    "gcs": mavlink_dialect.MAV_TYPE_GCS,
    "onboard_controller": mavlink_dialect.MAV_TYPE_ONBOARD_CONTROLLER,
}


def _make_heartbeat_sender(mav, mav_type: int) -> Callable[[], None]:
    """Return a no-arg callable that emits one HEARTBEAT frame on call.

    Used by skarv.utilities.call_every. Exceptions are caught and logged so
    a transient send failure (e.g. closed UDP socket mid-shutdown) does
    not propagate up to skarv's periodic loop."""

    def _send() -> None:
        try:
            mav.mav.heartbeat_send(
                mav_type,
                mavlink_dialect.MAV_AUTOPILOT_INVALID,
                0,  # base_mode — irrelevant for GCS/companion senders
                0,  # custom_mode
                mavlink_dialect.MAV_STATE_ACTIVE,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Outgoing HEARTBEAT send failed")

    return _send


# ---------------------------------------------------------------------------
# CLI + main
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mavlink2keelson",
        description=(
            "Direct MAVLink (ArduPilot/PX4) -> Keelson uplink. "
            "Supersedes the keelson-connector-blueos + blueos-gateway chain "
            "for the telemetry path."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    add_common_arguments(parser)

    parser.add_argument("-r", "--realm", required=True, help="Keelson realm")
    parser.add_argument("-e", "--entity-id", required=True, help="Entity (vehicle) ID")
    parser.add_argument(
        "-s",
        "--source-id",
        required=True,
        help="Base source ID (some subjects are suffixed, e.g. '/gps_raw')",
    )

    parser.add_argument(
        "--frame-id",
        default="",
        help=(
            "Frame of the unsuffixed location_fix (GLOBAL_POSITION_INT, "
            "the EKF estimate at the body origin): a frame from the "
            "platform's frame_transforms. Empty = unknown."
        ),
    )
    parser.add_argument(
        "--gps-raw-frame-id",
        default="",
        help=(
            "Sensor frame of location_fix/<source-id>/gps_raw (GPS_RAW_INT, "
            "measured at the antenna): a child_frame_id from the platform's "
            "frame_transforms. Empty = unknown."
        ),
    )
    parser.add_argument(
        "--mavlink-url",
        required=True,
        help=(
            "pymavlink connection string, e.g. 'udpin:0.0.0.0:14550', "
            "'/dev/ttyUSB0', 'tlog:flight.tlog'"
        ),
    )
    parser.add_argument(
        "--baud",
        type=int,
        default=57600,
        help="Baud rate (only used for serial --mavlink-url)",
    )
    parser.add_argument(
        "--source-system",
        type=int,
        default=254,
        help="MAVLink source system ID for our outgoing messages (use a value "
        "different from any other GCS to avoid heartbeat collisions)",
    )
    parser.add_argument(
        "--source-component",
        type=int,
        default=mavlink_dialect.MAV_COMP_ID_ONBOARD_COMPUTER,
        help="MAVLink source component ID for our outgoing messages",
    )
    parser.add_argument(
        "--target-system",
        type=int,
        required=True,
        help="MAVLink target system ID to filter on (the vehicle)",
    )
    parser.add_argument(
        "--target-component",
        type=int,
        default=0,
        help="MAVLink target component ID to filter on (0 = any component)",
    )
    parser.add_argument(
        "--recv-timeout",
        type=float,
        default=1.0,
        help="Per-recv timeout in seconds (controls shutdown responsiveness)",
    )
    parser.add_argument(
        "--link-timeout",
        type=float,
        default=10.0,
        help="Seconds of total MAVLink silence after which the connector "
        "concludes the link is dead, logs an error, and exits non-zero so a "
        "process supervisor restarts it. 0 disables the watchdog. For a "
        "'tlog:' replay URL, a drained file trips this as a clean "
        "end-of-replay (exit 0).",
    )
    parser.add_argument(
        "--steering-channel",
        type=int,
        default=None,
        help="RC channel to drive with manual_control.steering. "
        "If omitted, read from the autopilot's RCMAP_ROLL on first run "
        "and cached in --config-file.",
    )
    parser.add_argument(
        "--throttle-channel",
        type=int,
        default=None,
        help="RC channel to drive with manual_control.throttle. "
        "If omitted, read from the autopilot's RCMAP_THROTTLE on first "
        "run and cached in --config-file.",
    )
    parser.add_argument(
        "--config-file",
        type=Path,
        default=None,
        help="Path to the per-vehicle channel-mapping cache. Defaults to "
        "~/.keelson/mavlink-{entity_id}.json. Delete the file to force "
        "re-detection. The fingerprint inside also triggers re-detection "
        "automatically when the autopilot's servo/RC mapping changes.",
    )
    parser.add_argument(
        "--injection-config",
        type=Path,
        default=None,
        help="Path to a YAML file declaring per-MAVLink-message injection "
        "mappings (see injection_config.py). Without this flag the "
        "connector runs telemetry + commands only; no sensor injection "
        "subscriptions are installed.",
    )
    parser.add_argument(
        "--control-config",
        type=Path,
        default=None,
        help="Path to a YAML control config (protocols/control_ownership.yaml): "
        "ranks, may_reset and control groups with per-axis on_stale, "
        "stale_after_s and slew. With it, only a group's owner may set the "
        "control mapping or call the group's procedures, and control is "
        "moved with control_ownership/v1. Without it, any caller may set the "
        "mapping (today's behaviour).",
    )
    parser.add_argument(
        "--strict-rates",
        action="store_true",
        help="Raise RuntimeError when an injection-mapping trigger subject's "
        "arrival rate falls below its floor or the producer goes silent. "
        "Forgiving mode (the default) just logs WARN — recommended in "
        "production since a single network hiccup would otherwise kill "
        "the connector. Strict mode is for CI / pre-deploy validation.",
    )
    parser.add_argument(
        "--heartbeat-interval",
        type=float,
        default=1.0,
        help="Seconds between outgoing MAVLink HEARTBEAT frames. 0 disables. "
        "ArduPilot's GCS failsafe (FS_GCS_ENABLE) watches the sender whose "
        "sysid matches SYSID_MYGCS — stopping the connector while it heartbeats "
        "from that sysid trips the failsafe. Auto-disabled for tlog: URLs.",
    )
    parser.add_argument(
        "--heartbeat-mav-type",
        choices=sorted(_HEARTBEAT_MAV_TYPES.keys()),
        default="gcs",
        help="MAV_TYPE declared in outgoing HEARTBEAT frames. Affects only how "
        "the connector is labelled in QGC/MP — does NOT gate RC override or "
        "failsafe behaviour (those key on --source-system vs SYSID_MYGCS).",
    )
    return parser


# ---------------------------------------------------------------------------
# Downlink: control-axis driving via per-axis subscriptions to existing
# TimestampedFloat subjects (joystick_* / wheel_position_pct /
# lever_position_pct for manual sources; guidance-produced setpoints for
# autonomous sources).
#
# Same architectural shape as the GPS_INPUT injection path: each axis is
# a separate subscription to an existing TimestampedFloat subject; samples
# land in a skarv vault under a synthetic per-axis key; an axis arrival
# fires a @skarv.trigger that assembles one MAVLink RC_CHANNELS_OVERRIDE
# from the latest known value of every mapped axis. The connector does
# not invent a new payload type for actuator setpoints.
# ---------------------------------------------------------------------------


# Axis names recognized by v1. ArduPilot Rover routes RC input via
# RCMAP_ROLL / RCMAP_THROTTLE; the connector autodetects those channel
# numbers at startup (see _resolve_channels) and stores them on args as
# steering_channel / throttle_channel. The map below ties an axis name to
# the args attribute that holds its resolved channel number.
RECOGNISED_AXES: dict[str, str] = {
    "steering": "steering_channel",
    "throttle": "throttle_channel",
}


def _scale_axis_value(raw_pct: float, *, unipolar: bool, invert: bool) -> float:
    """Map a TimestampedFloat value (in percent) to a unitless [-1, 1]
    deflection for RC override PWM.

    Bipolar (default): raw range [-100, 100] -> [-1.0, 1.0]; raw=0 -> neutral.
    Unipolar (e.g. trigger): raw range [0, 100] -> [0.0, 1.0]; raw=0 -> neutral,
        raw=100 -> full forward. Reverse is unreachable on a unipolar source.
    """
    if unipolar:
        v = max(0.0, min(100.0, raw_pct)) / 100.0
    else:
        v = max(-100.0, min(100.0, raw_pct)) / 100.0
    if invert:
        v = -v
    return v


def _pwm_from_unit(v: float) -> int:
    """[-1, 1] deflection -> RC PWM us, centered 1500 ±500."""
    return int(round(1500 + max(-1.0, min(1.0, v)) * 500))


@dataclass
class _AxisRuntime:
    """Per-axis state held by ControlAxisState. The synthetic skarv key
    is the axis name (e.g. "steering"); samples land there from the
    subscriber callback installed by set_mapping()."""

    name: str
    config: ControlAxis
    subscriber: Any  # zenoh.Subscriber
    last_value: Optional[float] = None
    last_received_at: float = 0.0


# Default dead-man window applied when ControlAxisMapping.max_axis_age_s
# is 0 (= unset proto3 default). Documented in the proto comment. The
# contract is "upstreams publish at >=10 Hz continuously", so 1.0 s gives
# ~10x jitter headroom and stays well under ArduPilot's RC_OVERRIDE_TIME
# (~3 s).
_DEFAULT_MAX_AXIS_AGE_S: float = 1.0

# Emission period with a control config: a fixed-rate emitter applies each
# axis's on_stale and slew limit, instead of emitting per sample.
_EMIT_PERIOD_S: float = 0.1


class ControlAxisState:
    """Owns the live per-axis subscriber set + emits MAVLink
    RC_CHANNELS_OVERRIDE on each axis arrival.

    No axes are subscribed at startup. The set is installed by the
    VehicleControl.set_control_mapping RPC; calling it again
    atomically replaces the active set. There is no CLI default — the
    operator must explicitly wire the mapping, so the connector boots
    undrivable by default.

    Emission is strictly sample-driven: one MAVLink RC_CHANNELS_OVERRIDE
    per arriving Zenoh sample. Publishers feeding the mapped axes are
    contractually required to publish continuously (>=10 Hz) while the
    operator holds the override — see the proto comment on
    ControlAxisMapping. Silence on the Zenoh wire is the stop signal.
    The dead-man (max_axis_age_s) catches the case where samples are
    arriving on some axes but not others (= upstream malfunction).
    """

    def __init__(
        self,
        session: "zenoh.Session",
        args: argparse.Namespace,
        mav,
    ) -> None:
        self._session = session
        self._args = args
        self._mav = mav
        self._axes: dict[str, _AxisRuntime] = {}
        self._min_interval_s: float = 0.0
        self._max_axis_age_s: float = 0.0
        self._last_emit_at: float = 0.0
        # Tracks whether emission is currently flowing. Flips on the
        # engage / disengage state transitions so the operator gets one
        # log line per transition instead of per skipped sample.
        self._emitting: bool = False
        self._lock = threading.Lock()
        # Output gate: while it returns True nothing is emitted, whatever
        # mapping is installed. Wired to the emergency stop latch, so a
        # mapping installed by a call that raced a STOP drives nothing.
        self.blocked: Callable[[], bool] = lambda: False
        # Control ownership (--control-config). None: today's behaviour,
        # sample-driven emission with the caller's dead-man. Set: exact
        # streams only, and the emitter thread applies on_stale and slew.
        self.ownership = None
        # Per-axis output in [-1, 1] as last sent, for the slew limit.
        self._outputs: dict[str, float] = {}
        self._released: bool = True
        self._emit_last: float = 0.0
        self._emitter: Optional[threading.Thread] = None
        self._emitter_stop = threading.Event()

    def set_mapping(self, mapping: ControlAxisMapping) -> None:
        """Replace the active mapping atomically. Validates axis names
        and channel availability; raises ValueError on unknown axes."""
        # Validate up-front so partial-apply isn't possible.
        if self.ownership is not None:
            # A control config requires one exact stream per axis.
            check_exact_mapping(mapping)
        for axis_name, axis_cfg in mapping.axes.items():
            if not axis_cfg.subject:
                raise ValueError(f"axis {axis_name!r} has empty subject")
            if axis_name not in RECOGNISED_AXES:
                raise ValueError(
                    f"unknown axis {axis_name!r}; recognised: {sorted(RECOGNISED_AXES)}"
                )
            channel_attr = RECOGNISED_AXES[axis_name]
            if getattr(self._args, channel_attr, None) is None:
                raise ValueError(
                    f"axis {axis_name!r} requires the {channel_attr} arg "
                    f"to be resolved (channel autodetect didn't run?)"
                )

        # Declare the new subscribers first, then swap the set in one step
        # under the lock and undeclare the old ones: the emitter never sees
        # a half-installed set, and a sample still queued for an old
        # subscriber is dropped by _on_sample (bound to its runtime).
        new_axes: dict[str, _AxisRuntime] = {}
        try:
            for axis_name, axis_cfg in mapping.axes.items():
                entity_id = axis_cfg.entity_id or self._args.entity_id
                subject = axis_cfg.subject
                source_id = axis_cfg.source_id or "**"
                key = keelson.construct_pubsub_key(
                    self._args.realm,
                    entity_id,
                    subject,
                    source_id,
                )
                logger.info(
                    "control axis %s: subscribing to %s " "(unipolar=%s invert=%s)",
                    axis_name,
                    key,
                    axis_cfg.unipolar,
                    axis_cfg.invert,
                )
                runtime = _AxisRuntime(
                    name=axis_name,
                    config=ControlAxis(
                        entity_id=entity_id,
                        subject=subject,
                        source_id=source_id,
                        unipolar=axis_cfg.unipolar,
                        invert=axis_cfg.invert,
                    ),
                    subscriber=None,
                )
                runtime.subscriber = self._session.declare_subscriber(
                    key,
                    lambda sample, _rt=runtime: self._on_sample(_rt, sample),
                )
                new_axes[axis_name] = runtime
        except Exception:
            self._undeclare(new_axes.values())
            raise

        with self._lock:
            old_axes = list(self._axes.values())
            self._axes = new_axes
            self._min_interval_s = mapping.min_interval_s
            # proto3 0 = "unset" — substitute the connector default. There
            # is no way to express "no dead-man" by design; see the proto
            # comment.
            self._max_axis_age_s = (
                mapping.max_axis_age_s
                if mapping.max_axis_age_s > 0
                else _DEFAULT_MAX_AXIS_AGE_S
            )
            if self.ownership is not None and (
                mapping.max_axis_age_s > 0 or mapping.min_interval_s > 0
            ):
                logger.info(
                    "max_axis_age_s=%.2f and min_interval_s=%.2f ignored: the "
                    "control config's stale_after_s and the fixed-rate emitter "
                    "apply",
                    mapping.max_axis_age_s,
                    mapping.min_interval_s,
                )
            self._last_emit_at = 0.0
            self._emitting = False
        self._undeclare(old_axes)

    @staticmethod
    def _undeclare(runtimes) -> None:
        for axis in runtimes:
            if axis.subscriber is None:
                continue
            try:
                axis.subscriber.undeclare()
            except Exception:  # noqa: BLE001
                logger.exception("Failed to undeclare axis %s subscriber", axis.name)

    def get_mapping(self) -> ControlAxisMapping:
        # max_axis_age_s reflects the *effective* dead-man window — if
        # the caller set 0 to mean "default", the substituted 1.0 surfaces
        # here so the operator can see what's actually gating emission.
        with self._lock:
            axes = {name: axis.config for name, axis in self._axes.items()}
            if self.ownership is not None:
                # Neither applies under a control config: report them unset.
                return ControlAxisMapping(axes=axes)
            return ControlAxisMapping(
                axes=axes,
                min_interval_s=self._min_interval_s,
                max_axis_age_s=self._max_axis_age_s,
            )

    def close(self) -> None:
        self._emitter_stop.set()
        if self._emitter is not None:
            self._emitter.join(timeout=2.0)
        self.set_mapping(ControlAxisMapping())

    # -- with a control config ---------------------------------------------

    def start_emitter(self) -> None:
        """Start the fixed-rate emitter (control config only)."""
        self._emit_last = time.monotonic()
        self._emitter = threading.Thread(
            target=self._emit_loop, name="control-axis-emitter", daemon=True
        )
        self._emitter.start()

    def _emit_loop(self) -> None:
        while not self._emitter_stop.wait(_EMIT_PERIOD_S):
            try:
                self.emit_tick()
            except Exception:  # noqa: BLE001
                logger.exception("control axis emitter failed")

    def emit_tick(self, now: Optional[float] = None) -> None:
        """One RC_CHANNELS_OVERRIDE from the ownership's view of each axis:
        live follows its stream, stale applies on_stale (hold the last
        output, or neutral), unconnected releases the channel. Every change
        of output is slew-limited. Nothing is sent while blocked."""
        ownership = self.ownership
        now = time.monotonic() if now is None else now
        dt = max(0.0, now - self._emit_last)
        self._emit_last = now
        if self.blocked():
            self._outputs.clear()
            self._released = True
            return
        Input = ControlOwnershipState.Axis.Input
        OnStale = ControlOwnershipState.Axis.OnStale
        channels = [0] * 8
        driving = False
        with self._lock:
            for name in RECOGNISED_AXES:
                group = ownership.config.group_of_axis(name)
                if group is None:
                    continue
                axis_cfg = group.axes[name]
                state = ownership.axis_input(name, now)
                runtime = self._axes.get(name)
                if state == Input.INPUT_NONE:
                    self._outputs.pop(name, None)
                    continue
                previous = self._outputs.get(name, 0.0)
                if runtime is None:
                    # Being swapped out: release the channel, keep the slew
                    # memory in case it comes back.
                    continue
                if state == Input.INPUT_LIVE and runtime.last_value is not None:
                    target = _scale_axis_value(
                        runtime.last_value,
                        unipolar=runtime.config.unipolar,
                        invert=runtime.config.invert,
                    )
                elif state == Input.INPUT_LIVE or (
                    axis_cfg.on_stale == OnStale.ON_STALE_HOLD
                ):
                    # Live with no sample yet (a fresh connection): hold until
                    # the first one, so a handover has no gap.
                    target = previous
                else:
                    target = 0.0
                if axis_cfg.slew_pct_per_s is not None:
                    step = axis_cfg.slew_pct_per_s / 100.0 * dt
                    target = previous + max(-step, min(step, target - previous))
                self._outputs[name] = target
                channel = getattr(self._args, RECOGNISED_AXES[name], None)
                if channel is not None and 1 <= channel <= 8:
                    channels[channel - 1] = _pwm_from_unit(target)
                    driving = True
        if not driving:
            if self._released:
                return
            # One frame of zeros hands every channel back at once, rather
            # than waiting for the autopilot's override timeout.
            self._released = True
        else:
            self._released = False
        self._send_override(channels)

    def _send_override(self, channels: list[int]) -> None:
        try:
            self._mav.mav.rc_channels_override_send(
                self._args.target_system,
                0,  # target component (0 = any)
                *channels,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to send RC_CHANNELS_OVERRIDE")

    def _on_sample(self, runtime: "_AxisRuntime", sample: "zenoh.Sample") -> None:
        axis_name = runtime.name
        try:
            _, _, payload_bytes = keelson.uncover(bytes(sample.payload.to_bytes()))
            msg = TimestampedFloat()
            msg.ParseFromString(payload_bytes)
        except Exception:  # noqa: BLE001
            logger.exception("Failed to decode axis %s envelope", axis_name)
            return

        now = time.time()
        with self._lock:
            axis = self._axes.get(axis_name)
            if axis is not runtime:
                # A sample still queued for a subscriber already swapped out.
                return
            axis.last_value = float(msg.value)
            axis.last_received_at = now
            if self.ownership is not None:
                # The emitter sends; a sample only refreshes the axis.
                self.ownership.sample(axis_name)
                return
            if self.blocked():
                return
            # Throttle gate.
            if (
                self._min_interval_s > 0.0
                and (now - self._last_emit_at) < self._min_interval_s
            ):
                return
            # Dead-man: any axis with no sample yet, or with its last
            # sample older than the gate, blocks emission entirely. This
            # is the safety contract — partial freshness means an upstream
            # is misbehaving, so we fail closed rather than release one
            # channel and keep driving the other.
            stale_reason: Optional[str] = None
            for a in self._axes.values():
                if a.last_received_at == 0.0:
                    stale_reason = f"axis {a.name} has not yet published"
                    break
                age = now - a.last_received_at
                if age > self._max_axis_age_s:
                    stale_reason = (
                        f"axis {a.name} stale by {age:.2f}s "
                        f"(limit {self._max_axis_age_s:.2f}s)"
                    )
                    break
            if stale_reason is not None:
                # Log the disengage edge only — sample-driven, so this
                # path runs once per arriving sample on a fresh axis and
                # would otherwise spam the log.
                if self._emitting:
                    logger.warning(
                        "control disengaged: %s; RC_CHANNELS_OVERRIDE "
                        "emission stopped",
                        stale_reason,
                    )
                    self._emitting = False
                return
            if not self._emitting:
                logger.info(
                    "control engaged: emitting RC_CHANNELS_OVERRIDE "
                    "(axes=%s, dead-man=%.2fs)",
                    sorted(self._axes.keys()),
                    self._max_axis_age_s,
                )
                self._emitting = True
            # Snapshot the channel values while holding the lock so we
            # don't race with a concurrent set_mapping(). MAVLink send
            # happens outside the lock.
            channels = self._compute_channels_locked()
            self._last_emit_at = now

        try:
            self._mav.mav.rc_channels_override_send(
                self._args.target_system,
                0,  # target component (0 = any)
                channels[0],
                channels[1],
                channels[2],
                channels[3],
                channels[4],
                channels[5],
                channels[6],
                channels[7],
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to send RC_CHANNELS_OVERRIDE")

    def _compute_channels_locked(self) -> list[int]:
        """Build the 8-channel RC override array. Mapped axes contribute
        their scaled-and-PWMed value; unmapped channels stay at 0 (=
        "release the override, use whatever the physical RC has")."""
        channels = [0] * 8
        for axis in self._axes.values():
            if axis.last_value is None:
                continue
            unit = _scale_axis_value(
                axis.last_value,
                unipolar=axis.config.unipolar,
                invert=axis.config.invert,
            )
            channel_attr = RECOGNISED_AXES[axis.name]
            channel = getattr(self._args, channel_attr)
            if 1 <= channel <= 8:
                channels[channel - 1] = _pwm_from_unit(unit)
        return channels


# ---------------------------------------------------------------------------
# Downlink: cmd_arm + cmd_set_mode
# ---------------------------------------------------------------------------


# MAV_CMD_COMPONENT_ARM_DISARM param2 "force" magic value. 21196 is the
# documented MAVLink/ArduPilot magic that bypasses arming/disarming safety
# checks. Used only by emergency_stop on vehicle classes that lack flight
# termination — never by the regular arm RPC.
_ARM_DISARM_FORCE_MAGIC = 21196


def _send_arm_disarm(
    mav,
    target_system: int,
    target_component: int,
    arm: bool,
    force: bool = False,
) -> None:
    """Send a MAV_CMD_COMPONENT_ARM_DISARM via COMMAND_LONG.

    For the regular arm/disarm path ``force`` is False and param2 stays 0
    — arming-check bypass should be configured on the autopilot rather
    than forced via a kill-switch from the GCS. ``force=True`` sets the
    21196 magic value so the command bypasses checks; this is reserved
    for emergency_stop, where forcing the disarm is the whole point.
    """
    param2 = float(_ARM_DISARM_FORCE_MAGIC) if force else 0.0
    mav.mav.command_long_send(
        target_system,
        _autopilot_component(target_component),
        mavlink_dialect.MAV_CMD_COMPONENT_ARM_DISARM,
        0,
        1.0 if arm else 0.0,
        param2,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    )


def _send_set_mode(mav, target_system: int, mode_name: str) -> bool:
    """Look the mode name up in pymavlink's vehicle-aware mapping (populated
    from received HEARTBEATs) and send a SET_MODE. Returns True on send."""
    mode_map = mav.mode_mapping() or {}
    mode_id = mode_map.get(mode_name.upper())
    if mode_id is None:
        logger.error(
            "Unknown mode %r; known modes for this vehicle: %s",
            mode_name,
            sorted(mode_map.keys()),
        )
        return False
    mav.mav.set_mode_send(
        target_system,
        mavlink_dialect.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
        mode_id,
    )
    return True


def open_mavlink(url: str, source_system: int, source_component: int, baud: int):
    """Wrap ``mavutil.mavlink_connection`` so the caller doesn't have to know
    pymavlink's URL conventions.

    Recognized URL forms:
        ``udpin:HOST:PORT`` / ``udpout:HOST:PORT`` / ``tcp:HOST:PORT`` —
            passed through to pymavlink unchanged.
        ``tlog:PATH`` — convenience prefix; ``tlog:`` is stripped and the
            file path is passed to pymavlink which auto-detects the format.
        ``PATH`` (no scheme) — treated as a serial port; ``baud`` is passed.
    """
    logger.info("Opening MAVLink connection: %s", url)
    kwargs = {
        "source_system": source_system,
        "source_component": source_component,
    }
    if url.startswith("tlog:"):
        url = url.removeprefix("tlog:")
    elif not (
        url.startswith("udp") or url.startswith("tcp") or url.startswith("mcap:")
    ):
        # Bare path → serial port.
        kwargs["baud"] = baud
    return mavutil.mavlink_connection(url, **kwargs)


class _LockingMavProxy:
    """Wraps pymavlink's MAVLink message-builder (``mav.mav``) so concurrent
    threads can call ``*_send`` methods without corrupting pymavlink's
    internal sequence/CRC state.

    The connector sends from at least two threads:
      - the main loop (RPC handlers, injection, channel autodetect),
      - the manual-control axis subscriber callbacks (one per Zenoh
        subscriber, running on Zenoh's IO threads).

    pymavlink does not document concurrent-send safety, so we serialise
    every ``*_send`` call behind one shared lock. Non-send attributes
    (parsers, dialect tables, etc.) pass through unchanged so internal
    pymavlink machinery is unaffected.
    """

    def __init__(self, inner, lock: threading.Lock) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_lock", lock)

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name.endswith("_send") and callable(attr):
            lock = self._lock

            def _locked(*args, **kwargs):
                with lock:
                    return attr(*args, **kwargs)

            return _locked
        return attr

    def __setattr__(self, name, value):
        setattr(self._inner, name, value)


def _install_send_lock(mav) -> threading.Lock:
    """Replace ``mav.mav`` with a locking proxy. Returns the lock so callers
    can use it for other shared state if needed."""
    lock = threading.Lock()
    mav.mav = _LockingMavProxy(mav.mav, lock)
    return lock


def _install_transport_eof_guard(mav) -> list:
    """Tame a TCP transport's end-of-stream handling. Returns a one-element
    ``[bool]`` link-dead flag.

    pymavlink's ``mavtcp`` prints "EOF on TCP socket" straight to stdout on
    *every* ``recv()`` against a half-closed socket — and its blocking
    ``recv_match`` re-polls that socket as fast as the CPU allows
    (``select()`` reports a half-closed FD readable), so a single dropped
    link buries the log under ~10^5 lines/second until a supervised
    restart. Trial feedback measured ~929k lines per disconnect.

    This replaces ``handle_eof`` / ``handle_disconnect`` on the connection
    so a dropped link instead latches a flag (and logs exactly once). The
    recv loop reads the flag to back off rather than busy-poll; the
    main-thread watchdog reads it to exit non-zero immediately instead of
    waiting out ``--link-timeout``.

    EOF is a TCP concept — UDP / serial / tlog transports have no such
    handlers, so the flag simply stays False for them and the
    silence-based link-loss watchdog still covers a dead link.

    pymavlink's originals also call ``reconnect()``, but that is a no-op
    unless ``autoreconnect`` is set (it is not — the connector relies on
    supervised restart, not in-process reconnect), so dropping it is safe.
    """
    link_dead = [False]
    has_eof = hasattr(mav, "handle_eof")
    has_disconnect = hasattr(mav, "handle_disconnect")
    if not (has_eof or has_disconnect):
        return link_dead

    logged = [False]

    def _latch(reason: str) -> None:
        link_dead[0] = True
        if not logged[0]:
            logged[0] = True
            logger.error(
                "MAVLink TCP transport %s — link lost; the connector will "
                "exit non-zero for a process supervisor to restart it",
                reason,
            )

    if has_eof:
        mav.handle_eof = lambda: _latch("reported EOF")
    if has_disconnect:
        mav.handle_disconnect = lambda: _latch("was reset or closed by peer")
    return link_dead


# ---------------------------------------------------------------------------
# First-run autopilot introspection: read RC/servo mapping from the vehicle,
# cache it under ~/.keelson, re-detect when the autopilot configuration changes.
# ---------------------------------------------------------------------------

# The fingerprint exists to detect operator-visible wiring changes between
# boots (e.g. someone changed RCMAP_ROLL in Mission Planner) and surface
# them via the "fingerprint changed; re-detecting" log line. Only params
# that genuinely affect the steering/throttle channel decision belong here
# — adding more just generates false "wiring changed" alarms when a
# transient PARAM_VALUE drops on a lossy link.
#
# RCMAP_PITCH and RCMAP_YAW are not consulted by the v1 steering/throttle
# logic; SERVO*_FUNCTION wiring is a layer below the RC-channel decision
# this cache records. Both were previously hashed but contributed only
# spurious cache invalidations on flaky serial.
_FINGERPRINT_PARAMS = (
    "FRAME_CLASS",
    "FRAME_TYPE",
    "RCMAP_ROLL",
    "RCMAP_THROTTLE",
)


def _read_params(
    mav,
    target_system: int,
    target_component: int,
    names: Iterable[str],
    timeout: float = 10.0,
) -> dict[str, float]:
    """Request each named param and collect responses. Returns only the params
    the autopilot actually answered for — caller decides how strict to be
    about missing values.

    MAVLink PARAM_REQUEST_READ/PARAM_VALUE is best-effort: under serial / UDP
    contention, individual responses are occasionally dropped, so we re-send
    requests for still-missing params every 2 s until ``timeout``.
    """
    pending = set(names)
    results: dict[str, float] = {}
    deadline = time.time() + timeout
    next_request = 0.0  # force immediate first send
    with subscribe(mav, types=("PARAM_VALUE",), name="read_params", maxsize=256) as sub:
        while time.time() < deadline and pending:
            if time.time() >= next_request:
                for name in pending:
                    mav.mav.param_request_read_send(
                        target_system,
                        target_component,
                        name.encode(),
                        -1,
                    )
                next_request = time.time() + 2.0
            try:
                msg = sub.get(timeout=0.5)
            except queue.Empty:
                continue
            pname = msg.param_id
            if isinstance(pname, bytes):
                pname = pname.decode("utf-8", "replace")
            pname = pname.rstrip("\x00")
            if pname in pending:
                results[pname] = float(msg.param_value)
                pending.discard(pname)
    return results


def _compute_fingerprint(params: dict[str, float]) -> str:
    """Stable sha256 over the params, sorted, so the same wiring always hashes
    to the same string regardless of param-arrival order."""
    payload = json.dumps(
        {k: params[k] for k in sorted(params)},
        separators=(",", ":"),
        sort_keys=True,
    )
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def _default_config_path(entity_id: str) -> Path:
    safe = entity_id.replace("/", "_")
    # KEELSON_STATE_DIR lets containers point the channel cache at a
    # mounted volume instead of /root/.keelson (which disappears with the
    # container). Falls back to ~/.keelson for bare-metal use.
    base = os.environ.get("KEELSON_STATE_DIR")
    if base:
        return Path(base) / f"mavlink-{safe}.json"
    return Path.home() / ".keelson" / f"mavlink-{safe}.json"


def _resolve_channels(mav, args: argparse.Namespace) -> tuple[int, int]:
    """Decide (steering_channel, throttle_channel). Precedence per-axis:
       1. CLI flag if explicitly set (not None)
       2. cached value at args.config_file, if the fingerprint still matches
       3. live detection (RCMAP_ROLL / RCMAP_THROTTLE), which is then cached

    Both axes are resolved together so we only do one param round-trip even
    when only one needs detecting.
    """
    cli_steering = args.steering_channel
    cli_throttle = args.throttle_channel
    if cli_steering is not None and cli_throttle is not None:
        logger.info(
            "Using CLI channel mapping: steering=RC%d throttle=RC%d",
            cli_steering,
            cli_throttle,
        )
        return cli_steering, cli_throttle

    # tlog replay has no live autopilot to answer PARAM_REQUEST_READ; fall
    # back to ArduPilot's stock channel mapping (RC1=steering, RC3=throttle).
    if args.mavlink_url.startswith("tlog:"):
        steering = cli_steering if cli_steering is not None else 1
        throttle = cli_throttle if cli_throttle is not None else 3
        logger.info(
            "tlog replay: skipping autodetect, using defaults steering=RC%d throttle=RC%d",
            steering,
            throttle,
        )
        return steering, throttle

    config_path = args.config_file or _default_config_path(args.entity_id)

    # Always read live params: we need them both to detect (when missing
    # from cache) and to fingerprint (to validate the cache). One round-trip.
    target_component = args.target_component or 1  # ArduPilot autopilot
    logger.info(
        "Reading autopilot params for channel mapping (target=%d/%d)...",
        args.target_system,
        target_component,
    )
    params = _read_params(
        mav,
        args.target_system,
        target_component,
        _FINGERPRINT_PARAMS,
    )
    # The two RCMAP_* params are *required* — without them we can't make a
    # channel decision. The 2 fingerprint companions (FRAME_*) are best-effort:
    # if they drop, the fingerprint just hashes over a smaller set and the
    # next boot may report a benign "wiring changed" log.
    #
    # On lossy serial the first 10 s budget may not be enough for the required
    # params alone; retry just those with a longer extension before giving up.
    required = ("RCMAP_ROLL", "RCMAP_THROTTLE")
    still_missing_required = [p for p in required if p not in params]
    if still_missing_required:
        logger.warning(
            "Required params %s missing after initial read; retrying with "
            "extended timeout",
            still_missing_required,
        )
        extra = _read_params(
            mav,
            args.target_system,
            target_component,
            still_missing_required,
            timeout=20.0,
        )
        params.update(extra)

    missing = [p for p in _FINGERPRINT_PARAMS if p not in params]
    if "RCMAP_ROLL" not in params or "RCMAP_THROTTLE" not in params:
        raise RuntimeError(
            "Channel auto-detect failed: autopilot did not return "
            f"RCMAP_ROLL/RCMAP_THROTTLE (missing: {missing}). "
            "Pass --steering-channel and --throttle-channel explicitly."
        )

    fingerprint = _compute_fingerprint(params)

    if config_path.exists():
        try:
            cached = json.loads(config_path.read_text())
        except (OSError, ValueError) as exc:
            logger.warning("Could not read %s (%s); re-detecting", config_path, exc)
            cached = None
        if cached and cached.get("fingerprint") == fingerprint:
            steering = int(cached["config"]["steering_channel"])
            throttle = int(cached["config"]["throttle_channel"])
            logger.info(
                "Loaded channel mapping from %s (fingerprint matches): "
                "steering=RC%d throttle=RC%d",
                config_path,
                steering,
                throttle,
            )
            return (
                cli_steering if cli_steering is not None else steering,
                cli_throttle if cli_throttle is not None else throttle,
            )
        if cached:
            logger.info(
                "Autopilot fingerprint changed since %s was written; re-detecting",
                config_path,
            )

    detected_steering = int(params["RCMAP_ROLL"])
    detected_throttle = int(params["RCMAP_THROTTLE"])
    payload = {
        "entity_id": args.entity_id,
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "fingerprint": fingerprint,
        "config": {
            "steering_channel": detected_steering,
            "throttle_channel": detected_throttle,
        },
        "autopilot_params": {k: params[k] for k in sorted(params)},
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(payload, indent=2) + "\n")
    logger.info(
        "Detected channel mapping (steering=RC%d throttle=RC%d), wrote %s",
        detected_steering,
        detected_throttle,
        config_path,
    )
    return (
        cli_steering if cli_steering is not None else detected_steering,
        cli_throttle if cli_throttle is not None else detected_throttle,
    )


def _warn_on_gcs_sysid_mismatch(mav, args: argparse.Namespace) -> None:
    """Best-effort startup check: warn loudly if ``--source-system`` does
    not match the autopilot's ``SYSID_MYGCS``.

    ArduPilot only honours GCS-authority messages — most importantly
    ``RC_CHANNELS_OVERRIDE``, which drives ``manual_control`` — from the
    system id configured in ``SYSID_MYGCS`` (default 255). When
    ``--source-system`` differs, the autopilot *silently drops* the
    connector's overrides: ``manual_control`` looks fully wired up but the
    vehicle never moves. A loud startup warning turns that silent failure
    into a one-line fix.

    Best-effort by design: ``tlog:`` replay has no live autopilot, and PX4
    has no ``SYSID_MYGCS`` param — both simply skip the check. A
    ``PARAM_VALUE`` dropped on a lossy link lands in the same skip path."""
    if args.mavlink_url.startswith("tlog:"):
        return
    target_component = args.target_component or 1  # ArduPilot autopilot
    params = _read_params(
        mav,
        args.target_system,
        target_component,
        ("SYSID_MYGCS",),
        timeout=5.0,
    )
    if "SYSID_MYGCS" not in params:
        logger.info(
            "Autopilot did not report SYSID_MYGCS — skipping the "
            "manual-control authority check (expected on PX4, or a "
            "dropped PARAM_VALUE on a lossy link)"
        )
        return
    sysid_mygcs = int(params["SYSID_MYGCS"])
    if sysid_mygcs == args.source_system:
        logger.info(
            "--source-system %d matches the autopilot's SYSID_MYGCS — "
            "manual_control RC overrides will be accepted",
            args.source_system,
        )
        return
    logger.warning(
        "--source-system %d does NOT match the autopilot's SYSID_MYGCS %d: "
        "ArduPilot will SILENTLY DROP this connector's RC_CHANNELS_OVERRIDE, "
        "so control axes will appear wired up but have no effect. Restart "
        "with --source-system %d (or set SYSID_MYGCS=%d on the autopilot) to "
        "enable control-axis driving.",
        args.source_system,
        sysid_mygcs,
        sysid_mygcs,
        args.source_system,
    )


# ---------------------------------------------------------------------------
# Wire-level MAVLink helpers shared by the RPC handlers below.
# ---------------------------------------------------------------------------


def _autopilot_component(target_component: int) -> int:
    """ArduPilot's autopilot is component 1. When the user didn't filter
    on a specific component (target_component=0 = any), commands still need
    a real component id."""
    return target_component if target_component != 0 else 1


def _timestamp_to_usec(ts) -> int:
    """google.protobuf.Timestamp -> microseconds since UNIX epoch. Falls back
    to wall-clock if the field is unset."""
    if not ts.seconds and not ts.nanos:
        return int(time.time() * 1_000_000)
    return ts.seconds * 1_000_000 + ts.nanos // 1000


def _timestamp_to_boot_ms(ts) -> int:
    """Low-precision boot-ms-style stamp for MAVLink fields that want
    monotonic milliseconds. We pass low 32 bits of wall ms; autopilots only
    use this for ordering."""
    if not ts.seconds and not ts.nanos:
        return int(time.time() * 1000) & 0xFFFFFFFF
    return (ts.seconds * 1000 + ts.nanos // 1_000_000) & 0xFFFFFFFF


def _send_command_long(
    mav, target_system: int, target_component: int, command: int, *params: float
) -> None:
    padded = list(params) + [0.0] * (7 - len(params))
    mav.mav.command_long_send(
        target_system,
        _autopilot_component(target_component),
        command,
        0,  # confirmation
        padded[0],
        padded[1],
        padded[2],
        padded[3],
        padded[4],
        padded[5],
        padded[6],
    )


# MAV_RESULT (the result field on COMMAND_ACK) -> CommandResult. Values
# 0..7 are normalized; anything outside this set falls through to FAILED
# and the raw code is preserved by the caller in raw_autopilot_result.
_MAV_RESULT_TO_COMMAND_RESULT: dict[int, int] = {
    0: CommandResult.COMMAND_RESULT_ACCEPTED,
    1: CommandResult.COMMAND_RESULT_TEMPORARILY_REJECTED,
    2: CommandResult.COMMAND_RESULT_DENIED,
    3: CommandResult.COMMAND_RESULT_UNSUPPORTED,
    4: CommandResult.COMMAND_RESULT_FAILED,
    5: CommandResult.COMMAND_RESULT_IN_PROGRESS,
    6: CommandResult.COMMAND_RESULT_CANCELLED,
}


# MAV_MISSION_RESULT (MISSION_ACK.type) -> CommandResult. The mission
# protocol's failure codes don't map 1:1 to MAV_RESULT (NO_SPACE,
# INVALID_PARAM*, INVALID_SEQUENCE etc. have no MAV_RESULT analogue);
# we fold them into FAILED / DENIED and rely on raw_autopilot_result for
# disambiguation. Note 0 = MAV_MISSION_ACCEPTED.
_MISSION_RESULT_TO_COMMAND_RESULT: dict[int, int] = {
    0: CommandResult.COMMAND_RESULT_ACCEPTED,
    1: CommandResult.COMMAND_RESULT_FAILED,  # ERROR (generic)
    2: CommandResult.COMMAND_RESULT_UNSUPPORTED,  # UNSUPPORTED_FRAME
    3: CommandResult.COMMAND_RESULT_UNSUPPORTED,  # UNSUPPORTED
    4: CommandResult.COMMAND_RESULT_FAILED,  # NO_SPACE
    5: CommandResult.COMMAND_RESULT_DENIED,  # INVALID
    6: CommandResult.COMMAND_RESULT_DENIED,  # INVALID_PARAM1
    7: CommandResult.COMMAND_RESULT_DENIED,  # INVALID_PARAM2
    8: CommandResult.COMMAND_RESULT_DENIED,  # INVALID_PARAM3
    9: CommandResult.COMMAND_RESULT_DENIED,  # INVALID_PARAM4
    10: CommandResult.COMMAND_RESULT_DENIED,  # INVALID_PARAM5_X
    11: CommandResult.COMMAND_RESULT_DENIED,  # INVALID_PARAM6_Y
    12: CommandResult.COMMAND_RESULT_DENIED,  # INVALID_SEQUENCE
    13: CommandResult.COMMAND_RESULT_DENIED,  # DENIED
    14: CommandResult.COMMAND_RESULT_FAILED,  # OPERATION_CANCELLED
    15: CommandResult.COMMAND_RESULT_CANCELLED,  # CANCELLED
}


def _command_result_from_mav_result(mav_result: int) -> int:
    return _MAV_RESULT_TO_COMMAND_RESULT.get(
        mav_result, CommandResult.COMMAND_RESULT_FAILED
    )


def _command_result_from_mission_result(mission_result: int) -> int:
    return _MISSION_RESULT_TO_COMMAND_RESULT.get(
        mission_result, CommandResult.COMMAND_RESULT_FAILED
    )


def _wait_command_ack(
    mav, expected_command: int, timeout: float
) -> tuple[int, int, str]:
    """Wait for a COMMAND_ACK for ``expected_command``. Returns
    ``(CommandResult, raw_mav_result, detail)``. Times out cleanly: if no
    ACK arrives we return (TIMEOUT, -1, "no COMMAND_ACK ... within Ns").
    Unmatching ACKs (different command id) are dropped by the predicate."""
    expected = int(expected_command)
    with subscribe(
        mav,
        types=("COMMAND_ACK",),
        predicate=lambda m: int(m.command) == expected,
        name=f"command_ack:{expected}",
    ) as sub:
        try:
            ack = sub.get(timeout=timeout)
        except queue.Empty:
            return (
                CommandResult.COMMAND_RESULT_TIMEOUT,
                -1,
                f"no COMMAND_ACK for command {expected_command} within {timeout:g}s",
            )
    raw = int(ack.result)
    return _command_result_from_mav_result(raw), raw, ""


def _wait_mission_ack(mav, timeout: float) -> tuple[int, int, str]:
    """Wait for MISSION_ACK (MAV_MISSION_RESULT). Mirror of
    _wait_command_ack but for the mission protocol."""
    with subscribe(mav, types=("MISSION_ACK",), name="mission_ack") as sub:
        try:
            ack = sub.get(timeout=timeout)
        except queue.Empty:
            return (
                CommandResult.COMMAND_RESULT_TIMEOUT,
                -1,
                f"no MISSION_ACK within {timeout:g}s",
            )
    raw = int(ack.type)
    return _command_result_from_mission_result(raw), raw, ""


def _wait_boot_heartbeat(mav, target_system: int, timeout: float):
    """Block until the target vehicle's autopilot HEARTBEAT arrives and
    return it, for MAV_TYPE / autopilot-stack detection.

    Filters to the target system (``srcSystem`` 0 = broadcast also
    accepted) and prefers a frame from a real autopilot component
    (``autopilot != MAV_AUTOPILOT_INVALID``) over e.g. a GCS or gimbal
    component that may share the system id. Falls back to any
    target-system HEARTBEAT, and returns None if nothing arrived within
    ``timeout``."""
    deadline = time.monotonic() + timeout
    fallback = None
    with subscribe(
        mav,
        types=("HEARTBEAT",),
        predicate=lambda m: m.get_srcSystem() in (0, target_system),
        name="boot_heartbeat",
    ) as sub:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return fallback
            try:
                hb = sub.get(timeout=remaining)
            except queue.Empty:
                return fallback
            if hb.autopilot != mavlink_dialect.MAV_AUTOPILOT_INVALID:
                return hb
            fallback = hb


# Per-MAVLink-message (floor, ceiling) injection rates in Hz. ArduPilot's
# EKF expects each injection at a sensor-type-specific cadence; well below
# the floor it will starve / fall back to default sources, well above the
# ceiling we're just wasting MAVLink bandwidth without changing fusion
# outcome. Numbers are heuristics — actual EKF tolerance depends on
# EK3_SRC* weighting — but they're a good default health signal. Watched
# at the trigger subject of each loaded injection mapping.
INJECTION_RATE_LIMITS: dict[str, Tuple[float, float]] = {
    "GPS_INPUT": (5.0, 20.0),
}


class RateMonitor:
    """Observes per-subject arrival rates over a rolling window and reports
    deviations from each subject's (floor, ceiling) band.

    Limits are passed in at construction so callers can key on whatever
    subject they like (typically: the trigger subject of each loaded
    injection mapping, with the band looked up by MAVLink message name in
    INJECTION_RATE_LIMITS).

    Two modes:
      - forgiving (default): logs WARN on floor violations / unexpected
        silence, INFO on ceiling violations. The connector keeps forwarding.
      - strict (``--strict-rates``): raises RuntimeError on floor / silent
        transitions. Suitable for CI / pre-deploy validation; not for
        production, where a brief network hiccup would kill the connector.

    Hysteresis: state transitions are reported once per episode, not per
    sample, so a noisy producer doesn't spam the log.
    """

    WINDOW_S = 5.0
    MIN_OBSERVATION_S = 3.0
    CHECK_PERIOD_S = 2.0
    SILENT_MULTIPLIER = 3.0  # gap >= 3 * WINDOW_S → "silent"

    def __init__(
        self,
        limits: Optional[dict[str, Tuple[float, float]]] = None,
        strict: bool = False,
    ) -> None:
        self._lock = threading.Lock()
        self._limits: dict[str, Tuple[float, float]] = dict(limits or {})
        self._arrivals: dict[str, deque] = defaultdict(lambda: deque(maxlen=2048))
        self._first_sample_at: dict[str, float] = {}
        # State: "ok" | "below_floor" | "above_ceiling" | "silent"
        self._state: dict[str, str] = {}
        self._strict = strict
        self._last_check_at = 0.0

    def record(self, subject: str) -> None:
        if subject not in self._limits:
            return
        now = time.time()
        with self._lock:
            if subject not in self._first_sample_at:
                self._first_sample_at[subject] = now
            dq = self._arrivals[subject]
            dq.append(now)
            cutoff = now - self.WINDOW_S
            while dq and dq[0] < cutoff:
                dq.popleft()

    def check(self) -> None:
        """Walk every observed subject and emit warnings / raise if rates
        have crossed a state boundary. Internally rate-limited so callers
        can invoke this every main-loop iteration without overhead.
        """
        now = time.time()
        if now - self._last_check_at < self.CHECK_PERIOD_S:
            return
        self._last_check_at = now

        with self._lock:
            observed_subjects = list(self._first_sample_at.keys())

        for subject in observed_subjects:
            floor, ceiling = self._limits[subject]
            with self._lock:
                first_at = self._first_sample_at.get(subject, now)
                dq = list(self._arrivals.get(subject, ()))
            elapsed = now - first_at
            if elapsed < self.MIN_OBSERVATION_S:
                continue

            last_sample = dq[-1] if dq else first_at
            silence = now - last_sample

            new_state: str
            rate = 0.0
            if silence > self.SILENT_MULTIPLIER * self.WINDOW_S:
                new_state = "silent"
            else:
                window = min(self.WINDOW_S, elapsed)
                rate = len(dq) / window if window > 0 else 0.0
                if rate < floor:
                    new_state = "below_floor"
                elif rate > ceiling:
                    new_state = "above_ceiling"
                else:
                    new_state = "ok"

            old_state = self._state.get(subject, "ok")
            if new_state == old_state:
                continue
            self._state[subject] = new_state

            if new_state == "ok":
                logger.info(
                    "%s rate recovered to %.1f Hz (target [%.1f, %.1f])",
                    subject,
                    rate,
                    floor,
                    ceiling,
                )
            elif new_state == "below_floor":
                msg = (
                    f"{subject} rate {rate:.1f} Hz below floor {floor:.1f} Hz "
                    f"— ArduPilot's EKF may starve on this signal"
                )
                if self._strict:
                    raise RuntimeError(msg)
                logger.warning(msg)
            elif new_state == "above_ceiling":
                logger.info(
                    "%s rate %.1f Hz exceeds ceiling %.1f Hz "
                    "(wasting bandwidth; not an error)",
                    subject,
                    rate,
                    ceiling,
                )
            elif new_state == "silent":
                msg = (
                    f"{subject} has not produced a sample for {silence:.1f} s "
                    f"after initially streaming — producer dead?"
                )
                if self._strict:
                    raise RuntimeError(msg)
                logger.warning(msg)


# ---------------------------------------------------------------------------
# Sensor injection — file-driven, skarv-buffered.
#
# Each loaded InjectionMapping turns into:
#   1. one skarv_mirror() per configured source subject (zenoh sub -> vault)
#   2. one skarv.trigger() handler bound to the spec's trigger subject
# The trigger reads the latest companions out of the vault, assembles the
# MAVLink frame, and pushes it. Trigger arrivals are recorded with the
# rate monitor; throttle / staleness are applied here (rather than via
# skarv middleware) so the rate-record happens on arrival regardless of
# whether the frame was actually emitted.
# ---------------------------------------------------------------------------


# GPS_INPUT ignore-flag bitmask values (per MAVLink common.xml).
_GPS_IGN_ALT = 1
_GPS_IGN_HDOP = 2
_GPS_IGN_VDOP = 4
_GPS_IGN_VEL_H = 8
_GPS_IGN_VEL_V = 16
_GPS_IGN_SPEED_ACC = 32
_GPS_IGN_HACC = 64
_GPS_IGN_VACC = 128


def _decode_vault_payload(subject: str):
    """Decode the most-recent skarv-vault entry for `subject` into a typed
    protobuf message, or return None if nothing has arrived yet."""
    sample = skarv.get(subject)
    if sample is None:
        return None
    raw = sample.value
    if hasattr(raw, "to_bytes"):
        raw_bytes = bytes(raw.to_bytes())
    else:
        raw_bytes = bytes(raw)
    try:
        _, _, payload_bytes = keelson.uncover(raw_bytes)
        return keelson.decode_protobuf_payload_from_type_name(
            payload_bytes,
            keelson.get_subject_schema(subject),
        )
    except Exception:  # noqa: BLE001
        logger.exception("Failed to decode vault entry for %s", subject)
        return None


def _timestamp_age_seconds(ts, ref_unix_s: float) -> float:
    """Seconds between a google.protobuf.Timestamp and a reference wall
    clock value. Unset Timestamps return +inf so they always count as
    stale (we don't want to forward unstamped companion data)."""
    if not ts.seconds and not ts.nanos:
        return float("inf")
    ts_unix_s = ts.seconds + ts.nanos / 1e9
    return ref_unix_s - ts_unix_s


def _quality_to_mavlink_fix_type(quality) -> int:
    """Collapse a LocationFixQuality back to a MAVLink GPS_FIX_TYPE int for
    GPS_INPUT.fix_type — the reverse of _MAVLINK_GPS_FIX_TYPE_TO_QUALITY.
    RTK / differential status takes precedence over the plain fix dimension
    so an RTK solution survives the round-trip."""
    if quality.rtk_status == LocationFixQuality.RTK_STATUS_FIXED:
        return 6  # RTK_FIXED
    if quality.rtk_status == LocationFixQuality.RTK_STATUS_FLOAT:
        return 5  # RTK_FLOAT
    if quality.rtk_status == LocationFixQuality.RTK_STATUS_DIFFERENTIAL:
        return 4  # DGPS
    if quality.fix_type == LocationFixQuality.FIX_3D:
        return 3  # 3D_FIX
    if quality.fix_type == LocationFixQuality.FIX_2D:
        return 2  # 2D_FIX
    return 0  # NO_GPS / NO_FIX / unknown


def _emit_gps_input(
    mav,
    args: argparse.Namespace,
    mapping: "injection_config.InjectionMapping",
) -> bool:
    """Read companions out of the skarv vault, assemble a GPS_INPUT frame
    and push it to MAVLink. Returns True on emission, False if skipped
    (missing trigger, all companions stale, etc.)."""
    fix = _decode_vault_payload(mapping.spec.trigger_subject)
    if fix is None:
        return False

    # Reference time for staleness checks: use the trigger sample's own
    # timestamp if available, else wall clock.
    if fix.timestamp.seconds or fix.timestamp.nanos:
        ref_unix_s = fix.timestamp.seconds + fix.timestamp.nanos / 1e9
    else:
        ref_unix_s = time.time()

    def fetch(subject: str):
        msg = _decode_vault_payload(subject)
        if msg is None:
            return None
        if mapping.max_companion_age_s is not None:
            age = _timestamp_age_seconds(msg.timestamp, ref_unix_s)
            if age > mapping.max_companion_age_s:
                logger.warning(
                    "GPS_INPUT: companion %s stale by %.2fs (limit %.2fs); "
                    "skipping emission",
                    subject,
                    age,
                    mapping.max_companion_age_s,
                )
                raise _CompanionStale()
        return msg

    try:
        fix_quality_msg = fetch("location_fix_quality")
        sats_msg = fetch("location_fix_satellites_visible")
        hdop_msg = fetch("location_fix_hdop")
        vdop_msg = fetch("location_fix_vdop")
        hacc_msg = fetch("location_fix_accuracy_horizontal_m")
        vacc_msg = fetch("location_fix_accuracy_vertical_m")
        sog_msg = fetch("speed_over_ground_knots")
        cog_msg = fetch("course_over_ground_deg")
        climb_msg = fetch("climb_rate_mps")
        heading_msg = fetch("heading_true_north_deg")
    except _CompanionStale:
        return False

    # No companion -> assume a 3D fix; an explicit quality message is
    # reverse-mapped to the MAVLink GPS_FIX_TYPE int.
    if fix_quality_msg is not None:
        fix_type = _quality_to_mavlink_fix_type(fix_quality_msg)
    else:
        fix_type = 3  # 3D default
    satellites_visible = int(sats_msg.value) if sats_msg is not None else 6

    ignore = 0
    hdop = hdop_msg.value if hdop_msg is not None else 0.0
    if hdop_msg is None:
        ignore |= _GPS_IGN_HDOP
    vdop = vdop_msg.value if vdop_msg is not None else 0.0
    if vdop_msg is None:
        ignore |= _GPS_IGN_VDOP
    hacc = hacc_msg.value if hacc_msg is not None else 0.0
    if hacc_msg is None:
        ignore |= _GPS_IGN_HACC
    vacc = vacc_msg.value if vacc_msg is not None else 0.0
    if vacc_msg is None:
        ignore |= _GPS_IGN_VACC

    # Velocity: derive vN / vE from SOG (knots) + COG (deg). vD from
    # climb_rate (positive = up; MAVLink convention is positive-down).
    if sog_msg is not None and cog_msg is not None:
        sog_mps = sog_msg.value * 0.514444  # knots -> m/s
        cog_rad = math.radians(cog_msg.value)
        vn = sog_mps * math.cos(cog_rad)
        ve = sog_mps * math.sin(cog_rad)
    else:
        vn = ve = 0.0
        ignore |= _GPS_IGN_VEL_H
    if climb_msg is not None:
        vd = -float(climb_msg.value)
    else:
        vd = 0.0
        ignore |= _GPS_IGN_VEL_V
    ignore |= _GPS_IGN_SPEED_ACC  # no scalar speed-accuracy companion in v1

    # MAVLink time_usec: use the trigger sample's timestamp.
    if fix.timestamp.seconds or fix.timestamp.nanos:
        time_usec = fix.timestamp.seconds * 1_000_000 + fix.timestamp.nanos // 1000
    else:
        time_usec = int(time.time() * 1_000_000)

    # GPS_INPUT.yaw — vehicle heading relative to true north, in
    # centidegrees. 0 is the "not available" sentinel, so a heading of
    # exactly 0° must be sent as 36000. Without a yaw a yaw-from-GPS
    # vehicle's EKF cannot leave CONST_POS_MODE on injection alone, so
    # forward the heading companion whenever one is present.
    if heading_msg is not None:
        yaw_cdeg = int(round(heading_msg.value * 100.0)) % 36000
        yaw = yaw_cdeg if yaw_cdeg != 0 else 36000
    else:
        yaw = 0  # not available

    mav.mav.gps_input_send(
        time_usec,
        0,  # gps_id (primary)
        ignore,
        0,
        0,  # time_week_ms, time_week (unused)
        fix_type,
        int(fix.latitude * 1e7),
        int(fix.longitude * 1e7),
        float(fix.altitude),
        hdop,
        vdop,
        vn,
        ve,
        vd,
        0.0,  # speed_accuracy (ignored via bit)
        hacc,
        vacc,
        satellites_visible,
        yaw,
    )
    return True


class _CompanionStale(Exception):
    """Signal that a fetched companion is older than max_companion_age_s.
    Caught inside _emit_*, never propagates outside the injection path."""


# Per-MAVLink-message emit registry. Adding a new message means adding a
# MessageSpec to injection_config.MESSAGE_REGISTRY and an emit function
# here.
_INJECTION_EMITTERS: dict[str, Callable[..., bool]] = {
    "GPS_INPUT": _emit_gps_input,
}


class _MappingRuntime:
    """Holds per-mapping state for the trigger callback: last emit time
    (throttle gate) and a reference to the rate monitor. One per loaded
    mapping; bound into the skarv trigger closure."""

    def __init__(
        self,
        mapping: "injection_config.InjectionMapping",
        rate_monitor: "RateMonitor",
    ) -> None:
        self.mapping = mapping
        self.rate_monitor = rate_monitor
        self.last_emit_at: float = 0.0


def _install_injection_mappings(
    session: "zenoh.Session",
    args: argparse.Namespace,
    mav,
    mappings: list["injection_config.InjectionMapping"],
    rate_monitor: "RateMonitor",
) -> None:
    """Wire each loaded mapping into skarv: mirror sources into the vault
    and register the trigger that emits to MAVLink."""
    for mapping in mappings:
        spec = mapping.spec
        emit_fn = _INJECTION_EMITTERS.get(spec.mavlink_message)
        if emit_fn is None:
            raise RuntimeError(
                f"No emitter registered for {spec.mavlink_message} - "
                f"runtime registry out of sync with injection_config.MESSAGE_REGISTRY"
            )

        for src in mapping.sources:
            key = keelson.construct_pubsub_key(
                args.realm,
                src.entity_id,
                src.subject,
                src.source_id,
            )
            logger.info(
                "Injection %s: mirror %s -> skarv[%s]",
                spec.mavlink_message,
                key,
                src.subject,
            )
            skarv_mirror(session, key, src.subject)

        runtime = _MappingRuntime(mapping=mapping, rate_monitor=rate_monitor)

        @skarv.trigger(spec.trigger_subject)
        def _on_trigger(  # noqa: F811  — one closure per mapping
            _runtime=runtime,
            _emit_fn=emit_fn,
            _mav=mav,
            _args=args,
        ):
            _runtime.rate_monitor.record(_runtime.mapping.spec.trigger_subject)
            if _runtime.mapping.throttle_s is not None:
                now = time.time()
                if now - _runtime.last_emit_at < _runtime.mapping.throttle_s:
                    return
            try:
                emitted = _emit_fn(_mav, _args, _runtime.mapping)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Injection emit %s raised — staying alive",
                    _runtime.mapping.spec.mavlink_message,
                )
                return
            if emitted:
                _runtime.last_emit_at = time.time()


# ---------------------------------------------------------------------------
# RPC dispatch — request/response procedures (params, mission, geofence,
# message-interval, command_long escape hatch). The Zenoh callback for
# each queryable invokes the handler synchronously on its own dedicated
# callback thread (zenoh-python spawns one thread per queryable with
# indirect=True). Different procedures therefore run concurrently;
# two simultaneous calls on the same procedure serialise on that
# queryable's callback thread. All MAVLink sends already go through
# _LockingMavProxy, so concurrent procedures cannot corrupt the wire.
# ---------------------------------------------------------------------------


# RpcOp, serve_rpc imported from keelson.scaffolding (shared dispatcher).
# Handlers below keep their historical (mav, args, op, target_component)
# signature; _build_rpc_handlers binds mav/args/target_component via
# functools.partial at setup time so each becomes Callable[[RpcOp], None] —
# the shape serve_rpc expects. The shared dispatcher owns queryable
# declaration, entry/exit/duration audit logging, and exception containment
# (a raising handler is reported to the caller as ErrorResponse.Code.INTERNAL
# with the traceback, and never escapes to the callback thread).


# Procedures served while the emergency stop is latched: reads, and the
# legacy emergency_stop itself. Every other procedure is an act and is refused
# with INVALID_STATE until reset (protocols/emergency_stop.yaml).
_SERVED_WHILE_LATCHED = frozenset(
    {
        "get_param",
        "list_params",
        "download_mission",
        "get_control_mapping",
        "emergency_stop",
    }
)


def _build_rpc_handlers(
    handlers: dict[str, Callable[..., None]],
    mav,
    args: argparse.Namespace,
    target_component: int,
    estop: Optional[EmergencyStopLatch] = None,
    ownership: Optional[ControlOwnership] = None,
    interface: Optional[str] = None,
) -> dict[str, Callable[[RpcOp], None]]:
    built = {}
    for proc, handler in handlers.items():
        bound = functools.partial(handler, mav, args, target_component=target_component)
        if ownership is not None and interface is not None:
            # Inside the latch guard: a latched stop refuses first.
            bound = ownership.gate(f"{interface}/v1/{proc}", bound)
        if estop is not None and proc not in _SERVED_WHILE_LATCHED:
            bound = estop.guard(bound)
        built[proc] = bound
    return built


def _setup_rpc_queryables(
    session: "zenoh.Session",
    args: argparse.Namespace,
    mav,
    target_component: int,
    estop: Optional[EmergencyStopLatch] = None,
    ownership: Optional[ControlOwnership] = None,
) -> list:
    """Serve every RPC interface the connector implements, one
    :func:`serve_rpc` call per ``(interface, version)``. Each call declares
    its own set of queryables plus its own interface liveliness token
    (``@rpc/{interface}/v1/*/{responder_id}``); returns the flat list of
    declared queryables across all interfaces for shutdown teardown."""
    queryables: list = []
    for interface, handlers in _RPC_HANDLERS_BY_INTERFACE.items():
        if (
            interface == "vehicle_flight"
            and getattr(args, "_vehicle_type", None) not in _AIRCRAFT_TYPES
        ):
            # Only an aircraft is offered take-off and land.
            continue
        server = serve_rpc(
            session,
            base_path=args.realm,
            entity_id=args.entity_id,
            responder_id=args.source_id,
            interface=interface,
            version="v1",
            handlers=_build_rpc_handlers(
                handlers, mav, args, target_component, estop, ownership, interface
            ),
            log=logger,
        )
        queryables.extend(server.queryables)
    return queryables


# ---- RPC handlers --------------------------------------------------------


def _read_params_typed(
    mav,
    target_system: int,
    target_component: int,
    names: Iterable[str],
    timeout: float = 3.0,
) -> dict[str, Tuple[float, int]]:
    """Like _read_params but also returns the MAV_PARAM_TYPE per param so RPC
    callers can detect autopilot-side type coercion. Re-requests still-pending
    params every 2 s to tolerate dropped PARAM_REQUEST / PARAM_VALUE frames."""
    pending = set(names)
    results: dict[str, Tuple[float, int]] = {}
    deadline = time.time() + timeout
    next_request = 0.0
    with subscribe(
        mav, types=("PARAM_VALUE",), name="read_params_typed", maxsize=256
    ) as sub:
        while time.time() < deadline and pending:
            if time.time() >= next_request:
                for name in pending:
                    mav.mav.param_request_read_send(
                        target_system,
                        target_component,
                        name.encode(),
                        -1,
                    )
                next_request = time.time() + 2.0
            try:
                msg = sub.get(timeout=0.5)
            except queue.Empty:
                continue
            pname = msg.param_id
            if isinstance(pname, bytes):
                pname = pname.decode("utf-8", "replace")
            pname = pname.rstrip("\x00")
            if pname in pending:
                results[pname] = (float(msg.param_value), int(msg.param_type))
                pending.discard(pname)
    return results


def _handle_get_param(mav, args, op: RpcOp, target_component: int) -> None:
    req = ParamGetRequest()
    req.ParseFromString(op.request_bytes)
    if not req.name:
        op.reply_err("get_param: 'name' is required")
        return
    results = _read_params_typed(
        mav,
        args.target_system,
        target_component,
        [req.name],
        timeout=2.0,
    )
    if req.name not in results:
        op.reply_err(f"get_param: no PARAM_VALUE for {req.name!r} within 2s")
        return
    value, ptype = results[req.name]
    op.query.reply(
        op.reply_key,
        ParamValueResponse(
            name=req.name,
            value=value,
            mav_param_type=ptype,
        ).SerializeToString(),
    )


def _handle_set_param(mav, args, op: RpcOp, target_component: int) -> None:
    req = ParamSetRequest()
    req.ParseFromString(op.request_bytes)
    if not req.name:
        op.reply_err("set_param: 'name' is required")
        return
    mav.mav.param_set_send(
        args.target_system,
        target_component,
        req.name.encode(),
        float(req.value),
        mavlink_dialect.MAV_PARAM_TYPE_REAL32,
    )
    results = _read_params_typed(
        mav,
        args.target_system,
        target_component,
        [req.name],
        timeout=2.0,
    )
    if req.name not in results:
        op.reply_err(f"set_param: write of {req.name!r} not confirmed within 2s")
        return
    value, ptype = results[req.name]
    op.query.reply(
        op.reply_key,
        ParamValueResponse(
            name=req.name,
            value=value,
            mav_param_type=ptype,
        ).SerializeToString(),
    )


def _handle_list_params(mav, args, op: RpcOp, target_component: int) -> None:
    mav.mav.param_request_list_send(args.target_system, target_component)
    collected: dict[str, Tuple[float, int]] = {}
    total: Optional[int] = None
    deadline = time.time() + 30.0
    last_msg_at = time.time()
    with subscribe(
        mav, types=("PARAM_VALUE",), name="list_params", maxsize=2048
    ) as sub:
        while time.time() < deadline:
            try:
                msg = sub.get(timeout=1.0)
            except queue.Empty:
                if collected and time.time() - last_msg_at > 2.0:
                    break
                continue
            last_msg_at = time.time()
            pname = msg.param_id
            if isinstance(pname, bytes):
                pname = pname.decode("utf-8", "replace")
            pname = pname.rstrip("\x00")
            collected[pname] = (float(msg.param_value), int(msg.param_type))
            if total is None:
                total = int(msg.param_count)
            if total and len(collected) >= total:
                break
    resp = ParamListResponse()
    for name in sorted(collected):
        value, ptype = collected[name]
        item = resp.params.add()
        item.name = name
        item.value = value
        item.mav_param_type = ptype
    op.query.reply(op.reply_key, resp.SerializeToString())


def _handle_set_params(mav, args, op: RpcOp, target_component: int) -> None:
    req = ParamSetBulkRequest()
    req.ParseFromString(op.request_bytes)
    resp = ParamSetBulkResponse()
    for set_req in req.params:
        result: ParamSetBulkResult = resp.results.add()
        result.name = set_req.name
        try:
            mav.mav.param_set_send(
                args.target_system,
                target_component,
                set_req.name.encode(),
                float(set_req.value),
                mavlink_dialect.MAV_PARAM_TYPE_REAL32,
            )
            echoed = _read_params_typed(
                mav,
                args.target_system,
                target_component,
                [set_req.name],
                timeout=2.0,
            )
            if set_req.name in echoed:
                value, ptype = echoed[set_req.name]
                result.ok = True
                result.value = value
                result.mav_param_type = ptype
            else:
                result.ok = False
                result.error = "write not confirmed within 2s"
        except Exception as exc:  # noqa: BLE001
            result.ok = False
            result.error = str(exc)
    op.query.reply(op.reply_key, resp.SerializeToString())


def _handle_set_message_interval(mav, args, op: RpcOp, target_component: int) -> None:
    req = SetMessageIntervalRequest()
    req.ParseFromString(op.request_bytes)
    if req.message_id != 0:
        msg_id = req.message_id
    elif req.message_name:
        msg_id = getattr(
            mavlink_dialect, f"MAVLINK_MSG_ID_{req.message_name.upper()}", None
        )
        if msg_id is None:
            op.reply_err(f"set_message_interval: unknown message {req.message_name!r}")
            return
    else:
        op.reply_err(
            "set_message_interval: either message_id or message_name is required",
        )
        return
    interval_us = -1.0 if req.hz <= 0 else 1_000_000.0 / req.hz
    cmd = mavlink_dialect.MAV_CMD_SET_MESSAGE_INTERVAL
    _send_command_long(
        mav,
        args.target_system,
        target_component,
        cmd,
        float(msg_id),
        float(interval_us),
    )
    result, raw, detail = _wait_command_ack(mav, cmd, timeout=2.0)
    op.query.reply(
        op.reply_key,
        SetMessageIntervalResponse(
            result=result, raw_autopilot_result=raw, detail=detail
        ).SerializeToString(),
    )


def _handle_send_command_long(mav, args, op: RpcOp, target_component: int) -> None:
    req = CommandLongRequest()
    req.ParseFromString(op.request_bytes)
    tc = req.target_component if req.HasField("target_component") else target_component
    mav.mav.command_long_send(
        args.target_system,
        _autopilot_component(tc),
        req.command,
        0,
        req.param1,
        req.param2,
        req.param3,
        req.param4,
        req.param5,
        req.param6,
        req.param7,
    )
    result, raw, detail = _wait_command_ack(mav, req.command, timeout=3.0)
    op.query.reply(
        op.reply_key,
        CommandLongResponse(
            result=result, raw_autopilot_result=raw, detail=detail
        ).SerializeToString(),
    )


# ---- Mission / fence protocol -------------------------------------------


# ---- Mission / Geofence translation -------------------------------------
#
# The Keelson Mission / Geofence shapes are typed (oneof step, oneof
# shape) and vehicle-agnostic. The MAVLink wire format is the opposite:
# a flat (frame, command, param1..param4, x, y, z) tuple discriminated
# by command. These helpers do the switch in both directions.


def _wire_item(
    seq: int,
    *,
    autocontinue: bool,
    frame: int,
    command: int,
    param1: float = 0.0,
    param2: float = 0.0,
    param3: float = 0.0,
    param4: float = 0.0,
    position: Optional[Coordinate] = None,
    altitude_m: float = 0.0,
    mission_type: int = 0,  # 0 = MAV_MISSION_TYPE_MISSION, 1 = FENCE
) -> dict:
    return {
        "seq": seq,
        "frame": frame,
        "command": command,
        "current": False,
        "autocontinue": autocontinue,
        "param1": param1,
        "param2": param2,
        "param3": param3,
        "param4": param4,
        "x": int(round(position.latitude_deg * 1e7)) if position is not None else 0,
        "y": int(round(position.longitude_deg * 1e7)) if position is not None else 0,
        "z": altitude_m,
        "mission_type": mission_type,
    }


# keelson.VerticalReference -> the MAVLink global frame that measures a height
# from the same datum. UNSPECIFIED keeps whatever frame the caller used before
# the datum could be named, so an old sender's mission flies as it always did.
_FRAME_FOR_REFERENCE = {
    VerticalReference.VERTICAL_REFERENCE_MSL: mavlink_dialect.MAV_FRAME_GLOBAL_INT,
    VerticalReference.VERTICAL_REFERENCE_ABOVE_TAKEOFF: (
        mavlink_dialect.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
    ),
    VerticalReference.VERTICAL_REFERENCE_ABOVE_GROUND: (
        mavlink_dialect.MAV_FRAME_GLOBAL_TERRAIN_ALT_INT
    ),
}

# Both spellings of each frame (the float and the _INT variant) a downloaded
# item may carry, back to the datum it measures from.
_REFERENCE_FOR_FRAME = {
    mavlink_dialect.MAV_FRAME_GLOBAL: VerticalReference.VERTICAL_REFERENCE_MSL,
    mavlink_dialect.MAV_FRAME_GLOBAL_INT: VerticalReference.VERTICAL_REFERENCE_MSL,
    mavlink_dialect.MAV_FRAME_GLOBAL_RELATIVE_ALT: (
        VerticalReference.VERTICAL_REFERENCE_ABOVE_TAKEOFF
    ),
    mavlink_dialect.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT: (
        VerticalReference.VERTICAL_REFERENCE_ABOVE_TAKEOFF
    ),
    mavlink_dialect.MAV_FRAME_GLOBAL_TERRAIN_ALT: (
        VerticalReference.VERTICAL_REFERENCE_ABOVE_GROUND
    ),
    mavlink_dialect.MAV_FRAME_GLOBAL_TERRAIN_ALT_INT: (
        VerticalReference.VERTICAL_REFERENCE_ABOVE_GROUND
    ),
}


def _global_frame(reference: int, unspecified_frame: int) -> int:
    """The MAVLink frame for a height given against ``reference``."""
    return _FRAME_FOR_REFERENCE.get(reference, unspecified_frame)


def _reference_of_frame(frame: int) -> int:
    """The datum a downloaded item's frame measures its height from."""
    return _REFERENCE_FOR_FRAME.get(
        frame, VerticalReference.VERTICAL_REFERENCE_UNSPECIFIED
    )


def _mission_to_wire(mission: Mission) -> list[dict]:
    """Translate a Keelson Mission into MAVLink MISSION_ITEM_INT dicts.
    Sequence numbers are synthesised from the list index."""
    return [_missionitem_to_wire(seq, it) for seq, it in enumerate(mission.items)]


def _missionitem_to_wire(seq: int, item: MissionItem) -> dict:
    case = item.WhichOneof("step")
    if case == "waypoint":
        w = item.waypoint
        return _wire_item(
            seq,
            autocontinue=item.autocontinue,
            frame=_global_frame(
                w.altitude_reference,
                mavlink_dialect.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT,
            ),
            command=mavlink_dialect.MAV_CMD_NAV_WAYPOINT,
            param1=w.hold_time_s,
            param2=w.acceptance_radius_m,
            position=w.position,
            altitude_m=w.altitude_m,
        )
    if case == "loiter":
        return _loiter_to_wire(seq, item.autocontinue, item.loiter)
    if case == "delay":
        return _wire_item(
            seq,
            autocontinue=item.autocontinue,
            frame=mavlink_dialect.MAV_FRAME_MISSION,
            command=mavlink_dialect.MAV_CMD_NAV_DELAY,
            param1=item.delay.duration_s,
        )
    if case == "return_home":
        return _wire_item(
            seq,
            autocontinue=item.autocontinue,
            frame=mavlink_dialect.MAV_FRAME_MISSION,
            command=mavlink_dialect.MAV_CMD_NAV_RETURN_TO_LAUNCH,
        )
    if case == "change_speed":
        return _wire_item(
            seq,
            autocontinue=item.autocontinue,
            frame=mavlink_dialect.MAV_FRAME_MISSION,
            command=mavlink_dialect.MAV_CMD_DO_CHANGE_SPEED,
            param2=item.change_speed.speed_mps,
            # ArduPilot: param3=-1 means "no throttle change", which is
            # what callers expect when they set a target speed only.
            param3=-1.0,
        )
    if case == "set_home":
        s = item.set_home
        return _wire_item(
            seq,
            autocontinue=item.autocontinue,
            frame=_global_frame(s.altitude_reference, mavlink_dialect.MAV_FRAME_GLOBAL),
            command=mavlink_dialect.MAV_CMD_DO_SET_HOME,
            position=s.position,
            altitude_m=s.altitude_m,
        )
    raise ValueError(f"mission item {seq}: empty step (no oneof variant set)")


def _loiter_to_wire(seq: int, autocontinue: bool, lo: Loiter) -> dict:
    term = lo.WhichOneof("termination")
    if term == "turns":
        cmd = mavlink_dialect.MAV_CMD_NAV_LOITER_TURNS
        p1 = float(lo.turns)
    elif term == "duration_s":
        cmd = mavlink_dialect.MAV_CMD_NAV_LOITER_TIME
        p1 = lo.duration_s
    else:
        # `unlimited` or no termination specified — both mean loiter forever.
        cmd = mavlink_dialect.MAV_CMD_NAV_LOITER_UNLIM
        p1 = 0.0
    return _wire_item(
        seq,
        autocontinue=autocontinue,
        frame=_global_frame(
            lo.altitude_reference, mavlink_dialect.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
        ),
        command=cmd,
        param1=p1,
        param3=lo.radius_m,
        position=lo.position,
        altitude_m=lo.altitude_m,
    )


def _wire_to_mission(items: list[dict]) -> Mission:
    """Translate downloaded MISSION_ITEM_INT dicts back into a Keelson
    Mission. Unknown MAV_CMDs raise — the connector should only
    download missions it could itself upload."""
    mission = Mission()
    for w in items:
        mission.items.append(_wire_to_missionitem(w))
    return mission


def _wire_to_missionitem(w: dict) -> MissionItem:
    cmd = w["command"]
    pos = Coordinate(latitude_deg=w["x"] / 1e7, longitude_deg=w["y"] / 1e7)
    alt = float(w["z"])
    ref = _reference_of_frame(int(w.get("frame", -1)))
    autocontinue = bool(w["autocontinue"])

    if cmd == mavlink_dialect.MAV_CMD_NAV_WAYPOINT:
        return MissionItem(
            autocontinue=autocontinue,
            waypoint=MissionWaypoint(
                position=pos,
                altitude_m=alt,
                altitude_reference=ref,
                hold_time_s=float(w["param1"]),
                acceptance_radius_m=float(w["param2"]),
            ),
        )
    if cmd == mavlink_dialect.MAV_CMD_NAV_LOITER_UNLIM:
        return MissionItem(
            autocontinue=autocontinue,
            loiter=Loiter(
                position=pos,
                altitude_m=alt,
                altitude_reference=ref,
                radius_m=float(w["param3"]),
                unlimited=Empty(),
            ),
        )
    if cmd == mavlink_dialect.MAV_CMD_NAV_LOITER_TURNS:
        return MissionItem(
            autocontinue=autocontinue,
            loiter=Loiter(
                position=pos,
                altitude_m=alt,
                altitude_reference=ref,
                radius_m=float(w["param3"]),
                turns=int(w["param1"]),
            ),
        )
    if cmd == mavlink_dialect.MAV_CMD_NAV_LOITER_TIME:
        return MissionItem(
            autocontinue=autocontinue,
            loiter=Loiter(
                position=pos,
                altitude_m=alt,
                altitude_reference=ref,
                radius_m=float(w["param3"]),
                duration_s=float(w["param1"]),
            ),
        )
    if cmd == mavlink_dialect.MAV_CMD_NAV_DELAY:
        return MissionItem(
            autocontinue=autocontinue,
            delay=Delay(duration_s=float(w["param1"])),
        )
    if cmd == mavlink_dialect.MAV_CMD_NAV_RETURN_TO_LAUNCH:
        return MissionItem(autocontinue=autocontinue, return_home=ReturnHome())
    if cmd == mavlink_dialect.MAV_CMD_DO_CHANGE_SPEED:
        return MissionItem(
            autocontinue=autocontinue,
            change_speed=ChangeSpeed(speed_mps=float(w["param2"])),
        )
    if cmd == mavlink_dialect.MAV_CMD_DO_SET_HOME:
        return MissionItem(
            autocontinue=autocontinue,
            set_home=SetHome(position=pos, altitude_m=alt, altitude_reference=ref),
        )
    raise ValueError(f"unsupported MAV_CMD {cmd} in downloaded mission")


def _geofence_to_wire(g: Geofence) -> list[dict]:
    """Translate a Keelson Geofence into MAVLink fence-item dicts.

    Polygons fan out into one wire item per vertex, all sharing the
    same `command` (INCLUSION vs EXCLUSION) with `param1 = vertex_count`
    so the autopilot knows where each polygon starts and ends."""
    out: list[dict] = []
    if g.HasField("return_point"):
        out.append(
            _wire_item(
                len(out),
                autocontinue=False,
                frame=0,
                command=mavlink_dialect.MAV_CMD_NAV_FENCE_RETURN_POINT,
                position=g.return_point,
                mission_type=1,
            )
        )
    for idx, zone in enumerate(g.zones):
        if zone.HasField("floor") or zone.HasField("ceiling"):
            # ArduPilot's fence has one vehicle-wide floor and ceiling
            # (FENCE_ALT_MIN / FENCE_ALT_MAX), never one per zone. Refuse
            # rather than drop the heights and enforce a different fence.
            raise ValueError(
                f"zone {idx}: this autopilot has no per-zone floor or ceiling; "
                "give a vehicle-wide ceiling as Geofence.altitude_max"
            )
        shape = zone.WhichOneof("shape")
        if shape == "polygon":
            verts = list(zone.polygon.vertices)
            if not verts:
                raise ValueError(f"zone {idx}: polygon has no vertices")
            cmd = (
                mavlink_dialect.MAV_CMD_NAV_FENCE_POLYGON_VERTEX_INCLUSION
                if zone.kind == FenceZone.INCLUSION
                else mavlink_dialect.MAV_CMD_NAV_FENCE_POLYGON_VERTEX_EXCLUSION
            )
            for v in verts:
                out.append(
                    _wire_item(
                        len(out),
                        autocontinue=False,
                        frame=0,
                        command=cmd,
                        param1=float(len(verts)),
                        position=v,
                        mission_type=1,
                    )
                )
        elif shape == "circle":
            cmd = (
                mavlink_dialect.MAV_CMD_NAV_FENCE_CIRCLE_INCLUSION
                if zone.kind == FenceZone.INCLUSION
                else mavlink_dialect.MAV_CMD_NAV_FENCE_CIRCLE_EXCLUSION
            )
            out.append(
                _wire_item(
                    len(out),
                    autocontinue=False,
                    frame=0,
                    command=cmd,
                    param1=zone.circle.radius_m,
                    position=zone.circle.center,
                    mission_type=1,
                )
            )
        else:
            raise ValueError(f"zone {idx}: empty shape (no oneof variant set)")
    return out


def _upload_mission_items(
    mav,
    target_system: int,
    target_component: int,
    items: list[dict],
    mission_type: int,
    timeout: float = 30.0,
) -> Tuple[bool, int, str]:
    """Run the MAVLink mission upload protocol. Returns (accepted, mission_result, error)."""
    tc = _autopilot_component(target_component)
    count = len(items)
    # Single long-lived subscription covers the whole protocol exchange:
    # MISSION_REQUEST(_INT) frames during the per-item phase, and
    # MISSION_ACK for the close-out. The hook fan-out lets both arrive
    # interleaved without us having to demux on type per call.
    with subscribe(
        mav,
        types=("MISSION_REQUEST_INT", "MISSION_REQUEST", "MISSION_ACK"),
        name="mission_upload",
        maxsize=256,
    ) as sub:
        mav.mav.mission_count_send(target_system, tc, count, mission_type)
        if count == 0:
            # Some autopilots send an immediate ACK when count=0.
            try:
                ack = sub.get(timeout=5.0)
            except queue.Empty:
                return False, -1, "no MISSION_ACK after empty MISSION_COUNT"
            if ack.get_type() != "MISSION_ACK":
                # Unexpected — autopilot asked for items we never declared.
                return False, -1, f"unexpected {ack.get_type()} on empty upload"
            return (
                ack.type == 0,
                int(ack.type),
                "" if ack.type == 0 else f"MAV_MISSION_RESULT={ack.type}",
            )

        deadline = time.time() + timeout
        requested: set[int] = set()
        while time.time() < deadline and len(requested) < count:
            try:
                msg = sub.get(timeout=2.0)
            except queue.Empty:
                continue
            if msg.get_type() == "MISSION_ACK":
                return (
                    msg.type == 0,
                    int(msg.type),
                    "" if msg.type == 0 else f"MAV_MISSION_RESULT={msg.type}",
                )
            seq = int(msg.seq)
            if seq >= count:
                continue
            item = items[seq]
            mav.mav.mission_item_int_send(
                target_system,
                tc,
                seq,
                int(item["frame"]),
                int(item["command"]),
                1 if item.get("current") else 0,
                1 if item.get("autocontinue") else 0,
                float(item["param1"]),
                float(item["param2"]),
                float(item["param3"]),
                float(item["param4"]),
                int(item["x"]),
                int(item["y"]),
                float(item["z"]),
                mission_type,
            )
            requested.add(seq)
        # Wait for final MISSION_ACK.
        ack_deadline = time.time() + 5.0
        while time.time() < ack_deadline:
            try:
                msg = sub.get(timeout=2.0)
            except queue.Empty:
                continue
            if msg.get_type() == "MISSION_ACK":
                return (
                    msg.type == 0,
                    int(msg.type),
                    "" if msg.type == 0 else f"MAV_MISSION_RESULT={msg.type}",
                )
    return False, -1, "no MISSION_ACK after full upload"


def _download_mission_items(
    mav,
    target_system: int,
    target_component: int,
    mission_type: int,
    timeout: float = 30.0,
) -> list[dict]:
    tc = _autopilot_component(target_component)
    # Two short-lived subscriptions: one for the upfront MISSION_COUNT,
    # then one spanning the per-item request/response loop.
    with subscribe(
        mav, types=("MISSION_COUNT",), name="mission_download_count"
    ) as count_sub:
        mav.mav.mission_request_list_send(target_system, tc, mission_type)
        try:
            count_msg = count_sub.get(timeout=3.0)
        except queue.Empty:
            return []
    count = int(count_msg.count)
    items: list[dict] = []
    deadline = time.time() + timeout
    with subscribe(
        mav, types=("MISSION_ITEM_INT",), name="mission_download_items", maxsize=256
    ) as item_sub:
        for seq in range(count):
            if time.time() > deadline:
                break
            mav.mav.mission_request_int_send(target_system, tc, seq, mission_type)
            try:
                item_msg = item_sub.get(timeout=2.0)
            except queue.Empty:
                break
            items.append(
                {
                    "seq": int(item_msg.seq),
                    "frame": int(item_msg.frame),
                    "command": int(item_msg.command),
                    "current": bool(item_msg.current),
                    "autocontinue": bool(item_msg.autocontinue),
                    "param1": float(item_msg.param1),
                    "param2": float(item_msg.param2),
                    "param3": float(item_msg.param3),
                    "param4": float(item_msg.param4),
                    "x": int(item_msg.x),
                    "y": int(item_msg.y),
                    "z": float(item_msg.z),
                    "mission_type": int(
                        getattr(item_msg, "mission_type", mission_type)
                    ),
                }
            )
    mav.mav.mission_ack_send(target_system, tc, 0, mission_type)
    return items


# ---- VehicleNavigation + VehicleLifecycle RPCs --------------------------


def _handle_set_navigation_target(mav, args, op: RpcOp, target_component: int) -> None:
    req = NavigationTarget()
    req.ParseFromString(op.request_bytes)
    if req.latitude == 0.0 and req.longitude == 0.0:
        op.reply_err("set_navigation_target: latitude/longitude both zero")
        return
    _end_steering_hold(args, "replaced by set_navigation_target")
    # type_mask: ignore vel(3..5), accel(6..8), force(9), yaw_rate(11). Yaw
    # (bit 10) is conditional — set to ignore only when yaw_deg is omitted.
    type_mask = 0b0000_1010_1111_1000
    if not req.HasField("yaw_deg"):
        type_mask |= 1 << 10  # also ignore yaw
    yaw_rad = math.radians(req.yaw_deg) if req.HasField("yaw_deg") else 0.0
    # The height and the frame that measures it from the same datum.
    # `altitude` names its datum and wins; `altitude_msl_m` is MSL, as its
    # name says (it used to be sent relative to home, which put a vehicle
    # launched above sea level that much too high); with neither, a surface
    # vehicle is sent 0 relative to home, as before.
    if req.HasField("altitude"):
        alt = req.altitude.value_m
        frame = _global_frame(
            req.altitude.reference, mavlink_dialect.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
        )
    elif req.HasField("altitude_msl_m"):
        alt = req.altitude_msl_m
        frame = mavlink_dialect.MAV_FRAME_GLOBAL_INT
    else:
        alt = 0.0
        frame = mavlink_dialect.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
    target_lat_e7 = int(req.latitude * 1e7)
    target_lon_e7 = int(req.longitude * 1e7)
    mav.mav.set_position_target_global_int_send(
        0,  # time_boot_ms
        args.target_system,
        _autopilot_component(target_component),
        frame,
        type_mask,
        target_lat_e7,
        target_lon_e7,
        alt,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        yaw_rad,
        0.0,
    )
    # Observability: SET_POSITION_TARGET_GLOBAL_INT has no MAVLink ACK and
    # ArduPilot drops invalid targets silently (geofence violations are
    # logged onboard but not propagated). _observe_position_target confirms
    # the command by requesting one POSITION_TARGET_GLOBAL_INT echo (via
    # MAV_CMD_REQUEST_MESSAGE — a one-shot that does not touch the
    # operator's stream-rate config) and matching its lat/lon; it returns
    # NOT_OBSERVABLE if the autopilot never echoes.
    speed_detail = ""
    if req.HasField("ground_speed_mps"):
        speed_cmd = mavlink_dialect.MAV_CMD_DO_CHANGE_SPEED
        _send_command_long(
            mav,
            args.target_system,
            target_component,
            speed_cmd,
            1.0,  # ground speed
            req.ground_speed_mps,
            -1.0,
            0.0,
        )
        sp_result, sp_raw, _ = _wait_command_ack(mav, speed_cmd, timeout=2.0)
        speed_detail = (
            f"DO_CHANGE_SPEED: {CommandResult.Name(sp_result)} (raw={sp_raw})"
        )

    pos_result, pos_detail = _observe_position_target(
        mav,
        args.target_system,
        target_component,
        target_lat_e7,
        target_lon_e7,
        timeout=1.0,
    )
    detail = pos_detail
    if speed_detail:
        detail = f"{detail}; {speed_detail}" if detail else speed_detail
    op.query.reply(
        op.reply_key,
        NavigationTargetResponse(
            result=pos_result,
            raw_autopilot_result=-1,
            detail=detail,
        ).SerializeToString(),
    )


def _observe_position_target(
    mav,
    target_system: int,
    target_component: int,
    target_lat_e7: int,
    target_lon_e7: int,
    timeout: float,
) -> tuple[int, str]:
    """Confirm a SET_POSITION_TARGET_GLOBAL_INT by polling the autopilot's
    POSITION_TARGET_GLOBAL_INT echo. Returns ``(CommandResult, detail)``.

    SET_POSITION_TARGET_GLOBAL_INT has no MAVLink ACK, so the only signal
    is the autopilot's echo of "what I'm currently commanded to do". That
    message is not in ArduPilot's default stream set, so this helper asks
    for a single instance via MAV_CMD_REQUEST_MESSAGE — a one-shot request
    that, unlike SET_MESSAGE_INTERVAL, does not alter the operator's
    configured stream rates.

    ~11 m tolerance in lat/lon (1000 degE7 units). ArduPilot is known to
    quantize SET_POSITION_TARGET values on store; this slack accommodates
    that without false-negatives.
    """
    tol = 1000  # degE7 units ≈ 11 m
    deadline = time.monotonic() + timeout
    seen_any = False
    with subscribe(
        mav, types=("POSITION_TARGET_GLOBAL_INT",), name="position_target_echo"
    ) as sub:
        # Request one POSITION_TARGET_GLOBAL_INT so this RPC is observable
        # even when that message isn't part of the operator's stream set.
        # Sent after the subscription is installed so the echo can't race
        # ahead of the waiter.
        _send_command_long(
            mav,
            target_system,
            target_component,
            mavlink_dialect.MAV_CMD_REQUEST_MESSAGE,
            float(mavlink_dialect.MAVLINK_MSG_ID_POSITION_TARGET_GLOBAL_INT),
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                msg = sub.get(timeout=remaining)
            except queue.Empty:
                continue
            seen_any = True
            if (
                abs(int(msg.lat_int) - target_lat_e7) <= tol
                and abs(int(msg.lon_int) - target_lon_e7) <= tol
            ):
                return (
                    CommandResult.COMMAND_RESULT_ACCEPTED,
                    f"POSITION_TARGET_GLOBAL_INT matched within {tol} degE7",
                )
    if seen_any:
        return (
            CommandResult.COMMAND_RESULT_NOT_OBSERVABLE,
            "POSITION_TARGET_GLOBAL_INT did not match target within "
            f"{timeout:g}s; autopilot may have rejected silently",
        )
    return (
        CommandResult.COMMAND_RESULT_NOT_OBSERVABLE,
        "no POSITION_TARGET_GLOBAL_INT echo within "
        f"{timeout:g}s despite requesting it; the autopilot may not support "
        "MAV_CMD_REQUEST_MESSAGE — call set_message_interval to stream "
        "POSITION_TARGET_GLOBAL_INT for observability",
    )


# ---------------------------------------------------------------------------
# set_steering_order: a standing heading hold (#264)
# ---------------------------------------------------------------------------
#
# ArduPilot Rover (Rover-4.5 and master) holds a heading in GUIDED through
# SET_ATTITUDE_TARGET with the body yaw rate ignored: the quaternion's yaw is
# the heading, and `thrust` (-1..1) is a fraction of the mode's default speed,
# WP_SPEED. Three properties of that path shape everything below:
#
#   - It is SILENTLY IGNORED outside GUIDED, and nothing acknowledges it, so
#     the mode is checked here rather than left to an ACK that never comes.
#   - The target EXPIRES after 3 s ("target not received last 3secs,
#     stopping"), so a standing order is re-sent every STEERING_RESEND_S.
#   - While a heading is held, MAV_CMD_DO_CHANGE_SPEED fails, so a
#     set_cruise_speed during a hold re-targets the hold's thrust instead.
#
# MAV_CMD_NAV_SET_YAW_SPEED would be acknowledged, but it is deprecated in
# Rover-4.5 and gone from Rover on master. Rover has no course-over-ground
# hold, so that frame is refused rather than substituted (the contract's rule).

#: How often a held heading is re-sent: a third of Rover's 3 s timeout.
STEERING_RESEND_S = 1.0

_STEERING_TYPE_MASK = (
    mavlink_dialect.ATTITUDE_TARGET_TYPEMASK_BODY_ROLL_RATE_IGNORE
    | mavlink_dialect.ATTITUDE_TARGET_TYPEMASK_BODY_PITCH_RATE_IGNORE
    | mavlink_dialect.ATTITUDE_TARGET_TYPEMASK_BODY_YAW_RATE_IGNORE
)


def _steering_attitude_target(heading_deg: float, thrust: float) -> dict:
    """SET_ATTITUDE_TARGET fields that hold `heading_deg` at `thrust`.

    Yaw-only quaternion in NED, the three body rates ignored (so Rover takes
    the heading from the quaternion, not a turn rate), throttle not ignored
    (Rover drops the whole message when it is).
    """
    half = math.radians(heading_deg) / 2.0
    return {
        "type_mask": _STEERING_TYPE_MASK,
        "q": [math.cos(half), 0.0, 0.0, math.sin(half)],
        "thrust": max(-1.0, min(1.0, float(thrust))),
    }


def _vehicle_component(args, target_component: int) -> Tuple[int, int]:
    """The (system, component) of the autopilot that orders are sent to."""
    return args.target_system, _autopilot_component(target_component)


class SteeringHold:
    """One standing heading order, re-sent until replaced or ended.

    `start` sends the first target at once (so it is on the wire before the
    RPC replies) and keeps re-sending it. The hold ends on `stop` -- another
    navigation order, a mode change, arming, an emergency stop -- and, through
    `hook`, on the first HEARTBEAT that says the vehicle left GUIDED or
    disarmed, so that it cannot resume on a later return to GUIDED.
    """

    def __init__(self, mav, args, interval_s=STEERING_RESEND_S):
        self._mav = mav
        self._args = args
        self._interval_s = interval_s
        self._lock = threading.Lock()
        self._target = None  # (heading_deg, thrust, target_component)
        self._wake = threading.Event()
        self._closed = False
        self._thread: Optional[threading.Thread] = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._target is not None

    @property
    def target(self):
        with self._lock:
            return self._target

    def hook(self, _mav_conn, msg) -> None:
        """Message hook: end the hold once the vehicle is no longer following
        it. Runs after the dispatch hook, which records the mode it reads."""
        target = self.target
        if target is None or msg.get_type() != "HEARTBEAT":
            return
        vehicle = _vehicle_component(self._args, target[2])
        mode = _MODE_BY_COMPONENT.get(vehicle)
        if mode is not None and mode != "GUIDED":
            self.stop(f"vehicle left GUIDED (now {mode})")
        elif _ARMED_BY_COMPONENT.get(vehicle) is False:
            self.stop("vehicle disarmed")

    def start(self, heading_deg: float, thrust: float, target_component: int) -> None:
        with self._lock:
            replaced = self._target
            self._target = (float(heading_deg), float(thrust), target_component)
        if replaced is not None:
            logger.info(
                "steering hold %.1f° replaced by %.1f°", replaced[0], heading_deg
            )
        self._send()
        self._ensure_thread()

    def retarget_thrust(self, thrust: float) -> None:
        with self._lock:
            if self._target is None:
                return
            heading, _, comp = self._target
            self._target = (heading, float(thrust), comp)
        self._send()

    def stop(self, reason: str) -> None:
        with self._lock:
            ended = self._target
            self._target = None
        if ended is not None:
            logger.info("steering hold %.1f° ended: %s", ended[0], reason)

    def close(self) -> None:
        self.stop("connector shutting down")
        self._closed = True
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval_s + 1.0)

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="mavlink-steering-hold", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        while not self._closed:
            self._wake.wait(self._interval_s)
            self._wake.clear()
            if self._closed:
                return
            try:
                self._send()
            except Exception:  # noqa: BLE001
                logger.exception("steering hold: resend failed")

    def _send(self) -> None:
        # Sent under the lock, so that nothing goes out after stop() returns:
        # a late heading would displace the order that ended the hold.
        with self._lock:
            if self._target is None:
                return
            heading, thrust, comp = self._target
            fields = _steering_attitude_target(heading, thrust)
            system, component = _vehicle_component(self._args, comp)
            self._mav.mav.set_attitude_target_send(
                int(time.monotonic() * 1000) & 0xFFFFFFFF,
                system,
                component,
                fields["type_mask"],
                fields["q"],
                0.0,
                0.0,
                0.0,
                fields["thrust"],
            )


def _end_steering_hold(args, reason: str) -> None:
    """End a standing steering order, if there is one."""
    hold = getattr(args, "_steering_hold", None)
    if hold is not None:
        hold.stop(reason)


def _wp_speed_mps(mav, args, target_component: int) -> Optional[float]:
    """WP_SPEED, the speed thrust 1.0 means in GUIDED. Read once, then cached."""
    cached = getattr(args, "_wp_speed_mps", None)
    if cached is not None:
        return cached
    got = _read_params_typed(
        mav, args.target_system, target_component, ["WP_SPEED"], timeout=3.0
    )
    value = got.get("WP_SPEED")
    if value is None or not value[0] > 0:
        return None
    args._wp_speed_mps = float(value[0])
    return args._wp_speed_mps


def _steering_thrust(mav, args, target_component: int) -> Tuple[float, str]:
    """The thrust a heading hold uses: the last cruise speed as a fraction of
    WP_SPEED, capped at 1; WP_SPEED itself (1.0) when no cruise speed is set."""
    cruise = getattr(args, "_cruise_speed_mps", None)
    if cruise is None:
        return 1.0, "at WP_SPEED (no set_cruise_speed yet)"
    wp = _wp_speed_mps(mav, args, target_component)
    if wp is None:
        return (
            1.0,
            "at WP_SPEED (WP_SPEED unreadable, so the cruise speed was not applied)",
        )
    thrust = cruise / wp
    if abs(thrust) > 1.0:
        thrust = max(-1.0, min(1.0, thrust))
        return thrust, f"capped at WP_SPEED={wp:g} m/s (cruise speed {cruise:g} m/s)"
    return thrust, f"at the cruise speed {cruise:g} m/s"


def _handle_set_cruise_speed(mav, args, op: RpcOp, target_component: int) -> None:
    req = SetCruiseSpeedRequest()
    req.ParseFromString(op.request_bytes)
    if req.speed_frame != SpeedFrame.SPEED_FRAME_OVER_GROUND:
        # ArduPilot Rover holds a ground speed (GPS or wheel encoders); it
        # has no water-speed loop to hand a through-water order to.
        op.query.reply(
            op.reply_key,
            SetCruiseSpeedResponse(
                result=CommandResult.COMMAND_RESULT_UNSUPPORTED,
                detail="ArduPilot holds ground speed only",
            ).SerializeToString(),
        )
        return
    speed = float(req.speed_mps)

    hold = getattr(args, "_steering_hold", None)
    if hold is not None and hold.active:
        # Rover fails DO_CHANGE_SPEED while it holds a heading, so the speed
        # goes into the held target's thrust instead.
        wp = _wp_speed_mps(mav, args, target_component)
        if wp is None:
            result = CommandResult.COMMAND_RESULT_FAILED
            detail = "WP_SPEED unreadable, so the heading hold's speed cannot be set"
        elif abs(speed) > wp:
            result = CommandResult.COMMAND_RESULT_UNSUPPORTED
            detail = (
                f"a heading hold on ArduPilot Rover cannot exceed WP_SPEED={wp:g} m/s; "
                "raise WP_SPEED or end the hold"
            )
        else:
            hold.retarget_thrust(speed / wp)
            args._cruise_speed_mps = speed
            result = CommandResult.COMMAND_RESULT_ACCEPTED
            detail = f"applied to the heading hold ({speed:g} of WP_SPEED={wp:g} m/s)"
        op.query.reply(
            op.reply_key,
            SetCruiseSpeedResponse(
                result=result, raw_autopilot_result=-1, detail=detail
            ).SerializeToString(),
        )
        return

    cmd = mavlink_dialect.MAV_CMD_DO_CHANGE_SPEED
    _send_command_long(
        mav,
        args.target_system,
        target_component,
        cmd,
        1.0,  # speed_type: ground
        float(req.speed_mps),
        -1.0,  # throttle: -1 = no change
        0.0,
    )
    result, raw, detail = _wait_command_ack(mav, cmd, timeout=2.0)
    if result == CommandResult.COMMAND_RESULT_ACCEPTED:
        # Remembered so a later heading hold keeps this speed.
        args._cruise_speed_mps = speed
    op.query.reply(
        op.reply_key,
        SetCruiseSpeedResponse(
            result=result, raw_autopilot_result=raw, detail=detail
        ).SerializeToString(),
    )


def _handle_set_steering_order(mav, args, op: RpcOp, target_component: int) -> None:
    req = SetSteeringOrderRequest()
    req.ParseFromString(op.request_bytes)
    frame = req.order.WhichOneof("frame")
    if frame is None:
        op.reply_err(
            "set_steering_order: no frame set (course_over_ground_deg or heading_deg)"
        )
        return

    def reply(result, detail):
        op.query.reply(
            op.reply_key,
            SetSteeringOrderResponse(
                result=result, raw_autopilot_result=-1, detail=detail
            ).SerializeToString(),
        )

    if frame == "course_over_ground_deg":
        reply(
            CommandResult.COMMAND_RESULT_UNSUPPORTED,
            "ArduPilot Rover has no course-over-ground hold; send heading_deg",
        )
        return

    # How to turn (#316). Rover's attitude target turns the shortest way at its
    # own rate, so an order that names a rate, a radius or a side it would
    # have to take is refused rather than silently carried out another way.
    turn = req.order.WhichOneof("turn")
    if turn is not None:
        reply(
            CommandResult.COMMAND_RESULT_UNSUPPORTED,
            f"ArduPilot Rover turns at its own rate; {turn} cannot be held",
        )
        return
    if req.order.turn_direction != TurnDirection.TURN_DIRECTION_SHORTEST:
        reply(
            CommandResult.COMMAND_RESULT_UNSUPPORTED,
            "ArduPilot Rover always turns the shortest way; a forced side cannot be held",
        )
        return

    heading = float(req.order.heading_deg)
    if not (math.isfinite(heading) and 0.0 <= heading < 360.0):
        op.reply_err(f"set_steering_order: heading_deg {heading} is outside [0, 360)")
        return

    vehicle = _vehicle_component(args, target_component)
    if (
        _AUTOPILOT_BY_COMPONENT.get(vehicle)
        != mavlink_dialect.MAV_AUTOPILOT_ARDUPILOTMEGA
        or getattr(args, "_vehicle_type", None) not in _ROVER_TYPES
    ):
        # Not only unsupported elsewhere but dangerous: ArduPilot Copter reads
        # thrust as a climb rate, so a held heading would climb at full speed.
        reply(
            CommandResult.COMMAND_RESULT_UNSUPPORTED,
            "a heading hold is supported on ArduPilot Rover only",
        )
        return

    mode = _MODE_BY_COMPONENT.get(vehicle)
    if mode != "GUIDED":
        # Rover ignores SET_ATTITUDE_TARGET outside GUIDED without a word.
        reply(
            CommandResult.COMMAND_RESULT_TEMPORARILY_REJECTED,
            f"vehicle is in {mode or 'an unknown mode'}; set GUIDED first",
        )
        return
    if not _ARMED_BY_COMPONENT.get(vehicle):
        # The next HEARTBEAT would end the hold.
        reply(
            CommandResult.COMMAND_RESULT_TEMPORARILY_REJECTED,
            "vehicle is not armed; arm first",
        )
        return

    hold = args._steering_hold
    thrust, speed_note = _steering_thrust(mav, args, target_component)
    hold.start(heading, thrust, target_component)
    # As in set_control_mapping: a STOP may have latched while this call was
    # past the guard. Either its cut ended this hold or this check does.
    estop: Optional[EmergencyStopLatch] = getattr(args, "_estop", None)
    if estop is not None and estop.latched:
        hold.stop("emergency stop")
        op.reply_err("emergency stop latched", ErrorResponse.Code.INVALID_STATE)
        return
    reply(
        CommandResult.COMMAND_RESULT_NOT_OBSERVABLE,
        f"holding heading {heading:g}° {speed_note}, re-sent every "
        f"{STEERING_RESEND_S:g} s; SET_ATTITUDE_TARGET is not acknowledged, "
        "so confirm on heading_true_north_deg",
    )


def _handle_arm(mav, args, op: RpcOp, target_component: int) -> None:
    req = ArmRequest()
    req.ParseFromString(op.request_bytes)
    _end_steering_hold(args, "arm" if req.arm else "disarm")
    _send_arm_disarm(mav, args.target_system, target_component, bool(req.arm))
    result, raw, detail = _wait_command_ack(
        mav, mavlink_dialect.MAV_CMD_COMPONENT_ARM_DISARM, timeout=2.0
    )
    op.query.reply(
        op.reply_key,
        ArmResponse(
            result=result, raw_autopilot_result=raw, detail=detail
        ).SerializeToString(),
    )


def _handle_set_mode(mav, args, op: RpcOp, target_component: int) -> None:
    req = SetModeRequest()
    req.ParseFromString(op.request_bytes)
    if not req.mode:
        op.reply_err("set_mode: mode is empty")
        return
    mode_map = mav.mode_mapping() or {}
    mode_id = mode_map.get(req.mode.upper())
    if mode_id is None:
        known = sorted(mode_map.keys())
        op.reply_err(f"set_mode: unknown mode {req.mode!r}; known: {known}")
        return
    _end_steering_hold(args, f"set_mode {req.mode.upper()}")
    # MAV_CMD_DO_SET_MODE: param1 = base_mode flags (CUSTOM_MODE_ENABLED
    # bit set), param2 = autopilot's custom_mode number, param3 = custom
    # sub-mode (unused on ArduPilot). This path gives us a COMMAND_ACK,
    # which the legacy SET_MODE message does not.
    cmd = mavlink_dialect.MAV_CMD_DO_SET_MODE
    _send_command_long(
        mav,
        args.target_system,
        target_component,
        cmd,
        float(mavlink_dialect.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED),
        float(mode_id),
        0.0,
    )
    result, raw, detail = _wait_command_ack(mav, cmd, timeout=2.0)
    # Best-effort observation of the mode the autopilot now reports.
    # HEARTBEAT is ~1 Hz so wait a bit longer than that. Using subscribe()
    # rather than recv_match means the telemetry dispatch hook also sees
    # every HEARTBEAT during this window — no stalled vehicle_mode
    # publishing while a set_mode RPC is in flight.
    mode_actual = ""
    hb_deadline = time.monotonic() + 1.5
    with subscribe(mav, types=("HEARTBEAT",), name="set_mode_hb") as sub:
        while time.monotonic() < hb_deadline:
            try:
                hb = sub.get(timeout=hb_deadline - time.monotonic())
            except queue.Empty:
                break
            # Reverse-lookup the mode name from the autopilot's custom_mode.
            for name, num in mode_map.items():
                if num == hb.custom_mode:
                    mode_actual = name
                    break
            if mode_actual:
                break
    op.query.reply(
        op.reply_key,
        SetModeResponse(
            result=result,
            raw_autopilot_result=raw,
            detail=detail,
            mode_actual=mode_actual,
        ).SerializeToString(),
    )


# MAV_TYPE values ArduPilot Rover reports. Rover holds a heading, and does not
# compile MAV_CMD_DO_FLIGHTTERMINATION. emergency_stop force-disarms these instead
# of sending a flight-termination command that would always reply
# UNSUPPORTED — i.e. a silent no-op on a safety-critical RPC.
_ROVER_TYPES = frozenset(
    {
        mavlink_dialect.MAV_TYPE_GROUND_ROVER,
        mavlink_dialect.MAV_TYPE_SURFACE_BOAT,
    }
)


# The cut is retried until the autopilot accepts it: a lost frame on a lossy
# link must not leave the vehicle armed behind a LATCHED state.
_CUT_ATTEMPTS = 3
_CUT_ACK_TIMEOUT_S = 1.0
# With the cut's worst case (3 s) this keeps a stop's reply inside the 5 s a
# stopper waits.
_HOLD_ATTEMPTS = 2
_HOLD_ACK_TIMEOUT_S = 0.75


def _cut_outputs(mav, args, target_component: int):
    """Cut the autopilot's outputs, retrying until accepted (at most
    ``_CUT_ATTEMPTS`` times). Returns the last (CommandResult, raw, detail)
    and logs an error if the cut was never accepted."""
    for attempt in range(1, _CUT_ATTEMPTS + 1):
        result, raw, detail = _cut_outputs_once(mav, args, target_component)
        if result == CommandResult.COMMAND_RESULT_ACCEPTED:
            return result, raw, detail
        logger.warning(
            "Emergency stop cut attempt %d/%d not accepted: %s",
            attempt,
            _CUT_ATTEMPTS,
            detail,
        )
    logger.error(
        "Emergency stop cut NOT accepted after %d attempts; the vehicle may "
        "still be armed. Stop again to retry. Last outcome: %s",
        _CUT_ATTEMPTS,
        detail,
    )
    return result, raw, detail


def _cut_outputs_once(mav, args, target_component: int):
    """One cut command and its ACK. Returns (CommandResult, raw, detail)."""
    vehicle_type = getattr(args, "_vehicle_type", None)
    if vehicle_type in _ROVER_TYPES:
        # ArduPilot Rover (ground rover / surface boat) does not implement
        # MAV_CMD_DO_FLIGHTTERMINATION — it would always reply UNSUPPORTED,
        # making emergency_stop a silent no-op. Force-disarm instead: cuts
        # motor outputs immediately and bypasses the disarm checks.
        cmd = mavlink_dialect.MAV_CMD_COMPONENT_ARM_DISARM
        _send_arm_disarm(
            mav, args.target_system, target_component, arm=False, force=True
        )
        result, raw, ack_detail = _wait_command_ack(
            mav, cmd, timeout=_CUT_ACK_TIMEOUT_S
        )
        detail = "rover/boat: force-disarm (COMPONENT_ARM_DISARM force)"
        if ack_detail:
            detail = f"{detail}; {ack_detail}"
    else:
        cmd = mavlink_dialect.MAV_CMD_DO_FLIGHTTERMINATION
        _send_command_long(
            mav,
            args.target_system,
            target_component,
            cmd,
            1.0,
        )
        result, raw, detail = _wait_command_ack(mav, cmd, timeout=_CUT_ACK_TIMEOUT_S)
    return result, raw, detail


def _hold_after_cut(mav, args, target_component: int) -> None:
    """Leave any mode that follows an order, so a mission or target accepted
    before the stop cannot resume on re-arming (spec §1 rules 6 and 8).
    Rover/boat only: the other classes get flight termination. Never raises,
    and runs after the cut, so it can neither delay nor fail it."""
    if getattr(args, "_vehicle_type", None) not in _ROVER_TYPES:
        return
    detail = "the autopilot has no HOLD mode"
    try:
        mode_id = (mav.mode_mapping() or {}).get("HOLD")
        if isinstance(mode_id, int):
            cmd = mavlink_dialect.MAV_CMD_DO_SET_MODE
            for _ in range(_HOLD_ATTEMPTS):
                _send_command_long(
                    mav,
                    args.target_system,
                    target_component,
                    cmd,
                    float(mavlink_dialect.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED),
                    float(mode_id),
                )
                result, _, detail = _wait_command_ack(
                    mav, cmd, timeout=_HOLD_ACK_TIMEOUT_S
                )
                if result == CommandResult.COMMAND_RESULT_ACCEPTED:
                    return
                detail = detail or f"result {CommandResult.Name(result)}"
    except Exception:  # noqa: BLE001
        logger.exception("Emergency stop: switching to HOLD failed")
        detail = "see the exception above"
    logger.error(
        "Emergency stop: HOLD mode NOT confirmed (%s); an order accepted before "
        "the stop may resume after reset and arming. Stop again to retry.",
        detail,
    )


def _check_control_config(config: ControlConfig) -> None:
    """What mavlink2keelson needs of a control config, beyond the SDK's
    checks: only the axes it drives, all in one group, and that group gating
    set_control_mapping (otherwise anyone could connect streams to them)."""
    with_axes = [g for g in config.groups.values() if g.axes]
    for group in with_axes:
        unknown = set(group.axes) - set(RECOGNISED_AXES)
        if unknown:
            raise ControlConfigError(
                f"groups.{group.name}.axes: {sorted(unknown)} not driven by "
                f"mavlink2keelson; recognised: {sorted(RECOGNISED_AXES)}"
            )
    if len(with_axes) > 1:
        raise ControlConfigError(
            "mavlink2keelson drives one RC override: put every axis in one group"
        )
    if with_axes and not with_axes[0].gates("vehicle_control/v1/set_control_mapping"):
        raise ControlConfigError(
            f"groups.{with_axes[0].name}.procedures must list "
            f"vehicle_control/v1/set_control_mapping"
        )


def _make_estop_cut(mav, args, target_component: int, control_axis_state):
    """The latch's cut action: drop every control-axis connection, cut the
    autopilot's outputs, then leave any mode that follows an order. Safe to
    repeat."""

    def _cut() -> None:
        _end_steering_hold(args, "emergency stop")
        ownership = getattr(args, "_ownership", None)
        if ownership is not None:
            ownership.disconnect_all()
        else:
            control_axis_state.set_mapping(ControlAxisMapping())
        _cut_outputs(mav, args, target_component)
        _hold_after_cut(mav, args, target_component)

    return _cut


def _handle_emergency_stop(mav, args, op: RpcOp, target_component: int) -> None:
    """Legacy vehicle_lifecycle/v1 emergency_stop (deprecated; use
    emergency_stop/v1). Latches the same latch if it is clear, so a STOP
    latched through emergency_stop/v1 keeps its request_id, then cuts for the
    reply's outcome."""
    EmergencyStopRequest().ParseFromString(op.request_bytes)
    estop: Optional[EmergencyStopLatch] = getattr(args, "_estop", None)
    if estop is not None and not estop.latched:
        estop.trigger(uuid.uuid4().hex)
    result, raw, detail = _cut_outputs(mav, args, target_component)
    op.query.reply(
        op.reply_key,
        EmergencyStopResponse(
            result=result, raw_autopilot_result=raw, detail=detail
        ).SerializeToString(),
    )


def _handle_save_params(mav, args, op: RpcOp, target_component: int) -> None:
    SaveParamsRequest().ParseFromString(op.request_bytes)
    # MAV_CMD_PREFLIGHT_STORAGE: param1=1 (write params), others -1 (ignore).
    cmd = mavlink_dialect.MAV_CMD_PREFLIGHT_STORAGE
    _send_command_long(
        mav,
        args.target_system,
        target_component,
        cmd,
        1.0,
        -1.0,
        -1.0,
        -1.0,
    )
    result, raw, detail = _wait_command_ack(mav, cmd, timeout=3.0)
    op.query.reply(
        op.reply_key,
        SaveParamsResponse(
            result=result, raw_autopilot_result=raw, detail=detail
        ).SerializeToString(),
    )


def _handle_clear_mission(mav, args, op: RpcOp, target_component: int) -> None:
    ClearMissionRequest().ParseFromString(op.request_bytes)
    mav.mav.mission_clear_all_send(
        args.target_system,
        _autopilot_component(target_component),
    )
    # MISSION_CLEAR_ALL is replied to with MISSION_ACK (MAV_MISSION_RESULT),
    # not COMMAND_ACK.
    result, raw, detail = _wait_mission_ack(mav, timeout=3.0)
    if result == CommandResult.COMMAND_RESULT_ACCEPTED:
        _set_cached_mission(Mission())
    op.query.reply(
        op.reply_key,
        ClearMissionResponse(
            result=result, raw_autopilot_result=raw, detail=detail
        ).SerializeToString(),
    )


def _handle_set_current_waypoint(mav, args, op: RpcOp, target_component: int) -> None:
    req = SetCurrentWaypointRequest()
    req.ParseFromString(op.request_bytes)
    expected = int(req.seq)

    # MISSION_SET_CURRENT has no COMMAND_ACK; ArduPilot confirms by
    # emitting MISSION_CURRENT with the new seq. It also *streams*
    # MISSION_CURRENT at a low periodic rate, so the first frame seen
    # after the command may still carry the pre-command seq — a stale
    # read that the old code mistook for a NOT_OBSERVABLE failure under
    # fast back-to-back calls. Subscribe *before* sending (so a fast
    # confirmation can't slip past between send and subscribe) and skip
    # non-matching frames until the expected seq shows up or the deadline
    # passes.
    timeout = 2.0
    deadline = time.monotonic() + timeout
    last_seen: int | None = None
    with subscribe(mav, types=("MISSION_CURRENT",), name="mission_current") as sub:
        mav.mav.mission_set_current_send(
            args.target_system,
            _autopilot_component(target_component),
            expected,
        )
        while last_seen != expected:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                last_seen = int(sub.get(timeout=remaining).seq)
            except queue.Empty:
                break

    if last_seen == expected:
        result = CommandResult.COMMAND_RESULT_ACCEPTED
        detail = ""
        seq_actual = expected
    elif last_seen is None:
        result = CommandResult.COMMAND_RESULT_NOT_OBSERVABLE
        detail = f"no MISSION_CURRENT observed within {timeout:g}s"
        seq_actual = 0
    else:
        result = CommandResult.COMMAND_RESULT_NOT_OBSERVABLE
        detail = (
            f"MISSION_CURRENT still reports seq={last_seen} after "
            f"{timeout:g}s, requested {expected}"
        )
        seq_actual = last_seen
    op.query.reply(
        op.reply_key,
        SetCurrentWaypointResponse(
            result=result,
            raw_autopilot_result=-1,
            detail=detail,
            seq_actual=int(seq_actual),
        ).SerializeToString(),
    )


def _handle_enable_geofence(mav, args, op: RpcOp, target_component: int) -> None:
    req = EnableGeofenceRequest()
    req.ParseFromString(op.request_bytes)
    cmd = mavlink_dialect.MAV_CMD_DO_FENCE_ENABLE
    _send_command_long(
        mav,
        args.target_system,
        target_component,
        cmd,
        1.0 if req.enabled else 0.0,
    )
    result, raw, detail = _wait_command_ack(mav, cmd, timeout=2.0)
    op.query.reply(
        op.reply_key,
        EnableGeofenceResponse(
            result=result, raw_autopilot_result=raw, detail=detail
        ).SerializeToString(),
    )


# ---- VehicleControl: live reconfiguration of manual_control axes ----


def _confirmed_sysid_mygcs_mismatch(
    mav, args: argparse.Namespace, target_component: int
) -> Optional[int]:
    """Live re-read of ``SYSID_MYGCS`` for the set_control_mapping guard.

    Returns the autopilot's ``SYSID_MYGCS`` when it reports the param AND it
    differs from ``--source-system`` — a *confirmed* GCS-authority mismatch,
    meaning ArduPilot will silently drop this connector's
    ``RC_CHANNELS_OVERRIDE`` so the mapping cannot drive the vehicle.

    Returns ``None`` for every "cannot confirm a problem" case: ``tlog:``
    replay (no live autopilot to query), an autopilot that doesn't expose
    ``SYSID_MYGCS`` (PX4, or a dropped ``PARAM_VALUE`` on a lossy link), or a
    value that matches. The mapping is allowed through in all of those.

    Re-read live (not cached from the startup check) so an operator who fixes
    ``SYSID_MYGCS`` on the autopilot after boot isn't rejected on stale data —
    and vice versa. Cheap to do here: set_control_mapping is a rare operator
    action, not a hot path, and _read_params uses the recv-thread-safe
    subscribe() path."""
    if args.mavlink_url.startswith("tlog:"):
        return None
    params = _read_params(
        mav,
        args.target_system,
        _autopilot_component(target_component),
        ("SYSID_MYGCS",),
        timeout=5.0,
    )
    if "SYSID_MYGCS" not in params:
        return None
    sysid_mygcs = int(params["SYSID_MYGCS"])
    if sysid_mygcs == args.source_system:
        return None
    return sysid_mygcs


def _handle_set_control_mapping(
    mav,
    args,
    op: RpcOp,
    target_component: int,
) -> None:
    req = ControlAxisMapping()
    req.ParseFromString(op.request_bytes)
    # GCS-authority guard: a mapping is worthless if ArduPilot will silently
    # drop our RC_CHANNELS_OVERRIDE. Re-read SYSID_MYGCS live and refuse on a
    # confirmed mismatch rather than ack a mapping that can't drive the
    # vehicle. PX4 / tlog / unreadable param -> not confirmed -> allow.
    sysid_mygcs = _confirmed_sysid_mygcs_mismatch(mav, args, target_component)
    if sysid_mygcs is not None:
        op.reply_err(
            f"set_control_mapping: --source-system {args.source_system} does "
            f"not match the autopilot's SYSID_MYGCS {sysid_mygcs}; ArduPilot "
            f"will silently drop RC_CHANNELS_OVERRIDE, so this mapping would "
            f"not drive the vehicle. Restart with --source-system "
            f"{sysid_mygcs} (or set SYSID_MYGCS={args.source_system} on the "
            f"autopilot).",
        )
        return
    control_axis_state = args._control_axis_state
    ownership: Optional[ControlOwnership] = getattr(args, "_ownership", None)
    try:
        if ownership is not None:
            # Recorded by the ownership, and refused if the caller lost
            # control while the SYSID_MYGCS read above ran.
            ownership.set_mapping(
                ownership.group_for("vehicle_control/v1/set_control_mapping"),
                req,
                op.caller,
            )
        else:
            control_axis_state.set_mapping(req)
    except PermissionError as exc:
        op.reply_err(
            f"set_control_mapping: {exc}", ErrorResponse.Code.PERMISSION_DENIED
        )
        return
    except ValueError as exc:
        op.reply_err(f"set_control_mapping: {exc}", ErrorResponse.Code.INVALID_ARGUMENT)
        return
    # A STOP may have latched while this call was past the guard (the
    # SYSID_MYGCS read above takes time). The latch is set before its cut
    # runs, so either the cut cleared this mapping or this check sees the
    # latch: a mapping never survives a STOP into the reset.
    estop: Optional[EmergencyStopLatch] = getattr(args, "_estop", None)
    if estop is not None and estop.latched:
        if ownership is not None:
            ownership.disconnect_all()
        else:
            control_axis_state.set_mapping(ControlAxisMapping())
        op.reply_err("emergency stop latched", ErrorResponse.Code.INVALID_STATE)
        return
    op.query.reply(op.reply_key, ControlAxisMappingAck().SerializeToString())


def _handle_get_control_mapping(
    mav,
    args,
    op: RpcOp,
    target_component: int,
) -> None:
    control_axis_state = args._control_axis_state
    op.query.reply(
        op.reply_key,
        control_axis_state.get_mapping().SerializeToString(),
    )


# ---- Mission / fence upload + download RPCs -----------------------------


def _handle_upload_mission(mav, args, op: RpcOp, target_component: int) -> None:
    req = Mission()
    req.ParseFromString(op.request_bytes)
    try:
        items = _mission_to_wire(req)
    except ValueError as exc:
        op.reply_err(f"upload_mission: {exc}")
        return
    accepted, raw_mission_result, error = _upload_mission_items(
        mav,
        args.target_system,
        target_component,
        items,
        mission_type=0,
    )
    if accepted:
        _set_cached_mission(req)
    op.query.reply(
        op.reply_key,
        MissionUploadResponse(
            result=(
                _command_result_from_mission_result(raw_mission_result)
                if accepted or raw_mission_result >= 0
                else CommandResult.COMMAND_RESULT_TIMEOUT
            ),
            raw_autopilot_result=raw_mission_result,
            detail=error,
        ).SerializeToString(),
    )


def _handle_download_mission(mav, args, op: RpcOp, target_component: int) -> None:
    items = _download_mission_items(
        mav,
        args.target_system,
        target_component,
        mission_type=0,
    )
    try:
        resp = _wire_to_mission(items)
    except ValueError as exc:
        op.reply_err(f"download_mission: {exc}")
        return
    _set_cached_mission(resp)
    op.query.reply(op.reply_key, resp.SerializeToString())


def _handle_upload_geofence(mav, args, op: RpcOp, target_component: int) -> None:
    req = Geofence()
    req.ParseFromString(op.request_bytes)
    try:
        items = _geofence_to_wire(req)
    except ValueError as exc:
        op.reply_err(f"upload_geofence: {exc}")
        return
    ceiling_rel = None
    if req.HasField("altitude_max"):
        ceiling_rel, why = _height_above_home(mav, req.altitude_max)
        if ceiling_rel is None:
            op.reply_err(f"upload_geofence: altitude_max: {why}")
            return
    accepted, raw_mission_result, error = _upload_mission_items(
        mav,
        args.target_system,
        target_component,
        items,
        mission_type=1,
    )
    if accepted and ceiling_rel is not None:
        ceiling_error = _set_fence_ceiling(
            mav, args.target_system, target_component, ceiling_rel
        )
        if ceiling_error:
            op.query.reply(
                op.reply_key,
                GeofenceUploadResponse(
                    result=CommandResult.COMMAND_RESULT_FAILED,
                    raw_autopilot_result=raw_mission_result,
                    detail=f"zones uploaded, but the ceiling was not set: "
                    f"{ceiling_error}",
                ).SerializeToString(),
            )
            return
    op.query.reply(
        op.reply_key,
        GeofenceUploadResponse(
            result=(
                _command_result_from_mission_result(raw_mission_result)
                if accepted or raw_mission_result >= 0
                else CommandResult.COMMAND_RESULT_TIMEOUT
            ),
            raw_autopilot_result=raw_mission_result,
            detail=error,
        ).SerializeToString(),
    )


# ---- VehicleFlight RPCs (aircraft only) ----------------------------------

# MAV_TYPE values that fly. vehicle_flight/v1 is served only to these: a boat
# or rover serving take-off and land would advertise controls it cannot honour.
_AIRCRAFT_TYPES = frozenset(
    getattr(mavlink_dialect, name)
    for name in (
        "MAV_TYPE_FIXED_WING",
        "MAV_TYPE_QUADROTOR",
        "MAV_TYPE_COAXIAL",
        "MAV_TYPE_HELICOPTER",
        "MAV_TYPE_HEXAROTOR",
        "MAV_TYPE_OCTOROTOR",
        "MAV_TYPE_TRICOPTER",
        "MAV_TYPE_VTOL_TAILSITTER_DUOROTOR",
        "MAV_TYPE_VTOL_TAILSITTER_QUADROTOR",
        "MAV_TYPE_VTOL_TILTROTOR",
        "MAV_TYPE_VTOL_FIXEDROTOR",
        "MAV_TYPE_VTOL_TAILSITTER",
        "MAV_TYPE_VTOL_TILTWING",
        "MAV_TYPE_DODECAROTOR",
        "MAV_TYPE_DECAROTOR",
    )
    if hasattr(mavlink_dialect, name)
)


def _home_altitude_msl(mav, timeout: float = 2.0) -> Optional[float]:
    """Home's height above MSL, from one GLOBAL_POSITION_INT: its ``alt`` is
    above MSL and its ``relative_alt`` above home, both in millimetres."""
    deadline = time.monotonic() + timeout
    with subscribe(mav, types=("GLOBAL_POSITION_INT",), name="home_alt") as sub:
        try:
            msg = sub.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            return None
        return (msg.alt - msg.relative_alt) / 1000.0


def _height_above_home(mav, altitude: Altitude) -> Tuple[Optional[float], str]:
    """``altitude`` as a height above home, which is what ArduPilot's take-off
    and fence ceiling take. Returns ``(metres, "")``, or ``(None, why)`` when
    it cannot be given that way: never a guess at an unnamed datum."""
    ref = altitude.reference
    if ref == VerticalReference.VERTICAL_REFERENCE_ABOVE_TAKEOFF:
        return altitude.value_m, ""
    if ref == VerticalReference.VERTICAL_REFERENCE_MSL:
        home = _home_altitude_msl(mav)
        if home is None:
            return None, "no GLOBAL_POSITION_INT within 2 s to find home above MSL"
        return altitude.value_m - home, ""
    if ref == VerticalReference.VERTICAL_REFERENCE_ABOVE_GROUND:
        return None, (
            "a height above ground cannot be given here; "
            "give it above MSL or above take-off"
        )
    return None, "the datum is unspecified; name one (MSL or above take-off)"


def _set_fence_ceiling(
    mav, target_system: int, target_component: int, height_above_home_m: float
) -> str:
    """Set FENCE_ALT_MAX and switch on the altitude fence (FENCE_TYPE bit 0).
    Returns "" when both writes are read back, else what failed."""
    if height_above_home_m <= 0:
        return f"the ceiling is {height_above_home_m:.1f} m above home, not above it"
    have = _read_params_typed(
        mav, target_system, target_component, ["FENCE_TYPE"], timeout=2.0
    )
    if "FENCE_TYPE" not in have:
        return "FENCE_TYPE could not be read"
    writes = (
        ("FENCE_ALT_MAX", float(height_above_home_m)),
        ("FENCE_TYPE", float(int(have["FENCE_TYPE"][0]) | 1)),
    )
    for name, value in writes:
        mav.mav.param_set_send(
            target_system,
            target_component,
            name.encode(),
            value,
            mavlink_dialect.MAV_PARAM_TYPE_REAL32,
        )
        got = _read_params_typed(
            mav, target_system, target_component, [name], timeout=2.0
        )
        if name not in got or abs(got[name][0] - value) > 0.01:
            return f"{name} = {value:g} was not confirmed"
    return ""


def _switch_mode(
    mav, args, target_component: int, names: Tuple[str, ...], reason: str
) -> Tuple[int, int, str, str]:
    """Switch to the first of ``names`` this vehicle has, as set_mode does.
    Returns ``(CommandResult, raw, detail, mode)``; UNSUPPORTED when it has
    none of them."""
    mode_map = mav.mode_mapping() or {}
    mode = next((n for n in names if n in mode_map), "")
    if not mode:
        return (
            CommandResult.COMMAND_RESULT_UNSUPPORTED,
            0,
            f"this vehicle has no {' / '.join(names)} mode",
            "",
        )
    _end_steering_hold(args, reason)
    cmd = mavlink_dialect.MAV_CMD_DO_SET_MODE
    _send_command_long(
        mav,
        args.target_system,
        target_component,
        cmd,
        float(mavlink_dialect.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED),
        float(mode_map[mode]),
        0.0,
    )
    result, raw, detail = _wait_command_ack(mav, cmd, timeout=2.0)
    return result, raw, detail, mode


def _handle_takeoff(mav, args, op: RpcOp, target_component: int) -> None:
    req = TakeoffRequest()
    req.ParseFromString(op.request_bytes)
    if not req.HasField("altitude"):
        op.reply_err("takeoff: altitude is required")
        return
    height, why = _height_above_home(mav, req.altitude)
    if height is None:
        op.reply_err(f"takeoff: {why}")
        return
    if height <= 0:
        op.reply_err(f"takeoff: {height:.1f} m above home is not a climb")
        return
    result, raw, detail, _ = _switch_mode(
        mav, args, target_component, ("GUIDED",), "takeoff"
    )
    if result != CommandResult.COMMAND_RESULT_ACCEPTED:
        op.query.reply(
            op.reply_key,
            TakeoffResponse(
                result=result,
                raw_autopilot_result=raw,
                detail=f"GUIDED: {detail}".strip(),
            ).SerializeToString(),
        )
        return
    # MAV_CMD_NAV_TAKEOFF: param7 is the height above home. A disarmed
    # vehicle is refused by the autopilot, and its ack says so.
    cmd = mavlink_dialect.MAV_CMD_NAV_TAKEOFF
    _send_command_long(
        mav,
        args.target_system,
        target_component,
        cmd,
        0.0,
        0.0,
        0.0,
        math.nan,
        0.0,
        0.0,
        float(height),
    )
    result, raw, detail = _wait_command_ack(mav, cmd, timeout=3.0)
    op.query.reply(
        op.reply_key,
        TakeoffResponse(
            result=result,
            raw_autopilot_result=raw,
            detail=detail or f"climbing to {height:.1f} m above home",
        ).SerializeToString(),
    )


def _handle_land(mav, args, op: RpcOp, target_component: int) -> None:
    req = LandRequest()
    req.ParseFromString(op.request_bytes)
    if req.HasField("position"):
        # Landing on a position is two steps (fly there, then land) with
        # no single ack between them; this connector lands straight below.
        op.query.reply(
            op.reply_key,
            LandResponse(
                result=CommandResult.COMMAND_RESULT_UNSUPPORTED,
                detail="this connector lands straight below: fly to the "
                "position with set_navigation_target first",
            ).SerializeToString(),
        )
        return
    result, raw, detail, mode = _switch_mode(
        mav, args, target_component, ("LAND", "QLAND"), "land"
    )
    op.query.reply(
        op.reply_key,
        LandResponse(
            result=result,
            raw_autopilot_result=raw,
            detail=detail or f"{mode}: landing straight below",
        ).SerializeToString(),
    )


def _handle_return_to_launch(mav, args, op: RpcOp, target_component: int) -> None:
    req = ReturnToLaunchRequest()
    req.ParseFromString(op.request_bytes)
    # Whether RTL lands is the autopilot's RTL_ALT_FINAL (0 = land, > 0 =
    # hover that high over home), not the command's. Honour `land` only
    # when it agrees, and say so when it does not.
    have = _read_params_typed(
        mav, args.target_system, target_component, ["RTL_ALT_FINAL"], timeout=2.0
    )
    if "RTL_ALT_FINAL" in have:
        lands = have["RTL_ALT_FINAL"][0] <= 0.0
        if lands != bool(req.land):
            op.query.reply(
                op.reply_key,
                ReturnToLaunchResponse(
                    result=CommandResult.COMMAND_RESULT_UNSUPPORTED,
                    detail=(
                        f"RTL_ALT_FINAL = {have['RTL_ALT_FINAL'][0]:g} makes RTL "
                        + (
                            "land at home, and this asked it to hover there: set "
                            "RTL_ALT_FINAL above 0, or fly home with "
                            "set_navigation_target"
                            if lands
                            else "hover over home, and this asked it to land: set "
                            "RTL_ALT_FINAL to 0, or call land once it is over home"
                        )
                    ),
                ).SerializeToString(),
            )
            return
    result, raw, detail, mode = _switch_mode(
        mav, args, target_component, ("RTL", "QRTL"), "return_to_launch"
    )
    op.query.reply(
        op.reply_key,
        ReturnToLaunchResponse(
            result=result,
            raw_autopilot_result=raw,
            detail=detail or f"{mode}: returning to home",
        ).SerializeToString(),
    )


def _handle_hold(mav, args, op: RpcOp, target_component: int) -> None:
    req = HoldRequest()
    req.ParseFromString(op.request_bytes)
    # BRAKE stops a multirotor where it is and keeps it there; a plane
    # has no BRAKE and circles in LOITER.
    result, raw, detail, mode = _switch_mode(
        mav, args, target_component, ("BRAKE", "LOITER", "QLOITER"), "hold"
    )
    op.query.reply(
        op.reply_key,
        HoldResponse(
            result=result,
            raw_autopilot_result=raw,
            detail=detail or f"{mode}: holding where it is",
        ).SerializeToString(),
    )


# Procedure name → handler function, grouped by the RPC interface each
# procedure belongs to (per issue #128, the RPC key-space carries an
# explicit {interface}/{version} chunk between @rpc and the procedure —
# see interfaces.yaml for the interface -> proto-service registry and the
# individual interfaces/*.proto service blocks for the authoritative
# procedure lists). Defined here, after every `_handle_*` is in scope, so
# :func:`_build_rpc_handlers` can capture them. Dict order also defines the
# iteration/declaration order in :func:`_setup_rpc_queryables`, so the
# "Declared RPC queryable" log lines come out in a predictable
# (functionally grouped) order. One `serve_rpc()` call is made per
# interface, each declaring its own interface-level liveliness token.
_RPC_HANDLERS_BY_INTERFACE: dict[str, dict[str, Callable[..., None]]] = {
    "vehicle_param": {
        "get_param": _handle_get_param,
        "set_param": _handle_set_param,
        "list_params": _handle_list_params,
        "set_params": _handle_set_params,
        "save_params": _handle_save_params,
    },
    "mavlink_command": {
        "set_message_interval": _handle_set_message_interval,
        "send_command_long": _handle_send_command_long,
    },
    "vehicle_navigation": {
        "set_navigation_target": _handle_set_navigation_target,
        "set_cruise_speed": _handle_set_cruise_speed,
        "set_steering_order": _handle_set_steering_order,
    },
    "vehicle_lifecycle": {
        "arm": _handle_arm,
        "set_mode": _handle_set_mode,
        "emergency_stop": _handle_emergency_stop,
    },
    "vehicle_mission": {
        "upload_mission": _handle_upload_mission,
        "download_mission": _handle_download_mission,
        "clear_mission": _handle_clear_mission,
        "set_current_waypoint": _handle_set_current_waypoint,
    },
    "vehicle_geofence": {
        "upload_geofence": _handle_upload_geofence,
        "enable_geofence": _handle_enable_geofence,
    },
    "vehicle_flight": {
        "takeoff": _handle_takeoff,
        "land": _handle_land,
        "return_to_launch": _handle_return_to_launch,
        "hold": _handle_hold,
    },
    "vehicle_control": {
        "set_control_mapping": _handle_set_control_mapping,
        "get_control_mapping": _handle_get_control_mapping,
    },
}


def run(args: argparse.Namespace) -> int:
    # Set True when the link-loss watchdog trips on a non-tlog URL, so run()
    # returns non-zero and a process supervisor restarts the connector.
    link_lost = False

    set_location_fix_frames(args.frame_id, args.gps_raw_frame_id)

    conf = create_zenoh_config(
        mode=args.mode,
        connect=args.connect,
        listen=args.listen,
        zenoh_config=args.zenoh_config,
    )

    mav = open_mavlink(
        args.mavlink_url, args.source_system, args.source_component, args.baud
    )
    _install_send_lock(mav)
    # A TCP EOF latches link_dead[0]; the recv loop and the link-loss
    # watchdog both read it (see _install_transport_eof_guard).
    link_dead = _install_transport_eof_guard(mav)
    is_tlog = args.mavlink_url.startswith("tlog:")

    # Pre-Zenoh setup that needs no wire access: load injection mappings,
    # build the rate monitor. Doing this before Zenoh so a config error
    # surfaces without a connector announcement.
    injection_mappings: list["injection_config.InjectionMapping"] = []
    if args.injection_config is not None:
        injection_mappings = injection_config.load_injection_config(
            args.injection_config,
            connector_entity_id=args.entity_id,
            connector_source_id=args.source_id,
        )
        logger.info(
            "Loaded %d injection mapping(s) from %s:\n%s",
            len(injection_mappings),
            args.injection_config,
            injection_config.summarise(injection_mappings),
        )

    control_config: Optional[ControlConfig] = None
    if args.control_config is not None:
        control_config = load_control_config(args.control_config)
        _check_control_config(control_config)
        logger.info(
            "Loaded control config from %s: groups %s",
            args.control_config,
            sorted(control_config.groups),
        )
    else:
        logger.warning(
            "No --control-config: any caller may set the control mapping, "
            "and nothing publishes the connections in force"
        )
    liveliness_subjects = list(MAVLINK_SUPPORTED_SUBJECTS)
    if control_config is not None:
        liveliness_subjects += ["control_ownership", "control_ownership_event"]

    rate_limits: dict[str, Tuple[float, float]] = {}
    for m in injection_mappings:
        band = INJECTION_RATE_LIMITS.get(m.spec.mavlink_message)
        if band is not None:
            rate_limits[m.spec.trigger_subject] = band
    rate_monitor = RateMonitor(limits=rate_limits, strict=args.strict_rates)
    if args.strict_rates:
        logger.info(
            "Strict rate monitoring enabled — connector will raise on "
            "injection trigger floor / silence violations"
        )

    # Startup ordering matters:
    # 1. Register the dispatch hook BEFORE spawning the recv thread, so the
    #    first parsed frame is already routed to a real publisher (matters
    #    for tlog: replay, where the file may drain in milliseconds).
    # 2. Spawn the recv thread BEFORE the boot HEARTBEAT wait and
    #    _resolve_channels — both of those now use subscribe() (since the
    #    per-handler refactor) and therefore need someone driving
    #    mav.recv_match.
    # 3. Set up RPC queryables LAST, so a request arriving on the wire
    #    can't be dispatched before steering/throttle channels and
    #    manual-control state exist.
    logger.info("Opening Zenoh session...")
    with (
        GracefulShutdown() as shutdown,
        zenoh.open(conf) as session,
        # Subject-level tokens only — the 8 RPC interface tokens
        # (vehicle_param, mavlink_command, vehicle_navigation,
        # vehicle_lifecycle, vehicle_mission, vehicle_geofence,
        # vehicle_control, emergency_stop) are declared by serve_rpc() below, one per
        # interface.
        declare_liveliness(
            session,
            args.realm,
            args.entity_id,
            args.source_id,
            pubsub_subjects=liveliness_subjects,
        ),
    ):
        logger.info("Declared liveliness tokens (source + subjects)")
        # last_frame_at[0] is refreshed by the dispatch hook on every parsed
        # frame; the main loop reads it for the link-loss watchdog.
        last_frame_at = [time.monotonic()]
        dispatch_hook = _make_dispatch_hook(
            session,
            args.realm,
            args.entity_id,
            args.source_id,
            args.target_system,
            args.target_component,
            last_frame_at,
        )
        with _HOOK_LOCK:
            mav.message_hooks.append(dispatch_hook)

        # The standing heading hold (set_steering_order). Hooked after
        # dispatch_hook, which records the mode its hook reads.
        steering_hold = SteeringHold(mav, args)
        args._steering_hold = steering_hold
        with _HOOK_LOCK:
            mav.message_hooks.append(steering_hold.hook)

        recv_thread = threading.Thread(
            target=_run_recv_loop,
            args=(mav, shutdown, args.recv_timeout, link_dead, is_tlog),
            name="mavlink-recv",
            daemon=True,
        )
        recv_thread.start()

        # Outgoing HEARTBEAT. Skipped for tlog: replay (no live peer) and
        # when explicitly disabled via --heartbeat-interval 0. call_every
        # has no stop hook — the asyncio loop is a daemon thread that dies
        # on process exit, which is the same lifecycle as the AIS msg5
        # path. A heartbeat firing during teardown after mav.close() just
        # logs an exception inside _send.
        if args.heartbeat_interval > 0 and not is_tlog:
            mav_type = _HEARTBEAT_MAV_TYPES[args.heartbeat_mav_type]
            skarv.utilities.call_every(args.heartbeat_interval)(
                _make_heartbeat_sender(mav, mav_type)
            )
            logger.info(
                "Outgoing HEARTBEAT scheduled every %.3fs as MAV_TYPE=%s "
                "(sysid=%d, comp=%d)",
                args.heartbeat_interval,
                args.heartbeat_mav_type,
                args.source_system,
                args.source_component,
            )
        elif is_tlog:
            logger.info("tlog: URL — outgoing HEARTBEAT disabled")
        else:
            logger.info("Outgoing HEARTBEAT disabled (--heartbeat-interval 0)")

        control_axis_state: Optional[ControlAxisState] = None
        estop: Optional[EmergencyStopLatch] = None
        ownership: Optional[ControlOwnership] = None
        rpc_queryables: list = []
        try:
            # Wait for the first HEARTBEAT before reading params — the
            # autopilot may not respond to PARAM_REQUEST_READ while it's
            # still booting. Uses subscribe() so the recv thread keeps
            # owning recv_match.
            logger.info("Waiting for HEARTBEAT before channel auto-detect...")
            boot_hb = _wait_boot_heartbeat(mav, args.target_system, timeout=15.0)
            if boot_hb is None:
                raise RuntimeError("No HEARTBEAT received within 15s")
            # Vehicle class drives the emergency_stop mapping (rover/boat
            # lack flight termination). MAV_TYPE is fixed for a connection,
            # so capturing it once from the boot HEARTBEAT is sufficient.
            args._vehicle_type = int(boot_hb.type)
            logger.info(
                "Vehicle identified from HEARTBEAT: MAV_TYPE=%d, autopilot=%d",
                boot_hb.type,
                boot_hb.autopilot,
            )

            args.steering_channel, args.throttle_channel = _resolve_channels(mav, args)
            if control_config is not None:
                for group in control_config.groups.values():
                    for axis in group.axes:
                        if getattr(args, RECOGNISED_AXES[axis], None) is None:
                            raise RuntimeError(
                                f"control config axis {axis!r}: its RC channel "
                                f"could not be resolved"
                            )

            # manual_control's RC_CHANNELS_OVERRIDE is silently dropped by
            # ArduPilot unless --source-system matches SYSID_MYGCS — warn
            # now rather than leave the operator chasing a dead joystick.
            _warn_on_gcs_sysid_mismatch(mav, args)

            # ControlAxisState owns the per-axis subscriber set. Empty by
            # default — operators wire it up exclusively via the
            # VehicleControl.set_control_mapping RPC after startup.
            # Attached to args so the RPC handlers can reach it from
            # dispatch.
            control_axis_state = ControlAxisState(session, args, mav)
            args._control_axis_state = control_axis_state

            # Injection mappings (file-driven): skarv mirrors + trigger handlers.
            _install_injection_mappings(
                session,
                args,
                mav,
                injection_mappings,
                rate_monitor,
            )

            # RPC queryables — every downlink command path goes through
            # here. Each queryable's callback runs synchronously on its own
            # dedicated Zenoh callback thread.
            # Emergency stop latch (emergency_stop/v1): served before the
            # other RPCs so their acts are guarded from the first call.
            estop = EmergencyStopLatch(
                session,
                base_path=args.realm,
                entity_id=args.entity_id,
                source_id=args.source_id,
                cut=_make_estop_cut(
                    mav, args, args.target_component, control_axis_state
                ),
                log=logger,
            )
            if control_config is not None:
                # Created before the latch serves, so its cut and the
                # reset's may_reset gate see the ownership from the first call.
                ownership = ControlOwnership(
                    session,
                    base_path=args.realm,
                    entity_id=args.entity_id,
                    source_id=args.source_id,
                    config=control_config,
                    connect=lambda group, mapping: control_axis_state.set_mapping(
                        mapping if mapping is not None else ControlAxisMapping()
                    ),
                    guard=estop.guard,
                    latched=lambda: estop.latched,
                    log=logger,
                )
                control_axis_state.ownership = ownership
                args._ownership = ownership
                estop.may_reset = ownership.may_reset
            estop.serve()
            args._estop = estop
            control_axis_state.blocked = lambda: estop.latched

            if ownership is not None:
                ownership.serve()
                control_axis_state.start_emitter()

            rpc_queryables = _setup_rpc_queryables(
                session, args, mav, args.target_component, estop, ownership
            )

            # Recv runs on its own thread; the main thread polls the rate
            # monitor (self-rate-limited to once every 2 s) and the
            # link-loss watchdog, then waits for shutdown.
            while not shutdown.is_requested():
                shutdown.wait(timeout=1.0)
                rate_monitor.check()
                if link_dead[0] and not is_tlog:
                    # A TCP transport reported EOF/disconnect — a definite
                    # link loss, no need to wait out --link-timeout.
                    logger.error(
                        "MAVLink link reported dead — exiting non-zero for "
                        "a process supervisor to restart the connector"
                    )
                    link_lost = True
                    shutdown.request()
                    continue
                if args.link_timeout > 0:
                    silence = time.monotonic() - last_frame_at[0]
                    if silence > args.link_timeout:
                        if is_tlog:
                            logger.info(
                                "tlog replay drained — no frames for %.1fs; exiting",
                                silence,
                            )
                        else:
                            logger.error(
                                "No MAVLink frames for %.1fs (--link-timeout "
                                "%.1fs) — link presumed dead; exiting non-zero "
                                "for a process supervisor to restart",
                                silence,
                                args.link_timeout,
                            )
                            link_lost = True
                        shutdown.request()
        finally:
            # Tear down in reverse: stop accepting new RPCs, stop the recv
            # thread (so no further hooks fire), then unwire the hook and
            # the publishers.
            for q in rpc_queryables:
                try:
                    q.undeclare()
                except Exception:  # noqa: BLE001
                    pass
            if ownership is not None:
                ownership.close()
            if estop is not None:
                estop.close()
            shutdown.request()
            recv_thread.join(timeout=max(2.0, args.recv_timeout + 0.5))
            steering_hold.close()
            with _HOOK_LOCK:
                for hook in (dispatch_hook, steering_hold.hook):
                    try:
                        mav.message_hooks.remove(hook)
                    except ValueError:
                        pass
            if control_axis_state is not None:
                control_axis_state.close()
            for pub in PUBLISHERS.values():
                try:
                    pub.undeclare()
                except Exception:  # noqa: BLE001
                    pass
            PUBLISHERS.clear()
            try:
                mav.close()
            except Exception:  # noqa: BLE001
                pass
    logger.info("Shutdown complete")
    return 1 if link_lost else 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    setup_logging(level=args.log_level)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
