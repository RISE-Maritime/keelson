import { Envelope } from './Envelope';
import SUBJECTS from './subjects.json';
import INTERFACES from './interfaces.json';
import QOS from './qos.json';
import SUBJECT_KEYS from './subject_keys.json';
import { MessageType, messageTypeRegistry as payloadsRegistry } from './payloads/typeRegistry';
import { serviceDefinitions } from './interfaces/serviceRegistry';
import './payloads';

type SUBJECT_KEY = keyof typeof SUBJECTS;
type INTERFACE_KEY = keyof typeof INTERFACES;

// KEY HELPER FUNCTIONS
const KEELSON_BASE_KEY_FORMAT = "{base_path}/@v0/{entity_id}"
const KEELSON_PUB_SUB_KEY_FORMAT = KEELSON_BASE_KEY_FORMAT + "/pubsub/{subject}/{source_id}"
const KEELSON_REQ_REP_KEY_FORMAT = KEELSON_BASE_KEY_FORMAT + "/@rpc/{interface}/{version}/{procedure}/{source_id}"
const KEELSON_RPC_INTERFACE_LIVELINESS_KEY_FORMAT = KEELSON_BASE_KEY_FORMAT + "/@rpc/{interface}/{version}/*/{source_id}"

// RPC attachment keys (protocol-specification.md §3.8). The attachment is a
// zenoh-ext serialized map of string keys to string values. This SDK does not
// depend on zenoh; serialize with zenoh-ts:
//
//   import { zserialize, ZS } from "@eclipse-zenoh/zenoh-ts/ext";
//   const attachment = zserialize(
//       new Map([[ATTACHMENT_CALLER, "roc-gbg/console/2"], [ATTACHMENT_OPERATOR, "carl"]]),
//       ZS.map(ZS.string(), ZS.string()));
//   session.get(key, { payload, attachment });

/** The calling process: "{entity_id}/{source_id}", e.g. "roc-gbg/console/2". A claim. */
export const ATTACHMENT_CALLER = "caller";
/** The person at the caller, e.g. "carl". Audit only: never grants or refuses. */
export const ATTACHMENT_OPERATOR = "operator";

// An interface version chunk is v{N} with N a positive integer.
function isValidInterfaceVersion(version: string): boolean {
    return /^v[1-9][0-9]*$/.test(version);
}



export function construct_pubSub_key(
    base_path: string,
    entityId: string,
    subject: string,
    sourceId: string,
    targetId?: string,
): string {
    /**
    * Construct a key expression for a publish and subscribe.
    *
    * @param base_path - The base path of the entity
    * @param entityId - The entity id
    * @param subject - The subject of the interaction
    * @param sourceId - The source id of the entity
    * @param targetId - Optional target id for @target extension (e.g., "mmsi_245060000")
    * @returns The constructed key expression
    */
    if (!isSubjectWellKnown(subject)) {
        console.warn(`Subject: ${subject} is NOT well-known!`)
    }
    const key = KEELSON_PUB_SUB_KEY_FORMAT.replace("{base_path}", base_path)
        .replace("{entity_id}", entityId)
        .replace("{subject}", subject)
        .replace("{source_id}", sourceId);

    return targetId ? `${key}/@target/${targetId}` : key;
}

export function construct_rpc_key(
    base_path: string,
    entityId: string,
    iface: string,
    version: string,
    procedure: string,
    sourceId: string,
): string {
    /**
     * Construct a key expression for a request reply interaction (Queryable).
     *
     * @param iface - Well-known RPC interface name (see interfaces.yaml)
     * @param version - Interface version chunk, v{N} (e.g. "v1")
     */
    if (!isValidInterfaceVersion(version)) {
        throw new Error(`Interface version '${version}' is not of the required form v{N}`);
    }
    if (!isInterfaceWellKnown(`${iface}/${version}`)) {
        console.warn(`Interface: ${iface}/${version} is NOT well-known!`)
    }
    return KEELSON_REQ_REP_KEY_FORMAT.replace("{base_path}", base_path)
        .replace("{entity_id}", entityId)
        .replace("{interface}", iface)
        .replace("{version}", version)
        .replace("{procedure}", procedure)
        .replace("{source_id}", sourceId);
}

export function construct_source_liveliness_key(
    base_path: string,
    entityId: string,
    sourceId: string,
): string {
    /**
     * Construct the source-level liveliness token key: "this process is
     * present on the bus as a producer in some category". The `*` occupies
     * the category slot (pubsub / @rpc / ...). Note that as a verbatim
     * chunk, @rpc is never matched by the wildcard — RPC capability is
     * discovered via the interface-level token instead.
     */
    return `${base_path}/@v0/${entityId}/*/${sourceId}`;
}

export function construct_pubsub_subject_liveliness_keys(
    base_path: string,
    entityId: string,
    subject: string,
    sourceId: string,
    targeted: boolean = false,
): string[] {
    /**
     * Construct the subject-level liveliness token key(s) for one subject.
     *
     * One key normally. Two for a source that publishes about OTHER
     * entities — an AIS, TAK or track source — the second carrying the
     * bare `@target` chunk. Both are declared, never one: `@target` is a
     * verbatim chunk no wildcard crosses, so a source holding only the
     * target form is invisible to every existing discovery query, while a
     * source holding only the plain form advertises a key it never writes
     * a sample to. See §5.2 of the protocol specification.
     *
     * The target form is the plain key plus `@target`, a strict prefix of
     * every key published about a target, with no target id and no
     * wildcard: a `*` in a declared token acts as a pattern and would
     * answer a query for any concrete target. A target producer commits to
     * subjects, never to a roster of targets, so there is no per-target token.
     */
    const plain = construct_pubSub_key(base_path, entityId, subject, sourceId);
    return targeted ? [plain, `${plain}/@target`] : [plain];
}

export function construct_rpc_interface_liveliness_key(
    base_path: string,
    entityId: string,
    iface: string,
    version: string,
    sourceId: string,
): string {
    /**
     * Construct the liveliness token key for one served RPC
     * (interface, version) pair. The `*` in the procedure slot means
     * "any procedure in this scope"; under the full-interface rule the
     * token also claims full coverage of the interface version.
     */
    if (!isValidInterfaceVersion(version)) {
        throw new Error(`Interface version '${version}' is not of the required form v{N}`);
    }
    if (!isInterfaceWellKnown(`${iface}/${version}`)) {
        console.warn(`Interface: ${iface}/${version} is NOT well-known!`)
    }
    return KEELSON_RPC_INTERFACE_LIVELINESS_KEY_FORMAT.replace("{base_path}", base_path)
        .replace("{entity_id}", entityId)
        .replace("{interface}", iface)
        .replace("{version}", version)
        .replace("{source_id}", sourceId);
}

export interface ParsedPubSubKey {
    base_path: string;
    entityId: string;
    subject: string;
    sourceId: string;
    targetId: string | null;
}

export function parse_pubsub_key(key: string): ParsedPubSubKey {
    /**
     * Parse a key expression for a publish subscribe interaction.
     *
     * @param key - The key expression to parse
     * @returns The parsed key with base_path, entityId, subject, sourceId, and targetId
     */
    const TARGET_MARKER = "/@target/";

    let baseKey = key;
    let targetId: string | null = null;

    // Check for @target extension
    const targetIndex = key.indexOf(TARGET_MARKER);
    if (targetIndex !== -1) {
        baseKey = key.substring(0, targetIndex);
        targetId = key.substring(targetIndex + TARGET_MARKER.length);
    }

    const parts = baseKey.split("/");
    return {
        base_path: parts[0],
        entityId: parts[2],
        subject: parts[4],
        sourceId: parts.slice(5).join("/"),
        targetId: targetId
    }
}

export function parse_rpc_key(key: string): Record<string, string> {
    const parts = key.split("/");
    return {
        base_path: parts[0],
        entityId: parts[2],
        interface: parts[4],
        version: parts[5],
        procedure: parts[6],
        sourceId: parts.slice(7).join("/")
    }
}

export function get_subject_from_pubsub_key(key: string): string {
    return key.split("/")[4];
}


// ENVELOPE HELPER FUNCTIONS
export function enclose(payload: Uint8Array, enclosed_at?: Date): Envelope {
    const env = Envelope.create({ payload: payload, enclosedAt: enclosed_at ?? new Date() })
    return env;
}

export function uncover(encodedEnvelope: Uint8Array): [Date, Date | undefined, Uint8Array] | undefined {
    const env = Envelope.decode(encodedEnvelope);
    return [new Date(), env.enclosedAt, env.payload];
}

// SUBJECTS HELPER FUNCTIONS
export function isSubjectWellKnown(subject: string): boolean {
    return SUBJECTS[subject as SUBJECT_KEY] != null;
}

export function getSubjectSchema(subject: string): string | undefined {
    return SUBJECTS[subject as SUBJECT_KEY];
}

// INTERFACES HELPER FUNCTIONS
export function isInterfaceWellKnown(interfaceAndVersion: string): boolean {
    return INTERFACES[interfaceAndVersion as INTERFACE_KEY] != null;
}

export function getInterfaceService(interfaceAndVersion: string): string | undefined {
    return INTERFACES[interfaceAndVersion as INTERFACE_KEY];
}

// INTERFACE INTROSPECTION (JS mirror of Python's keelson.interfaces
// registry, built on ts-proto generic service definitions rather than
// runtime descriptor parsing)
type ServiceRegistryKey = keyof typeof serviceDefinitions;

export function listInterfaces(): string[] {
    /** All well-known "{interface}/{version}" keys of this SDK release. */
    return Object.keys(serviceDefinitions);
}

export function getInterfaceDefinition(interfaceAndVersion: string) {
    /** The ts-proto generic ServiceDefinition for "{interface}/{version}". */
    return serviceDefinitions[interfaceAndVersion as ServiceRegistryKey];
}

export function getProcedures(interfaceAndVersion: string): string[] {
    /** Procedure (method) names defined by "{interface}/{version}". */
    const definition = getInterfaceDefinition(interfaceAndVersion);
    if (definition == null) {
        throw new Error(`Unknown interface: ${interfaceAndVersion}`);
    }
    return Object.values(definition.methods).map((m) => (m as { name: string }).name);
}

export interface ProcedureCodec {
    /** ts-proto MessageFns: encode/decode/fromJSON/toJSON/fromPartial */
    requestType: unknown;
    responseType: unknown;
}

export function getProcedureCodecs(interfaceAndVersion: string, procedure: string): ProcedureCodec {
    /**
     * The request/response message codecs of one procedure — each has
     * encode/decode/fromJSON/toJSON/fromPartial per ts-proto's message
     * functions, enabling generic invocation without static imports.
     */
    const definition = getInterfaceDefinition(interfaceAndVersion);
    if (definition == null) {
        throw new Error(`Unknown interface: ${interfaceAndVersion}`);
    }
    for (const method of Object.values(definition.methods)) {
        const m = method as { name: string; requestType: unknown; responseType: unknown };
        if (m.name === procedure) {
            return { requestType: m.requestType, responseType: m.responseType };
        }
    }
    throw new Error(`Unknown procedure ${procedure} on ${interfaceAndVersion}`);
}

// QoS HELPER FUNCTIONS
// Transport-neutral QoS profile for a subject. Map these string values onto
// the zenoh-ts QoS enums at the call site (the keelson-js SDK stays a
// transport/envelope toolkit and does not depend on a Zenoh client).
export interface QoSProfile {
    name: string;
    priority: "REAL_TIME" | "INTERACTIVE_HIGH" | "INTERACTIVE_LOW" | "DATA_HIGH" | "DATA" | "DATA_LOW" | "BACKGROUND";
    congestion_control: "DROP" | "BLOCK";
    reliability: "RELIABLE" | "BEST_EFFORT";
    express: boolean;
}

const QOS_PROFILES: Record<string, Omit<QoSProfile, "name">> = (QOS as any).profiles ?? {};
const QOS_SUBJECTS: Record<string, string> = (QOS as any).subjects ?? {};
const QOS_DEFAULT: string = (QOS as any).default ?? "default";

/** Return the QoS profile assigned to a well-known subject (or the default). */
export function qosFor(subject: string): QoSProfile {
    const name = QOS_SUBJECTS[subject] ?? QOS_DEFAULT;
    const fields = QOS_PROFILES[name];
    return { name, ...fields };
}

// SUBJECT KEYS (subject_keys.yaml): is a subject's key a producer's stream, or a
// record a router storage holds? A client discovering keys uses isRecordSubject
// to keep stored records out of its list of streams.
export interface SubjectKey {
    key: string;      // the tail after `{subject}/`, e.g. "{producer}"
    shape: "stream" | "instance" | "slot";
    storage: "none" | "latest" | "history";
}

const SUBJECT_KEYS_DEFAULT: SubjectKey[] =
    (SUBJECT_KEYS as any).default ?? [{ key: "{producer}", shape: "stream", storage: "none" }];
const SUBJECT_KEYS_BY_SUBJECT: Record<string, SubjectKey[]> = (SUBJECT_KEYS as any).subjects ?? {};

/** Every key template of a subject; the default stream if it is not listed. */
export function getSubjectKeys(subject: string): SubjectKey[] {
    return [...(SUBJECT_KEYS_BY_SUBJECT[subject] ?? SUBJECT_KEYS_DEFAULT)];
}

/** True if any of the subject's keys is a record (an instance or a slot). */
export function isRecordSubject(subject: string): boolean {
    return getSubjectKeys(subject).some(k => k.shape !== "stream");
}

/** True if a deployment must store any of the subject's keys. */
export function isStoredSubject(subject: string): boolean {
    return getSubjectKeys(subject).some(k => k.storage !== "none");
}

// PAYLOADS
export function getProtobufClassFromTypeName(typeName: string) {
    return payloadsRegistry.get(typeName)
}

export function decodePayloadFromTypeName(typeName: string, payload: Uint8Array) {
    return payloadsRegistry.get(typeName)?.decode(payload);
}

export function encodePayloadFromTypeName(typeName: string, payload: any) {
    let typeClass: MessageType | undefined = payloadsRegistry.get(typeName);
    if (!typeClass) {
        return undefined;
    }
    let message = typeClass.fromPartial(payload);
    return typeClass.encode(message).finish();
}


export function encloseFromTypeName(typeName: string, payloadValue: any) {
    const payload = encodePayloadFromTypeName(typeName, payloadValue);

    if (payload != null) {
        return enclose(payload);
    }

    return undefined;
}

// ROUTE HELPERS (§6 choreography) — see routes.ts
export * from "./routes";
