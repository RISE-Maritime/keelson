import { BinaryWriter } from "@bufbuild/protobuf/wire";
import { ContainerInfo as RpcContainerInfo } from "./interfaces/ContainerHost";
import { ContainerFaultAcknowledgement } from "./payloads/ContainerFaultAcknowledgement";
import { ContainerInfo } from "./payloads/ContainerHost";

test("container fault timestamps truncate the final nanoseconds of a second", () => {
    const seconds = Date.parse("2026-11-05T12:00:00Z") / 1000;
    const finish = new BinaryWriter()
        .uint32(66).fork().uint32(8).int64(seconds).uint32(16).int32(999999999).join()
        .finish();

    for (const codec of [ContainerInfo, RpcContainerInfo, ContainerFaultAcknowledgement]) {
        expect(codec.decode(finish).finishedAt?.toISOString()).toBe("2026-11-05T12:00:00.999Z");
    }
});
