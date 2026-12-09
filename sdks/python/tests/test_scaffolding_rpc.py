"""Unit tests for keelson.scaffolding.rpc (shared RPC-server dispatcher)."""

import logging
from unittest.mock import Mock

import pytest

import zenoh

import keelson
from keelson.interfaces.ErrorResponse_pb2 import ErrorResponse
from keelson.scaffolding import (
    ReplyTracker,
    RpcOp,
    decode_rpc_attachment,
    encode_rpc_attachment,
    reply_err,
    serve_rpc,
)

# zenoh-ext bytes of {"caller": "carl@roc2", "x": "y"}, produced by zenoh-ts
# 1.10.2 (zserialize with ZS.map(ZS.string(), ZS.string())). Pins the format
# shared with the TypeScript and Rust bindings.
_TS_BYTES = bytes.fromhex("020663616c6c6572096361726c40726f633201780179")


def _make_query(request_bytes: bytes = b"", attachment=None):
    query = Mock()
    payload = Mock()
    payload.to_bytes = Mock(return_value=request_bytes)
    query.payload = payload if request_bytes else None
    query.attachment = attachment
    return query


def _declared_callbacks(session):
    """Map procedure key -> (key, callback) from declare_queryable calls."""
    out = {}
    for call in session.declare_queryable.call_args_list:
        key, callback = call.args[0], call.args[1]
        out[key.split("/@rpc/")[1].split("/")[2]] = (key, callback)
    return out


@pytest.fixture
def session():
    session = Mock()
    session.declare_queryable = Mock(side_effect=lambda *a, **k: Mock())
    session.liveliness = Mock(
        return_value=Mock(declare_token=Mock(return_value=Mock()))
    )
    return session


@pytest.mark.unit
def test_serve_rpc_declares_one_queryable_per_procedure(session):
    server = serve_rpc(
        session,
        base_path="realm",
        entity_id="boat",
        responder_id="conn/0",
        interface="replay_control",
        handlers={"play": lambda op: op.reply_ok(), "stop": lambda op: op.reply_ok()},
    )
    assert len(server.queryables) == 2
    keys = [c.args[0] for c in session.declare_queryable.call_args_list]
    assert "realm/@v0/boat/@rpc/replay_control/v1/play/conn/0" in keys
    assert "realm/@v0/boat/@rpc/replay_control/v1/stop/conn/0" in keys
    for c in session.declare_queryable.call_args_list:
        assert c.kwargs["complete"] is True
    session.liveliness.return_value.declare_token.assert_called_once_with(
        "realm/@v0/boat/@rpc/replay_control/v1/*/conn/0"
    )
    assert server.liveliness_token is not None


@pytest.mark.unit
def test_serve_rpc_without_liveliness_token(session):
    server = serve_rpc(
        session,
        base_path="realm",
        entity_id="boat",
        responder_id="conn/0",
        interface="replay_control",
        handlers={"play": lambda op: op.reply_ok()},
        declare_liveliness=False,
    )
    session.liveliness.return_value.declare_token.assert_not_called()
    assert server.liveliness_token is None


@pytest.mark.unit
def test_dispatch_ok_reply_reaches_query(session):
    seen = {}

    def handler(op: RpcOp):
        seen["request"] = op.request_bytes
        seen["procedure"] = op.procedure
        op.reply_ok(ErrorResponse(error_description="not-really-an-error"))

    serve_rpc(
        session,
        base_path="realm",
        entity_id="boat",
        responder_id="conn/0",
        interface="replay_control",
        handlers={"echo": handler},
    )
    key, callback = _declared_callbacks(session)["echo"]
    query = _make_query(b"hello")
    callback(query)

    assert seen["request"] == b"hello"
    assert seen["procedure"] == "echo"
    reply_key, payload = query.reply.call_args.args
    assert reply_key == key
    decoded = ErrorResponse()
    decoded.ParseFromString(payload)
    assert decoded.error_description == "not-really-an-error"
    query.reply_err.assert_not_called()


@pytest.mark.unit
def test_dispatch_handler_exception_becomes_internal_error(session):
    def handler(op: RpcOp):
        raise RuntimeError("boom")

    serve_rpc(
        session,
        base_path="realm",
        entity_id="boat",
        responder_id="conn/0",
        interface="replay_control",
        handlers={"explode": handler},
    )
    _, callback = _declared_callbacks(session)["explode"]
    query = _make_query()
    callback(query)

    err = ErrorResponse()
    err.ParseFromString(query.reply_err.call_args.args[0])
    assert err.code == ErrorResponse.Code.INTERNAL
    assert "boom" in err.error_description


@pytest.mark.unit
def test_dispatch_no_reply_logs_warning(session, caplog):
    serve_rpc(
        session,
        base_path="realm",
        entity_id="boat",
        responder_id="conn/0",
        interface="replay_control",
        handlers={"silent": lambda op: None},
    )
    _, callback = _declared_callbacks(session)["silent"]
    with caplog.at_level(logging.WARNING, logger="keelson.scaffolding.rpc"):
        callback(_make_query())
    assert any("without reply" in r.message for r in caplog.records)


@pytest.mark.unit
def test_reply_err_helper_encodes_code_and_swallows_transport_errors():
    query = Mock()
    reply_err(query, "nope", ErrorResponse.Code.INVALID_ARGUMENT)
    err = ErrorResponse()
    err.ParseFromString(query.reply_err.call_args.args[0])
    assert err.code == ErrorResponse.Code.INVALID_ARGUMENT
    assert err.error_description == "nope"

    dead = Mock()
    dead.reply_err = Mock(side_effect=ConnectionError)
    reply_err(dead, "still fine")  # must not raise


@pytest.mark.unit
def test_summarizer_appears_in_audit_log_and_is_error_contained(session, caplog):
    serve_rpc(
        session,
        base_path="realm",
        entity_id="boat",
        responder_id="conn/0",
        interface="replay_control",
        handlers={
            "seek": lambda op: op.reply_ok(),
            "bad": lambda op: op.reply_ok(),
        },
        summarizers={
            "seek": lambda b: f"target={b.decode()}",
            "bad": Mock(side_effect=ValueError),
        },
    )
    callbacks = _declared_callbacks(session)
    with caplog.at_level(logging.INFO, logger="keelson.scaffolding.rpc"):
        callbacks["seek"][1](_make_query(b"42"))
        callbacks["bad"][1](_make_query(b"x"))
    messages = [r.getMessage() for r in caplog.records]
    assert any("seek(target=42) called" in m for m in messages)
    assert any("bad(<unparseable>) called" in m for m in messages)
    assert any("seek(target=42) -> OK" in m for m in messages)


def _serve_capturing(session):
    seen = {}

    def handler(op: RpcOp):
        seen["op"] = op
        op.reply_ok()

    serve_rpc(
        session,
        base_path="realm",
        entity_id="boat",
        responder_id="conn/0",
        interface="replay_control",
        handlers={"play": handler},
    )
    return seen, _declared_callbacks(session)["play"][1]


@pytest.mark.unit
def test_attachment_matches_the_zenoh_ts_bytes():
    assert encode_rpc_attachment({"caller": "carl@roc2", "x": "y"}) == _TS_BYTES
    assert dict(decode_rpc_attachment(_TS_BYTES)) == {"caller": "carl@roc2", "x": "y"}


@pytest.mark.unit
def test_caller_reaches_the_handler_and_the_audit_log(session, caplog):
    seen, callback = _serve_capturing(session)
    attachment = zenoh.ZBytes(
        encode_rpc_attachment({keelson.ATTACHMENT_CALLER: "carl@roc2"})
    )
    with caplog.at_level(logging.INFO, logger="keelson.scaffolding.rpc"):
        callback(_make_query(attachment=attachment))
    assert seen["op"].caller == "carl@roc2"
    assert any("play() called by carl@roc2" in r.getMessage() for r in caplog.records)


@pytest.mark.unit
def test_no_attachment_means_no_caller(session):
    seen, callback = _serve_capturing(session)
    callback(_make_query())
    assert seen["op"].caller is None
    assert dict(seen["op"].attachment) == {}


@pytest.mark.unit
def test_undecodable_attachment_is_treated_as_none(session):
    seen, callback = _serve_capturing(session)
    query = _make_query(attachment=zenoh.ZBytes(b"\xff\xff\xff"))
    callback(query)
    assert seen["op"].caller is None
    query.reply.assert_called_once()


@pytest.mark.unit
def test_unknown_keys_are_kept_and_do_not_change_the_caller(session):
    seen, callback = _serve_capturing(session)
    callback(_make_query(attachment=zenoh.ZBytes(_TS_BYTES)))
    assert seen["op"].caller == "carl@roc2"
    assert seen["op"].attachment["x"] == "y"


@pytest.mark.unit
def test_reply_tracker_tracks_outcome_and_forwards_attributes():
    query = Mock()
    query.custom_attribute = "zenoh-thing"

    tracker = ReplyTracker(query)
    assert tracker.ok is False
    tracker.reply("some/key", b"payload")
    assert tracker.ok is True
    query.reply.assert_called_once_with("some/key", b"payload")
    assert tracker.custom_attribute == "zenoh-thing"

    tracker2 = ReplyTracker(Mock())
    tracker2.reply_err(
        ErrorResponse(
            error_description="denied", code=ErrorResponse.Code.PERMISSION_DENIED
        ).SerializeToString()
    )
    assert tracker2.err_code == "PERMISSION_DENIED"
    assert tracker2.err_text == "denied"

    tracker3 = ReplyTracker(Mock())
    tracker3.reply_err(b"\xff\xff-not-a-proto")
    assert tracker3.err_code == "?"
