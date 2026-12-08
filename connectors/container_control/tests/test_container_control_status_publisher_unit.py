"""Publishing container state: change detection, the heartbeat, and not dying.

The publisher's whole value is that a console can stop polling, so the two
things worth pinning are that a change gets out promptly and that an unchanged
tick stays quiet -- and, above both, that no failure in here can take the RPC
surface down with it.
"""

import threading
import time

import pytest

from container_control.guard import ControlGuard
from keelson.payloads.ContainerHost_pb2 import (
    ContainerHostStatus,
    ContainerStatusTrigger,
)
from container_control.status_publisher import SUBJECT, ContainerStatusPublisher

from container_control_fakes import FakeBackend, snapshot

pytestmark = pytest.mark.unit


class FakePublisher:
    def __init__(self):
        self.puts: list[bytes] = []
        self.lock = threading.Lock()

    def put(self, payload):
        with self.lock:
            self.puts.append(bytes(payload))

    def count(self) -> int:
        with self.lock:
            return len(self.puts)


class FakeSession:
    """`declare_publisher` is imported into the module under test, so the
    session only has to be an object the monkeypatched helper ignores."""


def _decode(payload: bytes) -> ContainerHostStatus:
    import keelson

    _received, _enclosed, inner = keelson.uncover(payload)
    message = ContainerHostStatus()
    message.ParseFromString(inner)
    return message


@pytest.fixture
def publisher_factory(monkeypatch):
    published = FakePublisher()
    monkeypatch.setattr(
        "container_control.status_publisher.declare_publisher",
        lambda _session, _key: published,
    )

    made: list[ContainerStatusPublisher] = []

    def _make(backend, *, interval_s=0.02, heartbeat_s=10.0, control=False):
        pub = ContainerStatusPublisher(
            backend,
            ControlGuard(
                control_enabled=control, allow_globs=("*",) if control else ()
            ),
            FakeSession(),
            base_path="rise",
            entity_id="crab",
            source_id="big",
            interval_s=interval_s,
            heartbeat_s=heartbeat_s,
        )
        made.append(pub)
        return pub, published

    yield _make

    for pub in made:
        pub.stop()


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class TestChangeDetection:
    def test_the_first_tick_publishes(self, publisher_factory):
        backend = FakeBackend(snapshots=[snapshot(name="a")])
        pub, published = publisher_factory(backend)
        pub.start()
        assert _wait_for(lambda: published.count() >= 1)

        message = _decode(published.puts[0])
        assert [c.name for c in message.containers] == ["a"]
        # Nothing was known before, so the first sample is a change, not a
        # keep-alive -- a console must not read it as "nothing happened".
        assert message.trigger == ContainerStatusTrigger.CONTAINER_STATUS_TRIGGER_CHANGE
        assert message.sequence == 0

    def test_an_unchanged_tick_stays_quiet(self, publisher_factory):
        backend = FakeBackend(snapshots=[snapshot(name="a")])
        pub, published = publisher_factory(backend, heartbeat_s=1000.0)
        pub.start()
        assert _wait_for(lambda: published.count() >= 1)

        first = published.count()
        time.sleep(0.3)  # many ticks at interval_s=0.02
        # The whole point: polling would have sent a dozen identical answers.
        assert published.count() == first

    def test_a_changed_set_publishes_again(self, publisher_factory):
        backend = FakeBackend(snapshots=[snapshot(name="a")])
        pub, published = publisher_factory(backend, heartbeat_s=1000.0)
        pub.start()
        assert _wait_for(lambda: published.count() >= 1)

        backend.snapshots.append(snapshot(name="b"))
        assert _wait_for(lambda: published.count() >= 2)

        message = _decode(published.puts[-1])
        assert sorted(c.name for c in message.containers) == ["a", "b"]
        assert message.trigger == ContainerStatusTrigger.CONTAINER_STATUS_TRIGGER_CHANGE

    def test_a_removed_container_is_a_change(self, publisher_factory):
        # Removal by omission is the reason this subject is one key per host.
        backend = FakeBackend(snapshots=[snapshot(name="a"), snapshot(name="b")])
        pub, published = publisher_factory(backend, heartbeat_s=1000.0)
        pub.start()
        assert _wait_for(lambda: published.count() >= 1)

        backend.snapshots.pop()
        assert _wait_for(lambda: published.count() >= 2)
        assert [c.name for c in _decode(published.puts[-1]).containers] == ["a"]

    def test_sequence_increments_per_sample(self, publisher_factory):
        backend = FakeBackend(snapshots=[snapshot(name="a")])
        pub, published = publisher_factory(backend, heartbeat_s=1000.0)
        pub.start()
        assert _wait_for(lambda: published.count() >= 1)
        backend.snapshots.append(snapshot(name="b"))
        assert _wait_for(lambda: published.count() >= 2)

        assert [_decode(p).sequence for p in published.puts[:2]] == [0, 1]


class TestHeartbeat:
    def test_unchanged_state_is_republished_when_due(self, publisher_factory):
        # Zenoh does not backfill, so a subscriber joining during a quiet period
        # would otherwise wait indefinitely for its first value.
        backend = FakeBackend(snapshots=[snapshot(name="a")])
        pub, published = publisher_factory(backend, heartbeat_s=0.05)
        pub.start()
        assert _wait_for(lambda: published.count() >= 3)

        triggers = [_decode(p).trigger for p in published.puts[:3]]
        assert triggers[0] == ContainerStatusTrigger.CONTAINER_STATUS_TRIGGER_CHANGE
        # ...and the repeats say they are repeats, so "last change" and "last
        # heard" stay distinguishable at the consumer.
        assert (
            triggers[1:]
            == [ContainerStatusTrigger.CONTAINER_STATUS_TRIGGER_HEARTBEAT] * 2
        )


class TestItNeverTakesTheRpcSurfaceDown:
    def test_a_raising_backend_does_not_kill_the_thread(self, publisher_factory):
        backend = FakeBackend(
            snapshots=[snapshot(name="a")], raises=RuntimeError("daemon gone")
        )
        pub, published = publisher_factory(backend)
        pub.start()
        time.sleep(0.2)

        assert published.count() == 0
        assert pub._thread is not None and pub._thread.is_alive()

        # ...and it recovers on its own when the daemon comes back, rather than
        # needing the process restarted.
        backend.raises = None
        assert _wait_for(lambda: published.count() >= 1)

    def test_stop_joins_the_thread(self, publisher_factory):
        backend = FakeBackend(snapshots=[snapshot(name="a")])
        pub, _published = publisher_factory(backend)
        pub.start()
        thread = pub._thread
        assert _wait_for(lambda: thread.is_alive())

        pub.stop()
        assert not thread.is_alive()
        assert pub._thread is None


class TestPayload:
    def test_it_carries_the_control_flag_and_a_timestamp(self, publisher_factory):
        backend = FakeBackend(snapshots=[snapshot(name="a")])
        pub, published = publisher_factory(backend, control=True)
        pub.start()
        assert _wait_for(lambda: published.count() >= 1)

        message = _decode(published.puts[0])
        assert message.control_enabled is True
        assert message.HasField("observed_at")

    def test_the_subject_is_the_registered_one(self):
        assert SUBJECT == "container_status"


class TestDeploymentDetail:
    def test_the_published_subject_carries_no_deployment_detail(
        self, publisher_factory
    ):
        # Pubsub is recorded (MCAP) and fanned out to every subscriber; detail
        # is served only by the `list` RPC, on request.
        snap = snapshot(name="a")
        snap.attrs["Config"]["Env"] = ["API_TOKEN=hunter2"]
        snap.attrs["Mounts"] = [
            {"Type": "bind", "Source": "/etc/x", "Destination": "/x"}
        ]
        snap.attrs["NetworkSettings"] = {"Ports": {"80/tcp": None}}
        pub, published = publisher_factory(FakeBackend(snapshots=[snap]))
        pub.start()
        assert _wait_for(lambda: published.count() >= 1)
        (container,) = _decode(published.puts[0]).containers
        assert (list(container.ports), list(container.mounts)) == ([], [])
        assert list(container.networks) == []
        assert b"hunter2" not in published.puts[0]


def _fault_snapshot(
    *probes, id="runtime", status="running", health="unhealthy", exit_code=None, start=0
):
    fault = snapshot(name="c", container_id=id, status=status)
    fault.attrs["State"].update(
        StartedAt=f"2026-11-05T11:00:00.{start:09d}Z",
        Health={
            "Status": health,
            "Log": [
                {"End": f"2026-11-05T11:00:{second:02d}Z", "ExitCode": code}
                for second, code in probes
            ],
        },
    )
    if exit_code is not None:
        fault.attrs["State"].update(
            ExitCode=exit_code, FinishedAt="2026-11-05T12:00:00.999999999Z"
        )
    return fault


def test_health_episode_survives_failing_probes_and_changes_after_a_flap(
    publisher_factory,
):
    backend = FakeBackend(snapshots=[_fault_snapshot((1, 1))])
    pub, _ = publisher_factory(backend)
    first = pub._snapshot()[0].fault_episode_id
    assert first
    backend.snapshots = [_fault_snapshot((1, 1), (2, 1))]
    assert pub._snapshot()[0].fault_episode_id == first
    backend.snapshots = [_fault_snapshot((2, 1), (3, 0), (4, 1), (5, 1), (6, 1))]
    assert pub._snapshot()[0].fault_episode_id not in ("", first)


def test_health_history_gaps_and_missing_probes_never_reuse_an_id(publisher_factory):
    backend = FakeBackend(snapshots=[_fault_snapshot((1, 1))])
    pub, _ = publisher_factory(backend)
    first = pub._snapshot()[0].fault_episode_id
    backend.snapshots = [_fault_snapshot((9, 1))]
    second = pub._snapshot()[0].fault_episode_id
    assert second not in ("", first)
    backend.snapshots = [_fault_snapshot()]
    assert not pub._snapshot()[0].HasField("fault_episode_id")
    backend.snapshots = [_fault_snapshot((9, 1))]
    third = pub._snapshot()[0].fault_episode_id
    assert third not in ("", first, second)
    restarted, _ = publisher_factory(backend)
    assert restarted._snapshot()[0].fault_episode_id not in ("", first, second, third)
    backend.snapshots = [_fault_snapshot((9, 1), id="new-container")]
    assert pub._snapshot()[0].fault_episode_id not in ("", first, second, third)


def test_lifecycle_faults_keep_one_episode_per_occurrence(publisher_factory):
    backend = FakeBackend(
        snapshots=[_fault_snapshot(status="exited", health="none", exit_code=143)]
    )
    pub, _ = publisher_factory(backend)
    first = pub._snapshot()[0].fault_episode_id
    assert first and pub._snapshot()[0].fault_episode_id == first
    backend.snapshots = [
        _fault_snapshot(status="restarting", health="none", exit_code=143)
    ]
    second = pub._snapshot()[0].fault_episode_id
    assert second not in ("", first)
    backend.snapshots = [
        _fault_snapshot(status="exited", health="none", exit_code=143, start=1)
    ]
    assert pub._snapshot()[0].fault_episode_id not in ("", first, second)
    backend.snapshots = [_fault_snapshot(status="exited", health="none", exit_code=0)]
    assert not pub._snapshot()[0].HasField("fault_episode_id")
