/**
 * JFox static global rules extension for pi (#695).
 *
 * Loads the repository's single-source-of-truth rules file
 * (packages/antigravity-plugin/rules/AGENTS.md) ONCE at extension load time
 * into an immutable in-memory string and injects it via `before_agent_start`.
 *
 * Prefix-cache safety:
 * - Rules content is strictly static (no timestamps, hostnames, or dynamic tokens).
 * - Zero disk I/O inside `before_agent_start`; every turn receives byte-identical text.
 * - Prefers Pi 1.11+ structured `event.systemPromptOptions.sections.jfox_rules`
 *   so cross-turn section diffing emits zero patches and coexists with other extensions;
 *   falls back to `{ systemPrompt }` only on legacy Pi or when an earlier extension
 *   already set `forceSystemPrompt`.
 *
 * Runtime deps: none (node builtins only).
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { readFileSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const RULES_SECTION_NAME = "jfox_rules";

const INTERNAL_SOURCES = new Set(["auto-summary", "gem-synth", "prompt-judge"]);
const DISABLE_VALUES = new Set(["1", "true"]);

export interface LoadRulesOptions {
  env?: Record<string, string | undefined>;
  defaultPath?: string;
}

export interface SystemPromptOptionsLike {
  forceSystemPrompt?: string;
  sections?: Record<string, string>;
}

export interface BeforeAgentStartLikeEvent {
  systemPrompt?: string;
  systemPromptOptions?: SystemPromptOptionsLike;
}

export interface BeforeAgentStartLikeResult {
  systemPrompt?: string;
}

/**
 * Resolve the canonical rules Markdown relative to this extension's real file path,
 * so symlinked installs under ~/.pi/agent/extensions/ still locate the repo file.
 */
export function resolveDefaultRulesPath(moduleUrl: string = import.meta.url): string {
  const filePath = fileURLToPath(moduleUrl);
  let canonicalFile = filePath;
  try {
    canonicalFile = realpathSync(filePath);
  } catch {
    // Keep raw path when realpath fails (e.g. non-existent synthetic path in unit tests).
  }
  return resolve(dirname(canonicalFile), "..", "..", "antigravity-plugin", "rules", "AGENTS.md");
}

/** Normalize CRLF/CR line endings to LF and trim outer whitespace. Returns null if empty. */
export function normalizeRulesText(raw: string): string | null {
  const normalized = raw.replace(/\r\n?/g, "\n").trim();
  return normalized.length > 0 ? normalized : null;
}

/** Expand a leading `~/` or `~\` path against the current user's home directory. */
export function expandHomePath(rawPath: string): string {
  if (rawPath === "~") return homedir();
  if (rawPath.startsWith("~/") || rawPath.startsWith("~\\")) {
    return join(homedir(), rawPath.slice(2));
  }
  return rawPath;
}

/**
 * Read the static rules file once during extension startup.
 * Fails open (returns null) if the file is missing, unreadable, or empty.
 */
export function loadStaticRules(options: LoadRulesOptions = {}): string | null {
  const env = options.env ?? process.env;
  const overridePath = env.JFOX_RULES_FILE?.trim();
  const targetPath =
    overridePath && overridePath.length > 0
      ? expandHomePath(overridePath)
      : (options.defaultPath ?? resolveDefaultRulesPath());
  try {
    const raw = readFileSync(targetPath, "utf8");
    return normalizeRulesText(raw);
  } catch {
    return null;
  }
}

/** Skip injection for JFox internal LLM runners or explicit opt-out via JFOX_RULES_DISABLE. */
export function shouldInjectRules(env: Record<string, string | undefined> = process.env): boolean {
  const sentinel = env.JFOX_INTERNAL_SESSION;
  if (sentinel !== undefined && INTERNAL_SOURCES.has(sentinel)) return false;
  const disabled = env.JFOX_RULES_DISABLE?.trim().toLowerCase();
  if (disabled !== undefined && DISABLE_VALUES.has(disabled)) return false;
  return true;
}

/** Format the XML-tagged fallback block matching Pi's structured section rendering. */
export function formatFallbackBlock(staticRules: string): string {
  return `<${RULES_SECTION_NAME}>\n${staticRules}\n</${RULES_SECTION_NAME}>`;
}

/**
 * Pure injection step for `before_agent_start`.
 * Prefers structured `systemPromptOptions.sections.jfox_rules` when available and
 * not overridden by `forceSystemPrompt`; falls back to idempotent `systemPrompt` append.
 */
export function applyStaticRules(
  event: BeforeAgentStartLikeEvent,
  staticRules: string | null,
  env: Record<string, string | undefined> = process.env,
): BeforeAgentStartLikeResult | undefined {
  if (!staticRules || !shouldInjectRules(env)) {
    return undefined;
  }

  const opts = event.systemPromptOptions;
  if (
    opts !== undefined &&
    opts !== null &&
    opts.forceSystemPrompt === undefined &&
    opts.sections !== undefined &&
    opts.sections !== null &&
    typeof opts.sections === "object" &&
    !Array.isArray(opts.sections)
  ) {
    opts.sections[RULES_SECTION_NAME] = staticRules;
    return undefined;
  }

  const block = formatFallbackBlock(staticRules);
  const basePrompt = typeof event.systemPrompt === "string" ? event.systemPrompt : "";
  if (basePrompt.includes(block)) {
    return undefined;
  }
  return {
    systemPrompt: basePrompt.length > 0 ? `${basePrompt}\n\n${block}` : block,
  };
}

export default function jfoxRulesExtension(pi: ExtensionAPI): void {
  // Single startup read cached in closure: zero disk I/O during agent turns.
  const staticRules = loadStaticRules();
  pi.on("before_agent_start", (event) => {
    try {
      return applyStaticRules(
        event as unknown as BeforeAgentStartLikeEvent,
        staticRules,
        process.env,
      );
    } catch {
      return undefined;
    }
  });
}
