# Python SDK

Package name: `keelson` (published to PyPI). Python >= 3.11.

## Module Map

### keelson/__init__.py
Core SDK. Key construction/parsing, envelope wrapping, subject registry lookup.

- `construct_pubsub_key()`, `construct_rpc_key()` (interface/version-aware, validates `v{N}`)
- `construct_liveliness_key()` (legacy coarse), `construct_source_liveliness_key()`, `construct_rpc_interface_liveliness_key()`
- `parse_pubsub_key()`, `parse_rpc_key()`, `parse_liveliness_key()`, `parse_source_liveliness_key()`, `parse_rpc_interface_liveliness_key()`
- `enclose(payload, enclosed_at)` / `uncover(message)`
- `get_subject_from_pubsub_key()`, `is_subject_well_known()`, `get_subject_schema()`
- `is_interface_well_known()`, `get_interface_service()` (from `interfaces.yaml`)
- `ATTACHMENT_CALLER` / `ATTACHMENT_OPERATOR`, `caller_attachment()`, `is_valid_caller()`, `is_valid_caller_entry()`, `caller_matches()` (§3.8 caller = `{entity_id}/{source_id}`, chunk-wise matching)
- `decode_protobuf_payload_from_type_name()`
- `_SUBJECTS` dict loaded from `subjects.yaml`, `_PROTO_TYPES` from descriptor set, `_INTERFACES` from `interfaces.yaml`
- Uses `parse` library for key expression parsing

### keelson/interfaces_registry.py
Runtime RPC-interface introspection (re-exported as `keelson.interfaces.*`
by the generated `interfaces/__init__.py`): `list_interfaces()`,
`get_procedures()`, `get_procedure_schemas()`,
`get_procedure_message_classes()`, `get_interface_descriptor()`,
`get_interfaces_file_descriptor_set()`, `invoke_procedure()` (single-reply,
raises typed `RpcError` on `reply_err`; `attachment=` sends the §3.8 map,
map from `keelson.caller_attachment()`; an invalid caller raises `ValueError`). Built from the bundled interface
FileDescriptorSet + `interfaces.yaml`; generic clients (bridges, debug
UIs) use this instead of importing per-interface stubs.

### keelson/routes.py
The §6 route choreography as pure, transport-neutral code (no zenoh import):
- `construct_route_{edition,latest,change_event,signature,status,edit_authority,edit_request}_key()`, `parse_route_key()` — the edition store rides in the `source_id` position
- `edition_conflict()` — the read-before-write guard (`next-exists`, `latest-moved`)
- `bump_edition()` — the new edition, its `RouteChangeEvent`, and the three publications in §6.4 order
- `edition_signing_input()` — the stored `Envelope.payload` bytes a signature is over (§6.3.1)
- `merge_waypoint_defaults()` — `Route.waypoints.defaults` applied by field presence
- `LeaseTracker` — lease expiry on the receiver's own clock (§6.5.1)

The zenoh side is `scaffolding/routes.py`: `publish_edition_bump()`, `resolve_route_ref()`, `read_stored_edition()`, `EditionConflict`, `DanglingRouteRef`.

### keelson/qos.py
Transport-neutral QoS profiles loaded from `qos.yaml`. **No `zenoh` import** —
keeps the core SDK vendor-agnostic; the `zenoh.*` enum mapping lives in
`scaffolding/qos_zenoh.py`.
- `qos_for(subject) -> QoSProfile` (unlisted subjects → default profile)
- `QoSProfile` dataclass (plain str/bool fields), `profile_name_for()`, `get_profile()`
- Validates profile vocabulary at load; tolerates a missing `qos.yaml`

### keelson/subject_keys.py
Key shape and storage per subject from `subject_keys.yaml`. **No `zenoh` import.**
- `get_subject_keys(subject) -> list[SubjectKey(key, shape, storage)]` (unlisted subjects → the default producer stream)
- `is_record_subject(subject)` (any instance/slot key), `is_stored_subject(subject)` (any key with storage)
- Re-exported from `keelson`; validates the vocabulary at load; tolerates a missing file

### keelson/helpers.py
Convenience wrappers for common payload types:
- `enclose_from_bytes()`, `enclose_from_integer()`, `enclose_from_float()`, `enclose_from_string()`
- `enclose_from_lon_lat()`, `enclose_from_timestamp()`

### keelson/codec.py
Zenoh CLI codec implementations (registered as entry points). text/base64 dispatch on the subject's payload type (`TimestampedString`/`TimestampedBytes`), not on the subject name:
- `enclose_from_text()`, `enclose_from_base64()`, `enclose_from_json()`
- `uncover_to_text()`, `uncover_to_base64()`, `uncover_to_json()`

### keelson/scaffolding/
Application scaffolding subpackage. Exports in `scaffolding/__init__.py`:

| Module | Key exports |
|---|---|
| `cli.py` | `add_common_arguments()`, `create_zenoh_config()` |
| `signals.py` | `GracefulShutdown` |
| `liveliness.py` | `LivelinessMonitor`, `declare_liveliness()` (composite), `declare_source_liveliness()`, `declare_pubsub_subject_liveliness()`, `declare_rpc_interface_liveliness()`, `PubsubSubjectLivelinessManager`, `declare_liveliness_token()` (legacy, deprecated) |
| `rpc.py` | `serve_rpc()` (per-interface dispatcher: queryables + audit logging + interface liveliness token), `RpcOp` (`.attachment`, `.caller`, `.operator`), `RpcServer`, `ReplyTracker`, `reply_err()`, `encode_rpc_attachment()` / `decode_rpc_attachment()` (§3.8 string map) |
| `queue_utils.py` | `check_queue_backpressure()` |
| `exceptions.py` | `suppress_exception()` |
| `logging.py` | `setup_logging()` |
| `routes.py` | `publish_edition_bump()`, `resolve_route_ref()`, `read_stored_edition()`, `EditionConflict`, `DanglingRouteRef` (the zenoh side of `keelson.routes`) |
| `configurable.py` | `make_configurable()` (serves `configurable/v1` via `serve_rpc`) |
| `control_ownership.py` | `ControlOwnership` (executor side of `control_ownership/v1`: groups, owners, ranks, `gate()`, `may_reset()`, stale/reflex, state + event publishing), `load_control_config()`, `check_exact_mapping()`, `ControlConfig`, `ControlConfigError` |
| `emergency_stop.py` | `EmergencyStopLatch` (executor side of `emergency_stop/v1`: latch, `guard()` for acts, `emergency_stop_state` publishing), `LatchMismatch` |
| `qos_zenoh.py` | `declare_publisher()`, `declare_publisher_for_subject()`, `zenoh_publisher_kwargs()` |
| `discovery.py` | `list_publications()`, `list_interfaces()` (from liveliness; no procedure exists for either, spec §5.5), `list_platforms()` (one wildcard `configurable/v1.get_config`, keeping documents with `platform_type`) |

`qos_zenoh.py` is the zenoh adapter for `keelson.qos`: prefer
`declare_publisher(session, key)` over a bare `session.declare_publisher(key)`
in connectors — it derives the subject from the key and applies that subject's
QoS profile automatically (`**overrides` win for the rare deviation).

## Generated Code - DO NOT EDIT

These are regenerated by `./generate_python.sh`:
- `keelson/Envelope_pb2.py`, `keelson/Envelope_pb2.pyi`
- `keelson/payloads/` (all `*_pb2.py` files + descriptor set)
- `keelson/interfaces/` (all `*_pb2.py` files)
- `keelson/qos.yaml` (copied from `messages/qos.yaml`)
- `keelson/subjects.yaml` (copied from `messages/subjects.yaml`)

The generate script runs `sed` to fix foxglove imports in `payloads/foxglove/*_pb2.py`.

## Tests

```bash
uv run pytest -vv sdks/python/tests/
```

Test files: `test_sdk.py`, `test_helpers.py`, `test_codec.py`, `test_codec_zenoh_cli_e2e.py` (drives the real zenoh-cli; dev group), `test_protobuf_compat.py` (declared protobuf floor covers the gencode stamp), `test_liveliness_wildcards.py`, `test_scaffolding_cli.py`, `test_scaffolding_logging.py`, `test_scaffolding_signals.py`, `test_scaffolding_exceptions.py`, `test_scaffolding_queue_utils.py`, `test_emergency_stop_latch.py`, `test_control_ownership.py`, `test_control_ownership_e2e.py` (two peers, caller attachment), `test_emergency_stop_e2e.py` (two zenoh peers, wildcard `stop`)

## Entry Points

Registered as `zenoh_cli.codecs.encoders` and `zenoh_cli.codecs.decoders`:
- `keelson-enclose-from-text`, `keelson-enclose-from-base64`, `keelson-enclose-from-json`
- `keelson-uncover-to-text`, `keelson-uncover-to-base64`, `keelson-uncover-to-json`

## Pitfalls

- **protobuf range.** `protobuf>=6.31.0,<8`. The floor must stay ≥ the gencode stamp (the protoc version, pinned in the root dev group), or older runtimes refuse to import keelson; `test_protobuf_compat.py` enforces it. Use `FieldDescriptor.is_repeated`, not `.label` (gone in 7). Raise the `<8` ceiling only after CI's `test-sdk-protobuf-range` passes on the new major.

- Connector `bin/` scripts are standalone executables, not importable packages. Use `SourceFileLoader` to import them in tests (see `connectors/CLAUDE.md`).
- If you add exports to scaffolding modules, update `scaffolding/__init__.py` and its `__all__` list.
- `utils.py` is deprecated — do not add new code there.
- The SDK is **vehicle- and vendor-agnostic** — the transport / envelope / subject toolkit, nothing more. Don't bundle connector- or vendor-specific data (e.g. an autopilot's parameter catalog) or expose APIs for it from the `keelson` package; that data belongs with the connector that owns it. See the "Typed interfaces over generic catalogs" principle in `connectors/CLAUDE.md`.
