"""Application scaffolding utilities for Keelson applications.

This module provides common patterns and utilities for building applications
on top of Keelson, including:

- CLI argument parsing and Zenoh configuration
- Logging setup
- Graceful shutdown handling
- Queue backpressure monitoring
- Exception handling utilities
- Configurable interface (RPC-based configuration)

These utilities are designed for any Keelson application type:
- Connectors (ingest/export data)
- Processors (transform data streams)
- Services (RPC responders)
- Any long-running Keelson application
"""

from .cli import add_common_arguments, create_zenoh_config
from .configurable import make_configurable
from .control_ownership import (
    ControlConfig,
    ControlConfigError,
    ControlOwnership,
    check_exact_mapping,
    load_control_config,
)
from .discovery import (
    Interface,
    PlatformInfo,
    Publication,
    list_interfaces,
    list_platforms,
    list_publications,
)
from .emergency_stop import EmergencyStopLatch, LatchMismatch
from .exceptions import suppress_exception
from .liveliness import (
    LivelinessMonitor,
    PubsubSubjectLivelinessManager,
    declare_liveliness,
    declare_liveliness_token,
    declare_pubsub_subject_liveliness,
    subject_liveliness_keys,
    declare_rpc_interface_liveliness,
    declare_source_liveliness,
)
from .logging import setup_logging
from .qos_zenoh import (
    declare_publisher,
    declare_publisher_for_subject,
    put,
    zenoh_publisher_kwargs,
)
from .queue_utils import check_queue_backpressure
from .rpc import (
    ReplyTracker,
    RpcOp,
    RpcServer,
    decode_rpc_attachment,
    encode_rpc_attachment,
    reply_err,
    serve_rpc,
)
from .signals import GracefulShutdown
from .routes import (
    DanglingRouteRef,
    EditionConflict,
    publish_edition_bump,
    read_stored_edition,
    resolve_route_ref,
)

__all__ = [
    "Interface",
    "PlatformInfo",
    "Publication",
    "list_interfaces",
    "list_platforms",
    "list_publications",
    "add_common_arguments",
    "check_queue_backpressure",
    "create_zenoh_config",
    "DanglingRouteRef",
    "EditionConflict",
    "declare_liveliness",
    "EmergencyStopLatch",
    "LatchMismatch",
    "ControlConfig",
    "ControlConfigError",
    "ControlOwnership",
    "check_exact_mapping",
    "load_control_config",
    "decode_rpc_attachment",
    "declare_liveliness_token",
    "declare_publisher",
    "declare_publisher_for_subject",
    "declare_pubsub_subject_liveliness",
    "subject_liveliness_keys",
    "declare_rpc_interface_liveliness",
    "declare_source_liveliness",
    "encode_rpc_attachment",
    "GracefulShutdown",
    "LivelinessMonitor",
    "PubsubSubjectLivelinessManager",
    "publish_edition_bump",
    "make_configurable",
    "put",
    "read_stored_edition",
    "reply_err",
    "resolve_route_ref",
    "ReplyTracker",
    "RpcOp",
    "RpcServer",
    "serve_rpc",
    "setup_logging",
    "suppress_exception",
    "zenoh_publisher_kwargs",
]
