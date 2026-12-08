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
