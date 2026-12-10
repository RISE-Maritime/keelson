"""
End-to-end tests for the Platform connector.

Tests the platform-geometry static geometry publishing functionality.
"""

import json
import time
from pathlib import Path

import pytest
from keelson.payloads.Primitives_pb2 import TimestampedFloat
from keelson.payloads.VesselOutline_pb2 import VesselOutline
from mcap.reader import make_reader


@pytest.mark.e2e
def test_platform_geometry_runs_with_valid_config(
    connector_process_factory, temp_dir: Path
):
    """Test that platform-geometry runs successfully with a valid config."""
    config = {
        "name": "Test Vessel",
        "length_over_all_m": 25.0,
        "breadth_over_all_m": 8.0,
        "frame_transforms": [
            {
                "parent_frame_id": "vessel",
                "child_frame_id": "radar",
                "translation_m": {"x": 5.0, "y": 0.0, "z": 10.0},
                "rotation_deg": {"roll": 0.0, "pitch": 0.0, "yaw": 0.0},
            }
        ],
    }

    config_path = temp_dir / "platform.json"
    config_path.write_text(json.dumps(config))

    platform = connector_process_factory(
        "platform",
        "platform-geometry",
        [
            "--realm",
            "test-realm",
            "--entity-id",
            "test-vessel",
            "--source-id",
            "geometry",
            "--config",
            str(config_path),
            "--interval",
            "1",
        ],
    )
    platform.start()
    time.sleep(2)

    assert platform.is_running(), "platform-geometry should be running"
    platform.stop()


@pytest.mark.e2e
def test_platform_geometry_data_recorded(
    connector_process_factory, temp_dir: Path, zenoh_endpoints
):
    """Test that platform-geometry data can be recorded by mcap-record."""
    output_dir = temp_dir / "mcap_output"
    output_dir.mkdir()

    config = {
        "name": "Test Vessel",
        "length_over_all_m": 25.0,
        "breadth_over_all_m": 8.0,
    }

    config_path = temp_dir / "platform.json"
    config_path.write_text(json.dumps(config))

    recorder = connector_process_factory(
        "mcap",
        "mcap-record",
        [
            "--key",
            "test-realm/@v0/**",
            "--output-folder",
            str(output_dir),
            "--mode",
            "peer",
            "--listen",
            zenoh_endpoints["listen"],
        ],
    )
    recorder.start()
    time.sleep(1)

    platform = connector_process_factory(
        "platform",
        "platform-geometry",
        [
            "--realm",
            "test-realm",
            "--entity-id",
            "test-vessel",
            "--source-id",
            "geometry",
            "--config",
            str(config_path),
            "--interval",
            "1",
            "--connect",
            zenoh_endpoints["connect"],
        ],
    )
    platform.start()
    time.sleep(3)

    platform.stop()
    recorder.stop()

    mcap_files = list(output_dir.glob("*.mcap"))
    assert len(mcap_files) == 1, "Should have recorded an MCAP file"

    file_size = mcap_files[0].stat().st_size
    assert file_size > 500, "MCAP file should contain platform data"


@pytest.mark.e2e
def test_platform_geometry_publishes_correct_topic(
    connector_process_factory, temp_dir: Path, zenoh_endpoints
):
    """Test that platform-geometry publishes to the correct keelson topic format."""
    output_dir = temp_dir / "mcap_output"
    output_dir.mkdir()

    config = {
        "name": "Test Vessel",
        "length_over_all_m": 25.0,
        "breadth_over_all_m": 8.0,
        "draught_max_m": 3.2,
        "vessel_outlines": {
            "waterline": {"coordinates_m": [[12, 0], [-9, 3], [-9, -3]]},
            "complex_max": {"coordinates_m": [[13, 0], [-9, 4], [-9, -4], [13, 0]]},
        },
    }

    config_path = temp_dir / "platform.json"
    config_path.write_text(json.dumps(config))

    recorder = connector_process_factory(
        "mcap",
        "mcap-record",
        [
            "--key",
            "test-realm/@v0/**",
            "--output-folder",
            str(output_dir),
            "--mode",
            "peer",
            "--listen",
            zenoh_endpoints["listen"],
        ],
    )
    recorder.start()
    time.sleep(1)

    platform = connector_process_factory(
        "platform",
        "platform-geometry",
        [
            "--realm",
            "test-realm",
            "--entity-id",
            "test-vessel",
            "--source-id",
            "geometry",
            "--config",
            str(config_path),
            "--interval",
            "1",
            "--connect",
            zenoh_endpoints["connect"],
        ],
    )
    platform.start()
    time.sleep(3)

    platform.stop()
    recorder.stop()

    mcap_files = list(output_dir.glob("*.mcap"))
    assert len(mcap_files) == 1

    with open(mcap_files[0], "rb") as f:
        reader = make_reader(f)
        summary = reader.get_summary()
        assert summary is not None

        topics = [ch.topic for ch in summary.channels.values()]
        assert len(topics) > 0, "Should have recorded topics"

        entity_topics = [t for t in topics if "test-vessel" in t]
        assert len(entity_topics) > 0, "Topic should contain entity-id"

        draught_topic = "test-realm/@v0/test-vessel/pubsub/draught_max_m/geometry"
        assert draught_topic in topics
        draughts = [
            message.data
            for _schema, channel, message in reader.iter_messages(
                topics=[draught_topic]
            )
        ]
        assert draughts, "draught_max_m should have been published"
        # The recorder stores the payload, unwrapped from its envelope.
        assert TimestampedFloat.FromString(draughts[0]).value == pytest.approx(3.2)

        outline_prefix = "test-realm/@v0/test-vessel/pubsub/vessel_outline_m/geometry"
        for name, points in {
            "waterline": [(12, 0), (-9, 3), (-9, -3)],
            "complex_max": [(13, 0), (-9, 4), (-9, -4)],
        }.items():
            topic = f"{outline_prefix}/{name}"
            assert topic in topics
            _, _, message = next(reader.iter_messages(topics=[topic]))
            outline = VesselOutline.FromString(message.data)
            assert [(p.x, p.y) for p in outline.points] == points


@pytest.mark.e2e
def test_platform_geometry_multiple_frames(
    connector_process_factory, temp_dir: Path, zenoh_endpoints
):
    """Test that platform-geometry publishes data for multiple frame transforms."""
    output_dir = temp_dir / "mcap_output"
    output_dir.mkdir()

    config = {
        "name": "Test Vessel",
        "length_over_all_m": 25.0,
        "breadth_over_all_m": 8.0,
        "frame_transforms": [
            {
                "parent_frame_id": "vessel",
                "child_frame_id": "radar",
                "translation_m": {"x": 5.0, "y": 0.0, "z": 10.0},
                "rotation_deg": {"roll": 0.0, "pitch": 0.0, "yaw": 0.0},
            },
            {
                "parent_frame_id": "vessel",
                "child_frame_id": "camera_bow",
                "translation_m": {"x": 10.0, "y": 0.0, "z": 5.0},
                "rotation_deg": {"roll": 0.0, "pitch": 0.0, "yaw": 0.0},
            },
            {
                "parent_frame_id": "vessel",
                "child_frame_id": "camera_stern",
                "translation_m": {"x": -5.0, "y": 0.0, "z": 5.0},
                "rotation_deg": {"roll": 0.0, "pitch": 0.0, "yaw": 3.14159},
            },
        ],
    }

    config_path = temp_dir / "platform.json"
    config_path.write_text(json.dumps(config))

    recorder = connector_process_factory(
        "mcap",
        "mcap-record",
        [
            "--key",
            "test-realm/@v0/**",
            "--output-folder",
            str(output_dir),
            "--mode",
            "peer",
            "--listen",
            zenoh_endpoints["listen"],
        ],
    )
    recorder.start()
    time.sleep(1)

    platform = connector_process_factory(
        "platform",
        "platform-geometry",
        [
            "--realm",
            "test-realm",
            "--entity-id",
            "test-vessel",
            "--source-id",
            "geometry",
            "--config",
            str(config_path),
            "--interval",
            "1",
            "--connect",
            zenoh_endpoints["connect"],
        ],
    )
    platform.start()
    time.sleep(3)

    platform.stop()
    recorder.stop()

    mcap_files = list(output_dir.glob("*.mcap"))
    assert len(mcap_files) == 1

    file_size = mcap_files[0].stat().st_size
    assert file_size > 500, "MCAP file should contain platform geometry data"
