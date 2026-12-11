"""Executor side of the emergency stop (``emergency_stop/v1``).

An executor that drives equipment holds one :class:`EmergencyStopLatch`. The
latch serves ``emergency_stop/v1`` (``stop`` and ``reset``), publishes the
executor's ``emergency_stop_state`` on every change and periodically, and
guards the executor's own acts so they are refused while latched.

The executor supplies only ``cut``: what stopping means for its equipment
(for an autopilot: drop the stream connections and disarm). See
``protocols/emergency_stop.yaml`` for the rules.

    latch = EmergencyStopLatch(session, base_path=realm, entity_id=entity,
                               source_id=source, cut=cut_outputs)
    latch.serve()
    handlers = {"arm": latch.guard(handle_arm), ...}
    ...
    latch.close()
"""

import logging
import threading
from typing import Callable, Optional

import zenoh

import keelson
from keelson.interfaces.EmergencyStop_pb2 import ResetRequest, StopRequest
from keelson.interfaces.ErrorResponse_pb2 import ErrorResponse
from keelson.payloads.EmergencyStopState_pb2 import EmergencyStopState

from .qos_zenoh import declare_publisher_for_subject
from .rpc import RpcOp, RpcServer, serve_rpc

logger = logging.getLogger(__name__)

INTERFACE = "emergency_stop"
VERSION = "v1"
SUBJECT = "emergency_stop_state"

_LATCHED_DESCRIPTION = "emergency stop latched"


class EmergencyStopLatch:
    """The emergency stop latch of one executor.

    ``cut`` is called on every STOP, after the latch is set, so acts are
    already refused while it runs. A STOP while latched runs it again: that is
    how a stopper retries a cut that did not take. ``cut`` must therefore be
    safe to repeat. An exception from ``cut`` is logged and the latch stays
    set.

    :meth:`guard` refuses calls that arrive while latched; it cannot stop a
    call that passed the guard just before the STOP. An executor must also
    gate its output path on :attr:`latched` (for example: send nothing to the
    actuators while latched), so nothing reaches the equipment after a STOP.
    """

    def __init__(
        self,
        session: zenoh.Session,
        *,
        base_path: str,
        entity_id: str,
        source_id: str,
        cut: Callable[[], None],
        snapshot_period_s: float = 5.0,
        log: Optional[logging.Logger] = None,
        may_reset: Optional[Callable[[RpcOp], bool]] = None,
    ) -> None:
        self._session = session
        self._base_path = base_path
        self._entity_id = entity_id
        self._source_id = source_id
        self._cut = cut
        # Who may clear a stop, judged from the reset call (its caller). None:
        # anyone. Control ownership supplies it from its `may_reset` list.
        self.may_reset = may_reset
        self._snapshot_period_s = snapshot_period_s
        self._log = log or logger

        self._lock = threading.Lock()
        # Serialises read-and-put so the last sample on the wire is the
        # current state, whatever order concurrent changes publish in.
        self._publish_lock = threading.Lock()
        self._state = EmergencyStopState(state=EmergencyStopState.STATE_CLEAR)

        self._publisher = None
        self._server: Optional[RpcServer] = None
        self._closed = threading.Event()
        self._snapshot_thread: Optional[threading.Thread] = None

    # -- state ------------------------------------------------------------

    @property
    def latched(self) -> bool:
        with self._lock:
            return self._state.state == EmergencyStopState.STATE_LATCHED

    def state(self) -> EmergencyStopState:
        """A copy of the current state."""
        with self._lock:
            return EmergencyStopState(
                state=self._state.state, request_id=self._state.request_id
            )

    def trigger(self, request_id: str) -> EmergencyStopState:
        """Latch for ``request_id``. For RPC handlers and for legacy entry
        points such as ``vehicle_lifecycle/v1/emergency_stop``."""
        if not request_id:
            raise ValueError("request_id must not be empty")
        with self._lock:
            changed = (
                self._state.state != EmergencyStopState.STATE_LATCHED
                or self._state.request_id != request_id
            )
            self._state = EmergencyStopState(
                state=EmergencyStopState.STATE_LATCHED, request_id=request_id
            )
        if changed:
            self._log.warning("Emergency stop latched (request_id=%s)", request_id)
            self._publish()
        try:
            self._cut()
        except Exception:
            self._log.exception("Emergency stop cut failed; latch stays set")
        return self.state()

    def reset(self, request_id: str) -> EmergencyStopState:
        """Clear the latch if ``request_id`` names the latched STOP.

        Raises :class:`LatchMismatch` if a different STOP is latched. A reset
        while clear changes nothing.
        """
        with self._lock:
            if self._state.state != EmergencyStopState.STATE_LATCHED:
                return EmergencyStopState(state=self._state.state)
            if self._state.request_id != request_id:
                raise LatchMismatch(self._state.request_id)
            self._state = EmergencyStopState(state=EmergencyStopState.STATE_CLEAR)
        self._log.warning("Emergency stop reset (request_id=%s)", request_id)
        self._publish()
        return self.state()

    # -- guarding acts ----------------------------------------------------

    def guard(self, handler: Callable[[RpcOp], None]) -> Callable[[RpcOp], None]:
        """Wrap an RPC handler so it is refused with INVALID_STATE while
        latched."""

        def _guarded(op: RpcOp) -> None:
            if self.latched:
                op.reply_err(_LATCHED_DESCRIPTION, ErrorResponse.Code.INVALID_STATE)
                return
            handler(op)

        return _guarded

    # -- serving ----------------------------------------------------------

    def serve(self) -> None:
        """Serve ``emergency_stop/v1``, publish the initial state and start
        the periodic snapshot."""
        key = keelson.construct_pubsub_key(
            self._base_path, self._entity_id, SUBJECT, self._source_id
        )
        self._publisher = declare_publisher_for_subject(self._session, key, SUBJECT)
        self._server = serve_rpc(
            self._session,
            base_path=self._base_path,
            entity_id=self._entity_id,
            responder_id=self._source_id,
            interface=INTERFACE,
            version=VERSION,
            handlers={"stop": self._handle_stop, "reset": self._handle_reset},
            log=self._log,
        )
        self._publish()
        self._snapshot_thread = threading.Thread(
            target=self._snapshot_loop, name="emergency-stop-snapshot", daemon=True
        )
        self._snapshot_thread.start()

    def close(self) -> None:
        self._closed.set()
        if self._snapshot_thread is not None:
            self._snapshot_thread.join(timeout=self._snapshot_period_s + 1.0)
        if self._server is not None:
            for queryable in self._server.queryables:
                try:
                    queryable.undeclare()
                except Exception:
                    self._log.debug("undeclare failed", exc_info=True)
            if self._server.liveliness_token is not None:
                try:
                    self._server.liveliness_token.undeclare()
                except Exception:
                    self._log.debug("undeclare failed", exc_info=True)
        if self._publisher is not None:
            try:
                self._publisher.undeclare()
            except Exception:
                self._log.debug("undeclare failed", exc_info=True)

    # -- internals --------------------------------------------------------

    def _handle_stop(self, op: RpcOp) -> None:
        request = StopRequest()
        request.ParseFromString(op.request_bytes)
        if not request.request_id:
            op.reply_err("request_id is required", ErrorResponse.Code.INVALID_ARGUMENT)
            return
        op.reply_ok(self.trigger(request.request_id))

    def _handle_reset(self, op: RpcOp) -> None:
        if self.may_reset is not None and not self.may_reset(op):
            op.reply_err(
                f"caller {op.caller or '(none)'} may not reset this executor",
                ErrorResponse.Code.PERMISSION_DENIED,
            )
            return
        request = ResetRequest()
        request.ParseFromString(op.request_bytes)
        try:
            op.reply_ok(self.reset(request.request_id))
        except LatchMismatch as exc:
            op.reply_err(
                f"latched by a different stop (request_id={exc.latched_request_id})",
                ErrorResponse.Code.INVALID_STATE,
            )

    def _publish(self) -> None:
        if self._publisher is None:
            return
        with self._publish_lock:
            try:
                self._publisher.put(keelson.enclose(self.state().SerializeToString()))
            except Exception:
                self._log.exception("Failed to publish %s", SUBJECT)

    def _snapshot_loop(self) -> None:
        while not self._closed.wait(self._snapshot_period_s):
            self._publish()


class LatchMismatch(Exception):
    """A reset named a STOP other than the latched one."""

    def __init__(self, latched_request_id: str) -> None:
        super().__init__(latched_request_id)
        self.latched_request_id = latched_request_id
