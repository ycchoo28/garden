# Recorded harness event streams

The replay tests feed these lines through each adapter's parser and the shared runner.
They were recorded by running the real command line against a scripted model on loopback, so no account, login or real model was involved.
Session ids and paths are replaced.

| Stream | Command line | How it was made |
| --- | --- | --- |
| `dsh/tool_call_and_answer.jsonl` | dsh 0.2.1-rc.5, `--json` | A trial through Garden's trial API and model gateway: one Garden tool call, then an answer. |
| `dsh/gateway_502.jsonl` | dsh 0.2.1-rc.5, `--json` | The scripted upstream answered 503, which Garden's model gateway turns into 502. |
