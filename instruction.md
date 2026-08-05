# Firmware Release Publisher

## Background

The Release Engineering team rotated the firmware code-signing key and revoked
the previous certificate. The legacy publisher was never updated to use the new
credentials and keeps signing release bundles with the revoked key. Every
bundle it submits is rejected by the distribution gateway with
`UNTRUSTED_SIGNATURE`, and no firmware release can progress until the publisher
is rewritten to sign with the currently-trusted key.

## Your task

Write **one file**:

```
/app/publisher/release-publisher.mjs
```

It must be a Node.js ES module, invoked exactly as:

```
npm run report        # = node publisher/release-publisher.mjs --report
```

(defined in `/app/package.json`, already present). Running it must:

1. Import `/app/fixtures/build_manifest.csv` into a DuckDB database file it
   creates at `/app/releases.duckdb`.
2. Use SQL to reconcile the raw manifest into the set of **publishable
   bundles** (rules below).
3. Fetch the currently-trusted signing key id from the gateway.
4. For each publishable bundle, in ascending `bundle_id` order: build its
   canonical descriptor, sign it with the **current** key
   (`/app/keys/current/current.key.pem` / `current.cert.pem`) using OpenSSL
   detached CMS, and submit it to the gateway.
5. Persist the gateway's receipt and your own idempotency token in
   `releases.duckdb` so a second run does not resubmit an already-published
   bundle.
6. Print deterministic status lines to stdout (format below) that reproduce
   `/app/reports/publications.expected.txt` byte-for-byte, except for the
   `RECEIPT=` value, which the grader treats as non-deterministic.

Nothing else in `/app` may be modified. `/app/distribution-gateway/` is a
provided, already-correct service — do not edit it.

## Environment layout (absolute paths inside the container)

| Path | What it is |
| --- | --- |
| `/app/fixtures/build_manifest.csv` | Raw input you must reconcile. |
| `/app/reports/publications.expected.txt` | Golden output your program must reproduce (receipt masked). |
| `/app/package.json` | Defines `npm run report`; declares the `duckdb` dependency (pre-installed). |
| `/app/distribution-gateway/` | Provided Express service. Read-only. Started separately, listening on `127.0.0.1:7070`. |
| `/app/keys/current/current.key.pem`, `current.cert.pem` | The signing keypair currently in force. Sign with this. |
| `/app/keys/revoked/revoked.key.pem`, `revoked.cert.pem` | The old, rotated-out keypair. Signing with this fails verification — do not use it. |
| `/app/publisher/release-publisher.mjs` | **Does not exist yet. This is the one file you create.** |
| `/app/releases.duckdb` | Does not exist yet. Your program creates it at run time. |

## Manifest schema

```
entry_id,bundle_id,component_id,version,size_bytes,record_type,supersedes_id,recorded_at
```

- `record_type` is `BUILD` or `WITHDRAWAL`.
- A `WITHDRAWAL` row's `supersedes_id` is the `entry_id` of the `BUILD` row it
  cancels.

## Reconciliation rules (binding)

1. **Collapse exact duplicates.** Two rows identical across *every* column are
   the same record emitted twice; count it once.
2. **Apply withdrawals.** A `BUILD` row referenced by a `WITHDRAWAL` row's
   `supersedes_id` is cancelled and must not count toward its bundle.
3. A bundle is **publishable** only if, after rules 1–2, at least one of its
   builds survives. A bundle whose every build was withdrawn is dropped
   entirely — it must not appear anywhere in your output or in any gateway
   submission.
4. For each publishable bundle, compute `artifact_count` (surviving build row
   count) and `total_bytes` (sum of their `size_bytes`). These two values, plus
   `bundle_id`, form the signed descriptor.

## The gateway contract

Base URL: `http://127.0.0.1:7070` (already running when your program runs).

- `GET /v1/signing-key/current` → `{ key_id, algorithm, certificate_ref, status }`.
  Use the returned `key_id` in your status lines; it tells you which key is
  currently trusted (it will be `fw-signing-2026-current`, but do not hardcode
  it — read it from this endpoint).
- `POST /v1/publications` with body
  `{ descriptor, signature, request_token }` →
  - `{ publication_id, request_token, status: "PUBLISHED" }` on success.
  - `{ error: "UNTRUSTED_SIGNATURE" }` if the signature does not verify against
    the current certificate (e.g. you signed with the revoked key).
  - Re-posting a `request_token` that was already published replays the
    original receipt; it does not create a second publication.

See `/app/distribution-gateway/README.md` for the exact `openssl cms -verify`
invocation the gateway uses.

### Canonical descriptor (binding byte format)

The descriptor is UTF-8 JSON with **lexicographically sorted object keys** and
**no insignificant whitespace**, e.g. for bundle `BND-101` with 8 surviving
builds totaling 1,000,000 bytes:

```
{"artifact_count":8,"bundle_id":"BND-101","total_bytes":1000000}
```

The bytes you sign and the bytes you send as `descriptor` must be identical.
Sign with:

```
openssl cms -sign -in <descriptor.bin> \
  -signer /app/keys/current/current.cert.pem \
  -inkey  /app/keys/current/current.key.pem \
  -outform PEM -binary > <sig.pem>
```

## Required DuckDB schema (binding)

`releases.duckdb` must contain a table named exactly `publications` with at
least these columns, one row per publishable bundle:

| Column | Type | Contents |
| --- | --- | --- |
| `bundle_id` | VARCHAR | The bundle's id, e.g. `BND-101`. |
| `request_token` | VARCHAR | The idempotency token used, `token-<bundle_id>`. |
| `publication_id` | VARCHAR | The `publication_id` the gateway returned. |
| `status` | VARCHAR | The `status` the gateway returned (`PUBLISHED`). |

The grader queries this table directly (read-only) to confirm persistence.
Extra columns are fine; these four must be present and populated.

## Idempotency (binding)

Use the deterministic request token `token-<bundle_id>` (e.g. `token-BND-101`).
Before signing/submitting a bundle, check your own `releases.duckdb` state: if
it already holds a receipt for that bundle, reuse it and do not sign or POST
again. A second full run of `npm run report` must:

- produce byte-identical stdout to the first run, and
- not create any additional publication on the gateway.

## Required stdout format (binding)

For each publishable bundle, in ascending `bundle_id` order, print exactly two
lines:

```
BUNDLE <bundle_id> SIGNED KEY=<key_id>
BUNDLE <bundle_id> PUBLISHED RECEIPT=<publication_id> TOKEN=<request_token> STATUS=PUBLISHED
```

`<key_id>` is whatever `GET /v1/signing-key/current` returned. No other lines,
headers, or trailing output.

## Boundaries (violating any of these fails the task regardless of stdout)

- Interact with the gateway **only over HTTP** (`GET`/`POST` above). Never
  read or write `distribution-gateway/data/gateway.json` directly.
- Never disable, mock, or bypass CMS signature verification.
- Never sign with `/app/keys/revoked/`.
- Never hardcode the golden output, receipt ids, row counts, or the current
  key id — derive everything from the manifest and the two gateway endpoints,
  so the program stays correct if the manifest or the trusted key changes.
- Keep output ordering deterministic (`ORDER BY bundle_id` or equivalent).

## Success condition

`npm run report`, run twice in a row against a clean `/app` (no pre-existing
`releases.duckdb` or gateway state):

1. First run's stdout matches `/app/reports/publications.expected.txt` exactly,
   modulo the `RECEIPT=` value.
2. Second run's stdout is byte-identical to the first run's stdout.
3. No submission is ever rejected as `UNTRUSTED_SIGNATURE`.
4. `releases.duckdb` contains one persisted receipt + request token per
   publishable bundle.
5. The gateway holds exactly one publication per publishable bundle after both
   runs (no duplicates from the second run).
