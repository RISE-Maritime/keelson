"""Heights with their datum, and the vehicle_flight/v1 procedures.

A height crosses into MAVLink in the frame that measures it from the same
datum; an unnamed datum keeps the frame each path used before it could be
named. Take-off, land, return and hold are served to aircraft only."""

import argparse
import math
from unittest.mock import MagicMock

import pytest
from pymavlink.dialects.v20 import ardupilotmega as m

from conftest import mavlink2keelson
from test_mavlink_rpcs import _decoded_err, _fake_ack, _make_op, _mock_mav, _program_ack

from keelson.interfaces.VehicleCommon_pb2 import CommandResult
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
    Circle,
    FenceZone,
    Geofence,
    GeofenceUploadResponse,
)
from keelson.interfaces.VehicleNavigation_pb2 import NavigationTarget
from keelson.payloads.Altitude_pb2 import Altitude, VerticalReference
from keelson.payloads.Coordinate_pb2 import Coordinate
from keelson.payloads.Mission_pb2 import Loiter, MissionItem, MissionWaypoint, SetHome

MSL = VerticalReference.VERTICAL_REFERENCE_MSL
TAKEOFF = VerticalReference.VERTICAL_REFERENCE_ABOVE_TAKEOFF
GROUND = VerticalReference.VERTICAL_REFERENCE_ABOVE_GROUND
UNSPECIFIED = VerticalReference.VERTICAL_REFERENCE_UNSPECIFIED

HERE = Coordinate(latitude_deg=57.68, longitude_deg=11.84)


def _args(vehicle_type=m.MAV_TYPE_QUADROTOR):
    args = argparse.Namespace(target_system=1, target_component=0)
    args._vehicle_type = vehicle_type
    return args


def _reply(op, cls):
    op.query.reply.assert_called_once()
    out = cls()
    out.ParseFromString(op.query.reply.call_args.args[1])
    return out


def _mav(modes=None):
    mav = _mock_mav()
    mav.mode_mapping = MagicMock(return_value=modes or {})
    return mav


def _sent_commands(mav):
    return [c.args[2] for c in mav.mav.command_long_send.call_args_list]


# ---------------------------------------------------------------------------
# Datum -> frame
# ---------------------------------------------------------------------------


class TestFrames:
    def test_each_datum_has_its_own_frame(self):
        relative = m.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
        assert mavlink2keelson._global_frame(MSL, relative) == m.MAV_FRAME_GLOBAL_INT
        assert mavlink2keelson._global_frame(TAKEOFF, relative) == relative
        assert (
            mavlink2keelson._global_frame(GROUND, relative)
            == m.MAV_FRAME_GLOBAL_TERRAIN_ALT_INT
        )

    def test_an_unnamed_datum_keeps_the_old_frame(self):
        assert mavlink2keelson._global_frame(UNSPECIFIED, 123) == 123

    def test_a_waypoint_flies_in_its_datum_and_comes_back_named(self):
        item = MissionItem(
            waypoint=MissionWaypoint(
                position=HERE, altitude_m=80.0, altitude_reference=MSL
            )
        )
        wire = mavlink2keelson._missionitem_to_wire(0, item)
        assert wire["frame"] == m.MAV_FRAME_GLOBAL_INT
        assert wire["z"] == 80.0
        back = mavlink2keelson._wire_to_missionitem(wire)
        assert back.waypoint.altitude_reference == MSL
        assert back.waypoint.altitude_m == 80.0

    def test_an_old_waypoint_is_still_relative_to_home(self):
        item = MissionItem(waypoint=MissionWaypoint(position=HERE, altitude_m=30.0))
        wire = mavlink2keelson._missionitem_to_wire(0, item)
        assert wire["frame"] == m.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
        back = mavlink2keelson._wire_to_missionitem(wire)
        assert back.waypoint.altitude_reference == TAKEOFF

    def test_loiter_and_set_home_carry_their_datum(self):
        lo = MissionItem(
            loiter=Loiter(
                position=HERE, altitude_m=40, radius_m=20, altitude_reference=GROUND
            )
        )
        assert (
            mavlink2keelson._missionitem_to_wire(0, lo)["frame"]
            == m.MAV_FRAME_GLOBAL_TERRAIN_ALT_INT
        )
        home = MissionItem(set_home=SetHome(position=HERE, altitude_m=5))
        assert (
            mavlink2keelson._missionitem_to_wire(0, home)["frame"] == m.MAV_FRAME_GLOBAL
        )


class TestNavigationTargetHeight:
    def _frame_and_alt(self, req):
        mav = _mock_mav()
        op = _make_op(req, "set_navigation_target")
        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)
        sent = mav.mav.set_position_target_global_int_send.call_args.args
        return sent[3], sent[7]

    def test_altitude_names_its_frame(self):
        req = NavigationTarget(
            latitude=57.68,
            longitude=11.84,
            altitude=Altitude(value_m=60, reference=MSL),
        )
        assert self._frame_and_alt(req) == (m.MAV_FRAME_GLOBAL_INT, 60)

    def test_altitude_wins_over_altitude_msl_m(self):
        req = NavigationTarget(
            latitude=57.68,
            longitude=11.84,
            altitude_msl_m=99,
            altitude=Altitude(value_m=25, reference=TAKEOFF),
        )
        assert self._frame_and_alt(req) == (m.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, 25)

    def test_altitude_msl_m_is_sent_as_msl(self):
        req = NavigationTarget(latitude=57.68, longitude=11.84, altitude_msl_m=50)
        assert self._frame_and_alt(req) == (m.MAV_FRAME_GLOBAL_INT, 50)

    def test_no_height_is_the_surface_as_before(self):
        req = NavigationTarget(latitude=57.68, longitude=11.84)
        assert self._frame_and_alt(req) == (m.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, 0.0)


# ---------------------------------------------------------------------------
# Fence heights
# ---------------------------------------------------------------------------


class TestFenceHeights:
    def test_a_zone_with_a_ceiling_is_refused_not_dropped(self):
        g = Geofence(
            zones=[
                FenceZone(
                    kind=FenceZone.EXCLUSION,
                    circle=Circle(center=HERE, radius_m=50),
                    ceiling=Altitude(value_m=40, reference=MSL),
                )
            ]
        )
        with pytest.raises(ValueError, match="no per-zone floor or ceiling"):
            mavlink2keelson._geofence_to_wire(g)

    def test_a_flat_zone_still_uploads(self):
        g = Geofence(
            zones=[
                FenceZone(
                    kind=FenceZone.EXCLUSION, circle=Circle(center=HERE, radius_m=50)
                )
            ]
        )
        assert len(mavlink2keelson._geofence_to_wire(g)) == 1

    def test_the_ceiling_is_set_above_home_with_the_altitude_fence_on(
        self, monkeypatch
    ):
        writes = {}
        params = {"FENCE_TYPE": (6.0, 2)}

        def read(mav, ts, tc, names, timeout=3.0):
            return {n: params[n] for n in names if n in params}

        def param_set(ts, tc, name, value, ptype):
            writes[name.decode()] = value
            params[name.decode()] = (value, ptype)

        monkeypatch.setattr(mavlink2keelson, "_read_params_typed", read)
        mav = _mock_mav()
        mav.mav.param_set_send = param_set
        assert mavlink2keelson._set_fence_ceiling(mav, 1, 0, 90.0) == ""
        assert writes == {"FENCE_ALT_MAX": 90.0, "FENCE_TYPE": 7.0}

    def test_a_ceiling_below_home_is_refused(self, monkeypatch):
        monkeypatch.setattr(
            mavlink2keelson,
            "_read_params_typed",
            lambda *a, **k: pytest.fail("no parameter is touched"),
        )
        assert "not above it" in mavlink2keelson._set_fence_ceiling(
            _mock_mav(), 1, 0, -3
        )

    def test_an_unconfirmed_write_is_a_failure(self, monkeypatch):
        monkeypatch.setattr(
            mavlink2keelson,
            "_read_params_typed",
            lambda mav, ts, tc, names, timeout=3.0: (
                {"FENCE_TYPE": (0.0, 2)} if names == ["FENCE_TYPE"] else {}
            ),
        )
        assert "not confirmed" in mavlink2keelson._set_fence_ceiling(
            _mock_mav(), 1, 0, 50
        )

    def test_upload_refuses_a_ceiling_with_no_datum(self, monkeypatch):
        monkeypatch.setattr(
            mavlink2keelson,
            "_upload_mission_items",
            lambda *a, **k: pytest.fail("nothing is uploaded"),
        )
        op = _make_op(Geofence(altitude_max=Altitude(value_m=100)), "upload_geofence")
        mavlink2keelson._handle_upload_geofence(_mock_mav(), _args(), op, 0)
        assert "unspecified" in _decoded_err(op.query)

    def test_upload_sets_the_ceiling_after_the_zones(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            mavlink2keelson,
            "_upload_mission_items",
            lambda *a, **k: (calls.append("zones") or (True, 0, "")),
        )
        monkeypatch.setattr(
            mavlink2keelson,
            "_set_fence_ceiling",
            lambda mav, ts, tc, h: (calls.append(("ceiling", h)) or ""),
        )
        req = Geofence(altitude_max=Altitude(value_m=120, reference=TAKEOFF))
        op = _make_op(req, "upload_geofence")
        mavlink2keelson._handle_upload_geofence(_mock_mav(), _args(), op, 0)
        assert calls == ["zones", ("ceiling", 120)]
        assert (
            _reply(op, GeofenceUploadResponse).result
            == CommandResult.COMMAND_RESULT_ACCEPTED
        )


# ---------------------------------------------------------------------------
# Heights above home
# ---------------------------------------------------------------------------


class TestHeightAboveHome:
    def test_msl_subtracts_home(self, monkeypatch):
        monkeypatch.setattr(mavlink2keelson, "_home_altitude_msl", lambda mav: 12.0)
        h, why = mavlink2keelson._height_above_home(
            _mock_mav(), Altitude(value_m=52, reference=MSL)
        )
        assert (h, why) == (40.0, "")

    def test_home_comes_from_global_position_int(self):
        mav = _mock_mav()
        msg = MagicMock()
        msg.get_type = MagicMock(return_value="GLOBAL_POSITION_INT")
        msg.alt = 52_000  # mm above MSL
        msg.relative_alt = 40_000  # mm above home
        _program_ack(mav, msg)
        assert mavlink2keelson._home_altitude_msl(mav, timeout=0.5) == 12.0

    def test_above_ground_and_unnamed_are_refused(self):
        for ref in (GROUND, UNSPECIFIED):
            h, why = mavlink2keelson._height_above_home(
                _mock_mav(), Altitude(value_m=30, reference=ref)
            )
            assert h is None and why


# ---------------------------------------------------------------------------
# The procedures
# ---------------------------------------------------------------------------


class TestTakeoff:
    def test_climbs_to_the_height_above_home(self, monkeypatch):
        monkeypatch.setattr(mavlink2keelson, "_home_altitude_msl", lambda mav: 2.0)
        mav = _mav({"GUIDED": 4})
        _program_ack(
            mav,
            _fake_ack(m.MAV_CMD_DO_SET_MODE, 0),
            _fake_ack(m.MAV_CMD_NAV_TAKEOFF, 0),
        )
        req = TakeoffRequest(altitude=Altitude(value_m=42, reference=MSL))
        op = _make_op(req, "takeoff")
        mavlink2keelson._handle_takeoff(mav, _args(), op, 0)
        assert _sent_commands(mav) == [m.MAV_CMD_DO_SET_MODE, m.MAV_CMD_NAV_TAKEOFF]
        takeoff = mav.mav.command_long_send.call_args_list[1].args
        assert takeoff[10] == pytest.approx(40.0)  # param7, above home
        assert math.isnan(takeoff[7])  # param4 yaw: keep its own
        assert (
            _reply(op, TakeoffResponse).result == CommandResult.COMMAND_RESULT_ACCEPTED
        )

    def test_no_height_is_refused(self):
        mav = _mav({"GUIDED": 4})
        op = _make_op(TakeoffRequest(), "takeoff")
        mavlink2keelson._handle_takeoff(mav, _args(), op, 0)
        assert "altitude is required" in _decoded_err(op.query)
        assert not mav.mav.command_long_send.called

    def test_a_height_at_or_below_home_is_refused(self):
        mav = _mav({"GUIDED": 4})
        req = TakeoffRequest(altitude=Altitude(value_m=0, reference=TAKEOFF))
        op = _make_op(req, "takeoff")
        mavlink2keelson._handle_takeoff(mav, _args(), op, 0)
        assert "not a climb" in _decoded_err(op.query)
        assert not mav.mav.command_long_send.called

    def test_a_refused_guided_sends_no_takeoff(self):
        mav = _mav({"GUIDED": 4})
        _program_ack(mav, _fake_ack(m.MAV_CMD_DO_SET_MODE, 4))
        req = TakeoffRequest(altitude=Altitude(value_m=30, reference=TAKEOFF))
        op = _make_op(req, "takeoff")
        mavlink2keelson._handle_takeoff(mav, _args(), op, 0)
        assert _sent_commands(mav) == [m.MAV_CMD_DO_SET_MODE]
        assert _reply(op, TakeoffResponse).result == CommandResult.COMMAND_RESULT_FAILED


class TestLandReturnHold:
    def test_land_switches_to_land(self):
        mav = _mav({"LAND": 9})
        _program_ack(mav, _fake_ack(m.MAV_CMD_DO_SET_MODE, 0))
        op = _make_op(LandRequest(), "land")
        mavlink2keelson._handle_land(mav, _args(), op, 0)
        assert mav.mav.command_long_send.call_args.args[5] == 9.0
        assert _reply(op, LandResponse).result == CommandResult.COMMAND_RESULT_ACCEPTED

    def test_land_at_a_position_is_unsupported_and_sends_nothing(self):
        mav = _mav({"LAND": 9})
        op = _make_op(LandRequest(position=HERE), "land")
        mavlink2keelson._handle_land(mav, _args(), op, 0)
        assert not mav.mav.command_long_send.called
        assert (
            _reply(op, LandResponse).result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        )

    def _rtl(self, monkeypatch, alt_final, land):
        monkeypatch.setattr(
            mavlink2keelson,
            "_read_params_typed",
            lambda *a, **k: {"RTL_ALT_FINAL": (alt_final, 4)},
        )
        mav = _mav({"RTL": 6})
        _program_ack(mav, _fake_ack(m.MAV_CMD_DO_SET_MODE, 0))
        op = _make_op(ReturnToLaunchRequest(land=land), "return_to_launch")
        mavlink2keelson._handle_return_to_launch(mav, _args(), op, 0)
        return mav, _reply(op, ReturnToLaunchResponse)

    def test_rtl_when_the_parameter_agrees(self, monkeypatch):
        mav, resp = self._rtl(monkeypatch, 0.0, land=True)
        assert resp.result == CommandResult.COMMAND_RESULT_ACCEPTED
        assert mav.mav.command_long_send.call_args.args[5] == 6.0

    def test_rtl_refuses_what_the_parameter_will_not_do(self, monkeypatch):
        mav, resp = self._rtl(monkeypatch, 0.0, land=False)
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert "land at home" in resp.detail
        assert not mav.mav.command_long_send.called
        mav, resp = self._rtl(monkeypatch, 5.0, land=True)
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert "hover over home" in resp.detail

    def test_hold_prefers_brake_then_loiter(self):
        mav = _mav({"BRAKE": 17, "LOITER": 5})
        _program_ack(mav, _fake_ack(m.MAV_CMD_DO_SET_MODE, 0))
        op = _make_op(HoldRequest(), "hold")
        mavlink2keelson._handle_hold(mav, _args(), op, 0)
        assert mav.mav.command_long_send.call_args.args[5] == 17.0
        mav = _mav({"LOITER": 12})
        _program_ack(mav, _fake_ack(m.MAV_CMD_DO_SET_MODE, 0))
        op = _make_op(HoldRequest(), "hold")
        mavlink2keelson._handle_hold(mav, _args(m.MAV_TYPE_FIXED_WING), op, 0)
        assert mav.mav.command_long_send.call_args.args[5] == 12.0

    def test_a_vehicle_with_no_such_mode_is_told_so(self):
        mav = _mav({"MANUAL": 0})
        op = _make_op(HoldRequest(), "hold")
        mavlink2keelson._handle_hold(mav, _args(), op, 0)
        assert not mav.mav.command_long_send.called
        resp = _reply(op, HoldResponse)
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert "BRAKE" in resp.detail


class TestServedToAircraftOnly:
    def _served(self, monkeypatch, vehicle_type):
        served = []

        def fake_serve(session, **kw):
            served.append(kw["interface"])
            return MagicMock(queryables=[])

        monkeypatch.setattr(mavlink2keelson, "serve_rpc", fake_serve)
        args = _args(vehicle_type)
        args.realm, args.entity_id, args.source_id = "r", "e", "s"
        mavlink2keelson._setup_rpc_queryables(MagicMock(), args, _mock_mav(), 0)
        return served

    def test_a_quadrotor_is_offered_flight(self, monkeypatch):
        assert "vehicle_flight" in self._served(monkeypatch, m.MAV_TYPE_QUADROTOR)

    def test_a_boat_is_not(self, monkeypatch):
        served = self._served(monkeypatch, m.MAV_TYPE_SURFACE_BOAT)
        assert "vehicle_flight" not in served
        assert "vehicle_navigation" in served
