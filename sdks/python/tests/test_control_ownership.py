"""Unit tests for keelson.scaffolding.control_ownership."""

import copy
from types import MappingProxyType
from unittest.mock import MagicMock

import pytest

import keelson
from keelson.interfaces.ControlOwnership_pb2 import (
    AllowTakeover,
    CancelRequest,
    DeclineRequest,
    ReleaseControl,
    RequestControl,
    TakeControl,
)
from keelson.interfaces.ErrorResponse_pb2 import ErrorResponse
from keelson.interfaces.VehicleControl_pb2 import ControlAxis, ControlAxisMapping
from keelson.payloads.ControlOwnershipEvent_pb2 import ControlOwnershipEvent
from keelson.payloads.ControlOwnershipState_pb2 import ControlOwnershipState
from keelson.scaffolding import (
    ControlConfigError,
    ControlOwnership,
    RpcOp,
    load_control_config,
)

Kind = ControlOwnershipEvent.Kind
Input = ControlOwnershipState.Axis.Input

BRIDGE = "sv-aurora/bridge"
ROC1 = "roc-gbg/console/1"
ROC2 = "roc-gbg/console/2"
ROC_STH = "roc-sth/console/1"
NAV = "sv-aurora/nav"
STRANGER = "elsewhere/x"

CONFIG = {
    "control": {
        "ranks": [BRIDGE, ["roc-gbg", "roc-sth"], NAV],
        "may_reset": [BRIDGE, "roc-gbg"],
        "request_timeout_s": 30,
        "groups": {
            "motion": {
                "axes": {
                    "steering": {
                        "on_stale": "neutral",
                        "stale_after_s": 0.5,
                        "slew_pct_per_s": 40,
                    },
                    "throttle": {"on_stale": "hold", "stale_after_s": 0.5},
                },
                "procedures": [
                    "vehicle_control/v1/set_control_mapping",
                    "vehicle_mission/v1/*",
                ],
                "fallback": {
                    "after_s": 2.0,
                    "owner": NAV,
                    "mapping": {
                        "steering": {
                            "subject": "rudder_angle_deg_setpoint",
                            "source_id": "nav",
                        }
                    },
                },
            },
            "limits": {"procedures": ["vehicle_geofence/v1/*"]},
        },
    }
}


def _mapping(source_id="joystick/roc2"):
    m = ControlAxisMapping()
    m.axes["steering"].CopyFrom(
        ControlAxis(subject="joystick_x_pct", source_id=source_id)
    )
    return m


@pytest.fixture
def connected():
    return []


@pytest.fixture
def co(connected):
    ownership = ControlOwnership(
        MagicMock(),
        base_path="rise",
        entity_id="sv-aurora",
        source_id="mavlink",
        config=load_control_config(CONFIG),
        connect=lambda group, mapping: connected.append((group, mapping)),
    )
    ownership._publishers = {"motion": MagicMock(), "limits": MagicMock()}
    ownership._event_publisher = MagicMock()
    return ownership


def _op(procedure, request, caller=None, operator=None):
    attachment = {}
    if caller is not None:
        attachment[keelson.ATTACHMENT_CALLER] = caller
    if operator is not None:
        attachment[keelson.ATTACHMENT_OPERATOR] = operator
    return RpcOp(
        query=MagicMock(),
        procedure=procedure,
        reply_key="k",
        request_bytes=request.SerializeToString(),
        attachment=MappingProxyType(attachment),
    )


_HANDLERS = {
    "request": "_handle_request",
    "decline": "_handle_decline",
    "cancel": "_handle_cancel",
    "release": "_handle_release",
    "allow_takeover": "_handle_allow_takeover",
    "take": "_handle_take",
}


def _call(co, procedure, request, caller, operator=None):
    op = _op(procedure, request, caller, operator)
    getattr(co, _HANDLERS[procedure])(op)
    return op


def _state(op) -> ControlOwnershipState:
    op.query.reply_err.assert_not_called()
    return ControlOwnershipState.FromString(op.query.reply.call_args.args[1])


def _err(op):
    op.query.reply.assert_not_called()
    return ErrorResponse.FromString(op.query.reply_err.call_args.args[0])


def _events(co):
    return [
        ControlOwnershipEvent.FromString(keelson.uncover(c.args[0])[2])
        for c in co._event_publisher.put.call_args_list
    ]


def _owner(co, group="motion"):
    state = co.state(group)
    return state.owner.caller if state.HasField("owner") else None


# -- config -----------------------------------------------------------------


def _broken(mutate):
    cfg = copy.deepcopy(CONFIG)
    mutate(cfg["control"])
    return cfg


@pytest.mark.unit
@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda c: c.update(ranks=[]), "ranks"),
        (lambda c: c.update(ranks=["Not Valid"]), "ranks"),
        (lambda c: c.update(ranks=[BRIDGE, BRIDGE]), "twice"),
        (lambda c: c.update(may_reset=[]), "may_reset"),
        (lambda c: c.update(may_reset=["roc-xyz"]), "may_reset"),
        (
            lambda c: c["groups"]["motion"]["axes"]["steering"].pop("on_stale"),
            "on_stale",
        ),
        (
            lambda c: c["groups"]["motion"]["axes"]["steering"].update(
                on_stale="drift"
            ),
            "on_stale",
        ),
        (
            lambda c: c["groups"]["motion"]["axes"]["steering"].pop("stale_after_s"),
            "stale_after_s",
        ),
        (lambda c: c["groups"]["motion"].pop("fallback"), "fallback"),
        (lambda c: c["groups"]["motion"]["fallback"].pop("owner"), "owner"),
        (
            lambda c: c["groups"]["motion"]["fallback"].update(owner="nobody/else"),
            "not in ranks",
        ),
        (
            lambda c: c["groups"]["motion"]["fallback"].update(after_s=0.4),
            "shorter",
        ),
        (
            lambda c: c["groups"]["motion"]["fallback"]["mapping"]["steering"].update(
                source_id="**"
            ),
            "exact",
        ),
        (
            lambda c: c["groups"]["limits"].update(
                procedures=["vehicle_mission/v1/upload_mission"]
            ),
            "also gated",
        ),
        (
            lambda c: c["groups"]["limits"].update(
                procedures=["emergency_stop/v1/stop"]
            ),
            "never gated",
        ),
        (lambda c: c["groups"]["limits"].update(procedures=["bad"]), "procedure"),
        (lambda c: c.update(colour="red"), "unknown keys"),
        (
            lambda c: c["groups"]["limits"].update(axes={"steering": {}}),
            "on_stale",
        ),
    ],
)
def test_an_incomplete_config_does_not_load(mutate, message):
    with pytest.raises(ControlConfigError, match=message):
        load_control_config(_broken(mutate))


@pytest.mark.unit
def test_fallback_owner_none_must_be_written_and_is_allowed():
    cfg = _broken(lambda c: c["groups"]["motion"]["fallback"].update(owner="none"))
    cfg["control"]["groups"]["motion"]["fallback"].pop("mapping")
    assert load_control_config(cfg).groups["motion"].fallback.owner is None


@pytest.mark.unit
def test_config_loads_from_a_file(tmp_path):
    import yaml

    path = tmp_path / "control.yaml"
    path.write_text(yaml.safe_dump(CONFIG))
    assert set(load_control_config(path).groups) == {"motion", "limits"}


# -- request, handover ------------------------------------------------------


@pytest.mark.unit
def test_request_is_granted_when_nobody_owns_the_group(co, connected):
    op = _call(
        co,
        "request",
        RequestControl(request_id="r1", group="motion", mapping=_mapping()),
        ROC1,
        "anna",
    )
    state = _state(op)
    assert state.owner.caller == ROC1 and state.owner.operator == "anna"
    assert connected[-1] == ("motion", _mapping())
    assert state.axes[0].source_key.endswith("/pubsub/joystick_x_pct/joystick/roc2")
    assert _events(co)[-1].kind == Kind.KIND_HANDOVER


@pytest.mark.unit
def test_handover_needs_consent_and_installs_the_requesters_mapping(co, connected):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    pending = _state(
        _call(
            co,
            "request",
            RequestControl(
                request_id="r2", group="motion", mapping=_mapping("joystick/2")
            ),
            ROC2,
            "bo",
        )
    )
    assert pending.owner.caller == ROC1
    assert pending.pending.requester.caller == ROC2

    done = _state(
        _call(
            co,
            "release",
            ReleaseControl(request_id="r3", group="motion", to=ROC2),
            ROC1,
        )
    )
    assert done.owner.caller == ROC2 and done.owner.operator == "bo"
    assert not done.HasField("pending")
    assert connected[-1] == ("motion", _mapping("joystick/2"))
    handover = _events(co)[-1]
    assert handover.kind == Kind.KIND_HANDOVER
    assert getattr(handover, "from").caller == ROC1 and handover.to.caller == ROC2


@pytest.mark.unit
def test_allow_takeover_grants_requests_at_once(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    _call(
        co,
        "allow_takeover",
        AllowTakeover(request_id="r2", group="motion", allowed=True),
        ROC1,
    )
    state = _state(
        _call(co, "request", RequestControl(request_id="r3", group="motion"), ROC2)
    )
    assert state.owner.caller == ROC2
    assert not state.takeover_allowed


@pytest.mark.unit
def test_decline_cancel_and_expiry_end_a_pending_request(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    _call(co, "request", RequestControl(request_id="p1", group="motion"), ROC2)
    _call(
        co,
        "decline",
        DeclineRequest(request_id="d", group="motion", pending_request_id="p1"),
        ROC1,
    )
    assert _events(co)[-1].kind == Kind.KIND_DECLINED

    _call(co, "request", RequestControl(request_id="p2", group="motion"), ROC2)
    _call(
        co,
        "cancel",
        CancelRequest(request_id="c", group="motion", pending_request_id="p2"),
        ROC2,
    )
    assert _events(co)[-1].kind == Kind.KIND_CANCELLED

    _call(
        co,
        "request",
        RequestControl(request_id="p3", group="motion", timeout_s=1.0),
        ROC2,
    )
    co._tick(now=co._groups["motion"].pending.deadline + 0.1)
    assert _events(co)[-1].kind == Kind.KIND_EXPIRED
    assert not co.state("motion").HasField("pending")


@pytest.mark.unit
def test_only_one_request_may_be_pending(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    _call(co, "request", RequestControl(request_id="p1", group="motion"), ROC2)
    err = _err(
        _call(co, "request", RequestControl(request_id="p2", group="motion"), ROC_STH)
    )
    assert err.code == ErrorResponse.Code.INVALID_STATE


@pytest.mark.unit
def test_release_without_to_goes_to_the_fallback_owner_and_mapping(co, connected):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    state = _state(
        _call(co, "release", ReleaseControl(request_id="r2", group="motion"), ROC1)
    )
    assert state.owner.caller == NAV
    assert connected[-1][1].axes["steering"].subject == "rudder_angle_deg_setpoint"
    assert _events(co)[-1].kind == Kind.KIND_RELEASE


@pytest.mark.unit
def test_only_the_owner_may_release_decline_or_allow_takeover(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    for proc, req in [
        ("release", ReleaseControl(request_id="x1", group="motion")),
        (
            "allow_takeover",
            AllowTakeover(request_id="x2", group="motion", allowed=True),
        ),
        ("decline", DeclineRequest(request_id="x3", group="motion")),
    ]:
        assert _err(_call(co, proc, req, ROC2)).code == ErrorResponse.Code.INVALID_STATE
    assert _owner(co) == ROC1


# -- take, ranks ------------------------------------------------------------


@pytest.mark.unit
def test_take_needs_a_higher_rank(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    err = _err(_call(co, "take", TakeControl(request_id="t1", group="motion"), ROC_STH))
    assert err.code == ErrorResponse.Code.PERMISSION_DENIED  # equal rank
    err = _err(_call(co, "take", TakeControl(request_id="t2", group="motion"), NAV))
    assert err.code == ErrorResponse.Code.PERMISSION_DENIED  # lower rank
    state = _state(
        _call(
            co,
            "take",
            TakeControl(request_id="t3", group="motion", reason="collision"),
            BRIDGE,
        )
    )
    assert state.owner.caller == BRIDGE
    event = _events(co)[-1]
    assert event.kind == Kind.KIND_TAKEOVER and event.reason == "collision"


@pytest.mark.unit
def test_take_to_the_fallback_owner_installs_the_fallback_mapping(co, connected):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    state = _state(
        _call(co, "take", TakeControl(request_id="t1", group="motion", to=NAV), BRIDGE)
    )
    assert state.owner.caller == NAV
    assert connected[-1][1].axes["steering"].source_id == "nav"


@pytest.mark.unit
def test_anyone_ranked_may_take_an_unowned_group(co):
    assert (
        _state(
            _call(co, "take", TakeControl(request_id="t", group="motion"), NAV)
        ).owner.caller
        == NAV
    )


@pytest.mark.unit
@pytest.mark.parametrize("caller", [None, "carl@roc2", STRANGER])
def test_unranked_or_missing_callers_are_refused(co, caller):
    err = _err(
        _call(co, "request", RequestControl(request_id="r", group="motion"), caller)
    )
    assert err.code == ErrorResponse.Code.PERMISSION_DENIED
    # Not recorded: no event to flood the history, no replay entry to flush.
    assert _events(co) == []
    assert not co._groups["motion"].replies


@pytest.mark.unit
def test_bad_requests_are_invalid_arguments(co):
    assert (
        _err(_call(co, "request", RequestControl(group="motion"), ROC1)).code
        == ErrorResponse.Code.INVALID_ARGUMENT
    )
    assert (
        _err(
            _call(co, "request", RequestControl(request_id="r", group="helm"), ROC1)
        ).code
        == ErrorResponse.Code.INVALID_ARGUMENT
    )
    err = _err(
        _call(
            co,
            "request",
            RequestControl(request_id="r", group="motion", mapping=_mapping("**")),
            ROC1,
        )
    )
    assert err.code == ErrorResponse.Code.INVALID_ARGUMENT
    assert _owner(co) is None


@pytest.mark.unit
def test_a_repeated_request_id_returns_the_original_outcome(co, connected):
    req = RequestControl(request_id="r1", group="motion", mapping=_mapping())
    first = _state(_call(co, "request", req, ROC1))
    again = _state(_call(co, "request", req, ROC1))
    assert first == again
    assert len(connected) == 1


# -- gate, may_reset --------------------------------------------------------


@pytest.mark.unit
def test_gate_lets_only_the_owner_through(co):
    handler = MagicMock()
    gated = co.gate("vehicle_mission/v1/upload_mission", handler)
    assert co.gate("vehicle_param/v1/get_param", handler) is handler

    op = _op("upload_mission", RequestControl(), ROC1)
    gated(op)
    assert _err(op).code == ErrorResponse.Code.PERMISSION_DENIED
    handler.assert_not_called()

    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    op = _op("upload_mission", RequestControl(), ROC1)
    gated(op)
    handler.assert_called_once_with(op)

    op = _op("upload_mission", RequestControl(), ROC2)
    gated(op)
    assert _err(op).code == ErrorResponse.Code.PERMISSION_DENIED


@pytest.mark.unit
def test_groups_are_independent(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    gated = co.gate("vehicle_geofence/v1/upload_geofence", MagicMock())
    op = _op("upload_geofence", RequestControl(), ROC1)
    gated(op)
    assert _err(op).code == ErrorResponse.Code.PERMISSION_DENIED


@pytest.mark.unit
@pytest.mark.parametrize(
    "caller, allowed", [(BRIDGE, True), (ROC2, True), (ROC_STH, False), (None, False)]
)
def test_may_reset_follows_the_list(co, caller, allowed):
    assert co.may_reset(_op("reset", RequestControl(), caller)) is allowed


@pytest.mark.unit
def test_set_mapping_is_for_the_owner_only(co, connected):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    co.set_mapping("motion", _mapping("joystick/1"), ROC1)
    assert connected[-1] == ("motion", _mapping("joystick/1"))
    with pytest.raises(PermissionError):
        co.set_mapping("motion", _mapping(), ROC2)
    with pytest.raises(ValueError):
        co.set_mapping("motion", _mapping("*"), ROC1)


@pytest.mark.unit
def test_disconnect_all_keeps_the_owner(co, connected):
    _call(
        co,
        "request",
        RequestControl(request_id="r1", group="motion", mapping=_mapping()),
        ROC1,
    )
    co.disconnect_all()
    assert connected[-1] == ("motion", None)
    assert _owner(co) == ROC1
    assert co.axis_input("steering") == Input.INPUT_NONE


# -- input, reflex ----------------------------------------------------------


@pytest.mark.unit
def test_stale_live_and_reflex(co, connected):
    _call(
        co,
        "request",
        RequestControl(request_id="r1", group="motion", mapping=_mapping()),
        ROC1,
    )
    t0 = co._groups["motion"].connected_at
    co.sample("steering")
    co._last_sample["steering"] = t0
    assert co.axis_input("steering", t0 + 0.1) == Input.INPUT_LIVE

    co._tick(now=t0 + 0.6)
    assert co.axis_input("steering", t0 + 0.6) == Input.INPUT_STALE
    assert _events(co)[-1].kind == Kind.KIND_STALE
    assert _owner(co) == ROC1

    co._last_sample["steering"] = t0 + 0.7
    co._tick(now=t0 + 0.8)
    assert _events(co)[-1].kind == Kind.KIND_LIVE

    co._tick(now=t0 + 3.0)
    assert _owner(co) == NAV
    assert _events(co)[-1].kind == Kind.KIND_REFLEX
    assert connected[-1][1].axes["steering"].source_id == "nav"

    # The fallback owner's own silence does not trigger the reflex again.
    co._tick(now=co._groups["motion"].connected_at + 10)
    assert [e.kind for e in _events(co)].count(Kind.KIND_REFLEX) == 1


@pytest.mark.unit
def test_an_owner_with_nothing_connected_never_goes_stale(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    co._tick(now=co._groups["motion"].connected_at + 60)
    assert _owner(co) == ROC1
    assert co.axis_input("steering") == Input.INPUT_NONE


@pytest.mark.unit
def test_state_shows_on_stale_and_fallback(co):
    state = co.state("motion")
    by_name = {a.name: a for a in state.axes}
    assert by_name["steering"].on_stale == ControlOwnershipState.Axis.ON_STALE_NEUTRAL
    assert by_name["throttle"].on_stale == ControlOwnershipState.Axis.ON_STALE_HOLD
    assert state.fallback_owner.caller == NAV
    assert state.fallback_after_s == pytest.approx(2.0)
    assert not state.HasField("owner")


# -- review fixes ----------------------------------------------------------


def _with(**changes):
    cfg = copy.deepcopy(CONFIG)
    cfg["control"].update(changes)
    return cfg


@pytest.mark.unit
def test_an_entry_may_sit_in_one_rank_only():
    with pytest.raises(ControlConfigError, match="another rank"):
        load_control_config(
            _with(ranks=["roc-gbg", BRIDGE, ROC1, NAV], may_reset=[BRIDGE])
        )
    # Overlap inside one rank is harmless.
    load_control_config(_with(ranks=[["roc-gbg", ROC1], BRIDGE, NAV]))


@pytest.mark.unit
@pytest.mark.parametrize(
    "axis",
    [
        ControlAxis(subject="joystick_x_pct", source_id="a/*"),
        ControlAxis(subject="joystick_x_pct", source_id="**"),
        ControlAxis(subject="**", source_id="a"),
        ControlAxis(subject="joystick_x_pct", entity_id="*", source_id="a"),
        ControlAxis(subject="joy/x", source_id="a"),
    ],
)
def test_every_field_of_a_stream_must_be_exact(co, axis):
    m = ControlAxisMapping()
    m.axes["steering"].CopyFrom(axis)
    err = _err(
        _call(
            co,
            "request",
            RequestControl(request_id="r", group="motion", mapping=m),
            ROC1,
        )
    )
    assert err.code == ErrorResponse.Code.INVALID_ARGUMENT


@pytest.mark.unit
def test_the_deprecated_stop_is_never_gated(co):
    cfg = copy.deepcopy(CONFIG)
    cfg["control"]["groups"]["limits"]["procedures"].append("vehicle_lifecycle/v1/*")
    config = load_control_config(cfg)
    assert config.group_for("vehicle_lifecycle/v1/arm").name == "limits"
    assert config.group_for("vehicle_lifecycle/v1/emergency_stop") is None
    cfg["control"]["groups"]["limits"]["procedures"] = [
        "vehicle_lifecycle/v1/emergency_stop"
    ]
    with pytest.raises(ControlConfigError, match="never gated"):
        load_control_config(cfg)


@pytest.mark.unit
def test_no_transfer_while_latched_and_nothing_connected(connected):
    latched = [False]
    co = ControlOwnership(
        MagicMock(),
        base_path="rise",
        entity_id="sv-aurora",
        source_id="mavlink",
        config=load_control_config(CONFIG),
        connect=lambda group, mapping: connected.append((group, mapping)),
        latched=lambda: latched[0],
    )
    co._publishers = {"motion": MagicMock(), "limits": MagicMock()}
    co._event_publisher = MagicMock()
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    # A STOP latched after the call passed the guard.
    latched[0] = True
    err = _err(
        _call(
            co,
            "take",
            TakeControl(request_id="t", group="motion", mapping=_mapping()),
            BRIDGE,
        )
    )
    assert err.code == ErrorResponse.Code.INVALID_STATE
    assert co.state("motion").owner.caller == ROC1
    # The owner's set_mapping connects nothing while latched.
    co.set_mapping("motion", _mapping(), ROC1)
    assert connected[-1] == ("motion", None)
    assert co._groups["motion"].mapping is None


@pytest.mark.unit
def test_a_failed_connect_leaves_nothing_connected(connected):
    def connect(group, mapping):
        connected.append((group, mapping))
        if mapping is not None:
            raise RuntimeError("declare failed")

    co = ControlOwnership(
        MagicMock(),
        base_path="rise",
        entity_id="sv-aurora",
        source_id="mavlink",
        config=load_control_config(CONFIG),
        connect=connect,
    )
    co._publishers = {"motion": MagicMock(), "limits": MagicMock()}
    co._event_publisher = MagicMock()
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    op = _call(
        co,
        "take",
        TakeControl(request_id="t", group="motion", mapping=_mapping()),
        BRIDGE,
    )
    assert "connect failed" in _err(op).error_description
    assert connected[-1] == ("motion", None)
    state = co.state("motion")
    assert state.owner.caller == ROC1
    assert not any(a.source_key for a in state.axes)


@pytest.mark.unit
def test_a_refused_fallback_mapping_still_moves_control(connected):
    def connect(group, mapping):
        if mapping is not None and mapping.axes["steering"].source_id == "nav":
            raise RuntimeError("declare failed")
        connected.append((group, mapping))

    co = ControlOwnership(
        MagicMock(),
        base_path="rise",
        entity_id="sv-aurora",
        source_id="mavlink",
        config=load_control_config(CONFIG),
        connect=connect,
    )
    co._publishers = {"motion": MagicMock(), "limits": MagicMock()}
    co._event_publisher = MagicMock()
    _call(
        co,
        "request",
        RequestControl(request_id="r1", group="motion", mapping=_mapping()),
        ROC1,
    )
    co._tick(now=co._groups["motion"].connected_at + 3.0)
    assert co.state("motion").owner.caller == NAV
    assert co._groups["motion"].mapping is None
    assert connected[-1] == ("motion", None)
    assert _events(co)[-1].kind == Kind.KIND_REFLEX


@pytest.mark.unit
def test_the_stop_keeps_the_fallback_mapping(co, connected):
    _call(co, "take", TakeControl(request_id="t", group="motion"), NAV)
    fallback = co._groups["motion"].mapping
    assert fallback is not None
    co.disconnect_all()
    assert co._groups["motion"].mapping is fallback
    # A mapping made by an act goes.
    _call(
        co,
        "take",
        TakeControl(request_id="t2", group="motion", mapping=_mapping()),
        BRIDGE,
    )
    co.disconnect_all()
    assert co._groups["motion"].mapping is None


@pytest.mark.unit
def test_a_pending_request_overtaken_by_another_grant_expires(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    _call(co, "request", RequestControl(request_id="p1", group="motion"), ROC2)
    _call(
        co,
        "allow_takeover",
        AllowTakeover(request_id="a", group="motion", allowed=True),
        ROC1,
    )
    # p1 is pending, so a second request is refused; a take moves control.
    _call(co, "take", TakeControl(request_id="t", group="motion"), BRIDGE)
    kinds = [e.kind for e in _events(co)]
    assert kinds[-2:] == [Kind.KIND_TAKEOVER, Kind.KIND_EXPIRED]
    assert _events(co)[-1].request_id == "p1"


@pytest.mark.unit
def test_a_handover_to_the_pending_requester_does_not_expire_it(co):
    _call(co, "request", RequestControl(request_id="r1", group="motion"), ROC1)
    _call(co, "request", RequestControl(request_id="p1", group="motion"), ROC2)
    _call(
        co,
        "release",
        ReleaseControl(request_id="rel", group="motion", to=ROC2),
        ROC1,
    )
    assert Kind.KIND_EXPIRED not in [e.kind for e in _events(co)]


@pytest.mark.unit
def test_the_fallback_owner_releases_to_nobody(co, connected):
    _call(co, "take", TakeControl(request_id="t", group="motion"), NAV)
    state = _state(
        _call(co, "release", ReleaseControl(request_id="r", group="motion"), NAV)
    )
    assert not state.HasField("owner")
    assert connected[-1] == ("motion", None)


@pytest.mark.unit
def test_a_transfer_resets_the_input_state(co):
    _call(
        co,
        "request",
        RequestControl(request_id="r1", group="motion", mapping=_mapping()),
        ROC1,
    )
    start = co._groups["motion"].connected_at
    co._tick(now=start + 1.0)  # stale, no sample
    assert _events(co)[-1].kind == Kind.KIND_STALE
    _call(
        co,
        "take",
        TakeControl(
            request_id="t", group="motion", mapping=_mapping("joystick/bridge")
        ),
        BRIDGE,
    )
    state = co.state("motion")
    steering = {a.name: a for a in state.axes}["steering"]
    assert steering.input == Input.INPUT_LIVE
    assert steering.source_key.endswith("joystick_x_pct/joystick/bridge")
    co._tick()
    assert Kind.KIND_LIVE not in [e.kind for e in _events(co)]
