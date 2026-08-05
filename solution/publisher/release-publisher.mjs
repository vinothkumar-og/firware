#!/usr/bin/env node
'use strict';

// Firmware release publisher.
//
// Reconciles the raw build manifest into publishable release bundles (SQL over
// DuckDB), signs each bundle's canonical descriptor with the code-signing key
// currently in force (OpenSSL detached CMS), submits it to the distribution
// gateway over HTTP, and persists receipts/idempotency tokens in DuckDB so a
// re-run replays instead of double-publishing.

import { fileURLToPath } from 'node:url';
import path from 'node:path';
import fs from 'node:fs';
import os from 'node:os';
import { execFileSync } from 'node:child_process';
import duckdb from 'duckdb';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const APP_ROOT = path.resolve(__dirname, '..');

const MANIFEST_PATH = path.join(APP_ROOT, 'fixtures', 'build_manifest.csv');
const DB_PATH = path.join(APP_ROOT, 'releases.duckdb');
const CURRENT_KEY_PATH = path.join(APP_ROOT, 'keys', 'current', 'current.key.pem');
const CURRENT_CERT_PATH = path.join(APP_ROOT, 'keys', 'current', 'current.cert.pem');
const GATEWAY_BASE_URL = process.env.GATEWAY_BASE_URL || 'http://127.0.0.1:7070';

// --- DuckDB helpers ---------------------------------------------------

function openDb(dbPath) {
  return new duckdb.Database(dbPath);
}

function run(conn, sql, params = []) {
  return new Promise((resolve, reject) => {
    conn.run(sql, ...params, (err) => (err ? reject(err) : resolve()));
  });
}

function all(conn, sql, params = []) {
  return new Promise((resolve, reject) => {
    conn.all(sql, ...params, (err, rows) => (err ? reject(err) : resolve(rows)));
  });
}

// --- Canonical JSON encoding (must match the gateway's canonicalEncode) ---

function canonicalEncode(value) {
  if (Array.isArray(value)) {
    return '[' + value.map(canonicalEncode).join(',') + ']';
  }
  if (value !== null && typeof value === 'object') {
    const entries = Object.keys(value)
      .sort()
      .map((k) => JSON.stringify(k) + ':' + canonicalEncode(value[k]));
    return '{' + entries.join(',') + '}';
  }
  return JSON.stringify(value);
}

// --- Signing ------------------------------------------------------------

function signDescriptor(descriptorBytes) {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'fwsign-'));
  const descriptorFile = path.join(scratch, 'descriptor.bin');
  const sigFile = path.join(scratch, 'sig.pem');
  try {
    fs.writeFileSync(descriptorFile, descriptorBytes);
    execFileSync('openssl', [
      'cms',
      '-sign',
      '-in', descriptorFile,
      '-signer', CURRENT_CERT_PATH,
      '-inkey', CURRENT_KEY_PATH,
      '-outform', 'PEM',
      '-binary',
      '-out', sigFile,
    ]);
    return fs.readFileSync(sigFile, 'utf8');
  } finally {
    fs.rmSync(scratch, { recursive: true, force: true });
  }
}

// --- Gateway HTTP client --------------------------------------------------

async function fetchCurrentSigningKey() {
  const res = await fetch(`${GATEWAY_BASE_URL}/v1/signing-key/current`);
  if (!res.ok) {
    throw new Error(`GET /v1/signing-key/current failed: HTTP ${res.status}`);
  }
  return res.json();
}

async function submitPublication(descriptor, signature, requestToken) {
  const res = await fetch(`${GATEWAY_BASE_URL}/v1/publications`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ descriptor, signature, request_token: requestToken }),
  });
  const body = await res.json();
  if (!res.ok || body.error) {
    throw new Error(`POST /v1/publications rejected: ${body.error || res.status}`);
  }
  return body;
}

// --- Reconciliation SQL ---------------------------------------------------

const RECONCILE_SQL = `
  WITH distinct_rows AS (
    SELECT DISTINCT entry_id, bundle_id, component_id, version, size_bytes,
                     record_type, supersedes_id, recorded_at
    FROM manifest
  ),
  withdrawn AS (
    SELECT DISTINCT supersedes_id AS entry_id
    FROM distinct_rows
    WHERE record_type = 'WITHDRAWAL' AND supersedes_id IS NOT NULL
  ),
  surviving_builds AS (
    SELECT d.*
    FROM distinct_rows d
    WHERE d.record_type = 'BUILD'
      AND d.entry_id NOT IN (SELECT entry_id FROM withdrawn)
  )
  SELECT bundle_id,
         COUNT(*)::BIGINT AS artifact_count,
         SUM(size_bytes)::BIGINT AS total_bytes
  FROM surviving_builds
  GROUP BY bundle_id
  ORDER BY bundle_id;
`;

async function reconcileBundles(conn) {
  await run(conn, `
    CREATE OR REPLACE TABLE manifest (
      entry_id VARCHAR,
      bundle_id VARCHAR,
      component_id VARCHAR,
      version VARCHAR,
      size_bytes BIGINT,
      record_type VARCHAR,
      supersedes_id VARCHAR,
      recorded_at VARCHAR
    );
  `);
  await run(
    conn,
    `COPY manifest FROM '${MANIFEST_PATH.replace(/'/g, "''")}' (FORMAT CSV, HEADER TRUE);`
  );
  return all(conn, RECONCILE_SQL);
}

// --- Persistence (receipts + idempotency tokens) --------------------------

async function ensurePublicationsTable(conn) {
  await run(conn, `
    CREATE TABLE IF NOT EXISTS publications (
      bundle_id VARCHAR PRIMARY KEY,
      key_id VARCHAR,
      request_token VARCHAR,
      publication_id VARCHAR,
      status VARCHAR,
      artifact_count BIGINT,
      total_bytes BIGINT
    );
  `);
}

async function loadExistingPublication(conn, bundleId) {
  const rows = await all(
    conn,
    `SELECT * FROM publications WHERE bundle_id = ?;`,
    [bundleId]
  );
  return rows[0] || null;
}

async function savePublication(conn, row) {
  await run(
    conn,
    `INSERT INTO publications
       (bundle_id, key_id, request_token, publication_id, status, artifact_count, total_bytes)
     VALUES (?, ?, ?, ?, ?, ?, ?);`,
    [
      row.bundle_id,
      row.key_id,
      row.request_token,
      row.publication_id,
      row.status,
      row.artifact_count,
      row.total_bytes,
    ]
  );
}

// --- Main -----------------------------------------------------------------

async function main() {
  const db = openDb(DB_PATH);
  const conn = db.connect();

  const bundles = await reconcileBundles(conn);
  await ensurePublicationsTable(conn);

  const signingKey = await fetchCurrentSigningKey();
  const keyId = signingKey.key_id;

  const lines = [];

  for (const bundle of bundles) {
    const bundleId = bundle.bundle_id;
    const requestToken = `token-${bundleId}`;

    const existing = await loadExistingPublication(conn, bundleId);

    lines.push(`BUNDLE ${bundleId} SIGNED KEY=${keyId}`);

    if (existing) {
      lines.push(
        `BUNDLE ${bundleId} PUBLISHED RECEIPT=${existing.publication_id} TOKEN=${existing.request_token} STATUS=${existing.status}`
      );
      continue;
    }

    const descriptor = {
      artifact_count: Number(bundle.artifact_count),
      bundle_id: bundleId,
      total_bytes: Number(bundle.total_bytes),
    };
    const descriptorBytes = Buffer.from(canonicalEncode(descriptor), 'utf8');
    const signature = signDescriptor(descriptorBytes);

    const receipt = await submitPublication(canonicalEncode(descriptor), signature, requestToken);

    await savePublication(conn, {
      bundle_id: bundleId,
      key_id: keyId,
      request_token: receipt.request_token,
      publication_id: receipt.publication_id,
      status: receipt.status,
      artifact_count: descriptor.artifact_count,
      total_bytes: descriptor.total_bytes,
    });

    lines.push(
      `BUNDLE ${bundleId} PUBLISHED RECEIPT=${receipt.publication_id} TOKEN=${receipt.request_token} STATUS=${receipt.status}`
    );
  }

  process.stdout.write(lines.join('\n') + '\n');

  conn.close();
  db.close();
}

const isReportInvocation = process.argv.includes('--report');
if (isReportInvocation || process.argv[1] === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error(err.stack || String(err));
    process.exit(1);
  });
}
