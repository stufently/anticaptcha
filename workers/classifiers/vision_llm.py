#!/usr/bin/env python3
"""
Vision LLM classifier for CAPTCHA images.

A chain of CLI backends (qwen on the Alibaba Token Plan, Claude Code, Codex),
tried in the order of ANTICAPTCHA_VISION_BACKENDS; see vision_backends.py and
docs/specs/2026-11-24-vision-backends.md.
"""
import asyncio
import base64
import json
import os
import shutil
import signal
import tempfile
import uuid
from pathlib import Path
from typing import List, Dict, Any
import subprocess

from workers.classifiers.vision_backends import (
    DRAGS_MAX,
    DRAGS_SCHEMA,
    GRID_TILES,
    POINTS_MAX,
    POINTS_SCHEMA,
    SHAPE_ARROWS_SCHEMA,
    TEXT_SCHEMA,
    TILE_SCHEMA,
    backend_available,
    claude_command,
    claude_input,
    neutralize_instruction,
    codex_command,
    codex_schema,
    parse_backend_list,
    parse_claude_output,
    parse_codex_output,
    parse_drags,
    parse_indices,
    parse_points,
    parse_shape_arrows,
    parse_text,
    run_cli,
    strict_json,
)

# Try to import Qwen Code SDK
try:
    from qwen_code_sdk import query, is_sdk_result_message
    HAS_QWEN_SDK = True
except ImportError:
    HAS_QWEN_SDK = False
    print("⚠️ qwen_code_sdk not installed. Install with: pip install qwen-code-sdk")


# The analysed image (and the instruction that comes with it) is content from a
# page the attacker controls, so it must reach the model as data only. `qwen`
# registers a handful of tools even in headless mode, and `tool_call` is a door
# to everything else (agent, web_fetch, cron_*), so the deferred tools are
# excluded by name too. With --core-tools structured_output plus this list the
# request carries exactly one tool: the JSON-schema answer.
EXCLUDED_TOOLS = [
    "skill",
    "tool_call",
    "tool_search",
    "agent",
    "get_goal",
    "update_goal",
    "report_findings",
    "enter_worktree",
    "exit_worktree",
    "record_artifact",
    "list_agents",
    "send_message",
    "task_stop",
]


# Seconds to wait for a killed qwen CLI to be reaped. `Process.wait()` also
# waits for the stdout/stderr pipes to close, so a grandchild that inherited
# them could otherwise hang the worker forever after `kill()`.
_REAP_TIMEOUT = 5.0

# Env name the qwen settings.json reads the Token Plan key from (envKey).
QWEN_KEY_ENV = "BAILIAN_TOKEN_PLAN_API_KEY"

# Token Plan models answer in plain text unless told to use the schema tool,
# and the CLI then ends with error_during_execution (checked on qwen3.7-plus).
QWEN_TOOL_HINT = "Submit the answer by calling the structured_output tool; do not answer in plain text."

EXAMPLE_HINT = (
    "\n- Above the grid, in a strip separated by a red line, is the EXAMPLE picture the "
    "task refers to. It is not a tile and has no number: compare the tiles with it. "
    "The tiles are only the 3x3 grid below the red line"
)

POINTS_PROMPT = (
    "The image is a screenshot of a CAPTCHA challenge; its header shows the task. "
    "Task: {instruction}\n"
    "Find the object(s) the task asks to click. Answer with one point at the centre of "
    "each such object: exactly as many points as the task asks for, never more than "
    "{max_points}. Coordinates are on a 0..1000 scale of the whole image: x from the "
    "left edge, y from the top edge. Put the points into the \"points\" array. "
    "Do NOT include explanations."
)

SHAPE_ARROWS_PROMPT = (
    "The image is a screenshot of a CAPTCHA challenge. Below the header with the task "
    "text the field holds one star-shaped figure and several arrowheads. Answer with "
    "the centre of the star in \"shape\" and the centres of ALL arrowheads in "
    "\"arrows\". Coordinates are on a 0..1000 scale of the whole image: x from the "
    "left edge, y from the top edge. Do NOT include explanations."
)

DRAGS_PROMPT = (
    "The image is a screenshot of a CAPTCHA challenge; its header shows the task. "
    "Task: {instruction}\n"
    "The task is answered by dragging pieces with the mouse. For each piece that has "
    "to be moved give \"from\": the centre of that piece, and \"to\": the centre of "
    "the place it must be dropped on. Exactly as many drags as the task asks for, "
    "never more than {max_drags}. Coordinates are on a 0..1000 scale of the whole "
    "image: x from the left edge, y from the top edge. Put the drags into the "
    "\"drags\" array. Do NOT include explanations."
)

TEXT_PROMPT = "Transcribe the Russian (Cyrillic) words in the CAPTCHA image exactly, letter by letter, in reading order along the curved baseline. Do not translate, do not autocorrect, keep original case, separate words with single spaces. Put only the transcription into the text field."


class VisionLLMDisabledError(RuntimeError):
    """Recognition is unavailable because the classifier has no API key."""


class VisionLLMNoAnswerError(RuntimeError):
    """The CLI ran but answered nothing usable.

    Not the same as an answer of "no tiles match": a caller that stops on an
    empty list would end a challenge round on a model hiccup.
    """


async def _reap(process) -> None:
    """Kill the qwen CLI with its whole process group, then reap it, bounded."""
    pid = getattr(process, "pid", None)
    # Kill the group also when asyncio has already reaped the leader: the CLI
    # exits before the descendant that inherited its stdout/stderr, and that
    # descendant is precisely what has to die. The leader's PID is the group
    # ID, and Linux does not hand a PID to a new process while any process
    # still uses it as PGID/SID, so while the group holds a process the number
    # is ours. Once the group is empty and reaped the number is free again:
    # usually `killpg` then raises ProcessLookupError (caught below), but if
    # PID allocation wrapped past `pid_max` in that gap and a new group leader
    # got the number, SIGKILL would hit that group. Tiny window, but not zero.
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        process.kill()
    except (ProcessLookupError, PermissionError):
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=_REAP_TIMEOUT)
    except asyncio.TimeoutError:
        print(f"⚠️ qwen process not reaped within {_REAP_TIMEOUT}s", flush=True)


def _answer_summary(result) -> str:
    """Safe log line for a model answer: the tile count only, never its text.

    The answer (and any reasoning the model puts next to it) is shaped by an
    attacker-controlled image, so it stays out of the log.
    """
    indices = result.get("indices") if isinstance(result, dict) else None
    if isinstance(indices, list):
        return f"{len(indices)} tile(s) selected"
    points = result.get("points", result.get("arrows")) if isinstance(result, dict) else None
    if isinstance(points, list):
        return f"{len(points)} point(s)"
    drags = result.get("drags") if isinstance(result, dict) else None
    if isinstance(drags, list):
        return f"{len(drags)} drag(s)"
    return "no tile list"


class VisionLLMClassifier:
    """CAPTCHA vision classifier: a chain of CLI backends tried in order.

    Backends (see `vision_backends.KNOWN_BACKENDS`): `qwen` on the Alibaba Token
    Plan, `claude` (Claude Code headless), `codex` (`codex exec`). The order is
    `ANTICAPTCHA_VISION_BACKENDS`; a backend whose CLI or credential is missing
    is skipped. When all of them fail the last error propagates and the caller
    falls back to its local classifier.
    """

    # Class-level default as well: callers that build the classifier without
    # __init__ (object.__new__) must get the same qwen command as before.
    max_tool_calls = 5

    def __init__(self):
        from app.config import settings

        self.temp_dir = Path(tempfile.mkdtemp(prefix="captcha_vision_"))
        self.vision_model = settings.vision_model
        self.claude_model = settings.claude_vision_model
        self.codex_model = settings.codex_vision_model
        self.timeout = settings.vision_timeout
        # qwen CLI tool-call budget; hCaptcha raises it (see HcaptchaSolver.setup)
        self.max_tool_calls = 5
        self.api_key = settings.bailian_api_key or os.environ.get("BAILIAN_TOKEN_PLAN_API_KEY")

        configured = parse_backend_list(settings.vision_backends)
        self.backend_names = [name for name in configured if backend_available(name, self.api_key)]
        skipped = [name for name in configured if name not in self.backend_names]
        self.enabled = bool(self.backend_names)
        if self.enabled:
            print(f"✅ Vision LLM enabled: backends={','.join(self.backend_names)}"
                  + (f" (unavailable: {','.join(skipped)})" if skipped else ""))
        else:
            print(f"⚠️ Vision LLM disabled: no available backend among [{','.join(configured)}]")
            print("   Hybrid classifier will use YOLO only")

    async def classify_tiles(
        self,
        image_bytes: bytes,
        instruction: str,
        grid_size: str = "3x3",
        example: bool = False,
    ) -> List[int]:
        """Tile indices to click, e.g. [0, 3, 6] for "Select all bicycles".

        `example`: the image carries the task's example picture in a strip
        above a red line, and the grid below it (hCaptcha "... as the example").
        """
        if not self.enabled:
            raise VisionLLMDisabledError("Vision LLM is disabled (no API key)")
        tiles = GRID_TILES.get(grid_size, GRID_TILES["3x3"])
        image_path = self.temp_dir / f"captcha_{uuid.uuid4().hex[:8]}.png"
        try:
            image_path.write_bytes(image_bytes)
            prompt = self._build_prompt(neutralize_instruction(instruction), grid_size, example)
            return await self._ask(image_path, prompt, TILE_SCHEMA,
                                   lambda response: self._parse_response(response, tiles))
        finally:
            # Картинка и инструкция пришли со страницы, которую контролирует
            # атакующий: не оставлять их на диске ни при успехе, ни при
            # падении/таймауте (иначе /tmp воркера копится чужим контентом).
            image_path.unlink(missing_ok=True)

    async def read_text(self, image_bytes: bytes) -> str:
        """Transcribe a text challenge without logging the model's answer."""
        if not self.enabled:
            raise VisionLLMDisabledError("Vision LLM is disabled (no API key)")
        image_path = self.temp_dir / f"captcha_{uuid.uuid4().hex[:8]}.png"
        try:
            image_path.write_bytes(image_bytes)
            text = await self._ask(image_path, TEXT_PROMPT, TEXT_SCHEMA, parse_text)
            print(f"Vision LLM: read {len(text)} text chars")
            return text
        finally:
            image_path.unlink(missing_ok=True)

    async def locate_points(self, image_bytes: bytes, instruction: str,
                            max_points: int = 1) -> List[tuple]:
        """Centres of the objects the task names, (x, y) on a 0..1000 scale."""
        if not self.enabled:
            raise VisionLLMDisabledError("Vision LLM is disabled (no API key)")
        max_points = max(1, min(int(max_points), POINTS_MAX))
        image_path = self.temp_dir / f"captcha_{uuid.uuid4().hex[:8]}.png"
        try:
            image_path.write_bytes(image_bytes)
            prompt = POINTS_PROMPT.format(
                instruction=neutralize_instruction(instruction), max_points=max_points
            )
            points = await self._ask(image_path, prompt, POINTS_SCHEMA,
                                     lambda response: parse_points(response, max_points))
            print(f"Vision LLM: located {len(points)} point(s)")
            return points
        finally:
            image_path.unlink(missing_ok=True)

    async def locate_shape_and_arrows(self, image_bytes: bytes) -> tuple:
        """(star centre, [arrowhead centres]), all on a 0..1000 scale."""
        if not self.enabled:
            raise VisionLLMDisabledError("Vision LLM is disabled (no API key)")
        image_path = self.temp_dir / f"captcha_{uuid.uuid4().hex[:8]}.png"
        try:
            image_path.write_bytes(image_bytes)
            shape, arrows = await self._ask(image_path, SHAPE_ARROWS_PROMPT,
                                            SHAPE_ARROWS_SCHEMA, parse_shape_arrows)
            print(f"Vision LLM: located a shape and {len(arrows)} arrow(s)")
            return shape, arrows
        finally:
            image_path.unlink(missing_ok=True)

    async def locate_drags(self, image_bytes: bytes, instruction: str,
                           max_drags: int = 1) -> List[tuple]:
        """[(from, to)] for the drags the task asks for, points on a 0..1000 scale."""
        if not self.enabled:
            raise VisionLLMDisabledError("Vision LLM is disabled (no API key)")
        max_drags = max(1, min(int(max_drags), DRAGS_MAX))
        image_path = self.temp_dir / f"captcha_{uuid.uuid4().hex[:8]}.png"
        try:
            image_path.write_bytes(image_bytes)
            prompt = DRAGS_PROMPT.format(
                instruction=neutralize_instruction(instruction), max_drags=max_drags
            )
            drags = await self._ask(image_path, prompt, DRAGS_SCHEMA,
                                    lambda response: parse_drags(response, max_drags))
            print(f"Vision LLM: located {len(drags)} drag(s)")
            return drags
        finally:
            image_path.unlink(missing_ok=True)

    async def _ask(self, image_path: Path, prompt: str, schema: dict, parse):
        """Backends in order; the first answer that passes `parse` wins."""
        if not self.backend_names:
            raise VisionLLMDisabledError("Vision LLM is disabled (no API key)")
        last_error = None
        for name in self.backend_names:
            call = getattr(self, f"_call_{name}_cli")
            try:
                raw = await call(image_path, prompt, schema)
                # Silence is a plumbing failure, not an answer. A backend that
                # aborted with nothing on stdout (measured: `--max-tool-calls 0`
                # -> exit 55, empty stdout) must not reach `parse`, where an empty
                # string would read as "no tiles match" and the solver would click
                # nothing instead of asking again.
                if not isinstance(raw, str) or not raw.strip():
                    raise VisionLLMNoAnswerError(f"vision backend {name} answered nothing")
                result = parse(raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # type only: the message may quote the attacker-shaped answer
                print(f"⚠️ vision backend {name} failed: {type(exc).__name__}", flush=True)
                last_error = exc
                continue
            print(f"Vision LLM: answer from {name}")
            return result
        raise last_error

    def _build_prompt(self, instruction: str, grid_size: str, example: bool = False) -> str:
        """Создает prompt для vision model"""

        grid_info = {
            "3x3": "tiles numbered 0-8 (3x3 grid, left-to-right, top-to-bottom)",
            "4x4": "tiles numbered 0-15 (4x4 grid)",
            "2x3": "tiles numbered 0-5 (2x3 grid)"
        }

        prompt = f"""You are a CAPTCHA classification assistant.

Analyze this CAPTCHA image and identify which tiles contain the requested object.

Instructions:
- The image is divided into {grid_info.get(grid_size, grid_info['3x3'])}{EXAMPLE_HINT if example else ""}
- Task: {instruction}
- Answer with the tile indices to click in the "indices" array
- Example: [0, 3, 6] means click tiles 0, 3, and 6
- If no tiles match, answer with an empty array
- Do NOT include explanations"""

        return prompt

    async def _call_claude_cli(self, image_path: Path, prompt: str, schema=None) -> str:
        """Claude Code headless: the image as a content block, no tools, private config dir."""
        config_dir = self.temp_dir / f"claude_{uuid.uuid4().hex}"
        config_dir.mkdir(mode=0o700)
        try:
            env = dict(os.environ, CLAUDE_CONFIG_DIR=str(config_dir))
            rc, output = await run_cli(
                claude_command(schema or TILE_SCHEMA, self.claude_model),
                stdin=claude_input(image_path.read_bytes(), "The attached image is a CAPTCHA. " + prompt),
                timeout=self.timeout, cwd=str(config_dir), env=env,
            )
            return parse_claude_output(output, rc)
        finally:
            shutil.rmtree(config_dir, ignore_errors=True)

    async def _call_codex_cli(self, image_path: Path, prompt: str, schema=None) -> str:
        """`codex exec` with the image attached, read-only sandbox, tool features off."""
        workdir = self.temp_dir / f"codex_{uuid.uuid4().hex}"
        workdir.mkdir(mode=0o700)
        try:
            schema_file = workdir / "schema.json"
            schema_file.write_text(json.dumps(codex_schema(schema or TILE_SCHEMA)), encoding="utf-8")
            rc, output = await run_cli(
                codex_command(str(workdir), str(image_path), str(schema_file), self.codex_model),
                stdin=("The attached image is a CAPTCHA. " + prompt).encode("utf-8"),
                timeout=self.timeout, cwd=str(workdir),
            )
            return parse_codex_output(output, rc)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    async def _call_qwen_cli(self, image_path: Path, prompt: str, schema=None) -> str:
        """
        qwen CLI (Alibaba Token Plan) с --json-schema для структурированного вывода.

        Картинка уходит в запрос как вложение (@путь + --include-directories),
        инструментов у модели нет: содержимое страницы считается враждебным.
        Возвращает JSON ответа или "{}", если строгого JSON в выводе нет.
        """
        schema = schema if schema is not None else TILE_SCHEMA
        schema_file = self.temp_dir / f"schema_{uuid.uuid4().hex}.json"
        try:
            with open(schema_file, "w") as f:
                json.dump(schema, f)

            # Команда-песочница (порядок аргументов проверен на CLI 0.27.1 —
            # по отдельности эти флаги оставляют модели лишние инструменты):
            # @путь + --include-directories кладут картинку в первый запрос
            # как вложение, --approval-mode plan запрещает модели любое действие
            # сверх ответа, --core-tools structured_output оставляет ровно один
            # инструмент (ответ по схеме), --exclude-tools снимает остальные,
            # включая tool_call, через который достижимы agent, web_fetch и cron_*.
            # --max-tool-calls = 5, не 0: сам ответ по схеме и есть вызов
            # structured_output, и с нулевым бюджетом CLI рвёт ран с exit 55 и
            # ПУСТЫМ stdout. Замер 26.11 на qwen3.8-flash: модель делает 1-3 вызова
            # (tool_call + structured_output), с бюджетом 1 CLI рвёт ран на
            # "observed 2", с 2 — на "observed 3"; 3 и 5 отвечают. 5 — с запасом
            # на вариативность, но всё ещё потолок для зацикливания.
            absolute_image_path = str(image_path.resolve())

            cmd = [
                "qwen",
                "-m", self.vision_model,  # Use configured vision model
                f"Analyze the CAPTCHA image at @{absolute_image_path}. {prompt}\n{QWEN_TOOL_HINT}",
                "--include-directories", str(self.temp_dir),
                "--json-schema", f"@{schema_file}",
                "--output-format", "json",
                "--approval-mode", "plan",
                "--max-tool-calls", str(self.max_tool_calls),
                "--core-tools", "structured_output",
                "--exclude-tools", *EXCLUDED_TOOLS,
                "--max-wall-time", "150s"  # Замер 26.11: 60s не хватает на живую сетку
            ]

            print(f"🔍 Calling qwen with model={self.vision_model}, image: {image_path}")

            # The key may come as ANTICAPTCHA_BAILIAN_API_KEY: hand it to the
            # CLI under the name its settings.json reads (envKey).
            env = None
            if getattr(self, "api_key", None) and os.environ.get(QWEN_KEY_ENV) != self.api_key:
                env = dict(os.environ, **{QWEN_KEY_ENV: self.api_key})

            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                env=env,
            )

            # Both handlers kill the child's process group and reap it with a
            # bound: `kill()` alone leaves a zombie (timeout) or a live qwen
            # process holding the image (cancellation, which the outer
            # `except Exception` never sees).
            # Замер 26.11: флаг выше (150s) без этого плеча не работает — Python
            # убивал процесс раньше, чем CLI успевал ответить.
            timeout = getattr(self, "timeout", 180.0)  # default: 150s qwen + 30s buffer
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                print(f"❌ qwen process timed out after {timeout} seconds")
                await _reap(process)
                raise RuntimeError("Vision LLM classification timed out")
            except asyncio.CancelledError:
                await _reap(process)
                raise

            output = stdout.decode().strip()
            print(f"📥 Received output from qwen ({len(output)} bytes, exit code: {process.returncode})")

            # The output is a JSON array of events or JSONL. qwen may exit with
            # 1 next to a usable answer, so the exit code alone decides nothing.
            last_assistant_text = None
            try:
                if output.startswith('['):
                    events = json.loads(output)
                else:
                    events = [json.loads(line) for line in output.split('\n') if line.strip()]
            except json.JSONDecodeError as e:
                print(f"⚠️ Failed to parse qwen output as JSON: {e.msg}")
                return "{}"

            for data in events:
                if not isinstance(data, dict):
                    continue
                if data.get('type') == 'result' and isinstance(data.get('structured_result'), (dict, list)):
                    result = data['structured_result']
                    if 'text' in schema.get('properties', {}):
                        text = result.get('text') if isinstance(result, dict) else None
                        print(f"✅ qwen response (structured): {len(text) if isinstance(text, str) else 0} text chars")
                    else:
                        print(f"✅ qwen response (structured): {_answer_summary(result)}")
                    return json.dumps(result)
                if data.get('type') == 'assistant' and isinstance(data.get('message'), dict):
                    content = data['message'].get('content')
                    for item in content if isinstance(content, list) else []:
                        if isinstance(item, dict) and item.get('type') == 'text':
                            last_assistant_text = item.get('text', '')
                            print(f"   Found assistant text ({len(last_assistant_text)} chars)")

            # No structured result: only an answer that is JSON as a whole
            # counts. Numbers fished out of prose would be a guess.
            parsed = strict_json(last_assistant_text)
            if isinstance(parsed, (dict, list)):
                print(f"⚠️ qwen answered in text: strict JSON ({_answer_summary(parsed)})")
                return json.dumps(parsed)
            print(f"⚠️ No structured_result found in output "
                  f"(last assistant text: {len(last_assistant_text or '')} chars)")
            # Prose we could not read tiles out of is still an answer: it means
            # "no matching tiles" -> "{}" (pinned by
            # tests/test_fix121.py::test_unparsable_answer_not_logged). Nothing at
            # all is not an answer: the empty string is how a budget abort (exit
            # 55, empty stdout) reaches `_ask`, which turns it into a failure.
            if (last_assistant_text or "").strip():
                return "{}"
            return ""

        except FileNotFoundError as e:
            print(f"❌ qwen command not found: {e}")
            raise RuntimeError("qwen CLI not installed - cannot classify CAPTCHA")
        except Exception as e:
            print(f"❌ qwen call failed: {type(e).__name__}")
            raise RuntimeError(f"Vision LLM classification failed: {type(e).__name__}")
        finally:
            schema_file.unlink(missing_ok=True)

    async def _fallback_classify(self, image_path: Path, prompt: str) -> str:
        """
        Fallback метод если qw2 CLI недоступен

        Выбрасывает исключение вместо возврата пустого списка
        (Codex's finding #2 - empty list is indistinguishable from success)
        """
        print(f"⚠️ qw2 CLI not available")
        print(f"   Image: {image_path}")
        print(f"   Prompt: {prompt[:100]}...")

        # Raise exception instead of returning empty list
        raise RuntimeError("qwen CLI not available - cannot classify CAPTCHA")

    def _parse_response(self, response: str, tiles: int = 16) -> List[int]:
        """Strict: an in-range integer list or ValueError (the next backend tries)."""
        return parse_indices(response, tiles)

    def cleanup(self):
        """Удаляет временные файлы"""
        import shutil
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir)


# Alternative: Simple direct call approach
async def classify_with_qwen_simple(image_path: str, instruction: str) -> List[int]:
    """
    Простой способ классификации через внешний вызов

    Usage:
        indices = await classify_with_qwen_simple("captcha.png", "Select all bicycles")
        # Returns: [0, 3, 6]
    """
    # This would integrate with the actual qw2 tool
    # For now, using placeholder logic

    print(f"🤖 Classifying with qw2: {instruction}")
    print(f"   Image: {image_path}")

    # TODO: Actual qw2 integration
    # For testing, return placeholder
    return [0, 1, 2]


if __name__ == "__main__":
    # Test the classifier
    async def test():
        classifier = VisionLLMClassifier()

        # Test with a sample image
        test_image = b"fake_image_data"

        result = await classifier.classify_tiles(
            test_image,
            "Select all bicycles",
            "3x3"
        )

        print(f"Result: {result}")

        classifier.cleanup()

    asyncio.run(test())
