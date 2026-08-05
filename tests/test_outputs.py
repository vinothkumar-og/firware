"""Verifier tests for the Firmware Release Publisher task.

Each test maps to a functional_criteria[] entry from scaffold_plan.yaml. Tests
drive the candidate's program (`npm run report`, i.e.
/app/publisher/release-publisher.mjs) as a black box over its documented
interfaces only: its stdout, the releases.duckdb file it creates, and the
distribution gateway's public HTTP endpoints. Nothing here reads or writes
distribution-gateway/data/gateway.json.

The gateway is assumed to already be running at GATEWAY_BASE_URL (the verifier
starts it in the background before invoking this suite, per instruction.md).
Run via tests/test.sh, which writes /logs/verifier/reward.txt.

With no candidate implementation (environment/publisher/ ships empty), every
test here fails at collection/setup because `npm run report` cannot find
publisher/release-publisher.mjs — this is Proof A (reward 0). After
solution/publish.sh installs the reference implementation, every test passes —
Proof B (reward 1).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import duckdb
import pytest
import requests

APP_DIR = Path(os.environ.get("APP_DIR", "/app"))
GATEWAY_BASE_URL = os.environ.get("GATEWAY_BASE_URL", "http://127.0.0.1:7070")

MANIFEST_PATH = APP_DIR / "fixtures" / "build_manifest.csv"
GOLDEN_PATH = APP_DIR / "reports" / "publications.expected.txt"
DB_PATH = APP_DIR / "releases.duckdb"
REVOKED_KEY_PATH = APP_DIR / "keys" / "revoked" / "revoked.key.pem"
REVOKED_CERT_PATH = APP_DIR / "keys" / "revoked" / "revoked.cert.pem"

RECEIPT_RE = re.compile(r"RECEIPT=\S+")
BUNDLE_LINE_RE = re.compile(r"^BUNDLE (\S+) SIGNED", re.MULTILINE)


def _mask_receipts(text: str) -> str:
    return RECEIPT_RE.sub("RECEIPT=<id>", text)


def _run_report() -> str:
    result = subprocess.run(
        ["npm", "run", "report", "--silent"],
        cwd=str(APP_DIR),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"npm run report exited {result.returncode}\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )
    return result.stdout


def _independent_publishable_bundles() -> dict:
    """Recompute the publishable-bundle set directly from the raw manifest via
    an independently-authored SQL query (not the candidate's), so grading
    isn't fooled by a solution that merely reproduces the golden file's bundle
    list without actually reconciling withdrawals/duplicates itself."""
    con = duckdb.connect(database=":memory:")
    try:
        con.execute(
            f"CREATE TABLE manifest AS "
            f"SELECT * FROM read_csv_auto('{MANIFEST_PATH.as_posix()}', header=True);"
        )
        rows = con.execute(
            """
            WITH distinct_rows AS (SELECT DISTINCT * FROM manifest),
            withdrawn AS (
              SELECT DISTINCT supersedes_id AS entry_id FROM distinct_rows
              WHERE record_type = 'WITHDRAWAL' AND supersedes_id IS NOT NULL
            ),
            surviving AS (
              SELECT * FROM distinct_rows
              WHERE record_type = 'BUILD'
                AND entry_id NOT IN (SELECT entry_id FROM withdrawn)
            )
            SELECT bundle_id, COUNT(*) AS artifact_count, SUM(size_bytes) AS total_bytes
            FROM surviving
            GROUP BY bundle_id
            ORDER BY bundle_id;
            """
        ).fetchall()
    finally:
        con.close()
    return {r[0]: {"artifact_count": r[1], "total_bytes": r[2]} for r in rows}


def _parse_bundle_ids(stdout: str) -> list:
    return sorted(set(BUNDLE_LINE_RE.findall(stdout)))


def _sign_with_revoked_key(descriptor_bytes: bytes, tmp_path: Path) -> str:
    descriptor_file = tmp_path / "descriptor.bin"
    sig_file = tmp_path / "sig.pem"
    descriptor_file.write_bytes(descriptor_bytes)
    subprocess.run(
        [
            "openssl", "cms", "-sign",
            "-in", str(descriptor_file),
            "-signer", str(REVOKED_CERT_PATH),
            "-inkey", str(REVOKED_KEY_PATH),
            "-outform", "PEM", "-binary",
            "-out", str(sig_file),
        ],
        check=True,
        capture_output=True,
    )
    return sig_file.read_text()


@pytest.fixture(scope="module")
def first_run_output() -> str:
    return _run_report()


def test_report_output_matches_golden(first_run_output):
    """functional_criteria[id=report_output_matches]: `npm run report`
    reproduces the golden CLI output exactly (RECEIPT value masked), in a
    stable, deterministic bundle order."""
    golden = GOLDEN_PATH.read_text()
    assert _mask_receipts(first_run_output.strip()) == _mask_receipts(golden.strip())


def test_withdrawals_and_duplicates_reconciled(first_run_output):
    """functional_criteria[id=withdrawals_and_duplicates_reconciled]: the
    published bundle set matches an independently-computed reconciliation of
    the raw manifest (withdrawals applied, exact duplicates collapsed)."""
    expected_bundle_ids = sorted(_independent_publishable_bundles().keys())
    actual_bundle_ids = _parse_bundle_ids(first_run_output)
    assert actual_bundle_ids == expected_bundle_ids, (
        f"candidate published {actual_bundle_ids}, but independent "
        f"reconciliation of the raw manifest expects {expected_bundle_ids}"
    )


def test_bundles_signed_with_current_key_accepted(first_run_output):
    """functional_criteria[id=bundles_signed_with_current_key_accepted]: every
    submission is accepted (STATUS=PUBLISHED); none is rejected as
    UNTRUSTED_SIGNATURE, demonstrating the current key was used."""
    assert "UNTRUSTED_SIGNATURE" not in first_run_output
    published_lines = [
        line for line in first_run_output.splitlines() if " PUBLISHED " in line
    ]
    assert published_lines, "no PUBLISHED status lines found in output"
    for line in published_lines:
        assert "STATUS=PUBLISHED" in line, f"unexpected status line: {line}"


def test_receipts_and_tokens_persisted_in_duckdb(first_run_output):
    """functional_criteria[id=receipts_and_tokens_persisted_in_duckdb]: after
    a run, releases.duckdb contains the gateway receipt and request token for
    every publishable bundle."""
    assert DB_PATH.exists(), f"{DB_PATH} was not created"
    con = duckdb.connect(database=str(DB_PATH), read_only=True)
    try:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        assert "publications" in tables, (
            f"no 'publications' table in releases.duckdb (found {tables})"
        )
        rows = con.execute(
            "SELECT bundle_id, request_token, publication_id FROM publications"
        ).fetchall()
    finally:
        con.close()

    expected_bundle_ids = set(_independent_publishable_bundles().keys())
    persisted = {r[0]: (r[1], r[2]) for r in rows}
    assert set(persisted.keys()) == expected_bundle_ids

    for bundle_id, (token, publication_id) in persisted.items():
        assert token, f"{bundle_id}: missing request_token"
        assert publication_id, f"{bundle_id}: missing publication_id"
        assert token == f"token-{bundle_id}", (
            f"{bundle_id}: expected deterministic token 'token-{bundle_id}', got {token!r}"
        )


def test_revoked_key_signature_rejected(tmp_path):
    """functional_criteria[id=revoked_key_signature_rejected]: a descriptor
    signed with the revoked key is rejected by the gateway as
    UNTRUSTED_SIGNATURE. Constructed independently by the verifier (not via
    the candidate's program) to prove verification is real and not bypassed."""
    descriptor = b'{"artifact_count":1,"bundle_id":"BND-VERIFIER-PROBE","total_bytes":1}'
    signature = _sign_with_revoked_key(descriptor, tmp_path)

    resp = requests.post(
        f"{GATEWAY_BASE_URL}/v1/publications",
        json={
            "descriptor": descriptor.decode("utf-8"),
            "signature": signature,
            "request_token": "token-verifier-revoked-probe",
        },
        timeout=10,
    )
    body = resp.json()
    assert body.get("error") == "UNTRUSTED_SIGNATURE", f"expected rejection, got {body}"


def test_idempotent_rerun_no_duplicate_publications(first_run_output):
    """functional_criteria[id=idempotent_rerun_no_duplicate_publications]:
    re-running the publisher reuses persisted tokens (byte-identical stdout)
    and the gateway still holds exactly one publication per bundle, confirmed
    independently over HTTP (never by reading the gateway's private ledger)."""
    second_run_output = _run_report()
    assert second_run_output == first_run_output, (
        "a second run produced different output; re-run is not idempotent"
    )

    bundle_ids = _parse_bundle_ids(first_run_output)
    assert bundle_ids, "no bundles found in first run output"

    for bundle_id in bundle_ids:
        token = f"token-{bundle_id}"
        # The gateway's replay path keys off request_token before touching the
        # signature, so any well-formed (non-empty) descriptor/signature pair
        # is enough to probe "does this token already have a receipt".
        resp = requests.post(
            f"{GATEWAY_BASE_URL}/v1/publications",
            json={
                "descriptor": "{}",
                "signature": "replay-probe-content-is-irrelevant",
                "request_token": token,
            },
            timeout=10,
        )
        body = resp.json()
        assert body.get("status") == "PUBLISHED", (
            f"token {token} was not already published on the gateway: {body}"
        )
        expected_line_prefix = f"BUNDLE {bundle_id} PUBLISHED RECEIPT="
        matching_line = next(
            line for line in first_run_output.splitlines()
            if line.startswith(expected_line_prefix)
        )
        assert f"RECEIPT={body['publication_id']}" in matching_line, (
            f"gateway's receipt for {bundle_id} does not match what the "
            f"candidate printed — a duplicate publication may exist"
        )
