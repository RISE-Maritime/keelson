"""Static exclusion of live samples and startup storage replies."""

import time
from threading import Event

import pytest
import zenoh
from mcap.reader import make_reader

import keelson
from keelson.scaffolding import create_zenoh_config

BOAT = "test-realm/@v0/boat"
POSITION = f"{BOAT}/pubsub/location_fix/gnss/0"
LOG = f"{BOAT}/pubsub/log_message/docker/ntrip"
CONFIG = f"{BOAT}/pubsub/configuration_json/docker"
EXCLUSIONS = (
    "-x",
    "test-realm/@v0/*/pubsub/log_message/**",
    "--exclude-key",
    CONFIG,
)


@pytest.fixture
def recorder_factory(connector_process_factory, temp_dir, zenoh_endpoints):
    def make(*extra):
        return connector_process_factory(
            "mcap",
            "mcap-record",
            [
                "-k",
                f"{BOAT}/**",
                "--mode",
                "client",
                "--connect",
                zenoh_endpoints["connect"],
                "--output-folder",
                str(temp_dir),
                "--bypass-safeguards",
                *extra,
            ],
        )

    return make


@pytest.fixture
def session(zenoh_endpoints):
    cfg = create_zenoh_config(
        mode="peer", connect=None, listen=[zenoh_endpoints["listen"]]
    )
    with zenoh.open(cfg) as active:
        yield active


def _recorded_payloads(output_dir):
    (recording,) = output_dir.glob("*.mcap")
    with recording.open("rb") as stream:
        return {
            channel.topic: message.data
            for _, channel, message in make_reader(stream).iter_messages()
        }


@pytest.mark.e2e
@pytest.mark.parametrize("exclude", [True, False])
def test_repeatable_exclusions_filter_live_data(
    recorder_factory, session, temp_dir, exclude
):
    recorder = recorder_factory(*(EXCLUSIONS if exclude else ()))
    recorder.start()
    # Allow for local peer discovery and propagation of the subscriptions.
    time.sleep(1.5)
    for _ in range(3):
        session.put(POSITION, keelson.enclose(b"position"))
        session.put(LOG, keelson.enclose(b"log"))
        session.put(CONFIG, keelson.enclose(b"config"))
        time.sleep(0.1)
    recorder.stop()

    expected = {POSITION: b"position"}
    if not exclude:
        expected.update({LOG: b"log", CONFIG: b"config"})
    assert _recorded_payloads(temp_dir) == expected
    if exclude:
        _, stderr = recorder.logs()
        assert "Recording exclusions:" in stderr


@pytest.mark.e2e
def test_startup_query_replies_apply_same_exclusions(
    recorder_factory, session, temp_dir
):
    replied = Event()

    def reply(query):
        query.reply(POSITION, keelson.enclose(b"from storage"))
        query.reply(LOG, keelson.enclose(b"excluded stored log"))
        query.reply(CONFIG, keelson.enclose(b"excluded stored configuration"))
        replied.set()

    with session.declare_queryable(f"{BOAT}/**", reply, complete=True):
        recorder = recorder_factory("--query", *EXCLUSIONS)
        recorder.start()
        assert replied.wait(5), "The recorder did not query the storage stand-in"
        time.sleep(0.5)
        recorder.stop()

    assert _recorded_payloads(temp_dir) == {POSITION: b"from storage"}
