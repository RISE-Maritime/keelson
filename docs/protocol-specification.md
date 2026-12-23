# Protocol specification

In short, keelson has opinions about:

* The format of the key used when publishing data to zenoh
* The format of the data published to zenoh
* The format of the key used when declaring a queryable (i.e. RPC endpoint) in zenoh
* The format of the requests and responses exchanged via a queryable (i.e. RPC endpoint) in zenoh

## 1. Common key-space design

In zenoh, both pub/sub and req/rep (queryables) messaging patterns all live in the same shared key "space". In keelson, the shared key-space has a common base hierarchy of three (3) levels:

`{base_path}/@v{major_version}/{entity_id}/...`

With:

* `base_path` being any base_path where to operate
* `@v{major_version}` is the major version of keelson used, the leading `@` makes this a verbatim chunk, allowing separation of different major versions.
* `entity_id` being a unique id representing an entity within the realm (Normally the platform name ei. landkrabban, masslab, logging_pc_one)
* `...` are specific key levels depending on the messaging pattern, these are further described below.

### Simulated and replayed entities

Simulated and replayed data use the same wire shapes as live data, so the
**entity is the only tell**, and it is the one place the difference is written:

* **Simulated:** anything a simulator authors publishes under entity
  `sim-<name>`, including the simulator's own scenario or control entity
  (`sim-usv-alpha`, `sim-slipway`).
* **Replayed:** a replay republishes each recorded key under
  `rec-<recorded entity>` (`sf18` → `rec-sf18`, `sim-usv-alpha` →
  `rec-sim-usv-alpha`). The rewrite is idempotent: an entity that already
  starts with `rec-` is not prefixed again, so `rec-rec-…` never occurs. The
  MCAP replayer does this by default (`mcap2keelson --entity-prefix`, default
  `rec-`).
* **Instance:** a per-developer or per-run instance goes *after* the prefix:
  `sim-<instance>-<name>`, e.g. `sim-dev1-usv-alpha`.
* **Source:** `source_id` names the producer (§2.1.1) and never carries a
  simulation or replay tag. A simulator publishes as itself (`slipway`,
  `sitl`), not as `sim`; a replay keeps the recorded source unchanged and adds
  no `/replay` chunk.
* **Realm:** simulated and replayed entities live in the deployment's realm,
  next to the live ones. A separate realm is not a marker.

A consumer that needs to tell live from simulated or replayed data reads the
entity prefix; nothing may branch on the source.

> **NOTE:** Keys should adhere to `snake_case` style. The one accepted exception
> is the `entity_id` chunk, which may be hyphenated: the `sim-` and `rec-`
> prefixes above, and hyphenated platform names such as `srv-herakles`, are
> valid entity ids.

> **NOTE:** [Verbatim chunks](https://zenoh.io/blog/2024-04-30-zenoh-electrode/) allows some key spaces to be hermetically sealed from each other. Any chunk that starts with `@` is treated as a verbatim chunk, and can only be matched by an identical chunk. In general, verbatim chunks are useful in ensuring that `*` and `**` accidentally match chunks that are not supposed to be matched. A common case is API versioning where `@v1` and `@v2` should not be mixed or at least explicitly selected.

> **NOTE:** Before 0.4.0 the version chunk was the plain `v0` (`{realm}/v0/...`). That form is unsupported, and no wildcard on one form matches the other; see [Key-expression migration](key-expression-migration.md).


### Publish, Subscribe & RPC (Queryable)

RPC stands for remote procedure call and refers to the queryables in zenoh. So both connectors and processors can use both pubsub and rpc (queryables) depending on how the api is designed.

### Executors and acts

An **executor** is a source that turns what it receives on the bus into effect outside the bus: on actuators, propulsion, steering, payload machinery, or another control system it commands. Being an executor is a property of an effect, not of a process. `mavlink2keelson` is an executor for the axes it drives and for the orders it forwards to the autopilot, and a producer for the telemetry it publishes. A bridge that forwards into a control network (autopilot PGNs on NMEA 2000) is an executor. Recorders, displays, processors that publish only to the bus, and bridges into systems that do not act are not. The test: if this process stopped, would something outside the bus stop being driven?

A **connection** binds one stream, by its exact key (subject and `source_id`, no wildcards), to one effect of an executor. A mapping of a control axis to a joystick stream is a connection. "All joysticks" is not.

An **act** is an RPC call that changes what an executor does: making or removing a connection, an order, a mode change.

1. Publishing is unrestricted. Nothing published has effect by itself.
2. An executor MUST act on a stream only while a connection to it is in force.
3. A connection is made in one of two ways only: by deployment config read at startup, or by an act. An executor MUST NOT make one by itself: no default subscriptions, no discovery, no wildcards. Config is a connection made by whoever deploys the vessel, fixed for the life of the process.
4. An executor MUST publish the connections in force that drive its outputs, on change and at a regular rate, so that recordings show what was driving it. Where it keeps control ownership, its `control_ownership` state carries them (`protocols/control_ownership.yaml`). Connections that only inform a control system (sensor injection) are exempt.
5. An executor MAY restrict who may perform an act, by the `caller` attachment (§3.8). The emergency stop MUST NOT be restricted. Other emergency acts that steer (crash stop and similar manoeuvres) are orders like any other, and MAY be restricted.
6. Every executor MUST serve `emergency_stop/v1` (`protocols/emergency_stop.yaml`). On STOP it latches, removes every connection made by an act, ends every standing order, cuts its outputs and publishes its stop state. Connections made by config stay (rule 3), but while latched its output gate keeps anything they carry from reaching the cut outputs. RESET restores nothing: connections made by an act are made again by an act, an ended order does not resume (rule 8), and connections made by config act again.
7. A stream connected to an executor is trusted as named. Where that is not enough, a static Zenoh ACL on `put` restricts who may publish on its key. Keelson guards who connects a stream, not who publishes on it.
8. A displaced order MUST NOT resume by itself. An order that has stopped driving the outputs, because a stream took over from it, a newer order replaced it or a stop ended it, takes effect again only by a new order, or by an act that explicitly resumes it, such as selecting the mode that follows it. Arming, removing or losing the stream that displaced it, and RESET do not.

## 2. PUBSUB - Publish- Subscribe messaging

### 2.1 Specific key-space design

For pub/sub messaging, the lower levels of the key-space has the following levels:

  `.../pubsub/{subject}/{source_id}`

With

* `pubsub` being the hard-coded word "pubsub" letting users directly identify key expression category  
* `subject` being a well-known subject describing the information contained within the payloads published to this key. The concept of subjects is further described under Data format below.
* `source_id` being a unique id, within the entity, for the origin of the information: the producer that writes it and, where the subject is about a thing in the domain, that thing. It may span several chunks (e.g. `camera/rgb/0`); §2.1.1 gives the order.

#### 2.1.1 Structure of `source_id`

`source_id` names the origin of the information: the **producer** that writes
it and, when the subject is about a thing in the domain, that **thing** (a route
edition, an encounter). Left to right:

```
{producer}/{scope…}/{identity}
```

* `producer` — who writes. Any number of chunks (`gnss/0`, `n2k/primary/yden02/180`). Unique within the entity.
* `scope` — zero or more chunks narrowing where the identity lives (a voyage id).
* `identity` — the thing itself, last (§2.1.2). Unique within its scope.

A measurement subject has `producer` only, or `producer` and a device instance
(§2.1.2): a **stream key**, the default shape. A handful of keys per subject,
each sample superseding the last.

A subject about a domain thing uses one of two further key shapes, stated by its
protocol (Section 8):

* **Instance key** — a thing that exists many times. The producer is in the
  key: `encounter/nav/v42/e-9f3a`, `route/planner/r7/edition/4`. Two producers
  reporting the same thing write different keys.
* **Slot key** — one position that is overwritten: `route/r7/latest`,
  `route_edit_authority/r7`. The producer is not in the key; the current holder
  is in the payload.

Consequences:

1. Liveliness tokens are declared at the producer prefix (§5.1, §5.2); data
   keys extend them. There is no per-thing token. A slot key has no producer
   and no subject-level token. Whether any key is persisted is its storage
   (Section 8), not its shape: `route/r7/latest` is a stored slot,
   `route_status/r7` an unstored one.
2. Which things exist is learned from data or storage, not from liveliness.
3. Selectors: `encounter/**/v42/*`, `route/**/r7/edition/4`; a storage backing
   a subject selects `{subject}/**`.

Every subject's key shapes and storage, protocol or not, are listed in
[`messages/subject_keys.yaml`](https://github.com/RISE-Maritime/keelson/blob/main/messages/subject_keys.yaml)
and exposed by both SDKs (`keelson.subject_keys`, `getSubjectKeys`), so a client
can tell a stream from a record collection without guessing.

As-built instance keys in Sections 6–7 carry no producer; migration is decided
per family. A protocol records that decision on the key row: `producer_exempt:`
with the reason, allowed only in an as-built protocol (§8). New keys follow
this section.

#### 2.1.2 Device multiplicity

A vessel with two of a device publishes two `source_id`s on the same subject:
the instance is the `identity` chunk of §2.1.1, with no scope. Multiplicity is
**never** expressed by a new subject name and never by a new verbatim chunk (it
clears neither bar of §2.1.3).

  `.../pubsub/rudder_angle_deg/{producer}/{instance}`

* The **subject** names the quantity; the **`source_id`** names the device
  (§2.2.2). A twin-screw ship publishes `propeller_rate_rpm` twice. There is no
  `propeller_rate_port_rpm`: an instance is neither a property nor a unit, and
  the `<entity>_<property>_<unit>` grammar of §2.2.2 has nowhere to put one.
* The instance is the **last chunk** of `source_id` (§2.1.1). The NMEA
  connector's producer already spans `<gateway-type>/<claimed-address>`; the
  instance follows it, so every existing key stays valid as a prefix of an
  instanced one.
* When what is measured is a **path** rather than a device, the instance is the
  path, written in as many chunks as it takes, and still last. A link from a
  network manager to one responder on a peer is `{peer}/{responder source_id}`,
  the responder's id keeping every chunk it has
  (`.../network_round_trip_time_p95_ms/netman/shore/srv-herakles/sjofartsverket`).
  A figure about the peer as a whole stops at `{peer}`
  (`.../network_ping_loss_pct/netman/shore`), so `.../{producer}/{peer}/**`
  receives both.
* Where the source reports an instance, carry **that** value through. NMEA 2000
  numbers its devices: PGN 127245 (Rudder) and 127488/127489 (Engine) each
  carry an instance field, and a connector translating them passes it on rather
  than interpreting it.
* A **name** is for a producer that genuinely holds one — a configuration file,
  or a simulator authoring its own vessel. The name is the producer's choice of
  device name, not a simulation marker: a simulator publishing two rudders on
  `sim-usv-alpha` writes `.../rudder_angle_deg/slipway/port` and
  `.../rudder_angle_deg/slipway/starboard`, where `slipway` is the producer and
  the entity already says the data is simulated (§1). **A connector MUST NOT infer `port`
  from instance 0.** The numbering belongs to whoever installed the devices, not
  to the standard, and a guessed side produces a plausible key that no consumer
  can detect as wrong.

**Example:** a gateway at claimed address 180 relaying two rudders:

```
rise/@v0/sf18/pubsub/rudder_angle_deg/n2k/primary/yden02/180/0
rise/@v0/sf18/pubsub/rudder_angle_deg/n2k/primary/yden02/180/1
```

Consequence for consumers, and it is a real limit rather than an oversight:
**nothing on the bus lists which devices a vessel has.** A consumer wanting
"the rudder" must be told which `source_id` to read, or learn the set from the data or from
a storage backing the subject; liveliness names producers, not the instances
they report (§2.1.1). A single-device vessel is
unaffected: it publishes one `source_id` and a consumer subscribing
`.../rudder_angle_deg/**` receives it whether or not that id ends in an
instance.

#### 2.1.3 Target Extension

When a source produces data about external entities (rather than the entity running the source itself), the key can include an optional `@target` extension:

  `.../pubsub/{subject}/{source_id}/@target/{target_id}`

With:

* `@target` being the hard-coded word "@target" indicating this data refers to an external entity. The `@` makes this a verbatim chunk.
* `target_id` being a unique identifier for the referred entity (e.g., `mmsi_245060000` for an AIS-tracked vessel).

**Example:** An AIS receiver on entity `shore_station` publishing heading data about vessel with MMSI 245060000:

```
keelson/@v0/shore_station/pubsub/heading_true_north_deg/ais/@target/mmsi_245060000
```

##### Verbatim chunk isolation

The `@target` prefix is a verbatim chunk, meaning it is **hermetically isolated** from wildcards. This is an intentional design decision:

* A subscriber to `.../pubsub/{subject}/{source_id}` will NOT receive messages with `@target` extensions
* A subscriber to `.../pubsub/{subject}/{source_id}/**` will NOT receive messages with `@target` extensions (wildcards cannot cross verbatim boundaries)
* To receive targeted messages, subscribers MUST explicitly include `@target` in their patterns

**Subscription pattern examples** for key `.../pubsub/location_fix/ais/@target/mmsi_123456`:

| Pattern | Matches? | Reason |
|---------|----------|--------|
| `.../ais` | No | Different key length |
| `.../ais/**` | No | `**` cannot cross verbatim `@target` |
| `.../ais/*` | No | `*` cannot match verbatim `@target` |
| `.../ais/@target/**` | Yes | Explicit verbatim match |
| `.../ais/@target/mmsi_*` | Yes | Verbatim @target + wildcard |

To receive both targeted and non-targeted messages from a source, subscribers need multiple patterns:
* `.../pubsub/{subject}/{source_id}` — non-targeted messages
* `.../pubsub/{subject}/{source_id}/@target/**` — all targeted messages

##### When to use @target

Use the `@target` extension when:
* The source observes or tracks external entities (e.g., AIS receivers tracking other vessels)
* Data describes something other than the entity running the source
* You need to distinguish between self-observations and observations of others

Do NOT use `@target` when:
* The data describes the entity itself (e.g., own-ship position from onboard GNSS)
* The source_id sufficiently identifies the data origin

##### Why `@target` is verbatim (and why no other extensions should be)

The verbatim isolation is load-bearing for one specific property: a subscriber
to `pubsub/{subject}/**` receives **only** self-observations, with no risk of
silently mixing in observations of external entities published on the same
subject. This matters for safety-critical consumers such as own-ship state
estimators, which must not fuse AIS-tracked-vessel positions as if they were
own-ship sensor readings.

The cost of that isolation is **discoverability**, and it is paid twice. A
"capture everything" consumer (recorders, replay tools, audit pipelines) cannot
rely on a single `pubsub/**` subscription — it must explicitly include
`pubsub/**/@target/**` alongside, per the dual-pattern idiom above. The mcap and
klog connector examples in this repository demonstrate this idiom.

The second payment is less obvious and went unnoticed for longer: **liveliness
does not cross the chunk either**, so a source publishing only about targets is
not discoverable *as such* from the tokens defined in Section 5 — it advertises
subjects on keys it never writes a sample to. The target-scoped subject token
([Section 5.2](#52-pubsub-subject-level-liveliness)) exists to pay that second
cost, and the dual-pattern idiom applies to discovery queries for exactly the
same reason it applies to subscriptions.

This trade-off — wildcard isolation at the cost of discoverability — should
**not** be replicated for other classes of context. The discoverability tax
compounds with each new verbatim extension, and most context distinctions
(producer role, modality of observation, …) can be expressed via `source_id`
without introducing a new verbatim chunk. A difference in what the value
*means*, such as setpoint vs. measurement, is a different subject
([Section 2.2](#22-message-format-specification)), not a `source_id`. A new
verbatim extension should clear two bars:

1. The isolation property prevents a safety-class bug (an accidental mixing
   would cause a class-of-failure meaningfully worse than "annoying"), and
2. The marker carries structured payload that benefits from key-pattern
   matching (`@target/{target_id}` supports `@target/mmsi_*` subscriptions —
   a property `source_id` encoding alone could not give cleanly).

`@target` clears both bars. Future candidates should be evaluated against
them rather than added by analogy.

### 2.2 Message format specification

Each message published to zenoh must be a protobuf-encoded keelson `Envelope`. An `Envelope` contains exactly one (1) `payload`, we say that a `payload` is **enclosed** within an `Envelope` by the publisher and can later be **uncovered** from that `Envelope` by the subscriber. 

[sketch](./subject_payload_schema.drawio.svg)

Keelson support a set of well-known `payload`s, defined by the protobuf schemas available in [messages](https://github.com/RISE-Maritime/keelson/messages/payloads/). Each well-known `payload` is associated with an informative `subject`, the mapping between `subject`s and `payload`s is maintained in a [look-up table in YAML format](https://github.com/RISE-Maritime/keelson/messages/subjects.yaml).

The main design principles behind this scheme are:

* Well-known payloads are defined by a schema that describes how to interpret the **data**.
* Each (well-known) payload is associated with one or more subjects that describes how to interpret the **information**.
* Each subject or procedure is part of the key when publishing data to zenoh, refer to the section about [keys](#21-specific-key-space-design), this helps the sender and receiver to put the information into a **context**.

A subject fixes the meaning of a value; `source_id` carries its origin and referent. Values that differ in meaning are different subjects. Everything published on one subject is interchangeable in meaning, though it may differ in quality. An ordered heading and a measured heading are the same data with a different meaning, so they are two subjects: a setpoint published on the measurement's subject would read as a perfect, noise-free sensor.

The setpoint's subject is **`<measurement subject>_setpoint`**: a controller's active reference value for that measurement, published by the executor (§1, "Executors and acts") — the controller holding the reference in force — never by a client of the RPC that ordered it. Same type, unit and sign as the measurement; the suffix follows the unit (`thrust_pct` / `thrust_pct_setpoint`). No other suffixes by analogy.

The executor MUST republish a setpoint at a regular rate, unchanged or not, while it is in force, and MUST stop when it no longer is: an autopilot in standby holds no heading and publishes none. A consumer MUST treat a setpoint it has not heard within its own staleness limit as no setpoint. Silence does not say why — standby, a stalled executor or a lost link — and a consumer that needs to know reads the executor's presence (§5.1) and its mode. The subject's liveliness token stays up throughout, declaring capability as on any other subject (§5.2).

#### 2.2.1 What belongs on the bus (and in what shape)

Before adding a subject, classify the data. There are three kinds, each with its own treatment. The naming convention in the next section then applies only once something has earned a subject at all.

**1. Observations → measurement subjects.**
A directly-observed quantity. The granularity is the key decision, and it turns on **separability** — *not* on how many fields the data has:

* **1a — separable scalar quantities → one subject each.** When the parts are independently meaningful, independently subscribable, and substitutable across sources, publish each on its own **primitive payload** subject — never glued into a bundle, even when one sensor produces them together. Wind speed and direction are separate subjects (`true_wind_speed_mps`, `true_wind_direction_deg`); so are `air_temperature_celsius` / `air_pressure_hpa`. Apply the same to precipitation, sea state, ice, etc. Correlating co-produced subjects ("what was the state at time *T*") is the **consumer's** job, by timestamp — the bus stays normalized.
  * scalar → [`keelson.TimestampedFloat`](https://github.com/RISE-Maritime/keelson/messages/payloads/Primitives.proto); boolean → `keelson.TimestampedBool`.
  * a value *over a window* (max / mean / accumulation over an interval) → `keelson.TimestampedFloatPeriod` — the window lives in the `period` field, so one subject covers every window length. The aggregation kind ("max", "accumulation") goes in the subject *name*.
  * an observed categorical → a small `{ timestamp; <Enum> }` message (e.g. `PrecipitationType`, `IceType`). Use a typed enum for closed, standardized vocabularies; `keelson.TimestampedString` for open / vendor strings.
* **1b — an indivisible structured frame → one complex-payload subject, kept whole.** When the parts are only meaningful *together* — a single source's coherent output at one instant — the frame **is** the atom and must not be decomposed. A point cloud, image, laser scan, radar sweep, or audio frame is one subject (`point_cloud`, `compressed_image`). "Publish just the x-coordinates of a lidar frame on their own subject" is meaningless; do not try.

> **The test that decides 1a vs 1b:** *would each part be independently meaningful and useful to a consumer as its own subject?* Wind speed — yes → split (1a). A point cloud's coordinates — no → keep whole (1b). This is the same line as the **primitive** vs **complex** payload distinction in the next section.

**2. Derived / classification data → not on the bus at all.**
If a value can be computed from another subject by a fixed mapping, it is a presentation concern. It gets **no subject, and no SDK helper** — keelson is not in the classification business. Publish the underlying measurement; the consuming application owns the mapping.

> Examples: Beaufort force (from wind speed), a visibility band (from range in metres), a coarse "weather category" label. All belong in the consumer/UI, not on the bus. Putting them on the bus creates a second source of truth that can silently disagree with the measurement it was derived from.

> **The test that separates a #1 observation from #2 derived data:** *can a consumer compute this from another subject via a fixed table?* **Yes** → derived → off the bus. **No** — it is irreducible (a scalar you read off an instrument, or a categorical you *observe* like rain-vs-snow or ice type, rather than calculate) → it is a real observation (#1).

**3. External products → bundled types, quarantined behind a clear boundary.**
Data *authored elsewhere* — authority alerts, model forecasts — is inherently a bundle, carries provenance (`issuer` / `source`, `issued_at`) and a validity window. This is the only place allowed to aggregate quantities that *would each be independently useful on their own*, and it is allowed only because the value is the coherent issued document. Keep the scope confined:

* carry exactly what the contract needs, no kitchen sink;
* internal sub-structures are **nested** types, so they can never acquire their own subject or leak into the live domain;
* do **not** embed live measurement types — mirror field *names* if you want zero-translation reads, but keep the types local;
* foreign labels passed through are free-form `string`, not enums keelson maintains.

**Constrain the effect, not the cause, where the effect is measurable.** A limit on roll checked against measured roll covers every heading's response without per-leg authoring; under-keel clearance against measured depth does the same for squat and tide. Wind, wave and visibility are constrained as causes only because their consequence cannot be measured directly (§6.8 item 8).

**Shared vocabularies** (e.g. a single `SeverityLevel`) live in one shared `.proto`, never re-declared per domain.

**A determination and its record.**
When something changes, publish two things. A **determination** is a small typed message on the domain subject that says *what* changed; programs branch on it. A **record** is an entry on `warrant_record` that says *why*, with the measured evidence and the policy that applied it; people and analysis tools read it. `operational_authority` plus `warrant_record` is the worked case ([protocols/operating_authority.md](protocols/operating_authority.md)).

Do not add a `reason` or `cause` enum to a determination for each kind of cause. Every value such an enum would hold answers one of three questions, and only the first two belong on the determination:

| Question | Example values | Where it belongs |
|---|---|---|
| **Who acted?** | autonomous logic, an operator, the vessel itself | an enum, named for the actor (`initiated_by`), not for the cause |
| **Where in the exchange?** | first selection or a change; offered / accepted / refused | the message's structure, or an enum where structure cannot say it |
| **Why?** | degraded, endurance, fault, scheduled, policy | the record, linked by a `keelson.WarrantRef` |

`WarrantRef` (`source_id`, `claim_id`, and `entity_id` when the explanation sits under another entity) is optional on any determination that carries it. Without one, a determination is still complete, only unexplained. The exception is a cause whose evidence is itself a closed set: `OperationalAuthority.AuthorityConstraint.Cause` takes the health grades, which are already an enum. Rule of thumb: **if the cause needs a number printed next to it to be useful, it belongs in the record.** The record carries the measured value and the limit it crossed: an `entity_health` content rule grades the value, a claim's rebuttal watches the grade, and its evidence reads `value=18.4 in DEGRADED band [10.0, 25.0]; NOMINAL is ≥ 25.0` (the warrant_aggregator README, *Evidence with numbers*).

**Coordinates: observation vs referent.**
A latitude/longitude pair is modelled by *what it claims*, not by which transport carries it:

* An **observation** — where a sensor says something *is* (a position fix, a tracked target) — uses `foxglove.LocationFix`. Covariance, `frame_id` and fix quality are properties a measurement genuinely has; this is what telemetry subjects like `location_fix` carry.
* A **referent** — where something is *intended, planned or defined* to be (a mission waypoint, a route leg, a geofence vertex, a home position) — uses the shared domain types `keelson.Coordinate` / `keelson.Waypoint` (`messages/payloads/`). An intention has no covariance; building plan types on `LocationFix` forces producers to fabricate measurement metadata and consumers to guess what it means there.

> **The test:** *does this position carry measurement context (covariance, frame, fix quality) that a consumer could act on?* **Yes** → observation → `foxglove.LocationFix`. **No** → referent → `keelson.Coordinate`. The transport is irrelevant — both types are legal on pubsub and RPC alike; there is exactly one `Coordinate` in the system, and every interface or subject that needs a referent position references it rather than declaring its own. Waypoints are the level above and there are deliberately two — `keelson.Waypoint` (route plan artifact) and `keelson.MissionWaypoint` (autopilot mission step); both build on the one `Coordinate`. See §6.8 item 5.

**A surveyed installation position is an observation.** A quayside mast or tower was *measured* into place, has an accuracy budget, and is attached to a frame — all three of the things the test asks for — so it rides `foxglove.LocationFix` on the existing `location_fix` subject, with `source_id` naming its producer: for the platform connector that is its own `source_id`, as for every other datum it publishes (`.../pubsub/location_fix/platform`). It does not get a subject of its own: what separates it from a GNSS fix (`.../pubsub/location_fix/gnss/0`) is provenance, and provenance lives in `source_id` (§2.1.1), not in the subject name.

**A surveyed position and true heading georeference a fixed installation's transform tree.** `LocationFix.frame_id` names the frame whose origin is at the reported latitude and longitude, typically the root. When surveyed, `heading_true_north_deg` gives the clockwise bearing of that frame's forward axis from true north. Publish it under the same source ID as the fix and with the same timestamp. The fix anchors the frame, and the heading supplies its orientation about the vertical axis. Without heading, that orientation is unknown from the survey. The platform connector republishes the fix and any configured heading at its geometry interval.

> **NOTE:** free map rendering in Foxglove Studio is not a reason to model a plan as `LocationFix`. Conversion for display belongs at the visualization edge (e.g. the Foxglove bridge converting a route to foxglove types for drawing), not in the domain model.

**Where a fix is measured.** On an own-ship `LocationFix`, `frame_id` names the frame in the publishing platform's `frame_transforms` at whose origin the fix was measured, and is empty when the publisher does not know that frame.

The whole rule in one table:

| Data | Parts independently useful? | Foreign authored artifact? | Verdict |
|---|---|---|---|
| wind speed / direction | yes | no | split → primitive subjects (1a) |
| point cloud, image, scan | no | no | one complex subject, kept whole (1b) |
| a live "weather" aggregate | yes | no | **not a subject** — split the parts, drop the bundle |
| weather forecast / alert | yes | yes | bundled external product, quarantined (#3) |

This extends the existing guidance to *reuse existing subjects rather than re-model* (PR #154): that says don't duplicate what already exists; this says, for genuinely new data, which of the three bins it goes in.

#### 2.2.2 Naming a `subject`

**Where the information came from goes in `source_id`. What the information *is* goes in the `subject`.**

That one split decides most naming arguments before they start. The subject names the quantity and nothing else: not the device that produced it, not which of two identical devices it was, not what state the system was in at the time. All of that is `source_id` (§2.1.1) or a payload field.

§2.2.1 decides whether something has earned a subject at all. This section is about the name it gets once it has.

**The grammar.** Three kinds of payload, three shapes of name:

* **raw** — "arbitrary bytes", where we do not know the schema or do not want to express the schema as a protobuf type. These all fall under the special subject `raw` using the payload type [`TimestampedBytes`](https://github.com/RISE-Maritime/keelson/messages/payloads/TimestampedBytes.proto).
* **primitive payloads** — a specific meaning carried by a generic protobuf type, i.e. [`TimestampedFloat`](https://github.com/RISE-Maritime/keelson/messages/payloads/TimestampedFloat.proto) or similar. The subject has to carry the whole meaning, because the type carries none of it: `<entity>_<property>_<unit>`, each part alphanumeric. For example `rudder_angle_deg`.
* **complex payloads** — a protobuf type not shared with any other subject. The subject is the snake_case of the message name: `RawImage` → `raw_image`.

**The rules.**

* **Lowercase `snake_case`,** always.
* **A dimensional value ends in its unit,** drawn from the table in §2.2.3 — that table is the vocabulary, not a sample of it. A bare number is not a measurement: `rudder_angle` could be degrees or radians and no consumer can tell. A genuinely dimensionless value (`location_fix_hdop`, `mmsi_number`, a count) takes no unit token, and those are enumerated in §2.2.3 so the absence reads as a decision rather than an oversight.
* **The datum or reference frame belongs in the name.** `altitude_above_msl_m`, `water_level_above_chart_datum_m`, `heading_true_north_deg` — a bare height is not a height, and a producer that had to pick the datum from an enum would be asserting a survey datum it does not know.
* **Do not name a subject for a decomposition nobody performed.** `water_level_above_chart_datum_m` rather than a tide height: a gauge reads the sea where it is, surge and meteorological component included, and a name for the astronomical part alone would claim a split the producer never made.
* **One subject per type.** Lifecycle lives in the payload — `Route.status`, `Voyage.status` — never in the name. Earlier revisions minted `route_active`, `route_planned` and `voyage_active`, which encoded the same state a second time in the key: nothing then stopped a `Route{status=PLANNED}` landing on `route_active`, and a subscriber had two sources of truth to reconcile by hand.
* **Split one quantity into several subjects only when an instrument or a controller holds each directly and none can always be derived from another.** A conversion that needs an optional configuration value, such as a device's rating, is not always possible. The three echo-sounder depths (`depth_below_transducer_m`, `depth_below_keel_m`, `depth_below_surface_m`) qualify: NMEA 0183 DBT/DBK/DBS and PGN 128267 each report one, and the offsets relating them are on no subject. This is the counterweight to the rule above, and it is a narrow one.

**What never goes in the name:**

| Not in the name | Where it goes instead | A name that was refused |
|---|---|---|
| Which of two identical devices | `source_id`, last chunk (§2.1.2) | `propeller_rate_port_rpm` |
| Lifecycle or state | a payload field | `route_active`, `voyage_active` |
| A command or a request | an RPC interface (§3) | any `cmd_*` subject |
| A value derived by fixed mapping | nowhere — it is consumer-side (§2.2.1) | a Beaufort force, a visibility band |
| A quantity that already has a subject | the existing subject | `radio_rssi`, superseded by `radio_rssi_dbm` |

[`subjects.yaml`](https://github.com/RISE-Maritime/keelson/messages/subjects.yaml) holds the current well-known subjects, and its commentary records why individual ones are named as they are. It is a worked example of these rules, not a substitute for them.

`sdks/python/tests/test_subject_naming.py` enforces the mechanical half — the case, the unit vocabulary, the pairing of a setpoint with its measurement, the `cmd_*` prohibition — against every entry in `subjects.yaml`, and reads the unit table below as its source of truth.

#### 2.2.3 Units in subject names

The closed vocabulary for the trailing token of a dimensional primitive subject. A unit used by a subject but missing here is a test failure, and so is a unit here that no subject uses, so this table and `subjects.yaml` cannot drift apart.

| Unit Symbol  | Full Unit Name                     | Example Subjects Using It                                                |
|--------------|------------------------------------|--------------------------------------------------------------------------|
| m            | meter                              | location_fix_accuracy_horizontal_m, draught_mean_m, altitude_above_msl_m |
| mm           | millimeter                         | precipitation_accumulation_mm                                            |
| deg          | degree (angle)                     | heading_true_north_deg, roll_deg, target_bearing_relative_deg            |
| degps        | degrees per second                 | roll_rate_degps, yaw_rate_degps                                          |
| knots        | nautical miles per hour            | speed_over_ground_knots, speed_through_water_knots                       |
| pct          | percent                            | engine_throttle_pct, wheel_position_pct, battery_state_of_charge_pct     |
| rpm          | revolutions per minute             | propeller_rate_rpm, engine_rate_rpm                                      |
| celsius      | degrees Celsius                    | engine_oil_temperature_celsius, air_temperature_celsius                  |
| psi          | pounds per square inch             | engine_oil_pressure_psi, engine_coolant_pressure_psi                     |
| lph          | liters per hour                    | engine_fuel_rate_lph                                                     |
| l            | liters                             | engine_fuel_consumed_l                                                   |
| mmph         | millimeters per hour               | precipitation_rate_mmph                                                  |
| v            | volts                              | battery_voltage_v, battery_min_voltage_v, analog_voltage_v               |
| a            | amperes                            | battery_current_a                                                        |
| ah           | ampere-hours                       | battery_capacity_ah, battery_current_consumed_ah                         |
| wh           | watt-hours                         | battery_energy_consumed_wh                                               |
| pa           | pascal                             | air_pressure_pa                                                          |
| ppt          | parts per thousand                 | water_salinity_ppt                                                       |
| mps          | meters per second                  | true_wind_speed_mps, climb_rate_mps, surge_velocity_mps                  |
| mpss         | meters per second squared          | linear_acceleration_mpss, surge_acceleration_mpss                        |
| radps        | radians per second                 | angular_velocity_radps                                                   |
| gauss        | gauss (magnetic field strength)    | magnetic_field_gauss                                                     |
| lux          | lux (illuminance)                  | illuminance_lux                                                          |
| s            | seconds                            | heave_period_s, target_tcpa_s, battery_time_remaining_s                  |
| ms           | milliseconds                       | network_round_trip_time_jitter_ms, network_round_trip_time_p95_ms        |
| newton       | newtons                            | force_newton                                                             |
| newton_meter | newton-meters                      | moment_newton_meter                                                      |
| db           | decibels (dimensionless ratio)     | radio_rsrq_db, radio_sinr_db                                             |
| dbm          | decibels relative to one milliwatt | radio_rssi_dbm, radio_rsrp_dbm, radio_tx_power_dbm                       |
| mhz          | megahertz                          | radio_downlink_bandwidth_mhz, radio_uplink_bandwidth_mhz                 |
| bps          | bits per second                    | radio_downlink_bitrate_bps, radio_uplink_bitrate_bps                     |
| bytes        | bytes                              | disk_free_bytes                                                          |

**Deliberately without a unit.** A handful of subjects carry a generic numeric payload and still take no unit token, because the quantity has no dimension: identifiers (`imo_number`, `mmsi_number`, `radio_cell_id`, `radio_physical_cell_id`, `radio_earfcn`), dimensionless ratios (`location_fix_hdop`, `location_fix_pdop`, `location_fix_vdop`), counts (`location_fix_satellites_used`, `location_fix_satellites_visible`, `accelerometer_clipping_count`) and coded statuses (`gnss_aiding_status`, `imu_system_status`, `button_state_change`). `sdks/python/tests/test_subject_naming.py` reads its allowlist from this paragraph, so a new unitless subject has to be added here consciously, which is the point.

**A setpoint's unit.** A setpoint's name does not end in its unit. It is its measurement's name with `_setpoint` added (§2.2), so the unit is read with the suffix taken off.


## 3. Query - Request-Reply messaging (Remote Procedure Calls)

### 3.1 Specific key-space design

For the request / reply messaging pattern, the lower level hierarchy in the key space consists of the following levels:

  `.../@rpc/{interface}/{version}/{procedure}/{source_id}`

With:

* `@rpc` being the hardcoded word "@rpc" letting users directly identify key expression category. The `@` makes this a verbatim chunk and ensures it cant be mixed up with other chunks such as `pubsub`.
* `interface` being a well-known RPC interface name (snake_case), registered in [`interfaces.yaml`](https://github.com/RISE-Maritime/keelson/blob/main/messages/interfaces.yaml).
* `version` being the interface version chunk, in the form `v{N}` where `N` is a positive integer (`v1`, `v2`, ...). This is a regular (non-verbatim) chunk; wildcards may cross it, which is precisely what discovery clients need to enumerate live interfaces across versions with a single subscription. Isolation between versions in practice is enforced by callers always pinning a specific version when issuing a call.
* `procedure` being the procedure (method) name (snake_case), as defined in the protobuf service for this interface version.
* `source_id` being the platform unique name of the micro-service either an keelson connector or processor, may contain any number of additional levels (i.e. forward slashes `/`) ei. camera/mono/0 or lidar/0

**Example:**

```
keelson/@v0/landkrabban/@rpc/vehicle_lifecycle/v1/arm/mavlink/0
```

### 3.2 Interface specification

Zenoh supports a generalized version of Remote Procedure Calls, namely [queryables](https://zenoh.io/docs/manual/abstractions/#queryable). This is leveraged for Request/Response messaging (RPC) in keelson with the following additional decrees:

* All RPC endpoints (queryables) should be defined by a protobuf service definition and thus accept Requests and return Responses in protobuf format.
* All RPC endpoints (queryables) should make use of the common [`ErrorResponse`](https://github.com/RISE-Maritime/keelson/interfaces/ErrorResponse.proto) return type and the `reply_err` functionality in zenoh to propagate errors from callee to caller.

### 3.3 The interfaces.yaml registry

The file [`messages/interfaces.yaml`](https://github.com/RISE-Maritime/keelson/blob/main/messages/interfaces.yaml) catalogs the well-known RPC interfaces of the current keelson release, structurally analogous to `subjects.yaml` for pub/sub. It is a flat map from `{interface}/{version}` keys (mirroring the wire chunks under `@rpc`) to the full name of the protobuf service defining that interface version.

Versioning rules:

* **Day-one versioning.** Every interface is published with a version chunk from initial publication; `v1` is the version for newly-published interfaces. There are no unversioned interfaces.
* **No version suffix in service names.** The service for `vehicle_lifecycle/v1` is `VehicleLifecycle`, not `VehicleLifecycleV1`. Versioning is tracked in `interfaces.yaml`; the proto file at a given release tag is implicitly the schema for the version listed in that release's `interfaces.yaml`. A backward-incompatible change to an interface `.proto` MUST be accompanied by a version bump in `interfaces.yaml`.
* **Single version per release.** A given release of the keelson specification contains exactly one version of each well-known interface. Multiple versions MAY coexist on the bus at runtime as legacy connectors from prior releases remain in operation; prior versions of a `.proto` file are recoverable from git history at the corresponding release tag.
* **Deprecation by removal.** Removal of an interface version from `interfaces.yaml` in a new release is the deprecation signal. No explicit deprecated flag is carried; operators consult release notes for migration guidance.
* **Schema retention is an integration concern.** Consumers needing to talk to multiple versions of an interface during a transition (e.g. a fleet tool talking to both v1 and v2 connectors during a rolling upgrade) source the older schema themselves — pin a checkout of the prior keelson release or vendor the relevant `.proto`, generate code for each version in distinct namespaces, and dispatch on the version chunk parsed from discovery. The cost of multi-version interoperability sits with the consumer by design.

### 3.4 Per-version immutability

Once an interface version is published in a keelson release, its protobuf schema MUST NOT change in a backward-incompatible way. The following constitute breaking changes and require a new version:

* Adding a procedure to the service
* Removing a procedure from the service
* Renaming a procedure
* Changing the request or response type of a procedure
* Changing the semantics of a procedure

Additive proto changes within an existing version (adding optional fields to request or response messages, where protobuf's own backward compatibility rules apply) are permitted as long as the wire-level interaction remains backward-compatible.

> **NOTE:** Adding a procedure is considered a breaking change because consumers that know about the new procedure cannot distinguish, from the wire, between "the implementor predates this method" and "the implementor is unreachable" — both produce no-reply outcomes from Zenoh. New procedures therefore require a version bump so that consumers can detect compatibility from the version chunk before issuing a call.

**Mutability carve-out under `@v0`:** while the keelson protocol sits at `@v0` (explicitly marked as unstable), interface schemas MAY change without version bumps. The immutability requirements apply from `@v1` onwards. Implementations under `@v0` accept the corresponding instability.

### 3.5 RPC discovery via interface-level liveliness

Each source serving one or more RPC interfaces MUST declare one Zenoh liveliness token per `(interface, version)` pair it serves:

```
{base_path}/@v0/{entity_id}/@rpc/{interface}/{version}/*/{source_id}
```

The `*` in the procedure slot follows the keelson convention for "any procedure in this scope". Tokens MUST be declared when the corresponding queryables become available (typically session open) and are undeclared automatically on session close (clean or crashed); a source MUST NOT hold a token for an interface it does not currently serve.

Discovery clients subscribe to or query liveliness with patterns such as:

| Intent | Pattern |
|--------|---------|
| All live RPC endpoints on the bus | `{base_path}/@v0/*/@rpc/**` |
| All RPC endpoints on a specific entity | `{base_path}/@v0/{entity_id}/@rpc/**` |
| All versions of a specific interface, any entity | `{base_path}/@v0/*/@rpc/{interface}/*/**` |
| One specific version of an interface, any entity | `{base_path}/@v0/*/@rpc/{interface}/{version}/**` |

For each liveliness sample, the client parses the key into `(entity_id, interface, version, source_id)` and resolves the protobuf service via `interfaces.yaml`.

These tokens are the whole answer to "what can I ask this source": keelson defines no `get_queryables`-style procedure (Section 5.5). The pre-interface key shape `{base_path}/@v0/{entity_id}/@rpc/get_config/{source_id}` is served by nothing current; configuration lives at `.../@rpc/configurable/v1/get_config/{source_id}` (#191).

> **NOTE:** zenoh wildcards never match verbatim chunks, so a pattern must spell out `@rpc` literally — `{base_path}/@v0/**` does NOT match RPC liveliness tokens. Also note the `**` tails: `source_id` may contain multiple chunks, so single-`*` tails would miss most sources.

### 3.6 Full-interface implementation rule

A source advertising an interface (i.e. holding the corresponding liveliness token) MUST respond to every procedure defined in that interface version. Where the source cannot meaningfully implement a procedure, it MUST return a typed response indicating the limitation, never silence. Two cases are distinguished, and the distinction is load-bearing for discovery clients and operator UIs:

* **`COMMAND_RESULT_UNSUPPORTED`** — the source *structurally* does not implement this procedure; the answer will not change for the lifetime of this source instance. Consumers SHOULD NOT retry and SHOULD present the procedure as permanently unavailable on this source.
* **`COMMAND_RESULT_DENIED`** — the source could in principle handle the procedure but is refusing under current conditions (policy, vehicle state, transient constraints). The answer MAY change; consumers MAY retry under different conditions, and UIs should keep the procedure callable with the reason surfaced.

A source MUST NOT return DENIED for a procedure it can never fulfill, nor UNSUPPORTED for one it could fulfill under different conditions. For interfaces whose responses don't carry `CommandResult`, the equivalent signal is an `ErrorResponse` on `reply_err`: `ErrorResponse.Code.UNSUPPORTED` corresponds to `COMMAND_RESULT_UNSUPPORTED` and `ErrorResponse.Code.PERMISSION_DENIED` to `COMMAND_RESULT_DENIED`. The same MUST NOT applies to the pair; the distinction has to survive in the code, not only in `error_description`, because a UI reading the enum alone decides whether to keep the procedure callable.

The intent: a consumer that sees an interface liveliness token can call any procedure in that interface with confidence that it will receive a *typed* reply. Absence of a reply on a procedure key whose interface is currently advertised indicates either a protocol violation by the implementing source or a transport-level failure (partition, timeout) — the wire does not distinguish the two, so consumers should treat persistent no-reply as a fault to surface, not silently retry forever.

The natural design pressure: keep interfaces cohesive and small. Before adding a procedure to an existing interface, apply the co-implementation test — would every existing source serving this interface be able to implement the new procedure meaningfully, including a clean UNSUPPORTED reply? If not, it belongs in a separate interface. If a subset of procedures would naturally be implemented by a different *kind* of source than the rest, split the interface rather than forcing sources to advertise a surface that is mostly UNSUPPORTED noise.

### 3.7 Calling every responder

A caller MAY address every source serving a procedure on an entity in one call, by putting a wildcard in the responder slot:

```
{base_path}/@v0/{entity_id}/@rpc/{interface}/{version}/{procedure}/**
```

Such a call MUST be issued with `QueryTarget.ALL` and `ConsolidationMode.NONE`. Every queryable is declared `complete`, and the default target only promises to reach the best match, which across routers may be a single source. Consolidation could merge replies that belong to different sources.

The caller collects replies until its own timeout. A responder may reply only after acting, so the timeout bounds which replies the caller sees, not what the responders do. Each reply's key names the source that answered. To tell which sources did not answer, the caller compares the repliers with the interface's liveliness tokens (§3.5). A missing reply is a fault to surface, as in §3.6.

The first user is `emergency_stop/v1` (`protocols/emergency_stop.yaml`), whose callers SHOULD wait at least 5 s.

### 3.8 The RPC attachment

A caller MAY attach a map of string keys to string values to any RPC query, serialized in the zenoh-ext format:

| Binding | Write | Read |
| --- | --- | --- |
| Python | `zenoh.ext.z_serialize(dict)` (`keelson.scaffolding.encode_rpc_attachment`, map from `keelson.caller_attachment`) | `zenoh.ext.z_deserialize(dict[str, str], …)` (`RpcOp.attachment`) |
| TypeScript | `zserialize(map, ZS.map(ZS.string(), ZS.string()))` from `@eclipse-zenoh/zenoh-ts/ext` | `zdeserialize(ZD.map(ZD.string(), ZD.string()), …)` |
| Rust | `zenoh_ext::z_serialize(&HashMap<String, String>)` | `zenoh_ext::z_deserialize::<HashMap<String, String>>` |

Keys are defined by this section. A server MUST ignore keys it does not know, and MUST treat an attachment it cannot decode as no attachment. The attachment is not recorded: storages and recorders drop it, so whatever must be on record goes in the events a protocol publishes.

**`caller`**: the calling process's own keelson identity, `{entity_id}/{source_id}` (`roc-gbg/console/2`, `sv-aurora/nav`): at least two chunks, each of lowercase letters, digits, `_`, `-` and `.`. Valid callers are the entities and sources of the realm: there is no other list of them. A server that allows or ranks callers names an entity or an entity/source in its lists and matches chunk by chunk, as keys are matched: the entry `roc-gbg` covers `roc-gbg/console/2`, but not `roc-gbg2/console/2`. A value that is not a valid identity is treated as no caller. It is a claim: Zenoh does not tell a queryable who sent a query, and keelson does not authenticate it. A server SHOULD log it (`serve_rpc` does). A procedure that restricts who may call it MUST refuse a call without it, or from a caller it does not allow, with `ErrorResponse` `PERMISSION_DENIED`. Authentication, when added, attests the same identity.

**`operator`**: the person at the caller (`carl`), for the audit trail. Optional. A server MUST NOT grant or refuse anything on it: authority sits with the station, and persons at one station share it.

## 4. Message definition specification


Most messages include a timestamp field, following the [Google Protobuf Timestamp specification](https://protobuf.dev/reference/protobuf/google.protobuf/#timestamp). The primary timestamp represents the system time of the logging computer. If synchronization with, or tracking of, other timekeeping devices or systems is logged with subject `time`.

## 5. Liveliness key-space convention

Keelson uses [Zenoh liveliness tokens](https://zenoh.io/docs/manual/liveliness/) for presence and capability discovery (Layer 1 of the health monitoring architecture). Liveliness is structured into three orthogonal tiers — three independent facts, three independently-declarable tokens — with one of them, the pubsub subject tier, taking a second form for a source that publishes about other entities:

| Tier | Key shape | Mandatory for | Forbidden for |
|------|-----------|---------------|---------------|
| Source-level | `{base_path}/@v0/{entity_id}/*/{source_id}` | Any process with a producing role | Pure consumers (sinks) |
| Pubsub subject-level | `{base_path}/@v0/{entity_id}/pubsub/{subject}/{source_id}` | Sources that publish to keelson pubsub | Sources that publish nothing |
| RPC interface-level | `{base_path}/@v0/{entity_id}/@rpc/{interface}/{version}/*/{source_id}` | Sources that serve RPC | Sources that serve no RPC |
| Target-scoped subject-level | `{base_path}/@v0/{entity_id}/pubsub/{subject}/{source_id}/@target` | Sources that publish that subject under `@target` | Sources that publish only self-observations |

A "producing role" means: the process publishes pubsub data, OR serves RPC, or both. A process holds any combination of tokens consistent with its role.

The fourth row is a *form* of the second rather than an orthogonal fact, and it is declared **in addition to** the plain subject token, never instead of it — see [Section 5.2](#52-pubsub-subject-level-liveliness).

**Declaration order: receive before you advertise.** A token declares capability (Section 5.2), and a process that both consumes and produces is not capable until it can hear. Such a process MUST declare its subscribers and queryables before it declares any liveliness token, so that presence implies the ability to receive. The failure this prevents is not hypothetical: a responder that raises its source token before its subscriber is up invites a consumer to send into a gap where nothing is listening, and without router storage the message is simply lost — the consumer saw "ready" and the responder never heard the request. The scaffolding respects this order (`keelson.scaffolding.serve_rpc` declares every queryable before the interface token); a process that declares tokens itself must do the same, and must put any subscriber it depends on *outside* (before) the `declare_liveliness` block, not inside it.

### 5.1 Source-level liveliness

```
{base_path}/@v0/{entity_id}/*/{source_id}
```

Declared exactly once per producer — the `(entity_id, producer prefix)` pair of §2.1.1 — at session open; undeclared on shutdown (Zenoh delivers leave events automatically on session close, clean or crashed). The token states "the producer identified by `{entity_id}/{source_id}` is present on the bus" — not which category, subjects or interfaces; those are conveyed by the per-capability tokens. A process whose keys extend one producer prefix with scope and identity chunks (§2.1.3) holds one token, at the prefix. A process writing as several producers (one poller fanning out per-channel identities under distinct prefixes) holds one per prefix.

The `*` occupies the category slot (`pubsub`, `@rpc`, ...) because source-level presence is category-agnostic — placing it under a verbatim chunk would misrepresent its scope. Note that since `@rpc` is a verbatim chunk, the wildcard never actually intersects RPC-scoped patterns; RPC capability is discovered through the interface-level token, not through this one.

### 5.2 Pubsub subject-level liveliness

```
{base_path}/@v0/{entity_id}/pubsub/{subject}/{source_id}
```

Same shape as a published pubsub key — for a source publishing about *itself*. One token per subject the source is currently configured or wired to publish. On a subject whose keys carry scope or identity chunks the token ends at the producer prefix (§2.1.1) and every data key extends it. A slot subject (§2.1.1) has no subject-level token.

A source publishing about other entities does not have that shape, and this sentence claimed it did until the gap was noticed: its keys carry the `@target/{target_id}` extension (Section 2.1.3), which no wildcard crosses. Such a source declares a **second, target-scoped token** per subject:

```
{base_path}/@v0/{entity_id}/pubsub/{subject}/{source_id}/@target
```

**In addition to the plain token, not instead of it.** The two state different things and both are true of an AIS receiver: the plain token says *this source is configured to publish `location_fix`*, and the target-scoped one says *what it publishes on that subject is about others*. Declaring only the target-scoped form would remove the source from every existing discovery query, since none of them crosses `@target`; declaring only the plain form is the pre-existing state, in which the advertised key is one the source never writes a sample to.

The key **ends at `@target`**, with no target id and no wildcard after it. It reads as *this source publishes this subject under `@target`* and makes no claim about which targets. Because `**` matches zero or more chunks, both target discovery patterns in Section 5.5 reach it; a query for one concrete target (`.../@target/mmsi_123`) has a chunk more than the token and returns nothing. No published key ever equals it, since every sample carries a target id after `@target`, so the token cannot be mistaken for data. Whether a given target exists is answered by the data and the consumer's own staleness rule, as in Section 2.1.3, never by liveliness.

A target producer commits to subjects, never to a roster of targets — a target appearing is a `put()` and a target disappearing is silence (Section 2.1.3) — so there is **no per-target token and no registry of live targets**. That is what keeps a large contact population free of per-contact bus state, and it is deliberately not traded away for discoverability.

**The token declares capability, not activity**: "I am configured to publish on this subject; when conditions warrant, data will appear." It commits to no publication rate and MUST NOT be retracted because data is momentarily absent — many keelson publishers are intermittent by nature (alarms, state changes), and tying token lifecycle to data flow would force arbitrary timeouts or oscillation against silent-but-healthy publishers. Whether data is currently flowing is a separate question, observable via data rate.

* **Static-capability sources** (publishable set fixed by code/config at startup — e.g. the NMEA connector's parser-supported sentence types) declare all subject tokens at session open, even if the physical installation will never produce some of them.
* **Dynamic-capability sources** (hardware enumeration, config reload) declare tokens as capabilities appear and undeclare them when the underlying capability is removed.

### 5.3 RPC interface-level liveliness

```
{base_path}/@v0/{entity_id}/@rpc/{interface}/{version}/*/{source_id}
```

One token per `(interface, version)` pair the source serves — defined in [Section 3.5](#35-rpc-discovery-via-interface-level-liveliness), together with the full-interface rule it implies.

### 5.4 Producer / consumer asymmetry

A process with a producing role MUST declare the source-level token. A pure consumer — one that only subscribes and/or issues RPC queries (sinks, recorders, visualization bridges, ad-hoc debug clients) — MUST NOT declare any liveliness token.

Producer presence is operationally meaningful to other bus participants: consumers need to discover producers. Consumer presence is not; the parties that care whether a recorder is running (the operator, the recording's downstream user) have better channels — systemd / container health checks, log shipping, output artifact inspection. The MUST NOT is deliberately strict: allowing optional consumer declarations would make "entry present" ambiguous. Strict exclusion gives the liveliness set a uniform interpretation: **every entry is a producer**.

### 5.5 Discovery query patterns

| Intent | Pattern |
|--------|---------|
| All live producers on the bus | `{base_path}/@v0/*/*/**` |
| All producers on a specific entity | `{base_path}/@v0/{entity_id}/*/**` |
| All pubsub subjects advertised by any source | `{base_path}/@v0/*/pubsub/*/**` |
| All sources advertising a specific subject | `{base_path}/@v0/*/pubsub/{subject}/**` |
| All subjects advertised by a specific source | `{base_path}/@v0/{entity_id}/pubsub/*/{source_id}` |
| All sources producing data about other entities | `{base_path}/@v0/*/pubsub/*/**/@target/**` |
| All sources producing a specific subject about other entities | `{base_path}/@v0/*/pubsub/{subject}/**/@target/**` |
| All RPC interfaces | see [Section 3.5](#35-rpc-discovery-via-interface-level-liveliness) |

**The first five patterns return no target-scoped token, and the last two return nothing else.** `@target` is verbatim, so the two sets are disjoint by construction rather than by convention — which is why the target-scoped token could be added without changing what any existing aggregator sees, and why a consumer that wants both must ask twice. It is the same dual-pattern idiom subscribers already need (Section 2.1.3), for the same reason.

A received liveliness sample is classified by inspecting the chunk after the entity chunk — **not** by chunk count, since `source_id` may span multiple chunks:

* literal `*` in the category slot → source-level token
* `pubsub` + literal `*` in the subject slot → legacy coarse token (Section 5.7)
* `pubsub` + concrete subject → subject-level token
* `pubsub` + concrete subject + a trailing `@target` chunk → target-scoped subject-level token (Section 5.2)
* `@rpc` → interface-level token

The target case is distinguished by the verbatim `@target` chunk rather than by position, for the same reason the list as a whole does not count chunks: `source_id` may span several. `srv-herakles/sjofartsverket` is a live example.

> **NOTE:** two zenoh matching facts shape these patterns. (1) Wildcards never intersect verbatim chunks: `{base_path}/@v0/**` does NOT receive `@rpc`-tier tokens — a discovery client needs a second subscription with a literal `@rpc` chunk (Section 3.5). (2) A single `*` matches exactly one chunk, so patterns end in `**` wherever a multi-chunk `source_id` may follow. Also note that a subscription for subject-level tokens (`.../pubsub/*/**`) additionally receives source-level and legacy coarse tokens whose own wildcard chunk intersects `pubsub` — which is why classification inspects the received key's literal chunks.

**There is no "what do you publish" procedure.** A source's subject-level tokens *are* its data keys, `{base_path}/@v0/{entity_id}/pubsub/{subject}/{source_id}`, and its interface-level tokens (Section 3.5) are what it can be asked. So keelson defines no `get_data_streams` / `get_queryables`-style procedure: one would restate liveliness and drift from it, and a source that publishes a subject it did not advertise is the defect to fix, not a gap a procedure should paper over (#191). A client builds its source list in three steps:

1. **What is published:** the subject-level patterns above, plain and target-scoped.
2. **What can be asked:** the interface-level patterns of Section 3.5.
3. **What a source is:** its configuration, over `configurable/v1.get_config`, where it serves that interface.

**Finding platforms** is that recipe with one rule added: a platform connector's configuration always carries `platform_type` (the schema default, `vessel`, when the file leaves it out), which is how a platform's document identifies itself among every other configurable source's. One wildcard query, `{base_path}/@v0/*/@rpc/configurable/v1/get_config/**` with no reply consolidation, reaches every configurable source at once; the replies carrying `platform_type` are the platforms. It is live, so it needs no router storage, and a platform that is down is absent rather than stale. `keelson.scaffolding` implements all three: `list_publications`, `list_interfaces` and `list_platforms`.

### 5.6 Querying live tokens

To retrieve all currently live pubsub-related tokens for an entity:

```python
replies = session.liveliness().get("keelson/@v0/landkrabban/pubsub/**")
for reply in replies:
    print(reply.ok.key_expr)  # e.g. keelson/@v0/landkrabban/pubsub/location_fix/gnss/0
```

### 5.7 Legacy coarse token (transition)

Before the three-tier structure, each source declared a single coarse token:

```
{base_path}/@v0/{entity_id}/pubsub/*/{source_id}
```

Connectors from prior releases may still hold this shape. During the transition window, aggregators SHOULD treat the legacy token as evidence of source-level presence and subscribe to both shapes; the legacy convention is removed once connectors of operational interest have migrated.

### 5.8 Verbatim chunk isolation

The `@v0` verbatim chunk guarantees that liveliness tokens and subscribers for different major versions are isolated from each other. A subscriber on `@v0/**` will never receive events from tokens declared under `@v1/**`, and vice versa. This is enforced by Zenoh's verbatim chunk matching rules (see [Section 1](#1-common-key-space-design)).

## 6. Route planning and voyage protocol

> **STATUS: PROPOSAL.** This section is the missing half of the route/voyage
> payloads (PR #141): the payloads say what a route *is*, this says how the
> messages refer to each other and what sequence of publishes constitutes a
> correct state change. Without it two implementers will not interop, because
> every rule below currently lives in a comment or nowhere.
>
> Each rule is marked **[as-built]** where an implementation already behaves
> this way (Crowsnest's `routeSync.js`), or **[proposed]** where it is being
> settled here for the first time. The distinction matters: as-built rules are
> descriptions of something that works, proposed ones are open to argument.
>
> **§6.1–6.5.1 and §6.7 now live in [`protocols/route_planning.yaml`](protocols/route_planning.md)** (§8), which is normative for
> them; the headings below remain so references to them still resolve.
> §6.2.1, §6.2.2 and §6.8 stay here as the route data model and its
> decisions. §6.6 (voyage activation) stays here until the navigation-conduct
> protocol (#282) claims the voyage.

### 6.1 Why this section exists

Moved to [`protocols/route_planning.yaml`](protocols/route_planning.md): its purpose.

### 6.2 Reference model

Moved to [`protocols/route_planning.yaml`](protocols/route_planning.md). Its rules are that protocol's first four invariants, worded as they were here: references are stable identifiers, never array indices; a reference to a route is a `RouteRef` pair; and an edition that cannot be resolved is dangling and surfaced, never resolved to `latest`. The `RouteRef` explanation is in its key notes.

### 6.2.1 Waypoint list topology **[proposed]**

RTZ 1.2 is point-to-point: a route runs from its first waypoint to its last and
stops. keelson routes may also be circuits, and a route says which it is in
`Waypoints.topology` (`keelson.RouteTopology`).

**An unset topology MUST be read as `OPEN`.** It MUST NOT be read as "apply the
local convention", which is the ambiguity the field exists to remove. The
fail-safe direction is not in doubt: sailing a circuit as point-to-point stops
the vessel at the last waypoint, while sailing a point-to-point route as a
circuit takes it back over water nobody planned.

The migration consequence is one-time and not detectable: **a route published
before this field existed that relied on a consumer closing the loop must be
republished with `topology = ROUTE_TOPOLOGY_CLOSED`.** Until it is, it reads as
open.

A leg is the outgoing edge of a waypoint. `waypoint[i].leg` describes the edge
to `waypoint[i+1]`.

* Under `OPEN`, the last waypoint has no outgoing leg. A consumer meeting one
  MUST ignore it. An open route of N waypoints has N−1 legs.
* Under `CLOSED`, `waypoint[N-1].leg` describes the edge to `waypoint[0]`. A
  closed route of N waypoints has N legs.

**A closed route MUST NOT be encoded by repeating its first waypoint at the end
of the list.** Waypoint ids are unique within a route — §6.2 rests its whole
addressing rule on that. A repeated endpoint gives two `ScheduleElement`s the
same `waypoint_id` and gives `RouteExecution.next_waypoint_id` two referents.
The duplicate-endpoint encoding is what an implementer will otherwise reach for,
so it is forbidden by name.

`CLOSED` requires at least two waypoints. A validator SHOULD raise a
`RouteIssue` at exactly two, where the circuit degenerates to coincident
out-and-back geometry.

**RouteExecution wraps.** On the closing leg,
`RouteExecution.current_leg_from_waypoint_id` is the last waypoint and
`next_waypoint_id` is the first. A consumer MUST NOT derive "next" by
incrementing a position in the waypoint list. `distance_to_next_waypoint_m` and
`bearing_to_next_deg` are defined against `next_waypoint_id` and need no special
case.

**RTZ interop loses two different things, and neither loss may be silent.**

*The topology flag.* RTZ 1.2 cannot carry it. An exporter MUST either append a
copy of the first waypoint with a fresh RTZ integer id, or record the loss; it
MUST NOT export a closed route as open without doing one of the two. An importer
meeting a route whose last waypoint coincides with its first SHOULD drop the
duplicate and set `topology = CLOSED`.

*Leg placement — the one that corrupts data rather than dropping a flag.*
keelson hangs leg-borne data on the waypoint the leg **leaves**; RTZ hangs it on
the waypoint the leg **arrives at**. RTZ's own definition is explicit: "each
waypoint contains information related to the leg from the previous waypoint",
and the arrival-indexed payload named there includes speed and cross-track
limits. So the meaningless leg swaps ends — RTZ's is on the first waypoint, and
validators warn on it; keelson's is on the last, under `OPEN`.

Conversion is therefore a shift of one waypoint, and it is a MUST in both
directions:

* An exporter MUST place `waypoint[i].leg`, and `waypoint[i].planned_sog_knots`
  with it, onto RTZ waypoint *i+1*. Under `OPEN`, keelson's last waypoint has no
  leg to place and RTZ waypoint 0 receives none.
* An importer MUST place each RTZ waypoint's leg onto keelson waypoint *i−1*. An
  RTZ waypoint 0 that carries a leg at all is malformed; its leg is dropped.

A converter that copies leg-for-leg without shifting produces a route that is
well-formed, plausible, and wrong — every speed and every XTD limit attached to
the neighbouring leg. That is why this is a MUST rather than a note: nothing
downstream can detect it, and an implementation that does not shift is not an
RTZ implementation.

**The shift composes with the closed-route rule** rather than competing with it.
Under `CLOSED` the closing leg lives on keelson's last waypoint, and the
duplicate-of-first that the exporter appends is exactly the RTZ waypoint that
leg shifts onto. An implementer who applies only one of the two rules gets a
circuit whose closing leg is either lost or attached to the wrong end, so they
are stated together here.

Two costs are accepted rather than solved here:

* **A schedule covers one pass.** `Schedule.element` maps 1:1 to waypoints by
  id, so the arrival back at `waypoint[0]` that closes the circuit has no
  schedule element — an N+1th element would need a duplicate id, which the rule
  above forbids.
* **Terminal behaviour is out of scope for this edition.** Whether a voyage
  stops, holds, or goes round again on reaching the end is execution policy, not
  geometry: the same circuit is surveyed once by one voyage and shuttled round
  for eight hours by the next. When it lands it lands on `keelson.Voyage`,
  beside `rerouting_policy` — which was itself moved off `Route` (tag 21, now
  `reserved`) for this reason — and **not** as a further member of
  `RouteTopology`, which would put an execution policy back inside the artifact.

### 6.2.2 Variable-width XTD corridors **[proposed]**

A leg's cross-track corridor is by default **fixed width**: two parallel lines,
`xtd_port_m` and `xtd_starboard_m` off track. That cannot say "narrow to 20 m
past the shoal, open to 150 m after it", which is exactly what a planner draws
in confined water. `Leg.xtd_corridor_mode = VARIABLE` says the corridor is the
drawn boundary in `xtd_port_boundary` / `xtd_starboard_boundary` instead.

* **UNSPECIFIED reads as FIXED.** Every leg published before the field existed
  is a fixed-width corridor.
* **The boundary covers the leg and the turn at its far end**, i.e. the turn at
  `waypoint[i+1]` for `waypoint[i].leg`. Placement follows the leg rule in §6.2.1:
  a converter that shifts the leg shifts its boundary with it.
* **`position` is authoritative.** `along_track_fraction` / `offset_m` are an
  editor's anchor for keeping a vertex attached to a moving leg; a monitor
  never reads them.
* **A consumer ignores both boundary lists unless the mode is VARIABLE**, so a
  shape left behind when a planner switches back to FIXED is inert rather than
  silently sailed.
* **The metre fields are the inscribed corridor.** Under VARIABLE,
  `xtd_port_m` / `xtd_starboard_m` MUST NOT exceed the closest approach of that
  side's boundary to track, measured from `position`, never from the anchor. A
  monitor that does not evaluate the boundary falls back on them, so it
  over-alarms on the wide stretch and never under-alarms at the narrow one:
  the direction an XTD limit has to fail. It costs the producer one `min()` on
  save. Such a monitor SHOULD still report reduced fidelity, which is why its
  alarm may come early.
* **The monitoring pair follows the same rule.** `xtd_monitoring_port_m` /
  `xtd_monitoring_starboard_m` MUST NOT exceed that closest approach either.
* **Boundaries are continuous across a junction.** Where `waypoint[i].leg` and
  `waypoint[i+1].leg` are both VARIABLE, the last vertex of the first leg's
  boundary on a side SHOULD coincide with the first vertex of the next leg's
  boundary on that side, so a monitor meets neither a gap nor an overlap.
* **Not a default.** A boundary is drawn for one stretch of water, so
  `xtd_corridor_mode` and both boundary lists on `DefaultWaypoint.leg` are
  ignored: a leg that sets neither is FIXED, and the metre defaults apply as
  before.

RTZ 1.2 has no variable-width corridor. An RTZ exporter carries only the metre
fields.

### 6.3 The edition store

The route family's key table, the edition store and the durability rule moved to [`protocols/route_planning.yaml`](protocols/route_planning.md): its key table (with each key's shape, storage and cardinality) and its key notes. The rule that an edition key, once written, MUST NOT be rewritten is one of its invariants.

The voyage-scoped rows of this section's table stay here until the navigation-conduct protocol (#282) claims them. **[as-built]**

| Key | Shape (§2.1.1) | Persisted | Cardinality |
|---|---|---|---|
| `voyage/{voyage_id}` | instance | yes | one per voyage |
| `route_execution/{voyage_id}` | slot | no | 1 Hz, latest wins |
| `envelope_exceedance/{voyage_id}/{exceedance_id}` | instance | yes | one key per breach, restated until it clears |

These instance keys predate §2.1.1 and carry no producer chunk; see the migration note there.

The voyage-scoped navigation decision records (`encounter`, `navigation_advice`,
`advice_disposition`) are keyed and persisted as set out in
[protocols/navigation_decisions.md](protocols/navigation_decisions.md),
including the `novoyage` sentinel.

`voyage` and `navigation_state` are specified in
[protocols/navigation_conduct.md](protocols/navigation_conduct.md): who may write
the voyage slot, how a route edition becomes an active voyage, and how the
navigation process is directed. That protocol declares `voyage/{voyage_id}` a
slot rather than an instance key — §2.1.1's definition of a slot is what this key
has always been, and the label above predates it. The wire key is unchanged.

An edition key, once written, MUST NOT be rewritten. Editions are the audit
trail; a mutable edition is not one.

**Library helpers.** **[as-built]** The keys, the bump, the reference and the
lease of this section are library code in both SDKs. Use them rather than
re-implementing the choreography by hand — every failure they prevent is a
silent one:

| | Python | JavaScript |
|---|---|---|
| Keys of the edition store and its siblings | `keelson.routes.construct_route_*_key`, `parse_route_key` | `constructRoute*Key`, `parseRouteKey` |
| The read-before-write guard | `edition_conflict` | `editionConflict` |
| The §6.4 bump, three publications in order | `bump_edition` (pure); `keelson.scaffolding.publish_edition_bump` (reads the store, refuses on a conflict, publishes) | `bumpEdition`; `publishEditionBump(get, put, …)` |
| Resolving a `RouteRef`, dangling surfaced (§6.2) | `keelson.scaffolding.resolve_route_ref` | `resolveRouteRef(get, …)` |
| The signing input (§6.3.1) | `edition_signing_input` | `editionSigningInput` |
| Waypoint defaults, by presence (§6.2) | `merge_waypoint_defaults` | `mergeWaypointDefaults` |
| A lease on the receiver's clock (§6.5.1) | `LeaseTracker` | `LeaseTracker` |

The bump reads the store before every write, lease or not: an edition
`N+1` that already exists, or a `latest` that is not `N` (behind as well as
ahead), refuses the bump and publishes nothing. The edit lease is advisory
(§6.5); the store is what stops two editors both writing `N+1`.

**A router storage recipe.** Durability is the router's `storage_manager`
configuration, and nothing in-band says when it is missing: a `get` on an
unstored edition looks exactly like a dangling reference. The persisted rows of
the table above need a **persistent** volume. A `memory` volume loses every
edition at the router's next restart, and an edition is published once and never
again — a voyage pinned to it is left with a dangling `RouteRef` (seen in
practice). A `memory` volume also does not answer wildcard queries (§7.3).
With the RocksDB backend (`libzenoh_backend_rocksdb`, not shipped in the
`eclipse/zenoh` image):

```json5
plugins: {
  storage_manager: {
    backend_search_dirs: ["/zenoh_backends"],   // where the backend .so lives
    volumes: { rocksdb: {} },
    storages: {
      route:              { key_expr: "rise/@v0/*/pubsub/route/**",
                            volume: { id: "rocksdb", dir: "route", create_db: true } },
      route_change_event: { key_expr: "rise/@v0/*/pubsub/route_change_event/**",
                            volume: { id: "rocksdb", dir: "route_change_event", create_db: true } },
      route_signature:    { key_expr: "rise/@v0/*/pubsub/route_signature/**",
                            volume: { id: "rocksdb", dir: "route_signature", create_db: true } },
      voyage:             { key_expr: "rise/@v0/*/pubsub/voyage/**",
                            volume: { id: "rocksdb", dir: "voyage", create_db: true } },
    },
  },
},
```

- Write `@v0` explicitly. `rise/**` never matches it: a verbatim chunk is matched
  only by an identical one, so a storage on `rise/**` stores nothing.
- `route/**`, not `route/*`. The edition store's `source_id` is several chunks
  (`{route_id}/edition/{N}`), and one storage holds both the editions and
  `latest`.
- `route_status`, `route_edit_authority` and `route_edit_request` are not
  persisted, by design: their table rows say *no*.
- Replace `rise` with the deployment's base path, and `*` with an entity id to
  scope a storage to one vessel.

`envelope_exceedance` is the durable half of the operational-limit pair, and the
split is the same one this table already draws for routes: `route_execution`
carries the live standing of every monitored limit and is not persisted, so it
structurally cannot be the evidence record. Its key is written more than once —
at detection, on each change of response, and when the breach clears — and
**every record restates the whole breach**, so the store's last value is the
complete one rather than the most recent fragment. Without that rule the closing
record would overwrite the detection latency, which is the one thing no consumer
can reconstruct.

#### 6.3.1 What a route signature signs **[proposed]**

Moved to [`protocols/route_planning.yaml`](protocols/route_planning.md): the signing rule and its verification steps are its key notes (*What a route signature signs*), and the `sign_and_verify` flow.

### 6.4 Choreography: edition bump

Moved to [`protocols/route_planning.yaml`](protocols/route_planning.md): the three publishes are its `edition_bump` flow and key notes, the ordering and the single audit channel are invariants, and the orphan edition is under *Not solved*.

### 6.5 Choreography: the edit lease

Moved to [`protocols/route_planning.yaml`](protocols/route_planning.md): the lease is its `route_edit_authority` lifecycle and three lease flows, and the token rules are invariants.

#### 6.5.1 Expiry is evaluated on the receiver's own clock **[proposed]**

Moved to [`protocols/route_planning.yaml`](protocols/route_planning.md): the rule is an invariant and its explanation, with the field table, is in the key notes (*Lease expiry on the receiver's clock*). It applies to `command_authority` too.

`command_authority` is being succeeded by the conn — [`protocols/conn.yaml`](protocols/conn.md)
and the `conn/v1` interface, coxswain's design adopted by keelson in
[decision 0001](decisions/0001-coxswain-conn.md). The conn applies the same rule
without a lease: the vessel's supervisor revokes the conn when the holder's
setpoint stream has been silent for the vessel's claimant heartbeat, measured on
the supervisor's own clock.

### 6.6 Choreography: voyage activation

**Execution lifecycle lives on `VoyageStatus` alone.** **[as-built]**

A route is a *plan*; a voyage is an *execution of a plan*. `Route.status`
describes the plan's authoring/quality state and MUST NOT be moved to reflect
that a voyage is running. Activating a voyage therefore does **not** touch the
route:

```text
1. voyage/{voyage_id}         Voyage{status=VOYAGE_STATUS_ACTIVE, route_ref}
2. route_execution/{voyage_id} begins at 1 Hz, published by the vessel
```

This is what removing the `route_active` / `voyage_active` subjects (§2 of the
review) made expressible: with lifecycle in exactly one field, there is no
second place for it to disagree with itself.

### 6.7 How a route comes into existence: the planner RPC

Moved to [`protocols/route_planning.yaml`](protocols/route_planning.md): the four procedures are its planner actions and the `plan_and_select` and `validate` flows, the key space and table are in its key notes, and the three properties are invariants.

### 6.8 Decisions on the questions this section opened

The first five were listed as open questions in the first draft of §6. The sixth
and seventh were raised later, both by the same consumer — one that had been
closing route loops by convention, and shifting leg data by one waypoint to
speak this schema. The eighth came out of reviewing the envelope-exceedance
record (#222, #226). All eight are now settled. They are kept here, with their
reasoning, because a decision whose argument is lost gets relitigated — and
because three of them constrain future work rather than ending it.

1. **Lease clock skew — receivers arm their own deadline.** A receiver MUST NOT
   compare `expires_at` to its own clock; it arms
   `local_time_of_receipt + lease_ttl_seconds` on every accepted message. See
   §6.5.1. A duration is the only lease quantity on the wire that survives two
   sites disagreeing about the time.

2. **Signature canonicalisation — sign the stored edition bytes.** There is no
   canonical protobuf encoding to define, and §6.3.1 does not try to invent one:
   the signing input is the `Envelope.payload` bytes already stored at
   `route/{route_id}/edition/{N}`, which §6.3 guarantees are immutable.
   Signatures moved out of `Route` into `keelson.RouteSignatures` on the
   `route_signature` subject, because a signature list inside the document it
   signs is circular.

3. **`google.protobuf.Any` — kept for vendor extensions, removed everywhere
   else.** The two uses were not equivalent, so they did not get the same
   answer. `Route.extensions` **keeps** it: RTZ 1.2 / S-421 is an interchange
   format that must carry vendor data keelson does not model, which is the
   documented-leak case the interface design principles allow. It comes with the
   obligation that a consumer which cannot resolve a `type_url` passes the entry
   through unchanged rather than dropping it, so a round-trip stays lossless.
   `RouteChangeEvent.diff` was **removed** (field 10 `reserved`): it was
   convenience, not a format requirement, and an audit record no independent
   consumer can decode is not an audit record. `change_summary` already carries
   the readable one.

4. **The planner RPC — now `interfaces/RoutePlanner.proto`.** **[settled]** This
   was deferred on the grounds that an interface could not import
   `keelson.Route`, because the two proto trees were compiled with only their
   own directory on the include path. #153 landed as #169 and removed that
   restriction: `messages/payloads` is on the interfaces include path, and the
   generators rewrite payload imports so a shared type is generated once and
   referenced, not registered twice. `interfaces/VehicleMission.proto` already
   relied on it. The service is registered as `route_planner/v1`.

   The shapes were not transcribed as-built. `plan_route` took a `keelson.Route`
   "template" and `get_route` / `select_route` took a `Route` carrying only an
   id — an overloaded request is exactly what *Closed sets over opaque escape
   hatches* argues against. They are now `PlanRouteRequest` and
   `keelson.RouteRef`; the latter addresses an edition, which an id alone could
   not. This breaks `keelson-processor-route-planner`, which has to move to the
   versioned RPC key shape anyway.

5. **The two waypoint types stay separate; the coordinate is what converges.**
   **[settled]** `keelson.Waypoint` is a plan artifact — stable id, revision,
   turn radius, wheel-over distance, operational context, outgoing leg. The
   autopilot mission item — position, altitude, acceptance radius, hold time —
   is the other. They are not two spellings of one concept, and merging them
   would produce a union that serves neither. The genuine duplication is one
   layer down: three geographic-position representations
   (`foxglove.LocationFix`, `interfaces/Coordinate`, and the lat/lon inside
   `LocationFix`).

   #153 landed as #169 and settled both halves. The mission item moved out of
   `interfaces/VehicleMission.proto` into the shared domain-type pool
   (`messages/payloads/Mission.proto`) and is named **`keelson.MissionWaypoint`**
   — it could not keep the bare `Waypoint`, which is this section's plan
   artifact. Both now carry `keelson.Coordinate` for position: this section's
   `Waypoint.position` moved off `foxglove.LocationFix`, since a planned
   waypoint is a referent, not a measurement, and has no use for a covariance
   matrix or fix quality.

   Still on `foxglove.LocationFix` and arguably mis-typed by the same test:
   `CircleGeometry.centre`. A defined circle centre is a referent too. Left as
   found rather than widened here.

6. **A route says whether it closes; a voyage says what to do when it ends.**
   **[settled]** `keelson.Route` is RTZ 1.2-aligned, and RTZ is point-to-point,
   so a producer whose route was a circuit had to either repeat the first
   waypoint at the end or leave the closing to the consumer's convention. Both
   are silent, and the second is wrong the first time a consumer offers not to
   loop. §6.2.1 settles it with `Waypoints.topology`.

   An enum, `keelson.RouteTopology`, rather than a `bool closed`. Every plain
   bool in this family is a latch or a permission (`Waypoint.lock`,
   `auto_reroute_allowed`); every two-valued classification of the artifact is
   an enum with `UNSPECIFIED` (`GeometryType`, `EnvelopeBound`,
   `Schedule.Origin`). The enum also buys presence for free, which this family
   otherwise pays for with `optional` throughout — `OPEN` says the author
   considered closure and declined it, which `false` cannot — and it leaves room
   for out-and-back, which is a third topology rather than a second flag.

   It lives on `Waypoints`, not `RouteInfo` or the `Route` root: its whole
   content is a statement about that ordered list, saying which waypoint the
   last one's leg runs to, and a consumer holding the list must be able to read
   it without reaching back to a sibling. `RouteInfo` was the runner-up, because
   it doubles as `PlanRouteRequest.constraints` and would have made a circuit
   requestable for free; rejected because everything else in that block is a
   physical bound, and adding `PlanRouteRequest.topology` costs nothing.

   A Slipway-defined key in `Route.extensions` was declined. The extension slot
   is for vendor data keelson does not model (item 3), not for a consumer
   deciding what a keelson route means — and "does this route close" is a
   question about the route, which only the schema can answer once for
   everyone.

   Terminal behaviour — stop, hold, or go round again — is deliberately not
   here. It is execution policy, and when it lands it lands on `keelson.Voyage`
   beside `rerouting_policy`, which was itself moved off `Route` for the same
   reason. Folding it into `RouteTopology` as a `REPEATING` member would put an
   execution policy back inside the artifact and could not express a circuit
   sailed exactly once.

7. **Legs are indexed by departure here and by arrival in RTZ; keelson keeps
   its convention and the conversion is specified instead.** **[settled]** RTZ
   1.2 hangs leg data on the waypoint the leg arrives at — "each waypoint
   contains information related to the leg from the previous waypoint", speed
   and cross-track limits included. This schema hangs it on the waypoint the
   leg leaves. The divergence had gone unnoticed in both directions: this file
   claimed RTZ alignment without qualification, and the one consumer that
   converts correctly did so on the stated grounds that keelson matched RTZ and
   its own circuit geometry did not. Neither was true, and the conversion was
   right by accident of a different argument.

   Keelson keeps departure-indexing. It is internally coherent — `Waypoint.leg`,
   `planned_sog_knots` and `ScheduleElement`'s leg forecast all read the same
   way — and it pairs with §6.2.1's closed topology at N legs for N waypoints
   with no waypoint left over. The superset claim in `Route.proto` is about
   content, not field placement, and now says so.

   Flipping to arrival-indexing was rejected: it would silently invert the
   meaning of two already-published fields under unchanged tag numbers, which is
   the failure mode this section exists to prevent, and a decoder cannot tell an
   old producer's bytes from a new one's. Flipping with renamed fields would be
   safe but disproportionate to a conversion that is one line at each boundary.
   So the rule is written down instead, as a MUST in both directions in §6.2.1 —
   because the alternative to writing it down is what already happened: a
   correct implementation resting on a false premise, one refactor away from
   being "simplified" into a shift-free copy that no test downstream can catch.

8. **Operational envelope: a route restricts the passage; capability belongs to
   the vessel and varies with context.** **[settled]** (#226) One name had been
   covering two things with different authors, lifetimes and responses:

   | | Capability envelope | Passage restriction |
   |---|---|---|
   | What it says | What the system was validated to do | When *this passage* should be attempted |
   | Author | System integrator, class, type approval | Voyage planner |
   | Lifetime | A configuration and autonomy level | One route edition |
   | Breach means | The safety case is void: degrade autonomy, hand back control | The plan no longer fits: hold, reroute, slow down |

   `RouteInfo`'s limit block **is the passage restriction**, and nothing in a
   route asserts capability. The platform configuration's `operational_limits`
   **is the capability envelope**, in its degenerate form. It is a box, and
   capability is not one: it couples axes (strong wind alone is fine, poor
   visibility alone is fine, both together are not) and it is conditioned on
   context (the wind limit in a TSS with traffic is lower than in open water).
   Capability is a set of *(context → limits)*.

   Three rules follow:

   * **Legs carry context labels and limits from their own geometry or plan.**
     Leg-specific limits include speed over ground and through water, the
     cross-track corridor, minimum depth, under-keel clearance, and vessel
     dimension bounds. Legs carry no environmental thresholds for wind,
     waves, or visibility. `RouteInfo` holds route-wide environmental passage
     restrictions. The platform's capability envelope determines capability
     limits using context such as `colreg_traffic_intensity`,
     `colreg_situation`, and hazard zones. A wind limit copied from that
     envelope onto a leg could become stale when an input changes.
   * **The context-conditioned envelope is a versioned, approvable platform
     artifact, evaluated through `warrant_aggregator`** (#413, #414). A
     coupled, context-conditioned envelope is a defeasible argument, which is
     what the warrant machinery implements; growing `RouteInfo`'s block into
     conditions would end in a rule language embedded in a route message,
     without the evidence record. A capability breach withdraws a claim and
     caps `operational_authority`; a passage-restriction breach is an
     `envelope_exceedance`.
   * **Where the effect is measurable, constrain the effect rather than the
     cause** (§2.2.1).

   Two loose ends are settled with it:

   * **Speed precedence: the tightest bound wins.** On a leg, the effective
     Speed Over Ground bound is the intersection of the route's
     `min_speed_knots` / `max_speed_knots` and the leg's `sog_min_knots` /
     `sog_max_knots`: the highest minimum and the lowest maximum. A leg narrows
     the route and never widens it. A leg whose bounds do not intersect the
     route's is a route issue for `validate_route` to report; a validator MUST
     NOT pick a winner. The same precedence applies to future restrictions
     from the leg's geometry or plan that refine a route-wide bound of the
     same kind.
     Speed Through Water has no route-level bound; a leg's `stw_*` stand alone.
   * **`limit_id` naming** (`EnvelopeExceedance`, `EnvelopeLimitState`). A
     passage restriction is named by its `RouteInfo` field, bare
     (`max_wind_gust_mps`), as before. A leg bound in force because it is the
     tighter one is `leg.<field>` (`leg.sog_max_knots`). The `capability.`
     prefix is reserved for the capability artifact (#413) and is never used
     for a route's limits. It stays a string, for the reason its comment gives.

   Still open: nothing compares the level a route was authored for
   (`RouteInfo.autonomy_level`) with the level the vessel can justify
   (`OperationalAuthority.level`) (#415).

Item 4 waits on the service definition landing alongside the unified proto
trees; item 5 is settled. Both were symptoms of `messages/` and `interfaces/`
being separate worlds that cannot refer to each other, which is what #153
fixed.

---

## 7. Collaborative checklist protocol

> **STATUS: PROPOSAL.** The `Checklist*` payloads say what a checklist *is*.
> This section says how several sites working one procedure at once converge on
> the same answer, and which keys have to survive a restart for any of it to
> work. Without it the payloads are a data model with the hard half left in
> proto comments.
>
> Marked **[as-built]** where an implementation already behaves this way
> (Crowsnest's `useChecklistSync.js` and the Logline Android client's
> `ChecklistSync.kt`, which are independent transcriptions of the same rules),
> or **[proposed]** where it is settled here for the first time.
>
> **§7.1–7.4 now live in [the checklist protocol](protocols/checklist.md).**
> The protocol is proposed during the client migration. The headings below
> keep existing references valid. §7.5 covers watch handover.
>
> The proposed `checklist_state/{roc_site}/{run_id}` layout gives each writer
> its own key. During migration, readers fold both key shapes by run ID.

### 7.1 Why this section exists

See the [checklist protocol](protocols/checklist.md) for its purpose.

### 7.2 Merge rules

See the invariants in the [checklist protocol](protocols/checklist.md).

### 7.3 Durability

See the key table and key notes in the [checklist protocol](protocols/checklist.md).

#### 7.3.1 Re-assertion

See the key notes in the [checklist protocol](protocols/checklist.md).

### 7.5 Shared and individual procedures **[proposed]**

`ChecklistProcedure.participation` says who works a run of a procedure.

| Value | Runs | Who may publish progress on a run |
|---|---|---|
| `PARTICIPATION_UNSPECIFIED` | read as `SHARED` | as `SHARED` |
| `PARTICIPATION_SHARED` | one run, worked together | any participant |
| `PARTICIPATION_INDIVIDUAL` | one per person | only the run's creator (`ChecklistState.created_by`) |

- **Unspecified is shared**, so every procedure published before the field existed
  keeps its meaning.
- **An individual run is still a run like any other**: keyed by `run_id`, merged by
  §7.2, stored by §7.3, readable by every station. What changes is who writes it. A
  publisher MUST NOT publish an item event on an individual run it did not create,
  and a receiver SHOULD ignore one whose `operator_id` / `username` is not the run's
  `created_by`. It is a convention between cooperating stations, not access control:
  the bus has no identity to enforce it with.
- **Why it exists.** A watch handover is answered twice, by the outgoing and by the
  relieving operator, each on their own; the value of the record is in where the
  two answers differ. On one shared run the second operator's answer overwrites,
  and §7.2's earliest-completion-wins makes the first answer the only one kept, so
  the disagreement the handover exists to surface is lost.

### 7.4 Deliberately not solved

See the remaining gaps in the [checklist protocol](protocols/checklist.md).

### 7.5 Watch handover **[proposed]**

> **STATUS: PROPOSED.** `ChecklistHandover.proto` says what a handover *is*.
> This subsection says how two stations that reached different answers converge
> on one, and it makes normative the four rules a `.proto` file cannot enforce.
> Shipped as provisional JSON in Crowsnest and in the `watch_handover` connector
> from 2026-08, against
> [#218](https://github.com/RISE-Maritime/keelson/issues/218); the rules below
> are that implementation's, written down. Both now publish
> `keelson.ChecklistHandover` (#239).

`checklist_handover/{handover_id}` is a **last-writer-wins key with more than
one writer**, like `checklist_state` — but the writers are not symmetric and the
record is not a periodic snapshot. It changes two or three times in its life and
each change is made by a different party: the offerer offers, the relief answers,
the vessel may answer after them. §7.2's timestamp fallback is therefore not
enough on its own, and the rest of this subsection is what it is not enough for.

#### 7.5.1 Status precedence

> **A terminal status MUST beat a non-terminal one regardless of timestamps, and
> two DIFFERENT terminal statuses MUST be decided by the precedence below rather
> than by `timestamp`.**

| Rank | Status | Why it sits here |
|---|---|---|
| 1 | `HANDOVER_STATUS_ACCEPTED` | Somebody put their name to the watch. **A timer must never erase a signature.** |
| 2 | `HANDOVER_STATUS_REFUSED` | A deliberate act — a person declining, or a vessel applying a configured floor. Outranks both passive outcomes. |
| 3 | `HANDOVER_STATUS_CANCELLED` | Deliberate, but by the party withdrawing rather than the party who was asked. |
| 4 | `HANDOVER_STATUS_EXPIRED` | Nobody did anything. The weakest terminal, and the one most likely to race the others. |
| — | `ANNOUNCED`, `OFFERED`, `PENDING_VESSEL` | Live. Never beats a terminal, whatever its timestamp claims. |

> **Two different live statuses MUST be decided by the live order
> `PENDING_VESSEL` > `OFFERED` > `ANNOUNCED`, not by `timestamp`.**

Each live status is written by a different party — the announcement and the offer
by the offering station, `PENDING_VESSEL` by the relief — so a late re-delivery of
an earlier one would otherwise roll the record back by whose clock is faster: an
announcement overwriting an offer, or an offer overwriting a signature. Two copies
of the *same* live status fall through to `timestamp`.

The case this exists for: **the relief declines at the same moment the offering
station's deadline passes, and both publish.** While `ACCEPTED` and `CANCELLED`
were the only terminals, "terminal beats non-terminal" happened to be a total
order — only the relief could accept and only the offerer could cancel, so two
stations could never reach different terminals. With four they can, and this race
is the common instance. Falling through to last-writer-wins there decides a
safety record by whose clock is faster.

The enum numbering in `ChecklistHandover.proto` is laid out to agree with this
table as a mnemonic. **This table is normative and the numbering is not** — a
future terminal status will be appended at the end whatever its precedence,
because renumbering silently reinterprets every record already in storage.

#### 7.5.2 Merge rules **[proposed]**

> **A receiver MUST NOT assign a received `ChecklistHandover` over local state.**

| Field | Rule |
|---|---|
| `status` | §7.5.1. Terminal beats live; two different terminals by precedence; two copies of the *same* terminal fall through to `timestamp`, which is right — precedence is for disagreements, not for re-deliveries. |
| `vessel_status`, `open_items`, `active_risks`, `key_communications` | **Frozen at the first `OFFERED`. Never merged, never edited.** An `ANNOUNCED` record carries none of them, and a receiver takes them from the offer. A briefing is a statement of conditions at an instant; one that updates after it was signed for is a record of something that did not happen. A receiver keeps the copy it holds and MUST NOT take these from a later publish. |
| `offered_at`, `offered_by`, `expires_at` | Set once by the offering station, immutable thereafter. `expires_at` is set at the first write — `ANNOUNCED` where the station announces — so one deadline covers the announcement and the offer. |
| `announced_at`, `offered_to`, `roles`, `group_id`, `group_size` | Set at the first write (`ANNOUNCED`, or `OFFERED` by a station that does not announce), immutable thereafter. A relief must not sign for more, or less, than it was told. An empty `roles` is read as `ROLE_WATCH`. |
| `respond_by` | Set once by the offering station at `OFFERED`, immutable thereafter, never later than `expires_at`. Unset means no response window. |
| `review_started_at` | Written by the **relieving** station on an `OFFERED` record, once. **Never cleared; a merge keeps the earlier of two values**, not the later record's — a republish by the offering station that does not carry it must not erase it. |
| `accepted_at` | When the **relief** signed. **MUST NOT be moved by a later vessel answer** — those are two instants and the record keeps both. |
| `vessel_confirmed_at`, `vessel_verdict` | Written by the vessel's answer, on confirmation and refusal alike. A confirmation recording *why* the vessel was willing is as much of an audit trail as a refusal. |
| `refusal_source` | Stated by the refusing writer, never inferred by a receiver from the absence of `refused_by`. An absence reads as "unknown", not as "the vessel". |
| `run_id` | Set at offer. `ChecklistState` carries no handover id; the reverse link is derived locally by matching this field. |
| anything else | The value from the record with the later `ChecklistHandover.timestamp`. A record with no timestamp loses to one that has it. |

#### 7.5.3 Who may write what **[proposed]**

| Transition | Writer |
|---|---|
| → `ANNOUNCED` | The outgoing operator's station, when it names the relief. Mints `handover_id`, `expires_at`, and for a multi-vessel handover `group_id` with one record per vessel. Optional: a station may offer without announcing. |
| `ANNOUNCED` → `OFFERED` | The offering station only, freezing the briefing. |
| → `OFFERED` | The outgoing operator's station. Mints `handover_id` and `expires_at` unless it announced first. |
| `OFFERED`, `review_started_at` set | The relieving operator's station, when its operator opens the briefing. The status does not change. |
| → `PENDING_VESSEL` / `ACCEPTED` | The relieving operator's station. Which of the two is a **deployment** decision, not a property of the record: a fleet running no `watch_handover` connector must not have every handover stall in `PENDING_VESSEL`. |
| → `REFUSED` with `REFUSAL_SOURCE_OPERATOR` | The relieving operator's station. |
| → `ACCEPTED` / `REFUSED` with `REFUSAL_SOURCE_VESSEL` | The `watch_handover` connector. Sets `vessel_verdict` either way. |
| → `CANCELLED` | The offering station only. |
| → `EXPIRED` | **The offering station only.** Every station may *derive* that an offer is dead from `expires_at`; exactly one may publish it. Without the single-writer rule, N stations publish N `EXPIRED` records for one offer. |

#### 7.5.4 Expiry is on the record, not in a timer

> **A receiver MUST derive expiry from `expires_at` on the record, and MUST NOT
> arm a local timer against its own clock for it.**

This is the **opposite** of the lease rule in §6.5.1, deliberately, and a reader
who knows §6.5.1 should read this paragraph before assuming it is a defect. A
lease is a mutual-exclusion interlock: an early expiry lets two stations act at
once, so it arms on the receiver's own clock and never on a remote timestamp. A
handover offer interlocks nothing. It is a durable record that outlives every
tab, so a station booting an hour later must reach the same verdict as one that
watched the deadline pass — and it cannot, if the deadline only ever existed in
somebody else's timer. The cost is trusting the offering station's clock; the
worst case is an offer that looks stale a few seconds early.

The same holds for the response window: an `OFFERED` record is dead once
`respond_by` has passed with no `review_started_at`, or once `expires_at` has
passed, whichever is first. Starting the review lifts `respond_by` and leaves
`expires_at` as the deadline.

#### 7.5.5 A reading must be able to say "no source"

> **A consumer MUST NOT render a `ChecklistHandover.Reading` as a measurement
> unless `availability == AVAILABILITY_AVAILABLE`.**

Own-ship values that default to `0` and are re-zeroed on platform switch cannot
distinguish a measured zero from an unconfigured sensor. On a handover that
matters more than anywhere else in a system: a briefing reading `0.0 kn` when the
truth is "no GNSS" is worse than one reading nothing, because the relief believes
it. IEC 62288 asks for the same distinction on the display side.

`Reading` encodes it twice, on purpose. The `value` oneof carries explicit
presence, so a set `0.0` is distinguishable from a defaulted one; `availability`
says *why* there is no value, which presence alone cannot — "no GNSS fitted" and
"the GNSS failed" are both absences and a relief needs to be told which. The
`AVAILABILITY_UNKNOWN = 0` sentinel, and any value a build does not recognise,
both fail closed under the MUST above.

### 7.6 Pilot card **[proposed]**

> **STATUS: PROPOSED.** `PilotCard.proto` says what a card *is*. This
> subsection says how two stations holding different copies converge on one,
> and it makes normative the three rules a `.proto` file cannot enforce.
> Shipped as provisional JSON in Crowsnest since 2026-09, against
> [#312](https://github.com/RISE-Maritime/keelson/issues/312); the rules below
> are that implementation's, written down.

`pilot_card/{card_id}` is the master–pilot exchange card (IMO A.601(15)
Appendix 1) as a **stored record on the ROC tree**: persisted, **one key per
card, forever** — a signed card is never deleted, only superseded. It is not a checklist run:
the unit is one exchange, it names two people, and it is finished by a
signature rather than item by item. It is not a measured card either — every
figure on it carries a `FigureSource`, and the whole point of the signature is
that the master said so.

Like `checklist_handover` it is a last-writer-wins key with more than one
writer — the station drafting it, the station where the master signs, the
station where the pilot acknowledges — and, like the handover, §7.2's timestamp
fallback is not enough on its own.

#### 7.6.1 Status precedence

> **`CARD_STATUS_SIGNED` MUST beat every other status regardless of
> timestamps, and `CARD_STATUS_VOID` MUST beat `CARD_STATUS_DRAFT`.**

| Rank | Status | Why it sits here |
|---|---|---|
| 1 | `CARD_STATUS_SIGNED` | The master put their name to it. **Nothing un-signs a card**: a slow station republishing a stale draft over a signature must lose whichever order the copies arrive in. |
| 2 | `CARD_STATUS_VOID` | An abandoned draft. Outranks the draft it abandons, so a redelivered draft does not resurrect it. |
| — | `CARD_STATUS_DRAFT` | Live. Never beats a terminal, whatever its timestamp claims. |

The enum numbering in `PilotCard.proto` agrees with this table as a mnemonic.
**The table is normative and the numbering is not.**

#### 7.6.2 Merge rules **[proposed]**

> **A receiver MUST NOT assign a received `PilotCard` over local state, and
> MUST NOT take the body of a SIGNED card from any later publish.**

| Field | Rule |
|---|---|
| `status` | §7.6.1. Terminal beats live; two different terminals by precedence; two copies of the *same* status fall through to the rules below. |
| `particulars`, `drafts`, `machinery`, `speed_table`, `equipment`, `defects`, `other_information` | **The body. Editable on a DRAFT; frozen from the instant of signing.** Two DRAFT copies: the later `timestamp` wins. Two SIGNED copies: the receiver keeps the copy it holds. A printed card must always match a stored one, and a body that can change after signing is a card that cannot be printed. |
| `master`, `signed_at` | Set once, by the signing station. Two SIGNED copies with different `signed_at`: **the earlier signature stands** — a second station signing the same draft does not re-date the first. |
| `pilot` | The pilot's receipt. Only on a SIGNED card, only once, and it never touches the body. Two SIGNED copies: kept from whichever has it. |
| `superseded_by` | Written onto a SIGNED card when a revision of it is opened, and the one change a signed card accepts besides `pilot`. Two SIGNED copies: kept from whichever has it. |
| `revision_of`, `created_by`, `created_at`, `card_id`, `vessel` | Set at creation, immutable thereafter. |
| anything else | The value from the record with the later `PilotCard.timestamp`. A record with no timestamp loses to one that has it. |

#### 7.6.3 A correction is a new card

> **A SIGNED card's body MUST NOT be edited. A correction MUST be a new card
> whose `revision_of` names the signed one, and the signed one MUST be marked
> `superseded_by` that new card's id.**

A revision keeps the whole body of the card it corrects, including the drafts
and the equipment answers, because it corrects *this* exchange. A **new** card
for the next exchange keeps the particulars, machinery, speed table, open
defects and other information — what does not change between pilotages — and
starts with the drafts empty and every equipment line unanswered, because
those are exactly what the exchange is for.

"The vessel's current card" is the newest SIGNED card with no `superseded_by`.
A consumer MUST NOT delete a superseded card: it is the card that was in the
pilot's hand.

#### 7.6.4 Who may write what **[proposed]**

| Transition | Writer |
|---|---|
| → `DRAFT` | Any ROC station. Mints `card_id`; sets `created_by`, `created_at`, `revision_of`. |
| body edits while `DRAFT` | Any ROC station. Last `timestamp` wins. |
| → `SIGNED` | The station where the master signs. Sets `master` and `signed_at`, once. |
| `pilot` on a SIGNED card | The station where the pilot acknowledges. Once. |
| `superseded_by` on a SIGNED card | The station opening the revision, in the same act as publishing the new DRAFT. |
| → `VOID` | Any ROC station, on a DRAFT only. A SIGNED card is never voided. |

#### 7.6.5 A figure the master did not give is an absence

> **A consumer MUST NOT render a `PilotCard.Figure` whose `value` oneof is
> unset as a number, a blank string, or a zero. It renders as an absence.**

The provisional form seeded particulars from the platform registry, where four
shipped rows spell "no MMSI" as `0`. An MMSI of `0` on a printed pilot card is
not an absence — it is a wrong number with the master's signature under it.
`Figure` therefore carries its value in a oneof, so unset is distinguishable
from `0` and from `""`, and every set value carries where it came from.

`FigureSource` has **no LIVE value**, deliberately. A station that has a live
draught reading shows it *beside* the master's figure, labelled as such and
subject to §7.5.5's "no source is not zero" rule; it does not write it in. The
moment a sensor reading can be copied into a signed document silently, the
signature stops meaning anything.

## 8. Protocol specifications

A protocol is a set of subjects and interfaces that only make sense together:
messages published by different roles, in an order, with rules about who may
write what. Sections 6 and 7 are protocols. A new family of related subjects is
registered as a protocol, not as loose subjects.

A protocol is specified in `protocols/{name}.yaml`. The page under
`docs/protocols/` is generated from it, and `sdks/python/tests/test_protocols.py`
checks it against the registry and the payload definitions. The file has these
sections, in this order:

1. **Purpose** — the gap it fills. Markdown.
2. **Roles** — who participates, by function (advisor, decision holder, conn
   holder), not by connector name. A role may list the subjects it reads.
3. **Keys** — one row per subject, or one row per slot when a subject has a
   slot per role (`command_authority` at `{vessel_id}`, `{vessel_id}/overall`,
   …): payload type, key template, shape (instance
   / slot, §2.1.1), storage (none / latest / history), and for a slot the payload
   field that names the writer; a measurement's stream key (§2.1.1) is the third
   shape, `stream`. A template is a sequence of chunks, each a
   lowercase literal or a single `{variable}`; a variable is `producer` or a
   string or integer field of the payload (an integer is written in decimal:
   `route/{route_id}/edition/{route_edition_number}`). A subject may have several
   rows, one per key template (route: an edition instance and a latest slot).
   A value the payload does not carry -- an
   image's id, whose metadata travels on another subject -- is declared in the
   row's `vars:` as a type-qualified field path
   (`keelson.ChecklistItemEvidence.evidence_id`), and `writer_field` may be one
   too. An instance key with no `{producer}` is refused unless the row
   declares `producer_exempt:` and why: only in an as-built protocol, for a
   key that predates §2.1.1 (route editions). A sentinel value (`novoyage`) is a documented
   value of the variable, not an alternative in the template; it is documented
   in the optional `key_notes` markdown under the table.
4. **Actions** — what a role can do, each defined once: publish a subject, call
   an interface (or a named class of interfaces the deployment decides), read a
   subject from storage, or a clock event that is on no wire. A publish action
   states the fields it sets.
5. **Lifecycle** — for each subject whose value changes: its states and its
   transitions. A state is recognised by one payload field having one value or
   being set/unset, or is derived and says how. A transition names the action
   that causes it; the action must be able to produce the target state. The
   proto default is never a state, except in an as-built protocol whose
   published enum already made it one: that state says so with `default_ok:`
   and why, because renumbering a shipped enum breaks the wire. The field may be a dotted path into a
   repeated message (`containers.state`), which makes one lifecycle per
   element. A transition with no `to` ends the record: its action is the
   subject's own publish that no longer carries it.
6. **Flows** — named orderings of actions with guards, one per way the protocol
   is used. Rendered as a sequence diagram each.
7. **Invariants** — statements that must hold across messages. Markdown list.
8. **Not solved** — what the protocol deliberately leaves out. Markdown.

Sections 3–6 are normative. Sections 6 and 7 of this document move to
`protocols/` when next revised.

## 9. Provisional contracts

An interface, procedure or subject listed in [`provisional.yaml`](https://github.com/RISE-Maritime/keelson/blob/main/messages/provisional.yaml) is provisional: it has not yet been shown to work between two sides. It MAY change with a release note, and MAY be removed at any minor release. Being provisional is not on the wire, so leaving the list changes no key.

A new contract is listed from the start and leaves the list once it works between two sides. A telemetry subject needs only a publisher. A payload type follows the subject or interface that uses it, and a protocol has its own `status` (Section 8).

For everything else, changing or removing it needs an agreed proposal first. Under `@v0` that is a matter of care, not a guarantee (Section 3.4). Every minor release goes through the list: each entry is kept, taken off, or removed.
