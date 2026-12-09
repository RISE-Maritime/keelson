"""E2E: one wildcard call to emergency_stop/v1/stop reaches every executor.

Two latches serve under different source_ids in two peer sessions. A single
``get`` on ``.../@rpc/emergency_stop/v1/stop/**`` with QueryTarget.ALL and
ConsolidationMode.NONE (protocol-specification.md §3.7) must get one reply
from each, and each must publish its latched state.
"""

import time

import pytest
import zenoh

import keelson
from keelson.interfaces.EmergencyStop_pb2 import ResetRequest, StopRequest
from keelson.payloads.EmergencyStopState_pb2 import EmergencyStopState
from keelson.scaffolding import EmergencyStopLatch

REALM = "keelson_estop_e2e"
ENTITY = "vessel"
SOURCES = ("mav/0", "winch/0")


def _peer():
    conf = zenoh.Config()
    conf.insert_json5("mode", '"peer"')
    return zenoh.open(conf)


@pytest.fixture
def executors():
    sessions, latches, cuts = [], [], {s: 0 for s in SOURCES}
    for source in SOURCES:
        session = _peer()

        def _cut(source=source):
            cuts[source] += 1

        latch = EmergencyStopLatch(
            session,
            base_path=REALM,
            entity_id=ENTITY,
            source_id=source,
            cut=_cut,
            snapshot_period_s=0.5,
        )
        latch.serve()
        sessions.append(session)
        latches.append(latch)
    time.sleep(0.5)
    yield latches, cuts
    for latch in latches:
        latch.close()
    for session in sessions:
        session.close()


@pytest.fixture
def caller():
    session = _peer()
    yield session
    session.close()


def _call_all(session, procedure, request):
    key = (
        f"{REALM}/@v0/{ENTITY}/@rpc/{keelson.scaffolding.emergency_stop.INTERFACE}"
        f"/v1/{procedure}/**"
    )
    replies = {}
    for reply in session.get(
        key,
        payload=request.SerializeToString(),
        target=zenoh.QueryTarget.ALL,
        consolidation=zenoh.ConsolidationMode.NONE,
        timeout=2.0,
    ):
        assert reply.ok is not None, reply.err.payload.to_bytes()
        state = EmergencyStopState()
        state.ParseFromString(reply.ok.payload.to_bytes())
        responder = keelson.parse_rpc_key(str(reply.ok.key_expr))["responder_id"]
        replies[responder] = state
    return replies


@pytest.mark.e2e
def test_wildcard_stop_reaches_every_executor_and_reset_clears(executors, caller):
    latches, cuts = executors
    states = []
    sub = caller.declare_subscriber(
        f"{REALM}/@v0/{ENTITY}/pubsub/emergency_stop_state/**",
        lambda sample: states.append(sample),
    )
    time.sleep(0.3)

    replies = _call_all(caller, "stop", StopRequest(request_id="s-1"))

    assert set(replies) == set(SOURCES)
    for state in replies.values():
        assert state.state == EmergencyStopState.STATE_LATCHED
        assert state.request_id == "s-1"
    assert all(latch.latched for latch in latches)
    assert cuts == {s: 1 for s in SOURCES}

    replies = _call_all(caller, "reset", ResetRequest(request_id="s-1"))
    assert {s: r.state for s, r in replies.items()} == {
        s: EmergencyStopState.STATE_CLEAR for s in SOURCES
    }

    time.sleep(0.3)
    sub.undeclare()
    published = set()
    for sample in states:
        _, _, payload = keelson.uncover(sample.payload.to_bytes())
        state = EmergencyStopState()
        state.ParseFromString(payload)
        if state.state == EmergencyStopState.STATE_LATCHED:
            published.add(keelson.parse_pubsub_key(str(sample.key_expr))["source_id"])
    assert published == set(SOURCES)
