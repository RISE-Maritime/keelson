"""Pure mapping function tests for mavlink2keelson.

Each test constructs a synthetic MAVLink message via pymavlink's message
classes, runs the mapper, and asserts the resulting subjects/payloads.
No Zenoh, no I/O.
"""

import math

import pytest
from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as m

from conftest import mavlink2keelson as mk

import keelson
from keelson.payloads.Decomposed3DVector_pb2 import Decomposed3DVector
from keelson.payloads.Primitives_pb2 import (
    TimestampedBool,
    TimestampedFloat,
    TimestampedInt,
    TimestampedQuaternion,
    TimestampedString,
)
from keelson.payloads.foxglove.LocationFix_pb2 import LocationFix
from keelson.payloads.LocationFixQuality_pb2 import LocationFixQuality
from keelson.payloads.Mission_pb2 import CurrentMissionItem, Mission
from keelson.payloads.SensorStatus_pb2 import SensorStatus
from keelson.payloads.VehicleState_pb2 import VehicleState


TS = 1_700_000_000_000_000_000  # fixed nanosecond timestamp for determinism


def _decode(envelope_bytes, message_class):
    _recv, enclosed_at, payload_bytes = keelson.uncover(envelope_bytes)
    msg = message_class()
    msg.ParseFromString(payload_bytes)
    return enclosed_at, msg


# ---------------------------------------------------------------------------
# HEARTBEAT
# ---------------------------------------------------------------------------


def _build_heartbeat(
    armed=True,
    mode=m.MAV_STATE_ACTIVE,
    custom_mode=10,
    autopilot=m.MAV_AUTOPILOT_ARDUPILOTMEGA,
    type=m.MAV_TYPE_SURFACE_BOAT,
):
    base = m.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0
    return m.MAVLink_heartbeat_message(
        type=type,
        autopilot=autopilot,
        base_mode=base | m.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
        custom_mode=custom_mode,
        system_status=mode,
        mavlink_version=3,
    )


class TestHeartbeat:
    def test_emits_three_subjects(self):
        out = list(mk.map_heartbeat(_build_heartbeat(), TS))
        subjects = [s for s, _, _ in out]
        assert subjects == ["vehicle_mode", "vehicle_armed", "vehicle_state"]

    def test_non_autopilot_heartbeat_is_dropped(self):
        # A GCS / companion / gimbal sharing the system id sets
        # autopilot=MAV_AUTOPILOT_INVALID. Its HEARTBEAT must NOT drive
        # vehicle_mode / vehicle_armed / vehicle_state — otherwise those subjects
        # flip-flop every second between the real autopilot and the impostor (the
        # "double heartbeat" bug). It carries the armed bit but a bogus
        # custom_mode, mirroring the observed Mode(0x80)/armed stream.
        impostor = _build_heartbeat(
            armed=True,
            custom_mode=0,
            autopilot=m.MAV_AUTOPILOT_INVALID,
            type=m.MAV_TYPE_GCS,
        )
        assert list(mk.map_heartbeat(impostor, TS)) == []

    def test_armed_bool(self):
        out = dict(
            (s, env) for s, _, env in mk.map_heartbeat(_build_heartbeat(armed=True), TS)
        )
        _, armed = _decode(out["vehicle_armed"], TimestampedBool)
        assert armed.value is True

        out = dict(
            (s, env)
            for s, _, env in mk.map_heartbeat(_build_heartbeat(armed=False), TS)
        )
        _, armed = _decode(out["vehicle_armed"], TimestampedBool)
        assert armed.value is False

    @pytest.mark.parametrize(
        "mav_state, expected",
        [
            (m.MAV_STATE_STANDBY, VehicleState.STATE_STANDBY),
            (m.MAV_STATE_ACTIVE, VehicleState.STATE_ACTIVE),
            (m.MAV_STATE_CRITICAL, VehicleState.STATE_CRITICAL),
            (m.MAV_STATE_EMERGENCY, VehicleState.STATE_EMERGENCY),
            (m.MAV_STATE_FLIGHT_TERMINATION, VehicleState.STATE_TERMINATED),
        ],
    )
    def test_vehicle_state_maps_mav_state(self, mav_state, expected):
        out = dict(
            (s, env)
            for s, _, env in mk.map_heartbeat(_build_heartbeat(mode=mav_state), TS)
        )
        _, vs = _decode(out["vehicle_state"], VehicleState)
        assert vs.state == expected

    def test_envelope_carries_timestamp(self):
        out = list(mk.map_heartbeat(_build_heartbeat(), TS))
        for _, _, env in out:
            enclosed_at, _ = _decode(env, TimestampedString)
            # Envelope's enclosed_at is independent of TS arg (it's set inside
            # the helpers from time.time_ns() at enclose time). We just check
            # it's a positive integer.
            assert enclosed_at > 0


# ---------------------------------------------------------------------------
# SYS_STATUS
# ---------------------------------------------------------------------------


def _build_sys_status(enabled_bits=0, healthy_bits=0, present_bits=None):
    # present_bits defaults to enabled_bits (the common case: a sensor that is
    # enabled is also present). Pass it explicitly to model "configured but
    # disabled" subsystems — e.g. a geofence present but not enforcing.
    if present_bits is None:
        present_bits = enabled_bits
    return m.MAVLink_sys_status_message(
        onboard_control_sensors_present=present_bits,
        onboard_control_sensors_enabled=enabled_bits,
        onboard_control_sensors_health=healthy_bits,
        load=500,
        voltage_battery=12000,
        current_battery=-1,
        battery_remaining=-1,
        drop_rate_comm=0,
        errors_comm=0,
        errors_count1=0,
        errors_count2=0,
        errors_count3=0,
        errors_count4=0,
    )


class TestSysStatus:
    def test_no_fence_enabled_subject_when_geofence_absent(self):
        # A vehicle with no geofence subsystem present must not emit
        # fence_enabled at all (consumers read its absence as "no fence").
        out = list(
            mk.map_sys_status(
                _build_sys_status(
                    enabled_bits=m.MAV_SYS_STATUS_SENSOR_3D_GYRO,
                    healthy_bits=m.MAV_SYS_STATUS_SENSOR_3D_GYRO,
                ),
                TS,
            )
        )
        assert "fence_enabled" not in [s for s, _, _ in out]

    def test_fence_enabled_true_when_geofence_enforced(self):
        # Geofence present AND enabled -> fence_enabled True.
        out = dict(
            (s, env)
            for s, _, env in mk.map_sys_status(
                _build_sys_status(
                    enabled_bits=m.MAV_SYS_STATUS_GEOFENCE,
                    healthy_bits=m.MAV_SYS_STATUS_GEOFENCE,
                ),
                TS,
            )
        )
        _, fence = _decode(out["fence_enabled"], TimestampedBool)
        assert fence.value is True

    def test_fence_enabled_false_when_present_but_disabled(self):
        # Geofence configured (present) but not currently enforcing (not in
        # the enabled bitmask) -> fence_enabled False, surfacing the real
        # autopilot state rather than the last enable_geofence RPC value.
        out = dict(
            (s, env)
            for s, _, env in mk.map_sys_status(
                _build_sys_status(
                    enabled_bits=m.MAV_SYS_STATUS_SENSOR_3D_GYRO,
                    healthy_bits=m.MAV_SYS_STATUS_SENSOR_3D_GYRO,
                    present_bits=m.MAV_SYS_STATUS_SENSOR_3D_GYRO
                    | m.MAV_SYS_STATUS_GEOFENCE,
                ),
                TS,
            )
        )
        _, fence = _decode(out["fence_enabled"], TimestampedBool)
        assert fence.value is False


def _sensor_modes(out):
    """Collect {source_id_suffix: SensorStatus.mode} from a sys_status mapping.

    sensor_status is fanned out by suffix, so (unlike fence_enabled) it can't be
    keyed by subject name — several entries share the subject `sensor_status`.
    """
    modes = {}
    for subject, suffix, env in out:
        if subject == "sensor_status":
            _, ss = _decode(env, SensorStatus)
            modes[suffix] = ss.mode
    return modes


class TestSensorStatus:
    def test_running_when_present_enabled_healthy(self):
        bit = m.MAV_SYS_STATUS_SENSOR_GPS
        out = list(
            mk.map_sys_status(_build_sys_status(enabled_bits=bit, healthy_bits=bit), TS)
        )
        modes = _sensor_modes(out)
        assert modes["/gps"] == SensorStatus.RUNNING

    def test_error_when_enabled_but_unhealthy(self):
        bit = m.MAV_SYS_STATUS_SENSOR_GPS
        out = list(
            mk.map_sys_status(_build_sys_status(enabled_bits=bit, healthy_bits=0), TS)
        )
        assert _sensor_modes(out)["/gps"] == SensorStatus.ERROR

    def test_standby_when_present_but_not_enabled(self):
        # Present but neither enabled nor healthy -> STANDBY (configured-off),
        # not ERROR.
        bit = m.MAV_SYS_STATUS_SENSOR_GPS
        out = list(
            mk.map_sys_status(
                _build_sys_status(enabled_bits=0, healthy_bits=0, present_bits=bit),
                TS,
            )
        )
        assert _sensor_modes(out)["/gps"] == SensorStatus.STANDBY

    def test_absent_when_not_present(self):
        # A subsystem the vehicle lacks emits no sensor_status at all.
        out = list(
            mk.map_sys_status(_build_sys_status(enabled_bits=0, healthy_bits=0), TS)
        )
        assert "/gps" not in _sensor_modes(out)

    def test_suffix_naming_for_each_sensor(self):
        # Every curated bit maps to its readable source_id suffix.
        bits = 0
        for _suffix, bit in mk.SENSOR_STATUS_BITS:
            bits |= bit
        out = list(
            mk.map_sys_status(
                _build_sys_status(enabled_bits=bits, healthy_bits=bits), TS
            )
        )
        modes = _sensor_modes(out)
        expected = {f"/{suffix}" for suffix, _ in mk.SENSOR_STATUS_BITS}
        assert set(modes) == expected
        assert all(v == SensorStatus.RUNNING for v in modes.values())


# ---------------------------------------------------------------------------
# GLOBAL_POSITION_INT
# ---------------------------------------------------------------------------


def _build_global_position(
    lat_e7=575780000, lon_e7=119500000, alt_mm=12345, hdg_cdeg=18000
):
    return m.MAVLink_global_position_int_message(
        time_boot_ms=1234,
        lat=lat_e7,
        lon=lon_e7,
        alt=alt_mm,
        relative_alt=alt_mm,
        vx=100,  # 1.00 m/s
        vy=-50,  # -0.50 m/s
        vz=20,  # 0.20 m/s
        hdg=hdg_cdeg,
    )


class TestGlobalPositionInt:
    def test_publishes_location_fix_altitude_heading_velocity(self):
        out = list(mk.map_global_position_int(_build_global_position(), TS))
        subjects = [s for s, _, _ in out]
        assert "location_fix" in subjects
        assert "altitude_above_msl_m" in subjects
        assert "heading_true_north_deg" in subjects
        assert "ned_velocity_mps" in subjects
        # No source_id suffix on any of these
        assert all(suffix == "" for _, suffix, _ in out)

    def test_location_fix_decodes_lat_lon_alt(self):
        out = dict(
            (s, env)
            for s, _, env in mk.map_global_position_int(_build_global_position(), TS)
        )
        _, fix = _decode(out["location_fix"], LocationFix)
        assert fix.latitude == pytest.approx(57.578, rel=1e-6)
        assert fix.longitude == pytest.approx(11.95, rel=1e-6)
        assert fix.altitude == pytest.approx(12.345, rel=1e-6)
        # frame_id is a sensor frame, never a datum (spec §2.2.1): unknown
        # unless --frame-id says where the fix is measured.
        assert fix.frame_id == ""

    def test_location_fix_carries_the_configured_frame(self):
        out = dict(
            (s, env)
            for s, _, env in mk.map_global_position_int(
                _build_global_position(), TS, frame_id="usv/base_link"
            )
        )
        _, fix = _decode(out["location_fix"], LocationFix)
        assert fix.frame_id == "usv/base_link"

    def test_heading_skipped_when_unknown(self):
        # hdg = 65535 means unknown.
        out = list(
            mk.map_global_position_int(_build_global_position(hdg_cdeg=65535), TS)
        )
        subjects = [s for s, _, _ in out]
        assert "heading_true_north_deg" not in subjects

    def test_heading_decoded_when_known(self):
        # 18000 cdeg = 180.0 deg
        out = dict(
            (s, env)
            for s, _, env in mk.map_global_position_int(
                _build_global_position(hdg_cdeg=18000), TS
            )
        )
        _, hdg = _decode(out["heading_true_north_deg"], TimestampedFloat)
        assert hdg.value == pytest.approx(180.0)

    def test_ned_velocity_units_and_frame(self):
        out = dict(
            (s, env)
            for s, _, env in mk.map_global_position_int(_build_global_position(), TS)
        )
        _, vel = _decode(out["ned_velocity_mps"], Decomposed3DVector)
        assert vel.frame_id == "ned"
        assert vel.vector.x == pytest.approx(1.0)
        assert vel.vector.y == pytest.approx(-0.5)
        assert vel.vector.z == pytest.approx(0.2)


# ---------------------------------------------------------------------------
# VFR_HUD
# ---------------------------------------------------------------------------


class TestVfrHud:
    def test_speed_throttle_climb(self):
        msg = m.MAVLink_vfr_hud_message(
            airspeed=0.0,
            groundspeed=2.5,  # m/s
            heading=180,
            throttle=42,
            alt=12.0,
            climb=0.5,
        )
        out = dict((s, env) for s, _, env in mk.map_vfr_hud(msg, TS))
        _, sog = _decode(out["speed_over_ground_knots"], TimestampedFloat)
        assert sog.value == pytest.approx(2.5 * 1.94384, rel=1e-4)
        _, climb = _decode(out["climb_rate_mps"], TimestampedFloat)
        assert climb.value == pytest.approx(0.5)
        _, thr = _decode(out["engine_throttle_pct_setpoint"], TimestampedFloat)
        assert thr.value == pytest.approx(42.0)


# ---------------------------------------------------------------------------
# GPS_RAW_INT
# ---------------------------------------------------------------------------


class TestGpsRawInt:
    def _build(self, **overrides):
        defaults = dict(
            time_usec=0,
            fix_type=3,
            lat=575780000,
            lon=119500000,
            alt=12345,
            eph=80,  # cm -> 0.80 m hdop
            epv=120,  # cm -> 1.20 m vdop
            vel=100,
            cog=9000,  # 90.00 deg
            satellites_visible=12,
        )
        defaults.update(overrides)
        return m.MAVLink_gps_raw_int_message(**defaults)

    def test_location_fix_under_gps_raw_suffix(self):
        out = list(mk.map_gps_raw_int(self._build(), TS))
        # find location_fix
        suffixes = {(s, suffix) for s, suffix, _ in out}
        assert ("location_fix", "/gps_raw") in suffixes

    def test_location_fix_quality_published(self):
        # MAVLink fix_type 4 (DGPS) -> 3D fix, pseudorange-differential.
        out = list(mk.map_gps_raw_int(self._build(fix_type=4), TS))
        d = {s: env for s, _, env in out}
        _, q = _decode(d["location_fix_quality"], LocationFixQuality)
        assert q.fix_type == LocationFixQuality.FIX_3D
        assert q.pos_type == LocationFixQuality.POS_TYPE_PSRDIFF
        assert q.rtk_status == LocationFixQuality.RTK_STATUS_DIFFERENTIAL

    def test_location_fix_quality_rtk_fixed(self):
        # MAVLink fix_type 6 (RTK_FIXED) carries the RTK status through.
        out = list(mk.map_gps_raw_int(self._build(fix_type=6), TS))
        d = {s: env for s, _, env in out}
        _, q = _decode(d["location_fix_quality"], LocationFixQuality)
        assert q.fix_type == LocationFixQuality.FIX_3D
        assert q.pos_type == LocationFixQuality.POS_TYPE_RTK_INT
        assert q.rtk_status == LocationFixQuality.RTK_STATUS_FIXED

    def test_satellite_count(self):
        out = list(mk.map_gps_raw_int(self._build(satellites_visible=9), TS))
        d = {s: env for s, _, env in out}
        _, sats = _decode(d["location_fix_satellites_visible"], TimestampedInt)
        assert sats.value == 9

    def test_hdop_vdop_from_eph_epv(self):
        out = list(mk.map_gps_raw_int(self._build(eph=80, epv=120), TS))
        d = {s: env for s, _, env in out}
        _, hdop = _decode(d["location_fix_hdop"], TimestampedFloat)
        _, vdop = _decode(d["location_fix_vdop"], TimestampedFloat)
        assert hdop.value == pytest.approx(0.80)
        assert vdop.value == pytest.approx(1.20)

    def test_hdop_vdop_skipped_when_unknown(self):
        out = list(mk.map_gps_raw_int(self._build(eph=65535, epv=65535), TS))
        subjects = [s for s, _, _ in out]
        assert "location_fix_hdop" not in subjects
        assert "location_fix_vdop" not in subjects

    def test_cog_skipped_when_unknown(self):
        out = list(mk.map_gps_raw_int(self._build(cog=65535), TS))
        subjects = [s for s, _, _ in out]
        assert "course_over_ground_deg" not in subjects

    def test_location_fix_frame_is_empty_unless_configured(self):
        d = {s: env for s, _, env in mk.map_gps_raw_int(self._build(), TS)}
        _, fix = _decode(d["location_fix"], LocationFix)
        assert fix.frame_id == ""

    def test_location_fix_carries_the_antenna_frame(self):
        d = {
            s: env
            for s, _, env in mk.map_gps_raw_int(
                self._build(), TS, frame_id="usv/gnss_aft"
            )
        }
        _, fix = _decode(d["location_fix"], LocationFix)
        assert fix.frame_id == "usv/gnss_aft"


# ---------------------------------------------------------------------------
# ATTITUDE
# ---------------------------------------------------------------------------


class TestAttitude:
    def test_radians_converted_to_degrees(self):
        msg = m.MAVLink_attitude_message(
            time_boot_ms=0,
            roll=math.pi / 4,  # 45 deg
            pitch=-math.pi / 6,  # -30 deg
            yaw=math.pi,  # 180 deg
            rollspeed=math.pi / 2,  # 90 deg/s
            pitchspeed=0.0,
            yawspeed=-math.pi / 4,  # -45 deg/s
        )
        d = {s: env for s, _, env in mk.map_attitude(msg, TS)}
        _, roll = _decode(d["roll_deg"], TimestampedFloat)
        _, pitch = _decode(d["pitch_deg"], TimestampedFloat)
        _, yaw = _decode(d["yaw_deg"], TimestampedFloat)
        _, rs = _decode(d["roll_rate_degps"], TimestampedFloat)
        _, ys = _decode(d["yaw_rate_degps"], TimestampedFloat)
        assert roll.value == pytest.approx(45.0)
        assert pitch.value == pytest.approx(-30.0)
        assert yaw.value == pytest.approx(180.0)
        assert rs.value == pytest.approx(90.0)
        assert ys.value == pytest.approx(-45.0)


# ---------------------------------------------------------------------------
# ATTITUDE_QUATERNION
# ---------------------------------------------------------------------------


class TestAttitudeQuaternion:
    def test_w_x_y_z_order(self):
        msg = m.MAVLink_attitude_quaternion_message(
            time_boot_ms=0,
            q1=1.0,  # w
            q2=0.0,  # x
            q3=0.0,  # y
            q4=0.0,  # z
            rollspeed=0.0,
            pitchspeed=0.0,
            yawspeed=0.0,
        )
        d = {s: env for s, _, env in mk.map_attitude_quaternion(msg, TS)}
        _, q = _decode(d["orientation_quaternion"], TimestampedQuaternion)
        assert q.value.w == pytest.approx(1.0)
        assert q.value.x == pytest.approx(0.0)
        assert q.value.y == pytest.approx(0.0)
        assert q.value.z == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# BATTERY_STATUS
# ---------------------------------------------------------------------------


class TestBatteryStatus:
    def _build(self, **overrides):
        defaults = dict(
            id=0,
            battery_function=0,
            type=0,
            temperature=2500,  # 25.00 C
            voltages=[16800, -1, -1, -1, -1, -1, -1, -1, -1, -1],  # 16.8 V cell0
            current_battery=350,  # 3.50 A
            current_consumed=-1,
            energy_consumed=-1,
            battery_remaining=78,
        )
        defaults.update(overrides)
        return m.MAVLink_battery_status_message(**defaults)

    def test_voltage_current_charge_temp(self):
        d = {s: env for s, _, env in mk.map_battery_status(self._build(), TS)}
        _, v = _decode(d["battery_voltage_v"], TimestampedFloat)
        _, i = _decode(d["battery_current_a"], TimestampedFloat)
        _, soc = _decode(d["battery_state_of_charge_pct"], TimestampedFloat)
        _, t = _decode(d["battery_temperature_celsius"], TimestampedFloat)
        assert v.value == pytest.approx(16.8)
        assert i.value == pytest.approx(3.5)
        assert soc.value == pytest.approx(78.0)
        assert t.value == pytest.approx(25.0)

    def test_unknown_fields_skipped(self):
        msg = self._build(
            voltages=[-1] * 10,
            current_battery=-1,
            battery_remaining=-1,
            temperature=32767,
        )
        out = list(mk.map_battery_status(msg, TS))
        assert out == []


# ---------------------------------------------------------------------------
# POSITION_TARGET_GLOBAL_INT
# ---------------------------------------------------------------------------


class TestPositionTargetGlobalInt:
    def _build(self, lat_e7=575780000, lon_e7=119500000, alt_m=5.0):
        return m.MAVLink_position_target_global_int_message(
            time_boot_ms=1234,
            coordinate_frame=m.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT,
            type_mask=0,
            lat_int=lat_e7,
            lon_int=lon_e7,
            alt=alt_m,
            vx=0.0,
            vy=0.0,
            vz=0.0,
            afx=0.0,
            afy=0.0,
            afz=0.0,
            yaw=0.0,
            yaw_rate=0.0,
        )

    def test_emits_navigation_target(self):
        out = list(mk.map_position_target_global_int(self._build(), TS))
        assert [s for s, _, _ in out] == ["navigation_target"]
        assert all(suffix == "" for _, suffix, _ in out)

    def test_decodes_lat_lon(self):
        out = dict(
            (s, env)
            for s, _, env in mk.map_position_target_global_int(self._build(), TS)
        )
        _, fix = _decode(out["navigation_target"], LocationFix)
        assert fix.latitude == pytest.approx(57.578, rel=1e-6)
        assert fix.longitude == pytest.approx(11.95, rel=1e-6)
        # A target is not measured at any sensor: no frame.
        assert fix.frame_id == ""
        # Altitude is intentionally not published (frame-dependent, and
        # meaningless for a surface vessel) — left at the proto default.
        assert fix.altitude == 0.0

    def test_skips_zero_zero_target(self):
        # (0, 0) means the position fields are being ignored — no active
        # target, so nothing is published.
        out = list(
            mk.map_position_target_global_int(self._build(lat_e7=0, lon_e7=0), TS)
        )
        assert out == []


# ---------------------------------------------------------------------------
# Dispatch table coverage
# ---------------------------------------------------------------------------


class TestDispatchTable:
    def test_unmapped_messages_dropped_silently(self):
        # Build a message we don't handle.
        msg = m.MAVLink_statustext_message(severity=4, text=b"info", id=0, chunk_seq=0)

        # Use the dispatch with a fake session that records puts.
        class _FakeSession:
            def declare_publisher(self, key):
                return _FakePub()

        class _FakePub:
            def __init__(self):
                self.calls = []

            def put(self, env):
                self.calls.append(env)

        published = mk.dispatch(msg, _FakeSession(), "r", "e", "s")
        assert published == 0

    def test_set_location_fix_frames_binds_each_stream(self):
        # Through the dispatch table, as the recv loop calls it: the fused fix
        # gets --frame-id, /gps_raw gets --gps-raw-frame-id.
        saved = dict(mk.MESSAGE_HANDLERS)
        try:
            mk.set_location_fix_frames("usv/base_link", "usv/gnss_aft")
            fused = dict(
                (s, env)
                for s, _, env in mk.MESSAGE_HANDLERS["GLOBAL_POSITION_INT"](
                    _build_global_position(), TS
                )
            )
            raw = dict(
                (s, env)
                for s, _, env in mk.MESSAGE_HANDLERS["GPS_RAW_INT"](
                    TestGpsRawInt()._build(), TS
                )
            )
        finally:
            mk.MESSAGE_HANDLERS.clear()
            mk.MESSAGE_HANDLERS.update(saved)
        assert _decode(fused["location_fix"], LocationFix)[1].frame_id == (
            "usv/base_link"
        )
        assert _decode(raw["location_fix"], LocationFix)[1].frame_id == "usv/gnss_aft"

    def test_frame_flags_default_to_empty(self):
        args = mk.build_arg_parser().parse_args(
            ["-r", "r", "-e", "e", "-s", "s", "--mavlink-url", "udpin:0.0.0.0:1"]
            + ["--target-system", "1"]
        )
        assert (args.frame_id, args.gps_raw_frame_id) == ("", "")

    def test_handler_keys_match_real_mavlink_message_names(self):
        # Each key in the dispatch table must be a real MAVLink message name.
        dialect_names = {
            cls.name for cls in m.mavlink_map.values() if hasattr(cls, "name")
        }
        for key in mk.MESSAGE_HANDLERS:
            assert key in dialect_names, f"Unknown MAVLink message name: {key}"


# ---------------------------------------------------------------------------
# MISSION_CURRENT -> current_mission_item (resolved against the mission cache)
# ---------------------------------------------------------------------------


def _make_mission(n: int) -> Mission:
    mission = Mission()
    for i in range(n):
        item = mission.items.add()
        item.autocontinue = True
        item.waypoint.position.latitude_deg = 57.0 + i
        item.waypoint.position.longitude_deg = 11.0 + i
    return mission


# ---------------------------------------------------------------------------
# VIBRATION -> vibration_mpss / accelerometer_clipping_count (keelson #247)
# ---------------------------------------------------------------------------


class TestMapVibration:
    @pytest.fixture(autouse=True)
    def _no_known_autopilots(self, monkeypatch):
        monkeypatch.setattr(mk, "_AUTOPILOT_BY_COMPONENT", {})

    @staticmethod
    def _from(msg, component=1):
        msg._header.srcSystem, msg._header.srcComponent = 1, component
        return msg

    def _hear(self, autopilot, component=1):
        list(
            mk.map_heartbeat(
                self._from(_build_heartbeat(autopilot=autopilot), component), TS
            )
        )

    def _subjects(self, component=1):
        out = mk.map_vibration(self._from(self._build(), component), TS)
        return [subject for subject, _, _ in out]

    def _build(self):
        return m.MAVLink_vibration_message(
            time_usec=14041881,
            vibration_x=0.0030,
            vibration_y=0.0029,
            vibration_z=0.0027,
            clipping_0=0,
            clipping_1=4,
            clipping_2=17,
        )

    def test_publishes_the_level_vector_and_one_clipping_count_per_accelerometer(self):
        self._hear(m.MAV_AUTOPILOT_ARDUPILOTMEGA)
        out = list(mk.map_vibration(self._from(self._build()), TS))
        subjects = [(s, suffix) for s, suffix, _ in out]
        assert subjects == [
            ("vibration_mpss", ""),
            ("accelerometer_clipping_count", "/0"),
            ("accelerometer_clipping_count", "/1"),
            ("accelerometer_clipping_count", "/2"),
        ]
        _, vec = _decode(out[0][2], Decomposed3DVector)
        assert (vec.vector.x, vec.vector.y, vec.vector.z) == pytest.approx(
            (0.0030, 0.0029, 0.0027)
        )
        assert vec.frame_id == "body"
        counts = [_decode(env, TimestampedInt)[1].value for _, _, env in out[1:]]
        assert counts == [0, 4, 17]

    def test_px4_levels_are_not_an_acceleration_vector(self):
        self._hear(m.MAV_AUTOPILOT_PX4)
        assert self._subjects() == ["accelerometer_clipping_count"] * 3

    def test_levels_wait_for_the_autopilots_heartbeat(self):
        assert self._subjects() == ["accelerometer_clipping_count"] * 3

    def test_another_components_heartbeat_does_not_decide(self):
        self._hear(m.MAV_AUTOPILOT_PX4)
        self._hear(m.MAV_AUTOPILOT_ARDUPILOTMEGA, component=191)
        assert "vibration_mpss" not in self._subjects()
        self._hear(m.MAV_AUTOPILOT_ARDUPILOTMEGA)
        self._hear(m.MAV_AUTOPILOT_INVALID, component=1)
        assert "vibration_mpss" in self._subjects()

    def test_is_dispatched_and_its_subjects_are_declared(self):
        assert mk.MESSAGE_HANDLERS["VIBRATION"] is mk.map_vibration
        for subject in ("vibration_mpss", "accelerometer_clipping_count"):
            assert subject in mk.MAVLINK_SUPPORTED_SUBJECTS
            assert keelson.is_subject_well_known(subject)


class TestMapMissionCurrent:
    @pytest.fixture(autouse=True)
    def _no_known_autopilots(self, monkeypatch):
        monkeypatch.setattr(mk, "_AUTOPILOT_BY_COMPONENT", {})

    def test_no_cached_mission_yields_nothing(self):
        mk._set_cached_mission(None)
        out = list(mk.map_mission_current(m.MAVLink_mission_current_message(seq=1), TS))
        assert out == []

    def test_empty_cached_mission_yields_nothing(self):
        mk._set_cached_mission(Mission())
        out = list(mk.map_mission_current(m.MAVLink_mission_current_message(seq=0), TS))
        assert out == []

    def test_resolves_seq_against_cached_mission(self):
        mk._set_cached_mission(_make_mission(3))
        out = list(mk.map_mission_current(m.MAVLink_mission_current_message(seq=2), TS))
        assert len(out) == 1
        subject, suffix, envelope = out[0]
        assert subject == "current_mission_item"
        assert suffix == ""
        _enclosed_at, payload = _decode(envelope, CurrentMissionItem)
        assert payload.seq == 2
        assert payload.total_items == 3
        assert payload.timestamp.ToNanoseconds() == TS
        assert payload.item.WhichOneof("step") == "waypoint"
        assert payload.item.waypoint.position.latitude_deg == 59.0

    def test_matching_total_extension_publishes(self):
        mk._set_cached_mission(_make_mission(3))
        msg = m.MAVLink_mission_current_message(seq=0, total=3)
        assert len(list(mk.map_mission_current(msg, TS))) == 1

    def test_total_mismatch_means_stale_cache_and_skips(self):
        mk._set_cached_mission(_make_mission(3))
        msg = m.MAVLink_mission_current_message(seq=0, total=5)
        assert list(mk.map_mission_current(msg, TS)) == []

    @staticmethod
    def _autopilot(monkeypatch, autopilot):
        component = mk._component_of(m.MAVLink_mission_current_message(seq=0))
        monkeypatch.setattr(mk, "_AUTOPILOT_BY_COMPONENT", {component: autopilot})

    def test_ardupilot_total_excludes_the_home_item(self, monkeypatch):
        # SITL: a 4-item upload (home + 3) streams MISSION_CURRENT total=3.
        # Comparing that to the cache length made every ArduPilot mission look
        # stale, so current_mission_item never reached the bus (#177).
        self._autopilot(monkeypatch, m.MAV_AUTOPILOT_ARDUPILOTMEGA)
        mk._set_cached_mission(_make_mission(4))
        out = list(
            mk.map_mission_current(
                m.MAVLink_mission_current_message(seq=2, total=3), TS
            )
        )
        assert len(out) == 1
        _, payload = _decode(out[0][2], CurrentMissionItem)
        assert (payload.seq, payload.total_items) == (2, 4)
        # On ArduPilot, total == cache length means one item more than cached.
        stale = m.MAVLink_mission_current_message(seq=2, total=4)
        assert list(mk.map_mission_current(stale, TS)) == []

    def test_px4_total_counts_every_item(self, monkeypatch):
        self._autopilot(monkeypatch, m.MAV_AUTOPILOT_PX4)
        mk._set_cached_mission(_make_mission(3))
        assert (
            len(
                list(
                    mk.map_mission_current(
                        m.MAVLink_mission_current_message(seq=1, total=3), TS
                    )
                )
            )
            == 1
        )
        assert (
            list(
                mk.map_mission_current(
                    m.MAVLink_mission_current_message(seq=1, total=2), TS
                )
            )
            == []
        )

    def test_unknown_autopilot_accepts_either_convention(self):
        mk._set_cached_mission(_make_mission(4))
        for total in (3, 4):
            msg = m.MAVLink_mission_current_message(seq=1, total=total)
            assert len(list(mk.map_mission_current(msg, TS))) == 1

    def test_seq_out_of_range_means_stale_cache_and_skips(self):
        mk._set_cached_mission(_make_mission(3))
        msg = m.MAVLink_mission_current_message(seq=7)
        assert list(mk.map_mission_current(msg, TS)) == []


# ---------------------------------------------------------------------------
# NAV_CONTROLLER_OUTPUT -> cross_track_distance_m / waypoint_distance_m /
# waypoint_bearing_north_deg (keelson #177)
# ---------------------------------------------------------------------------


class TestMapNavControllerOutput:
    @pytest.fixture(autouse=True)
    def _ardupilot_in_auto(self, monkeypatch):
        monkeypatch.setattr(mk, "_AUTOPILOT_BY_COMPONENT", {})
        monkeypatch.setattr(mk, "_MODE_BY_COMPONENT", {})
        self._hear(m.MAV_AUTOPILOT_ARDUPILOTMEGA, mode="AUTO")

    def _hear(self, autopilot, mode="AUTO"):
        modes = mavutil.mode_mapping_byname(m.MAV_TYPE_GROUND_ROVER)
        heartbeat = m.MAVLink_heartbeat_message(
            type=m.MAV_TYPE_GROUND_ROVER,
            autopilot=autopilot,
            base_mode=m.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
            custom_mode=modes[mode],
            system_status=m.MAV_STATE_ACTIVE,
            mavlink_version=3,
        )
        list(mk.map_heartbeat(heartbeat, TS))

    def _build(self, xtrack_error=0.0, wp_dist=100, target_bearing=90, nav_bearing=45):
        return m.MAVLink_nav_controller_output_message(
            nav_roll=0.0,
            nav_pitch=0.0,
            nav_bearing=nav_bearing,
            target_bearing=target_bearing,
            wp_dist=wp_dist,
            alt_error=0.0,
            aspd_error=0.0,
            xtrack_error=xtrack_error,
        )

    def _out(self, **kwargs):
        out = {}
        for subject, suffix, envelope in mk.map_nav_controller_output(
            self._build(**kwargs), TS
        ):
            assert suffix == ""
            out[subject] = _decode(envelope, TimestampedFloat)[1]
        return out

    def test_publishes_the_three_progress_subjects_and_not_nav_bearing(self):
        out = self._out(xtrack_error=0.0, wp_dist=26, target_bearing=90)
        assert set(out) == {
            "cross_track_distance_m",
            "waypoint_distance_m",
            "waypoint_bearing_north_deg",
        }
        assert out["waypoint_distance_m"].value == 26
        assert out["waypoint_bearing_north_deg"].value == 90
        assert out["waypoint_distance_m"].timestamp.ToNanoseconds() == TS

    def test_ardupilot_port_positive_xtrack_becomes_keelson_starboard_positive(self):
        # The SITL measurement this pins: 2.20 m to PORT of the track read
        # xtrack_error = +2.19. keelson is +starboard / -port.
        port = self._out(xtrack_error=2.19)
        assert port["cross_track_distance_m"].value == pytest.approx(-2.19)
        starboard = self._out(xtrack_error=-3.5)
        assert starboard["cross_track_distance_m"].value == pytest.approx(3.5)

    @pytest.mark.parametrize(
        "raw,expected", [(-90, 270), (0, 0), (359, 359), (-180, 180)]
    )
    def test_bearing_is_normalised_to_0_360(self, raw, expected):
        out = self._out(target_bearing=raw)
        assert out["waypoint_bearing_north_deg"].value == expected

    def test_all_three_zero_means_no_waypoint_and_publishes_nothing(self):
        # SITL: GUIDED with no target set, or steering by heading.
        assert self._out(xtrack_error=0.0, wp_dist=0, target_bearing=0) == {}

    @pytest.mark.parametrize(
        "field", [{"xtrack_error": 0.1}, {"wp_dist": 1}, {"target_bearing": 1}]
    )
    def test_one_value_other_than_zero_is_a_reading(self, field):
        zeros = {"xtrack_error": 0.0, "wp_dist": 0, "target_bearing": 0}
        assert len(self._out(**{**zeros, **field})) == 3

    def test_circle_publishes_nothing_and_leaving_it_resumes(self):
        # SITL: in CIRCLE, xtrack_error is never negative, and wp_dist and
        # target_bearing are to the centre.
        self._hear(m.MAV_AUTOPILOT_ARDUPILOTMEGA, mode="CIRCLE")
        assert self._out(xtrack_error=5.0) == {}
        self._hear(m.MAV_AUTOPILOT_ARDUPILOTMEGA, mode="GUIDED")
        assert len(self._out(xtrack_error=5.0)) == 3

    def test_other_autopilots_publish_nothing(self):
        self._hear(m.MAV_AUTOPILOT_PX4)
        assert self._out(xtrack_error=5.0) == {}

    def test_publishes_nothing_until_the_autopilot_is_known(self, monkeypatch):
        monkeypatch.setattr(mk, "_AUTOPILOT_BY_COMPONENT", {})
        assert self._out(xtrack_error=5.0) == {}

    def test_is_dispatched_and_its_subjects_are_declared(self):
        assert (
            mk.MESSAGE_HANDLERS["NAV_CONTROLLER_OUTPUT"] is mk.map_nav_controller_output
        )
        for subject in (
            "cross_track_distance_m",
            "waypoint_distance_m",
            "waypoint_bearing_north_deg",
        ):
            assert subject in mk.MAVLINK_SUPPORTED_SUBJECTS
            assert keelson.is_subject_well_known(subject)
