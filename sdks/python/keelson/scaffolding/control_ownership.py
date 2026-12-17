"""Executor side of control ownership (``protocols/control_ownership.yaml``).

An executor groups its resources into control groups (``motion``,
``limits``), each with at most one owner. Only the owner's streams are
connected, and only the owner may call the procedures listed under its group.
Control moves by request and release (with consent), by take (by rank), and
by the executor's reflex when a connected axis stays stale.

The executor writes a ``control:`` config, loaded and checked here once for
every executor::

    config = load_control_config(path)               # raises ControlConfigError
    ownership = ControlOwnership(
        session, base_path=..., entity_id=..., source_id=...,
        config=config, connect=install_mapping,      # (group, mapping | None)
        guard=estop.guard,                           # refuse while latched
        latched=lambda: estop.latched,               # re-checked under the lock
    )
    ownership.serve()
    handler = ownership.gate("vehicle_mission/v1/upload_mission", handler)

``connect(group, mapping)`` is the executor's own: it replaces every stream
connection of ``group`` with ``mapping`` (a ``ControlAxisMapping``), or
removes them all for ``None``. It is called on every transfer, under the
helper's lock, before the new state is published, so the old owner's streams
are gone in the same step as the transfer. It may raise ``ValueError`` to
refuse a mapping.

The executor reports every sample with :meth:`ControlOwnership.sample` and
reads each axis's input with :meth:`ControlOwnership.axis_input` to apply
``on_stale``.

Callers are keelson identities from the ``caller`` attachment
(protocol-specification.md §3.8); ranks match them chunk by chunk.
"""

import collections
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union

import yaml
import zenoh
from google.protobuf.message import DecodeError
from google.protobuf.timestamp_pb2 import Timestamp

import keelson
from keelson.interfaces.ControlOwnership_pb2 import (
    AllowTakeover,
    CancelRequest,
    DeclineRequest,
    ReleaseControl,
    RequestControl,
    TakeControl,
)
from keelson.interfaces.ErrorResponse_pb2 import ErrorResponse
from keelson.interfaces.VehicleControl_pb2 import ControlAxis, ControlAxisMapping
from keelson.payloads.ControlOwnershipEvent_pb2 import ControlOwnershipEvent
from keelson.payloads.ControlOwnershipState_pb2 import ControlOwnershipState
from keelson.payloads.Holder_pb2 import Holder

from .qos_zenoh import declare_publisher_for_subject
from .rpc import RpcOp, RpcServer, serve_rpc

logger = logging.getLogger("keelson.scaffolding.control_ownership")

INTERFACE = "control_ownership"
VERSION = "v1"
SUBJECT = "control_ownership"
EVENT_SUBJECT = "control_ownership_event"

# Procedures that no group may gate: the emergency stop is never restricted
# (spec §1 rule 5), and ownership calls are judged by rank, not by owner.
_NEVER_GATED = ("emergency_stop/", "control_ownership/")
# The deprecated stop is a stop too: anyone may call it, whatever a group's
# wildcard says.
_NEVER_GATED_PROCEDURES = frozenset({"vehicle_lifecycle/v1/emergency_stop"})
_KEY_CHUNK = re.compile(r"[a-z0-9_\-.]+")
_PROCEDURE_RE = re.compile(r"^[a-z0-9_]+/v[1-9][0-9]*/([a-z0-9_]+|\*)$")
_TICK_S = 0.1
_REPLAYS_KEPT = 64

Input = ControlOwnershipState.Axis.Input
OnStale = ControlOwnershipState.Axis.OnStale
Kind = ControlOwnershipEvent.Kind

_ON_STALE = {"hold": OnStale.ON_STALE_HOLD, "neutral": OnStale.ON_STALE_NEUTRAL}


# -- config ---------------------------------------------------------------


class ControlConfigError(ValueError):
    """The ``control:`` config is incomplete or inconsistent. The executor
    must not start."""


@dataclass(frozen=True)
class AxisConfig:
    name: str
    on_stale: int  # OnStale
    stale_after_s: float
    slew_pct_per_s: Optional[float]  # None: no limit


@dataclass(frozen=True)
class FallbackConfig:
    after_s: float
    owner: Optional[str]  # a caller; None: nobody
    mapping: Optional[ControlAxisMapping]


@dataclass(frozen=True)
class GroupConfig:
    name: str
    axes: Mapping[str, AxisConfig]
    procedures: tuple
    fallback: Optional[FallbackConfig]

    def gates(self, procedure: str) -> bool:
        if procedure in _NEVER_GATED_PROCEDURES:
            return False
        iface_version = procedure.rsplit("/", 1)[0]
        return procedure in self.procedures or f"{iface_version}/*" in self.procedures


@dataclass(frozen=True)
class ControlConfig:
    ranks: tuple  # of tuples of entries, highest first
    may_reset: tuple
    groups: Mapping[str, GroupConfig]
    request_timeout_s: float = 30.0

    def rank_of(self, caller: Optional[str]) -> Optional[int]:
        """The tier of ``caller`` (0 is highest), or None if unranked."""
        for tier, entries in enumerate(self.ranks):
            if any(keelson.caller_matches(caller, e) for e in entries):
                return tier
        return None

    def group_for(self, procedure: str) -> Optional[GroupConfig]:
        for group in self.groups.values():
            if group.gates(procedure):
                return group
        return None

    def group_of_axis(self, axis: str) -> Optional[GroupConfig]:
        for group in self.groups.values():
            if axis in group.axes:
                return group
        return None


def _covered(entry: str, entries) -> bool:
    """True if some rank entry covers ``entry`` chunk by chunk."""
    chunks = entry.split("/")
    return any(chunks[: len(e.split("/"))] == e.split("/") for e in entries)


def _exact_axis(name: str, axis: ControlAxis) -> None:
    """One exact stream: a subject, an optional entity_id (default: the
    executor's own) and a source_id, every chunk literal (no wildcards)."""
    if not _KEY_CHUNK.fullmatch(axis.subject):
        raise ValueError(
            f"axis {name!r}: subject must be one exact chunk, got {axis.subject!r}"
        )
    if axis.entity_id and not _KEY_CHUNK.fullmatch(axis.entity_id):
        raise ValueError(
            f"axis {name!r}: entity_id must be one exact chunk, "
            f"got {axis.entity_id!r}"
        )
    if not axis.source_id or not all(
        _KEY_CHUNK.fullmatch(c) for c in axis.source_id.split("/")
    ):
        raise ValueError(
            f"axis {name!r}: source_id must name one exact stream, "
            f"got {axis.source_id!r}"
        )


def check_exact_mapping(mapping: ControlAxisMapping) -> None:
    """Raise ``ValueError`` unless every axis of ``mapping`` names one exact
    stream (as a control config requires)."""
    for name, axis in mapping.axes.items():
        _exact_axis(name, axis)


def _mapping_from_dict(where: str, axes: Mapping) -> ControlAxisMapping:
    mapping = ControlAxisMapping()
    for name, spec in axes.items():
        if not isinstance(spec, Mapping):
            raise ControlConfigError(f"{where}.{name}: expected a mapping")
        unknown = set(spec) - {
            "entity_id",
            "subject",
            "source_id",
            "unipolar",
            "invert",
        }
        if unknown:
            raise ControlConfigError(f"{where}.{name}: unknown keys {sorted(unknown)}")
        axis = ControlAxis(
            entity_id=str(spec.get("entity_id", "")),
            subject=str(spec.get("subject", "")),
            source_id=str(spec.get("source_id", "")),
            unipolar=bool(spec.get("unipolar", False)),
            invert=bool(spec.get("invert", False)),
        )
        try:
            _exact_axis(name, axis)
        except ValueError as exc:
            raise ControlConfigError(f"{where}: {exc}") from None
        mapping.axes[name].CopyFrom(axis)
    return mapping


def _positive(where: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ControlConfigError(f"{where}: expected a positive number, got {value!r}")
    return float(value)


def _check_keys(where: str, spec: Mapping, allowed: set) -> None:
    unknown = set(spec) - allowed
    if unknown:
        raise ControlConfigError(f"{where}: unknown keys {sorted(unknown)}")


def load_control_config(source: Union[str, Path, Mapping[str, Any]]) -> ControlConfig:
    """Load and check a ``control:`` config from a YAML file or a dict (with
    or without the top-level ``control`` key). Raises
    :class:`ControlConfigError` on anything incomplete: the executor must not
    start then."""
    if isinstance(source, (str, Path)):
        try:
            with open(source, "r", encoding="utf-8") as f:
                raw = yaml.safe_load(f)
        except (OSError, yaml.YAMLError) as exc:
            raise ControlConfigError(f"cannot read {source}: {exc}") from None
    else:
        raw = source
    if isinstance(raw, Mapping) and set(raw) == {"control"}:
        raw = raw["control"]
    if not isinstance(raw, Mapping):
        raise ControlConfigError("control config must be a mapping")
    _check_keys("control", raw, {"ranks", "may_reset", "groups", "request_timeout_s"})

    # ranks: entries or lists of equal-ranked entries, highest first
    ranks = []
    seen = set()
    for i, tier in enumerate(raw.get("ranks") or []):
        entries = tuple(tier) if isinstance(tier, list) else (tier,)
        for entry in entries:
            if not keelson.is_valid_caller_entry(entry):
                raise ControlConfigError(
                    f"ranks[{i}]: {entry!r} is not an entity or entity/source"
                )
            if entry in seen:
                raise ControlConfigError(f"ranks: {entry!r} listed twice")
            seen.add(entry)
        ranks.append(entries)
    if not ranks:
        raise ControlConfigError("ranks: at least one entry is required")
    for i, tier in enumerate(ranks):
        for j, other in enumerate(ranks):
            if i == j:
                continue
            for entry in tier:
                if _covered(entry, other):
                    raise ControlConfigError(
                        f"ranks: {entry!r} is covered by an entry of another "
                        f"rank; an entry may sit in one rank only"
                    )
    all_entries = [e for tier in ranks for e in tier]

    may_reset = tuple(raw.get("may_reset") or ())
    if not may_reset:
        raise ControlConfigError(
            "may_reset: at least one entry is required (who may clear a stop)"
        )
    for entry in may_reset:
        if not keelson.is_valid_caller_entry(entry) or not _covered(entry, all_entries):
            raise ControlConfigError(f"may_reset: {entry!r} is not in ranks")

    request_timeout_s = _positive(
        "request_timeout_s", raw.get("request_timeout_s", 30.0)
    )

    groups = {}
    axis_owner = {}
    gated = {}
    raw_groups = raw.get("groups") or {}
    if not isinstance(raw_groups, Mapping) or not raw_groups:
        raise ControlConfigError("groups: at least one group is required")
    for gname, gspec in raw_groups.items():
        where = f"groups.{gname}"
        if not isinstance(gspec, Mapping):
            raise ControlConfigError(f"{where}: expected a mapping")
        _check_keys(where, gspec, {"axes", "procedures", "fallback"})

        axes = {}
        for aname, aspec in (gspec.get("axes") or {}).items():
            awhere = f"{where}.axes.{aname}"
            if not isinstance(aspec, Mapping):
                raise ControlConfigError(f"{awhere}: expected a mapping")
            _check_keys(awhere, aspec, {"on_stale", "stale_after_s", "slew_pct_per_s"})
            if aspec.get("on_stale") not in _ON_STALE:
                raise ControlConfigError(
                    f"{awhere}.on_stale: must be hold or neutral, written out"
                )
            if "stale_after_s" not in aspec:
                raise ControlConfigError(f"{awhere}.stale_after_s: required")
            if aname in axis_owner:
                raise ControlConfigError(
                    f"{awhere}: axis also in group {axis_owner[aname]!r}"
                )
            axis_owner[aname] = gname
            slew = aspec.get("slew_pct_per_s")
            axes[aname] = AxisConfig(
                name=aname,
                on_stale=_ON_STALE[aspec["on_stale"]],
                stale_after_s=_positive(
                    f"{awhere}.stale_after_s", aspec["stale_after_s"]
                ),
                slew_pct_per_s=(
                    None
                    if slew is None
                    else _positive(f"{awhere}.slew_pct_per_s", slew)
                ),
            )

        procedures = tuple(gspec.get("procedures") or ())
        for proc in procedures:
            if not isinstance(proc, str) or not _PROCEDURE_RE.match(proc):
                raise ControlConfigError(
                    f"{where}.procedures: {proc!r} is not interface/vN/procedure"
                )
            if proc.startswith(_NEVER_GATED) or proc in _NEVER_GATED_PROCEDURES:
                raise ControlConfigError(f"{where}.procedures: {proc!r} is never gated")
            iface_version = proc.rsplit("/", 1)[0]
            for other in (proc, f"{iface_version}/*"):
                if other in gated and gated[other] != gname:
                    raise ControlConfigError(
                        f"{where}.procedures: {proc!r} is also gated by group "
                        f"{gated[other]!r}"
                    )
            if proc.endswith("/*"):
                for other, og in gated.items():
                    if og != gname and other.startswith(iface_version + "/"):
                        raise ControlConfigError(
                            f"{where}.procedures: {proc!r} overlaps {other!r} "
                            f"in group {og!r}"
                        )
            gated[proc] = gname

        fallback = None
        fspec = gspec.get("fallback")
        if fspec is not None:
            fwhere = f"{where}.fallback"
            if not isinstance(fspec, Mapping):
                raise ControlConfigError(f"{fwhere}: expected a mapping")
            _check_keys(fwhere, fspec, {"after_s", "owner", "mapping"})
            if "owner" not in fspec:
                raise ControlConfigError(
                    f"{fwhere}.owner: required (write none for nobody)"
                )
            owner = fspec["owner"]
            if owner in (None, "none"):
                owner = None
            elif not keelson.is_valid_caller(owner):
                raise ControlConfigError(
                    f"{fwhere}.owner: {owner!r} is not an entity/source"
                )
            elif not _covered(owner, all_entries):
                raise ControlConfigError(f"{fwhere}.owner: {owner!r} is not in ranks")
            mapping = None
            if fspec.get("mapping"):
                if owner is None:
                    raise ControlConfigError(f"{fwhere}.mapping: needs an owner")
                mapping = _mapping_from_dict(f"{fwhere}.mapping", fspec["mapping"])
                stray = set(mapping.axes) - set(axes)
                if stray:
                    raise ControlConfigError(
                        f"{fwhere}.mapping: axes {sorted(stray)} not in the group"
                    )
            fallback = FallbackConfig(
                after_s=_positive(f"{fwhere}.after_s", fspec.get("after_s")),
                owner=owner,
                mapping=mapping,
            )
        if axes:
            if fallback is None:
                raise ControlConfigError(
                    f"{where}.fallback: required for a group with axes"
                )
            for axis in axes.values():
                if axis.stale_after_s >= fallback.after_s:
                    raise ControlConfigError(
                        f"{where}.axes.{axis.name}.stale_after_s must be shorter "
                        f"than fallback.after_s"
                    )
        groups[gname] = GroupConfig(
            name=gname, axes=axes, procedures=procedures, fallback=fallback
        )

    return ControlConfig(
        ranks=tuple(ranks),
        may_reset=may_reset,
        groups=groups,
        request_timeout_s=request_timeout_s,
    )


# -- runtime --------------------------------------------------------------


class _Refused(Exception):
    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code
        self.text = text


@dataclass
class _Pending:
    requester: Holder
    request_id: str
    expires_at: float  # wall clock, published
    deadline: float  # monotonic, decides
    mapping: Optional[ControlAxisMapping]


@dataclass
class _GroupState:
    config: GroupConfig
    owner: Optional[Holder] = None
    since: float = 0.0
    takeover_allowed: bool = False
    pending: Optional[_Pending] = None
    mapping: Optional[ControlAxisMapping] = None
    connected_at: float = 0.0  # monotonic
    inputs: dict = field(default_factory=dict)  # axis -> (Input, wall since)
    replies: collections.OrderedDict = field(default_factory=collections.OrderedDict)


def _ts(seconds: float) -> Timestamp:
    ts = Timestamp()
    ts.FromNanoseconds(int(seconds * 1e9))
    return ts


def _holder(caller: str, operator: Optional[str] = None) -> Holder:
    return Holder(caller=caller, operator=operator or "")


class ControlOwnership:
    """Keeps and enforces who controls each control group of one executor,
    serves ``control_ownership/v1`` and publishes ``control_ownership`` per
    group and ``control_ownership_event``. Starts with no owner."""

    def __init__(
        self,
        session: zenoh.Session,
        *,
        base_path: str,
        entity_id: str,
        source_id: str,
        config: ControlConfig,
        connect: Callable[[str, Optional[ControlAxisMapping]], None],
        guard: Optional[Callable] = None,
        latched: Optional[Callable[[], bool]] = None,
        snapshot_period_s: float = 5.0,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self._session = session
        self._base_path = base_path
        self._entity_id = entity_id
        self._source_id = source_id
        self.config = config
        self._connect = connect
        self._guard = guard
        self._latched = latched or (lambda: False)
        self._snapshot_period_s = snapshot_period_s
        self._log = log or logger

        self._lock = threading.RLock()
        self._publish_lock = threading.Lock()
        self._groups = {name: _GroupState(g) for name, g in config.groups.items()}
        self._last_sample: dict = {}  # axis -> monotonic

        self._publishers: dict = {}
        self._event_publisher = None
        self._server: Optional[RpcServer] = None
        self._closed = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_snapshot = 0.0

    # -- executor API -----------------------------------------------------

    def gate(self, procedure: str, handler: Callable[[RpcOp], None]):
        """Wrap an RPC handler so only the owner of the group listing
        ``procedure`` (``interface/vN/name``) may call it. Procedures no group
        lists are returned unchanged."""
        group = self.config.group_for(procedure)
        if group is None:
            return handler

        def gated(op: RpcOp) -> None:
            with self._lock:
                owner = self._groups[group.name].owner
                allowed = owner is not None and op.caller == owner.caller
            if not allowed:
                text = (
                    f"{procedure}: caller {op.caller or '(none)'} is not the owner "
                    f"of {group.name}"
                )
                if op.caller is not None and self.config.rank_of(op.caller) is not None:
                    self._event(Kind.KIND_REFUSED, group.name, by=op, reason=text)
                else:
                    self._log.info("[control] %s refused: %s", group.name, text)
                op.reply_err(text, ErrorResponse.Code.PERMISSION_DENIED)
                return
            handler(op)

        return gated

    def group_for(self, procedure: str) -> Optional[str]:
        group = self.config.group_for(procedure)
        return None if group is None else group.name

    def is_owner(self, group: str, caller: Optional[str]) -> bool:
        with self._lock:
            owner = self._groups[group].owner
            return owner is not None and caller is not None and owner.caller == caller

    def may_reset(self, op: RpcOp) -> bool:
        """For ``EmergencyStopLatch(may_reset=...)``."""
        return any(keelson.caller_matches(op.caller, e) for e in self.config.may_reset)

    def set_mapping(
        self, group: str, mapping: Optional[ControlAxisMapping], caller: str
    ) -> None:
        """Replace the connections of ``group`` on the owner's behalf (e.g.
        from a gated ``set_control_mapping``). Raises ``PermissionError`` if
        ``caller`` is no longer the owner, ``ValueError`` on a bad mapping."""
        with self._lock:
            if not self.is_owner(group, caller):
                raise PermissionError(f"{caller} is not the owner of {group}")
            self._install(self._groups[group], mapping)
        self._publish(group)

    def disconnect_all(self) -> None:
        """Remove every connection made by an act (the emergency stop's
        cut). Owners are unchanged. The fallback mapping, held by the
        fallback owner, is config and stays (spec §1 rule 6): the output gate
        blocks it while latched, and it drives again after the reset."""
        with self._lock:
            for state in self._groups.values():
                fallback = state.config.fallback
                if (
                    fallback is not None
                    and fallback.mapping is not None
                    and state.mapping is fallback.mapping
                ):
                    continue
                if state.config.axes:
                    try:
                        self._install(state, None)
                    except Exception:
                        self._log.exception(
                            "disconnect of %s failed", state.config.name
                        )
        for name in self._groups:
            self._publish(name)

    def sample(self, axis: str) -> None:
        """Report a sample on a connected axis. Cheap; call on every one."""
        self._last_sample[axis] = time.monotonic()

    def axis_input(self, axis: str, now: Optional[float] = None) -> int:
        """``INPUT_NONE``, ``INPUT_LIVE`` or ``INPUT_STALE`` for ``axis``."""
        group = self.config.group_of_axis(axis)
        if group is None:
            return Input.INPUT_NONE
        state = self._groups[group.name]
        mapping = state.mapping
        if mapping is None or axis not in mapping.axes:
            return Input.INPUT_NONE
        now = time.monotonic() if now is None else now
        last = max(self._last_sample.get(axis, 0.0), state.connected_at)
        if now - last > group.axes[axis].stale_after_s:
            return Input.INPUT_STALE
        return Input.INPUT_LIVE

    def state(self, group: str) -> ControlOwnershipState:
        with self._lock:
            return self._state_locked(self._groups[group])

    # -- lifecycle --------------------------------------------------------

    def serve(self) -> None:
        for name in self._groups:
            key = keelson.construct_pubsub_key(
                self._base_path, self._entity_id, SUBJECT, f"{self._source_id}/{name}"
            )
            self._publishers[name] = declare_publisher_for_subject(
                self._session, key, SUBJECT
            )
        event_key = keelson.construct_pubsub_key(
            self._base_path, self._entity_id, EVENT_SUBJECT, self._source_id
        )
        self._event_publisher = declare_publisher_for_subject(
            self._session, event_key, EVENT_SUBJECT
        )
        handlers = {
            "request": self._handle_request,
            "decline": self._handle_decline,
            "cancel": self._handle_cancel,
            "release": self._handle_release,
            "allow_takeover": self._handle_allow_takeover,
            "take": self._handle_take,
        }
        if self._guard is not None:
            handlers = {k: self._guard(v) for k, v in handlers.items()}
        self._server = serve_rpc(
            self._session,
            base_path=self._base_path,
            entity_id=self._entity_id,
            responder_id=self._source_id,
            interface=INTERFACE,
            version=VERSION,
            handlers=handlers,
            log=self._log,
        )
        for name in self._groups:
            self._publish(name)
        self._last_snapshot = time.monotonic()
        self._thread = threading.Thread(
            target=self._tick_loop, name="control-ownership", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._closed.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self._server is not None:
            for q in self._server.queryables:
                try:
                    q.undeclare()
                except Exception:
                    pass
            if self._server.liveliness_token is not None:
                try:
                    self._server.liveliness_token.undeclare()
                except Exception:
                    pass
        for pub in [*self._publishers.values(), self._event_publisher]:
            if pub is not None:
                try:
                    pub.undeclare()
                except Exception:
                    pass

    # -- transfers --------------------------------------------------------

    def _install(self, state: _GroupState, mapping: Optional[ControlAxisMapping]):
        """Connect ``mapping`` (or nothing) to the group. Under the lock."""
        if mapping is not None and not mapping.axes:
            mapping = None
        if mapping is not None:
            stray = set(mapping.axes) - set(state.config.axes)
            if stray:
                raise ValueError(
                    f"axes {sorted(stray)} are not in group {state.config.name}"
                )
            for name, axis in mapping.axes.items():
                _exact_axis(name, axis)
        if mapping is not None and self._latched():
            # A call that passed the guard before a STOP latched: connect
            # nothing, so the reset restores nothing (spec §1 rule 6).
            mapping = None
        try:
            if state.config.axes or mapping is not None:
                self._connect(state.config.name, mapping)
        except ValueError:
            raise  # refused before anything changed
        except Exception:
            # Failed part-way: leave nothing connected rather than a mix.
            self._log.exception(
                "connect of %s failed; disconnecting", state.config.name
            )
            state.mapping = None
            try:
                self._connect(state.config.name, None)
            finally:
                self._reset_inputs(state)
            raise
        state.mapping = mapping
        self._reset_inputs(state)

    def _reset_inputs(self, state: _GroupState) -> None:
        """A fresh connection starts with no samples: it counts as live for
        stale_after_s, and the old stream's input state is gone."""
        now = time.monotonic()
        wall = time.time()
        state.connected_at = now
        for axis in state.config.axes:
            self._last_sample.pop(axis, None)
            state.inputs[axis] = (self.axis_input(axis, now), wall)

    def _transfer(
        self,
        state: _GroupState,
        kind: int,
        to: Optional[Holder],
        mapping: Optional[ControlAxisMapping],
        *,
        by: Optional[RpcOp] = None,
        request_id: str = "",
        reason: str = "",
    ) -> None:
        """Move control of a group. Under the lock. The mapping is installed
        first: if it is refused (``ValueError``) nothing changes."""
        self._install(state, mapping)
        before = state.owner
        state.owner = to
        state.since = time.time()
        state.takeover_allowed = False
        dropped = state.pending
        state.pending = None
        self._event(
            kind,
            state.config.name,
            before=before,
            after=to,
            by=by,
            request_id=request_id,
            reason=reason,
        )
        if dropped is not None and (
            to is None or dropped.requester.caller != to.caller
        ):
            self._event(
                Kind.KIND_EXPIRED,
                state.config.name,
                request_id=dropped.request_id,
                reason="control moved",
            )

    # -- handlers ---------------------------------------------------------

    def _call(self, op: RpcOp, request_type, body) -> None:
        """Common part of every control_ownership/v1 call: parse, check the
        request_id, group and caller, replay a repeated call, run ``body``
        under the lock and reply with the group's state."""
        request = request_type()
        try:
            request.ParseFromString(op.request_bytes)
        except DecodeError:
            op.reply_err("undecodable request", ErrorResponse.Code.INVALID_ARGUMENT)
            return
        if not request.request_id:
            op.reply_err("request_id is required", ErrorResponse.Code.INVALID_ARGUMENT)
            return
        state = self._groups.get(request.group)
        if state is None:
            op.reply_err(
                f"unknown group {request.group!r}", ErrorResponse.Code.INVALID_ARGUMENT
            )
            return
        # Callers outside ranks are refused before anything is recorded: no
        # replay entry and no event, so they cannot flush the replay table
        # or flood the event history. The RPC audit log has them.
        if op.caller is None or self.config.rank_of(op.caller) is None:
            op.reply_err(
                (
                    "no caller"
                    if op.caller is None
                    else f"caller {op.caller} is not in ranks"
                ),
                ErrorResponse.Code.PERMISSION_DENIED,
            )
            return
        replay_key = (op.procedure, request.request_id, op.caller)
        with self._lock:
            replay = state.replies.get(replay_key)
            if replay is None:
                try:
                    if self._latched():
                        raise _Refused(
                            ErrorResponse.Code.INVALID_STATE, "emergency stop latched"
                        )
                    body(state, request, op)
                    replay = (True, self._state_locked(state).SerializeToString())
                except _Refused as exc:
                    replay = (False, (exc.text, exc.code))
                    self._event(
                        Kind.KIND_REFUSED,
                        state.config.name,
                        by=op,
                        request_id=request.request_id,
                        reason=f"{op.procedure}: {exc.text}",
                    )
                except ValueError as exc:
                    replay = (False, (str(exc), ErrorResponse.Code.INVALID_ARGUMENT))
                except Exception as exc:
                    # connect failed part-way; _install left nothing connected.
                    replay = (
                        False,
                        (f"connect failed: {exc}", ErrorResponse.Code.UNSPECIFIED),
                    )
                state.replies[replay_key] = replay
                while len(state.replies) > _REPLAYS_KEPT:
                    state.replies.popitem(last=False)
        self._publish(state.config.name)
        ok, value = replay
        if ok:
            op.reply_ok(value)
        else:
            op.reply_err(*value)

    def _owner_only(self, state: _GroupState, op: RpcOp) -> None:
        if state.owner is None or state.owner.caller != op.caller:
            raise _Refused(
                ErrorResponse.Code.INVALID_STATE,
                f"caller {op.caller} is not the owner of {state.config.name}",
            )

    def _handle_request(self, op: RpcOp) -> None:
        def body(state: _GroupState, req: RequestControl, op: RpcOp) -> None:
            if state.owner is not None and state.owner.caller == op.caller:
                raise _Refused(ErrorResponse.Code.INVALID_STATE, "already the owner")
            mapping = req.mapping if req.HasField("mapping") else None
            if state.owner is None or state.takeover_allowed:
                self._transfer(
                    state,
                    Kind.KIND_HANDOVER,
                    _holder(op.caller, op.operator),
                    mapping,
                    by=op,
                    request_id=req.request_id,
                )
                return
            if state.pending is not None:
                raise _Refused(
                    ErrorResponse.Code.INVALID_STATE, "another request is pending"
                )
            if mapping is not None:
                # Checked now, so a bad mapping is refused before it waits.
                for name, axis in mapping.axes.items():
                    if name not in state.config.axes:
                        raise ValueError(f"axis {name!r} is not in the group")
                    _exact_axis(name, axis)
            timeout = req.timeout_s
            if not (0 < timeout <= self.config.request_timeout_s):
                timeout = self.config.request_timeout_s
            state.pending = _Pending(
                requester=_holder(op.caller, op.operator),
                request_id=req.request_id,
                expires_at=time.time() + timeout,
                deadline=time.monotonic() + timeout,
                mapping=mapping,
            )

        self._call(op, RequestControl, body)

    def _handle_decline(self, op: RpcOp) -> None:
        def body(state: _GroupState, req: DeclineRequest, op: RpcOp) -> None:
            self._owner_only(state, op)
            pending = state.pending
            if pending is None or pending.request_id != req.pending_request_id:
                raise _Refused(
                    ErrorResponse.Code.INVALID_STATE, "no such pending request"
                )
            state.pending = None
            self._event(
                Kind.KIND_DECLINED,
                state.config.name,
                by=op,
                request_id=pending.request_id,
                reason=req.reason,
            )

        self._call(op, DeclineRequest, body)

    def _handle_cancel(self, op: RpcOp) -> None:
        def body(state: _GroupState, req: CancelRequest, op: RpcOp) -> None:
            pending = state.pending
            if (
                pending is None
                or pending.request_id != req.pending_request_id
                or pending.requester.caller != op.caller
            ):
                raise _Refused(
                    ErrorResponse.Code.INVALID_STATE, "no such pending request"
                )
            state.pending = None
            self._event(
                Kind.KIND_CANCELLED,
                state.config.name,
                by=op,
                request_id=pending.request_id,
            )

        self._call(op, CancelRequest, body)

    def _handle_release(self, op: RpcOp) -> None:
        def body(state: _GroupState, req: ReleaseControl, op: RpcOp) -> None:
            self._owner_only(state, op)
            if req.to:
                pending = state.pending
                if pending is None or pending.requester.caller != req.to:
                    raise _Refused(
                        ErrorResponse.Code.INVALID_STATE,
                        f"{req.to} has no pending request",
                    )
                self._transfer(
                    state,
                    Kind.KIND_HANDOVER,
                    pending.requester,
                    pending.mapping,
                    by=op,
                    request_id=pending.request_id,
                )
                return
            fallback = state.config.fallback
            to = None
            mapping = None
            if (
                fallback is not None
                and fallback.owner is not None
                and fallback.owner != op.caller
            ):
                to = _holder(fallback.owner)
                mapping = fallback.mapping
            self._transfer(
                state,
                Kind.KIND_RELEASE,
                to,
                mapping,
                by=op,
                request_id=req.request_id,
            )

        self._call(op, ReleaseControl, body)

    def _handle_allow_takeover(self, op: RpcOp) -> None:
        def body(state: _GroupState, req: AllowTakeover, op: RpcOp) -> None:
            self._owner_only(state, op)
            state.takeover_allowed = req.allowed

        self._call(op, AllowTakeover, body)

    def _handle_take(self, op: RpcOp) -> None:
        def body(state: _GroupState, req: TakeControl, op: RpcOp) -> None:
            to_caller = req.to or op.caller
            if not keelson.is_valid_caller(to_caller):
                raise ValueError(f"to: {to_caller!r} is not an entity/source")
            if self.config.rank_of(to_caller) is None:
                raise _Refused(
                    ErrorResponse.Code.PERMISSION_DENIED,
                    f"{to_caller} is not in ranks",
                )
            if state.owner is not None:
                if state.owner.caller == to_caller:
                    raise _Refused(
                        ErrorResponse.Code.INVALID_STATE, f"{to_caller} is the owner"
                    )
                mine = self.config.rank_of(op.caller)
                theirs = self.config.rank_of(state.owner.caller)
                if theirs is not None and not mine < theirs:
                    raise _Refused(
                        ErrorResponse.Code.PERMISSION_DENIED,
                        f"caller {op.caller} does not rank above the owner "
                        f"{state.owner.caller}; request instead",
                    )
            mapping = req.mapping if req.HasField("mapping") else None
            fallback = state.config.fallback
            if (
                mapping is None
                and fallback is not None
                and fallback.owner == to_caller
                and fallback.mapping is not None
            ):
                mapping = fallback.mapping
            to = _holder(to_caller, op.operator if to_caller == op.caller else None)
            self._transfer(
                state,
                Kind.KIND_TAKEOVER,
                to,
                mapping,
                by=op,
                request_id=req.request_id,
                reason=req.reason,
            )

        self._call(op, TakeControl, body)

    # -- tick: input state, reflex, expiry, snapshots ---------------------

    def _tick_loop(self) -> None:
        while not self._closed.wait(_TICK_S):
            try:
                self._tick()
            except Exception:
                self._log.exception("control ownership tick failed")

    def _tick(self, now: Optional[float] = None, wall: Optional[float] = None):
        now = time.monotonic() if now is None else now
        wall = time.time() if wall is None else wall
        changed = set()
        with self._lock:
            for state in self._groups.values():
                name = state.config.name
                # inputs
                for axis in state.config.axes:
                    current = self.axis_input(axis, now)
                    previous = state.inputs.get(axis, (Input.INPUT_NONE, 0.0))[0]
                    if current != previous:
                        state.inputs[axis] = (current, wall)
                        changed.add(name)
                        if current == Input.INPUT_STALE:
                            self._event(Kind.KIND_STALE, name, reason=axis)
                        elif current == Input.INPUT_LIVE and (
                            previous == Input.INPUT_STALE
                        ):
                            self._event(Kind.KIND_LIVE, name, reason=axis)
                # reflex
                fallback = state.config.fallback
                already_fallback = (
                    fallback is not None
                    and fallback.owner is not None
                    and state.owner is not None
                    and state.owner.caller == fallback.owner
                )
                if (
                    fallback is not None
                    and state.mapping is not None
                    and not already_fallback
                ):
                    silent = [
                        axis
                        for axis in state.mapping.axes
                        if now
                        - max(self._last_sample.get(axis, 0.0), state.connected_at)
                        > fallback.after_s
                    ]
                    if silent:
                        to = None if fallback.owner is None else _holder(fallback.owner)
                        reason = f"no input on {', '.join(sorted(silent))}"
                        try:
                            self._transfer(
                                state,
                                Kind.KIND_REFLEX,
                                to,
                                fallback.mapping,
                                reason=reason,
                            )
                        except Exception:
                            self._log.exception(
                                "fallback mapping of %s refused; nothing connected",
                                name,
                            )
                            # Control still moves, with nothing connected, so
                            # the reflex does not retry on every tick.
                            try:
                                self._transfer(
                                    state,
                                    Kind.KIND_REFLEX,
                                    to,
                                    None,
                                    reason=reason + "; fallback mapping refused",
                                )
                            except Exception:
                                self._log.exception("disconnect of %s failed", name)
                                state.owner = to
                                state.mapping = None
                        changed.add(name)
                # expiry
                if state.pending is not None and now >= state.pending.deadline:
                    self._event(
                        Kind.KIND_EXPIRED, name, request_id=state.pending.request_id
                    )
                    state.pending = None
                    changed.add(name)
        if now - self._last_snapshot >= self._snapshot_period_s:
            self._last_snapshot = now
            changed = set(self._groups)
        for name in changed:
            self._publish(name)

    # -- publishing -------------------------------------------------------

    def _state_locked(self, state: _GroupState) -> ControlOwnershipState:
        cfg = state.config
        msg = ControlOwnershipState(
            group=cfg.name, takeover_allowed=state.takeover_allowed
        )
        if state.owner is not None:
            msg.owner.CopyFrom(state.owner)
            msg.since.CopyFrom(_ts(state.since))
        if state.pending is not None:
            msg.pending.requester.CopyFrom(state.pending.requester)
            msg.pending.request_id = state.pending.request_id
            msg.pending.expires_at.CopyFrom(_ts(state.pending.expires_at))
        for name, axis in cfg.axes.items():
            entry = msg.axes.add(name=name, on_stale=axis.on_stale)
            if state.mapping is not None and name in state.mapping.axes:
                cfg_axis = state.mapping.axes[name]
                entry.source_key = keelson.construct_pubsub_key(
                    self._base_path,
                    cfg_axis.entity_id or self._entity_id,
                    cfg_axis.subject,
                    cfg_axis.source_id,
                )
            current, since = state.inputs.get(name, (Input.INPUT_NONE, 0.0))
            entry.input = current
            if since:
                entry.input_since.CopyFrom(_ts(since))
        if cfg.fallback is not None:
            msg.fallback_after_s = cfg.fallback.after_s
            if cfg.fallback.owner is not None:
                msg.fallback_owner.CopyFrom(_holder(cfg.fallback.owner))
        return msg

    def _publish(self, group: str) -> None:
        pub = self._publishers.get(group)
        if pub is None:
            return
        with self._publish_lock:
            try:
                pub.put(keelson.enclose(self.state(group).SerializeToString()))
            except Exception:
                self._log.exception("Failed to publish %s/%s", SUBJECT, group)

    def _event(
        self,
        kind: int,
        group: str,
        *,
        before: Optional[Holder] = None,
        after: Optional[Holder] = None,
        by: Optional[RpcOp] = None,
        request_id: str = "",
        reason: str = "",
    ) -> None:
        event = ControlOwnershipEvent(
            group=group, kind=kind, request_id=request_id, reason=reason
        )
        if before is not None:
            getattr(event, "from").CopyFrom(before)
        if after is not None:
            event.to.CopyFrom(after)
        if by is not None and by.caller is not None:
            event.by.CopyFrom(_holder(by.caller, by.operator))
        self._log.info(
            "[control] %s %s %s%s",
            group,
            ControlOwnershipEvent.Kind.Name(kind),
            reason,
            f" by {by.caller}" if by is not None and by.caller else "",
        )
        if self._event_publisher is None:
            return
        try:
            self._event_publisher.put(keelson.enclose(event.SerializeToString()))
        except Exception:
            self._log.exception("Failed to publish %s", EVENT_SUBJECT)
