# Recorded harness event streams

The replay tests feed these lines through each adapter's parser and the shared runner.
They were recorded by running the real command line against a scripted model on loopback, so no account, login or real model was involved.
Session ids and paths are replaced.

| Stream | Command line | How it was made |
| --- | --- | --- |
| `dsh/tool_call_and_answer.jsonl` | dsh 0.2.1-rc.5, `--json` | A trial through Garden's trial API and model gateway: one Garden tool call, then an answer. |
| `dsh/gateway_502.jsonl` | dsh 0.2.1-rc.5, `--json` | The scripted upstream answered 503, which Garden's model gateway turns into 502. |
| `claude/tool_call_and_answer.jsonl` | Claude Code 2.1.339, `--output-format=stream-json` | A sandboxed trial against a scripted Messages API: one Garden tool call, then an answer. |
| `claude/login_refused.jsonl` | Claude Code 2.1.339 | A question with no tools; the scripted API answered 401. |
| `claude/rate_limited.jsonl` | Claude Code 2.1.339 | The same, answered 429 until the command line gave up. |
| `claude/credit_exhausted.jsonl` | Claude Code 2.1.339 | The same, answered 400 with a low credit balance message. |
| `codex/tool_call_and_answer.jsonl` | Codex 0.172.0, `exec --json` | A sandboxed trial against a scripted Responses API: one Garden tool call, then an answer. |
| `codex/login_refused.jsonl` | Codex 0.172.0 | A question with no tools; the scripted API answered 401. |
| `codex/rate_limited.jsonl` | Codex 0.172.0 | The same, answered 429. |
| `codex/usage_limit.jsonl` | Codex 0.172.0 | The same, answered 429 with `usage_limit_reached`. |
| `codex/outage.jsonl` | Codex 0.172.0 | The same, answered 503. |
| `agy/tool_call_and_answer.jsonl` | agy 1.5.26, `--output-format=stream-json` | A sandboxed trial against a scripted Gemini API: one Garden tool call, then an answer. |
| `agy/login_refused.jsonl` | agy 1.5.26 | A question with no tools; the scripted API refused the key. |
| `agy/rate_limited.jsonl` | agy 1.5.26 | The same, answered 429. |
| `agy/daily_quota.jsonl` | agy 1.5.26 | The same, answered 429 with a daily quota message. |
| `agy/outage.jsonl` | agy 1.5.26 | The same, answered 503. |
| `agy/unknown_model.jsonl` | agy 1.5.26 | A model name the command line does not know. |
| `opencode/tool_call_and_answer.jsonl` | opencode 2.0.32, `run --format=json` through `opencode_turn.py` | A sandboxed trial against a scripted chat completions API: one Garden tool call, then an answer. |
| `opencode/login_refused.jsonl` | opencode 2.0.32 | A question with no tools; the scripted API refused the key. |
| `opencode/rate_limited.jsonl` | opencode 2.0.32 | The same, answered 429 until OpenCode gave up. |
| `opencode/long_wait.jsonl` | opencode 2.0.32 | The same, answered 429 with a one-hour `Retry-After`; the helper ended it. |
| `opencode/insufficient_quota.jsonl` | opencode 2.0.32 | The same, answered `insufficient_quota`. |
| `opencode/outage.jsonl` | opencode 2.0.32 | The same, answered 503. Its error type was renamed to `provider.server-error` when scrubbed. |
| `opencode/unknown_model.jsonl` | opencode 2.0.32 | A model the provider does not have. |
| `opencode/unknown_variant.jsonl` | opencode 2.0.32 | An effort the model does not have. |
| `opencode/tools_never_connected.jsonl` | `opencode_turn.py` with opencode 2.0.32 | An MCP server command that exits at once. |
