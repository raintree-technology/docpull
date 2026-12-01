import { describe, expect, test } from "bun:test";
import { cp, mkdtemp, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import {
  computeLockHash,
  readContextLock,
  readLockedClaims,
  readLockedDocuments,
  verifyContextLock,
} from "./lock.js";

// Written by the Python DocPull writer (see docs/lockfile-spec.md).
const PROJECT = fileURLToPath(new URL("../test-fixtures/project", import.meta.url));

async function copyProject(): Promise<string> {
  const root = await mkdtemp(join(tmpdir(), "docpull-lock-"));
  await cp(PROJECT, root, { recursive: true });
  return root;
}

describe("context lock", () => {
  test("reads the lock and the pinned run", async () => {
    const lock = await readContextLock(PROJECT);
    expect(lock.schema_version).toBe(1);
    expect(lock.run_id).toBe("run_1");
    expect(lock.sources[0]?.name).toBe("alpha");
    const claims = await readLockedClaims(PROJECT);
    expect(claims.map((claim) => [claim.attribute, claim.value, claim.scope])).toEqual([
      ["price", 20, { per: "month" }],
    ]);
    const documents = await readLockedDocuments(PROJECT);
    expect(documents.length).toBeGreaterThan(0);
  });

  test("recomputes lock_hash exactly as the Python writer", async () => {
    expect(await verifyContextLock(PROJECT)).toMatchObject({ ok: true });
    const variant = await readFile(join(PROJECT, "variant.lock.json"), "utf8");
    // Float literals (1.0, 1e-05) and non-ASCII text must hash like Python's json.dumps.
    expect(computeLockHash(variant)).toBe(JSON.parse(variant).lock_hash);
  });

  test("detects an edited lock", async () => {
    const root = await copyProject();
    const path = join(root, ".docpull", "context.lock.json");
    const lock = JSON.parse(await readFile(path, "utf8"));
    lock.source_urls.push("https://evil.example/");
    await writeFile(path, JSON.stringify(lock, null, 2));
    expect((await verifyContextLock(root)).ok).toBe(false);
  });

  test("refuses unknown or missing schema versions", async () => {
    const root = await copyProject();
    const path = join(root, ".docpull", "context.lock.json");
    const lock = JSON.parse(await readFile(path, "utf8"));
    await writeFile(path, JSON.stringify({ ...lock, schema_version: 2 }));
    await expect(readContextLock(root)).rejects.toThrow("schema_version 2");
    delete lock.schema_version;
    await writeFile(path, JSON.stringify(lock));
    await expect(readContextLock(root)).rejects.toThrow("docpull sync");
  });
});
