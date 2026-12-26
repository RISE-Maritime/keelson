#!/usr/bin/env python3

"""
Command line utility tool for outputting geometrical information about a platform on a given interval
"""

# pylint: disable=duplicate-code
# pylint: disable=invalid-name

import sys
import time
import json
import logging
import argparse
import threading
from math import isfinite
from pathlib import Path

import zenoh
from squaternion import Quaternion
from jsonschema import validate, ValidationError
from keelson import construct_pubsub_key, construct_rpc_key, enclose
from keelson.payloads.Primitives_pb2 import (
    TimestampedFloat,
    TimestampedInt,
    TimestampedString,
)
from keelson.payloads.VesselOutline_pb2 import VesselOutline
from keelson.payloads.foxglove.FrameTransform_pb2 import FrameTransform
from keelson.payloads.foxglove.LocationFix_pb2 import LocationFix
from keelson.scaffolding import (
    setup_logging,
    add_common_arguments,
    create_zenoh_config,
    declare_source_liveliness,
    PubsubSubjectLivelinessManager,
    put,
    GracefulShutdown,
    make_configurable,
)

logger = logging.getLogger("platform-geometry")
HEADING_SUBJECT = "heading_true_north_deg"
OUTLINE_SUBJECT = "vessel_outline_m"

# Variance published for an axis whose accuracy the configuration does not state.
# (100 m)^2 -- wide enough that no consumer mistakes it for a survey.
_UNKNOWN_VARIANCE_M2 = 10000.0


def _find_schema_path() -> Path:
    """Resolve config-schema.json for both dev layout and Docker."""
    candidates = [
        Path(__file__).resolve().parent.parent / "config-schema.json",  # dev
        Path(__file__).resolve().parent / "config-schema.json",  # docker
    ]
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError("config-schema.json not found in any expected location")


_SCHEMA_PATH = _find_schema_path()
_SCHEMA = None

# Module-level mutable config protected by a lock (allows set_config from RPC callbacks)
_config: dict = {}
_config_lock = threading.Lock()

# The set of subjects this connector is configured to publish is
# reconfigurable at runtime via the `configurable/v1.set_config` RPC, so
# subject-level liveliness tokens are managed dynamically rather than
# declared once as a static list.
_subject_manager: PubsubSubjectLivelinessManager | None = None

# --entity-id, for the position warnings `set_config` logs. Set at start-up.
_entity_id: str = ""


def _position_covariance(
    accuracy_horizontal_m: float | None, accuracy_vertical_m: float | None
) -> tuple[list, int]:
    """ENU row-major 3x3 position covariance (m^2) plus its covariance type.

    Horizontal accuracy is drms = sqrt(sigma_E^2 + sigma_N^2), so an isotropic
    per-axis variance is drms^2 / 2. An unstated axis gets a deliberately large
    variance rather than 0: zero would claim perfect knowledge of the very thing
    that was not surveyed.
    """
    if accuracy_horizontal_m is None and accuracy_vertical_m is None:
        return [], LocationFix.UNKNOWN

    horizontal = (
        accuracy_horizontal_m**2 / 2.0
        if accuracy_horizontal_m is not None
        else _UNKNOWN_VARIANCE_M2
    )
    vertical = (
        accuracy_vertical_m**2
        if accuracy_vertical_m is not None
        else _UNKNOWN_VARIANCE_M2
    )
    return (
        [horizontal, 0.0, 0.0, 0.0, horizontal, 0.0, 0.0, 0.0, vertical],
        LocationFix.APPROXIMATED,
    )


def _transform_tree_roots(config: dict) -> list[str]:
    """Frames that are a parent in `frame_transforms` and never a child, in
    the order they first appear."""
    transforms = config.get("frame_transforms") or []
    children = {t["child_frame_id"] for t in transforms}
    roots: list[str] = []
    for transform in transforms:
        parent = transform["parent_frame_id"]
        if parent not in children and parent not in roots:
            roots.append(parent)
    return roots


def _position_frame_id(config: dict, entity_id: str) -> str:
    """The frame whose origin the surveyed position is at.

    The surveyed heading, when provided, describes the same frame.
    An explicit `position.frame_id` wins; otherwise the tree's root, when it
    has exactly one; otherwise the entity id.
    """
    if frame_id := (config.get("position") or {}).get("frame_id"):
        return frame_id
    roots = _transform_tree_roots(config)
    if len(roots) == 1:
        return roots[0]
    return entity_id


def _position_warnings(config: dict, entity_id: str) -> list[str]:
    """Configuration mistakes in `position` that validate against the schema
    but leave the platform wrongly placed. Reported, never refused."""
    position = config.get("position")
    if not position:
        return []
    warnings = []
    transforms = config.get("frame_transforms") or []
    frame_id = _position_frame_id(config, entity_id)
    frames = {t["parent_frame_id"] for t in transforms} | {
        t["child_frame_id"] for t in transforms
    }
    if transforms and frame_id not in frames:
        warnings.append(
            f"position.frame_id {frame_id!r} is not a frame in frame_transforms: "
            "consumers cannot attach the surveyed position or heading to the tree"
        )
    if config.get("platform_type") == "vessel":
        warnings.append(
            "position is configured on a vessel: a moving platform's location_fix "
            "comes from GNSS, and this static value will contradict it"
        )
    return warnings


def _log_position_warnings(config: dict, entity_id: str) -> None:
    for warning in _position_warnings(config, entity_id):
        logger.warning(warning)


def _pubsub_subjects_for_config(config: dict) -> set:
    """Compute the set of pubsub subjects this connector publishes for a
    given configuration. `configuration_json` is always published
    (unconditionally, by `make_configurable`); the rest mirror the
    conditionals in `run()`.
    """
    subjects = {"configuration_json"}
    if config.get("length_over_all_m"):
        subjects.add("length_over_all_m")
    if config.get("breadth_over_all_m"):
        subjects.add("breadth_over_all_m")
    if config.get("draught_max_m"):
        subjects.add("draught_max_m")
    if config.get("mmsi_number"):
        subjects.add("mmsi_number")
    if config.get("call_sign"):
        subjects.add("call_sign")
    if config.get("imo_number") is not None:
        subjects.add("imo_number")
    if config.get("frame_transforms"):
        subjects.add("frame_transform")
    if position := config.get("position"):
        subjects.add("location_fix")
        if position.get("heading_deg") is not None:
            subjects.add(HEADING_SUBJECT)
        if position.get("accuracy_horizontal_m") is not None:
            subjects.add("location_fix_accuracy_horizontal_m")
        if position.get("accuracy_vertical_m") is not None:
            subjects.add("location_fix_accuracy_vertical_m")
    if config.get("vessel_outlines"):
        subjects.add(OUTLINE_SUBJECT)
    return subjects


def _sync_subject_tokens(config: dict) -> None:
    """Reconcile subject-level liveliness tokens with `config`."""
    if _subject_manager is None:
        return
    desired = _pubsub_subjects_for_config(config)
    current = _subject_manager.subjects()
    for subject in desired - current:
        _subject_manager.add(subject)
    for subject in current - desired:
        _subject_manager.remove(subject)


# What a config without `platform_type` is: the schema's default.
DEFAULT_PLATFORM_TYPE = "vessel"


def calibration_warnings(config: dict) -> list:
    """`calibration.sensors[]` rows naming no frame in `frame_transforms`.

    Warned about, not refused: provenance for a frame that has since been
    renamed is still provenance, and a refusal would lose it."""
    frames = {t.get("child_frame_id") for t in config.get("frame_transforms") or []}
    sensors = (config.get("calibration") or {}).get("sensors") or []
    return [
        f"calibration: sensor {row.get('child_frame_id')!r} names no "
        "child_frame_id in frame_transforms"
        for row in sensors
        if row.get("child_frame_id") not in frames
    ]


def _warn_about_calibration(config: dict) -> None:
    for line in calibration_warnings(config):
        logger.warning(line)


def _load_schema() -> dict:
    global _SCHEMA
    if _SCHEMA is None:
        _SCHEMA = json.loads(_SCHEMA_PATH.read_text(encoding="UTF-8"))
    return _SCHEMA


def get_config() -> dict:
    """The running configuration, as served on configurable/v1 and published
    on configuration_json. It always carries `platform_type` (the schema's
    default when the file left it out), because that key is how a platform's
    document identifies itself among every other connector's configuration
    (keelson #191; keelson.scaffolding.list_platforms)."""
    with _config_lock:
        config = dict(_config)
    config.setdefault("platform_type", DEFAULT_PLATFORM_TYPE)
    return config


def _validate_config(config: dict) -> None:
    validate(config, _load_schema())
    heading = config.get("position", {}).get("heading_deg")
    # JSON's Python decoder accepts NaN, which schema range checks can miss.
    if heading is not None and not 0 <= heading < 360:
        raise ValidationError("position.heading_deg must be finite and in [0, 360)")
    for name, outline in config.get("vessel_outlines", {}).items():
        points = {tuple(point) for point in outline["coordinates_m"]}
        try:
            finite = all(isfinite(x) and isfinite(y) for x, y in points)
        except OverflowError:
            finite = False
        if not finite or len(points) < 3:
            raise ValidationError(
                f"vessel_outlines.{name}.coordinates_m needs at least three "
                "distinct finite points"
            )


def set_config(new_config: dict) -> None:
    _validate_config(new_config)
    with _config_lock:
        _config.clear()
        _config.update(new_config)
        _sync_subject_tokens(new_config)
    _log_position_warnings(new_config, _entity_id)
    logger.info("Configuration updated")
    _warn_about_calibration(new_config)


def run(session: zenoh.Session, args: argparse.Namespace):

    # Set up keys
    key_loa = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "length_over_all_m",
        args.source_id,
    )

    key_boa = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "breadth_over_all_m",
        args.source_id,
    )

    key_draught = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "draught_max_m",
        args.source_id,
    )

    key_frame_transform = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "frame_transform",
        args.source_id,
    )

    key_mmsi = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "mmsi_number",
        args.source_id,
    )

    key_call_sign = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "call_sign",
        args.source_id,
    )

    key_imo = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "imo_number",
        args.source_id,
    )

    key_location_fix = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "location_fix",
        args.source_id,
    )

    key_heading = construct_pubsub_key(
        args.realm, args.entity_id, HEADING_SUBJECT, args.source_id
    )

    key_accuracy_horizontal = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "location_fix_accuracy_horizontal_m",
        args.source_id,
    )

    key_accuracy_vertical = construct_pubsub_key(
        args.realm,
        args.entity_id,
        "location_fix_accuracy_vertical_m",
        args.source_id,
    )

    with GracefulShutdown() as shutdown:
        while not shutdown.is_requested():

            # Take a snapshot of the current config for this iteration
            with _config_lock:
                config = dict(_config)

            # Lets give all messages in this iteration the same timestamp
            timestamp = time.time_ns()

            if loa := config.get("length_over_all_m"):
                payload = TimestampedFloat()
                payload.timestamp.FromNanoseconds(timestamp)
                payload.value = loa

                logger.debug("Putting to %s", key_loa)
                put(
                    session,
                    key_loa,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

            if boa := config.get("breadth_over_all_m"):
                payload = TimestampedFloat()
                payload.timestamp.FromNanoseconds(timestamp)
                payload.value = boa

                logger.debug("Putting to %s", key_boa)
                put(
                    session,
                    key_boa,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

            for name, outline in config.get("vessel_outlines", {}).items():
                coordinates = outline["coordinates_m"]
                if coordinates[0] == coordinates[-1]:
                    coordinates = coordinates[:-1]
                payload = VesselOutline()
                payload.timestamp.FromNanoseconds(timestamp)
                for x, y in coordinates:
                    payload.points.add(x=x, y=y)
                key = construct_pubsub_key(
                    args.realm,
                    args.entity_id,
                    OUTLINE_SUBJECT,
                    f"{args.source_id}/{name}",
                )
                logger.debug("Putting to %s", key)
                put(
                    session,
                    key,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

            # Her configured maximum draught, on the vessel-attribute subject (not a route leg's limit).
            if draught := config.get("draught_max_m"):
                payload = TimestampedFloat()
                payload.timestamp.FromNanoseconds(timestamp)
                payload.value = draught

                logger.debug("Putting to %s", key_draught)
                put(
                    session,
                    key_draught,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

            if mmsi := config.get("mmsi_number"):
                payload = TimestampedInt()
                payload.timestamp.FromNanoseconds(timestamp)
                payload.value = mmsi

                logger.debug("Putting to %s", key_mmsi)
                put(
                    session,
                    key_mmsi,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

            if call_sign := config.get("call_sign"):
                payload = TimestampedString()
                payload.timestamp.FromNanoseconds(timestamp)
                payload.value = call_sign

                logger.debug("Putting to %s", key_call_sign)
                put(
                    session,
                    key_call_sign,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

            if (imo := config.get("imo_number")) is not None:
                payload = TimestampedInt()
                payload.timestamp.FromNanoseconds(timestamp)
                payload.value = imo

                logger.debug("Putting to %s", key_imo)
                put(
                    session,
                    key_imo,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

            for transform in config.get("frame_transforms", []):
                payload = FrameTransform()
                payload.timestamp.FromNanoseconds(timestamp)

                payload.parent_frame_id = transform["parent_frame_id"]
                payload.child_frame_id = transform["child_frame_id"]

                payload.translation.x = transform["translation_m"]["x"]
                payload.translation.y = transform["translation_m"]["y"]
                payload.translation.z = transform["translation_m"]["z"]

                q = Quaternion.from_euler(
                    transform["rotation_deg"]["roll"],
                    transform["rotation_deg"]["pitch"],
                    transform["rotation_deg"]["yaw"],
                    degrees=True,
                )

                payload.rotation.x = q.x
                payload.rotation.y = q.y
                payload.rotation.z = q.z
                payload.rotation.w = q.w

                logger.debug("Putting to %s", key_frame_transform)
                put(
                    session,
                    key_frame_transform,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

            # Publish the surveyed position and optional heading of the same
            # frame in this geometry batch.
            if position := config.get("position"):
                accuracy_h = position.get("accuracy_horizontal_m")
                accuracy_v = position.get("accuracy_vertical_m")

                payload = LocationFix()
                payload.timestamp.FromNanoseconds(timestamp)
                payload.frame_id = _position_frame_id(config, args.entity_id)
                payload.latitude = position["latitude_deg"]
                payload.longitude = position["longitude_deg"]
                payload.altitude = position.get("altitude_m", 0.0)
                covariance, covariance_type = _position_covariance(
                    accuracy_h, accuracy_v
                )
                payload.position_covariance.extend(covariance)
                payload.position_covariance_type = covariance_type

                logger.debug("Putting to %s", key_location_fix)
                put(
                    session,
                    key_location_fix,
                    enclose(payload.SerializeToString(), enclosed_at=timestamp),
                )

                if (heading := position.get("heading_deg")) is not None:
                    payload = TimestampedFloat()
                    payload.timestamp.FromNanoseconds(timestamp)
                    payload.value = heading
                    # A bearing just below 360 can round to 360 in the float32 field.
                    if payload.value == 360:
                        payload.value = 0

                    logger.debug("Putting to %s", key_heading)
                    put(
                        session,
                        key_heading,
                        enclose(payload.SerializeToString(), enclosed_at=timestamp),
                    )

                if accuracy_h is not None:
                    payload = TimestampedFloat()
                    payload.timestamp.FromNanoseconds(timestamp)
                    payload.value = accuracy_h

                    logger.debug("Putting to %s", key_accuracy_horizontal)
                    put(
                        session,
                        key_accuracy_horizontal,
                        enclose(payload.SerializeToString(), enclosed_at=timestamp),
                    )

                if accuracy_v is not None:
                    payload = TimestampedFloat()
                    payload.timestamp.FromNanoseconds(timestamp)
                    payload.value = accuracy_v

                    logger.debug("Putting to %s", key_accuracy_vertical)
                    put(
                        session,
                        key_accuracy_vertical,
                        enclose(payload.SerializeToString(), enclosed_at=timestamp),
                    )

            time.sleep(args.interval)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        prog="platform-geometry2keelson",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        description="Command line utility tool for outputting geometrical information about a platform on a given interval",
    )
    add_common_arguments(parser)

    parser.add_argument("-r", "--realm", type=str, required=True)
    parser.add_argument("-e", "--entity-id", type=str, required=True)
    parser.add_argument("-s", "--source-id", type=str, required=True)

    parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="A path to a JSON-encoded configuration file for this platform.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=10,
        help="Interval (second) at which the information will be put to zenoh.",
    )

    # Parse arguments and start doing our thing
    args = parser.parse_args()

    # Setup logger
    setup_logging(level=args.log_level)

    # Load and validate json config file
    try:
        initial_config = json.loads(args.config.read_text(encoding="UTF-8"))
        _validate_config(initial_config)
        _config.update(initial_config)
        _entity_id = args.entity_id
        _log_position_warnings(initial_config, _entity_id)
    except json.JSONDecodeError:
        logger.exception("The provided config file is not valid JSON!")
        sys.exit(1)
    except ValidationError:
        logger.exception(
            "The provided config file does not validate against the JSON schema!"
        )
        sys.exit(1)
    _warn_about_calibration(initial_config)

    # Construct session
    logger.info("Opening Zenoh session...")
    zconf = create_zenoh_config(
        mode=args.mode,
        connect=args.connect,
        listen=args.listen,
        zenoh_config=args.zenoh_config,
    )

    with zenoh.open(zconf) as session:
        with (
            declare_source_liveliness(
                session, args.realm, args.entity_id, args.source_id
            ),
            PubsubSubjectLivelinessManager(
                session, args.realm, args.entity_id, args.source_id
            ) as _subject_manager,
        ):
            _sync_subject_tokens(get_config())

            make_configurable(
                session=session,
                base_path=args.realm,
                entity_id=args.entity_id,
                responder_id=args.source_id,
                get_config_cb=get_config,
                set_config_cb=set_config,
            )

            # Log all active pub/sub keys and queryables
            _key_loa = construct_pubsub_key(
                args.realm, args.entity_id, "length_over_all_m", args.source_id
            )
            _key_boa = construct_pubsub_key(
                args.realm, args.entity_id, "breadth_over_all_m", args.source_id
            )
            _key_draught = construct_pubsub_key(
                args.realm, args.entity_id, "draught_max_m", args.source_id
            )
            _key_ft = construct_pubsub_key(
                args.realm, args.entity_id, "frame_transform", args.source_id
            )
            _key_mmsi = construct_pubsub_key(
                args.realm, args.entity_id, "mmsi_number", args.source_id
            )
            _key_cs = construct_pubsub_key(
                args.realm, args.entity_id, "call_sign", args.source_id
            )
            _key_imo = construct_pubsub_key(
                args.realm, args.entity_id, "imo_number", args.source_id
            )
            _key_fix = construct_pubsub_key(
                args.realm, args.entity_id, "location_fix", args.source_id
            )
            _key_heading = construct_pubsub_key(
                args.realm, args.entity_id, HEADING_SUBJECT, args.source_id
            )
            _key_acc_h = construct_pubsub_key(
                args.realm,
                args.entity_id,
                "location_fix_accuracy_horizontal_m",
                args.source_id,
            )
            _key_acc_v = construct_pubsub_key(
                args.realm,
                args.entity_id,
                "location_fix_accuracy_vertical_m",
                args.source_id,
            )
            _key_config = construct_pubsub_key(
                args.realm, args.entity_id, "configuration_json", args.source_id
            )
            _key_get_config = construct_rpc_key(
                args.realm,
                args.entity_id,
                "configurable",
                "v1",
                "get_config",
                args.source_id,
            )
            _key_set_config = construct_rpc_key(
                args.realm,
                args.entity_id,
                "configurable",
                "v1",
                "set_config",
                args.source_id,
            )
            logger.info("Publishing on:")
            logger.info("  [pub] %s", _key_loa)
            logger.info("  [pub] %s", _key_boa)
            logger.info("  [pub] %s", _key_ft)
            _cfg = get_config()
            if _cfg.get("draught_max_m"):
                logger.info("  [pub] %s", _key_draught)
            if _cfg.get("mmsi_number"):
                logger.info("  [pub] %s", _key_mmsi)
            if _cfg.get("call_sign"):
                logger.info("  [pub] %s", _key_cs)
            if _cfg.get("imo_number") is not None:
                logger.info("  [pub] %s", _key_imo)
            if _position := _cfg.get("position"):
                logger.info("  [pub] %s", _key_fix)
                if _position.get("heading_deg") is not None:
                    logger.info("  [pub] %s", _key_heading)
                if _position.get("accuracy_horizontal_m") is not None:
                    logger.info("  [pub] %s", _key_acc_h)
                if _position.get("accuracy_vertical_m") is not None:
                    logger.info("  [pub] %s", _key_acc_v)
            logger.info("  [pub] %s", _key_config)
            logger.info("Queryables:")
            logger.info("  [rpc] %s", _key_get_config)
            logger.info("  [rpc] %s", _key_set_config)

            # Publish initial configuration so late-joining subscribers get the current state
            _payload = TimestampedString()
            _payload.timestamp.FromNanoseconds(time.time_ns())
            _payload.value = json.dumps(get_config())
            put(session, _key_config, enclose(_payload.SerializeToString()))

            run(session, args)
