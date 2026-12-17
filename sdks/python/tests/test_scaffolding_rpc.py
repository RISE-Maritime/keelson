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
        encode_rpc_attachment(keelson.caller_attachment("roc-gbg", "console/2", "carl"))
    )
    with caplog.at_level(logging.INFO, logger="keelson.scaffolding.rpc"):
        callback(_make_query(attachment=attachment))
    assert seen["op"].caller == "roc-gbg/console/2"
    assert seen["op"].operator == "carl"
    assert any(
        "play() called by roc-gbg/console/2 (carl)" in r.getMessage()
        for r in caplog.records
    )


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
    attachment = encode_rpc_attachment(
        {keelson.ATTACHMENT_CALLER: "roc-gbg/console/2", "x": "y"}
    )
    callback(_make_query(attachment=zenoh.ZBytes(attachment)))
    assert seen["op"].caller == "roc-gbg/console/2"
    assert seen["op"].attachment["x"] == "y"


@pytest.mark.unit
@pytest.mark.parametrize(
    "caller", ["carl@roc2", "roc-gbg", "Roc/console", "roc-gbg//2", "roc gbg/1", ""]
)
def test_an_invalid_caller_is_no_caller(session, caller):
    seen, callback = _serve_capturing(session)
    attachment = encode_rpc_attachment({keelson.ATTACHMENT_CALLER: caller})
    callback(_make_query(attachment=zenoh.ZBytes(attachment)))
    assert seen["op"].caller is None
    assert seen["op"].attachment[keelson.ATTACHMENT_CALLER] == caller


@pytest.mark.unit
def test_caller_is_named_on_the_outcome_lines(session, caplog):
    seen, callback = _serve_capturing(session)
    attachment = zenoh.ZBytes(
        encode_rpc_attachment({keelson.ATTACHMENT_CALLER: "roc-gbg/console/2"})
    )

    def refuse(op: RpcOp):
        op.reply_err("no", ErrorResponse.Code.PERMISSION_DENIED)

    serve_rpc(
        session,
        base_path="realm",
        entity_id="boat",
        responder_id="conn/0",
        interface="replay_control",
        handlers={"pause": refuse},
    )
    refused = _declared_callbacks(session)["pause"][1]
    with caplog.at_level(logging.INFO, logger="keelson.scaffolding.rpc"):
        callback(_make_query(attachment=attachment))
        refused(_make_query(attachment=attachment))
    messages = [r.getMessage() for r in caplog.records]
    assert any("play() by roc-gbg/console/2 -> OK" in m for m in messages)
    assert any(
        "pause() by roc-gbg/console/2 -> ERR(PERMISSION_DENIED)" in m for m in messages
    )


@pytest.mark.unit
def test_caller_cannot_forge_log_lines(session, caplog):
    _, callback = _serve_capturing(session)
    forged = "carl@roc2\n[RPC] stop() -> OK"
    attachment = zenoh.ZBytes(
        encode_rpc_attachment({keelson.ATTACHMENT_CALLER: forged, "k\r": "v\x1b"})
    )
    with caplog.at_level(logging.INFO, logger="keelson.scaffolding.rpc"):
        callback(_make_query(attachment=attachment))
    messages = [r.getMessage() for r in caplog.records]
    assert messages and all("\n" not in m and "\r" not in m for m in messages)
    assert all("\x1b" not in m for m in messages)
    assert any("called by carl@roc2\\n[RPC]" in m for m in messages)


@pytest.mark.unit
@pytest.mark.parametrize(
    "attachment", [{"caller": 1}, {1: "carl@roc2"}, {"caller": b"carl@roc2"}]
)
def test_encode_refuses_non_string_keys_and_values(attachment):
    with pytest.raises(TypeError):
        encode_rpc_attachment(attachment)


@pytest.mark.unit
@pytest.mark.parametrize("wrap", [bytes, bytearray, memoryview, zenoh.ZBytes])
def test_decode_accepts_every_bytes_form(wrap):
    assert decode_rpc_attachment(wrap(_TS_BYTES))["caller"] == "carl@roc2"


@pytest.mark.unit
def test_decoded_attachment_is_read_only():
    attachment = decode_rpc_attachment(_TS_BYTES)
    with pytest.raises(TypeError):
        attachment["caller"] = "someone@else"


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


@pytest.mark.unit
@pytest.mark.parametrize(
    "caller, valid",
    [
        ("roc-gbg/console/2", True),
        ("sv-aurora/nav", True),
        ("rec-sv.aurora/a_b/c", True),
        ("roc-gbg", False),
        ("carl@roc2", False),
        ("Roc/console", False),
        ("roc-gbg//2", False),
        ("roc-gbg/console/*", False),
        ("", False),
        (None, False),
        (7, False),
    ],
)
def test_is_valid_caller(caller, valid):
    assert keelson.is_valid_caller(caller) is valid


@pytest.mark.unit
@pytest.mark.parametrize(
    "caller, entry, matches",
    [
        ("roc-gbg/console/2", "roc-gbg", True),
        ("roc-gbg/console/2", "roc-gbg/console", True),
        ("roc-gbg/console/2", "roc-gbg/console/2", True),
        ("roc-gbg/console/2", "roc-gbg/console/2/x", False),
        ("roc-gbg2/console/2", "roc-gbg", False),
        ("roc-gbg/console/22", "roc-gbg/console/2", False),
        ("roc-gbg", "roc-gbg", False),
        ("roc-gbg/console/2", "**", False),
        (None, "roc-gbg", False),
    ],
)
def test_caller_matches_chunk_by_chunk(caller, entry, matches):
    assert keelson.caller_matches(caller, entry) is matches


@pytest.mark.unit
def test_caller_attachment_names_the_process_and_the_operator():
    assert keelson.caller_attachment("sv-aurora", "nav") == {
        keelson.ATTACHMENT_CALLER: "sv-aurora/nav"
    }
    assert keelson.caller_attachment("roc-gbg", "console/2", "carl") == {
        keelson.ATTACHMENT_CALLER: "roc-gbg/console/2",
        keelson.ATTACHMENT_OPERATOR: "carl",
    }
    with pytest.raises(ValueError):
        keelson.caller_attachment("roc gbg", "console/2")


@pytest.mark.unit
def test_invoke_procedure_refuses_an_invalid_caller_before_sending():
    from keelson.interfaces import invoke_procedure

    session = Mock()
    with pytest.raises(ValueError):
        invoke_procedure(
            session,
            "realm",
            "boat",
            "replay_control",
            "v1",
            "play",
            "conn/0",
            attachment={keelson.ATTACHMENT_CALLER: "carl@roc2"},
        )
    session.get.assert_not_called()
