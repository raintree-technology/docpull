/**
 * Readers for a DocPull project lock (`.docpull/context.lock.json`, spec v1)
 * and the run it pins. Reading never touches the network.
 *
 * The spec lives in `docs/lockfile-spec.md`. `verifyContextLock` recomputes
 * `lock_hash` exactly as the Python writer does: drop `generated_at`,
 * `docpull_version` and `lock_hash`, serialize with sorted keys, `", "` and
 * `": "` separators and no ASCII escaping, then sha256. Number literals are
 * kept as written so `1.0` stays `1.0`, as Python writes it.
 */

import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { join } from "node:path";

export const SUPPORTED_LOCK_SCHEMA_VERSIONS: readonly number[] = [1];
export const LOCK_PATH = join(".docpull", "context.lock.json");

export interface LockSource {
  name: string;
  url: string;
  type: string;
  discover: boolean;
  discovered_urls: string[];
  fetch?: Record<string, unknown>;
  search?: Record<string, unknown>;
  alias?: string;
  [key: string]: unknown;
}

export interface ContextLock {
  schema_version: number;
  generated_at?: string;
  docpull_version?: string;
  project: string;
  run_id: string | null;
  sources: LockSource[];
  source_urls: string[];
  source_specs?: string[];
  content_hashes: string[];
  content_hash_summary?: {
    algorithm: string;
    hash: string;
    record_count: number;
    content_hash_count: number;
  };
  exports?: unknown[];
  artifact?: Record<string, unknown> | null;
  vectors?: Record<string, unknown> | null;
  lock_hash: string;
  [key: string]: unknown;
}

/** One line of a run's `claims.jsonl`. See `docs/claims.md`. */
export interface Claim {
  claim_id: string;
  entity: { id: string; name: string; key: string };
  attribute: string;
  value: unknown;
  unit?: string | null;
  value_key: string;
  scope: Record<string, string>;
  valid: { from?: string; until?: string };
  stated_at?: string | null;
  observed_at?: string | null;
  source: {
    url: string;
    host?: string;
    domain?: string;
    kind?: string;
    publisher?: string | null;
    first_party?: boolean | null;
    [key: string]: unknown;
  };
  span: { content_hash?: string; char_start: number; char_end: number; text: string; at?: string };
  extractor: { rule: string; confidence: number; version: number };
  [key: string]: unknown;
}

export interface LockVerification {
  ok: boolean;
  expected: string;
  actual: string;
}

/** Read and check `.docpull/context.lock.json` under `projectRoot`. */
export async function readContextLock(projectRoot = "."): Promise<ContextLock> {
  return parseContextLock(await readLockText(projectRoot), join(projectRoot, LOCK_PATH));
}

/** Recompute `lock_hash` and compare it with the stored value. */
export async function verifyContextLock(projectRoot = "."): Promise<LockVerification> {
  const text = await readLockText(projectRoot);
  const lock = parseContextLock(text, join(projectRoot, LOCK_PATH));
  const actual = computeLockHash(text);
  return { ok: actual === lock.lock_hash, expected: lock.lock_hash, actual };
}

/** `lock_hash` of a lock given as its JSON text. */
export function computeLockHash(lockJson: string): string {
  const tree = new JsonReader(lockJson).document();
  if (tree.kind !== "object") {
    throw new Error("A context lock must be a JSON object");
  }
  const body: JsonNode = {
    kind: "object",
    entries: tree.entries.filter(([key]) => !HASH_EXCLUDED.has(key)),
  };
  return createHash("sha256").update(pythonDumps(body), "utf8").digest("hex");
}

/** Claims extracted from the locked run (`.docpull/runs/<run_id>/claims.jsonl`). */
export async function readLockedClaims(projectRoot = "."): Promise<Claim[]> {
  const lock = await readContextLock(projectRoot);
  if (!lock.run_id) {
    return [];
  }
  return readJsonLines<Claim>(join(projectRoot, ".docpull", "runs", lock.run_id, "claims.jsonl"), true);
}

/** Document records of the locked run (`documents.jsonl`). */
export async function readLockedDocuments(projectRoot = "."): Promise<Record<string, unknown>[]> {
  const lock = await readContextLock(projectRoot);
  if (!lock.run_id) {
    return [];
  }
  return readJsonLines(join(projectRoot, ".docpull", "runs", lock.run_id, "documents.jsonl"), false);
}

const HASH_EXCLUDED = new Set(["generated_at", "docpull_version", "lock_hash"]);

async function readLockText(projectRoot: string): Promise<string> {
  const path = join(projectRoot, LOCK_PATH);
  try {
    return await readFile(path, "utf8");
  } catch (error) {
    throw new Error(`Cannot read context lock at ${path}: ${errorMessage(error)}`);
  }
}

function parseContextLock(text: string, path: string): ContextLock {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch (error) {
    throw new Error(`Invalid JSON in ${path}: ${errorMessage(error)}`);
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new Error(`Invalid context lock at ${path}: expected an object`);
  }
  const lock = parsed as Record<string, unknown>;
  const version = lock.schema_version;
  if (version === undefined || version === null) {
    throw new Error(`Context lock at ${path} has no schema_version; regenerate it with \`docpull sync\``);
  }
  if (typeof version !== "number" || !SUPPORTED_LOCK_SCHEMA_VERSIONS.includes(version)) {
    throw new Error(
      `Context lock at ${path} has schema_version ${JSON.stringify(version)}; this SDK reads ${SUPPORTED_LOCK_SCHEMA_VERSIONS.join(", ")}`,
    );
  }
  if (!Array.isArray(lock.sources) || typeof lock.lock_hash !== "string") {
    throw new Error(`Invalid context lock at ${path}: sources and lock_hash are required`);
  }
  return lock as ContextLock;
}

async function readJsonLines<T>(path: string, optional: boolean): Promise<T[]> {
  let text: string;
  try {
    text = await readFile(path, "utf8");
  } catch (error) {
    if (optional && (error as NodeJS.ErrnoException).code === "ENOENT") {
      return [];
    }
    throw new Error(`Cannot read ${path}: ${errorMessage(error)}`);
  }
  const rows: T[] = [];
  text.split("\n").forEach((line, index) => {
    if (line.trim().length === 0) {
      return;
    }
    try {
      rows.push(JSON.parse(line) as T);
    } catch (error) {
      throw new Error(`Invalid JSON in ${path} line ${index + 1}: ${errorMessage(error)}`);
    }
  });
  return rows;
}

// --- Python-compatible canonical JSON ---------------------------------------

type JsonNode =
  | { kind: "object"; entries: [string, JsonNode][] }
  | { kind: "array"; items: JsonNode[] }
  | { kind: "string"; value: string }
  | { kind: "literal"; text: string };

class JsonReader {
  private index = 0;

  constructor(private readonly text: string) {}

  document(): JsonNode {
    const node = this.value();
    this.space();
    if (this.index !== this.text.length) {
      throw new Error(`Unexpected trailing JSON at offset ${this.index}`);
    }
    return node;
  }

  private value(): JsonNode {
    this.space();
    const char = this.text[this.index];
    if (char === "{") {
      return this.object();
    }
    if (char === "[") {
      return this.array();
    }
    if (char === '"') {
      return { kind: "string", value: this.string() };
    }
    const match = /^(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)/.exec(this.text.slice(this.index));
    if (!match) {
      throw new Error(`Invalid JSON at offset ${this.index}`);
    }
    this.index += match[0].length;
    return { kind: "literal", text: match[0] };
  }

  private object(): JsonNode {
    this.index += 1;
    const entries: [string, JsonNode][] = [];
    this.space();
    if (this.text[this.index] === "}") {
      this.index += 1;
      return { kind: "object", entries };
    }
    for (;;) {
      this.space();
      const key = this.string();
      this.space();
      this.expect(":");
      entries.push([key, this.value()]);
      this.space();
      if (this.text[this.index] === ",") {
        this.index += 1;
        continue;
      }
      this.expect("}");
      return { kind: "object", entries };
    }
  }

  private array(): JsonNode {
    this.index += 1;
    const items: JsonNode[] = [];
    this.space();
    if (this.text[this.index] === "]") {
      this.index += 1;
      return { kind: "array", items };
    }
    for (;;) {
      items.push(this.value());
      this.space();
      if (this.text[this.index] === ",") {
        this.index += 1;
        continue;
      }
      this.expect("]");
      return { kind: "array", items };
    }
  }

  private string(): string {
    const match = /^"(?:[^"\\]|\\.)*"/s.exec(this.text.slice(this.index));
    if (!match) {
      throw new Error(`Invalid JSON string at offset ${this.index}`);
    }
    this.index += match[0].length;
    return JSON.parse(match[0]) as string;
  }

  private space(): void {
    while (/\s/.test(this.text[this.index] ?? "")) {
      this.index += 1;
    }
  }

  private expect(char: string): void {
    if (this.text[this.index] !== char) {
      throw new Error(`Expected "${char}" at offset ${this.index}`);
    }
    this.index += 1;
  }
}

function pythonDumps(node: JsonNode): string {
  switch (node.kind) {
    case "literal":
      return node.text;
    case "string":
      return pythonString(node.value);
    case "array":
      return `[${node.items.map(pythonDumps).join(", ")}]`;
    case "object": {
      const entries = [...node.entries].sort(([a], [b]) => compareCodePoints(a, b));
      return `{${entries.map(([key, value]) => `${pythonString(key)}: ${pythonDumps(value)}`).join(", ")}}`;
    }
  }
}

function pythonString(value: string): string {
  // JSON.stringify escapes the same characters as Python with ensure_ascii=False.
  return JSON.stringify(value);
}

function compareCodePoints(a: string, b: string): number {
  const left = Array.from(a, (char) => char.codePointAt(0) ?? 0);
  const right = Array.from(b, (char) => char.codePointAt(0) ?? 0);
  for (let i = 0; i < Math.min(left.length, right.length); i += 1) {
    if (left[i] !== right[i]) {
      return (left[i] ?? 0) - (right[i] ?? 0);
    }
  }
  return left.length - right.length;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
