# Connectors

Zenoh connectors that ingest/export data between external systems and the Keelson bus.

## Interface design principles

These principles came out of the bigger MAVLink connector overhaul. They apply
to every connector that integrates an external protocol with Keelson. If
you're about to add a new subject, payload type, or RPC, work through this
list first.

### Keep external protocol shapes out of Keelson interfaces

The interfaces under `interfaces/` are supposed to be vehicle-agnostic — any
other connector implementing the same protocol (e.g. a ROS bridge, a
proprietary autopilot integration) should be able to expose the same RPC
contract without callers caring which one is on the other end. That promise
is easy to break and easy to spot in review.

- **Don't propagate degE7 / fixed-point scaling, magic command numbers, or
  opaque `(field1, field2, field3, field4)` blobs.** The original `MissionItem`
  was MAVLink `MISSION_ITEM_INT` in disguise: `sint32 x`/`y` in degE7, a
  `command` field overloaded by MAV_CMD numbering, and four `param1..param4`
  whose meaning shifted per command. The replacement is a `oneof step` over
  typed `MissionWaypoint`/`Loiter`/`Delay`/`ReturnHome`/… messages with a shared
  `Coordinate { double latitude_deg; double longitude_deg }` primitive. Same
  expressiveness, no leak.
- **Use `oneof` for variant types.** When a message can be one of N things
  (mission step types, fence shapes), encode that explicitly via `oneof`
  rather than via a discriminator enum + opaque payload. Readers see all the
  legal cases at a glance; predicates become typed; missing cases become
  build errors when you add a new variant.
- **Closed sets over opaque escape hatches.** A closed `oneof` is better than
  a "param blob" with unwritten conventions, even if it means you can't pass
  through MAV_CMDs you don't model. The right move on download is to **raise**
  on unknown command types rather than silently mapping to a default-shaped
  item. If you really need a raw pass-through, expose it as a separate
  intentionally-protocol-shaped RPC (e.g. `MavlinkCommand.send_command_long`)
  with the leak documented at the proto-comment level.
- **One enum for outcomes, one int field for the raw code.** All RPC
  responses share `CommandResult result + int32 raw_autopilot_result +
  string detail` (see `interfaces/VehicleCommon.proto`). The typed enum gives
  callers a stable vocabulary; the raw int preserves codes the enum doesn't
  yet model. Don't return strings for outcomes ("accepted" / "denied" / ...);
  they leak the protocol's vocabulary into every consumer.
- **Document deliberate leaks.** `MavlinkCommand` is intentionally
  MAVLink-shaped (it's the escape hatch). Flag this in the proto comment so
  future readers don't mistake it for an oversight.

### Executors act only on connected streams

A connector that drives equipment is an **executor**
([protocol-specification.md §1, "Executors and acts"](../docs/protocol-specification.md)).
Review it against the rules there:

- it acts on a stream only while a **connection** to that exact key is in
  force (no default subscriptions, no wildcards, no discovery);
- a connection is made by deployment config or by an act (an RPC), never by
  the executor itself;
- it publishes the connections in force that drive its outputs (the
  `control_ownership` state, `keelson.scaffolding.ControlOwnership`);
- it serves `emergency_stop/v1` (`keelson.scaffolding.EmergencyStopLatch`);
  a STOP removes connections made by acts and gates the outputs, while
  config connections stay.

Callers name themselves with the `caller` RPC attachment (§3.8): their own
`{entity_id}/{source_id}`, built with `keelson.caller_attachment(args.entity_id,
args.source_id, operator)`. `serve_rpc` decodes it into `RpcOp.caller` (None
when invalid) and `RpcOp.operator`, and logs both. Rank and permission lists
name entities or entity/sources, matched with `keelson.caller_matches`.

### Pub/sub vs RPC: pick by data shape, not by convenience

| Use pub/sub when… | Use a queryable RPC when… |
| --- | --- |
| The data is continuous (telemetry, sensor streams, controller inputs) | The interaction is one-shot (command, query, configuration change) |
| Multiple consumers want the same stream | One caller expects one response |
| "Stop publishing" is the natural stop signal | The caller wants typed success/failure semantics |
| Late joiners don't need history | Late "joining" doesn't apply — every call is its own session |

The historical `cmd_*` pub/sub subjects (`cmd_arm`, `cmd_set_mode`,
`cmd_goto`, …) were a bad fit: every one had an implicit "but did it work?"
that pub/sub doesn't model. Every one became an RPC in this refactor. If you
find yourself adding a `cmd_*` subject, you almost certainly want an RPC.
This is one row of the anti-pattern table in
[protocol-specification.md §2.2.2](../docs/protocol-specification.md), and
`sdks/python/tests/test_subject_naming.py` now fails on such a subject.

### Reuse existing subjects; don't invent connector-specific ones

When a connector consumes data from the bus (manual control inputs, sensor
injection), the **data plane** should be plain Keelson pub/sub on **existing**
subjects with **existing** payload types. The connector's interface is the
*configuration of which Zenoh keys to subscribe to*, not the stream itself.

- Manual control reads from `joystick_x_pct`, `joystick_y_pct`,
  `wheel_position_pct`, … all `keelson.TimestampedFloat`. No connector
  invents a `ManualControl` payload type — that was the old design and got
  removed.
- Sensor injection reads from `location_fix`, `location_fix_quality`, … all
  existing Keelson types. Same subject can carry "vehicle's reported GPS" on the
  uplink and "external GPS to fuse" on the downlink, distinguished only by
  `source_id`.

The control plane (which Zenoh keys to subscribe to) is the connector's
own interface — it's where typed config belongs. Choose RPC for the mapping
when live reconfiguration matters; choose YAML / CLI when the mapping is
deployment-static and benefits from version-control.

### One protocol instance = one entity = one connector process

Don't multiplex multiple vehicles / devices / streams through one connector.
The `--target-system` filter exists to enforce this in MAVLink's case — drop
anything not from the expected sender — and `--entity-id` pins that to a
single Keelson entity. If you have two vehicles, run two connectors with
distinct `--entity-id` values.

This keeps connector code single-tenant (no per-vehicle state demuxing in
hot paths), keeps debugging tractable (one process, one log stream, one
liveliness token), and makes the deployment story uniform across connector
types.

### Loopback guards

A connector that publishes to subject `X` on its own entity and *also*
subscribes to subject `X` (perhaps under a different `source_id`) is a
foot-gun for the operator. Reject, at config-validation time, any
subscription pattern that would match the connector's own `--source-id` on
its own `--entity-id`.

The MAVLink connector does this for both the manual-control mapping RPC and
the injection-config YAML — failing fast at startup is much better than
discovering the autopilot's published GPS is being injected back into the
autopilot's EKF as an "external" measurement.

### Cross-entity inputs need explicit identification

Subscriptions default to the connector's own `--entity-id`, but should accept
an explicit `entity_id` to support cross-entity data flows (the canonical
case: RTCM corrections from a shore-side RTK base flowing into multiple
vehicle connectors). Don't bake the connector's own entity into the
subscription key construction — make it a default that an explicit config
value can override.

### Liveliness signals connector-alive, not external-system-alive

Keelson uses three orthogonal liveliness tiers (see `protocol-specification.md`
§5 and `sdks/python/keelson/scaffolding/liveliness.py`). A connector with a
producing role (publishes pubsub data and/or serves RPC) MUST declare, at
session-open time and undeclared on clean shutdown:

- **One source-level token** — "this process is present as a producer."
- **One subject-level token per subject it is configured/wired to publish**
  — capability, not activity. Declare every subject the source can publish
  even if the attached hardware currently produces no data for some of
  them; never retract a token because data is momentarily absent. Use
  `declare_liveliness` / `declare_pubsub_subject_liveliness` for a static
  surface known at startup, `PubsubSubjectLivelinessManager` for a
  runtime-dynamic one (device enumeration, config reload).
- **One interface-level token per served `(interface, version)`** — declared
  automatically by `keelson.scaffolding.serve_rpc`, so a connector built on
  it doesn't call the interface-level function directly.

Pure consumers (sinks, recorders, bridges) MUST NOT declare any liveliness
token — their visibility is a system-level concern (systemd, container
health, output artifacts), not a wire concern. Don't gate on external-system
readiness — that's a different signal. The underlying principle:
liveliness signals connector role and capability, not external-system
readiness. Publish the external system's own health/status as **raw** Keelson subjects
(the MAVLink connector republishes per-sensor `sensor_status` and a
`vehicle_state` from the autopilot's heartbeat / status stream) and let a
dedicated aggregator — the `entity_health` connector — roll those up into
`EntityHealth` by watching `(source, subject)` pairs. A connector should
**not** compute and publish `entity_health` itself: that bakes health
*policy* (what's nominal vs critical) into the connector, and two emitters
writing the same `entity_health` key race and flip-flop. Use the freshness of
the raw subjects (and the liveliness tokens for connector-alive) instead.

### Stream semantics: silence is a signal too

When the external system has a natural "expiry on silence" behaviour (e.g.
ArduPilot's RC override expires after ~3 s of no input), use that — don't
invent an explicit "stop" command. **"Stop publishing" *is* the stop
signal.** Callers find this surprising but it's the honest contract; the
alternative is a parallel state-machine that drifts from the protocol's
actual behaviour.

### Long-running RPC handlers need their own thread

A multi-second RPC handler (`list_params`, mission upload) must not block
telemetry. The MAVLink connector uses the per-Queryable callback thread
that `zenoh-python` spawns by default (one thread per queryable with
`indirect=True`) — different procedures run concurrently; same procedure
serialises. If you're writing a connector with a similar shape, don't
collapse all RPCs onto a single drain loop; let Zenoh's threading give you
per-procedure concurrency for free.

### Document the proto comments at the source-of-truth level

When a `Vehicle*` proto field is unavoidably shaped by an underlying
protocol (e.g. `mode` is a free-form string because vehicle modes don't
cleanly abstract across autopilot stacks), say so in the proto comment.
Don't leave it to future readers to figure out from the connector source.
The proto is the contract; the comment is part of it.

### Typed interfaces over generic catalogs; keep vendor reference data off the bus

When an operator needs to read or change a specific value, model it as a
typed, vehicle-agnostic RPC or subject named for the domain concept — not as
a generic key-value / "parameter" bag. The typed form gives callers a stable
vocabulary, makes the legal operations discoverable, and turns mistakes into
build errors. This is the same instinct as *Closed sets over opaque escape
hatches*, applied to configuration and tuning. It's also the rule behind two
decisions already made: every `cmd_*` pub/sub command became a typed RPC, and
the `keelson.ManualControl` payload was removed in favour of existing
`joystick_*` subjects.

- **Don't put an external system's reference catalog on the bus.** An
  autopilot's parameter table (units / range / description), command
  numbering, or mode list is firmware-owned, versioned per release, and
  drifts out-of-band. A hand-maintained Keelson copy is a second source of
  truth that goes stale and is wrong for the firmware actually running. If
  such metadata is genuinely needed, **pull it from its authoritative source**
  (e.g. the vehicle's component-metadata) rather than copying it.
- **Don't bundle vendor- or connector-specific data into the core SDK.** The
  `keelson` SDK is the vehicle-agnostic transport / envelope / subject
  toolkit. A connector-specific catalog and its loader belong with the
  connector, not as a global SDK API that every consumer (foxglove, ais, a
  dashboard) inherits.
- **Promote the values that need live control to typed RPCs** (e.g.
  `set_cruise_speed`). Comprehensive parameter *tuning* is a ground-control-
  station job, served better by a GCS reading firmware-accurate metadata than
  by a curated copy on the bus.

**Rejected design (concrete):** a `parameter_metadata` subject carrying a
hand-authored YAML catalog of ~14 ArduPilot params, bundled into the keelson
SDK (`keelson.get_parameter_definitions()`) and republished by the connector
([PR #149](https://github.com/RISE-Maritime/keelson/pull/149)). Rejected
because it created a second, drift-prone source of truth for firmware-owned
data and pushed autopilot-specific data into the vehicle-agnostic SDK. The
operator-facing params it targeted (cruise speed, …) are better served by
typed RPCs; full tuning belongs in a GCS.

## Standard Layout

```
connectors/{name}/
├── bin/              Entry-point scripts (*.py)
├── tests/
│   ├── conftest.py   Connector-specific fixtures
│   ├── test_*_cli.py
│   └── test_*_e2e.py
├── pyproject.toml    Package config (workspace member)
└── requirements.txt  Non-Python/extra dependencies
```

## Standard Connector Pattern

```python
import argparse
from keelson.scaffolding import (
    add_common_arguments, create_zenoh_config,
    setup_logging, GracefulShutdown, declare_liveliness,
)

parser = argparse.ArgumentParser()
add_common_arguments(parser)
# ... connector-specific args ...
args = parser.parse_args()

setup_logging(args)
conf = create_zenoh_config(
    mode=args.mode,
    connect=args.connect,
    listen=args.listen,
    zenoh_config=args.zenoh_config,
)

# The static publishing surface this connector is configured/wired to
# publish — one subject-level token is declared per entry.
PUBSUB_SUBJECTS = ["some_subject", "another_subject"]

session = zenoh.open(conf)
with (
    GracefulShutdown() as shutdown,
    declare_liveliness(
        session, args.realm, args.entity_id, args.source_id,
        pubsub_subjects=PUBSUB_SUBJECTS,
    ),
):
    while not shutdown.is_requested():
        # ... main loop ...
```

## Session config: never build `zenoh.Config()` by hand

Every connector entry point that opens a session must get its config from
`create_zenoh_config`, and must pass `zenoh_config=args.zenoh_config` on. Only
`add_common_arguments` puts `--zenoh-config` on the parser, so a connector that
rolls its own `--mode`/`--connect` silently opts out of it.

The reason is `ZENOH_CONFIG`. `--zenoh-config` is how an operator hands a
connector the things the flags cannot express — `access_control`, QoS defaults,
transport tuning — and the environment variable makes that fleet-wide. A
connector holding a bare `zenoh.Config()` does not fail and does not warn; it
just runs without the deny policy someone believed they had applied.

`connectors/tests/test_zenoh_config_reach.py` parses every `bin/*.py` and
enforces this, so the gap cannot reopen quietly.

An application that already defines its own `--log-level` — `hand_controller`
documents `-l/--log-level` — passes `include_log_level=False` rather than
skipping the helper. The Zenoh arguments still arrive.

## README `--help` dumps are captured, never typed

Every connector README documents its binaries by pasting `--help` output into a
fenced block. Pasted by hand they drift, and drift in one direction: a flag
added to `add_common_arguments` reaches every binary at once and no README.

So they are captured. `scripts/update_connector_readmes.py` locates each block
by its `usage: <prog>` first line, runs that binary in the docker image and
replaces the body:

```bash
docker build --platform linux/amd64 -f docker/Dockerfile -t keelson .
uv run python scripts/update_connector_readmes.py            # rewrite
uv run python scripts/update_connector_readmes.py --check    # drift only
```

The image rather than the host, because it is the only environment where all of
the binaries answer `--help` without a hardware SDK or a platform-specific wheel
getting in the way. `COLUMNS` is pinned at 100 for the same reason the dumps are
captured at all: at whatever width the last person's terminal happened to be, a
real change is indistinguishable from a reflow in review.

The `--check` form runs in CI's `docker-build` job, after the image is built.
Capturing the dumps fixed the ones that were stale on the day; the check is what
stops them going stale again.

## Publishing: use `declare_publisher`, not bare zenoh

Declare publishers via `keelson.scaffolding.declare_publisher(session, key)`
rather than `session.declare_publisher(key)`. It parses the subject out of the
key and applies that subject's QoS profile (priority / congestion / reliability
/ express) from `messages/qos.yaml` automatically — so QoS is consistent across
every connector publishing the same subject, and is tuned in one place rather
than hand-set per connector.

```python
from keelson.scaffolding import declare_publisher

pub = declare_publisher(session, key)                 # QoS derived from the subject
pub = declare_publisher(session, key, express=True)   # override a field when needed
```

Don't hand-set `priority=` / `congestion_control=` on publishers; if a subject
needs different QoS, change its profile in `qos.yaml`. (A matching
`zenoh_publisher_kwargs(subject)` exists for `session.put()`-style sites.)

## Global PUBLISHERS Dict

Most connectors cache publishers in a module-level dict to avoid re-declaring:

```python
PUBLISHERS: dict[str, zenoh.Publisher] = {}
```

This must be cleared between tests (see Testing section below).

## Testing

### Commands

```bash
uv run pytest -vv -m "not e2e" connectors/          # All unit tests
uv run pytest -vv -m e2e connectors/                 # All e2e tests
uv run pytest -vv connectors/mcap/tests/             # Single connector
uv run pytest -vv connectors/nmea/tests/ -k "test_name"  # Single test
```

### Root conftest.py Fixtures

The root `conftest.py` provides shared fixtures for all connector tests:

- `ConnectorProcess` — manages connector subprocess lifecycle (start/stop/logs)
- `run_connector` — run a connector synchronously with timeout
- `connector_process_factory` — create managed ConnectorProcess instances
- `zenoh_port` / `zenoh_endpoints` — free port and listen/connect endpoint pairs
- `temp_dir` / `temp_file` — temporary file management
- `get_python_interpreter()` — finds Python with zenoh available
- `BINARY_NAME_MAP` — maps test names to actual script filenames

### Skarv State Cleanup

Connectors using `skarv` (nmea, ais) **must** clear skarv state between tests. Add this autouse fixture to the connector's `conftest.py`:

```python
@pytest.fixture(autouse=True)
def clear_skarv():
    """Clear skarv vault and caches to prevent cross-test pollution."""
    import skarv
    skarv._vault.clear()
    skarv._find_matching_subscribers.cache_clear()
    skarv._find_matching_middlewares.cache_clear()
    skarv._find_matching_triggers.cache_clear()
    yield
    skarv._vault.clear()
    skarv._find_matching_subscribers.cache_clear()
    skarv._find_matching_middlewares.cache_clear()
    skarv._find_matching_triggers.cache_clear()
```

### Module State Clearing

Clear the global `PUBLISHERS` dict and other module state between tests:

```python
@pytest.fixture(autouse=True)
def clear_module_state():
    my_connector.PUBLISHERS.clear()
    yield
    my_connector.PUBLISHERS.clear()
```

### Importing bin/ Scripts

Connector scripts in `bin/` are standalone executables, not packages. Use `SourceFileLoader`:

```python
import importlib.util
from importlib.machinery import SourceFileLoader

BIN_ROOT = pathlib.Path(__file__).resolve().parent.parent / "bin"

_path = BIN_ROOT / "ais2keelson.py"
_loader = SourceFileLoader("ais2keelson", str(_path))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
ais2keelson = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ais2keelson)
```

### Mock Zenoh Objects

```python
from unittest.mock import Mock

@pytest.fixture
def mock_zenoh_session():
    session = Mock()
    publisher = Mock()
    publisher.published_data = []
    publisher.put = Mock(side_effect=lambda data: publisher.published_data.append(data))
    session.declare_publisher = Mock(return_value=publisher)
    return session
```

## Adding a New Connector

1. Create `connectors/{name}/` with `bin/`, `tests/`, `pyproject.toml`, `requirements.txt`
2. `pyproject.toml`: name `keelson-connector-{name}`, `requires-python = ">=3.11"`, workspace source for keelson
3. Add to root `pyproject.toml` workspace members and dependencies
4. Re-lock and re-export: `uv lock && uv export --frozen --format requirements-txt --no-emit-workspace --no-hashes --no-dev -o requirements-prod.txt` (the docker image installs from `requirements-prod.txt`, not from the per-connector requirements.txt; the lint job will fail if these are out of sync)
5. Add to `docker/Dockerfile`: the new connector's `bin/*.py` COPY line (deps come in via `requirements-prod.txt`, so no per-connector `pip install -r` line needed)
6. Add smoke test in `.github/workflows/ci.yml` docker-build job
7. Regenerate the README `--help` dumps (`scripts/update_connector_readmes.py`) — the `--check` step in that same job fails otherwise
8. Add testpath to root `pyproject.toml` `[tool.pytest.ini_options]`
9. Write tests with conftest.py following patterns above

## Connector-Specific Notes

| Connector | Notes |
|---|---|
| **mcap** | MCAP file recording/replay. `keelson2mcap.py` (712 lines) supports rotation. Also `mcap2keelson.py` (replay) and `mcap-tagg.py` (annotation). |
| **nmea** | 4 binaries: `nmea01832keelson`, `keelson2nmea0183`, `n2k2keelson`, `keelson2n2k`. `n2k2keelson`/`keelson2n2k` open a CAN gateway directly via the shared `bin/n2k_gateway.py`. Uses skarv for message routing. |
| **ais** | 3 binaries: `ais2keelson`, `keelson2ais`, `digitraffic2keelson`. Uses pyais, geopy, paho-mqtt. Skarv for routing. |
| **audio** | `audio2keelson` (capture: PortAudio device or any FFmpeg URL), `keelson2audio` (sink: per-source jitter buffer + mixer, to a device or a real-time WAV; `--serve-floor` makes it the on-board talk-back arbiter: serves `audio_output/v1`, publishes `audio_output_state`, plays only the holder, keys PTT via serial RTS/DTR or commands — protocol `protocols/audio_floor.yaml`; floor changes are queued and applied on the main thread so zenoh subscribers are never (un)declared under the arbiter's lock), `audio-export` (MCAP → Ogg Opus remux / WAV). Publishes `keelson.AudioFrame` on `audio_frame` (`media_live` QoS). Logic lives in `audio_connector/` (no zenoh imports, unit-testable). `sounddevice` is imported lazily so `--help`, URL capture and CI need no libportaudio; e2e tests use `--url` + `--output-file`, never a device. See docs/decisions/0002-audio.md. |
| **camera** | OpenCV-based video capture. Single binary `camera2keelson`. |
| **screen** | Monitor/window capture via `mss`, published as JPEG `image_compressed` (same subject as camera, so MCAP record/replay and Foxglove need nothing). Single binary `screen2keelson`. Must run natively on the captured host; window lookup is per-OS (Quartz / python-xlib / user32), not pywinctl (its full-`pyobjc` dependency bloats the universal lock). e2e test skips without a display. |
| **klog** | Binary KLOG format recording. `keelson2klog` + `klog2mcap` converter. |
| **foxglove** | Foxglove Studio live view bridge. Single binary `keelson2foxglove`. |
| **mediamtx** | WHEP/WebRTC proxy. Single binary `mediamtx-whep`. |
| **mockups** | Test data generators. `mockup-radar2keelson`. |
| **platform** | Vessel geometry publisher. `platform-geometry2keelson`. |
| **mavlink** | Direct MAVLink (ArduPilot/PX4) connector via `pymavlink`. `mavlink2keelson` (uplink). Supersedes the `keelson-connector-blueos` + `blueos-gateway` chain — talks MAVLink directly over UDP/serial/TLog instead of polling BlueOS REST. Uses the same subject contract as `keelson-connector-blueos` for drop-in replacement. |
| **labjack** | LabJack T-series (T4/T7/T8) analog voltage reader via `labjack-ljm`. Single binary `labjack2keelson`. Low-rate polling: batched `eReadNames` per cycle, reconnects on device error. Per-channel high-voltage scaling (resistor divider `(R1+R2)/R2` or `scale`/`offset`); publishes `analog_voltage_v` (or a configured subject). Deployment-static JSON config (loaded once, no live RPC reconfig). `--simulate` runs without hardware; the native LJM library is bundled into the Docker image. |
| **pc** | Compute host health via `psutil`. Single binary `pc2keelson`. Publishes only the nine vessel-level decision subjects (host identity, CPU load/temperature, memory/swap %, disk used %/free bytes, NIC up) — finer host metrics belong to node-exporter, not the bus. Collectors (`pc/collectors.py`) import no zenoh; publishing (`pc/publishing.py`) imports no psutil. Missing beats wrong: unexposed metrics are not published. In Docker needs `--pid host`, host `/proc` + root bind mounts with `--procfs-path`/`--host-root`. |
| **container_control** | Host container inspection/control over the Docker socket. `docker2keelson` serves `container_control/v1` (list, logs, start, stop, restart, remove) and publishes `container_status` (on by default), `container_stats` (opt-in, `--publish-stats`) and per-container `log_message` (opt-in, `--follow-logs`). Read-only unless `--allow-control` + `--allow GLOB`; `remove` is gated separately by `--allow-remove GLOB`; refuses to act on its own container even when a glob matches. Also `container-control-cli` (ops client) and `container-control-healthcheck` (compose probe, never imports zenoh). Only `container_control/backend.py` imports `docker` — the package is not named `docker/` because that would shadow the PyPI package. Needs `/var/run/docker.sock` and `init: true`. |
