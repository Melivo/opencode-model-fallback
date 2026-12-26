# Purpose

- Own the plugin runtime and the native OpenCode v2 server implementation.

## Ownership

- Keep runtime behavior in the domain modules under `config`, `detection`, `resolution`, `state`, `replay`, `display`, `logging`, and `tools`.
- Keep `v2.ts` as the native v2 server entry point; repository-level packaging and release policy stay at the root.

## Local Contracts

- Preserve the separation between global model health and per-session fallback state.
- Preserve the fallback and replay boundaries; changes to public configuration belong with schema and migration handling.
- The native v2 server accepts `options.config` or `options.configPath`; without either it uses an empty chain map and never switches models. V2 chains name explicit subagent IDs only. Configured builtin `general` receives only `chain[0].model` through `ctx.agent.transform` when its effective mode is `subagent`; all other definition fields remain native.

- `detection/provider-error.ts` normalizes native retry errors using bounded JSON
  parsing of `response.body` and explicit `error`/`message` envelopes. Structured
  `claude_session_limit` takes precedence, then recognized HTTP statuses, then
  text such as Claude's hours- and weekly-limit messages. Generic
  `provider.internal`/`server_error` alone is not quota. Retry state and
  child-only switching stay in `v2.ts`.
- `v2.ts` checks model availability in the `prompt` hook because the runner
  selects and rejects an unavailable session model before
  `experimental.model.resolve` runs. It switches to the first available chain
  step before the request is built; `model.resolve` also handles unavailable
  variants.

## Work Guidance

## Verification

- Run `bun test`, `bun run typecheck`, and `bun run build` for runtime changes.

## Child DOX Index

- No child DOX guides.
