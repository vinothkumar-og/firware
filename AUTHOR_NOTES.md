# Author Notes — Firmware Release Publisher

## What this task exercises

A candidate implements one file, `/app/publisher/release-publisher.mjs`, that:
reconciles a raw build manifest via SQL over an embedded DuckDB database;
signs each publishable release bundle with the currently-trusted code-signing
key using OpenSSL detached CMS; submits it to a provided Express distribution
gateway over HTTP; persists receipts and idempotency tokens so re-runs don't
double-publish; and prints deterministic status lines matching a golden file.

Full binding spec: [instruction.md](instruction.md). Non-binding walkthrough
for a candidate: [CANDIDATE_GUIDE.md](CANDIDATE_GUIDE.md).

## Key design decisions

- **`environment/` ships with no `publisher/` directory at all.** This is
  deliberate, not an oversight — it's what makes Proof A (below) meaningful.
  The candidate's deliverable lands at `/app/publisher/release-publisher.mjs`
  only once they (or the reference solution) put it there.
- **The reference solution lives under `solution/`, not `environment/`.**
  `solution/publisher/release-publisher.mjs` is the reference implementation;
  `solution/publish.sh` installs it into `/app/publisher/` and does nothing
  else — it does not itself run `npm run report` or touch anything else under
  `/app`. `tests/test.sh` is what actually drives and grades the result
  afterward.
- **DuckDB schema is pinned in `instruction.md`.** The original spec said
  "persist receipts in DuckDB" without naming a table/column shape, which
  would make automated grading of "was it actually persisted" impossible.
  `instruction.md` now requires a `publications` table with
  `bundle_id, request_token, publication_id, status` columns; the reference
  solution implements exactly that.
- **Reconciliation SQL:** collapse exact-duplicate rows (`SELECT DISTINCT`
  across every column), remove any `BUILD` referenced by a `WITHDRAWAL`'s
  `supersedes_id`, group survivors by `bundle_id`. A bundle with zero
  surviving builds is dropped by the `GROUP BY` itself — no special-casing
  needed. This is why `BND-104` (both its builds withdrawn) never appears in
  the golden output.
- **Idempotency:** deterministic token `token-<bundle_id>`; before
  signing/submitting, the publisher checks its own `publications` table and
  skips re-signing/re-submitting if a receipt already exists. Verified two
  ways in the test suite: (a) a second full run produces byte-identical
  stdout, and (b) the verifier independently re-POSTs each known token to the
  gateway's public endpoint (never reading its private ledger file) and
  confirms the same `publication_id` comes back.
- **`tests/test_outputs.py` was rewritten from scratch.** The shipped file in
  this scaffold was leftover content from an unrelated task (a game-cartridge
  decoding exercise); it never referenced this task's manifest, gateway, or
  golden file. The new suite has six tests, one per
  `scaffold_plan.yaml` → `functional_criteria[]` entry, and recomputes the
  expected bundle set independently (its own SQL query over the raw CSV,
  not the candidate's) so a solution can't pass by only reproducing the
  golden file's bundle list without actually reconciling it.

## Both proofs, demonstrated in a clean container

Image built from the unmodified `environment/Dockerfile`:

```
docker build -t firmware-publisher-task:latest -f environment/Dockerfile environment/
# image sha256:1566ccf77e10b220dc3a1afb63b87050ca22e912748a6807fcc3d96e5622c66f
```

Both runs below start the gateway (`node server.js`) in the same container and
mount only `tests/` (and, for Proof B, `solution/`) in read-only, matching
`[verifier] environment_mode = "shared"` in `task.toml`. Neither run modifies
`environment/`.

### Proof A — empty environment, reward 0

```
docker run --rm -v "$PWD/tests:/tests:ro" firmware-publisher-task:latest bash -c '
  cd /app/distribution-gateway && node server.js & sleep 1
  cd /app && bash /tests/test.sh
  cat /logs/verifier/reward.txt
'
```

Result: `pytest exit code: 1`, **`reward.txt` = `0`**. 5 of 6 tests error at
setup with `Error: Cannot find module '/app/publisher/release-publisher.mjs'`
— the correct failure mode for an unsolved environment. (The 6th test,
`test_revoked_key_signature_rejected`, passes independently of any candidate
code since it only exercises the provided gateway directly — expected and
does not affect the binary reward, which is 0 either way.)

### Proof B — reference solution installed, reward 1

```
docker run --rm \
  -v "$PWD/tests:/tests:ro" -v "$PWD/solution:/solution:ro" \
  firmware-publisher-task:latest bash -c '
  cd /app/distribution-gateway && node server.js & sleep 1
  bash /solution/publish.sh
  cd /app && bash /tests/test.sh
  cat /logs/verifier/reward.txt
'
```

Result: `6 passed`, `pytest exit code: 0`, **`reward.txt` = `1`**.

## Known environment quirk (not part of this task's scope)

The base image (`node:20-slim` + `apt-get install python3 python3-pip`) has no
`python` binary, only `python3` — `tests/test.sh` invokes `python -m pytest`.
Both proof runs above added `ln -sf "$(which python3)" /usr/local/bin/python`
before invoking `tests/test.sh` to work around this. `[verifier]
environment_mode = "shared"` in `task.toml` implies the real grading
environment supplies its Python toolchain via a shared layer on top of this
image rather than solely what `environment/Dockerfile` installs, so this is
almost certainly already handled outside this repo — flagging it here in case
it isn't.
