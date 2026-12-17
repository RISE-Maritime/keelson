"""Named static outlines through the platform connector's configuration and loop."""

import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from jsonschema import ValidationError

from keelson import uncover
from keelson.payloads.VesselOutline_pb2 import VesselOutline


pytestmark = pytest.mark.unit

WATERLINE = [[3, 0], [-4, 2], [-4, -2]]
MAX_OUTLINE = [[4, 0], [-5, 3], [-5, -3]]
OUTLINE_SUBJECT = "vessel_outline_m"


@pytest.fixture
def connector():
    script = Path(__file__).resolve().parents[1] / "bin/platform-geometry2keelson.py"
    loader = SourceFileLoader("platform_geometry_outlines", str(script))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_named_outlines_are_published_and_follow_set_config(connector, monkeypatch):
    session = MagicMock()
    args = SimpleNamespace(
        realm="rise", entity_id="my_vessel", source_id="platform/geometry", interval=10
    )
    manager = connector.PubsubSubjectLivelinessManager(
        session, args.realm, args.entity_id, args.source_id
    )
    monkeypatch.setattr(connector, "_subject_manager", manager)
    monkeypatch.setattr(connector, "put", put := MagicMock())
    shutdown = MagicMock()
    shutdown.__enter__.return_value = shutdown
    shutdown.is_requested.side_effect = [False, False, False, True]
    monkeypatch.setattr(connector, "GracefulShutdown", lambda: shutdown)

    config = {"name": "Test vessel", "ccrp_m": {"x": 1.5, "y": -0.5, "z": 0.0}}
    connector.set_config(config)
    assert OUTLINE_SUBJECT not in manager.subjects()

    def reload_config(_interval):
        if not put.call_count:
            connector.set_config(
                {
                    **config,
                    "vessel_outlines": {
                        "waterline": {"coordinates_m": WATERLINE},
                        "complex_max": {
                            "coordinates_m": MAX_OUTLINE + [MAX_OUTLINE[0]]
                        },
                    },
                }
            )
            assert OUTLINE_SUBJECT in manager.subjects()
        else:
            connector.set_config(config)
            assert OUTLINE_SUBJECT not in manager.subjects()

    monkeypatch.setattr(
        connector,
        "time",
        SimpleNamespace(time_ns=lambda: 1_700_000_000_000_000_000, sleep=reload_config),
    )
    connector.run(session, args)

    # Announce the producer once, and publish each outline on its own key.
    tokens = session.liveliness.return_value.declare_token
    outline_tokens = [
        call for call in tokens.call_args_list if OUTLINE_SUBJECT in str(call.args[0])
    ]
    assert [str(call.args[0]) for call in outline_tokens] == [
        "rise/@v0/my_vessel/pubsub/vessel_outline_m/platform/geometry"
    ]
    assert tokens.return_value.undeclare.call_count == 1
    # The stored configuration: get_config may add defaults to what it serves.
    assert connector._config == config

    expected = {"waterline": WATERLINE, "complex_max": MAX_OUTLINE}
    assert put.call_count == len(expected)
    for call in put.call_args_list:
        _, key, envelope = call.args
        producer, outline_name = key.rsplit("/", 1)
        assert (
            producer == "rise/@v0/my_vessel/pubsub/vessel_outline_m/platform/geometry"
        )
        payload = VesselOutline.FromString(uncover(envelope)[2])
        assert [[p.x, p.y] for p in payload.points] == expected.pop(outline_name)
        assert payload.timestamp.ToNanoseconds() == 1_700_000_000_000_000_000
    assert not expected


@pytest.mark.parametrize(
    "name, points",
    [
        ("", WATERLINE),
        ("water/line", WATERLINE),
        ("*", WATERLINE),
        ("@v0", WATERLINE),
        ("waterline\n", WATERLINE),
        ("waterline", [[3, 0], [-4, 2], [3, 0]]),
        ("waterline", [[3, 0], [-4, 2], [-4, float("nan")]]),
        ("waterline", [[3, 0], [-4, 2], [-4, float("inf")]]),
        ("waterline", [[3, 0], [-4, 2], [-4, 10**400]]),
    ],
)
def test_invalid_outline_is_rejected_before_it_replaces_configuration(
    connector, name, points
):
    previous = {"name": "Valid vessel"}
    connector.set_config(previous)
    # As served, not as passed in: get_config may add defaults to what it serves.
    served = connector.get_config()
    with pytest.raises(ValidationError):
        connector.set_config(
            {**previous, "vessel_outlines": {name: {"coordinates_m": points}}}
        )
    assert connector.get_config() == served
