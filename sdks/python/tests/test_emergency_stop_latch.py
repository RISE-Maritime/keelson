"""Unit tests for keelson.scaffolding.EmergencyStopLatch (no network)."""

from unittest.mock import MagicMock

import pytest

import keelson
from keelson.interfaces.EmergencyStop_pb2 import ResetRequest, StopRequest
from keelson.interfaces.ErrorResponse_pb2 import ErrorResponse
from keelson.payloads.EmergencyStopState_pb2 import EmergencyStopState
from keelson.scaffolding import EmergencyStopLatch, LatchMismatch, RpcOp

LATCHED = EmergencyStopState.STATE_LATCHED
CLEAR = EmergencyStopState.STATE_CLEAR


@pytest.fixture
def cut():
    return MagicMock()


@pytest.fixture
def latch(cut):
    latch = EmergencyStopLatch(
        MagicMock(), base_path="r", entity_id="e", source_id="mav/0", cut=cut
    )
    latch._publisher = MagicMock()  # as after serve(), without a network
    return latch


def _published_states(latch):
    states = []
    for call in latch._publisher.put.call_args_list:
        _, _, payload = keelson.uncover(call.args[0])
        state = EmergencyStopState()
        state.ParseFromString(payload)
        states.append((state.state, state.request_id))
    return states


def _op(procedure, request):
    return RpcOp(
        query=MagicMock(),
        procedure=procedure,
        reply_key="k",
        request_bytes=request.SerializeToString(),
    )


def _reply_state(op):
    state = EmergencyStopState()
    state.ParseFromString(op.query.reply.call_args.args[1])
    return state


def _err_code(op):
    err = ErrorResponse()
    err.ParseFromString(op.query.reply_err.call_args.args[0])
    return err.code


def test_starts_clear(latch):
    assert not latch.latched
    assert latch.state().state == CLEAR


def test_stop_latches_cuts_and_publishes(latch, cut):
    state = latch.trigger("s-1")
    assert state.state == LATCHED and state.request_id == "s-1"
    assert latch.latched
    cut.assert_called_once_with()
    assert _published_states(latch) == [(LATCHED, "s-1")]


def test_repeated_stop_cuts_again_without_a_state_change(latch, cut):
    # A repeated STOP is how a stopper retries a cut that did not take.
    latch.trigger("s-1")
    latch.trigger("s-1")
    assert cut.call_count == 2
    assert _published_states(latch) == [(LATCHED, "s-1")]


def test_newer_stop_becomes_the_latched_one(latch, cut):
    latch.trigger("s-1")
    state = latch.trigger("s-2")
    assert state.request_id == "s-2"
    assert cut.call_count == 2
    with pytest.raises(LatchMismatch):
        latch.reset("s-1")
    assert latch.latched


def test_reset_with_the_latched_id_clears(latch):
    latch.trigger("s-1")
    state = latch.reset("s-1")
    assert state.state == CLEAR and state.request_id == ""
    assert not latch.latched
    assert _published_states(latch)[-1] == (CLEAR, "")


def test_reset_while_clear_changes_nothing(latch):
    assert latch.reset("anything").state == CLEAR
    latch._publisher.put.assert_not_called()


def test_cut_failure_keeps_the_latch(latch, cut):
    cut.side_effect = RuntimeError("no ACK")
    assert latch.trigger("s-1").state == LATCHED
    assert latch.latched


def test_cut_runs_after_the_latch_is_set(latch, cut):
    seen = []
    cut.side_effect = lambda: seen.append(latch.latched)
    latch.trigger("s-1")
    assert seen == [True]


def test_trigger_requires_a_request_id(latch):
    with pytest.raises(ValueError):
        latch.trigger("")


def test_guard_refuses_while_latched_and_passes_when_clear(latch):
    handler = MagicMock()
    guarded = latch.guard(handler)
    op = _op("arm", StopRequest())

    guarded(op)
    handler.assert_called_once_with(op)

    latch.trigger("s-1")
    handler.reset_mock()
    op = _op("arm", StopRequest())
    guarded(op)
    handler.assert_not_called()
    assert _err_code(op) == ErrorResponse.Code.INVALID_STATE


def test_stop_rpc_replies_with_state(latch):
    op = _op("stop", StopRequest(request_id="s-1"))
    latch._handle_stop(op)
    state = _reply_state(op)
    assert state.state == LATCHED and state.request_id == "s-1"


def test_stop_rpc_without_request_id_is_invalid_argument(latch, cut):
    op = _op("stop", StopRequest())
    latch._handle_stop(op)
    assert _err_code(op) == ErrorResponse.Code.INVALID_ARGUMENT
    cut.assert_not_called()


def test_reset_rpc_with_wrong_id_is_invalid_state(latch):
    latch.trigger("s-2")
    op = _op("reset", ResetRequest(request_id="s-1"))
    latch._handle_reset(op)
    assert _err_code(op) == ErrorResponse.Code.INVALID_STATE
    assert latch.latched


def test_reset_rpc_with_latched_id_clears(latch):
    latch.trigger("s-1")
    op = _op("reset", ResetRequest(request_id="s-1"))
    latch._handle_reset(op)
    assert _reply_state(op).state == CLEAR


@pytest.mark.unit
def test_reset_is_refused_to_callers_may_reset_does_not_allow(latch, cut):
    latch.trigger("s1")
    latch.may_reset = lambda op: op.caller == "sv-aurora/bridge"

    refused = RpcOp(
        query=MagicMock(),
        procedure="reset",
        reply_key="k",
        request_bytes=ResetRequest(request_id="s1").SerializeToString(),
        attachment={keelson.ATTACHMENT_CALLER: "roc-gbg/console/2"},
    )
    latch._handle_reset(refused)
    assert _err_code(refused) == ErrorResponse.Code.PERMISSION_DENIED
    assert latch.latched

    allowed = RpcOp(
        query=MagicMock(),
        procedure="reset",
        reply_key="k",
        request_bytes=ResetRequest(request_id="s1").SerializeToString(),
        attachment={keelson.ATTACHMENT_CALLER: "sv-aurora/bridge"},
    )
    latch._handle_reset(allowed)
    assert _reply_state(allowed).state == CLEAR
