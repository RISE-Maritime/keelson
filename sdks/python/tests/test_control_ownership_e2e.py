"""E2E: control ownership over real Zenoh, with the caller attachment.

An executor serves control_ownership/v1 and one gated procedure in its own
peer session. A caller requests control with invoke_procedure and its
keelson identity, then calls the gated procedure; another caller is refused.
"""

import time

import pytest
import zenoh

import keelson
from keelson.interfaces import RpcError, invoke_procedure
from keelson.interfaces.ControlOwnership_pb2 import RequestControl
from keelson.interfaces.VehicleControl_pb2 import ControlAxisMapping
from keelson.payloads.ControlOwnershipState_pb2 import ControlOwnershipState
from keelson.scaffolding import ControlOwnership, load_control_config, serve_rpc

REALM = "keelson_ownership_e2e"
ENTITY = "vessel"
EXECUTOR = "mav/0"

CONFIG = {
    "ranks": ["vessel/bridge", "roc-gbg"],
    "may_reset": ["vessel/bridge"],
    "groups": {"motion": {"procedures": ["vehicle_control/v1/set_control_mapping"]}},
}


def _peer():
    conf = zenoh.Config()
    conf.insert_json5("mode", '"peer"')
    return zenoh.open(conf)


@pytest.fixture
def executor():
    session = _peer()
    ownership = ControlOwnership(
        session,
        base_path=REALM,
        entity_id=ENTITY,
        source_id=EXECUTOR,
        config=load_control_config(CONFIG),
        connect=lambda group, mapping: None,
        snapshot_period_s=0.5,
    )
    ownership.serve()
    calls = []

    def set_control_mapping(op):
        calls.append(op.caller)
        op.reply_ok(b"")

    serve_rpc(
        session,
        base_path=REALM,
        entity_id=ENTITY,
        responder_id=EXECUTOR,
        interface="vehicle_control",
        handlers={
            "set_control_mapping": ownership.gate(
                "vehicle_control/v1/set_control_mapping", set_control_mapping
            ),
            "get_control_mapping": lambda op: op.reply_ok(ControlAxisMapping()),
        },
    )
    time.sleep(0.5)
    yield ownership, calls
    ownership.close()
    session.close()


@pytest.fixture
def caller():
    session = _peer()
    yield session
    session.close()


def _invoke(session, interface, procedure, request, attachment):
    return invoke_procedure(
        session,
        REALM,
        ENTITY,
        interface,
        "v1",
        procedure,
        EXECUTOR,
        request=request,
        timeout=5.0,
        attachment=attachment,
    )


@pytest.mark.e2e
def test_request_then_gated_call_over_zenoh(executor, caller):
    ownership, calls = executor
    roc = keelson.caller_attachment("roc-gbg", "console/2", "carl")
    bridge = keelson.caller_attachment("vessel", "bridge")

    with pytest.raises(RpcError) as refused:
        _invoke(
            caller, "vehicle_control", "set_control_mapping", ControlAxisMapping(), roc
        )
    assert refused.value.code_name == "PERMISSION_DENIED"

    state = _invoke(
        caller,
        "control_ownership",
        "request",
        RequestControl(request_id="r1", group="motion"),
        roc,
    )
    assert state.DESCRIPTOR.full_name == ControlOwnershipState.DESCRIPTOR.full_name
    assert state.owner.caller == "roc-gbg/console/2"
    assert state.owner.operator == "carl"

    _invoke(caller, "vehicle_control", "set_control_mapping", ControlAxisMapping(), roc)
    assert calls == ["roc-gbg/console/2"]

    with pytest.raises(RpcError):
        _invoke(
            caller,
            "vehicle_control",
            "set_control_mapping",
            ControlAxisMapping(),
            bridge,
        )
    assert calls == ["roc-gbg/console/2"]
