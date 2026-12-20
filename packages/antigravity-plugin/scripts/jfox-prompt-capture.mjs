#!/usr/bin/env node
/**
 * JFox prompt capture hook for Google Antigravity (#651).
 *
 * Subscribes to Antigravity's PreInvocation lifecycle hook:
 * 1. Gates strictly on turn-start (invocationNum === 0, or proto3 omitted 0 on
 *    PreInvocation) and filters JFOX_INTERNAL_SESSION to prevent feedback loops.
 * 2. Atomically writes a CC-compatible UserPromptSubmit event (source="antigravity")
 *    to ~/.zettelkasten/prompt-spool/<uuid>.json (fsync + rename).
 * 3. Spawns a detached background worker (--deliver <spoolFile>) to POST to
 *    JFOX_DAEMON_URL/api/prompt and delete the spool only on settled status
 *    ("stored" | "duplicate" | "skipped").
 * 4. Immediately writes "{}\n" to stdout and exits 0 so Antigravity's critical
 *    path is never blocked and strict PreInvocationHookResult parsing succeeds.
 *
 * Runtime dependencies: none (Node.js built-ins only).
 */

import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import {
  closeSync,
  fsyncSync,
  mkdirSync,
  openSync,
  readFileSync,
  realpathSync,
  renameSync,
  unlinkSync,
  writeSync,
} from "node:fs";
import { readFile, unlink } from "node:fs/promises";
import { homedir } from "node:os";
import { isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const INTERNAL_SOURCES = new Set(["auto-summary", "gem-synth", "prompt-judge"]);
export const SETTLED_STATUSES = new Set(["stored", "duplicate", "skipped"]);
const DEFAULT_DAEMON_URL = "http://127.0.0.1:18700";
const DEFAULT_SPOOL_DIR = join(homedir(), ".zettelkasten", "prompt-spool");
const DELIVERY_TIMEOUT_MS = 2000;

/**
 * Determine whether a PreInvocation stdin payload should be captured.
 *
 * PreInvocation fires before EVERY model call in a turn (invocationNum = 0, 1, 2...).
 * Only capture turn-start (invocationNum === 0). Also accept protojson default-zero
 * omission when hookEventName is explicitly "PreInvocation".
 */
export function shouldCapture(payload, env = process.env) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return false;
  }

  const sentinel = env?.JFOX_INTERNAL_SESSION;
  if (typeof sentinel === "string" && INTERNAL_SOURCES.has(sentinel)) {
    return false;
  }

  const eventName = payload.hookEventName;
  if (eventName !== undefined && eventName !== "PreInvocation") {
    return false;
  }

  const inv = payload.invocationNum;
  if (inv === undefined) {
    // Only treat omitted invocationNum as proto3 default 0 when explicitly PreInvocation.
    if (eventName !== "PreInvocation") {
      return false;
    }
  } else if (inv !== 0) {
    return false;
  }

  if (typeof payload.conversationId !== "string" || payload.conversationId.trim() === "") {
    return false;
  }
  const convId = payload.conversationId.trim();
  // Exclude subagent invocations: rootConversationId points to the parent conversation (#651).
  if (
    typeof payload.rootConversationId === "string" &&
    payload.rootConversationId.trim() !== "" &&
    payload.rootConversationId.trim() !== convId
  ) {
    return false;
  }
  if (typeof payload.lastUserInput !== "string" || payload.lastUserInput.trim() === "") {
    return false;
  }

  return true;
}

/**
 * Expand a leading "~" path prefix using os.homedir() (supports POSIX "/" and Windows "\\").
 */
export function expandHomePath(rawPath, home = homedir()) {
  if (rawPath === "~") return home;
  if (rawPath.startsWith("~/") || rawPath.startsWith("~\\")) {
    return join(home, rawPath.slice(2));
  }
  return rawPath;
}

/**
 * Map Antigravity camelCase PreInvocation payload to a CC-compatible
 * UserPromptSubmit event for POST /api/prompt (#399/#462/#594/#651).
 */
export function buildCaptureEvent(
  payload,
  captureId,
  capturedAt = new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
) {
  const transcriptPath =
    typeof payload.transcriptPath === "string" && payload.transcriptPath.trim() !== ""
      ? expandHomePath(payload.transcriptPath.trim())
      : null;

  let cwd = "";
  if (typeof payload.cwd === "string" && payload.cwd.trim() !== "") {
    cwd = payload.cwd;
  } else if (
    Array.isArray(payload.workspacePaths) &&
    typeof payload.workspacePaths[0] === "string"
  ) {
    cwd = payload.workspacePaths[0];
  }

  return {
    hook_event_name: "UserPromptSubmit",
    source: "antigravity",
    session_id: payload.conversationId.trim(),
    prompt: payload.lastUserInput,
    transcript_path: transcriptPath,
    cwd,
    jfox_capture_id: captureId,
    captured_at: capturedAt,
  };
}

/**
 * Resolve spool directory from env or default (~/.zettelkasten/prompt-spool).
 */
export function resolveSpoolDir(env = process.env) {
  const raw = env?.JFOX_PROMPT_SPOOL_DIR;
  return typeof raw === "string" && raw.trim() !== "" ? raw.trim() : DEFAULT_SPOOL_DIR;
}

/**
 * Synchronously write spool file atomically: .tmp -> fsync -> rename.
 * Returns final file path on success, or null on any failure.
 */
export function writeSpoolAtomicSync(spoolDir, captureId, serializedPayload) {
  const finalPath = join(spoolDir, `${captureId}.json`);
  const tmpPath = `${finalPath}.tmp`;
  let fd = null;
  try {
    mkdirSync(spoolDir, { recursive: true, mode: 0o700 });
    fd = openSync(tmpPath, "w", 0o600);
    writeSync(fd, serializedPayload, 0, "utf8");
    try {
      fsyncSync(fd);
    } catch {
      // Some virtual filesystems reject fsync; rename still provides atomicity.
    }
    closeSync(fd);
    fd = null;
    renameSync(tmpPath, finalPath);
    return finalPath;
  } catch {
    if (fd !== null) {
      try {
        closeSync(fd);
      } catch {
        // ignore close error
      }
    }
    try {
      unlinkSync(tmpPath);
    } catch {
      // ignore cleanup error
    }
    return null;
  }
}

/**
 * Best-effort POST to daemon /api/prompt. Returns { status } or null on failure/timeout.
 */
export async function postToDaemon(baseUrl, serializedPayload, timeoutMs = DELIVERY_TIMEOUT_MS) {
  try {
    const res = await fetch(`${baseUrl.replace(/\/+$/, "")}/api/prompt`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: serializedPayload,
      signal: AbortSignal.timeout(timeoutMs),
    });
    const data = await res.json();
    if (data && typeof data.status === "string") {
      return { status: data.status };
    }
    return null;
  } catch {
    return null;
  }
}

/**
 * Verify filePath resolves strictly inside dirPath (defense-in-depth for --deliver).
 */
function isInsideDir(filePath, dirPath) {
  const rel = relative(resolve(dirPath), resolve(filePath));
  return rel !== "" && !rel.startsWith("..") && !isAbsolute(rel);
}

/**
 * Background delivery worker: read spool file -> POST -> unlink only on settled status.
 */
export async function deliverSpoolFile(
  spoolFile,
  env = process.env,
  deps = { postToDaemon },
) {
  try {
    const spoolDir = resolveSpoolDir(env);
    if (
      typeof spoolFile !== "string" ||
      !spoolFile.endsWith(".json") ||
      !isInsideDir(spoolFile, spoolDir)
    ) {
      return false;
    }

    const serialized = await readFile(spoolFile, "utf8");
    const daemonUrl = env?.JFOX_DAEMON_URL || DEFAULT_DAEMON_URL;
    const resp = await deps.postToDaemon(daemonUrl, serialized);
    if (resp && SETTLED_STATUSES.has(resp.status)) {
      await unlink(spoolFile).catch(() => undefined);
      return true;
    }
    return false;
  } catch {
    return false;
  }
}

/**
 * Spawn a detached fire-and-forget worker to deliver the written spool file.
 */
export function spawnDetachedDelivery(spoolFile, env = process.env) {
  try {
    const scriptPath = fileURLToPath(import.meta.url);
    const child = spawn(process.execPath, [scriptPath, "--deliver", spoolFile], {
      detached: true,
      stdio: "ignore",
      env,
      windowsHide: true,
    });
    child.unref();
    return true;
  } catch {
    return false;
  }
}

/**
 * Main hook orchestration: filter -> build event -> atomic spool -> detached delivery.
 * Swallows all errors so the hook never breaks Antigravity.
 */
export function handleHookPayload(
  payload,
  env = process.env,
  deps = {
    writeSpool: writeSpoolAtomicSync,
    spawnDelivery: spawnDetachedDelivery,
  },
) {
  try {
    if (!shouldCapture(payload, env)) {
      return null;
    }
    const captureId = randomUUID();
    const serialized = JSON.stringify(buildCaptureEvent(payload, captureId));
    const spoolDir = resolveSpoolDir(env);
    const spoolFile = deps.writeSpool(spoolDir, captureId, serialized);
    if (!spoolFile) {
      return null;
    }
    deps.spawnDelivery(spoolFile, env);
    return spoolFile;
  } catch {
    return null;
  }
}

function isDirectRun() {
  if (!process.argv[1]) return false;
  try {
    return pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url;
  } catch {
    try {
      return pathToFileURL(resolve(process.argv[1])).href === import.meta.url;
    } catch {
      return false;
    }
  }
}

async function main() {
  if (process.argv[2] === "--deliver") {
    await deliverSpoolFile(process.argv[3], process.env);
    return;
  }

  try {
    const raw = readFileSync(0, "utf8");
    if (raw && raw.trim() !== "") {
      const payload = JSON.parse(raw);
      handleHookPayload(payload, process.env);
    }
  } catch {
    // Fail open silently; never leak prompt content or errors to stdout/stderr.
  }

  process.stdout.write("{}\n");
}

if (isDirectRun()) {
  main().catch(() => {
    if (process.argv[2] !== "--deliver") {
      process.stdout.write("{}\n");
    }
  });
}
