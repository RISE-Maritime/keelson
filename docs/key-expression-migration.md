# Key-expression migration: `{realm}/v0` → `{base_path}/@v0`

Keelson 0.4.0 changed the version chunk of every key from `v0` to the
verbatim chunk `@v0`. The legacy form has been **unsupported since 0.4.0**.
This page covers both forms, why the change was made, what happens when the two
meet on one bus, how to migrate a repository, and which RISE-Maritime
repositories still need to.

## The two forms

| | Legacy (≤ 0.3.x) | Current (≥ 0.4.0) |
|---|---|---|
| Pub/sub | `{realm}/v0/{entity_id}/pubsub/{subject}/{source_id}` | `{base_path}/@v0/{entity_id}/pubsub/{subject}/{source_id}` |
| RPC | `{realm}/v0/{entity_id}/rpc/{procedure}/{subject_in}/{subject_out}/{source_id}` | `{base_path}/@v0/{entity_id}/@rpc/{interface}/{version}/{procedure}/{source_id}` |
| First SDK argument | `realm` | `base_path` |

Release boundary:

| | Release | Date |
|---|---|---|
| Change merged | commit `3c3df09` | 2025-04-16 |
| Last release with the legacy form | `0.3.9-pre.22` (PyPI `0.3.9rc22`) | |
| First release with the current form | `0.4.0-pre.0` (PyPI `0.4.0rc0`) | 2025-04-30 |
| First stable release with the current form | `0.4.0` | 2025-05-02 |

The RPC key changed twice. 0.4.0 introduced `@rpc/{procedure}/{responder_id}`,
and `0.6.0-pre.1` (#128) added the `{interface}/{version}` chunks (see
[Protocol specification §3](protocol-specification.md#3-query-request-reply-messaging-remote-procedure-calls)). An SDK from 0.4.x or
0.5.x therefore speaks current pub/sub but not current RPC.

## Why

A chunk that starts with `@` is *verbatim*: it is matched only by an identical
chunk, never by `*` or `**`. Putting the major version in a verbatim chunk
seals each major version's key space, so a `v1` bus can later run next to `v0`
and no wildcard subscription will mix them by accident. See
[Protocol specification §1](protocol-specification.md#1-common-key-space-design).

## What happens when the two forms meet

They do not see each other. The table below was checked against a live zenoh
1.10 session by putting one sample on each form and subscribing with each
expression:

| Subscriber key expression | Receives `rise/v0/boat/pubsub/x/src` | Receives `rise/@v0/boat/pubsub/x/src` |
|---|---|---|
| `rise/v0/**` | yes | no |
| `rise/@v0/**` | no | yes |
| `rise/**` | yes | **no** |
| `rise/*/boat/**` | yes | **no** |
| `**` | yes | **no** |

What this means in practice:

- **A legacy publisher is invisible to every current consumer, and the reverse
  holds too.** Nothing raises an error and nothing arrives.
- **Catch-all subscribers miss all current traffic.** That covers recorders run
  with `-k rise/**` and router storages with `key_expr: rise/**`. The failure
  looks like an idle bus.
- **The SDK parsers reject legacy keys.** From 0.4.0 on, `parse_pubsub_key` and
  `parse_rpc_key` raise `ValueError` on a legacy key.
- **Recordings keep the keys they were made with.** An MCAP file recorded
  before 0.4.0 contains legacy keys only.

## Position

**The legacy form is unsupported since 0.4.0.** No SDK release from 0.4.0 on
constructs or parses it, and no bridge, dual-publishing mode or compatibility
shim will be added. A deployment that mixes the two forms is fixed by upgrading
its legacy side.

## Migrating a repository

1. **Pin a current SDK exactly.** That is `keelson` on PyPI or
   `@rise-maritime/keelson-js` on npm (the npm package was named `keelson-js`
   before 0.4.6). Pin the release the rest of the deployment runs. For RPC
   against this repository's connectors, that is `0.6.0-pre.1` or newer.
2. **Rename `realm` to `base_path`.** This applies to calls to
   `construct_pubsub_key` and `construct_rpc_key`. In Python, `realm=` as a
   keyword raises `TypeError` against a current SDK. Positional calls keep
   working.
3. **Replace hard-coded keys.** Look beyond source code: compose files, router
   storage `key_expr`, recorder `-k` arguments, Node-RED flows and environment
   variable defaults. Build keys with the SDK's `construct_*` functions rather
   than string literals.
4. **Port RPC endpoints.** The legacy
   `rpc/{procedure}/{subject_in}/{subject_out}` shape has no mechanical mapping.
   Register an interface in `messages/interfaces.yaml` and serve it with
   `keelson.scaffolding.serve_rpc`.
5. **Replace image tags.** Swap `ghcr.io/rise-maritime/keelson:0.3.x`, and the
   older `ghcr.io/mo-rise/keelson:*`, for a current tag.
6. **Verify on a live bus.** Subscribe to `{base_path}/@v0/**` and check that
   your keys arrive, then subscribe to `{base_path}/v0/**` and check that
   nothing does.

To find what is left, run from the repository root:

```bash
grep -rnE '/v0(/|\*|"|$)' --exclude-dir=.git --exclude-dir=node_modules .
grep -rnE 'keelson(-js)?"?\s*[=:<>~^]+\s*"?\^?0\.[0-3]\.|keelson:0\.[0-3]\.' \
    --exclude-dir=.git --exclude-dir=node_modules .
```
