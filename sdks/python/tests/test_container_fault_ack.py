"""Wire contract and reference vectors for protocols/container_fault_ack.yaml."""

import hashlib

import pytest
from google.protobuf.timestamp_pb2 import Timestamp

import keelson

from keelson import qos
from keelson.payloads.ContainerFaultAcknowledgement_pb2 import (
    ContainerFaultAcknowledgement,
)
from keelson.payloads.ContainerHost_pb2 import ContainerHealthStatus, ContainerState


def canonical_time(value):
    if value is None:
        return ""
    timestamp = Timestamp()
    timestamp.FromJsonString(value)
    timestamp.nanos = timestamp.nanos // 1_000_000 * 1_000_000
    seconds, _, fraction = timestamp.ToJsonString().removesuffix("Z").partition(".")
    return f"{seconds}.{fraction.ljust(3, '0')}Z"


def fault_id(
    health,
    exit_code,
    finished_at,
    restarts,
    container_id,
    state,
    episode,
    started_at="2026-11-05T11:00:00.123456789Z",
):
    parts = [
        "h",
        "s",
        "c",
        ContainerHealthStatus.Name(health),
        "" if exit_code is None else str(exit_code),
        canonical_time(finished_at),
        str(restarts),
        container_id,
        ContainerState.Name(state),
        canonical_time(started_at),
        episode,
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).digest()[:16].hex()


def test_the_subject_resolves_to_its_type():
    assert keelson.is_subject_well_known("container_fault_ack")
    assert (
        keelson.get_subject_schema("container_fault_ack")
        == "keelson.ContainerFaultAcknowledgement"
    )


def test_it_travels_elevated_like_the_handover_record():
    assert qos.profile_name_for("container_fault_ack") == qos.profile_name_for(
        "checklist_handover"
    )


def test_the_record_carries_the_occurrence():
    names = {f.name for f in ContainerFaultAcknowledgement.DESCRIPTOR.fields}
    assert {
        "timestamp",
        "fault_id",
        "host_entity",
        "host_source",
        "container",
        "health",
        "exit_code",
        "finished_at",
        "restart_count",
        "acknowledged",
        "operator_id",
        "container_id",
        "container_state",
        "started_at",
        "fault_episode_id",
        "roc_site",
    } <= names


def test_the_fault_id_is_a_single_string_token():
    field = ContainerFaultAcknowledgement.DESCRIPTOR.fields_by_name["fault_id"]
    assert field.type == field.TYPE_STRING


def test_an_exit_code_of_zero_is_not_an_absent_one():
    record = ContainerFaultAcknowledgement()
    assert not record.HasField("exit_code")
    record.exit_code = 0
    assert record.HasField("exit_code")
    decoded = ContainerFaultAcknowledgement.FromString(record.SerializeToString())
    assert decoded.HasField("exit_code") and decoded.exit_code == 0


UNHEALTHY = ContainerHealthStatus.CONTAINER_HEALTH_STATUS_UNHEALTHY
RUNNING = ContainerState.CONTAINER_STATE_RUNNING
UNHEALTHY_EPISODE = (UNHEALTHY, None, None, 0, "runtime-a", RUNNING, "episode-a")


@pytest.mark.parametrize(
    "values, expected",
    [
        (UNHEALTHY_EPISODE, "1095f518ab2256876ab20d80d8a9e827"),
        (
            (
                ContainerHealthStatus.CONTAINER_HEALTH_STATUS_NONE,
                143,
                "2026-11-05T12:00:00.999999999Z",
                3,
                "runtime-b",
                ContainerState.CONTAINER_STATE_EXITED,
                "episode-b",
            ),
            "f839a5368196db7b436c4123ebb6954c",
        ),
        ((UNHEALTHY, 0, *UNHEALTHY_EPISODE[2:]), "7d73587c1b51bf38e2371562d958d202"),
    ],
)
def test_the_spec_reference_vectors(values, expected):
    assert fault_id(*values) == expected


def test_a_new_occurrence_is_a_new_fault_id():
    original = fault_id(*UNHEALTHY_EPISODE)
    assert fault_id(*UNHEALTHY_EPISODE[:-1], "episode-b") != original
    assert (
        fault_id(*UNHEALTHY_EPISODE[:4], "runtime-b", *UNHEALTHY_EPISODE[5:])
        != original
    )


def test_an_undo_is_a_write_not_a_delete():
    record = ContainerFaultAcknowledgement(
        fault_id="x", acknowledged=False, operator_id="a@ROC-A"
    )
    decoded = ContainerFaultAcknowledgement.FromString(record.SerializeToString())
    assert decoded.acknowledged is False and decoded.operator_id == "a@ROC-A"
