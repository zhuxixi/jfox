// antigravity-plugin node test suite: pure functions + mock daemon delivery + end-to-end hook subprocess.
// Run: node packages/antigravity-plugin/test/run-tests.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { lstat, mkdtemp, readdir, readFile, rm, symlink, writeFile } from "node:fs/promises";
import http from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import * as hook from "../scripts/jfox-prompt-capture.mjs";

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = resolve(__dirname, "..");
const SCRIPT_PATH = join(PLUGIN_ROOT, "scripts", "jfox-prompt-capture.mjs");

let passed = 0;
const failures = [];

async function test(name, fn) {
  try {
    await fn();
    passed++;
    console.log(`ok - ${name}`);
  } catch (err) {
    failures.push(name);
    console.error(`FAIL - ${name}: ${err instanceof Error ? err.message : String(err)}`);
  }
}

async function waitFor(predicate, timeoutMs = 4000, intervalMs = 30) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await predicate()) return true;
    await new Promise((r) => setTimeout(r, intervalMs));
  }
  return false;
}

// ---- Manifest & hooks.json structural verification ----
await test("plugin.json and hooks.json follow Antigravity native plugin layout", async () => {
  const pluginJson = JSON.parse(await readFile(join(PLUGIN_ROOT, "plugin.json"), "utf8"));
  assert.equal(pluginJson.name, "jfox");
  assert.ok(pluginJson.version);

  const hooksJson = JSON.parse(await readFile(join(PLUGIN_ROOT, "hooks.json"), "utf8"));
  const preInv = hooksJson["jfox-prompt-capture"]?.PreInvocation;
  assert.ok(Array.isArray(preInv) && preInv.length === 1, "PreInvocation must be a flat handler list");
  assert.equal(preInv[0].type, "command");
  assert.match(preInv[0].command, /jfox-prompt-capture\.mjs/);
});

// ---- Static global rules verification (#695) ----
await test("rules/AGENTS.md is a regular static file within Antigravity 24KB budget and covers core policies", async () => {
  const rulesPath = join(PLUGIN_ROOT, "rules", "AGENTS.md");
  const st = await lstat(rulesPath);
  assert.equal(st.isFile(), true, "rules/AGENTS.md must be a regular file (not a symlink)");

  const rawBytes = await readFile(rulesPath);
  assert.ok(rawBytes.length > 0, "rules/AGENTS.md must not be empty");
  assert.ok(rawBytes.length <= 24000, `rules/AGENTS.md (${rawBytes.length}B) exceeds 24,000B Antigravity per-file cap`);

  const text = rawBytes.toString("utf8");
  assert.doesNotMatch(text, /\{\{[^}]+\}\}|\$\{[^}]+\}/, "rules must stay static without template variables");
  assert.match(text, /--all-kb/);
  assert.match(text, /jfox show .*--kb/);
  assert.match(text, /jfox kb list --json/);
  assert.match(text, /jfox kb switch/);
  assert.match(text, /"readonly": true/);
});

// ---- shouldCapture ----
await test("shouldCapture accepts invocationNum=0 on PreInvocation", () => {
  assert.equal(
    hook.shouldCapture(
      {
        hookEventName: "PreInvocation",
        invocationNum: 0,
        conversationId: "conv-1",
        lastUserInput: "帮我检查这个问题",
      },
      {},
    ),
    true,
  );
});

await test("shouldCapture rejects follow-up model calls (invocationNum >= 1 or invalid)", () => {
  for (const inv of [1, 2, 10, -1, "0", null, Number.NaN]) {
    assert.equal(
      hook.shouldCapture(
        {
          hookEventName: "PreInvocation",
          invocationNum: inv,
          conversationId: "conv-1",
          lastUserInput: "same prompt",
        },
        {},
      ),
      false,
      `invocationNum=${String(inv)}`,
    );
  }
});

await test("shouldCapture handles proto3 omitted default-zero invocationNum only for PreInvocation", () => {
  assert.equal(
    hook.shouldCapture(
      {
        hookEventName: "PreInvocation",
        conversationId: "conv-proto",
        lastUserInput: "proto default zero",
      },
      {},
    ),
    true,
  );
  assert.equal(
    hook.shouldCapture(
      {
        hookEventName: "PreToolUse",
        invocationNum: 0,
        conversationId: "conv-tool",
        lastUserInput: "should skip",
      },
      {},
    ),
    false,
  );
  assert.equal(
    hook.shouldCapture(
      {
        conversationId: "conv-no-event",
        lastUserInput: "missing both event and invocationNum",
      },
      {},
    ),
    false,
  );
});

await test("shouldCapture blocks internal JFOX_INTERNAL_SESSION sentinels and empty inputs", () => {
  for (const s of ["auto-summary", "gem-synth", "prompt-judge"]) {
    assert.equal(
      hook.shouldCapture(
        {
          hookEventName: "PreInvocation",
          invocationNum: 0,
          conversationId: "conv-int",
          lastUserInput: "internal prompt",
        },
        { JFOX_INTERNAL_SESSION: s },
      ),
      false,
      s,
    );
  }
  assert.equal(
    hook.shouldCapture(
      {
        hookEventName: "PreInvocation",
        invocationNum: 0,
        conversationId: "conv-other",
        lastUserInput: "real prompt",
      },
      { JFOX_INTERNAL_SESSION: "other" },
    ),
    true,
  );
  assert.equal(
    hook.shouldCapture(
      { hookEventName: "PreInvocation", invocationNum: 0, conversationId: "conv-1", lastUserInput: "   \n " },
      {},
    ),
    false,
  );
  assert.equal(
    hook.shouldCapture(
      { hookEventName: "PreInvocation", invocationNum: 0, conversationId: "", lastUserInput: "hi" },
      {},
    ),
    false,
  );
});

await test("shouldCapture skips subagent invocations when rootConversationId differs from conversationId", () => {
  // Subagent invocation: rootConversationId points to parent conversation -> skip
  assert.equal(
    hook.shouldCapture(
      {
        hookEventName: "PreInvocation",
        invocationNum: 0,
        conversationId: "subagent-conv-2",
        rootConversationId: "root-conv-1",
        lastUserInput: "delegated subagent task",
      },
      {},
    ),
    false,
  );
  // Top-level conversation where rootConversationId equals conversationId -> capture
  assert.equal(
    hook.shouldCapture(
      {
        hookEventName: "PreInvocation",
        invocationNum: 0,
        conversationId: "root-conv-1",
        rootConversationId: "root-conv-1",
        lastUserInput: "real user prompt",
      },
      {},
    ),
    true,
  );
});

// ---- buildCaptureEvent ----
await test("buildCaptureEvent maps camelCase Antigravity fields to UserPromptSubmit event", () => {
  const ev = hook.buildCaptureEvent(
    {
      conversationId: "conv-uuid-1",
      lastUserInput: "分析一下架构",
      transcriptPath: "/home/u/.gemini/antigravity/brain/conv-uuid-1/.system_generated/logs/transcript.jsonl",
      cwd: "/home/u/repo",
    },
    "cap-123",
    "2026-12-20T03:00:00Z",
  );
  assert.deepEqual(ev, {
    hook_event_name: "UserPromptSubmit",
    source: "antigravity",
    session_id: "conv-uuid-1",
    prompt: "分析一下架构",
    transcript_path:
      "/home/u/.gemini/antigravity/brain/conv-uuid-1/.system_generated/logs/transcript.jsonl",
    cwd: "/home/u/repo",
    jfox_capture_id: "cap-123",
    captured_at: "2026-12-20T03:00:00Z",
  });
});

await test("buildCaptureEvent falls back cwd to workspacePaths[0] and default captured_at is UTC ISO-8601", () => {
  const ev = hook.buildCaptureEvent(
    {
      conversationId: "conv-ws",
      lastUserInput: "hello",
      workspacePaths: ["/ws/first", "/ws/second"],
    },
    "cap-ws",
  );
  assert.equal(ev.cwd, "/ws/first");
  assert.equal(ev.transcript_path, null);
  assert.match(ev.captured_at, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
});

await test("buildCaptureEvent expands leading tilde in transcriptPath", () => {
  const ev = hook.buildCaptureEvent(
    {
      conversationId: "conv-tilde",
      lastUserInput: "tilde path test",
      transcriptPath: "~/.gemini/antigravity/brain/conv-tilde/.system_generated/logs/transcript.jsonl",
      cwd: "/repo",
    },
    "cap-tilde",
    "2026-12-20T03:00:00Z",
  );
  assert.ok(!ev.transcript_path.startsWith("~"), "leading ~ must be expanded");
  assert.ok(
    ev.transcript_path.endsWith(
      join(".gemini", "antigravity", "brain", "conv-tilde", ".system_generated", "logs", "transcript.jsonl"),
    ),
  );
});

// ---- deliverSpoolFile ----
await test("deliverSpoolFile deletes spool on stored/duplicate/skipped and preserves on outage/error", async () => {
  for (const status of ["stored", "duplicate", "skipped"]) {
    const dir = await mkdtemp(join(tmpdir(), `jfox-agy-${status}-`));
    let gotBody = "";
    const srv = http.createServer((req, res) => {
      let body = "";
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        gotBody = body;
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status }));
      });
    });
    await new Promise((r) => srv.listen(0, "127.0.0.1", r));
    const { port } = srv.address();
    try {
      const payload = JSON.stringify(
        hook.buildCaptureEvent(
          { conversationId: "c1", lastUserInput: `msg-${status}`, cwd: "/repo" },
          `cap-${status}`,
        ),
      );
      const spoolFile = hook.writeSpoolAtomicSync(dir, `cap-${status}`, payload);
      assert.ok(spoolFile);
      const ok = await hook.deliverSpoolFile(spoolFile, {
        JFOX_PROMPT_SPOOL_DIR: dir,
        JFOX_DAEMON_URL: `http://127.0.0.1:${port}`,
      });
      assert.equal(ok, true);
      assert.deepEqual(await readdir(dir), [], `spool must be deleted on ${status}`);
      assert.equal(JSON.parse(gotBody).source, "antigravity");
    } finally {
      srv.close();
      await rm(dir, { recursive: true, force: true });
    }
  }

  // Outage preserves spool file for jfox prompts drain
  const offlineDir = await mkdtemp(join(tmpdir(), "jfox-agy-offline-"));
  try {
    const payload = JSON.stringify(
      hook.buildCaptureEvent({ conversationId: "c2", lastUserInput: "offline prompt" }, "cap-off"),
    );
    const spoolFile = hook.writeSpoolAtomicSync(offlineDir, "cap-off", payload);
    assert.ok(spoolFile);
    const ok = await hook.deliverSpoolFile(spoolFile, {
      JFOX_PROMPT_SPOOL_DIR: offlineDir,
      JFOX_DAEMON_URL: "http://127.0.0.1:1",
    });
    assert.equal(ok, false);
    const files = await readdir(offlineDir);
    assert.deepEqual(files, ["cap-off.json"]);
  } finally {
    await rm(offlineDir, { recursive: true, force: true });
  }
});

await test("deliverSpoolFile refuses paths outside spoolDir", async () => {
  const dir = await mkdtemp(join(tmpdir(), "jfox-agy-jail-"));
  const outsideDir = await mkdtemp(join(tmpdir(), "jfox-agy-outside-"));
  const outsideFile = join(outsideDir, "secret.json");
  await writeFile(outsideFile, '{"prompt":"nope"}', "utf8");
  try {
    let called = false;
    const ok = await hook.deliverSpoolFile(
      outsideFile,
      { JFOX_PROMPT_SPOOL_DIR: dir, JFOX_DAEMON_URL: "http://127.0.0.1:1" },
      {
        postToDaemon: async () => {
          called = true;
          return { status: "stored" };
        },
      },
    );
    assert.equal(ok, false);
    assert.equal(called, false);
    assert.deepEqual(await readdir(outsideDir), ["secret.json"]);
  } finally {
    await rm(dir, { recursive: true, force: true });
    await rm(outsideDir, { recursive: true, force: true });
  }
});

// ---- End-to-end CLI hook execution ----
await test("CLI hook outputs strict {} immediately and delivers asynchronously via detached worker", async () => {
  let received = null;
  const srv = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      received = JSON.parse(body);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "stored", prompt_id: 1 }));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const { port } = srv.address();
  const dir = await mkdtemp(join(tmpdir(), "jfox-agy-e2e-"));
  try {
    const stdinPayload = JSON.stringify({
      hookEventName: "PreInvocation",
      invocationNum: 0,
      conversationId: "conv-e2e-1",
      lastUserInput: "端到端采集测试",
      transcriptPath: "/home/u/.gemini/antigravity/brain/conv-e2e-1/.system_generated/logs/transcript.jsonl",
      cwd: "/repo/jfox",
    });
    const res = spawnSync(process.execPath, [SCRIPT_PATH], {
      input: stdinPayload,
      encoding: "utf8",
      env: {
        ...process.env,
        JFOX_PROMPT_SPOOL_DIR: dir,
        JFOX_DAEMON_URL: `http://127.0.0.1:${port}`,
      },
      timeout: 5000,
    });
    assert.equal(res.status, 0);
    assert.equal(res.stdout.trim(), "{}");
    assert.equal(res.stderr, "");

    const delivered = await waitFor(async () => received !== null && (await readdir(dir)).length === 0);
    assert.equal(delivered, true, "detached worker should deliver POST and clean spool");
    assert.equal(received.hook_event_name, "UserPromptSubmit");
    assert.equal(received.source, "antigravity");
    assert.equal(received.session_id, "conv-e2e-1");
    assert.equal(received.prompt, "端到端采集测试");
    assert.ok(received.jfox_capture_id);
    assert.match(received.captured_at, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
  } finally {
    srv.close();
    await rm(dir, { recursive: true, force: true });
  }
});

await test("CLI hook exits non-blocking even when daemon stalls, and skips invocationNum > 0 / bad JSON", async () => {
  const openSockets = new Set();
  const stalledSrv = http.createServer((_req, _res) => {
    // Intentionally never respond to verify hook parent does not wait for HTTP timeout.
  });
  stalledSrv.on("connection", (sock) => {
    openSockets.add(sock);
    sock.on("close", () => openSockets.delete(sock));
  });
  await new Promise((r) => stalledSrv.listen(0, "127.0.0.1", r));
  const { port } = stalledSrv.address();
  const dir = await mkdtemp(join(tmpdir(), "jfox-agy-nonblock-"));
  try {
    const t0 = Date.now();
    const res = spawnSync(process.execPath, [SCRIPT_PATH], {
      input: JSON.stringify({
        hookEventName: "PreInvocation",
        invocationNum: 0,
        conversationId: "conv-stall",
        lastUserInput: "fast exit check",
      }),
      encoding: "utf8",
      env: {
        ...process.env,
        JFOX_PROMPT_SPOOL_DIR: dir,
        JFOX_DAEMON_URL: `http://127.0.0.1:${port}`,
      },
      timeout: 5000,
    });
    const elapsed = Date.now() - t0;
    assert.equal(res.status, 0);
    assert.equal(res.stdout.trim(), "{}");
    assert.ok(elapsed < 1500, `hook parent took ${elapsed}ms, expected non-blocking exit (<1500ms)`);

    const files = await readdir(dir);
    assert.equal(files.length, 1, "spool must be written synchronously before exit");

    // invocationNum=1 writes nothing
    const dirSkip = await mkdtemp(join(tmpdir(), "jfox-agy-skip-"));
    try {
      const r1 = spawnSync(process.execPath, [SCRIPT_PATH], {
        input: JSON.stringify({
          hookEventName: "PreInvocation",
          invocationNum: 1,
          conversationId: "conv-skip",
          lastUserInput: "tool followup",
        }),
        encoding: "utf8",
        env: { ...process.env, JFOX_PROMPT_SPOOL_DIR: dirSkip },
      });
      assert.equal(r1.status, 0);
      assert.equal(r1.stdout.trim(), "{}");
      assert.deepEqual(await readdir(dirSkip), []);

      // Malformed JSON fails open with {} and exit 0
      const rBad = spawnSync(process.execPath, [SCRIPT_PATH], {
        input: "{not valid json",
        encoding: "utf8",
        env: { ...process.env, JFOX_PROMPT_SPOOL_DIR: dirSkip },
      });
      assert.equal(rBad.status, 0);
      assert.equal(rBad.stdout.trim(), "{}");
      assert.deepEqual(await readdir(dirSkip), []);
    } finally {
      await rm(dirSkip, { recursive: true, force: true });
    }
  } finally {
    for (const sock of openSockets) sock.destroy();
    stalledSrv.close();
    await rm(dir, { recursive: true, force: true });
  }
});

await test("CLI hook works when invoked through symlinked plugin directory (ln -s install)", async () => {
  const linkParent = await mkdtemp(join(tmpdir(), "jfox-agy-symlink-"));
  const linkedPlugin = join(linkParent, "jfox");
  const spoolDir = await mkdtemp(join(tmpdir(), "jfox-agy-symlink-spool-"));
  try {
    try {
      await symlink(PLUGIN_ROOT, linkedPlugin, "dir");
    } catch (err) {
      // Windows without Developer Mode / admin privileges may reject symlinks with EPERM.
      if (process.platform === "win32" && err && err.code === "EPERM") {
        return;
      }
      throw err;
    }
    const res = spawnSync(process.execPath, ["./scripts/jfox-prompt-capture.mjs"], {
      cwd: linkedPlugin,
      input: JSON.stringify({
        hookEventName: "PreInvocation",
        invocationNum: 0,
        conversationId: "conv-symlink",
        lastUserInput: "symlink install capture",
      }),
      encoding: "utf8",
      env: {
        ...process.env,
        JFOX_PROMPT_SPOOL_DIR: spoolDir,
        JFOX_DAEMON_URL: "http://127.0.0.1:1",
      },
      timeout: 5000,
    });
    assert.equal(res.status, 0);
    assert.equal(res.stdout.trim(), "{}");
    const files = await readdir(spoolDir);
    assert.equal(files.length, 1, "symlink-invoked hook must still write spool");
    const spooled = JSON.parse(await readFile(join(spoolDir, files[0]), "utf8"));
    assert.equal(spooled.source, "antigravity");
    assert.equal(spooled.prompt, "symlink install capture");
  } finally {
    await rm(linkParent, { recursive: true, force: true });
    await rm(spoolDir, { recursive: true, force: true });
  }
});

console.log(`\n${passed} passed, ${failures.length} failed`);
if (failures.length > 0) {
  process.exit(1);
}
