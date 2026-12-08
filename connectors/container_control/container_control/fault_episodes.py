"""Track container fault episodes across consecutive Docker snapshots."""

from dataclasses import dataclass
from uuid import uuid4

from keelson.payloads.ContainerHost_pb2 import (
    ContainerHealthStatus,
    ContainerInfo,
    ContainerState,
)

from .model import ContainerSnapshot, parse_docker_time


@dataclass(frozen=True)
class Episode:
    identity: tuple
    probe: tuple[int, int, int] | None
    token: str


def _failed_probe_history(snapshot: ContainerSnapshot) -> list[tuple[int, int, int]]:
    """Docker keeps a bounded, ordered history. Require unambiguous probe times."""
    state = snapshot.attrs.get("State") or {}
    health = state.get("Health")
    log = health.get("Log") if isinstance(health, dict) else None
    if not isinstance(log, list):
        return []

    probes = []
    for row in log:
        if not isinstance(row, dict) or type(row.get("ExitCode")) is not int:
            return []
        end = parse_docker_time(row.get("End"))
        if end is None:
            return []
        probe = (end.seconds, end.nanos, row["ExitCode"])
        if probes and probe[:2] <= probes[-1][:2]:
            return []
        probes.append(probe)
    return probes if probes and probes[-1][2] != 0 else []


class FaultEpisodes:
    """Set IDs on fault snapshots, retaining them only with continuity evidence."""

    def __init__(self) -> None:
        self._episodes: dict[str, Episode] = {}

    def reset(self) -> None:
        self._episodes.clear()

    def update(
        self, snapshots: list[ContainerSnapshot], infos: list[ContainerInfo]
    ) -> None:
        next_episodes = {}
        for snapshot, info in zip(snapshots, infos, strict=True):
            episode = self._episode(snapshot, info)
            if episode is not None:
                next_episodes[info.id] = episode
                info.fault_episode_id = episode.token
        self._episodes = next_episodes

    def _episode(
        self, snapshot: ContainerSnapshot, info: ContainerInfo
    ) -> Episode | None:
        restarting = info.state == ContainerState.CONTAINER_STATE_RESTARTING
        exited = (
            info.state == ContainerState.CONTAINER_STATE_EXITED
            and info.HasField("exit_code")
            and info.exit_code != 0
        )
        unhealthy = (
            info.health == ContainerHealthStatus.CONTAINER_HEALTH_STATUS_UNHEALTHY
        )
        if not info.id or not (restarting or exited or unhealthy):
            return None

        probes = []
        if unhealthy and not (restarting or exited):
            probes = _failed_probe_history(snapshot)
            if not probes or not info.HasField("started_at"):
                return None

        identity = (
            info.name,
            info.state,
            info.health,
            info.started_at.ToNanoseconds() if info.HasField("started_at") else None,
            info.finished_at.ToNanoseconds() if info.HasField("finished_at") else None,
            info.exit_code if info.HasField("exit_code") else None,
            info.restart_count,
        )
        previous = self._episodes.get(info.id)
        continuous = previous is not None and previous.identity == identity
        if continuous and probes:
            # A success between polls clears the acknowledgement even if the
            # current health has already returned to UNHEALTHY.
            continuous = previous.probe in probes and all(
                code != 0 for _, _, code in probes[probes.index(previous.probe) + 1 :]
            )
        token = previous.token if continuous else uuid4().hex
        return Episode(identity, probes[-1] if probes else None, token)
