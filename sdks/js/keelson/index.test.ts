import { isSubjectWellKnown, getSubjectSchema, getProtobufClassFromTypeName, encodePayloadFromTypeName, decodePayloadFromTypeName, encloseFromTypeName, construct_pubSub_key, parse_pubsub_key, get_subject_from_pubsub_key, construct_rpc_key, construct_rpc_interface_liveliness_key, construct_pubsub_subject_liveliness_keys, parse_rpc_key, isInterfaceWellKnown, getInterfaceService, ATTACHMENT_CALLER, ATTACHMENT_OPERATOR } from './index';
import { Log } from './payloads/foxglove/Log';

describe("ATTACHMENT_CALLER", () => {
    it("is the caller key of the RPC attachment (spec §3.8)", () => {
        expect(ATTACHMENT_CALLER).toBe("caller");
    });
    it("has the operator key next to it", () => {
        expect(ATTACHMENT_OPERATOR).toBe("operator");
    });
});

describe("isSubjectWellKnown", () => {
    it("knows when something is well known", () => {
        expect(isSubjectWellKnown("raw")).toBe(true);
    });
    it("knows when something is not well known", () => {
        expect(isSubjectWellKnown("dfsg")).toBe(false);
    });
});

describe("getSubjectSchema", () => {
    it("gets schema", () => {
        expect(getSubjectSchema("image_compressed")).toBe("foxglove.CompressedImage");
    });
    it("returns undefined from incorrect subject", () => {
        expect(getSubjectSchema("dfsg")).toBeUndefined();
    });
});

describe("getProtobufClassFromTypeName", () => {
    it("It finds existing typename", () => {
        const res = getProtobufClassFromTypeName("foxglove.CompressedImage");
        expect(res?.$type).toBe("foxglove.CompressedImage");
        expect(res?.encode).toBeTruthy();
        expect(res?.decode).toBeTruthy();
    });

    it("returns undefined for none-existing typenames", () => {
        const res = getProtobufClassFromTypeName("fsdfdsfs");
        expect(res).toBeUndefined();
    });

    it("requires fully specified typename", () => {
        expect(getProtobufClassFromTypeName("CompressedImage")).toBeUndefined();
    })

    it("is case sensitive", () => {
        expect(getProtobufClassFromTypeName("foxglove.compressedImage")).toBeUndefined();
    })
});

describe("encodePayloadFromTypeName", () => {
    it("can encode", () => {
        const log = Log.create({ level: 1, message: "johan" });
        const res = encodePayloadFromTypeName("foxglove.Log", log);

        expect(res).toBeTruthy();
    });

    it("returns undefined if cannot encode", () => {
        const log = Log.create({ level: 1, message: "johan" });
        const res = encodePayloadFromTypeName("fdsfsdfoxglove.Log", log);
        expect(res).toBeFalsy();
    });

    it("can encode partially defined messages", () => {
        const log = { level: 1 };
        const res = encodePayloadFromTypeName("foxglove.Log", log);
        expect(res).toBeTruthy();
    });
});

describe("decodePayloadFromTypeName", () => {
    it("can decode", () => {
        const log = Log.create({ level: 1, message: "johan" });
        const encoded = encodePayloadFromTypeName("foxglove.Log", log);
        expect(encoded).toBeTruthy();

        const decoded = decodePayloadFromTypeName("foxglove.Log", encoded!);
        expect(decoded).toBeTruthy();
        expect(decoded!["$type"]).toBe("foxglove.Log");

        const decodedLog = decoded as Log;
        expect(decodedLog.level).toBe(1);
        expect(decodedLog.message).toBe("johan");
    })
});


describe("encloseFromTypeName", () => {
    it("can enclose stuff", () => {
        const log = Log.create({ level: 1, message: "johan" });
        const enclosed = encloseFromTypeName("foxglove.Log", log);
        expect(enclosed).toBeTruthy();
    })
});

// Tests for pubsub key construction and parsing

describe("construct_pubSub_key", () => {
    it("constructs a basic pubsub key", () => {
        const key = construct_pubSub_key(
            "base_path",
            "entity_id",
            "subject",
            "source_id"
        );
        expect(key).toBe("base_path/@v0/entity_id/pubsub/subject/source_id");
    });

    it("constructs a pubsub key with target_id", () => {
        const key = construct_pubSub_key(
            "keelson",
            "shore_station",
            "heading_true_north_deg",
            "ais",
            "mmsi_245060000"
        );
        expect(key).toBe("keelson/@v0/shore_station/pubsub/heading_true_north_deg/ais/@target/mmsi_245060000");
    });

    it("constructs a key without @target when targetId is undefined", () => {
        const key = construct_pubSub_key(
            "keelson",
            "entity",
            "subject",
            "source",
            undefined
        );
        expect(key).toBe("keelson/@v0/entity/pubsub/subject/source");
        expect(key).not.toContain("@target");
    });

    it("constructs a key with slashed source_id and target_id", () => {
        const key = construct_pubSub_key(
            "keelson",
            "vessel",
            "location_fix",
            "ais/receiver/0",
            "mmsi_123456789"
        );
        expect(key).toBe("keelson/@v0/vessel/pubsub/location_fix/ais/receiver/0/@target/mmsi_123456789");
    });
});

describe("parse_pubsub_key", () => {
    it("parses a basic pubsub key", () => {
        const parsed = parse_pubsub_key("base_path/@v0/entity_id/pubsub/subject/source_id");
        expect(parsed).toEqual({
            base_path: "base_path",
            entityId: "entity_id",
            subject: "subject",
            sourceId: "source_id",
            targetId: null
        });
    });

    it("parses a pubsub key with slashed source_id", () => {
        const parsed = parse_pubsub_key("base_path/@v0/entity_id/pubsub/subject/source_id/sub_id");
        expect(parsed).toEqual({
            base_path: "base_path",
            entityId: "entity_id",
            subject: "subject",
            sourceId: "source_id/sub_id",
            targetId: null
        });
    });

    it("parses a pubsub key with @target extension", () => {
        const parsed = parse_pubsub_key("keelson/@v0/shore_station/pubsub/heading_true_north_deg/ais/@target/mmsi_245060000");
        expect(parsed).toEqual({
            base_path: "keelson",
            entityId: "shore_station",
            subject: "heading_true_north_deg",
            sourceId: "ais",
            targetId: "mmsi_245060000"
        });
    });

    it("parses a pubsub key with slashed source_id and @target extension", () => {
        const parsed = parse_pubsub_key("keelson/@v0/vessel/pubsub/location_fix/ais/receiver/0/@target/mmsi_123456789");
        expect(parsed).toEqual({
            base_path: "keelson",
            entityId: "vessel",
            subject: "location_fix",
            sourceId: "ais/receiver/0",
            targetId: "mmsi_123456789"
        });
    });
});

describe("pubsub key roundtrip", () => {
    it("roundtrips a key with target_id", () => {
        const originalKey = construct_pubSub_key(
            "keelson",
            "shore_station",
            "speed_over_ground_knots",
            "ais/receiver",
            "mmsi_987654321"
        );
        const parsed = parse_pubsub_key(originalKey);
        const reconstructedKey = construct_pubSub_key(
            parsed.base_path,
            parsed.entityId,
            parsed.subject,
            parsed.sourceId,
            parsed.targetId ?? undefined
        );
        expect(originalKey).toBe(reconstructedKey);
    });

    it("roundtrips a key without target_id", () => {
        const originalKey = construct_pubSub_key(
            "keelson",
            "landkrabban",
            "location_fix",
            "gnss/0"
        );
        const parsed = parse_pubsub_key(originalKey);
        const reconstructedKey = construct_pubSub_key(
            parsed.base_path,
            parsed.entityId,
            parsed.subject,
            parsed.sourceId,
            parsed.targetId ?? undefined
        );
        expect(originalKey).toBe(reconstructedKey);
    });
});

describe("get_subject_from_pubsub_key", () => {
    it("extracts subject from key without @target", () => {
        const subject = get_subject_from_pubsub_key("keelson/@v0/entity/pubsub/heading_true_north_deg/source");
        expect(subject).toBe("heading_true_north_deg");
    });

    it("extracts subject from key with @target", () => {
        const subject = get_subject_from_pubsub_key("keelson/@v0/shore_station/pubsub/heading_true_north_deg/ais/@target/mmsi_245060000");
        expect(subject).toBe("heading_true_north_deg");
    });
});

describe("construct_rpc_key", () => {
    it("builds the interface/version key shape", () => {
        expect(construct_rpc_key("realm", "boat", "replay_control", "v1", "play", "conn/0"))
            .toBe("realm/@v0/boat/@rpc/replay_control/v1/play/conn/0");
    });
    it("rejects malformed versions", () => {
        expect(() => construct_rpc_key("realm", "boat", "replay_control", "1", "play", "c")).toThrow();
        expect(() => construct_rpc_key("realm", "boat", "replay_control", "v0", "play", "c")).toThrow();
        expect(() => construct_rpc_key("realm", "boat", "replay_control", "v01", "play", "c")).toThrow();
    });
});

describe("construct_rpc_interface_liveliness_key", () => {
    it("builds the interface liveliness token key", () => {
        expect(construct_rpc_interface_liveliness_key("realm", "boat", "whep_proxy", "v1", "mediamtx/0"))
            .toBe("realm/@v0/boat/@rpc/whep_proxy/v1/*/mediamtx/0");
    });
});

describe("parse_rpc_key", () => {
    it("parses interface, version, procedure and multi-chunk source", () => {
        expect(parse_rpc_key("realm/@v0/boat/@rpc/replay_control/v1/play/conn/0")).toEqual({
            base_path: "realm",
            entityId: "boat",
            interface: "replay_control",
            version: "v1",
            procedure: "play",
            sourceId: "conn/0",
        });
    });
});

describe("interfaces registry", () => {
    it("knows the bundled well-known interfaces", () => {
        expect(isInterfaceWellKnown("replay_control/v1")).toBe(true);
        expect(isInterfaceWellKnown("nope/v1")).toBe(false);
        expect(getInterfaceService("vehicle_mission/v1"))
            .toBe("keelson.interfaces.vehicle_mission.VehicleMission");
    });
});

describe("interface introspection", () => {
    const { listInterfaces, getProcedures, getProcedureCodecs } = require('./index');

    it("lists every bundled interface", () => {
        const interfaces = listInterfaces();
        expect(interfaces).toContain("vehicle_lifecycle/v1");
        expect(interfaces).toContain("replay_control/v1");
        expect(interfaces.length).toBeGreaterThanOrEqual(14);
    });

    it("enumerates procedures", () => {
        expect(getProcedures("vehicle_lifecycle/v1")).toEqual(["arm", "set_mode", "emergency_stop"]);
        expect(getProcedures("vehicle_navigation/v1").slice(-1)).toEqual(["crash_stop"]);
        expect(() => getProcedures("nope/v1")).toThrow();
    });

    it("resolves procedure codecs that roundtrip", () => {
        const { requestType } = getProcedureCodecs("replay_control/v1", "set_speed") as any;
        const encoded = requestType.encode(requestType.fromPartial({ speed: 2.5 })).finish();
        const decoded = requestType.decode(encoded);
        expect(decoded.speed).toBeCloseTo(2.5);
        expect(() => getProcedureCodecs("replay_control/v1", "warp")).toThrow();
    });
});

describe("construct_pubsub_subject_liveliness_keys", () => {
    it("builds one key for a source publishing about itself", () => {
        expect(construct_pubsub_subject_liveliness_keys("realm", "boat", "location_fix", "gnss/0"))
            .toStrictEqual(["realm/@v0/boat/pubsub/location_fix/gnss/0"]);
    });

    // Both forms, never one. `@target` is verbatim, so a source holding only
    // the target form is invisible to every existing discovery query, and one
    // holding only the plain form advertises a key it never writes to.
    it("builds both keys for a source publishing about others", () => {
        expect(construct_pubsub_subject_liveliness_keys("realm", "shore", "location_fix", "ais", true))
            .toStrictEqual([
                "realm/@v0/shore/pubsub/location_fix/ais",
                "realm/@v0/shore/pubsub/location_fix/ais/@target",
            ]);
    });

    // The target form is a chunk-boundary prefix of every published target
    // key, so the token cannot drift from the data it advertises.
    it("is a strict prefix of a published target key", () => {
        const [, token] = construct_pubsub_subject_liveliness_keys("rise", "maritimedb", "name", "srv-herakles/sjofartsverket", true);
        const published = construct_pubSub_key("rise", "maritimedb", "name", "srv-herakles/sjofartsverket", "mmsi_245060000");
        expect(published.startsWith(`${token}/`)).toBe(true);
    });

    // Not hypothetical: maritimedb publishes AIS under this source id.
    it("keeps a multi-level source id intact", () => {
        expect(construct_pubsub_subject_liveliness_keys("rise", "maritimedb", "name", "srv-herakles/sjofartsverket", true))
            .toStrictEqual([
                "rise/@v0/maritimedb/pubsub/name/srv-herakles/sjofartsverket",
                "rise/@v0/maritimedb/pubsub/name/srv-herakles/sjofartsverket/@target",
            ]);
    });
});

describe("subject keys (subject_keys.yaml)", () => {
    const { getSubjectKeys, isRecordSubject, isStoredSubject } = require("./index");

    it("defaults to a producer stream that is not stored", () => {
        expect(getSubjectKeys("location_fix")).toEqual([{ key: "{producer}", shape: "stream", storage: "none" }]);
        expect(isRecordSubject("location_fix")).toBe(false);
        expect(isStoredSubject("location_fix")).toBe(false);
    });

    it("knows the record subjects crowsnest hard-coded", () => {
        for (const s of ["advice_disposition", "navigation_advice", "encounter", "route", "voyage",
                         "route_change_event", "checklist_state", "checklist_evidence"]) {
            expect(isRecordSubject(s)).toBe(true);
            expect(isStoredSubject(s)).toBe(true);
        }
    });

    it("lists every key shape of a subject", () => {
        expect(getSubjectKeys("route").map((k: any) => [k.key, k.shape, k.storage])).toEqual([
            ["{route_id}/edition/{route_edition_number}", "instance", "latest"],
            ["{route_id}/latest", "slot", "latest"],
        ]);
    });

    it("keeps storage independent of shape", () => {
        expect([isRecordSubject("route_status"), isStoredSubject("route_status")]).toEqual([true, false]);
        expect([isRecordSubject("location_fix"), isStoredSubject("location_fix")]).toEqual([false, false]);
    });
});
