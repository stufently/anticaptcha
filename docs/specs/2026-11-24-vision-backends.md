# Vision backends: Token Plan qwen, Claude Code, Codex

Date: 2026-11-24. Replaces the Coding Plan route of the vision classifier.

## Goal

`workers/classifiers/vision_llm.py` (`VisionLLMClassifier`) talked to one model
through one CLI: `qwen` on the Alibaba Coding Plan (`kimi-k2.5`). It becomes a
chain of backends tried in order; when every backend fails or none is
available the callers keep their existing local fallback (YOLO for tiles, a
clear error for SmartCaptcha text).

| Backend | CLI | Credential | In the image |
|---|---|---|---|
| `qwen` | `qwen` 0.27.1 | `BAILIAN_TOKEN_PLAN_API_KEY` (or `ANTICAPTCHA_BAILIAN_API_KEY`) | yes |
| `claude` | `claude -p` | `CLAUDE_CODE_OAUTH_TOKEN` | no |
| `codex` | `codex exec` | `auth.json` in `$CODEX_HOME` (default `~/.codex`) | no |
| GPT-vision (ChatGPT web gateway) | — | — | not implemented, see below |

A backend (qwen included) is *available* when its CLI is on `PATH` and its credential is
present; unavailable ones are skipped silently at start-up (one log line).

## Selection

- `ANTICAPTCHA_VISION_BACKENDS` — comma-separated order, default
  `qwen,claude,codex`. Unknown or repeated names fail settings validation (a
  typo must not silently drop a backend). Empty value = vision disabled.
- `ANTICAPTCHA_VISION_MODEL` — qwen model, default `qwen3.7-plus` (Token Plan,
  image modality; `qwen3.8-max` is declared too).
- `ANTICAPTCHA_CLAUDE_VISION_MODEL` — default `sonnet`.
- `ANTICAPTCHA_CODEX_VISION_MODEL` — default empty (CLI default model).
- `ANTICAPTCHA_VISION_TIMEOUT` — per-backend Python timeout, default 90 s
  (qwen also keeps its own `--max-wall-time 60s` inside).
- Claude and codex answers count only with exit code 0; qwen may exit 1 next
  to a valid answer, so for it the answer itself decides.
- The page instruction gets every `@` replaced: qwen turns `@path` anywhere in
  the prompt into a file attachment.

Order of a call: backend 1 → its answer is validated → on any exception or an
invalid answer the next backend is tried → if all fail, the last error is
raised. Cancellation is never swallowed and kills the running CLI group.

## Strict answers

An answer is accepted only as JSON matching the schema:

- tiles: `{"indices": [int, ...]}` (or a bare JSON array), every index an
  integer (not bool, not a digit string) inside the grid (`3x3` → 0..8,
  `4x4` → 0..15, `2x3` → 0..5). `[]` is a valid "nothing matches".
- text: `{"text": "<non-empty string, at most 80 chars>"}`.

Prose, a number list fished out of prose, an index out of range, a wrong type
— the answer is refused and the next backend gets the image. Model text never
reaches the log (only counts and backend names).

## Sandboxes (the image comes from a page the attacker controls)

- qwen: unchanged sandbox (`--approval-mode plan`, `--max-tool-calls 0`,
  `--core-tools structured_output`, `--exclude-tools …`). The prompt now asks
  explicitly to call the `structured_output` tool: Token Plan models otherwise
  answer in plain text and the CLI reports `error_during_execution`.
- claude: image goes in as a base64 content block over
  `--input-format stream-json`; `--tools ""` (no built-in tools),
  `--strict-mcp-config` without configs (no MCP), `--disable-slash-commands`,
  `--no-session-persistence`, `--json-schema`; `CLAUDE_CONFIG_DIR` points at a
  private empty directory so no user settings, hooks, plugins, `CLAUDE.md` or
  stored login are loaded. The answer is refused unless the `init` event lists
  exactly the `StructuredOutput` tool and no MCP servers.
  No `--dangerously-skip-permissions`, no `--bare` (it ignores OAuth).
- codex: `--sandbox read-only`, `--ephemeral`, `--ignore-user-config`,
  `--ignore-rules`, `-C <empty dir>`, `web_search="disabled"` and
  `--disable` of every tool feature (`shell_tool`, `view_image`, `apps`, `plugins`,
  `browser_use`, `computer_use`, `image_generation`, `multi_agent`, `goals`,
  `hooks`, `sleep_tool`, `skill_search`, `tool_suggest`, `in_app_browser`).
  `read-only` alone is not enough: with the shell tool on, the model read a
  local file on request, and `view_image` opened a local image by path without
  any item in the event stream (both checked live). The answer is refused if any item other than
  `agent_message`/`reasoning`/`error` shows up in the event stream.

## GPT-vision

There is no OpenAI API key. The ChatGPT web gateway (`/v1/chat/completions`)
flattens message content to text and drops `image_url` parts, so an image
cannot reach the model through it today. Needed: image parts in the chat
endpoint uploaded as composer attachments (the edit path already uploads
files). Until then there is no `chatgpt` backend name.

## Acceptance criteria

Commands run in the image, without network (see AGENTS.md):
`D='docker run --rm -u "$(id -u):$(id -g)" --network none -e HOME=/tmp -v $PWD:/app -w /app ghcr.io/stufently/anticaptcha:1.3.6'`.

- AC-001 Full suite green: `$D python -m pytest tests -q -p no:cacheprovider`.
- AC-002 Backend chain, fallback, strict parsing, sandboxes:
  `$D python -m pytest tests/test_vision_backends.py -q -p no:cacheprovider`.
- AC-003 No Coding Plan left: `! grep -rn "coding-intl\|CODING_PLAN\|kimi" config chart app workers docker-compose.yml`.
- AC-004 qwen settings point at Token Plan with an image model:
  `jq -e '.modelProviders.openai | all(.envKey=="BAILIAN_TOKEN_PLAN_API_KEY" and .generationConfig.modalities.image)' config/qwen/settings.json`.
- AC-005 Unknown backend name is a settings error:
  `$D sh -c 'ANTICAPTCHA_VISION_BACKENDS=qwen,gpt python -c "import app.config"'` exits non-zero.
