#!/usr/bin/env python3

import os
import re
import sys
import time
import atexit
import signal
import logging
import pathlib
import argparse
import shutil
from queue import Queue, Empty
from threading import Thread, Event, Lock
from typing import Dict, Optional, Tuple
from dataclasses import dataclass, field
from contextlib import contextmanager
from collections import Counter

import zenoh
from google.protobuf.message import DecodeError
from mcap.writer import Writer
from mcap.well_known import MessageEncoding, SchemaEncoding

import keelson
from keelson.scaffolding import (
    GracefulShutdown,
    add_common_arguments,
    check_queue_backpressure,
    create_zenoh_config,
    setup_logging,
    suppress_exception,
)

logger = logging.getLogger("mcap-record")

MAIN_LOOP_SLEEP_TIME = 0.5
FREQUENCY_DISPLAY_INTERVAL = 10.0

# Safeguards
SAFEGUARD_CHECK_INTERVAL = 5.0
MIN_FREE_DISK_PERCENT = 10.0
CPU_RESERVE_CORES = 1.0
CPU_OVERLOAD_GRACE_PERIOD = 15.0
RECORDER_NICE_INCREMENT = 10

# How long after the subscribers are declared a recording that has received
# nothing at all says so. A recorder that writes an empty file without a word
# is the failure this exists for.
DEFAULT_WARN_IF_SILENT_S = 10.0


def key_expression_warnings(keys) -> Tuple[list, list]:
    """What is wrong with the `-k` expressions, before anything is recorded.

    Returns (warnings, hints). Every keelson key carries the verbatim chunk
    `@v0`, and zenoh wildcards never match a chunk that starts with `@` — so
    an expression without a literal `@v0` chunk matches no keelson key at all.
    That is a warning, with the likely intended expression. The same rule hides
    `@target`-extended keys from `pubsub/**`; recording no targets may be the
    intent, so that is only a hint, and only when no expression names them.
    """
    warnings, hints = [], []
    for key in keys:
        chunks = key.split("/")
        if "@v0" not in chunks:
            if chunks[1:2] == ["v0"]:
                # Legacy keys use {realm}/v0/..., with one chunk for the realm.
                suggestion = "/".join([chunks[0], "@v0", *chunks[2:]])
            elif len(chunks) == 1 or chunks[0] == "**":
                suggestion = f"{chunks[0]}/@v0/**"
            else:
                suggestion = "/".join([chunks[0], "@v0", *chunks[1:]])
            warnings.append(
                f"key expression '{key}' contains no '@v0' chunk; zenoh wildcards never "
                "match a chunk starting with '@', so it matches no keelson key and nothing "
                f"will be recorded from it — did you mean '{suggestion}'?"
            )
    if not any("@target" in key.split("/") for key in keys):
        hints.append(
            "no key expression names '@target': observations of other entities "
            "(e.g. AIS targets) are not recorded; add a '.../**/@target/**' expression "
            "to include them"
        )
    return warnings, hints


def silence_warning(keys, seconds: float) -> str:
    """What a recording that has received nothing for `seconds` says."""
    return (
        f"no sample received in {seconds:g}s on {', '.join(keys)}; the recording is "
        "empty so far. Check that every key expression contains '@v0' literally, that "
        "--mode is 'client' when the router is another process's embedded session, and "
        "that --connect names the bus"
    )


@dataclass
class SchemaDefinition:
    """Stores schema definition data that survives rotation."""

    name: str
    encoding: str
    data: bytes


@dataclass
class ChannelDefinition:
    """Stores channel definition data that survives rotation."""

    topic: str
    message_encoding: str
    schema_subject: str


def parse_size(size_str: str) -> Optional[int]:
    """Parse a size string like '1GB', '500MB', '100KB' to bytes."""
    if size_str is None:
        return None

    size_str = size_str.strip().upper()
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([KMGT]?B?)$", size_str)
    if not match:
        raise ValueError(
            f"Invalid size format: {size_str}. "
            "Use formats like '1GB', '500MB', '100KB'"
        )

    value = float(match.group(1))
    unit = match.group(2)

    multipliers = {
        "": 1,
        "B": 1,
        "K": 1024,
        "KB": 1024,
        "M": 1024**2,
        "MB": 1024**2,
        "G": 1024**3,
        "GB": 1024**3,
        "T": 1024**4,
        "TB": 1024**4,
    }

    return int(value * multipliers.get(unit, 1))


def _nearest_existing_path(path: pathlib.Path) -> pathlib.Path:
    """
    Return the nearest existing parent of `path`.
    Useful when checking a path that may not exist yet.
    """
    path = path.resolve()
    current = path

    while not current.exists():
        if current.parent == current:
            raise FileNotFoundError(f"Could not find an existing parent for: {path}")
        current = current.parent

    return current


def get_disk_free_percent(path: pathlib.Path) -> Tuple[float, int, int]:
    """
    Return (free_percent, free_bytes, total_bytes) for the filesystem containing `path`.
    """
    check_path = _nearest_existing_path(path)
    usage = shutil.disk_usage(check_path)
    if usage.total == 0:
        raise ValueError(
            f"Filesystem at {check_path} reports total size of 0 bytes "
            "(degenerate/virtual filesystem)."
        )
    free_percent = (usage.free / usage.total) * 100.0
    return free_percent, usage.free, usage.total


def get_cpu_safeguard_status(
    reserve_cores: float = CPU_RESERVE_CORES,
) -> Optional[dict]:
    """
    Return CPU safeguard status based on 1-minute system load average.

    On Linux/Unix, load average approximates runnable demand. If load1 exceeds
    (logical_cpus - reserve_cores), the machine is considered overloaded.

    Returns None on platforms without os.getloadavg().
    """
    if not hasattr(os, "getloadavg"):
        return None

    cpu_count = max(1, os.cpu_count() or 1)
    reserve_cores = max(0.0, reserve_cores)
    allowed_load = max(0.1, cpu_count - reserve_cores)

    load1, load5, load15 = os.getloadavg()
    return {
        "cpu_count": cpu_count,
        "allowed_load": allowed_load,
        "load1": load1,
        "load5": load5,
        "load15": load15,
        "overloaded": load1 >= allowed_load,
    }


def apply_polite_cpu_priority() -> None:
    """
    Best-effort reduction of this process priority so other services
    (e.g. sshd) get a better chance to run under CPU pressure.
    """
    try:
        os.nice(RECORDER_NICE_INCREMENT)
        logger.info(
            "Applied CPU niceness adjustment: +%d",
            RECORDER_NICE_INCREMENT,
        )
    except AttributeError:
        logger.debug("os.nice() not available on this platform")
    except OSError as exc:
        logger.warning("Failed to adjust process niceness: %s", exc)


@dataclass
class MCAPRotatingWriter:
    """
    MCAP writer with logrotate-compatible rotation support.

    Preserves schema and channel definitions across file rotations,
    re-registering them with new IDs for each new file.
    """

    output_folder: pathlib.Path
    file_pattern: str
    rotate_when: Optional[str] = None
    rotate_interval: int = 1
    max_size_bytes: Optional[int] = None
    rotate_requested: Optional[Event] = None

    schema_defs: Dict[str, SchemaDefinition] = field(default_factory=dict)
    channel_defs: Dict[str, ChannelDefinition] = field(default_factory=dict)

    _writer: Optional[Writer] = field(default=None, init=False, repr=False)
    _file_handle: Optional[object] = field(default=None, init=False, repr=False)
    _current_path: Optional[pathlib.Path] = field(default=None, init=False, repr=False)
    _schema_ids: Dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _channel_ids: Dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _bytes_written: int = field(default=0, init=False, repr=False)
    _rollover_at: Optional[float] = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.rotate_when:
            self._compute_next_rollover()

    def _compute_next_rollover(self) -> None:
        if not self.rotate_when:
            return

        current_time = time.time()
        when_upper = self.rotate_when.upper()

        if when_upper == "S":
            interval_seconds = 1
        elif when_upper == "M":
            interval_seconds = 60
        elif when_upper == "H":
            interval_seconds = 60 * 60
        elif when_upper in ("D", "MIDNIGHT"):
            interval_seconds = 60 * 60 * 24
        elif when_upper.startswith("W"):
            interval_seconds = 60 * 60 * 24 * 7
        else:
            interval_seconds = 60 * 60

        self._rollover_at = current_time + (interval_seconds * self.rotate_interval)

        logger.debug(
            "Next time-based rollover scheduled for: %s",
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._rollover_at)),
        )

    def _generate_filename(self) -> pathlib.Path:
        """Generate a new filename based on the pattern."""
        from datetime import datetime

        filename = datetime.now().strftime(self.file_pattern)
        return (self.output_folder / filename).with_suffix(".mcap")

    def open(self) -> None:
        """Open a new MCAP file and re-register all schemas/channels."""
        self._current_path = self._generate_filename()
        logger.info("Opening new MCAP file: %s", self._current_path)

        self._file_handle = self._current_path.open("wb")
        self._writer = Writer(self._file_handle)
        self._writer.start()

        self._schema_ids.clear()
        self._channel_ids.clear()
        self._bytes_written = 0

        for subject, schema_def in self.schema_defs.items():
            self._schema_ids[subject] = self._writer.register_schema(
                name=schema_def.name,
                encoding=schema_def.encoding,
                data=schema_def.data,
            )
            logger.debug(
                "Re-registered schema %s with id %s",
                subject,
                self._schema_ids[subject],
            )

        for key, channel_def in self.channel_defs.items():
            schema_id = self._schema_ids[channel_def.schema_subject]
            self._channel_ids[key] = self._writer.register_channel(
                topic=channel_def.topic,
                message_encoding=channel_def.message_encoding,
                schema_id=schema_id,
            )
            logger.debug(
                "Re-registered channel %s with id %s",
                key,
                self._channel_ids[key],
            )

        logger.info(
            "MCAP writer initialized with %d schemas and %d channels",
            len(self._schema_ids),
            len(self._channel_ids),
        )

    def close(self) -> None:
        """Properly finalize and close the current MCAP file."""
        if self._writer:
            self._writer.finish()
            logger.info("MCAP writer finished")
        if self._file_handle:
            self._file_handle.close()
            logger.info("Closed MCAP file: %s", self._current_path)
        self._writer = None
        self._file_handle = None

    def rotate(self) -> None:
        """Close current file and open a new one, preserving all definitions."""
        logger.info("Rotating MCAP file...")
        start_time = time.monotonic()

        self.close()
        if self.rotate_when:
            self._compute_next_rollover()
        self.open()

        elapsed_ms = (time.monotonic() - start_time) * 1000
        logger.info("Rotation completed in %.1f ms", elapsed_ms)

    def should_rotate(self) -> bool:
        """Check if rotation should occur based on time, size, or signal."""
        if self.rotate_requested and self.rotate_requested.is_set():
            self.rotate_requested.clear()
            logger.info("Rotation triggered by SIGHUP signal")
            return True

        if self._rollover_at and time.time() >= self._rollover_at:
            logger.info("Rotation triggered by time threshold")
            return True

        if self.max_size_bytes and self._bytes_written >= self.max_size_bytes:
            logger.info(
                "Rotation triggered by size threshold (%d bytes >= %d)",
                self._bytes_written,
                self.max_size_bytes,
            )
            return True

        return False

    def ensure_schema(
        self,
        subject: str,
        name: str,
        encoding: str,
        data: bytes,
    ) -> int:
        """
        Ensure a schema is registered, storing its definition for future rotations.

        Returns the schema ID for the current file.
        """
        if subject not in self.schema_defs:
            self.schema_defs[subject] = SchemaDefinition(
                name=name,
                encoding=encoding,
                data=data,
            )
            self._schema_ids[subject] = self._writer.register_schema(
                name=name,
                encoding=encoding,
                data=data,
            )
            logger.debug(
                "Registered new schema %s with id %s",
                subject,
                self._schema_ids[subject],
            )

        return self._schema_ids[subject]

    def ensure_channel(
        self,
        key: str,
        topic: str,
        message_encoding: str,
        schema_subject: str,
    ) -> int:
        """
        Ensure a channel is registered, storing its definition for future rotations.

        Returns the channel ID for the current file.
        """
        if key not in self.channel_defs:
            self.channel_defs[key] = ChannelDefinition(
                topic=topic,
                message_encoding=message_encoding,
                schema_subject=schema_subject,
            )
            schema_id = self._schema_ids[schema_subject]
            self._channel_ids[key] = self._writer.register_channel(
                topic=topic,
                message_encoding=message_encoding,
                schema_id=schema_id,
            )
            logger.debug(
                "Registered new channel %s with id %s",
                key,
                self._channel_ids[key],
            )

        return self._channel_ids[key]

    def write_message(
        self,
        channel_id: int,
        log_time: int,
        publish_time: int,
        data: bytes,
    ) -> None:
        """Write a message to the current MCAP file."""
        logger.debug(
            "Writing to file: channel_id=%s, log_time=%s, publish_time=%s",
            channel_id,
            log_time,
            publish_time,
        )
        self._writer.add_message(
            channel_id=channel_id,
            log_time=log_time,
            publish_time=publish_time,
            data=data,
        )
        self._bytes_written += len(data) + 24


class _TimestampMonitor:
    """Says when a sample's timestamps look wrong. Never changes what is written.

    Two checks, each rate-limited so a persistent condition logs once per interval rather than
    once per sample (#168):

    - Clock skew: the envelope's enclosed_at differs from when the sample arrived here by more
      than max_skew_s. A publisher with a broken or unsynchronised clock, or one deliberately on
      simulated or replayed time (#330, #356), whose enclosed_at is then not wall-clock time.
    - Recorder lag: the sample waited in the queue longer than max_lag_s before it was written.
      log_time is still the arrival time, but the recorder is falling behind and nearing the
      backpressure abort.

    A threshold of 0 disables that check.
    """

    def __init__(
        self,
        max_skew_s: float,
        max_lag_s: float,
        warn_interval_s: float = 60.0,
        clock=time.monotonic,
    ) -> None:
        self.max_skew_ns = int(max_skew_s * 1e9)
        self.max_lag_ns = int(max_lag_s * 1e9)
        self.warn_interval_s = warn_interval_s
        self._clock = clock
        self._last_skew_warning: Dict[str, float] = {}
        self._last_unset_warning: Dict[str, float] = {}
        self._last_lag_warning: Optional[float] = None
        self.skewed: Counter = Counter()
        self.worst_skew_ns: Dict[str, int] = {}
        self.unset: Counter = Counter()
        self.lagged = 0
        self.worst_lag_ns = 0

    def _due(self, last: Optional[float]) -> bool:
        return last is None or (self._clock() - last) >= self.warn_interval_s

    def observe(
        self,
        key: str,
        arrival_ns: int,
        enclosed_at_ns: int,
        drain_ns: int,
        queue_size: int = 0,
    ) -> None:
        if self.max_skew_ns > 0:
            if enclosed_at_ns <= 0:
                self.unset[key] += 1
                if self._due(self._last_unset_warning.get(key)):
                    self._last_unset_warning[key] = self._clock()
                    logger.warning(
                        "Key %s: envelope has no enclosed_at; publish_time is recorded as 0",
                        key,
                    )
            else:
                skew = arrival_ns - enclosed_at_ns
                if abs(skew) > self.max_skew_ns:
                    self.skewed[key] += 1
                    if abs(skew) > abs(self.worst_skew_ns.get(key, 0)):
                        self.worst_skew_ns[key] = skew
                    if self._due(self._last_skew_warning.get(key)):
                        self._last_skew_warning[key] = self._clock()
                        logger.warning(
                            "Key %s: enclosed_at is %.3f s %s this recorder's clock "
                            "(threshold %.3f s, --max-clock-skew-s). The publisher's clock is "
                            "off, or it publishes on simulated or replayed time.",
                            key,
                            abs(skew) / 1e9,
                            "behind" if skew > 0 else "ahead of",
                            self.max_skew_ns / 1e9,
                        )

        if self.max_lag_ns > 0:
            lag = drain_ns - arrival_ns
            if lag > self.max_lag_ns:
                self.lagged += 1
                self.worst_lag_ns = max(self.worst_lag_ns, lag)
                if self._due(self._last_lag_warning):
                    self._last_lag_warning = self._clock()
                    logger.warning(
                        "Recorder is %.3f s behind arrival (threshold %.3f s, "
                        "--max-queue-lag-s), queue size %d. log_time is still the arrival "
                        "time, but the recorder is not keeping up.",
                        lag / 1e9,
                        self.max_lag_ns / 1e9,
                        queue_size,
                    )

    def summary(self, top: int = 5) -> list:
        """Lines for the shutdown log; empty when nothing tripped."""
        lines = []
        if self.skewed:
            worst = sorted(
                self.worst_skew_ns.items(), key=lambda kv: abs(kv[1]), reverse=True
            )[:top]
            lines.append(
                f"{len(self.skewed)} key(s) had enclosed_at more than "
                f"{self.max_skew_ns / 1e9:.3f} s from arrival; worst: "
                + ", ".join(f"{k} ({v / 1e9:+.3f} s)" for k, v in worst)
            )
        if self.unset:
            lines.append(
                f"{len(self.unset)} key(s) had envelopes with no enclosed_at: "
                + ", ".join(sorted(self.unset)[:top])
            )
        if self.lagged:
            lines.append(
                f"{self.lagged} sample(s) waited more than {self.max_lag_ns / 1e9:.3f} s "
                f"before being written; worst {self.worst_lag_ns / 1e9:.3f} s"
            )
        return lines


def _enqueue_with_arrival(queue: Queue):
    """A zenoh callback that stamps the arrival time before queueing.

    log_time must be when the sample reached the recorder. Stamping it later, when the recorder
    thread drains the queue, shifts every log_time late by however far the queue has backed up,
    which under CPU load is seconds (#168).
    """

    def _callback(sample) -> None:
        queue.put((time.time_ns(), sample))

    return _callback


def _process_sample(
    writer: "MCAPRotatingWriter",
    arrival_ns: int,
    sample: zenoh.Sample,
    monitor: Optional[_TimestampMonitor] = None,
    message_counter: Optional[Counter] = None,
    queue_size: int = 0,
) -> None:
    key = str(sample.key_expr)
    logger.debug("Received sample on key: %s", key)

    if message_counter is not None:
        message_counter[key] += 1

    try:
        # uncover()'s own received_at is "now", i.e. drain time; arrival_ns is the real one.
        _, enclosed_at, payload = keelson.uncover(sample.payload.to_bytes())
    except DecodeError:
        logger.exception(
            "Key %s did not contain a valid keelson.Envelope: %s",
            key,
            sample.payload.to_bytes(),
        )
        return

    if monitor is not None:
        monitor.observe(key, arrival_ns, enclosed_at, time.time_ns(), queue_size)

    if key in writer.channel_defs:
        logger.debug("Key %s is already known!", key)
        channel_id = writer._channel_ids[key]
        writer.write_message(channel_id, arrival_ns, enclosed_at, payload)
        return

    try:
        subject = keelson.get_subject_from_pubsub_key(key)
    except ValueError:
        logger.exception(
            "Received key did not match the expected format: %s",
            key,
        )
        return

    logger.info("Unseen key %s, adding to file", key)

    if subject not in writer.schema_defs:
        logger.debug("Subject %s not seen before", subject)

        if keelson.is_subject_well_known(subject):
            logger.info("Subject %s is well-known!", subject)
            keelson_schema = keelson.get_subject_schema(subject)
            file_descriptor_set = (
                keelson.get_protobuf_file_descriptor_set_from_type_name(keelson_schema)
            )
            writer.ensure_schema(
                subject=subject,
                name=keelson_schema,
                encoding=SchemaEncoding.Protobuf,
                data=file_descriptor_set.SerializeToString(),
            )
        else:
            logger.info("Unknown subject, storing without schema...")
            writer.ensure_schema(
                subject=subject,
                name=subject,
                encoding=SchemaEncoding.SelfDescribing,
                data=b"",
            )

    logger.debug(
        "Registering a channel (%s) with subject=%s",
        key,
        subject,
    )

    channel_id = writer.ensure_channel(
        key=key,
        topic=key,
        message_encoding=MessageEncoding.Protobuf,
        schema_subject=subject,
    )

    logger.debug("...and writing the actual message to file!")
    writer.write_message(channel_id, arrival_ns, enclosed_at, payload)


def _parse_exclusion(value: str) -> zenoh.KeyExpr:
    try:
        return zenoh.KeyExpr(value)
    except zenoh.ZError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid Zenoh key expression {value!r}: {exc}"
        ) from exc


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="keelson2mcap",
        description="A pure python mcap recorder for keelson",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    add_common_arguments(parser)

    parser.add_argument(
        "-k",
        "--key",
        type=str,
        action="append",
        required=True,
        help="Key expressions to subscribe to from the Zenoh session",
    )
    parser.add_argument(
        "-x",
        "--exclude-key",
        action="append",
        type=_parse_exclusion,
        default=[],
        help="Zenoh key expression to exclude from recording. Repeat for multiple exclusions.",
    )

    parser.add_argument(
        "--output-folder",
        type=pathlib.Path,
        required=True,
        help="Folder path where recordings will be stored.",
    )

    parser.add_argument(
        "--file-name",
        type=str,
        default="%Y-%m-%d_%H%M%S",
        help=(
            "File name of recording, will be given suffix '.mcap'. "
            "Format codes supported by `strftime` can be used to include "
            "information about date and time of the recording."
        ),
    )

    parser.add_argument(
        "--query",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Query router storage for keys before subscribing to them",
    )

    parser.add_argument(
        "--show-frequencies",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Display average receive frequencies periodically",
    )

    def _parse_pair(arg: str) -> Tuple[pathlib.Path, Optional[pathlib.Path]]:
        path_to_subject_yaml, path_to_proto_types = arg.split(",", 1)
        return pathlib.Path(path_to_subject_yaml), (
            pathlib.Path(path_to_proto_types) if path_to_proto_types else None
        )

    parser.add_argument(
        "--extra-subjects-types",
        type=_parse_pair,
        action="append",
        help=(
            "Add additional well-known subjects and protobuf types as "
            "--extra-subjects-types=path/to/subjects.yaml,"
            "path_to_protobuf_file_descriptor_set.bin"
        ),
    )

    parser.add_argument(
        "--rotate-when",
        type=str,
        choices=[
            "S",
            "M",
            "H",
            "D",
            "midnight",
            "W0",
            "W1",
            "W2",
            "W3",
            "W4",
            "W5",
            "W6",
        ],
        default=None,
        help=(
            "Time-based rotation interval: S=seconds, M=minutes, H=hours, D=days, "
            "midnight=at midnight, W0-W6=weekly on day 0-6 (Monday=0). "
            "Use with --rotate-interval for multiplier."
        ),
    )

    parser.add_argument(
        "--rotate-interval",
        type=int,
        default=1,
        help=(
            "Multiplier for --rotate-when "
            "(e.g., --rotate-when=H --rotate-interval=2 rotates every 2 hours)"
        ),
    )

    parser.add_argument(
        "--rotate-size",
        type=str,
        default=None,
        help=(
            "Size-based rotation threshold "
            "(e.g., '1GB', '500MB', '100KB'). Rotates when file exceeds this size."
        ),
    )

    parser.add_argument(
        "--pid-file",
        type=pathlib.Path,
        default=None,
        help="Write PID to this file for logrotate scripts to send SIGHUP signals.",
    )

    parser.add_argument(
        "--warn-if-silent-s",
        type=float,
        default=DEFAULT_WARN_IF_SILENT_S,
        help=(
            "Warn once if no sample at all has arrived this long after the "
            "subscribers are declared; 0 disables."
        ),
    )

    parser.add_argument(
        "--max-clock-skew-s",
        type=float,
        default=5.0,
        help=(
            "Warn (once per key per minute) when a sample's enclosed_at differs from its "
            "arrival here by more than this many seconds. Publishers on simulated or "
            "replayed time trip it by design; 0 disables. Never changes what is recorded."
        ),
    )

    parser.add_argument(
        "--max-queue-lag-s",
        type=float,
        default=1.0,
        help=(
            "Warn (once per minute) when a sample waits longer than this many seconds "
            "between arrival and being written: the recorder is not keeping up. 0 disables."
        ),
    )

    parser.add_argument(
        "--bypass-safeguards",
        action="store_true",
        help="Disable disk-space and CPU safeguards.",
    )

    args = parser.parse_args()

    setup_logging(level=args.log_level)

    if args.exclude_key:
        logger.info("Recording exclusions: %s", ", ".join(map(str, args.exclude_key)))

    key_warnings, key_hints = key_expression_warnings(args.key)
    for message in key_warnings:
        logger.warning(message)
    for message in key_hints:
        logger.info(message)

    if extra_paths := args.extra_subjects_types:
        for pair in extra_paths:
            logger.info("Loading extra subjects (%s) and types (%s)", *pair)
            keelson.add_well_known_subjects_and_proto_definitions(*pair)

    conf = create_zenoh_config(
        mode=args.mode,
        connect=args.connect,
        listen=args.listen,
        zenoh_config=args.zenoh_config,
    )

    logger.info("Opening Zenoh session...")
    session = zenoh.open(conf)

    def _on_exit() -> None:
        session.close()

    atexit.register(_on_exit)

    run(session, args)


@contextmanager
def mcap_writer(file_handle):
    try:
        writer = Writer(file_handle)
        writer.start()
        logger.info("MCAP writer initialized")
        yield writer
    finally:
        writer.finish()
        logger.info("MCAP writer finished")


def write_message(
    writer: Writer,
    channel_id: int,
    log_time: int,
    publish_time: int,
    data: bytes,
) -> None:
    logger.debug(
        "Writing to file: channel_id=%s, log_time=%s, publish_time=%s",
        channel_id,
        log_time,
        publish_time,
    )
    writer.add_message(
        channel_id=channel_id,
        log_time=log_time,
        publish_time=publish_time,
        data=data,
    )


def run(session: zenoh.Session, args: argparse.Namespace) -> None:
    if args.pid_file:
        pid_file = args.pid_file
        try:
            pid_file.write_text(str(os.getpid()))
            logger.info("Wrote PID %d to %s", os.getpid(), pid_file)
        except Exception as exc:
            logger.error("Failed to write PID file %s: %s", pid_file, exc)

        def _cleanup_pid_file() -> None:
            try:
                if pid_file.exists():
                    pid_file.unlink()
                    logger.debug("Removed PID file %s", pid_file)
            except Exception as exc:
                logger.warning("Failed to remove PID file %s: %s", pid_file, exc)

        atexit.register(_cleanup_pid_file)

    max_size_bytes = parse_size(args.rotate_size) if args.rotate_size else None

    rotation_enabled = args.rotate_when or max_size_bytes
    if rotation_enabled:
        logger.info(
            "Rotation enabled: when=%s, interval=%d, max_size=%s",
            args.rotate_when,
            args.rotate_interval,
            args.rotate_size,
        )

    queue = Queue()
    enqueue = _enqueue_with_arrival(queue)
    message_counter = Counter()
    excluded_counter = Counter()
    excluded_lock = Lock()
    received_excluded = Event()
    monitor = _TimestampMonitor(
        max_skew_s=args.max_clock_skew_s, max_lag_s=args.max_queue_lag_s
    )

    rotate_requested = Event()
    fatal_stop = Event()
    fatal_reason = {"message": None}

    def trigger_fatal_stop(message: str) -> None:
        if not fatal_stop.is_set():
            fatal_reason["message"] = message
            logger.critical(message)
            fatal_stop.set()

    custom_handlers = {}
    if hasattr(signal, "SIGHUP"):
        custom_handlers[signal.SIGHUP] = rotate_requested.set

    if args.bypass_safeguards:
        logger.warning("Safeguards are DISABLED via --bypass-safeguards")
    else:
        apply_polite_cpu_priority()
        logger.info(
            "Safeguards enabled: min_free_disk=%.1f%%, CPU reserve=%.1f core(s), "
            "overload grace=%.1fs",
            MIN_FREE_DISK_PERCENT,
            CPU_RESERVE_CORES,
            CPU_OVERLOAD_GRACE_PERIOD,
        )

    with GracefulShutdown(custom_handlers=custom_handlers) as shutdown:

        def _recorder() -> None:
            writer = MCAPRotatingWriter(
                output_folder=args.output_folder,
                file_pattern=args.file_name,
                rotate_when=args.rotate_when,
                rotate_interval=args.rotate_interval,
                max_size_bytes=max_size_bytes,
                rotate_requested=rotate_requested,
            )
            writer.open()

            def record_sample(
                arrival_ns: int, sample: zenoh.Sample, queue_size=0
            ) -> None:
                # Startup query replies, live samples, and the shutdown drain
                # share this gate before any MCAP channel or message is written.
                if any(expr.intersects(sample.key_expr) for expr in args.exclude_key):
                    if not received_excluded.is_set():
                        received_excluded.set()
                    if args.show_frequencies:
                        with excluded_lock:
                            excluded_counter[str(sample.key_expr)] += 1
                    return
                _process_sample(
                    writer, arrival_ns, sample, monitor, message_counter, queue_size
                )

            try:
                while not shutdown.is_requested() and not fatal_stop.is_set():
                    if writer.should_rotate():
                        writer.rotate()

                    try:
                        arrival_ns, sample = queue.get(timeout=0.01)
                    except Empty:
                        continue

                    with suppress_exception(Exception, context="recorder"):
                        record_sample(arrival_ns, sample, queue.qsize())

                if not fatal_stop.is_set():
                    logger.debug("Draining remaining queue items...")
                    while True:
                        try:
                            arrival_ns, sample = queue.get_nowait()
                        except Empty:
                            break
                        with suppress_exception(Exception, context="recorder-drain"):
                            record_sample(arrival_ns, sample)
                else:
                    logger.warning("Skipping queue drain because a safeguard triggered")
            finally:
                writer.close()

        recorder_thread = Thread(target=_recorder, daemon=True)
        recorder_thread.start()

        if args.query:
            logger.info("Querying the infrastructure for latest values!")

            def _receiver(reply: zenoh.Reply) -> None:
                with suppress_exception(Exception, context="recorder"):
                    enqueue(reply.ok)

            for key in args.key:
                session.get(
                    key,
                    _receiver,
                    consolidation=zenoh.ConsolidationMode.LATEST,
                )

        logger.info("Starting subscribers")
        subscribers = [session.declare_subscriber(key, enqueue) for key in args.key]

        last_freq_display = time.monotonic()
        last_safeguard_check = 0.0
        cpu_overload_since = None
        subscribed_at = time.monotonic()
        silence_warned = args.warn_if_silent_s <= 0

        while not shutdown.is_requested() and not fatal_stop.is_set():
            check_queue_backpressure(queue, context="recorder")

            now = time.monotonic()

            if not silence_warned and (now - subscribed_at) >= args.warn_if_silent_s:
                silence_warned = True
                if (
                    not received_excluded.is_set()
                    and not message_counter
                    and queue.empty()
                ):
                    logger.warning(silence_warning(args.key, args.warn_if_silent_s))

            if not args.bypass_safeguards:
                if (now - last_safeguard_check) >= SAFEGUARD_CHECK_INTERVAL:
                    last_safeguard_check = now

                    try:
                        free_percent, free_bytes, total_bytes = get_disk_free_percent(
                            args.output_folder
                        )
                        logger.debug(
                            "Disk free space at %s: %.2f%% (%.2f GiB / %.2f GiB)",
                            args.output_folder,
                            free_percent,
                            free_bytes / 1024**3,
                            total_bytes / 1024**3,
                        )
                        if free_percent < MIN_FREE_DISK_PERCENT:
                            trigger_fatal_stop(
                                "Disk safeguard triggered: free disk space on "
                                f"{args.output_folder} is {free_percent:.2f}% "
                                f"({free_bytes / 1024**3:.2f} GiB free of "
                                f"{total_bytes / 1024**3:.2f} GiB total), "
                                f"below the safety threshold of "
                                f"{MIN_FREE_DISK_PERCENT:.2f}%."
                            )
                    except Exception as exc:
                        logger.warning("Disk safeguard check failed: %s", exc)

                    try:
                        cpu_status = get_cpu_safeguard_status()
                        if cpu_status is not None:
                            if cpu_status["overloaded"]:
                                if cpu_overload_since is None:
                                    cpu_overload_since = now
                                    logger.warning(
                                        "CPU safeguard warning: system load is high "
                                        "(load1=%.2f, allowed=%.2f, cpus=%d). "
                                        "Will stop recorder if this persists for %.1f s.",
                                        cpu_status["load1"],
                                        cpu_status["allowed_load"],
                                        cpu_status["cpu_count"],
                                        CPU_OVERLOAD_GRACE_PERIOD,
                                    )
                                elif (
                                    now - cpu_overload_since
                                ) >= CPU_OVERLOAD_GRACE_PERIOD:
                                    trigger_fatal_stop(
                                        "CPU safeguard triggered: sustained high "
                                        "system load "
                                        f"(load1={cpu_status['load1']:.2f}, "
                                        f"allowed={cpu_status['allowed_load']:.2f}, "
                                        f"logical_cpus={cpu_status['cpu_count']}) "
                                        f"for at least "
                                        f"{CPU_OVERLOAD_GRACE_PERIOD:.1f} seconds."
                                    )
                            else:
                                if cpu_overload_since is not None:
                                    logger.info(
                                        "CPU safeguard recovered: load1=%.2f is back "
                                        "below allowed=%.2f",
                                        cpu_status["load1"],
                                        cpu_status["allowed_load"],
                                    )
                                cpu_overload_since = None
                    except Exception as exc:
                        logger.warning("CPU safeguard check failed: %s", exc)

            if (
                args.show_frequencies
                and (now - last_freq_display) >= FREQUENCY_DISPLAY_INTERVAL
            ):
                elapsed = now - last_freq_display
                to_print = [
                    f"Key: {key}, Frequency: {count / elapsed:.2f} Hz"
                    for key, count in message_counter.items()
                ]
                if to_print:
                    print(
                        "==== Average frequencies of received data over last "
                        f"{elapsed:.0f} s ====",
                        file=sys.stderr,
                    )
                    print("\n".join(to_print), file=sys.stderr)

                message_counter.clear()
                with excluded_lock:
                    excluded = list(excluded_counter.items())
                    excluded_counter.clear()
                if excluded:
                    print(
                        f"==== Excluded samples over last {elapsed:.0f} s ====",
                        file=sys.stderr,
                    )
                    for key, count in excluded:
                        print(f"Key: {key}, Count: {count}", file=sys.stderr)
                last_freq_display = now

            shutdown.wait(timeout=MAIN_LOOP_SLEEP_TIME)

        if fatal_stop.is_set():
            logger.critical(
                "Closing down due to safeguard: %s",
                fatal_reason["message"],
            )
        else:
            logger.info("Closing down on user request!")

        logger.debug("Undeclaring subscribers...")
        for sub in subscribers:
            sub.undeclare()

        logger.debug("Joining recorder thread...")
        recorder_thread.join()

        for line in monitor.summary():
            logger.info("Timestamp check: %s", line)

        logger.debug("Done! Good bye :)")

    if fatal_stop.is_set():
        sys.exit(1)


if __name__ == "__main__":
    main()
