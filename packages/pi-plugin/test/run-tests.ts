// pi-plugin node 测试入口：纯函数断言 + dynamic import 冒烟 + mock server 流程（Task 3 追加）。
// 运行：node --experimental-strip-types packages/pi-plugin/test/run-tests.ts
import assert from "node:assert/strict";
import http from "node:http";
import { mkdtemp, readdir, readFile, rm, symlink, unlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const ext = await import("../extensions/jfox-prompt-capture.ts");
const rulesExt = await import("../extensions/jfox-rules.ts");
const TEST_DIR = dirname(fileURLToPath(import.meta.url));
const CANONICAL_RULES_PATH = resolve(TEST_DIR, "..", "..", "antigravity-plugin", "rules", "AGENTS.md");

let passed = 0;
const failures: string[] = [];
async function test(name: string, fn: () => Promise<void> | void): Promise<void> {
  try {
    await fn();
    passed++;
    console.log(`ok - ${name}`);
  } catch (e) {
    failures.push(name);
    console.error(`FAIL - ${name}: ${e instanceof Error ? e.message : String(e)}`);
  }
}

// ---- A5 冒烟：模块可加载，导出为函数 ----
assert.equal(typeof ext.shouldCapture, "function");
assert.equal(typeof ext.buildCaptureEvent, "function");
// ---- A5 冒烟补全：default export 为工厂（本任务加入 factory 后生效）----
assert.equal(typeof ext.default, "function");

// ---- A1: shouldCapture ----
await test("A1 internal sentinel values are rejected", () => {
  for (const s of ["auto-summary", "gem-synth", "prompt-judge"]) {
    assert.equal(ext.shouldCapture({ source: "interactive", text: "hi" }, { JFOX_INTERNAL_SESSION: s }), false, s);
  }
});

await test("A1 extension-source input is rejected", () => {
  assert.equal(ext.shouldCapture({ source: "extension", text: "injected" }, {}), false);
});

await test("A1 empty and whitespace-only text are rejected", () => {
  assert.equal(ext.shouldCapture({ source: "interactive", text: "" }, {}), false);
  assert.equal(ext.shouldCapture({ source: "interactive", text: "   \n " }, {}), false);
});

await test("A1 interactive and rpc with no sentinel are captured", () => {
  assert.equal(ext.shouldCapture({ source: "interactive", text: "真人输入" }, {}), true);
  assert.equal(ext.shouldCapture({ source: "rpc", text: "API 输入" }, {}), true);
});

await test("A1 unrelated sentinel value does not block", () => {
  assert.equal(ext.shouldCapture({ source: "interactive", text: "hi" }, { JFOX_INTERNAL_SESSION: "other" }), true);
});

await test("A1 (#557) print/json mode and hasUI=false are rejected", () => {
  assert.equal(
    ext.shouldCapture({ source: "interactive", text: "Classify the LAST assistant response", mode: "json", hasUI: false }, {}),
    false,
  );
  assert.equal(
    ext.shouldCapture({ source: "interactive", text: "single-shot prompt", mode: "print", hasUI: false }, {}),
    false,
  );
  // 旧版 pi 无 ctx.mode，仅靠 hasUI=false 也能拦截
  assert.equal(
    ext.shouldCapture({ source: "interactive", text: "headless without mode", hasUI: false }, {}),
    false,
  );
  // 前向兼容上游新增 source="print"
  assert.equal(
    ext.shouldCapture({ source: "print", text: "upstream print source" }, {}),
    false,
  );
});

await test("A1 (#557) interactive tui and rpc modes with hasUI=true are captured", () => {
  assert.equal(
    ext.shouldCapture({ source: "interactive", text: "真人 TUI 输入", mode: "tui", hasUI: true }, {}),
    true,
  );
  assert.equal(
    ext.shouldCapture({ source: "rpc", text: "agent-board RPC 输入", mode: "rpc", hasUI: true }, {}),
    true,
  );
});

await test("A1 (#557) extractCaptureInput forwards mode and hasUI from ctx", () => {
  assert.deepEqual(
    ext.extractCaptureInput(
      { source: "interactive", text: "hi" },
      { mode: "json", hasUI: false },
    ),
    { source: "interactive", text: "hi", mode: "json", hasUI: false },
  );
});

// ---- A2: buildCaptureEvent ----
await test("A2 builds full CC-compatible event with captured_at", () => {
  const ev = ext.buildCaptureEvent(
    { source: "interactive", text: "/skill:foo 展开前的原句" },
    { id: "uuid-1", file: "/home/u/.pi/agent/sessions/x.jsonl", cwd: "/repo" },
    "cap-1",
    "2026-10-26T02:09:00Z",
  );
  assert.deepEqual(ev, {
    hook_event_name: "UserPromptSubmit",
    source: "pi-coding-agent",
    session_id: "uuid-1",
    prompt: "/skill:foo 展开前的原句",
    transcript_path: "/home/u/.pi/agent/sessions/x.jsonl",
    cwd: "/repo",
    jfox_capture_id: "cap-1",
    captured_at: "2026-10-26T02:09:00Z",
  });
});

await test("A2 (#594) default captured_at is valid UTC ISO-8601", () => {
  const ev = ext.buildCaptureEvent(
    { source: "interactive", text: "default ts" },
    { id: "uuid-ts", file: null, cwd: "/repo" },
    "cap-ts",
  );
  assert.equal(typeof ev.captured_at, "string");
  assert.match(ev.captured_at as string, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
});

await test("A2 null transcript fallback for in-memory session", () => {
  const ev = ext.buildCaptureEvent(
    { source: "rpc", text: "x" },
    { id: "uuid-2", file: null, cwd: "/repo" },
    "cap-2",
  );
  assert.equal(ev.transcript_path, null);
});

// ---- A4: spool + POST 流程（mock daemon）----
await test("A4 success flow: spool written, POST payload correct, spool deleted", async () => {
  let receivedBody = "";
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c: string) => (body += c));
    req.on("end", () => {
      receivedBody = body;
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "stored" }));
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = (server.address() as { port: number }).port;
  const dir = await mkdtemp(join(tmpdir(), "jfox-prompt-"));
  try {
    await ext.capturePrompt(
      { source: "interactive", text: "hello from test" },
      { id: "sess-1", file: "/tmp/x.jsonl", cwd: "/repo" },
      { JFOX_DAEMON_URL: `http://127.0.0.1:${port}`, JFOX_PROMPT_SPOOL_DIR: dir },
    );
    const files = await readdir(dir);
    assert.deepEqual(files, [], "spool must be deleted after stored");
    const ev = JSON.parse(receivedBody);
    assert.equal(ev.hook_event_name, "UserPromptSubmit");
    assert.equal(ev.source, "pi-coding-agent");
    assert.equal(ev.prompt, "hello from test");
    assert.equal(ev.session_id, "sess-1");
    assert.equal(ev.transcript_path, "/tmp/x.jsonl");
    assert.ok(ev.jfox_capture_id);
  } finally {
    await rm(dir, { recursive: true, force: true });
    server.close();
  }
});

await test("A4 failure flow: daemon unreachable keeps spool with payload", async () => {
  const dir = await mkdtemp(join(tmpdir(), "jfox-prompt-"));
  try {
    // 127.0.0.1:1 无监听 → 立即 connection refused，不受 2s 超时拖慢
    await ext.capturePrompt(
      { source: "interactive", text: "offline prompt" },
      { id: "sess-2", file: null, cwd: "/repo" },
      { JFOX_DAEMON_URL: "http://127.0.0.1:1", JFOX_PROMPT_SPOOL_DIR: dir },
    );
    const files = await readdir(dir);
    assert.equal(files.length, 1, "spool file must survive daemon outage");
    assert.match(files[0], /\.json$/);
    const payload = JSON.parse(await readFile(join(dir, files[0]), "utf8"));
    assert.equal(payload.prompt, "offline prompt");
    assert.equal(payload.transcript_path, null);
    assert.ok(payload.jfox_capture_id);
    assert.match(payload.captured_at, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

await test("A4 filtered input writes nothing", async () => {
  const dir = await mkdtemp(join(tmpdir(), "jfox-prompt-"));
  try {
    await ext.capturePrompt(
      { source: "extension", text: "injected" },
      { id: "sess-3", file: null, cwd: "/repo" },
      { JFOX_PROMPT_SPOOL_DIR: dir },
    );
    assert.deepEqual(await readdir(dir), []);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

await test("A4 duplicate status also deletes spool", async () => {
  const server = http.createServer((_req, res) => {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ status: "duplicate" }));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = (server.address() as { port: number }).port;
  const dir = await mkdtemp(join(tmpdir(), "jfox-prompt-"));
  try {
    await ext.capturePrompt(
      { source: "rpc", text: "dup" },
      { id: "sess-4", file: null, cwd: "/repo" },
      { JFOX_DAEMON_URL: `http://127.0.0.1:${port}`, JFOX_PROMPT_SPOOL_DIR: dir },
    );
    assert.deepEqual(await readdir(dir), []);
  } finally {
    await rm(dir, { recursive: true, force: true });
    server.close();
  }
});

await test("A4 (#557) factory wiring skips print/json mode and captures tui mode", async () => {
  type InputHandler = (
    event: { source?: string; text?: string },
    ctx: {
      mode?: string;
      hasUI: boolean;
      sessionManager: { getSessionId: () => string; getSessionFile: () => string | null; getCwd: () => string };
    },
  ) => Promise<{ action: string }>;

  let registered: InputHandler | null = null;
  const fakePi = {
    on(eventName: string, handler: InputHandler) {
      if (eventName === "input") registered = handler;
    },
  };
  ext.default(fakePi as never);
  assert.ok(registered, "input handler must be registered");

  const dir = await mkdtemp(join(tmpdir(), "jfox-prompt-factory-"));
  const prevSpool = process.env.JFOX_PROMPT_SPOOL_DIR;
  const prevUrl = process.env.JFOX_DAEMON_URL;
  process.env.JFOX_PROMPT_SPOOL_DIR = dir;
  process.env.JFOX_DAEMON_URL = "http://127.0.0.1:1";
  try {
    const mkCtx = (mode: string, hasUI: boolean, id: string) => ({
      mode,
      hasUI,
      sessionManager: {
        getSessionId: () => id,
        getSessionFile: () => null,
        getCwd: () => "/repo",
      },
    });

    // 1. agent-board 分类器场景：mode=json + hasUI=false（即使 source="interactive"）→ 必须不写盘
    const r1 = await registered(
      { source: "interactive", text: "Classify the LAST assistant response..." },
      mkCtx("json", false, "fork-classifier"),
    );
    assert.deepEqual(r1, { action: "continue" });

    // 2. CLI print-mode 场景：mode=print + hasUI=false → 必须不写盘
    const r2 = await registered(
      { source: "interactive", text: "one-shot cli prompt" },
      mkCtx("print", false, "fork-print"),
    );
    assert.deepEqual(r2, { action: "continue" });

    // 等待异步 fire-and-forget 完成（如有写入会立即落地）
    await new Promise((r) => setTimeout(r, 80));
    assert.deepEqual(await readdir(dir), [], "print/json mode must not create spool files");

    // 3. 正常 TUI 会话：mode=tui + hasUI=true → 正常写 spool
    const r3 = await registered(
      { source: "interactive", text: "真实用户提问" },
      mkCtx("tui", true, "real-tui"),
    );
    assert.deepEqual(r3, { action: "continue" });

    // 轮询等待异步落盘（daemon 127.0.0.1:1 立即 ECONNREFUSED，spool 保留）
    let files: string[] = [];
    for (let i = 0; i < 30; i++) {
      files = (await readdir(dir)).filter((f) => f.endsWith(".json"));
      if (files.length > 0) break;
      await new Promise((r) => setTimeout(r, 20));
    }
    assert.equal(files.length, 1, "tui mode must write one spool file");
    const payload = JSON.parse(await readFile(join(dir, files[0]), "utf8"));
    assert.equal(payload.session_id, "real-tui");
    assert.equal(payload.prompt, "真实用户提问");
  } finally {
    if (prevSpool === undefined) delete process.env.JFOX_PROMPT_SPOOL_DIR;
    else process.env.JFOX_PROMPT_SPOOL_DIR = prevSpool;
    if (prevUrl === undefined) delete process.env.JFOX_DAEMON_URL;
    else process.env.JFOX_DAEMON_URL = prevUrl;
    await rm(dir, { recursive: true, force: true });
  }
});

// ---- #695: jfox-rules static global rules extension ----
await test("R1 (#695) loadStaticRules reads canonical Antigravity rules/AGENTS.md identically", async () => {
  assert.equal(typeof rulesExt.default, "function");
  const expected = rulesExt.normalizeRulesText(await readFile(CANONICAL_RULES_PATH, "utf8"));
  assert.ok(expected && expected.length > 0, "canonical rules/AGENTS.md must be non-empty");
  const loaded = rulesExt.loadStaticRules({ env: {} });
  assert.equal(loaded, expected);
});

await test("R2 (#695) resolveDefaultRulesPath follows symlinked extension installs", async () => {
  const linkDir = await mkdtemp(join(tmpdir(), "jfox-rules-symlink-"));
  const targetExt = resolve(TEST_DIR, "..", "extensions", "jfox-rules.ts");
  const linkedExt = join(linkDir, "jfox-rules.ts");
  try {
    try {
      await symlink(targetExt, linkedExt, "file");
    } catch (err) {
      if (process.platform === "win32" && (err as NodeJS.ErrnoException)?.code === "EPERM") {
        return;
      }
      throw err;
    }
    const resolvedPath = rulesExt.resolveDefaultRulesPath(pathToFileURL(linkedExt).href);
    assert.equal(resolvedPath, CANONICAL_RULES_PATH);
  } finally {
    await rm(linkDir, { recursive: true, force: true });
  }
});

await test("R3 (#695) normalizeRulesText normalizes CRLF to LF and rejects empty strings", () => {
  assert.equal(rulesExt.normalizeRulesText("  line1\r\nline2\rline3  \r\n"), "line1\nline2\nline3");
  assert.equal(rulesExt.normalizeRulesText("   \r\n\t  "), null);
  assert.ok(!rulesExt.expandHomePath("~/rules/AGENTS.md").startsWith("~"));
  assert.equal(rulesExt.expandHomePath("/abs/path/AGENTS.md"), "/abs/path/AGENTS.md");
});

await test("R4 (#695) shouldInjectRules respects internal sentinels and JFOX_RULES_DISABLE", () => {
  for (const s of ["auto-summary", "gem-synth", "prompt-judge"]) {
    assert.equal(rulesExt.shouldInjectRules({ JFOX_INTERNAL_SESSION: s }), false, s);
  }
  assert.equal(rulesExt.shouldInjectRules({ JFOX_INTERNAL_SESSION: "other" }), true);
  for (const v of ["1", "true", "TRUE", " true "]) {
    assert.equal(rulesExt.shouldInjectRules({ JFOX_RULES_DISABLE: v }), false, v);
  }
  for (const v of ["0", "false", "", undefined]) {
    assert.equal(rulesExt.shouldInjectRules({ JFOX_RULES_DISABLE: v }), true, String(v));
  }
});

await test("R5 (#695) applyStaticRules prefers structured sections without forcing systemPrompt", () => {
  const event = {
    systemPrompt: "base prompt",
    systemPromptOptions: {
      sections: { existing: "keep me" } as Record<string, string>,
    },
  };
  const result = rulesExt.applyStaticRules(event, "STATIC RULE BODY", {});
  assert.equal(result, undefined, "structured path must not return forceSystemPrompt override");
  assert.equal(event.systemPromptOptions.sections.existing, "keep me");
  assert.equal(event.systemPromptOptions.sections[rulesExt.RULES_SECTION_NAME], "STATIC RULE BODY");
  assert.equal((event.systemPromptOptions as { forceSystemPrompt?: string }).forceSystemPrompt, undefined);
});

await test("R6 (#695) applyStaticRules falls back idempotently on legacy Pi or upstream forceSystemPrompt", () => {
  const staticBody = "STATIC RULE BODY";
  const expectedBlock = rulesExt.formatFallbackBlock(staticBody);

  // Legacy Pi without systemPromptOptions
  const legacyEvent = { systemPrompt: "legacy prompt" };
  const r1 = rulesExt.applyStaticRules(legacyEvent, staticBody, {});
  assert.deepEqual(r1, { systemPrompt: `legacy prompt\n\n${expectedBlock}` });
  // Idempotent when already appended
  const r1Again = rulesExt.applyStaticRules({ systemPrompt: r1!.systemPrompt }, staticBody, {});
  assert.equal(r1Again, undefined);

  // Upstream extension already set forceSystemPrompt -> must use fallback instead of ignored sections
  const forcedEvent = {
    systemPrompt: "forced prompt",
    systemPromptOptions: {
      forceSystemPrompt: "forced prompt",
      sections: {} as Record<string, string>,
    },
  };
  const r2 = rulesExt.applyStaticRules(forcedEvent, staticBody, {});
  assert.deepEqual(r2, { systemPrompt: `forced prompt\n\n${expectedBlock}` });
  assert.equal(forcedEvent.systemPromptOptions.sections[rulesExt.RULES_SECTION_NAME], undefined);
});

await test("R7 (#695) prefix-cache invariant: factory caches rules once and emits byte-identical output across turns even after disk mutation/deletion", async () => {
  type BeforeStartHandler = (event: {
    systemPrompt?: string;
    systemPromptOptions?: { forceSystemPrompt?: string; sections?: Record<string, string> };
  }) => { systemPrompt?: string } | undefined;

  const dir = await mkdtemp(join(tmpdir(), "jfox-rules-cache-"));
  const tempRuleFile = join(dir, "AGENTS.md");
  const initialContent = "# Static Rule Snapshot\n\nUse --all-kb.";
  await writeFile(tempRuleFile, `${initialContent}\r\n`, "utf8");

  const prevRulesFile = process.env.JFOX_RULES_FILE;
  const prevDisable = process.env.JFOX_RULES_DISABLE;
  const prevInternal = process.env.JFOX_INTERNAL_SESSION;
  process.env.JFOX_RULES_FILE = tempRuleFile;
  delete process.env.JFOX_RULES_DISABLE;
  delete process.env.JFOX_INTERNAL_SESSION;

  try {
    let registered: BeforeStartHandler | null = null;
    const fakePi = {
      on(eventName: string, handler: BeforeStartHandler) {
        if (eventName === "before_agent_start") registered = handler;
      },
    };

    rulesExt.default(fakePi as never);
    assert.ok(registered, "before_agent_start handler must be registered");

    // Mutate and then delete the source file AFTER startup to prove zero per-turn disk reads.
    await writeFile(tempRuleFile, "# MUTATED AFTER LOAD", "utf8");
    const turn1Sections: Record<string, string> = {};
    registered({ systemPrompt: "base", systemPromptOptions: { sections: turn1Sections } });

    await unlink(tempRuleFile);
    const turn2Sections: Record<string, string> = {};
    registered({ systemPrompt: "base", systemPromptOptions: { sections: turn2Sections } });
    const turn3Sections: Record<string, string> = {};
    registered({ systemPrompt: "base", systemPromptOptions: { sections: turn3Sections } });

    assert.equal(turn1Sections[rulesExt.RULES_SECTION_NAME], initialContent);
    assert.equal(turn2Sections[rulesExt.RULES_SECTION_NAME], turn1Sections[rulesExt.RULES_SECTION_NAME]);
    assert.equal(turn3Sections[rulesExt.RULES_SECTION_NAME], turn1Sections[rulesExt.RULES_SECTION_NAME]);

    // Legacy fallback path is also byte-identical across 3 consecutive turns.
    const l1 = registered({ systemPrompt: "base" });
    const l2 = registered({ systemPrompt: "base" });
    const l3 = registered({ systemPrompt: "base" });
    assert.ok(l1?.systemPrompt);
    assert.equal(l2?.systemPrompt, l1?.systemPrompt);
    assert.equal(l3?.systemPrompt, l1?.systemPrompt);
  } finally {
    if (prevRulesFile === undefined) delete process.env.JFOX_RULES_FILE;
    else process.env.JFOX_RULES_FILE = prevRulesFile;
    if (prevDisable === undefined) delete process.env.JFOX_RULES_DISABLE;
    else process.env.JFOX_RULES_DISABLE = prevDisable;
    if (prevInternal === undefined) delete process.env.JFOX_INTERNAL_SESSION;
    else process.env.JFOX_INTERNAL_SESSION = prevInternal;
    await rm(dir, { recursive: true, force: true });
  }
});

await test("R8 (#695) fail-open when rules file is missing at startup", () => {
  const prevRulesFile = process.env.JFOX_RULES_FILE;
  process.env.JFOX_RULES_FILE = join(tmpdir(), `jfox-nonexistent-${Date.now()}.md`);
  try {
    let registered: ((event: Record<string, unknown>) => unknown) | null = null;
    const fakePi = {
      on(eventName: string, handler: (event: Record<string, unknown>) => unknown) {
        if (eventName === "before_agent_start") registered = handler;
      },
    };
    rulesExt.default(fakePi as never);
    assert.ok(registered);

    const sections: Record<string, string> = {};
    assert.equal(registered({ systemPrompt: "base", systemPromptOptions: { sections } }), undefined);
    assert.deepEqual(sections, {});
    assert.equal(registered({ systemPrompt: "base" }), undefined);
  } finally {
    if (prevRulesFile === undefined) delete process.env.JFOX_RULES_FILE;
    else process.env.JFOX_RULES_FILE = prevRulesFile;
  }
});

// ---- 汇总 ----
console.log(`\n${passed} passed, ${failures.length} failed`);
if (failures.length > 0) {
  process.exit(1);
}
