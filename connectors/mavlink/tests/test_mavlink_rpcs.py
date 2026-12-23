"""Unit tests for the two new RPC handlers introduced by the
VehicleNavigation / VehicleLifecycle interfaces.

Both handlers go straight from a typed protobuf request to a MAVLink wire
emission + a typed reply. The tests mock pymavlink and zenoh.Query, drive
the handler directly, and assert on the wire call + reply payload.
"""

import argparse
import time
from unittest.mock import MagicMock

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mavlink_dialect

from conftest import mavlink2keelson

from keelson.interfaces.VehicleNavigation_pb2 import (  # set_station_order
    DynamicPositioning,
    Loiter,
    SetStationOrderRequest,
    SetStationOrderResponse,
    StationOrder,
    PropulsionOrder,
    SetPropulsionOrderRequest,
    SetPropulsionOrderResponse,
)
from keelson.interfaces.VehicleCommon_pb2 import CommandResult
from keelson.interfaces.VehicleNavigation_pb2 import (
    CrashStopRequest,
    CrashStopResponse,
    NavigationTarget,
    NavigationTargetResponse,
    SetCruiseSpeedRequest,
    SetCruiseSpeedResponse,
    SetSteeringOrderRequest,
    SetSteeringOrderResponse,
    SpeedFrame,
    SteeringOrder,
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
from keelson.payloads.Mission_pb2 import Mission
from keelson.interfaces.VehicleMission_pb2 import (
    ClearMissionRequest,
    ClearMissionResponse,
    SetCurrentWaypointRequest,
    SetCurrentWaypointResponse,
)
from keelson.interfaces.VehicleParam_pb2 import (
    ParamListResponse,
    ParamSetBulkRequest,
    ParamSetBulkResponse,
    SaveParamsRequest,
    SaveParamsResponse,
)
from keelson.interfaces.VehicleGeofence_pb2 import (
    EnableGeofenceRequest,
    EnableGeofenceResponse,
)
from keelson.interfaces.VehicleControl_pb2 import (
    ControlAxis,
    ControlAxisMapping,
    ControlAxisMappingAck,
)
from keelson.payloads.Primitives_pb2 import TimestampedFloat as _TF
from keelson import enclose as _enclose
from keelson.interfaces.ErrorResponse_pb2 import ErrorResponse


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _args(target_system=1, vehicle_type=None):
    args = argparse.Namespace(
        target_system=target_system,
        target_component=0,
    )
    # MAV_TYPE captured from the boot HEARTBEAT at runtime; None when the
    # handler-under-test doesn't depend on it.
    args._vehicle_type = vehicle_type
    return args


@pytest.fixture(autouse=True)
def _fast_cut_ack(monkeypatch):
    # The emergency stop cut waits for an ACK per attempt; mocks never ACK.
    monkeypatch.setattr(mavlink2keelson, "_CUT_ACK_TIMEOUT_S", 0.01)
    monkeypatch.setattr(mavlink2keelson, "_HOLD_ACK_TIMEOUT_S", 0.01)


def _make_op(request_msg, procedure: str):
    """Build an RpcOp wrapping a serialized request + a mock query."""
    query = MagicMock()
    query.reply = MagicMock()
    query.reply_err = MagicMock()
    return mavlink2keelson.RpcOp(
        query=query,
        procedure=procedure,
        reply_key="test/@v0/ent/@rpc/testiface/v1/" + procedure + "/src",
        request_bytes=request_msg.SerializeToString(),
    )


class _ProgrammedHookList(list):
    """``mav.message_hooks`` replacement that re-fires pre-programmed
    messages to each newly appended hook.

    Re-firing per hook (rather than draining a one-shot iterator) keeps
    tests that span multiple sequential ``subscribe`` contexts working:
    each handler's hook receives the full set, and its own predicate
    filters out the messages meant for siblings."""

    def __init__(self, mav):
        super().__init__()
        self._mav = mav
        self._pending: list = []

    def append(self, hook):
        super().append(hook)
        for msg in self._pending:
            hook(self._mav, msg)


def _mock_mav():
    """Mock mav connection: `.mav` is the message-builder, and every
    *_send method is a MagicMock so we can capture call args. ``recv_match``
    returns ``None`` by default so handlers that still call it get TIMEOUT
    cleanly; ``message_hooks`` is a real list so handlers that have
    migrated to :func:`mavlink2keelson.subscribe` work too. Tests that
    exercise the happy ACK path should call :func:`_program_ack`."""
    mav = MagicMock()
    mav.mav = MagicMock()
    mav.recv_match = MagicMock(return_value=None)
    mav.message_hooks = _ProgrammedHookList(mav)
    return mav


def _fake_ack(command: int, result: int = 0):
    """Build a fake COMMAND_ACK with the given command and MAV_RESULT."""
    ack = MagicMock()
    ack.get_type = MagicMock(return_value="COMMAND_ACK")
    ack.command = command
    ack.result = result
    return ack


def _program_ack(mav, *messages):
    """Make ``messages`` available to whichever delivery path the
    handler-under-test uses. Pre-migration handlers call ``mav.recv_match``
    and consume the messages sequentially; post-migration handlers install
    a ``message_hooks`` entry via :func:`mavlink2keelson.subscribe` and
    each new hook receives every programmed message (its predicate filters
    out the ones meant for other waiters)."""
    if isinstance(mav.message_hooks, _ProgrammedHookList):
        mav.message_hooks._pending = list(messages)
    iterator = iter(list(messages))

    def _next(*args, **kwargs):
        return next(iterator, None)

    mav.recv_match = MagicMock(side_effect=_next)


def _decoded_err(query: MagicMock) -> str:
    """Decode the ErrorResponse description from a reply_err call."""
    assert query.reply_err.called, "expected reply_err to have been called"
    raw = query.reply_err.call_args.args[0]
    err = ErrorResponse()
    err.ParseFromString(raw)
    return err.error_description


# ---------------------------------------------------------------------------
# set_navigation_target
# ---------------------------------------------------------------------------


class TestSetNavigationTarget:
    def test_minimal_target_emits_set_position_target_global_int(self):
        mav = _mock_mav()
        req = NavigationTarget(latitude=59.351, longitude=18.071)
        op = _make_op(req, "set_navigation_target")

        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        assert mav.mav.set_position_target_global_int_send.called
        call = mav.mav.set_position_target_global_int_send.call_args
        # Positional: time_boot_ms, target_sys, target_comp, frame, type_mask,
        # lat_e7, lon_e7, alt, vx, vy, vz, afx, afy, afz, yaw, yaw_rate
        args = call.args
        assert args[1] == 1  # target_system
        assert args[2] == 1  # autopilot_component(0) -> 1
        assert args[3] == mavlink_dialect.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT
        assert args[5] == int(59.351 * 1e7)
        assert args[6] == int(18.071 * 1e7)
        # yaw is ignored when not set (bit 10 in type_mask), so the raw arg
        # value isn't meaningful — just confirm the mask requested yaw-ignore.
        type_mask = args[4]
        assert type_mask & (1 << 10), "yaw-ignore bit not set when yaw_deg omitted"

    def test_optional_yaw_clears_ignore_bit(self):
        mav = _mock_mav()
        req = NavigationTarget(latitude=59.0, longitude=18.0, yaw_deg=90.0)
        op = _make_op(req, "set_navigation_target")

        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        args = mav.mav.set_position_target_global_int_send.call_args.args
        type_mask = args[4]
        assert not (
            type_mask & (1 << 10)
        ), "yaw-ignore bit should be cleared when yaw_deg is provided"

    def test_ground_speed_triggers_change_speed_command(self):
        mav = _mock_mav()
        req = NavigationTarget(latitude=59.0, longitude=18.0, ground_speed_mps=2.5)
        op = _make_op(req, "set_navigation_target")

        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        # command_long_send carries both DO_CHANGE_SPEED (ground_speed) and
        # the REQUEST_MESSAGE observability request — pick out the speed one.
        speed_calls = [
            c.args
            for c in mav.mav.command_long_send.call_args_list
            if c.args[2] == mavlink_dialect.MAV_CMD_DO_CHANGE_SPEED
        ]
        assert len(speed_calls) == 1
        assert speed_calls[0][5] == pytest.approx(2.5)  # param2: speed value

    def test_no_ground_speed_skips_change_speed_command(self):
        mav = _mock_mav()
        req = NavigationTarget(latitude=59.0, longitude=18.0)
        op = _make_op(req, "set_navigation_target")

        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        # No ground_speed -> no DO_CHANGE_SPEED. (The REQUEST_MESSAGE for the
        # observability echo is still sent — see the observability test.)
        assert not any(
            c.args[2] == mavlink_dialect.MAV_CMD_DO_CHANGE_SPEED
            for c in mav.mav.command_long_send.call_args_list
        )

    def test_observability_requests_position_target_message(self):
        # The handler asks the autopilot for one POSITION_TARGET_GLOBAL_INT
        # via MAV_CMD_REQUEST_MESSAGE so the RPC is observable without
        # changing the operator's stream-rate configuration.
        mav = _mock_mav()
        req = NavigationTarget(latitude=59.0, longitude=18.0)
        op = _make_op(req, "set_navigation_target")

        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        request_calls = [
            c.args
            for c in mav.mav.command_long_send.call_args_list
            if c.args[2] == mavlink_dialect.MAV_CMD_REQUEST_MESSAGE
        ]
        assert len(request_calls) == 1
        # param1 is the requested message id.
        assert request_calls[0][4] == pytest.approx(
            mavlink_dialect.MAVLINK_MSG_ID_POSITION_TARGET_GLOBAL_INT
        )

    def test_success_replies_empty_ack(self):
        mav = _mock_mav()
        req = NavigationTarget(latitude=59.0, longitude=18.0)
        op = _make_op(req, "set_navigation_target")

        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        op.query.reply.assert_called_once()
        reply_args = op.query.reply.call_args.args
        assert reply_args[0] == op.reply_key
        # Empty Ack message — parses cleanly with no fields.
        ack = NavigationTargetResponse()
        ack.ParseFromString(reply_args[1])

    def test_zero_lat_zero_lon_returns_error(self):
        mav = _mock_mav()
        req = NavigationTarget(latitude=0.0, longitude=0.0)
        op = _make_op(req, "set_navigation_target")

        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        assert not mav.mav.set_position_target_global_int_send.called
        assert not op.query.reply.called
        assert "latitude/longitude both zero" in _decoded_err(op.query)


# ---------------------------------------------------------------------------
# Dispatch wiring
# ---------------------------------------------------------------------------


class TestRpcWiring:
    @staticmethod
    def _flat_handlers() -> dict:
        """Flatten _RPC_HANDLERS_BY_INTERFACE into a single
        {procedure: handler} mapping for assertions that don't care which
        interface a procedure lives under."""
        flat: dict = {}
        for handlers in mavlink2keelson._RPC_HANDLERS_BY_INTERFACE.values():
            flat.update(handlers)
        return flat

    def test_procedures_include_promoted_rpcs(self):
        # Every cmd_* subject promoted to RPC must appear here.
        flat = self._flat_handlers()
        for proc in (
            "set_navigation_target",
            "set_cruise_speed",
            "arm",
            "set_mode",
            "emergency_stop",
            "save_params",
            "clear_mission",
            "set_current_waypoint",
            "enable_geofence",
            "set_control_mapping",
            "get_control_mapping",
        ):
            assert proc in flat, proc

    def test_procedures_partition_by_the_correct_interface(self):
        # Regression guard for the issue #128 RPC key-space migration: each
        # procedure must be grouped under the interface that actually
        # defines it in interfaces/*.proto (see interfaces.yaml).
        expected = {
            "vehicle_param": {
                "get_param",
                "set_param",
                "list_params",
                "set_params",
                "save_params",
            },
            "mavlink_command": {"set_message_interval", "send_command_long"},
            "vehicle_navigation": {
                "set_navigation_target",
                "set_station_order",
                "set_propulsion_order",
                "set_cruise_speed",
                "set_steering_order",
                "crash_stop",
            },
            "vehicle_lifecycle": {"arm", "set_mode", "emergency_stop"},
            "vehicle_mission": {
                "upload_mission",
                "download_mission",
                "clear_mission",
                "set_current_waypoint",
            },
            "vehicle_geofence": {"upload_geofence", "enable_geofence"},
            "vehicle_control": {"set_control_mapping", "get_control_mapping"},
            "vehicle_flight": {"takeoff", "land", "return_to_launch", "hold"},
        }
        actual = {
            interface: set(handlers)
            for interface, handlers in mavlink2keelson._RPC_HANDLERS_BY_INTERFACE.items()
        }
        assert actual == expected

    def test_build_rpc_handlers_covers_every_procedure(self):
        """_build_rpc_handlers (the functools.partial binder handed to
        keelson.scaffolding.serve_rpc) must produce exactly one bound
        handler per entry in the interface's handler dict — no more, no
        fewer — for every interface. Queryable declaration, audit logging,
        and exception containment are the shared dispatcher's job now (see
        sdks/python/tests/test_scaffolding_rpc.py); this only checks the
        connector's own wiring."""
        mav = _mock_mav()
        for interface, handlers in mavlink2keelson._RPC_HANDLERS_BY_INTERFACE.items():
            bound = mavlink2keelson._build_rpc_handlers(handlers, mav, _args(), 0)
            assert set(bound) == set(handlers), interface

    def test_build_rpc_handlers_binds_mav_args_and_target_component(self):
        """Each bound handler is Callable[[RpcOp], None]: calling it with
        just an RpcOp must reach the registered _handle_* with (mav, args,
        op, target_component) restored via functools.partial."""
        calls = []

        def fake_handler(mav, args, op, target_component):
            calls.append((mav, args, op.procedure, op.request_bytes, target_component))

        lifecycle = mavlink2keelson._RPC_HANDLERS_BY_INTERFACE["vehicle_lifecycle"]
        orig = lifecycle["arm"]
        lifecycle["arm"] = fake_handler
        try:
            mav = _mock_mav()
            args = _args()
            handlers = mavlink2keelson._build_rpc_handlers(lifecycle, mav, args, 7)
            op = mavlink2keelson.RpcOp(
                query=MagicMock(),
                procedure="arm",
                reply_key="rk",
                request_bytes=b"hello",
            )
            handlers["arm"](op)
        finally:
            lifecycle["arm"] = orig

        assert len(calls) == 1
        captured_mav, captured_args, proc, payload, tc = calls[0]
        assert captured_mav is mav
        assert captured_args is args
        assert proc == "arm"
        assert payload == b"hello"
        assert tc == 7

    def test_bound_handler_exception_propagates_to_dispatcher(self):
        """The bound handler does not catch its own exceptions — that
        containment (reply_err with ErrorResponse.Code.INTERNAL) is
        keelson.scaffolding.serve_rpc's responsibility, exercised in
        sdks/python/tests/test_scaffolding_rpc.py. Here we only confirm the
        connector doesn't add a second, redundant catch that would mask it."""

        def boom(*_a, **_kw):
            raise RuntimeError("handler exploded")

        lifecycle = mavlink2keelson._RPC_HANDLERS_BY_INTERFACE["vehicle_lifecycle"]
        orig = lifecycle["arm"]
        lifecycle["arm"] = boom
        try:
            mav = _mock_mav()
            handlers = mavlink2keelson._build_rpc_handlers(lifecycle, mav, _args(), 0)
            op = mavlink2keelson.RpcOp(
                query=MagicMock(), procedure="arm", reply_key="rk", request_bytes=b""
            )
            with pytest.raises(RuntimeError, match="handler exploded"):
                handlers["arm"](op)
        finally:
            lifecycle["arm"] = orig


# ---------------------------------------------------------------------------
# set_station_order
# ---------------------------------------------------------------------------


class TestSetStationOrder:
    @pytest.mark.parametrize(
        "order",
        [
            StationOrder(
                dynamic_positioning=DynamicPositioning(
                    latitude=57.7, longitude=11.9, heading_deg=270.0
                )
            ),
            StationOrder(loiter=Loiter(latitude=57.7, longitude=11.9, radius_m=50.0)),
        ],
    )
    def test_replies_unsupported_and_sends_nothing(self, order):
        mav = _mock_mav()
        req = SetStationOrderRequest(order=order)
        op = _make_op(req, "set_station_order")
        mavlink2keelson._handle_set_station_order(mav, _args(), op, 0)

        # Neither a command nor a position target: a go-to would keep no heading.
        assert not mav.mav.command_long_send.called
        assert not mav.mav.set_position_target_global_int_send.called
        op.query.reply.assert_called_once()
        resp = SetStationOrderResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert resp.detail


# ---------------------------------------------------------------------------
# set_propulsion_order
# ---------------------------------------------------------------------------


class TestSetPropulsionOrder:
    @pytest.mark.parametrize(
        "order",
        [
            PropulsionOrder(speed_over_ground_mps=3.0),
            PropulsionOrder(speed_through_water_mps=3.0),
            PropulsionOrder(engine_pct=-40.0),
            PropulsionOrder(shaft_rpm=600.0),
        ],
    )
    def test_replies_unsupported_and_sends_nothing(self, order):
        mav = _mock_mav()
        req = SetPropulsionOrderRequest(order=order)
        op = _make_op(req, "set_propulsion_order")
        mavlink2keelson._handle_set_propulsion_order(mav, _args(), op, 0)

        # Not even MAV_CMD_DO_CHANGE_SPEED: that is set_cruise_speed's leg speed.
        assert not mav.mav.command_long_send.called
        op.query.reply.assert_called_once()
        resp = SetPropulsionOrderResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert resp.detail


# ---------------------------------------------------------------------------
# set_cruise_speed
# ---------------------------------------------------------------------------


class TestSetCruiseSpeed:
    @pytest.mark.parametrize(
        "req",
        [
            SetCruiseSpeedRequest(speed_mps=3.5),
            SetCruiseSpeedRequest(
                speed_mps=3.5, speed_frame=SpeedFrame.SPEED_FRAME_OVER_GROUND
            ),
        ],
        ids=["default-frame", "over-ground"],
    )
    def test_sends_change_speed_command(self, req):
        mav = _mock_mav()
        op = _make_op(req, "set_cruise_speed")
        mavlink2keelson._handle_set_cruise_speed(mav, _args(), op, 0)

        assert mav.mav.command_long_send.called
        call = mav.mav.command_long_send.call_args.args
        assert call[2] == mavlink_dialect.MAV_CMD_DO_CHANGE_SPEED
        # param1=1 (ground speed), param2=speed_mps, param3=-1 (no throttle change)
        assert call[4] == pytest.approx(1.0)
        assert call[5] == pytest.approx(3.5)
        assert call[6] == pytest.approx(-1.0)

        op.query.reply.assert_called_once()
        SetCruiseSpeedResponse().ParseFromString(op.query.reply.call_args.args[1])

    def test_through_water_replies_unsupported_and_sends_nothing(self):
        mav = _mock_mav()
        req = SetCruiseSpeedRequest(
            speed_mps=3.5, speed_frame=SpeedFrame.SPEED_FRAME_THROUGH_WATER
        )
        op = _make_op(req, "set_cruise_speed")
        mavlink2keelson._handle_set_cruise_speed(mav, _args(), op, 0)

        assert not mav.mav.command_long_send.called
        op.query.reply.assert_called_once()
        resp = SetCruiseSpeedResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert resp.detail


# ---------------------------------------------------------------------------
# set_steering_order
# ---------------------------------------------------------------------------


_VEHICLE = (1, mavlink_dialect.MAV_COMP_ID_AUTOPILOT1)


@pytest.fixture(autouse=True)
def _no_known_vehicles(monkeypatch):
    for name in ("_AUTOPILOT", "_MODE", "_ARMED"):
        monkeypatch.setattr(mavlink2keelson, f"{name}_BY_COMPONENT", {})


def _heartbeat(
    mode="GUIDED",
    armed=True,
    system=1,
    autopilot=mavlink_dialect.MAV_AUTOPILOT_ARDUPILOTMEGA,
):
    """A Rover HEARTBEAT, recorded as the dispatch hook would."""
    msg = mavlink_dialect.MAVLink_heartbeat_message(
        mavlink_dialect.MAV_TYPE_SURFACE_BOAT,
        autopilot,
        mavlink_dialect.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
        | (mavlink_dialect.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0),
        {"MANUAL": 0, "HOLD": 4, "GUIDED": 15}[mode],
        mavlink_dialect.MAV_STATE_ACTIVE,
        3,
    )
    msg._header = mavlink_dialect.MAVLink_header(
        msg.id, srcSystem=system, srcComponent=_VEHICLE[1]
    )
    list(mavlink2keelson.map_heartbeat(msg, 1))
    return msg


def _steering_args(mode="GUIDED", armed=True, cruise=None, wp_speed=2.0):
    args = _args(vehicle_type=mavlink_dialect.MAV_TYPE_SURFACE_BOAT)
    if mode is not None:
        _heartbeat(mode, armed)
    else:
        mavlink2keelson._AUTOPILOT_BY_COMPONENT[_VEHICLE] = (
            mavlink_dialect.MAV_AUTOPILOT_ARDUPILOTMEGA
        )
    if cruise is not None:
        args._cruise_speed_mps = cruise
    # Cached so the handler never has to ask the mock for PARAM_VALUE.
    args._wp_speed_mps = wp_speed
    return args


def _hold(mav, args):
    # An interval long enough that the worker thread never re-sends during a
    # test; resends are driven explicitly with _send().
    hold = mavlink2keelson.SteeringHold(mav, args, interval_s=3600)
    args._steering_hold = hold
    return hold


def _steer(mav, args, order):
    op = _make_op(SetSteeringOrderRequest(order=order), "set_steering_order")
    mavlink2keelson._handle_set_steering_order(mav, args, op, 0)
    return op


def _steer_reply(op):
    resp = SetSteeringOrderResponse()
    resp.ParseFromString(op.query.reply.call_args.args[1])
    return resp


class TestSteeringAttitudeTarget:
    @pytest.mark.parametrize(
        "heading, q",
        [
            (0.0, [1.0, 0.0, 0.0, 0.0]),
            (90.0, [0.7071068, 0.0, 0.0, 0.7071068]),
            (180.0, [0.0, 0.0, 0.0, 1.0]),
            (270.0, [-0.7071068, 0.0, 0.0, 0.7071068]),
        ],
    )
    def test_the_quaternion_is_yaw_only(self, heading, q):
        fields = mavlink2keelson._steering_attitude_target(heading, 0.5)
        assert fields["q"] == pytest.approx(q, abs=1e-6)

    def test_rover_takes_the_heading_and_the_throttle(self):
        """Body yaw rate ignored, or Rover turns at a rate instead of holding a
        heading; throttle NOT ignored, or Rover drops the whole message."""
        mask = mavlink2keelson._steering_attitude_target(90.0, 0.5)["type_mask"]
        assert mask & mavlink_dialect.ATTITUDE_TARGET_TYPEMASK_BODY_YAW_RATE_IGNORE
        assert not mask & mavlink_dialect.ATTITUDE_TARGET_TYPEMASK_THROTTLE_IGNORE
        assert not mask & mavlink_dialect.ATTITUDE_TARGET_TYPEMASK_ATTITUDE_IGNORE

    def test_thrust_is_clamped(self):
        assert mavlink2keelson._steering_attitude_target(0.0, 3.0)["thrust"] == 1.0
        assert mavlink2keelson._steering_attitude_target(0.0, -3.0)["thrust"] == -1.0


class TestSetSteeringOrder:
    def test_no_frame_is_an_error(self):
        mav, args = _mock_mav(), _steering_args()
        op = _steer(mav, args, SteeringOrder())
        assert "no frame set" in _decoded_err(op.query)
        assert not mav.mav.set_attitude_target_send.called

    @pytest.mark.parametrize("heading", [-1.0, 360.0, float("nan")])
    def test_a_heading_outside_the_circle_is_an_error(self, heading):
        mav, args = _mock_mav(), _steering_args()
        op = _steer(mav, args, SteeringOrder(heading_deg=heading))
        assert "outside [0, 360)" in _decoded_err(op.query)
        assert not mav.mav.set_attitude_target_send.called

    def test_course_over_ground_is_refused_not_substituted(self):
        """Rover has no COG hold; holding a heading instead would be wrong by
        the drift angle and say nothing about it."""
        mav, args = _mock_mav(), _steering_args()
        op = _steer(mav, args, SteeringOrder(course_over_ground_deg=90.0))
        resp = _steer_reply(op)
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert "course-over-ground" in resp.detail
        assert not mav.mav.set_attitude_target_send.called

    @pytest.mark.parametrize(
        "order, says",
        [
            (
                SteeringOrder(heading_deg=270.0, rate_of_turn_degps=0.5),
                "rate_of_turn_degps",
            ),
            (SteeringOrder(heading_deg=270.0, turn_radius_m=250.0), "turn_radius_m"),
            (
                SteeringOrder(
                    heading_deg=180.0,
                    turn_direction=TurnDirection.TURN_DIRECTION_STARBOARD,
                ),
                "shortest way",
            ),
        ],
    )
    def test_a_turn_rover_cannot_hold_is_refused(self, order, says):
        """#316's turn: Rover's attitude target turns the shortest way at its
        own rate, so a rate, a radius or a forced side is refused, not
        carried out some other way."""
        mav, args = _mock_mav(), _steering_args()
        op = _steer(mav, args, order)
        resp = _steer_reply(op)
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert says in resp.detail
        assert not mav.mav.set_attitude_target_send.called

    @pytest.mark.parametrize(
        "vehicle_type",
        [
            mavlink_dialect.MAV_TYPE_QUADROTOR,
            mavlink_dialect.MAV_TYPE_SUBMARINE,
            None,
        ],
    )
    def test_other_vehicles_are_refused(self, vehicle_type):
        """ArduPilot Copter reads thrust as a climb rate: it would climb at
        full speed."""
        mav, args = _mock_mav(), _steering_args()
        args._vehicle_type = vehicle_type
        resp = _steer_reply(_steer(mav, args, SteeringOrder(heading_deg=90.0)))
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert not mav.mav.set_attitude_target_send.called

    def test_a_rover_on_another_autopilot_is_refused(self):
        mav, args = _mock_mav(), _steering_args()
        mavlink2keelson._AUTOPILOT_BY_COMPONENT[_VEHICLE] = (
            mavlink_dialect.MAV_AUTOPILOT_PX4
        )
        resp = _steer_reply(_steer(mav, args, SteeringOrder(heading_deg=90.0)))
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert not mav.mav.set_attitude_target_send.called

    def test_disarmed_it_is_refused(self):
        mav, args = _mock_mav(), _steering_args(armed=False)
        resp = _steer_reply(_steer(mav, args, SteeringOrder(heading_deg=90.0)))
        assert resp.result == CommandResult.COMMAND_RESULT_TEMPORARILY_REJECTED
        assert "arm" in resp.detail
        assert not mav.mav.set_attitude_target_send.called

    @pytest.mark.parametrize("mode", ["MANUAL", "HOLD", None])
    def test_outside_guided_nothing_is_sent(self, mode):
        """Rover ignores SET_ATTITUDE_TARGET outside GUIDED without a word."""
        mav, args = _mock_mav(), _steering_args(mode=mode)
        op = _steer(mav, args, SteeringOrder(heading_deg=90.0))
        resp = _steer_reply(op)
        assert resp.result == CommandResult.COMMAND_RESULT_TEMPORARILY_REJECTED
        assert "set GUIDED first" in resp.detail
        assert not mav.mav.set_attitude_target_send.called

    def test_in_guided_the_heading_is_sent_and_held(self):
        mav, args = _mock_mav(), _steering_args(cruise=1.0, wp_speed=2.0)
        hold = _hold(mav, args)
        op = _steer(mav, args, SteeringOrder(heading_deg=90.0))

        resp = _steer_reply(op)
        # SET_ATTITUDE_TARGET has no ACK.
        assert resp.result == CommandResult.COMMAND_RESULT_NOT_OBSERVABLE
        assert resp.raw_autopilot_result == -1
        mav.mav.set_attitude_target_send.assert_called_once()
        sent = mav.mav.set_attitude_target_send.call_args.args
        assert sent[3] == mavlink2keelson._STEERING_TYPE_MASK
        assert sent[4] == pytest.approx([0.7071068, 0.0, 0.0, 0.7071068], abs=1e-6)
        assert sent[8] == pytest.approx(0.5)  # 1 m/s of WP_SPEED 2 m/s
        assert hold.target[:2] == (90.0, 0.5)
        hold.close()

    def test_without_a_cruise_speed_the_hold_runs_at_wp_speed(self):
        mav, args = _mock_mav(), _steering_args()
        hold = _hold(mav, args)
        op = _steer(mav, args, SteeringOrder(heading_deg=10.0))
        assert "WP_SPEED" in _steer_reply(op).detail
        assert hold.target[1] == 1.0
        hold.close()

    def test_a_cruise_speed_above_wp_speed_is_capped_and_said(self):
        mav, args = _mock_mav(), _steering_args(cruise=5.0, wp_speed=2.0)
        hold = _hold(mav, args)
        op = _steer(mav, args, SteeringOrder(heading_deg=10.0))
        assert "capped" in _steer_reply(op).detail
        assert hold.target[1] == 1.0
        hold.close()

    def test_a_second_order_replaces_the_first(self):
        mav, args = _mock_mav(), _steering_args()
        hold = _hold(mav, args)
        _steer(mav, args, SteeringOrder(heading_deg=10.0))
        _steer(mav, args, SteeringOrder(heading_deg=200.0))
        assert hold.target[0] == 200.0
        hold.close()

    def test_a_refused_order_leaves_a_running_hold_alone(self):
        mav, args = _mock_mav(), _steering_args()
        hold = _hold(mav, args)
        _steer(mav, args, SteeringOrder(heading_deg=10.0))
        _steer(mav, args, SteeringOrder(course_over_ground_deg=90.0))
        assert hold.target[0] == 10.0
        hold.close()


class TestSteeringHoldEnds:
    """A standing order holds until replaced. These are the replacements."""

    def _holding(self):
        mav, args = _mock_mav(), _steering_args()
        hold = _hold(mav, args)
        _steer(mav, args, SteeringOrder(heading_deg=45.0))
        assert hold.active
        return mav, args, hold

    def test_set_navigation_target_ends_it(self):
        mav, args, hold = self._holding()
        op = _make_op(
            NavigationTarget(latitude=57.7, longitude=11.9), "set_navigation_target"
        )
        mavlink2keelson._handle_set_navigation_target(mav, args, op, 0)
        assert not hold.active
        hold.close()

    def test_set_mode_ends_it(self):
        mav, args, hold = self._holding()
        mav.mode_mapping = MagicMock(return_value={"HOLD": 4})
        op = _make_op(SetModeRequest(mode="HOLD"), "set_mode")
        mavlink2keelson._handle_set_mode(mav, args, op, 0)
        assert not hold.active
        hold.close()

    def test_disarm_ends_it(self):
        mav, args, hold = self._holding()
        op = _make_op(ArmRequest(arm=False), "arm")
        mavlink2keelson._handle_arm(mav, args, op, 0)
        assert not hold.active
        hold.close()

    def _latch(self, mav, args):
        latch = mavlink2keelson.EmergencyStopLatch(
            MagicMock(),
            base_path="r",
            entity_id="e",
            source_id="mav/0",
            cut=mavlink2keelson._make_estop_cut(mav, args, 0, MagicMock()),
        )
        args._estop = latch
        return latch

    def test_emergency_stop_ends_it_before_the_cut(self, monkeypatch):
        mav, args, hold = self._holding()
        seen = []
        monkeypatch.setattr(
            mavlink2keelson, "_cut_outputs", lambda *a: seen.append(hold.active)
        )
        self._latch(mav, args).trigger("s-1")
        assert seen == [False]
        hold.close()

    def test_the_legacy_emergency_stop_ends_it(self):
        mav, args, hold = self._holding()
        self._latch(mav, args)
        op = _make_op(EmergencyStopRequest(), "emergency_stop")
        mavlink2keelson._handle_emergency_stop(mav, args, op, 0)
        assert not hold.active
        hold.close()

    def test_a_stop_during_the_call_leaves_no_hold(self, monkeypatch):
        """Latched after the guard, its cut already done: the order must not
        be standing when the stop is reset."""
        mav, args = _mock_mav(), _steering_args()
        hold = _hold(mav, args)
        latch = self._latch(mav, args)

        def slow_param_read(*_):
            latch.trigger("s-1")
            return 1.0, "at WP_SPEED"

        monkeypatch.setattr(mavlink2keelson, "_steering_thrust", slow_param_read)
        op = _steer(mav, args, SteeringOrder(heading_deg=45.0))
        assert "latched" in _decoded_err(op.query)
        assert not op.query.reply.called
        assert not hold.active
        hold.close()

    @pytest.mark.parametrize("mode, armed", [("MANUAL", True), ("GUIDED", False)])
    def test_the_heartbeat_ends_it_for_good(self, mode, armed):
        """A brief visit to another mode between two re-sends counts."""
        mav, args, hold = self._holding()
        hold.hook(mav, _heartbeat(mode, armed))
        assert not hold.active
        hold.hook(mav, _heartbeat("GUIDED", True))
        assert not hold.active
        hold.close()

    def test_other_heartbeats_leave_it_alone(self):
        mav, args, hold = self._holding()
        hold.hook(mav, _heartbeat("GUIDED", True))
        hold.hook(mav, _heartbeat("MANUAL", False, system=2))
        assert hold.active
        hold.close()

    def test_nothing_is_sent_after_it_ends(self):
        mav, args, hold = self._holding()
        hold.stop("test")
        hold._send()
        assert mav.mav.set_attitude_target_send.call_count == 1
        hold.close()


class TestSteeringHoldWorker:
    def test_the_target_is_resent(self):
        """Rover drops a heading target after 3 s without a new one."""
        mav, args = _mock_mav(), _steering_args()
        hold = _hold(mav, args)
        hold.start(30.0, 0.5, 0)
        hold._send()
        hold._send()
        assert mav.mav.set_attitude_target_send.call_count == 3
        hold.close()

    def test_the_default_interval_beats_rovers_timeout(self):
        assert mavlink2keelson.STEERING_RESEND_S <= 1.5

    def test_the_worker_thread_resends_on_its_own_and_stops_on_close(self):
        mav, args = _mock_mav(), _steering_args()
        hold = mavlink2keelson.SteeringHold(mav, args, interval_s=0.02)
        hold.start(30.0, 0.5, 0)
        deadline = time.monotonic() + 2.0
        while mav.mav.set_attitude_target_send.call_count < 3:
            assert time.monotonic() < deadline, "worker never re-sent"
            time.sleep(0.01)
        hold.close()
        assert not hold._thread.is_alive()


class TestCruiseSpeedDuringAHold:
    def _cruise(self, mav, args, speed):
        op = _make_op(SetCruiseSpeedRequest(speed_mps=speed), "set_cruise_speed")
        mavlink2keelson._handle_set_cruise_speed(mav, args, op, 0)
        resp = SetCruiseSpeedResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        return resp

    def test_it_retargets_the_hold_instead_of_do_change_speed(self):
        """Rover fails DO_CHANGE_SPEED while it holds a heading."""
        mav, args = _mock_mav(), _steering_args(wp_speed=2.0)
        hold = _hold(mav, args)
        _steer(mav, args, SteeringOrder(heading_deg=45.0))
        resp = self._cruise(mav, args, 1.5)
        assert resp.result == CommandResult.COMMAND_RESULT_ACCEPTED
        assert not mav.mav.command_long_send.called
        assert hold.target[1] == pytest.approx(0.75)
        assert args._cruise_speed_mps == 1.5
        hold.close()

    def test_above_wp_speed_it_is_refused_and_the_speed_kept(self):
        mav, args = _mock_mav(), _steering_args(cruise=1.0, wp_speed=2.0)
        hold = _hold(mav, args)
        _steer(mav, args, SteeringOrder(heading_deg=45.0))
        resp = self._cruise(mav, args, 3.0)
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert "WP_SPEED" in resp.detail
        assert hold.target[1] == pytest.approx(0.5)
        assert args._cruise_speed_mps == 1.0
        hold.close()

    def test_an_accepted_cruise_speed_is_remembered_for_the_next_hold(self):
        mav, args = _mock_mav(), _steering_args(wp_speed=2.0)
        _program_ack(mav, _fake_ack(mavlink_dialect.MAV_CMD_DO_CHANGE_SPEED, 0))
        resp = self._cruise(mav, args, 1.0)
        assert resp.result == CommandResult.COMMAND_RESULT_ACCEPTED
        assert args._cruise_speed_mps == 1.0


class TestSetMode:
    def _mav_with_modes(self, modes: dict[str, int]):
        mav = _mock_mav()
        mav.mode_mapping = MagicMock(return_value=modes)
        return mav

    def test_known_mode_sends_do_set_mode(self):
        # set_mode now goes via MAV_CMD_DO_SET_MODE (COMMAND_LONG) rather
        # than the legacy SET_MODE message -- the COMMAND_LONG path is
        # acked by the autopilot, the SET_MODE one isn't.
        mav = self._mav_with_modes({"MANUAL": 0, "GUIDED": 15})
        req = SetModeRequest(mode="GUIDED")
        op = _make_op(req, "set_mode")
        mavlink2keelson._handle_set_mode(mav, _args(), op, 0)

        assert not mav.mav.set_mode_send.called
        assert mav.mav.command_long_send.called
        call = mav.mav.command_long_send.call_args.args
        # Positional: target_sys, target_comp, command, confirmation,
        # param1..param7. command should be DO_SET_MODE, param1 carries the
        # CUSTOM_MODE_ENABLED base-mode flag, param2 the custom mode id.
        assert call[2] == mavlink_dialect.MAV_CMD_DO_SET_MODE
        assert call[4] == pytest.approx(
            float(mavlink_dialect.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED)
        )
        assert call[5] == pytest.approx(15.0)
        op.query.reply.assert_called_once()
        SetModeResponse().ParseFromString(op.query.reply.call_args.args[1])

    def test_unknown_mode_returns_error(self):
        mav = self._mav_with_modes({"MANUAL": 0})
        req = SetModeRequest(mode="WARP_SPEED")
        op = _make_op(req, "set_mode")
        mavlink2keelson._handle_set_mode(mav, _args(), op, 0)

        assert not mav.mav.command_long_send.called
        assert not op.query.reply.called
        err = _decoded_err(op.query)
        assert "WARP_SPEED" in err
        assert "MANUAL" in err  # listed alongside known modes

    def test_empty_mode_returns_error(self):
        mav = _mock_mav()
        req = SetModeRequest(mode="")
        op = _make_op(req, "set_mode")
        mavlink2keelson._handle_set_mode(mav, _args(), op, 0)
        assert "empty" in _decoded_err(op.query)


# ---------------------------------------------------------------------------
# emergency_stop, save_params
# ---------------------------------------------------------------------------


class TestCrashStop:
    def test_answers_unsupported_and_sends_nothing(self):
        # MAVLink has no crash stop; substituting a disarm or a hold would be
        # a different order (keelson VehicleNavigation.crash_stop).
        mav = _mock_mav()
        op = _make_op(CrashStopRequest(), "crash_stop")
        mavlink2keelson._handle_crash_stop(mav, _args(), op, 0)
        mav.mav.command_long_send.assert_not_called()
        resp = CrashStopResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_UNSUPPORTED
        assert "emergency_stop" in resp.detail


class TestEmergencyStop:
    def test_copter_sends_flight_termination(self):
        mav = _mock_mav()
        op = _make_op(EmergencyStopRequest(), "emergency_stop")
        args = _args(vehicle_type=mavlink_dialect.MAV_TYPE_QUADROTOR)
        mavlink2keelson._handle_emergency_stop(mav, args, op, 0)

        call = mav.mav.command_long_send.call_args.args
        assert call[2] == mavlink_dialect.MAV_CMD_DO_FLIGHTTERMINATION
        assert call[4] == pytest.approx(1.0)
        op.query.reply.assert_called_once()
        EmergencyStopResponse().ParseFromString(op.query.reply.call_args.args[1])

    def test_unknown_vehicle_type_falls_back_to_flight_termination(self):
        # vehicle_type=None models the boot HEARTBEAT capture not having
        # run / an unidentified vehicle — keep the original mapping.
        mav = _mock_mav()
        op = _make_op(EmergencyStopRequest(), "emergency_stop")
        mavlink2keelson._handle_emergency_stop(mav, _args(), op, 0)

        call = mav.mav.command_long_send.call_args.args
        assert call[2] == mavlink_dialect.MAV_CMD_DO_FLIGHTTERMINATION

    @pytest.mark.parametrize(
        "vehicle_type",
        [
            mavlink_dialect.MAV_TYPE_GROUND_ROVER,
            mavlink_dialect.MAV_TYPE_SURFACE_BOAT,
        ],
    )
    def test_rover_boat_force_disarms(self, vehicle_type):
        mav = _mock_mav()
        op = _make_op(EmergencyStopRequest(), "emergency_stop")
        args = _args(vehicle_type=vehicle_type)
        mavlink2keelson._handle_emergency_stop(mav, args, op, 0)

        # Rover/boat firmware has no flight termination — emergency_stop
        # must force-disarm rather than send a no-op FLIGHTTERMINATION.
        call = mav.mav.command_long_send.call_args.args
        # Positional: target_sys, target_comp, command, confirmation,
        # param1..param7
        assert call[2] == mavlink_dialect.MAV_CMD_COMPONENT_ARM_DISARM
        assert call[4] == pytest.approx(0.0)  # param1: disarm
        assert call[5] == pytest.approx(21196.0)  # param2: force magic
        op.query.reply.assert_called_once()
        resp = EmergencyStopResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert "force-disarm" in resp.detail


class TestEmergencyStopLatch:
    """emergency_stop/v1 latch wiring: acts guarded, reads served, the legacy
    RPC feeding the same latch and the cut dropping every axis connection."""

    def _latch(self, mav, args, control_axis_state):
        latch = mavlink2keelson.EmergencyStopLatch(
            MagicMock(),
            base_path="r",
            entity_id="e",
            source_id="mav/0",
            cut=mavlink2keelson._make_estop_cut(mav, args, 0, control_axis_state),
        )
        args._estop = latch
        return latch

    def test_acts_refused_and_reads_served_while_latched(self):
        mav = _mock_mav()
        args = _args()
        latch = self._latch(mav, args, MagicMock())
        handlers = mavlink2keelson._build_rpc_handlers(
            {"arm": MagicMock(), "get_param": MagicMock()}, mav, args, 0, latch
        )
        latch.trigger("s-1")

        act = _make_op(EmergencyStopRequest(), "arm")
        handlers["arm"](act)
        act.query.reply_err.assert_called_once()
        err = ErrorResponse()
        err.ParseFromString(act.query.reply_err.call_args.args[0])
        assert err.code == ErrorResponse.Code.INVALID_STATE

        read = _make_op(EmergencyStopRequest(), "get_param")
        handlers["get_param"](read)
        read.query.reply_err.assert_not_called()

    def test_legacy_rpc_latches_and_drops_axis_connections(self):
        mav = _mock_mav()
        args = _args(vehicle_type=mavlink_dialect.MAV_TYPE_SURFACE_BOAT)
        axes = MagicMock()
        latch = self._latch(mav, args, axes)

        op = _make_op(EmergencyStopRequest(), "emergency_stop")
        mavlink2keelson._handle_emergency_stop(mav, args, op, 0)

        assert latch.latched
        axes.set_mapping.assert_called_once()
        assert len(axes.set_mapping.call_args.args[0].axes) == 0
        call = mav.mav.command_long_send.call_args.args
        assert call[2] == mavlink_dialect.MAV_CMD_COMPONENT_ARM_DISARM
        resp = EmergencyStopResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert "force-disarm" in resp.detail

    @pytest.mark.parametrize(
        "interface,procedure",
        [
            (interface, procedure)
            for interface, handlers in mavlink2keelson._RPC_HANDLERS_BY_INTERFACE.items()
            for procedure in handlers
            if procedure not in mavlink2keelson._SERVED_WHILE_LATCHED
        ],
    )
    def test_every_act_in_the_handler_table_is_refused_while_latched(
        self, interface, procedure
    ):
        # Pins the real table, so a procedure added later is guarded too.
        mav = _mock_mav()
        args = _args()
        latch = self._latch(mav, args, MagicMock())
        handlers = mavlink2keelson._build_rpc_handlers(
            mavlink2keelson._RPC_HANDLERS_BY_INTERFACE[interface], mav, args, 0, latch
        )
        latch.trigger("s-1")
        mav.mav.reset_mock()

        op = _make_op(EmergencyStopRequest(), procedure)
        handlers[procedure](op)

        err = ErrorResponse()
        err.ParseFromString(op.query.reply_err.call_args.args[0])
        assert err.code == ErrorResponse.Code.INVALID_STATE
        assert not mav.mav.method_calls  # nothing sent to the autopilot

    def test_unaccepted_cut_is_retried_and_logged(self, caplog):
        mav = _mock_mav()  # never ACKs
        args = _args(vehicle_type=mavlink_dialect.MAV_TYPE_SURFACE_BOAT)
        latch = self._latch(mav, args, MagicMock())

        with caplog.at_level("ERROR"):
            latch.trigger("s-1")

        assert latch.latched
        assert mav.mav.command_long_send.call_count == mavlink2keelson._CUT_ATTEMPTS
        assert any("NOT accepted" in r.message for r in caplog.records)

    @staticmethod
    def _commands(mav):
        return [c.args[2] for c in mav.mav.command_long_send.call_args_list]

    def test_stop_cuts_first_and_then_holds(self, caplog):
        mav = _mock_mav()  # never ACKs: the cut fails, HOLD is still sent
        mav.mode_mapping.return_value = {"MANUAL": 0, "HOLD": 4, "AUTO": 10}
        args = _args(vehicle_type=mavlink_dialect.MAV_TYPE_SURFACE_BOAT)
        latch = self._latch(mav, args, MagicMock())

        with caplog.at_level("ERROR"):
            latch.trigger("s-1")

        disarm = mavlink_dialect.MAV_CMD_COMPONENT_ARM_DISARM
        set_mode = mavlink_dialect.MAV_CMD_DO_SET_MODE
        assert self._commands(mav) == (
            [disarm] * mavlink2keelson._CUT_ATTEMPTS
            + [set_mode] * mavlink2keelson._HOLD_ATTEMPTS
        )
        assert mav.mav.command_long_send.call_args.args[5] == pytest.approx(4.0)
        assert any("HOLD mode NOT confirmed" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("mapping", [None, {"MISSION": (29, 4, 4)}, "raises"])
    def test_hold_unavailable_never_fails_the_stop(self, mapping, caplog):
        mav = _mock_mav()
        if mapping == "raises":
            mav.mode_mapping.side_effect = RuntimeError("no heartbeat")
        else:
            mav.mode_mapping.return_value = mapping
        args = _args(vehicle_type=mavlink_dialect.MAV_TYPE_GROUND_ROVER)
        with caplog.at_level("ERROR"):
            mavlink2keelson._hold_after_cut(mav, args, 0)
        mav.mav.command_long_send.assert_not_called()
        assert any("HOLD mode NOT confirmed" in r.getMessage() for r in caplog.records)

    def test_hold_is_rover_and_boat_only(self):
        mav = _mock_mav()
        mav.mode_mapping.return_value = {"HOLD": 4}
        args = _args(vehicle_type=mavlink_dialect.MAV_TYPE_QUADROTOR)
        mavlink2keelson._hold_after_cut(mav, args, 0)
        mav.mav.command_long_send.assert_not_called()

    def test_mapping_installed_past_the_guard_is_dropped_when_latched(
        self, monkeypatch
    ):
        # set_control_mapping passed the guard, then a STOP latched while it
        # read SYSID_MYGCS: the mapping it installs must not survive.
        monkeypatch.setattr(
            mavlink2keelson, "_read_params", lambda *a, **kw: {"SYSID_MYGCS": 255.0}
        )
        mav = _mock_mav()
        axes = MagicMock()
        args = argparse.Namespace(
            _control_axis_state=axes,
            mavlink_url="udpin:0.0.0.0:14550",
            target_system=1,
            source_system=255,
            _vehicle_type=None,
        )
        latch = self._latch(mav, args, axes)
        latch.trigger("s-1")
        axes.reset_mock()

        req = ControlAxisMapping(
            axes={"steering": ControlAxis(subject="joystick_x_pct", source_id="js")}
        )
        op = _make_op(req, "set_control_mapping")
        mavlink2keelson._handle_set_control_mapping(mav, args, op, 0)

        assert len(axes.set_mapping.call_args.args[0].axes) == 0
        err = ErrorResponse()
        err.ParseFromString(op.query.reply_err.call_args.args[0])
        assert err.code == ErrorResponse.Code.INVALID_STATE

    def test_legacy_rpc_while_latched_keeps_the_latched_request_id(self):
        mav = _mock_mav()
        args = _args(vehicle_type=mavlink_dialect.MAV_TYPE_SURFACE_BOAT)
        latch = self._latch(mav, args, MagicMock())
        latch.trigger("s-1")

        op = _make_op(EmergencyStopRequest(), "emergency_stop")
        mavlink2keelson._handle_emergency_stop(mav, args, op, 0)

        assert latch.state().request_id == "s-1"
        op.query.reply.assert_called_once()


class TestSaveParams:
    def test_sends_preflight_storage(self):
        mav = _mock_mav()
        op = _make_op(SaveParamsRequest(), "save_params")
        mavlink2keelson._handle_save_params(mav, _args(), op, 0)

        call = mav.mav.command_long_send.call_args.args
        assert call[2] == mavlink_dialect.MAV_CMD_PREFLIGHT_STORAGE
        assert call[4] == pytest.approx(1.0)  # write
        assert call[5] == pytest.approx(-1.0)  # ignore other slots
        op.query.reply.assert_called_once()
        SaveParamsResponse().ParseFromString(op.query.reply.call_args.args[1])


# ---------------------------------------------------------------------------
# clear_mission, set_current_waypoint, enable_geofence
# ---------------------------------------------------------------------------


class TestClearMission:
    def test_sends_mission_clear_all(self):
        mav = _mock_mav()
        op = _make_op(ClearMissionRequest(), "clear_mission")
        mavlink2keelson._handle_clear_mission(mav, _args(), op, 0)
        assert mav.mav.mission_clear_all_send.called
        op.query.reply.assert_called_once()
        ClearMissionResponse().ParseFromString(op.query.reply.call_args.args[1])


class TestSetCurrentWaypoint:
    def test_sends_mission_set_current(self):
        mav = _mock_mav()
        op = _make_op(SetCurrentWaypointRequest(seq=4), "set_current_waypoint")
        mavlink2keelson._handle_set_current_waypoint(mav, _args(), op, 0)
        call = mav.mav.mission_set_current_send.call_args.args
        # (target_sys, target_comp, seq)
        assert call[2] == 4
        op.query.reply.assert_called_once()
        SetCurrentWaypointResponse().ParseFromString(op.query.reply.call_args.args[1])

    def test_skips_stale_periodic_mission_current(self):
        """ArduPilot streams MISSION_CURRENT periodically; a frame in flight
        when the command is sent still carries the pre-command seq. The
        handler must skip that stale frame and wait for one reporting the
        requested seq rather than falsely returning NOT_OBSERVABLE."""
        mav = _mock_mav()

        def _mission_current(seq):
            m = MagicMock()
            m.get_type = MagicMock(return_value="MISSION_CURRENT")
            m.seq = seq
            return m

        # Stale (pre-command) frame first, then the real confirmation.
        _program_ack(mav, _mission_current(2), _mission_current(7))
        op = _make_op(SetCurrentWaypointRequest(seq=7), "set_current_waypoint")
        mavlink2keelson._handle_set_current_waypoint(mav, _args(), op, 0)

        resp = SetCurrentWaypointResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_ACCEPTED
        assert resp.seq_actual == 7


class TestEnableGeofence:
    @pytest.mark.parametrize("enabled,expected", [(True, 1.0), (False, 0.0)])
    def test_param1_reflects_enabled(self, enabled, expected):
        mav = _mock_mav()
        op = _make_op(EnableGeofenceRequest(enabled=enabled), "enable_geofence")
        mavlink2keelson._handle_enable_geofence(mav, _args(), op, 0)
        call = mav.mav.command_long_send.call_args.args
        assert call[2] == mavlink_dialect.MAV_CMD_DO_FENCE_ENABLE
        assert call[4] == pytest.approx(expected)
        op.query.reply.assert_called_once()
        EnableGeofenceResponse().ParseFromString(op.query.reply.call_args.args[1])


# ---------------------------------------------------------------------------
# Startup check: SYSID_MYGCS vs --source-system
# ---------------------------------------------------------------------------


class TestGcsSysidWarning:
    """ArduPilot silently drops RC_CHANNELS_OVERRIDE unless --source-system
    matches SYSID_MYGCS — _warn_on_gcs_sysid_mismatch turns that silent
    failure into a loud startup warning."""

    @staticmethod
    def _args(source_system, mavlink_url="udpin:0.0.0.0:14550"):
        return argparse.Namespace(
            mavlink_url=mavlink_url,
            target_system=1,
            target_component=0,
            source_system=source_system,
        )

    def test_warns_on_mismatch(self, monkeypatch, caplog):
        monkeypatch.setattr(
            mavlink2keelson, "_read_params", lambda *a, **kw: {"SYSID_MYGCS": 255.0}
        )
        with caplog.at_level("WARNING"):
            mavlink2keelson._warn_on_gcs_sysid_mismatch(MagicMock(), self._args(254))
        assert any("SILENTLY DROP" in r.getMessage() for r in caplog.records)

    def test_quiet_on_match(self, monkeypatch, caplog):
        monkeypatch.setattr(
            mavlink2keelson, "_read_params", lambda *a, **kw: {"SYSID_MYGCS": 254.0}
        )
        with caplog.at_level("WARNING"):
            mavlink2keelson._warn_on_gcs_sysid_mismatch(MagicMock(), self._args(254))
        assert not any("SILENTLY DROP" in r.getMessage() for r in caplog.records)

    def test_skips_param_read_for_tlog(self, monkeypatch):
        called = []
        monkeypatch.setattr(
            mavlink2keelson, "_read_params", lambda *a, **kw: called.append(1) or {}
        )
        mavlink2keelson._warn_on_gcs_sysid_mismatch(
            MagicMock(), self._args(254, mavlink_url="tlog:flight.tlog")
        )
        assert called == [], "tlog replay has no live autopilot to query"

    def test_quiet_when_param_absent(self, monkeypatch, caplog):
        """PX4 has no SYSID_MYGCS; a dropped PARAM_VALUE lands here too.
        Either way the check stays quiet rather than warning spuriously."""
        monkeypatch.setattr(mavlink2keelson, "_read_params", lambda *a, **kw: {})
        with caplog.at_level("WARNING"):
            mavlink2keelson._warn_on_gcs_sysid_mismatch(MagicMock(), self._args(254))
        assert not any("SILENTLY DROP" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# VehicleControl: control-axis-mapping runtime + RPCs
# ---------------------------------------------------------------------------


def _wrap_zenoh_bytes(payload_bytes: bytes):
    """Wrap raw bytes in a mock zenoh payload with .to_bytes() — matches
    the shape the subscriber callback expects (sample.payload.to_bytes())."""
    p = MagicMock()
    p.to_bytes = MagicMock(return_value=payload_bytes)
    return p


def _mock_sample(value_pct: float):
    sample = MagicMock()
    tf = _TF(value=value_pct)
    tf.timestamp.GetCurrentTime()
    sample.payload = _wrap_zenoh_bytes(_enclose(tf.SerializeToString()))
    return sample


class TestControlAxisState:
    def _make_state(
        self,
        entity_id="motorboat-01",
        steering_channel=1,
        throttle_channel=3,
        target_system=1,
    ):
        session = MagicMock()
        session.declare_subscriber = MagicMock(side_effect=lambda key, cb: MagicMock())
        args = argparse.Namespace(
            realm="rise",
            entity_id=entity_id,
            steering_channel=steering_channel,
            throttle_channel=throttle_channel,
            target_system=target_system,
        )
        mav = _mock_mav()
        state = mavlink2keelson.ControlAxisState(session, args, mav)
        return state, session, mav

    def test_nothing_emitted_while_blocked(self):
        # The emergency stop gate: a mapping that is installed anyway
        # (raced a STOP) drives nothing while the latch is set.
        state, session, mav = self._make_state()
        state.blocked = lambda: True
        state.set_mapping(
            ControlAxisMapping(
                axes={"steering": ControlAxis(subject="joystick_x_pct", source_id="js")}
            )
        )
        callback = session.declare_subscriber.call_args.args[1]
        callback(_mock_sample(100.0))
        callback(_mock_sample(100.0))
        assert mav.mav.rc_channels_override_send.call_count == 0

    def test_starts_with_no_subscribers(self):
        state, session, _ = self._make_state()
        assert state.get_mapping().axes == {}
        assert not session.declare_subscriber.called

    def test_set_mapping_declares_per_axis_subscribers(self):
        state, session, _ = self._make_state()
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                    "throttle": ControlAxis(subject="joystick_y_pct", source_id="js-1"),
                }
            )
        )
        assert session.declare_subscriber.call_count == 2
        keys = [c.args[0] for c in session.declare_subscriber.call_args_list]
        assert any(k.endswith("joystick_x_pct/js-1") for k in keys)
        assert any(k.endswith("joystick_y_pct/js-1") for k in keys)

    def test_set_mapping_replaces_old_subscribers(self):
        state, session, _ = self._make_state()
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                }
            )
        )
        # Reconfigure with a different source_id.
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-2"),
                }
            )
        )
        # Two declares total (one per set_mapping call).
        assert session.declare_subscriber.call_count == 2

    def test_unknown_axis_name_raises(self):
        state, session, _ = self._make_state()
        with pytest.raises(ValueError, match="unknown axis"):
            state.set_mapping(
                ControlAxisMapping(
                    axes={
                        "ailerons": ControlAxis(
                            subject="joystick_x_pct", source_id="js-1"
                        ),
                    }
                )
            )
        # No partial-apply.
        assert state.get_mapping().axes == {}
        assert not session.declare_subscriber.called

    def test_missing_channel_raises(self):
        state, session, _ = self._make_state(steering_channel=None)
        with pytest.raises(ValueError, match="steering_channel"):
            state.set_mapping(
                ControlAxisMapping(
                    axes={
                        "steering": ControlAxis(
                            subject="joystick_x_pct", source_id="js-1"
                        ),
                    }
                )
            )

    def test_empty_axes_undeclares_all(self):
        state, session, _ = self._make_state()
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                }
            )
        )
        state.set_mapping(ControlAxisMapping())
        assert state.get_mapping().axes == {}

    def test_arrival_emits_rc_override(self):
        state, session, mav = self._make_state(
            steering_channel=1,
            throttle_channel=3,
        )
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                    "throttle": ControlAxis(subject="joystick_y_pct", source_id="js-1"),
                }
            )
        )
        # Pull the on_sample callbacks the subscriber recorded for each axis.
        callbacks = {
            c.args[0].split("/")[-2]: c.args[1]  # subject is second-to-last segment
            for c in session.declare_subscriber.call_args_list
        }
        # The first axis to arrive is blocked by the dead-man (the
        # other axis has not yet published). Emission begins on the
        # arrival that brings every mapped axis up to date, and then
        # continues per-sample.
        callbacks["joystick_x_pct"](_mock_sample(100.0))  # full right
        assert mav.mav.rc_channels_override_send.call_count == 0
        callbacks["joystick_y_pct"](_mock_sample(50.0))  # half forward
        assert mav.mav.rc_channels_override_send.call_count == 1
        callbacks["joystick_x_pct"](_mock_sample(100.0))  # another steering update
        assert mav.mav.rc_channels_override_send.call_count == 2

        last_call = mav.mav.rc_channels_override_send.call_args.args
        # Positional: target_sys, target_comp, c1..c8
        # steering on channel 1 = 100% -> PWM 2000
        assert last_call[2] == 2000
        # throttle on channel 3 = 50% -> PWM 1750
        assert last_call[4] == 1750
        # Unmapped channels stay at 0 ("release override").
        assert last_call[3] == 0
        assert last_call[5] == 0

    def test_unipolar_scaling(self):
        state, session, mav = self._make_state(
            steering_channel=1,
            throttle_channel=3,
        )
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "throttle": ControlAxis(
                        subject="joystick_rt_pct",
                        source_id="js-1",
                        unipolar=True,
                    ),
                }
            )
        )
        cb = session.declare_subscriber.call_args_list[0].args[1]
        # Unipolar: 0 raw -> 0.0 unit -> PWM 1500 (neutral).
        cb(_mock_sample(0.0))
        assert mav.mav.rc_channels_override_send.call_args.args[4] == 1500
        # Unipolar: 100 raw -> 1.0 unit -> PWM 2000 (full forward).
        cb(_mock_sample(100.0))
        assert mav.mav.rc_channels_override_send.call_args.args[4] == 2000

    def test_invert_flag_flips_sign(self):
        state, session, mav = self._make_state(
            steering_channel=1,
            throttle_channel=3,
        )
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "throttle": ControlAxis(
                        subject="joystick_y_pct",
                        source_id="js-1",
                        invert=True,
                    ),
                }
            )
        )
        cb = session.declare_subscriber.call_args_list[0].args[1]
        # +50% bipolar -> +0.5 unit -> invert -> -0.5 -> PWM 1250.
        cb(_mock_sample(50.0))
        assert mav.mav.rc_channels_override_send.call_args.args[4] == 1250

    def test_throttle_gate_skips_close_emissions(self):
        state, session, mav = self._make_state()
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                },
                min_interval_s=10.0,
            )
        )
        cb = session.declare_subscriber.call_args_list[0].args[1]
        cb(_mock_sample(50.0))
        cb(_mock_sample(60.0))  # within throttle window -> dropped
        assert mav.mav.rc_channels_override_send.call_count == 1

    def test_max_axis_age_default_substituted(self):
        # proto3 unset (== 0) substitutes the connector default. get_mapping()
        # echoes the effective value so operators see what is actually
        # gating emission.
        state, _, _ = self._make_state()
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                },
                # max_axis_age_s not set -> 0 in proto3 -> default 1.0
            )
        )
        assert state.get_mapping().max_axis_age_s == pytest.approx(
            mavlink2keelson._DEFAULT_MAX_AXIS_AGE_S
        )
        assert mavlink2keelson._DEFAULT_MAX_AXIS_AGE_S == 1.0

    def test_max_axis_age_explicit_value_preserved(self):
        state, _, _ = self._make_state()
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                },
                max_axis_age_s=0.5,
            )
        )
        assert state.get_mapping().max_axis_age_s == pytest.approx(0.5)

    def test_dead_man_trips_when_axis_goes_stale(self, monkeypatch):
        # Drive time.time so the dead-man trips deterministically.
        clock = [1000.0]
        monkeypatch.setattr(mavlink2keelson.time, "time", lambda: clock[0])
        state, session, mav = self._make_state()
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                    "throttle": ControlAxis(subject="joystick_y_pct", source_id="js-1"),
                },
                max_axis_age_s=0.5,
            )
        )
        callbacks = {
            c.args[0].split("/")[-2]: c.args[1]
            for c in session.declare_subscriber.call_args_list
        }
        # Both axes arrive close in time -> emission flows.
        callbacks["joystick_x_pct"](_mock_sample(20.0))
        callbacks["joystick_y_pct"](_mock_sample(30.0))
        assert mav.mav.rc_channels_override_send.call_count == 1

        # Time advances past the 0.5 s gate; steering keeps publishing,
        # throttle goes quiet. Emission should stop.
        clock[0] += 0.6
        callbacks["joystick_x_pct"](_mock_sample(25.0))
        assert mav.mav.rc_channels_override_send.call_count == 1  # gated

        # Throttle resumes; emission resumes.
        callbacks["joystick_y_pct"](_mock_sample(35.0))
        assert mav.mav.rc_channels_override_send.call_count == 2

    def test_state_transition_logs_fire_once_per_edge(self, monkeypatch, caplog):
        # Verify that we log the engage / disengage edges exactly once
        # — not once per sample. Engage on the second arrival (first
        # arrival blocks because the other axis hasn't published yet),
        # disengage when an axis goes stale, re-engage on recovery.
        clock = [2000.0]
        monkeypatch.setattr(mavlink2keelson.time, "time", lambda: clock[0])
        state, session, _ = self._make_state()
        state.set_mapping(
            ControlAxisMapping(
                axes={
                    "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
                    "throttle": ControlAxis(subject="joystick_y_pct", source_id="js-1"),
                },
                max_axis_age_s=0.5,
            )
        )
        callbacks = {
            c.args[0].split("/")[-2]: c.args[1]
            for c in session.declare_subscriber.call_args_list
        }

        caplog.set_level("INFO", logger="mavlink2keelson")
        # First steering arrival: blocked (throttle hasn't published).
        # No "disengage" log because we were never emitting in the first
        # place — disengage edge only fires from emitting -> blocked.
        callbacks["joystick_x_pct"](_mock_sample(10.0))
        # Throttle arrives: engage edge.
        callbacks["joystick_y_pct"](_mock_sample(20.0))
        # Several more samples while engaged — no extra "engaged" lines.
        callbacks["joystick_x_pct"](_mock_sample(11.0))
        callbacks["joystick_x_pct"](_mock_sample(12.0))
        callbacks["joystick_y_pct"](_mock_sample(21.0))

        engage_lines = [r for r in caplog.records if "control engaged" in r.message]
        disengage_lines = [
            r for r in caplog.records if "control disengaged" in r.message
        ]
        assert len(engage_lines) == 1
        assert len(disengage_lines) == 0

        # Throttle goes stale; next steering sample trips the dead-man.
        clock[0] += 0.6
        callbacks["joystick_x_pct"](_mock_sample(13.0))
        # And another sample while disengaged — no extra "disengaged" lines.
        callbacks["joystick_x_pct"](_mock_sample(14.0))

        disengage_lines = [
            r for r in caplog.records if "control disengaged" in r.message
        ]
        assert len(disengage_lines) == 1
        assert "throttle" in disengage_lines[0].message


class TestControlAxisMappingRpcs:
    @staticmethod
    def _args(state, source_system=255, mavlink_url="udpin:0.0.0.0:14550"):
        return argparse.Namespace(
            _control_axis_state=state,
            mavlink_url=mavlink_url,
            target_system=1,
            source_system=source_system,
        )

    def test_set_mapping_calls_state(self, monkeypatch):
        # SYSID_MYGCS matches --source-system -> guard passes, mapping applies.
        monkeypatch.setattr(
            mavlink2keelson, "_read_params", lambda *a, **kw: {"SYSID_MYGCS": 255.0}
        )
        state = MagicMock()
        args = self._args(state, source_system=255)
        req = ControlAxisMapping(
            axes={
                "steering": ControlAxis(subject="joystick_x_pct", source_id="js-1"),
            }
        )
        op = _make_op(req, "set_control_mapping")
        mavlink2keelson._handle_set_control_mapping(MagicMock(), args, op, 0)

        state.set_mapping.assert_called_once()
        passed = state.set_mapping.call_args.args[0]
        assert "steering" in passed.axes
        op.query.reply.assert_called_once()
        ControlAxisMappingAck().ParseFromString(op.query.reply.call_args.args[1])

    def test_set_mapping_value_error_returns_error_response(self, monkeypatch):
        monkeypatch.setattr(
            mavlink2keelson, "_read_params", lambda *a, **kw: {"SYSID_MYGCS": 255.0}
        )
        state = MagicMock()
        state.set_mapping.side_effect = ValueError("unknown axis 'ailerons'")
        args = self._args(state, source_system=255)
        op = _make_op(ControlAxisMapping(), "set_control_mapping")
        mavlink2keelson._handle_set_control_mapping(MagicMock(), args, op, 0)

        assert not op.query.reply.called
        err = _decoded_err(op.query)
        assert "ailerons" in err

    def test_set_mapping_rejects_on_sysid_mismatch(self, monkeypatch):
        # Autopilot reports SYSID_MYGCS 254 but we heartbeat as 255: ArduPilot
        # would silently drop our overrides, so the mapping is refused and
        # never installed.
        monkeypatch.setattr(
            mavlink2keelson, "_read_params", lambda *a, **kw: {"SYSID_MYGCS": 254.0}
        )
        state = MagicMock()
        args = self._args(state, source_system=255)
        op = _make_op(ControlAxisMapping(), "set_control_mapping")
        mavlink2keelson._handle_set_control_mapping(MagicMock(), args, op, 0)

        assert not state.set_mapping.called
        assert not op.query.reply.called
        err = _decoded_err(op.query)
        assert "SYSID_MYGCS 254" in err
        assert "--source-system 255" in err

    def test_set_mapping_allows_when_sysid_absent(self, monkeypatch):
        # PX4 (no SYSID_MYGCS) or a dropped PARAM_VALUE -> cannot confirm a
        # problem -> the mapping is applied rather than spuriously refused.
        monkeypatch.setattr(mavlink2keelson, "_read_params", lambda *a, **kw: {})
        state = MagicMock()
        args = self._args(state, source_system=255)
        op = _make_op(ControlAxisMapping(), "set_control_mapping")
        mavlink2keelson._handle_set_control_mapping(MagicMock(), args, op, 0)

        state.set_mapping.assert_called_once()
        op.query.reply.assert_called_once()

    def test_set_mapping_skips_sysid_read_for_tlog(self, monkeypatch):
        # tlog replay has no live autopilot to query — never hit the wire.
        called = []
        monkeypatch.setattr(
            mavlink2keelson, "_read_params", lambda *a, **kw: called.append(1) or {}
        )
        state = MagicMock()
        args = self._args(state, source_system=255, mavlink_url="tlog:flight.tlog")
        op = _make_op(ControlAxisMapping(), "set_control_mapping")
        mavlink2keelson._handle_set_control_mapping(MagicMock(), args, op, 0)

        assert called == []
        state.set_mapping.assert_called_once()
        op.query.reply.assert_called_once()

    def test_get_mapping_returns_state(self):
        state = MagicMock()
        state.get_mapping.return_value = ControlAxisMapping(
            axes={
                "steering": ControlAxis(
                    entity_id="motorboat-01",
                    subject="joystick_x_pct",
                    source_id="js-1",
                ),
            }
        )
        args = argparse.Namespace(_control_axis_state=state)
        op = _make_op(ControlAxisMapping(), "get_control_mapping")
        mavlink2keelson._handle_get_control_mapping(MagicMock(), args, op, 0)

        op.query.reply.assert_called_once()
        resp = ControlAxisMapping()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert "steering" in resp.axes
        assert resp.axes["steering"].subject == "joystick_x_pct"


# ---------------------------------------------------------------------------
# Helpers for MAVLink protocol tests
# ---------------------------------------------------------------------------


def _scripted_recv(messages, mav=None):
    """Build a recv_match side_effect that yields each message in order
    (filtered by the ``type`` kwarg) so callers can interleave multiple
    message types into one script. When ``mav`` is provided, the same
    messages are also queued onto :class:`_ProgrammedHookList` so handlers
    that have migrated to :func:`mavlink2keelson.subscribe` are fed via
    the hooks path (each subscription's predicate filters out the ones
    meant for siblings)."""
    queue_by_type: dict[str, list] = {}
    catchall: list = []
    for msg in messages:
        mtype = (
            msg.get_type() if hasattr(msg, "get_type") else getattr(msg, "_type", None)
        )
        if mtype is None:
            catchall.append(msg)
        else:
            queue_by_type.setdefault(mtype, []).append(msg)

    def _recv(type=None, blocking=False, timeout=0):
        # type may be a list (e.g. mission protocol passes a list of accepted
        # types) or a single string.
        if type is None:
            if catchall:
                return catchall.pop(0)
            return None
        wanted = [type] if isinstance(type, str) else list(type)
        for t in wanted:
            if queue_by_type.get(t):
                return queue_by_type[t].pop(0)
        return None

    if mav is not None and isinstance(mav.message_hooks, _ProgrammedHookList):
        mav.message_hooks._pending = list(messages)

    return _recv


class _FakeMavMsg:
    """Small stand-in for a parsed pymavlink message. Avoids constructing
    real dialect messages (with all their required fields) when the
    handler only reads a handful of attributes."""

    def __init__(self, msg_type: str, **fields):
        self._type = msg_type
        for k, v in fields.items():
            setattr(self, k, v)

    def get_type(self):
        return self._type


# ---------------------------------------------------------------------------
# download_mission
# ---------------------------------------------------------------------------


class TestDownloadMission:
    def test_happy_path_round_trips_items(self):
        # SITL responds with MISSION_COUNT then one MISSION_ITEM_INT per seq.
        mav = _mock_mav()
        items = [
            _FakeMavMsg(
                "MISSION_ITEM_INT",
                seq=i,
                frame=3,
                command=16,
                current=0,
                autocontinue=1,
                param1=0.0,
                param2=0.0,
                param3=0.0,
                param4=0.0,
                x=575780000 + i,
                y=119500000 + i,
                z=10.0,
                mission_type=0,
            )
            for i in range(3)
        ]
        mav.recv_match = MagicMock(
            side_effect=_scripted_recv(
                [_FakeMavMsg("MISSION_COUNT", count=3), *items], mav
            )
        )
        op = _make_op(Mission(), "download_mission")
        mavlink2keelson._handle_download_mission(mav, _args(), op, 0)

        op.query.reply.assert_called_once()
        resp = Mission()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert len(resp.items) == 3
        # cmd=16 = MAV_CMD_NAV_WAYPOINT → waypoint variant.
        # x/y were sent in degE7 (1e-7 deg); decoded into lat/lon degrees.
        assert resp.items[0].WhichOneof("step") == "waypoint"
        assert resp.items[0].waypoint.position.latitude_deg == pytest.approx(57.578)
        assert resp.items[0].waypoint.position.longitude_deg == pytest.approx(11.95)
        assert resp.items[2].waypoint.position.latitude_deg == pytest.approx(57.5780002)
        # mission_request_list was sent up front, plus one request per item.
        assert mav.mav.mission_request_list_send.called
        assert mav.mav.mission_request_int_send.call_count == 3
        # ACK closes the protocol exchange.
        assert mav.mav.mission_ack_send.called

    def test_empty_mission_returns_empty(self):
        mav = _mock_mav()
        mav.recv_match = MagicMock(
            side_effect=_scripted_recv([_FakeMavMsg("MISSION_COUNT", count=0)])
        )
        op = _make_op(Mission(), "download_mission")
        mavlink2keelson._handle_download_mission(mav, _args(), op, 0)

        resp = Mission()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert len(resp.items) == 0
        assert not mav.mav.mission_request_int_send.called

    def test_no_mission_count_returns_empty(self):
        # Autopilot never answered MISSION_REQUEST_LIST. Handler must not
        # block forever — _download_mission_items returns [] after the
        # 3-second MISSION_COUNT timeout.
        mav = _mock_mav()
        mav.recv_match = MagicMock(return_value=None)
        op = _make_op(Mission(), "download_mission")
        mavlink2keelson._handle_download_mission(mav, _args(), op, 0)

        resp = Mission()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert len(resp.items) == 0
        # Even with no items we still send the request_list.
        assert mav.mav.mission_request_list_send.called

    def test_item_timeout_returns_partial(self):
        # MISSION_COUNT said 3 items, but the autopilot only delivers seq=0
        # before going silent. Handler stops at the timeout with the items
        # collected so far.
        mav = _mock_mav()
        item0 = _FakeMavMsg(
            "MISSION_ITEM_INT",
            seq=0,
            frame=3,
            command=16,
            current=0,
            autocontinue=1,
            param1=0.0,
            param2=0.0,
            param3=0.0,
            param4=0.0,
            x=1,
            y=2,
            z=3.0,
            mission_type=0,
        )

        def _recv(type=None, blocking=False, timeout=0):
            wanted = [type] if isinstance(type, str) else list(type or [])
            if "MISSION_COUNT" in wanted:
                return _FakeMavMsg("MISSION_COUNT", count=3)
            if "MISSION_ITEM_INT" in wanted:
                # Hand out seq=0 once, then stall.
                if not getattr(_recv, "_handed_out", False):
                    _recv._handed_out = True
                    return item0
                return None
            return None

        mav.recv_match = MagicMock(side_effect=_recv)
        # Post-migration delivery: MISSION_COUNT then a single MISSION_ITEM_INT
        # fire on each hook installation; the per-type predicate keeps only
        # what each subscription cares about, so the COUNT subscription gets
        # one frame, the ITEMs subscription gets one frame (seq=0) — same
        # observable behaviour as the recv_match script above.
        mav.message_hooks._pending = [
            _FakeMavMsg("MISSION_COUNT", count=3),
            item0,
        ]
        op = _make_op(Mission(), "download_mission")
        mavlink2keelson._handle_download_mission(mav, _args(), op, 0)

        resp = Mission()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert len(resp.items) == 1
        # x=1 in degE7 → 1e-7 deg latitude.
        assert resp.items[0].WhichOneof("step") == "waypoint"
        assert resp.items[0].waypoint.position.latitude_deg == pytest.approx(1e-7)


# ---------------------------------------------------------------------------
# list_params
# ---------------------------------------------------------------------------


class TestListParams:
    def _param_msg(self, name: str, value: float, ptype: int = 9, count: int = 2):
        # ptype 9 = MAV_PARAM_TYPE_REAL32 in MAVLink common.
        return _FakeMavMsg(
            "PARAM_VALUE",
            param_id=name.encode().ljust(16, b"\x00"),
            param_value=value,
            param_type=ptype,
            param_count=count,
            param_index=0,
        )

    def test_happy_path_collects_all_params(self):
        mav = _mock_mav()
        mav.recv_match = MagicMock(
            side_effect=_scripted_recv(
                [
                    self._param_msg("RCMAP_ROLL", 1.0, count=2),
                    self._param_msg("RCMAP_THROTTLE", 3.0, count=2),
                ],
                mav,
            )
        )
        op = _make_op(Mission(), "list_params")  # request body is ignored
        mavlink2keelson._handle_list_params(mav, _args(), op, 0)

        assert mav.mav.param_request_list_send.called
        op.query.reply.assert_called_once()
        resp = ParamListResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        # Sorted alphabetically per the handler.
        names = [p.name for p in resp.params]
        assert names == ["RCMAP_ROLL", "RCMAP_THROTTLE"]
        assert resp.params[0].value == pytest.approx(1.0)
        assert resp.params[1].value == pytest.approx(3.0)

    def test_no_params_replies_empty(self):
        # Autopilot never responds — handler still replies with an empty
        # list rather than blocking forever. We can't easily simulate the
        # 30s deadline; instead verify the no-response path by patching
        # time.time so the deadline is already past.
        mav = _mock_mav()
        mav.recv_match = MagicMock(return_value=None)

        # Monkey-patch time.time inside the module to skip the 30s wait.
        real_time = time.time
        t = [real_time()]

        def fake_time():
            t[0] += 31.0
            return t[0]

        original = mavlink2keelson.time.time
        mavlink2keelson.time.time = fake_time
        try:
            op = _make_op(Mission(), "list_params")
            mavlink2keelson._handle_list_params(mav, _args(), op, 0)
        finally:
            mavlink2keelson.time.time = original

        op.query.reply.assert_called_once()
        resp = ParamListResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert len(resp.params) == 0


# ---------------------------------------------------------------------------
# set_params (bulk)
# ---------------------------------------------------------------------------


class TestSetParams:
    def test_mixed_success_and_unconfirmed_writes(self, monkeypatch):
        # Two params requested; the autopilot echoes back the first but
        # never the second. Result list should have ok=True for the first
        # and ok=False (error: "write not confirmed") for the second.
        # Stub _read_params_typed to bypass the 2-second per-param timeout
        # — we're testing the handler's per-result bookkeeping, not the
        # MAVLink read protocol (which has its own tests).
        mav = _mock_mav()

        confirmed_name = "RCMAP_ROLL"

        def fake_read_params_typed(_mav, _tsys, _tcomp, names, timeout=2.0):
            return {name: (2.0, 9) for name in names if name == confirmed_name}

        monkeypatch.setattr(
            mavlink2keelson, "_read_params_typed", fake_read_params_typed
        )

        req = ParamSetBulkRequest()
        a = req.params.add()
        a.name = confirmed_name
        a.value = 2.0
        b = req.params.add()
        b.name = "RCMAP_NEVER"
        b.value = 5.0

        op = _make_op(req, "set_params")
        mavlink2keelson._handle_set_params(mav, _args(), op, 0)

        # Both writes were attempted on the wire.
        assert mav.mav.param_set_send.call_count == 2

        op.query.reply.assert_called_once()
        resp = ParamSetBulkResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        by_name = {r.name: r for r in resp.results}
        assert by_name[confirmed_name].ok is True
        assert by_name[confirmed_name].value == pytest.approx(2.0)
        assert by_name["RCMAP_NEVER"].ok is False
        assert "not confirmed" in by_name["RCMAP_NEVER"].error

    def test_all_ok_when_every_write_confirmed(self, monkeypatch):
        mav = _mock_mav()
        monkeypatch.setattr(
            mavlink2keelson,
            "_read_params_typed",
            lambda *a, **kw: {name: (1.0, 9) for name in a[3]},
        )
        req = ParamSetBulkRequest()
        for name in ("FOO", "BAR"):
            p = req.params.add()
            p.name = name
            p.value = 1.0
        op = _make_op(req, "set_params")
        mavlink2keelson._handle_set_params(mav, _args(), op, 0)

        resp = ParamSetBulkResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert all(r.ok for r in resp.results)
        assert {r.name for r in resp.results} == {"FOO", "BAR"}


# ---------------------------------------------------------------------------
# CommandResult mapping + new ACK-aware handler paths
# ---------------------------------------------------------------------------


class TestCommandResultMapping:
    def test_mav_result_known_codes(self):
        assert (
            mavlink2keelson._command_result_from_mav_result(0)
            == CommandResult.COMMAND_RESULT_ACCEPTED
        )
        assert (
            mavlink2keelson._command_result_from_mav_result(1)
            == CommandResult.COMMAND_RESULT_TEMPORARILY_REJECTED
        )
        assert (
            mavlink2keelson._command_result_from_mav_result(3)
            == CommandResult.COMMAND_RESULT_UNSUPPORTED
        )
        assert (
            mavlink2keelson._command_result_from_mav_result(6)
            == CommandResult.COMMAND_RESULT_CANCELLED
        )

    def test_mav_result_unknown_falls_through_to_failed(self):
        # COMMAND_INT_ONLY (7), COMMAND_UNSUPPORTED_MAV_FRAME (8), or any
        # forward-compat code we haven't modeled -> FAILED with the raw
        # code preserved by the caller.
        assert (
            mavlink2keelson._command_result_from_mav_result(7)
            == CommandResult.COMMAND_RESULT_FAILED
        )
        assert (
            mavlink2keelson._command_result_from_mav_result(99)
            == CommandResult.COMMAND_RESULT_FAILED
        )

    def test_mission_result_known_codes(self):
        assert (
            mavlink2keelson._command_result_from_mission_result(0)
            == CommandResult.COMMAND_RESULT_ACCEPTED
        )
        # NO_SPACE -> FAILED (we don't model "no space" specially)
        assert (
            mavlink2keelson._command_result_from_mission_result(4)
            == CommandResult.COMMAND_RESULT_FAILED
        )
        # INVALID_SEQUENCE -> DENIED
        assert (
            mavlink2keelson._command_result_from_mission_result(12)
            == CommandResult.COMMAND_RESULT_DENIED
        )
        # OPERATION_CANCELLED -> FAILED, CANCELLED -> CANCELLED
        assert (
            mavlink2keelson._command_result_from_mission_result(14)
            == CommandResult.COMMAND_RESULT_FAILED
        )
        assert (
            mavlink2keelson._command_result_from_mission_result(15)
            == CommandResult.COMMAND_RESULT_CANCELLED
        )


class TestWaitCommandAck:
    def test_matching_ack_returns_normalized_result(self):
        mav = _mock_mav()
        _program_ack(mav, _fake_ack(mavlink_dialect.MAV_CMD_DO_SET_MODE, result=0))
        result, raw, detail = mavlink2keelson._wait_command_ack(
            mav, mavlink_dialect.MAV_CMD_DO_SET_MODE, timeout=0.1
        )
        assert result == CommandResult.COMMAND_RESULT_ACCEPTED
        assert raw == 0
        assert detail == ""

    def test_unmatching_ack_is_skipped_then_timeout(self):
        # An ACK for a *different* command should not satisfy the wait.
        mav = _mock_mav()
        _program_ack(mav, _fake_ack(999, result=0))
        result, raw, detail = mavlink2keelson._wait_command_ack(
            mav, mavlink_dialect.MAV_CMD_DO_SET_MODE, timeout=0.05
        )
        assert result == CommandResult.COMMAND_RESULT_TIMEOUT
        assert raw == -1
        assert "no COMMAND_ACK" in detail

    def test_denied_result_is_normalized(self):
        mav = _mock_mav()
        _program_ack(mav, _fake_ack(mavlink_dialect.MAV_CMD_DO_FENCE_ENABLE, result=2))
        result, raw, _ = mavlink2keelson._wait_command_ack(
            mav, mavlink_dialect.MAV_CMD_DO_FENCE_ENABLE, timeout=0.1
        )
        assert result == CommandResult.COMMAND_RESULT_DENIED
        assert raw == 2


class TestHandlerHappyPaths:
    """Spot-checks of the ACCEPTED path for handlers whose new shape
    depends on translating COMMAND_ACK into CommandResult. The smoke
    tests above only confirm the wire emission; these confirm the
    response payload."""

    def test_arm_accepted(self):
        mav = _mock_mav()
        _program_ack(
            mav, _fake_ack(mavlink_dialect.MAV_CMD_COMPONENT_ARM_DISARM, result=0)
        )
        op = _make_op(ArmRequest(arm=True), "arm")
        mavlink2keelson._handle_arm(mav, _args(), op, 0)

        resp = ArmResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_ACCEPTED
        assert resp.raw_autopilot_result == 0

    def test_arm_timeout_when_no_ack(self):
        mav = _mock_mav()  # recv_match returns None by default
        op = _make_op(ArmRequest(arm=True), "arm")
        mavlink2keelson._handle_arm(mav, _args(), op, 0)

        resp = ArmResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_TIMEOUT
        assert resp.raw_autopilot_result == -1
        assert "no COMMAND_ACK" in resp.detail

    def test_set_mode_populates_mode_actual_from_heartbeat(self):
        mav = _mock_mav()
        mav.mode_mapping = MagicMock(return_value={"MANUAL": 0, "GUIDED": 15})
        heartbeat = MagicMock()
        heartbeat.get_type = MagicMock(return_value="HEARTBEAT")
        heartbeat.custom_mode = 15
        _program_ack(
            mav,
            _fake_ack(mavlink_dialect.MAV_CMD_DO_SET_MODE, result=0),
            heartbeat,
        )
        op = _make_op(SetModeRequest(mode="GUIDED"), "set_mode")
        mavlink2keelson._handle_set_mode(mav, _args(), op, 0)

        resp = SetModeResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_ACCEPTED
        assert resp.mode_actual == "GUIDED"

    def test_set_navigation_target_matching_echo_yields_accepted(self):
        mav = _mock_mav()
        target_lat_e7 = int(59.351 * 1e7)
        target_lon_e7 = int(18.071 * 1e7)
        echo = MagicMock()
        echo.get_type = MagicMock(return_value="POSITION_TARGET_GLOBAL_INT")
        echo.lat_int = target_lat_e7 + 10  # well inside tolerance
        echo.lon_int = target_lon_e7 - 50
        _program_ack(mav, echo)
        op = _make_op(
            NavigationTarget(latitude=59.351, longitude=18.071),
            "set_navigation_target",
        )
        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        resp = NavigationTargetResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_ACCEPTED

    def test_set_navigation_target_no_echo_yields_not_observable(self):
        mav = _mock_mav()  # recv_match returns None
        op = _make_op(
            NavigationTarget(latitude=59.351, longitude=18.071),
            "set_navigation_target",
        )
        mavlink2keelson._handle_set_navigation_target(mav, _args(), op, 0)

        resp = NavigationTargetResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_NOT_OBSERVABLE
        assert "set_message_interval" in resp.detail

    def test_set_current_waypoint_populates_seq_actual(self):
        mav = _mock_mav()
        msg = MagicMock()
        msg.get_type = MagicMock(return_value="MISSION_CURRENT")
        msg.seq = 7
        _program_ack(mav, msg)
        op = _make_op(SetCurrentWaypointRequest(seq=7), "set_current_waypoint")
        mavlink2keelson._handle_set_current_waypoint(mav, _args(), op, 0)

        resp = SetCurrentWaypointResponse()
        resp.ParseFromString(op.query.reply.call_args.args[1])
        assert resp.result == CommandResult.COMMAND_RESULT_ACCEPTED
        assert resp.seq_actual == 7


class TestMissionCacheUpdates:
    """The upload/download/clear RPC handlers maintain the module-level
    mission cache that map_mission_current resolves MISSION_CURRENT
    against (the `current_mission_item` subject)."""

    @staticmethod
    def _mission(n: int) -> Mission:
        mission = Mission()
        for i in range(n):
            item = mission.items.add()
            item.autocontinue = True
            item.waypoint.position.latitude_deg = 57.0 + i
            item.waypoint.position.longitude_deg = 11.0 + i
        return mission

    def test_upload_accepted_caches_mission(self, monkeypatch):
        monkeypatch.setattr(
            mavlink2keelson, "_upload_mission_items", lambda *a, **k: (True, 0, "")
        )
        op = _make_op(self._mission(2), "upload_mission")
        mavlink2keelson._handle_upload_mission(_mock_mav(), _args(), op, 0)
        cached = mavlink2keelson._CACHED_MISSION
        assert cached is not None
        assert len(cached.items) == 2

    def test_upload_rejected_does_not_cache(self, monkeypatch):
        monkeypatch.setattr(
            mavlink2keelson,
            "_upload_mission_items",
            lambda *a, **k: (False, 2, "denied"),
        )
        op = _make_op(self._mission(2), "upload_mission")
        mavlink2keelson._handle_upload_mission(_mock_mav(), _args(), op, 0)
        assert mavlink2keelson._CACHED_MISSION is None

    def test_download_caches_mission(self, monkeypatch):
        wire = mavlink2keelson._mission_to_wire(self._mission(3))
        monkeypatch.setattr(
            mavlink2keelson, "_download_mission_items", lambda *a, **k: wire
        )
        op = _make_op(Mission(), "download_mission")
        mavlink2keelson._handle_download_mission(_mock_mav(), _args(), op, 0)
        cached = mavlink2keelson._CACHED_MISSION
        assert cached is not None
        assert len(cached.items) == 3
        assert cached.items[2].waypoint.position.latitude_deg == pytest.approx(59.0)

    def test_clear_accepted_caches_empty_mission(self, monkeypatch):
        mavlink2keelson._set_cached_mission(self._mission(3))
        monkeypatch.setattr(
            mavlink2keelson,
            "_wait_mission_ack",
            lambda *a, **k: (CommandResult.COMMAND_RESULT_ACCEPTED, 0, ""),
        )
        op = _make_op(ClearMissionRequest(), "clear_mission")
        mavlink2keelson._handle_clear_mission(_mock_mav(), _args(), op, 0)
        cached = mavlink2keelson._CACHED_MISSION
        assert cached is not None
        assert len(cached.items) == 0

    def test_clear_failure_keeps_cache(self, monkeypatch):
        mavlink2keelson._set_cached_mission(self._mission(3))
        monkeypatch.setattr(
            mavlink2keelson,
            "_wait_mission_ack",
            lambda *a, **k: (CommandResult.COMMAND_RESULT_TIMEOUT, -1, "timeout"),
        )
        op = _make_op(ClearMissionRequest(), "clear_mission")
        mavlink2keelson._handle_clear_mission(_mock_mav(), _args(), op, 0)
        cached = mavlink2keelson._CACHED_MISSION
        assert cached is not None
        assert len(cached.items) == 3


# ---------------------------------------------------------------------------
# Control ownership (--control-config)
# ---------------------------------------------------------------------------

from types import MappingProxyType  # noqa: E402

import keelson as _keelson  # noqa: E402
from keelson.interfaces.ControlOwnership_pb2 import (  # noqa: E402
    ReleaseControl,
    RequestControl,
)
from keelson.interfaces.VehicleControl_pb2 import (  # noqa: E402
    ControlAxis as _ControlAxis,
    ControlAxisMapping as _ControlAxisMapping,
)
from keelson.scaffolding import (  # noqa: E402
    ControlConfigError,
    ControlOwnership,
    load_control_config,
)

_ROC1 = "roc-gbg/console/1"
_ROC2 = "roc-gbg/console/2"

_CONTROL = {
    "ranks": ["motorboat-01/bridge", "roc-gbg", "motorboat-01/nav"],
    "may_reset": ["motorboat-01/bridge"],
    "groups": {
        "motion": {
            "axes": {
                "steering": {
                    "on_stale": "neutral",
                    "stale_after_s": 0.5,
                    "slew_pct_per_s": 100,
                },
                "throttle": {"on_stale": "hold", "stale_after_s": 0.5},
            },
            "procedures": [
                "vehicle_control/v1/set_control_mapping",
                "vehicle_navigation/v1/*",
                "vehicle_mission/v1/*",
                "vehicle_lifecycle/v1/arm",
                "vehicle_lifecycle/v1/set_mode",
            ],
            "fallback": {"after_s": 2.0, "owner": "none"},
        },
        "limits": {"procedures": ["vehicle_geofence/v1/*"]},
    },
}


def _with_caller(op, caller):
    return op._replace(
        attachment=MappingProxyType({_keelson.ATTACHMENT_CALLER: caller})
    )


def _axis_mapping(**axes):
    m = _ControlAxisMapping()
    for name, source_id in axes.items():
        m.axes[name].CopyFrom(
            _ControlAxis(subject="joystick_x_pct", source_id=source_id)
        )
    return m


class TestControlOwnership:
    @pytest.fixture
    def rig(self):
        session = MagicMock()
        session.declare_subscriber = MagicMock(side_effect=lambda key, cb: MagicMock())
        mav = _mock_mav()
        args = argparse.Namespace(
            realm="rise",
            entity_id="motorboat-01",
            source_id="mav/0",
            steering_channel=1,
            throttle_channel=3,
            target_system=1,
            target_component=0,
            mavlink_url="udp:x",
        )
        args._vehicle_type = None
        state = mavlink2keelson.ControlAxisState(session, args, mav)
        ownership = ControlOwnership(
            MagicMock(),
            base_path="rise",
            entity_id="motorboat-01",
            source_id="mav/0",
            config=load_control_config(_CONTROL),
            connect=lambda group, mapping: state.set_mapping(
                mapping if mapping is not None else _ControlAxisMapping()
            ),
        )
        ownership._publishers = {"motion": MagicMock(), "limits": MagicMock()}
        ownership._event_publisher = MagicMock()
        state.ownership = ownership
        args._control_axis_state = state
        args._ownership = ownership
        return session, mav, args, state, ownership

    def _take(self, ownership, caller, mapping=None):
        op = _with_caller(
            _make_op(
                RequestControl(request_id=caller, group="motion", mapping=mapping),
                "request",
            ),
            caller,
        )
        ownership._handle_request(op)
        assert not op.query.reply_err.called, op.query.reply_err.call_args

    def _sent(self, mav):
        return list(mav.mav.rc_channels_override_send.call_args.args[2:])

    @pytest.mark.parametrize(
        "change, message",
        [
            (
                lambda c: c["groups"]["motion"]["axes"].update(
                    rudder={"on_stale": "hold", "stale_after_s": 0.5}
                ),
                "not driven",
            ),
            (
                lambda c: c["groups"]["motion"].update(
                    procedures=["vehicle_mission/v1/*"]
                ),
                "set_control_mapping",
            ),
            (
                lambda c: c["groups"]["limits"].update(
                    axes={"throttle": c["groups"]["motion"]["axes"].pop("throttle")},
                    fallback={"after_s": 1.0, "owner": "none"},
                ),
                "one group",
            ),
        ],
    )
    def test_config_the_connector_cannot_honour_is_refused(self, change, message):
        import copy

        cfg = copy.deepcopy(_CONTROL)
        change(cfg)
        with pytest.raises(ControlConfigError, match=message):
            mavlink2keelson._check_control_config(load_control_config(cfg))

    @pytest.mark.parametrize(
        "interface, proc",
        [
            (iface, proc)
            for iface, handlers in mavlink2keelson._RPC_HANDLERS_BY_INTERFACE.items()
            for proc in handlers
            if load_control_config(_CONTROL).group_for(f"{iface}/v1/{proc}")
        ],
    )
    def test_every_procedure_in_a_group_is_refused_to_a_non_owner(
        self, rig, interface, proc
    ):
        session, mav, args, state, ownership = rig
        self._take(ownership, _ROC1)
        handlers = mavlink2keelson._RPC_HANDLERS_BY_INTERFACE[interface]
        built = mavlink2keelson._build_rpc_handlers(
            handlers, mav, args, 0, None, ownership, interface
        )
        op = _with_caller(_make_op(_axis_mapping(), proc), _ROC2)
        built[proc](op)
        err = ErrorResponse()
        err.ParseFromString(op.query.reply_err.call_args.args[0])
        assert err.code == ErrorResponse.Code.PERMISSION_DENIED
        mav.mav.command_long_send.assert_not_called()

    def test_ungated_procedures_pass(self, rig):
        session, mav, args, state, ownership = rig
        handlers = mavlink2keelson._RPC_HANDLERS_BY_INTERFACE["vehicle_control"]
        built = mavlink2keelson._build_rpc_handlers(
            handlers, mav, args, 0, None, ownership, "vehicle_control"
        )
        op = _with_caller(_make_op(_ControlAxisMapping(), "get_control_mapping"), _ROC2)
        built["get_control_mapping"](op)
        assert op.query.reply.called

    def test_owner_sets_the_mapping_through_the_ownership(self, rig, monkeypatch):
        session, mav, args, state, ownership = rig
        monkeypatch.setattr(
            mavlink2keelson, "_confirmed_sysid_mygcs_mismatch", lambda *a: None
        )
        self._take(ownership, _ROC1)
        op = _with_caller(
            _make_op(_axis_mapping(steering="joystick/1"), "set_control_mapping"),
            _ROC1,
        )
        mavlink2keelson._handle_set_control_mapping(mav, args, op, 0)
        assert op.query.reply.called
        assert (
            ownership.state("motion")
            .axes[0]
            .source_key.endswith("joystick_x_pct/joystick/1")
        )

    def test_wildcard_streams_are_refused(self, rig, monkeypatch):
        session, mav, args, state, ownership = rig
        monkeypatch.setattr(
            mavlink2keelson, "_confirmed_sysid_mygcs_mismatch", lambda *a: None
        )
        self._take(ownership, _ROC1)
        for source_id in ("", "**", "joystick/*"):
            op = _with_caller(
                _make_op(_axis_mapping(steering=source_id), "set_control_mapping"),
                _ROC1,
            )
            mavlink2keelson._handle_set_control_mapping(mav, args, op, 0)
            err = ErrorResponse()
            err.ParseFromString(op.query.reply_err.call_args.args[0])
            assert err.code == ErrorResponse.Code.INVALID_ARGUMENT

    def test_handover_swaps_the_subscribers_in_one_step(self, rig):
        session, mav, args, state, ownership = rig
        self._take(ownership, _ROC1, _axis_mapping(steering="joystick/1"))
        old_sub = state._axes["steering"].subscriber
        pending = _with_caller(
            _make_op(
                RequestControl(
                    request_id="r2",
                    group="motion",
                    mapping=_axis_mapping(steering="joystick/2"),
                ),
                "request",
            ),
            _ROC2,
        )
        ownership._handle_request(pending)
        release = _with_caller(
            _make_op(
                ReleaseControl(request_id="r3", group="motion", to=_ROC2), "release"
            ),
            _ROC1,
        )
        ownership._handle_release(release)
        old_sub.undeclare.assert_called_once()
        assert state.get_mapping().axes["steering"].source_id == "joystick/2"

    def test_emitter_follows_holds_neutralises_and_releases(self, rig):
        session, mav, args, state, ownership = rig
        self._take(ownership, _ROC1, _axis_mapping(steering="joy/1", throttle="joy/2"))
        callbacks = {
            c.args[0].rsplit("/", 1)[-1]: c.args[1]
            for c in session.declare_subscriber.call_args_list
        }
        steering_cb, throttle_cb = callbacks["1"], callbacks["2"]
        t0 = ownership._groups["motion"].connected_at
        state._emit_last = t0

        steering_cb(_mock_sample(100.0))
        throttle_cb(_mock_sample(40.0))
        ownership._last_sample = {"steering": t0, "throttle": t0}
        # Slew 100 %/s on steering: 0.1 s moves it 0.1 of full scale.
        state.emit_tick(t0 + 0.1)
        sent = self._sent(mav)
        assert sent[0] == mavlink2keelson._pwm_from_unit(0.1)
        assert sent[2] == mavlink2keelson._pwm_from_unit(0.4)  # no slew limit

        # Stale: steering (neutral) heads back to 0 within slew, throttle holds.
        state.emit_tick(t0 + 0.7)
        sent = self._sent(mav)
        assert sent[0] == mavlink2keelson._pwm_from_unit(0.0)
        assert sent[2] == mavlink2keelson._pwm_from_unit(0.4)

        # Nothing connected: one frame of zeros, then silence.
        ownership.disconnect_all()
        state.emit_tick(t0 + 0.8)
        assert self._sent(mav) == [0] * 8
        calls = mav.mav.rc_channels_override_send.call_count
        state.emit_tick(t0 + 0.9)
        assert mav.mav.rc_channels_override_send.call_count == calls

    def test_nothing_is_emitted_while_blocked(self, rig):
        session, mav, args, state, ownership = rig
        self._take(ownership, _ROC1, _axis_mapping(steering="joy/1"))
        state.blocked = lambda: True
        state.emit_tick(ownership._groups["motion"].connected_at + 0.1)
        mav.mav.rc_channels_override_send.assert_not_called()

    def test_samples_do_not_emit_directly(self, rig):
        session, mav, args, state, ownership = rig
        self._take(ownership, _ROC1, _axis_mapping(steering="joy/1"))
        session.declare_subscriber.call_args.args[1](_mock_sample(50.0))
        mav.mav.rc_channels_override_send.assert_not_called()
        assert "steering" in ownership._last_sample

    def test_stop_disconnects_through_the_ownership(self, rig):
        session, mav, args, state, ownership = rig
        self._take(ownership, _ROC1, _axis_mapping(steering="joy/1"))
        cut = mavlink2keelson._make_estop_cut(mav, args, 0, state)
        cut()
        assert state.get_mapping().axes == {}
        assert ownership.state("motion").owner.caller == _ROC1
        assert ownership.state("motion").axes[0].source_key == ""


class TestControlOwnershipRaces:
    """The swap and the emitter under real threads (review of #489)."""

    rig = TestControlOwnership.rig
    _take = TestControlOwnership._take

    def test_a_late_sample_from_the_old_stream_is_dropped(self, rig):
        session, mav, args, state, ownership = rig
        self._take(ownership, _ROC1, _axis_mapping(steering="joy/1"))
        old_cb = session.declare_subscriber.call_args.args[1]
        ownership.set_mapping("motion", _axis_mapping(steering="joy/2"), _ROC1)
        ownership._last_sample.clear()
        old_cb(_mock_sample(-100.0))
        assert state._axes["steering"].last_value is None
        assert "steering" not in ownership._last_sample

    def test_a_swap_never_releases_or_jumps_the_output(self, rig):
        import threading

        session, mav, args, state, ownership = rig

        def slow_declare(key, cb):
            time.sleep(0.002)  # widen the swap window
            return MagicMock()

        session.declare_subscriber = MagicMock(side_effect=slow_declare)
        self._take(ownership, _ROC1, _axis_mapping(steering="joy/1"))
        session.declare_subscriber.call_args.args[1](_mock_sample(100.0))

        stop = threading.Event()

        def emit():
            state._emit_last = time.monotonic()
            while not stop.is_set():
                state.emit_tick()
                time.sleep(0.0005)

        emitter = threading.Thread(target=emit)
        emitter.start()
        try:
            for i in range(60):
                ownership.set_mapping(
                    "motion", _axis_mapping(steering=f"joy/{i % 2}"), _ROC1
                )
                session.declare_subscriber.call_args.args[1](_mock_sample(100.0))
        finally:
            stop.set()
            emitter.join()

        steering = [c.args[2] for c in mav.mav.rc_channels_override_send.call_args_list]
        assert steering, "nothing emitted"
        assert 0 not in steering, "a frame released the channel"
        assert steering == sorted(steering), "the output jumped back"

    def test_entity_and_subject_must_be_exact_too(self, rig, monkeypatch):
        session, mav, args, state, ownership = rig
        monkeypatch.setattr(
            mavlink2keelson, "_confirmed_sysid_mygcs_mismatch", lambda *a: None
        )
        self._take(ownership, _ROC1)
        for axis in (
            _ControlAxis(subject="joystick_x_pct", entity_id="*", source_id="a"),
            _ControlAxis(subject="**", source_id="a"),
        ):
            m = _ControlAxisMapping()
            m.axes["steering"].CopyFrom(axis)
            op = _with_caller(_make_op(m, "set_control_mapping"), _ROC1)
            mavlink2keelson._handle_set_control_mapping(mav, args, op, 0)
            err = ErrorResponse()
            err.ParseFromString(op.query.reply_err.call_args.args[0])
            assert err.code == ErrorResponse.Code.INVALID_ARGUMENT

    def test_get_mapping_reports_no_dead_man_under_a_config(self, rig):
        session, mav, args, state, ownership = rig
        m = _axis_mapping(steering="joy/1")
        m.max_axis_age_s = 3.0
        m.min_interval_s = 0.2
        self._take(ownership, _ROC1, m)
        got = state.get_mapping()
        assert got.max_axis_age_s == 0 and got.min_interval_s == 0

    def test_the_deprecated_stop_is_never_gated(self, rig):
        session, mav, args, state, ownership = rig
        assert ownership.gate("vehicle_lifecycle/v1/emergency_stop", "h") == "h"
