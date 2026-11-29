import { createHash } from "node:crypto";
import { appendFileSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

const weekly = "You've hit your weekly limit · resets Dec 2, 3pm (Europe/Berlin)";
const mark = (kind, data = {}) =>
  appendFileSync(process.env.FIXTURE_SDK_EVENTS, `${JSON.stringify({ kind, ...data })}\n`);

// Executed as the launcher and imported separately by the exact host consumer.
// Only the upstream SDK is replaced; the Claude stream converter and retry
// engine remain the installed host's own modules.
if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const sdk = pathToFileURL(process.env.FIXTURE_SDK).href;
  const consumer = pathToFileURL(process.env.FIXTURE_CONSUMER).href;
  registerHooks({
    resolve(specifier, context, next) {
      const target = next(specifier, context);
      if (target.url !== sdk) return target;
      if (context.parentURL !== consumer) throw Error("Unexpected SDK consumer");
      mark("native-sdk-import");
      return { url: `${import.meta.url}?fixture=sdk`, shortCircuit: true };
    },
    load(url, context, next) {
      const result = next(url, context);
      if (url.startsWith("file:") && fileURLToPath(url) === process.env.FIXTURE_SUBJECT) {
        mark("loaded-plugin", {
          url,
          sha256: createHash("sha256")
            .update(result.source ?? readFileSync(fileURLToPath(url)))
            .digest("hex"),
        });
      }
      return result;
    },
  });
  process.argv[1] = process.env.FIXTURE_SERVE;
  await import(pathToFileURL(process.argv[1]).href);
}

export function query({ prompt, options }) {
  mark(options.model ? "sdk-query-model" : "sdk-probe");
  const initializationResult = async () => ({
    claude_code_version: "2.1.248",
    account: { tokenSource: "oauth" },
    models: [
      {
        value: "opus",
        displayName: "Fixture Claude",
        supportedEffortLevels: ["low"],
        contextWindow: 200000,
      },
    ],
  });
  return {
    initializationResult,
    close() {},
    async interrupt() {},
    async setModel() {},
    async applyFlagSettings() {},
    async *[Symbol.asyncIterator]() {
      for await (const input of prompt) {
        if (options.model !== "opus" || input.type !== "user")
          throw Error("Unexpected Claude fixture input");
        mark("limit", {
          model: options.model,
          effort: options.effort,
          limit: process.env.FIXTURE_LIMIT,
        });
        yield {
          type: "rate_limit_event",
          rate_limit_info: { status: "rejected", rateLimitType: "seven_day", resetsAt: 1796220000 },
        };
        yield {
          type: "assistant",
          parent_tool_use_id: null,
          error: "rate_limit",
          message: { content: [] },
        };
        const text =
          process.env.FIXTURE_LIMIT === "hour" ? weekly.replace("weekly", "5-hour") : weekly;
        yield {
          type: "result",
          subtype: "success",
          is_error: true,
          api_error_status: 429,
          result: text,
          num_turns: 1,
        };
      }
    },
  };
}
