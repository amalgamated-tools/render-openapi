# render-openapi

Render's public OpenAPI spec, patched to match what the live API actually accepts and returns.

> **Unofficial.** This project is not made, endorsed or supported by Render. For Render's official
> SDKs (currently TypeScript and Python), see [render-oss/sdk](https://github.com/render-oss/sdk).

Render publishes its [OpenAPI spec](https://api-docs.render.com) unversioned, and it doesn't always
match the live API. Some fields marked required come back `null`, some enums are missing values
Render still sends, and a few endpoints return a different shape or status than documented. A client
generated with strict decoding fails on these, often on a whole list because of one item.

This repo applies a set of small, documented patches to the spec, so every SDK generated from it
gets the same fixes. It's the shared input for:

- [render-kotlin](https://github.com/amalgamated-tools/render-kotlin)
- [render-ruby](https://github.com/amalgamated-tools/render-ruby)
- [render-rust](https://github.com/amalgamated-tools/render-rust)
- [render-swift](https://github.com/amalgamated-tools/render-swift)

## Files

| File | What it is |
|---|---|
| `upstream.json` | Render's spec as published, pretty-printed. Never edited by hand. |
| `openapi.json` | `upstream.json` with every patch applied. Generate SDKs from this. |
| `openapi-rust.json` | `openapi.json` with the extra edits [progenitor](https://github.com/oxidecomputer/progenitor) needs. Generate Rust clients from this. |
| `Scripts/rust-spec.py` | Derives `openapi-rust.json` from `openapi.json`. The docstring lists each edit. |
| `openapi-ruby.json` | `openapi.json` with the one edit [openapi-generator](https://openapi-generator.tech)'s Ruby client needs. Generate Ruby clients from this. |
| `Scripts/ruby-spec.py` | Derives `openapi-ruby.json` from `openapi.json`. |
| `openapi-kotlin.json` | `openapi.json` with the edits openapi-generator's Kotlin client needs. Generate Kotlin clients from this. |
| `Scripts/kotlin-spec.py` | Derives `openapi-kotlin.json` from `openapi.json`. The docstring lists each edit. |
| `Scripts/*.py` | One patch each. The docstring says what it fixes and how it was found. |
| `Scripts/patch.sh` | Applies the patches, in order, to a spec file. |
| `Scripts/update.sh` | Downloads the live spec into `upstream.json` and rebuilds `openapi.json`. |
| `Scripts/check.sh` | Confirms `openapi.json` and each language variant are exactly what the scripts produce, and that the patches are idempotent. |
| `Scripts/rust-check.sh` | Generates a Rust client from `openapi-rust.json` with progenitor, runs `cargo check` on it, and decodes recorded responses served by `conformance/replay_server.py` with it. |
| `Scripts/ruby-check.sh` | Generates a Ruby client from `openapi-ruby.json` with openapi-generator, loads it, and decodes task and flow runs with each form of `input`. |
| `Scripts/go-check.sh` | Generates a Go client from `openapi.json` with oapi-codegen, checks it has a parse function for every operation, and decodes recorded responses served by `conformance/replay_server.py` with it. |
| `Scripts/kotlin-check.sh` | Generates a Kotlin client from `openapi-kotlin.json` with openapi-generator, compiles it, and checks that it decodes and serializes what `Scripts/kotlin-spec.py` changes. |
| `conformance/` | Calls the live API and reports which patches are still needed, what's drifted, and what breaks the official SDK. See its README. |

## Using it

Pin a release and download its `openapi.json`:

```sh
curl -sSfL -o openapi.json \
  https://github.com/amalgamated-tools/render-openapi/releases/download/2026.12.12/openapi.json
```

For Rust, download `openapi-rust.json` instead. Only releases after `2026.12.13` include it:

```sh
curl -sSfL -o openapi-rust.json \
  "https://github.com/amalgamated-tools/render-openapi/releases/download/${TAG:?Set TAG to a release after 2026.12.13}/openapi-rust.json"
```

It differs from `openapi.json` in five ways, because progenitor allows one success type and one
error type per operation and doesn't support some request and response kinds:

- The blueprint upload (`multipart/form-data`), the task-run event stream (server-sent events) and
  the log subscription (WebSocket) are left out. Write these by hand.
- Open enums (`anyOf` of an enum and a plain string) are `oneOf`, which progenitor turns into an enum
  with a `String` fallback.
- `POST /services/{serviceId}/deploys` has no body-less `202`; handle it as an unexpected response.
- Body-less error responses next to ones with a body get the shared `error` schema.
- An error response whose schema is a union that includes the shared `error` schema becomes just
  `error` (the `409` from `PUT /sandboxes/{sandboxId}/ports/{port}`). Its other fields, `limit` and
  `usage`, are only in the raw response body.

These live in a separate file because they would change what other generators produce from
`openapi.json`.

For Ruby, download `openapi-ruby.json`, from releases published after this was added. It differs
from `openapi.json` in one way: the task and workflow run `input` field, an array or an object, is
free-form instead of a `oneOf`. openapi-generator's Ruby client rejects an array there and decodes
it as `nil`. Check whether the value is an `Array` or a `Hash` yourself.

For Kotlin, download `openapi-kotlin.json` and generate with openapi-generator's `kotlin` generator
and `enumUnknownDefaultCase=true`; `Scripts/kotlin-check.sh` has the exact command. It differs from
`openapi.json` in four ways:

- The run `input` field is free-form, as for Ruby.
- An open enum (an enum or any string), such as a sandbox's `plan`, is a plain string whose
  description lists the known values, so a value Render adds later is kept as sent. With
  `enumUnknownDefaultCase=true`, a value Render adds later to a closed enum decodes as
  `unknown_default_open_api` instead of failing.
- A union of object types, such as a service's `serviceDetails`, is one object with every member's
  fields, and requires only the fields every member requires.
- Schema defaults are moved into the descriptions. The generated client would otherwise send a
  default for every field the caller leaves out, so an update would reset fields to their defaults.

Releases are tagged by date. A new one is published whenever `openapi.json` or a language variant changes on `main`,
whether from an upstream change or a new patch. The release notes list the operations added and
removed since the previous release.

## Kinds of patch

- **The spec disagrees with the live API.** A wrong success status, an undocumented response
  envelope, fields marked required that come back `null`, enum values the API sends but the spec
  doesn't list.
- **Closed enums made open.** Statuses and kinds Render adds over time become plain strings in
  responses, so one new value can't fail a whole list.
- **Ambiguous unions.** `oneOf`s without a discriminator are reordered or loosened so first-match
  decoders pick the right member.
- **Generator compatibility.** `$ref`s into `#/paths/…` are inlined, because most generators only
  follow refs to whole components. Numeric query parameters Render parses as integers are typed
  `integer`.

[`docs/api-accommodations.md`](docs/api-accommodations.md) lists every known difference between
the spec and the live API, language-neutrally: what each patch fixes, and what a client still has to
handle in code because it isn't patched yet or OpenAPI can't fully express it.
[`docs/conformance-findings.md`](docs/conformance-findings.md) is a dated snapshot of what the
conformance harness found against the live API, including where the official Python SDK fails.

Most patches were found while building render-swift, so their docstrings mention Swift's generator.
The underlying mismatches are in Render's API and affect any strict decoder.

## Updating

A scheduled workflow runs `Scripts/update.sh` every day. If anything changed, it opens a pull request
listing the operations added and removed. To do it by hand:

```sh
Scripts/update.sh
Scripts/check.sh
```

To add a patch, write a script in `Scripts/` that edits the spec in place and is idempotent, add it
to `Scripts/patch.sh`, then rebuild:

```sh
cp upstream.json openapi.json && Scripts/patch.sh openapi.json
Scripts/rust-spec.py openapi.json openapi-rust.json
Scripts/ruby-spec.py openapi.json openapi-ruby.json
Scripts/kotlin-spec.py openapi.json openapi-kotlin.json
Scripts/check.sh
```

Requires `bash`, `curl`, `jq` and Python 3. CI also runs `Scripts/rust-check.sh`, which needs
Python 3, `cargo` and [`cargo-progenitor`](https://crates.io/crates/cargo-progenitor) at the version pinned in
`.github/workflows/ci.yml`, plus a nightly `rustfmt`, since progenitor formats its output with
unstable options:

```sh
cargo install cargo-progenitor --version 0.17.1 --locked
rustup toolchain install nightly --profile minimal --component rustfmt
Scripts/rust-check.sh
```

CI also runs `Scripts/ruby-check.sh` and `Scripts/kotlin-check.sh`, which need only Docker; they pin
the images they use. `Scripts/go-check.sh` needs Docker and Python 3, and pins its image,
oapi-codegen and the client's Go modules. The Kotlin check's Gradle build downloads the client's dependencies from Maven
Central.

## License

[MIT](LICENSE)
