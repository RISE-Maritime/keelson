"""Unit tests for keelson.interfaces runtime introspection (#130 addendum)."""

from unittest.mock import Mock

import pytest

import keelson
from keelson.interfaces import (
    RpcError,
    get_interface_descriptor,
    get_interfaces_file_descriptor_set,
    get_procedure_message_classes,
    get_procedure_schemas,
    get_procedures,
    invoke_procedure,
    list_interfaces,
)
from keelson.interfaces.ErrorResponse_pb2 import ErrorResponse


@pytest.mark.unit
def test_list_interfaces_matches_bundled_registry():
    interfaces = list_interfaces()
    assert ("vehicle_lifecycle", "v1") in interfaces
    assert ("replay_control", "v1") in interfaces
    assert ("configurable", "v1") in interfaces
    # Every listed (interface, version) is resolvable to a service.
    for interface, version in interfaces:
        service = get_interface_descriptor(interface, version)
        assert service.full_name == keelson.get_interface_service(
            f"{interface}/{version}"
        )
        assert get_procedures(interface, version)


@pytest.mark.unit
def test_get_procedures_and_schemas():
    assert get_procedures("vehicle_lifecycle", "v1") == [
        "arm",
        "set_mode",
        "emergency_stop",
    ]
    # crash_stop is an order about how she moves, so it lives here (#321).
    assert get_procedures("vehicle_navigation", "v1")[-1] == "crash_stop"
    # Declaration order is load-bearing: crowsnest's
    # scripts/checks/containerControl.mjs pins the same list.
    assert get_procedures("container_control", "v1") == [
        "list",
        "logs",
        "start",
        "stop",
        "restart",
        "remove",
    ]
    req, resp = get_procedure_schemas("container_control", "v1", "list")
    assert resp.full_name == (
        "keelson.interfaces.container_control.ListContainersResponse"
    )
    # The process that serves this and the stations that call it live in
    # different repos; the procedure names are what both put in the RPC key.
    assert get_procedures("navigation_control", "v1") == [
        "load_route",
        "set_guidance_order",
        "set_voyage_status",
        "get_navigation_state",
        "get_settings",
        "set_settings",
    ]
    # Every setting is presence-tracked: a set names only what it changes.
    req, resp = get_procedure_schemas("navigation_control", "v1", "set_settings")
    settings = req.fields_by_name["settings"].message_type
    assert (
        settings.full_name == "keelson.interfaces.navigation_control.NavigationSettings"
    )
    assert all(f.has_presence for f in settings.fields)
    assert [f.name for f in settings.fields] == [
        "colreg_advisor_active",
        "auto_accept_advice",
        "default_speed_knots",
        "go_to_arrival_radius_m",
        "loiter_return_speed_knots",
        "traffic_range_m",
        "route_alarms",
    ]
    # The reply is the broadcast payload itself, not a copy of it.
    _, resp = get_procedure_schemas("navigation_control", "v1", "get_navigation_state")
    assert resp.full_name == "keelson.NavigationState"
    # One type gives the order and reports the order in force.
    req, _ = get_procedure_schemas("navigation_control", "v1", "set_guidance_order")
    order = req.fields_by_name["order"].message_type
    assert order.full_name == "keelson.GuidanceOrder"
    # Every frame is one member of the same oneof, so an order names exactly one of them. go_to
    # carries the canonical Coordinate, not a pair of loose doubles.
    frames = [f.name for f in order.oneofs_by_name["order"].fields]
    assert frames == [
        "track",
        "course_over_ground_deg",
        "heading_deg",
        "hold",
        "go_to",
        "dynamic_positioning",
        "loiter",
    ]
    go_to = order.fields_by_name["go_to"].message_type
    assert (
        go_to.fields_by_name["position"].message_type.full_name == "keelson.Coordinate"
    )
    assert go_to.fields_by_name["arrival_radius_m"].has_presence
    # DP and loiter are points too, so they carry the same Coordinate. What a responder may choose
    # for itself is presence-tracked; a loiter's radius is not optional: it is the order.
    dp = order.fields_by_name["dynamic_positioning"].message_type
    loiter = order.fields_by_name["loiter"].message_type
    for frame in (dp, loiter):
        assert (
            frame.fields_by_name["position"].message_type.full_name
            == "keelson.Coordinate"
        )
    assert dp.fields_by_name["heading_deg"].has_presence
    assert dp.fields_by_name["walk_speed_knots"].has_presence
    assert not loiter.fields_by_name["radius_m"].has_presence
    assert loiter.fields_by_name["return_speed_knots"].has_presence
    req, resp = get_procedure_schemas("vehicle_mission", "v1", "upload_mission")
    assert req.full_name == "keelson.Mission"  # shared domain type (#153)
    assert resp.full_name == (
        "keelson.interfaces.vehicle_mission.MissionUploadResponse"
    )


@pytest.mark.unit
def test_message_classes_roundtrip():
    ReqCls, _ = get_procedure_message_classes("replay_control", "v1", "set_speed")
    msg = ReqCls(speed=2.5)
    decoded = ReqCls.FromString(msg.SerializeToString())
    assert decoded.speed == 2.5


@pytest.mark.unit
def test_guidance_order_go_to_roundtrips():
    ReqCls, _ = get_procedure_message_classes(
        "navigation_control", "v1", "set_guidance_order"
    )
    req = ReqCls()
    req.order.go_to.position.latitude_deg = 57.7
    req.order.go_to.position.longitude_deg = 11.9
    req.order.speed_knots = 6.0
    decoded = ReqCls.FromString(req.SerializeToString())
    assert decoded.order.WhichOneof("order") == "go_to"
    assert (
        decoded.order.go_to.position.latitude_deg,
        decoded.order.go_to.position.longitude_deg,
    ) == (57.7, 11.9)
    # Absent is the responder's own threshold, not a radius of zero.
    assert not decoded.order.go_to.HasField("arrival_radius_m")
    assert decoded.order.speed_knots == 6.0


@pytest.mark.unit
def test_guidance_order_dynamic_positioning_and_loiter_roundtrip():
    ReqCls, _ = get_procedure_message_classes(
        "navigation_control", "v1", "set_guidance_order"
    )
    dp = ReqCls()
    dp.order.dynamic_positioning.position.latitude_deg = 57.7
    dp.order.dynamic_positioning.position.longitude_deg = 11.9
    dp.order.dynamic_positioning.heading_deg = 90.0
    decoded = ReqCls.FromString(dp.SerializeToString())
    assert decoded.order.WhichOneof("order") == "dynamic_positioning"
    assert decoded.order.dynamic_positioning.heading_deg == 90.0
    # Absent is the responder's own walk speed, not zero.
    assert not decoded.order.dynamic_positioning.HasField("walk_speed_knots")

    loiter = ReqCls()
    loiter.order.loiter.position.latitude_deg = 57.7
    loiter.order.loiter.position.longitude_deg = 11.9
    loiter.order.loiter.radius_m = 150.0
    loiter.order.speed_knots = 6.0
    decoded = ReqCls.FromString(loiter.SerializeToString())
    assert decoded.order.WhichOneof("order") == "loiter"
    assert decoded.order.loiter.radius_m == 150.0
    assert not decoded.order.loiter.HasField("return_speed_knots")
    assert decoded.order.speed_knots == 6.0


@pytest.mark.unit
def test_set_settings_roundtrips_only_what_it_names():
    ReqCls, RespCls = get_procedure_message_classes(
        "navigation_control", "v1", "set_settings"
    )
    req = ReqCls()
    req.caller.controller_id = "ted@ROC-1"
    req.settings.colreg_advisor_active = False
    req.settings.default_speed_knots = 8.0
    decoded = ReqCls.FromString(req.SerializeToString())
    assert decoded.settings.HasField("colreg_advisor_active")
    assert decoded.settings.colreg_advisor_active is False
    assert decoded.settings.default_speed_knots == 8.0
    # Not named: not changed. A false or a zero is a value, an absent field is not.
    assert not decoded.settings.HasField("auto_accept_advice")
    assert not decoded.settings.HasField("traffic_range_m")
    _, GetResp = get_procedure_message_classes(
        "navigation_control", "v1", "get_settings"
    )
    got = GetResp()
    got.fixed.append("colreg_advisor_active")
    assert list(GetResp.FromString(got.SerializeToString()).fixed) == [
        "colreg_advisor_active"
    ]


@pytest.mark.unit
def test_track_offset_reverse_and_speed_plan_factor_roundtrip():
    ReqCls, _ = get_procedure_message_classes(
        "navigation_control", "v1", "set_guidance_order"
    )
    track = ReqCls().order.DESCRIPTOR.fields_by_name["track"].message_type
    assert [f.name for f in track.fields] == [
        "resume_from_waypoint_id",
        "cross_track_offset_m",
        "cross_track_offset_fraction",
        "reverse",
        "repeat",
    ]
    assert all(f.has_presence for f in track.fields)
    req = ReqCls()
    req.order.track.cross_track_offset_m = 25.0
    req.order.track.reverse = True
    req.order.speed_plan_factor = 1.1
    decoded = ReqCls.FromString(req.SerializeToString())
    assert decoded.order.WhichOneof("order") == "track"
    assert decoded.order.track.cross_track_offset_m == 25.0
    assert decoded.order.track.reverse is True
    # An offset in metres names no fraction; a factor names no absolute speed.
    assert not decoded.order.track.HasField("cross_track_offset_fraction")
    assert decoded.order.speed_plan_factor == pytest.approx(1.1)
    assert not decoded.order.HasField("speed_knots")
    order = ReqCls().order.DESCRIPTOR
    assert order.fields_by_name["speed_plan_factor"].number == 9
    assert track.fields_by_name["repeat"].number == 5
    assert order.fields_by_name["speed_plan_factor"].has_presence


def test_guidance_order_turn_roundtrip():
    """GuidanceOrder.turn: how she turns onto a course or heading -- a radius or a rate, at most one."""
    from keelson.payloads.NavigationState_pb2 import GuidanceOrder

    desc = GuidanceOrder.DESCRIPTOR
    turn = desc.oneofs_by_name["turn"]
    assert [f.name for f in turn.fields] == ["turn_radius_m", "rate_of_turn_degps"]
    assert desc.fields_by_name["turn_radius_m"].number == 10
    assert desc.fields_by_name["rate_of_turn_degps"].number == 11
    order = GuidanceOrder(course_over_ground_deg=95.0, turn_radius_m=200.0)
    decoded = GuidanceOrder.FromString(order.SerializeToString())
    assert decoded.WhichOneof("order") == "course_over_ground_deg"
    assert decoded.WhichOneof("turn") == "turn_radius_m"
    assert decoded.turn_radius_m == 200.0
    # At most one: setting the rate replaces the radius.
    decoded.rate_of_turn_degps = 1.5
    assert decoded.WhichOneof("turn") == "rate_of_turn_degps"
    assert not decoded.HasField("turn_radius_m")
    # Absent: the responder's own way, and presence says so.
    assert GuidanceOrder(heading_deg=10.0).WhichOneof("turn") is None


def test_guidance_order_engine_setting_roundtrip():
    """GuidanceOrder.engine_pct / shaft_rpm: hold a course on an engine setting instead of a speed (keelson#509)."""
    from keelson.payloads.NavigationState_pb2 import GuidanceOrder

    desc = GuidanceOrder.DESCRIPTOR
    assert desc.fields_by_name["engine_pct"].number == 12
    assert desc.fields_by_name["shaft_rpm"].number == 13
    # Plain optionals beside speed_knots and speed_plan_factor, never a oneof: the
    # at-most-one rule is the responder's INVALID_ARGUMENT, as it already is for those two.
    for name in ("engine_pct", "shaft_rpm"):
        field = desc.fields_by_name[name]
        assert field.has_presence
        assert field.containing_oneof is None or field.containing_oneof.name.startswith(
            "_"
        )
    order = GuidanceOrder(course_over_ground_deg=95.0, shaft_rpm=850.0)
    decoded = GuidanceOrder.FromString(order.SerializeToString())
    assert decoded.WhichOneof("order") == "course_over_ground_deg"
    assert decoded.shaft_rpm == 850.0
    # An engine setting names no speed: absence is readable, so a station can tell them apart.
    assert not decoded.HasField("speed_knots")
    assert not decoded.HasField("engine_pct")
    load = GuidanceOrder.FromString(
        GuidanceOrder(heading_deg=10.0, engine_pct=60.0).SerializeToString()
    )
    assert load.engine_pct == 60.0
    assert not load.HasField("shaft_rpm")


@pytest.mark.unit
def test_descriptor_set_bytes_cover_domain_imports():
    from google.protobuf.descriptor_pb2 import FileDescriptorSet

    fds = FileDescriptorSet.FromString(get_interfaces_file_descriptor_set())
    names = {f.name for f in fds.file}
    assert "VehicleMission.proto" in names
    assert "Mission.proto" in names  # --include_imports pulls the domain pool in
    assert "Coordinate.proto" in names
    # ContainerInfo lives in the payload pool and is imported by the interface.
    assert "ContainerHost.proto" in names


def _reply_ok(payload_bytes: bytes):
    reply = Mock()
    reply.ok.payload.to_bytes = Mock(return_value=payload_bytes)
    return reply


def _reply_err(payload_bytes: bytes):
    reply = Mock()
    reply.ok = None
    reply.err.payload.to_bytes = Mock(return_value=payload_bytes)
    return reply


@pytest.mark.unit
def test_invoke_procedure_decodes_ok_reply():
    _, RespCls = get_procedure_message_classes("replay_control", "v1", "play")
    session = Mock()
    session.get = Mock(return_value=iter([_reply_ok(RespCls().SerializeToString())]))

    response = invoke_procedure(
        session,
        "realm",
        "boat",
        "replay_control",
        "v1",
        "play",
        "mcap/0",
    )
    assert response.DESCRIPTOR.full_name == RespCls.DESCRIPTOR.full_name

    key = session.get.call_args.args[0]
    assert key == "realm/@v0/boat/@rpc/replay_control/v1/play/mcap/0"
    assert session.get.call_args.kwargs["timeout"] == 10.0


@pytest.mark.unit
def test_invoke_procedure_raises_typed_rpc_error():
    err = ErrorResponse(
        error_description="no file loaded", code=ErrorResponse.Code.INVALID_STATE
    )
    session = Mock()
    session.get = Mock(return_value=iter([_reply_err(err.SerializeToString())]))

    with pytest.raises(RpcError) as excinfo:
        invoke_procedure(
            session, "realm", "boat", "replay_control", "v1", "seek", "mcap/0"
        )
    assert excinfo.value.code_name == "INVALID_STATE"
    assert "no file loaded" in excinfo.value.description


@pytest.mark.unit
def test_invoke_procedure_times_out_on_no_reply():
    session = Mock()
    session.get = Mock(return_value=iter([]))
    with pytest.raises(TimeoutError):
        invoke_procedure(
            session, "realm", "boat", "replay_control", "v1", "play", "mcap/0"
        )


@pytest.mark.unit
def test_radar_control_answers_with_the_whole_state():
    # Every radar_control/v1 procedure answers with the radar's whole state.
    assert get_procedures("radar_control", "v1") == [
        "set_power",
        "set_range",
        "set_controls",
        "get_state",
    ]
    req, resp = get_procedure_schemas("radar_control", "v1", "set_controls")
    assert resp.full_name == "keelson.interfaces.radar_control.RadarControlResponse"
    assert resp.fields_by_name["state"].message_type.full_name == "keelson.RadarState"
