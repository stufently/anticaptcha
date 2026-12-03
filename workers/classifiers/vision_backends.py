"""Vision backends besides qwen (Claude Code, Codex) and strict answer checks.

The image is content from a page the attacker controls: every backend runs its
CLI without tools, and an answer is accepted only when it is exactly the JSON
the schema asks for. Model text never goes to the log.
"""
import asyncio
import base64
import json
import os
import re
import shutil
from pathlib import Path

KNOWN_BACKENDS = ("qwen", "claude", "codex")

GRID_TILES = {"3x3": 9, "4x4": 16, "2x3": 6}

TILE_SCHEMA = {
    "type": "object",
    "properties": {
        "indices": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0, "maximum": 15},
            "description": "Array of tile indices to click",
        }
    },
    "required": ["indices"],
}

TEXT_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string", "maxLength": 80}},
    "required": ["text"],
}

# A point on the screenshot, 0..1000 of its width (x) and height (y). Every
# nested object carries its own `required` and `additionalProperties`:
# `codex_schema()` adds the latter at the top level only, and codex's strict
# `--output-schema` wants it on every object.
POINT_ITEM = {
    "type": "object",
    "properties": {
        "x": {"type": "integer", "minimum": 0, "maximum": 1000},
        "y": {"type": "integer", "minimum": 0, "maximum": 1000},
    },
    "required": ["x", "y"],
    "additionalProperties": False,
}

POINTS_MAX = 6
ARROWS_MAX = 16

POINTS_SCHEMA = {
    "type": "object",
    "properties": {
        "points": {"type": "array", "items": POINT_ITEM, "maxItems": POINTS_MAX},
    },
    "required": ["points"],
}

SHAPE_ARROWS_SCHEMA = {
    "type": "object",
    "properties": {
        "shape": POINT_ITEM,
        "arrows": {"type": "array", "items": POINT_ITEM, "maxItems": ARROWS_MAX},
    },
    "required": ["shape", "arrows"],
}

DRAGS_MAX = 4

# One drag: the centre of the piece to move ("from") and of the place it goes ("to")
DRAG_ITEM = {
    "type": "object",
    "properties": {"from": POINT_ITEM, "to": POINT_ITEM},
    "required": ["from", "to"],
    "additionalProperties": False,
}

DRAGS_SCHEMA = {
    "type": "object",
    "properties": {
        "drags": {"type": "array", "items": DRAG_ITEM, "maxItems": DRAGS_MAX},
    },
    "required": ["drags"],
}

# `--sandbox read-only` alone still lets the shell tool read local files (checked
# on codex-cli 0.172.0: the model printed a file it was asked for), so every
# feature that hands the model a tool is switched off by name. `view_image`
# opens any local image by path and leaves no item in the event stream.
CODEX_DISABLED_FEATURES = (
    "shell_tool",
    "view_image",
    "apps",
    "plugins",
    "browser_use",
    "computer_use",
    "image_generation",
    "multi_agent",
    "goals",
    "hooks",
    "sleep_tool",
    "skill_search",
    "tool_suggest",
    "in_app_browser",
)

# Items a tool-free codex turn may produce; anything else means a tool ran.
CODEX_ALLOWED_ITEMS = {"agent_message", "reasoning", "error"}

CLAUDE_ONLY_TOOL = "StructuredOutput"

_FENCE = re.compile(r"\A```(?:json)?\s*\n?(.*?)\s*```\Z", re.DOTALL)


def parse_backend_list(value) -> list:
    """`"qwen, claude"` -> `["qwen", "claude"]`; unknown or repeated names raise."""
    if isinstance(value, (list, tuple)):
        names = [str(name).strip().lower() for name in value]
    else:
        names = [name.strip().lower() for name in str(value or "").split(",")]
    names = [name for name in names if name]
    unknown = sorted({name for name in names if name not in KNOWN_BACKENDS})
    if unknown:
        raise ValueError(
            f"unknown vision backend(s): {', '.join(unknown)}; known: {', '.join(KNOWN_BACKENDS)}"
        )
    if len(set(names)) != len(names):
        raise ValueError("vision backends must not repeat")
    return names


def neutralize_instruction(instruction) -> str:
    """Page text goes into the prompt: qwen expands `@path` anywhere in it into a
    file attachment, so no `@` may survive."""
    return str(instruction).replace("@", "(at)")


def strict_json(text):
    """The whole text as JSON (optionally one ```json fence around all of it), else None."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None


def parse_indices(response, tiles: int) -> list:
    """Tile indices from a JSON answer; anything but a clean in-range int list raises."""
    try:
        data = json.loads(response) if isinstance(response, str) else response
    except (json.JSONDecodeError, ValueError):
        raise ValueError("vision answer is not JSON") from None
    if isinstance(data, dict):
        data = data.get("indices")
    if not isinstance(data, list):
        raise ValueError("vision answer has no tile list")
    # bool is an int subclass, and a digit string is a guess about intent
    if not all(type(item) is int and 0 <= item < tiles for item in data):
        raise ValueError("vision answer has invalid tile indices")
    return sorted(set(data))


def _point(item) -> tuple:
    """(x, y) of one answer point; anything but two in-range ints raises."""
    if not isinstance(item, dict):
        raise ValueError("vision answer has an invalid point")
    x, y = item.get("x"), item.get("y")
    # bool is an int subclass, and a digit string is a guess about intent
    if not all(type(v) is int and 0 <= v <= 1000 for v in (x, y)):
        raise ValueError("vision answer has an invalid point")
    return (x, y)


def _answer_object(response) -> dict:
    data = strict_json(response) if isinstance(response, str) else response
    if not isinstance(data, dict):
        raise ValueError("vision answer is not a JSON object")
    return data


def parse_points(response, max_points: int) -> list:
    """Points (0..1000 scale) from a JSON answer: 1..max_points of them, else ValueError."""
    points = _answer_object(response).get("points")
    if not isinstance(points, list) or not points:
        raise ValueError("vision answer has no points")
    if len(points) > max_points:
        raise ValueError("vision answer has too many points")
    return [_point(item) for item in points]


def parse_shape_arrows(response) -> tuple:
    """(shape point, [arrow points]) from a JSON answer; anything else raises."""
    data = _answer_object(response)
    shape = _point(data.get("shape"))
    arrows = data.get("arrows")
    if not isinstance(arrows, list) or not arrows:
        raise ValueError("vision answer has no arrows")
    if len(arrows) > ARROWS_MAX:
        raise ValueError("vision answer has too many arrows")
    return shape, [_point(item) for item in arrows]


def parse_drags(response, max_drags: int) -> list:
    """[(from, to)] (0..1000 scale) from a JSON answer: 1..max_drags of them, else ValueError."""
    drags = _answer_object(response).get("drags")
    if not isinstance(drags, list) or not drags:
        raise ValueError("vision answer has no drags")
    if len(drags) > max_drags:
        raise ValueError("vision answer has too many drags")
    pairs = []
    for item in drags:
        if not isinstance(item, dict):
            raise ValueError("vision answer has an invalid drag")
        pairs.append((_point(item.get("from")), _point(item.get("to"))))
    return pairs


def parse_text(response) -> str:
    try:
        data = json.loads(response) if isinstance(response, str) else response
    except (json.JSONDecodeError, ValueError):
        raise ValueError("vision LLM returned no text") from None
    text = data.get("text") if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("vision LLM returned no text")
    if len(text.strip()) > TEXT_SCHEMA["properties"]["text"]["maxLength"]:
        raise ValueError("vision LLM text is too long")
    return text.strip()


def image_media_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("unsupported image format for the vision backend")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def backend_available(name: str, qwen_key) -> bool:
    if name == "qwen":
        return bool(qwen_key and shutil.which("qwen"))
    if name == "claude":
        return bool(shutil.which("claude") and os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))
    if name == "codex":
        return bool(shutil.which("codex") and (codex_home() / "auth.json").is_file())
    return False


async def run_cli(argv, *, timeout: float, stdin: bytes = None, cwd=None, env=None) -> tuple:
    """Run a CLI in its own session; on timeout or cancellation kill its group."""
    from workers.classifiers import vision_llm  # _reap lives there, tests patch it

    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise RuntimeError(f"{argv[0]} CLI not installed") from None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(stdin), timeout=timeout)
    except asyncio.TimeoutError:
        await vision_llm._reap(process)
        raise RuntimeError(f"{argv[0]} timed out after {timeout}s") from None
    except asyncio.CancelledError:
        await vision_llm._reap(process)
        raise
    return process.returncode, stdout.decode("utf-8", errors="replace")


def _events(output: str) -> list:
    events = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def claude_command(schema: dict, model: str) -> list:
    return [
        "claude", "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--tools", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--json-schema", json.dumps(schema),
        "--model", model,
    ]


def claude_input(image_bytes: bytes, prompt: str) -> bytes:
    message = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": image_media_type(image_bytes),
                        "data": base64.b64encode(image_bytes).decode("ascii"),
                    },
                },
                {"type": "text", "text": prompt},
            ],
        },
    }
    return (json.dumps(message) + "\n").encode("utf-8")


def parse_claude_output(output: str, returncode: int = 0) -> str:
    """JSON of the structured answer; a tool or MCP server in the session refuses it."""
    if returncode != 0:
        raise RuntimeError(f"claude exited with {returncode}")
    events = _events(output)
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)
    if init is None or init.get("tools") != [CLAUDE_ONLY_TOOL] or init.get("mcp_servers"):
        raise RuntimeError("claude session is not tool-free")
    for event in events:
        if event.get("type") != "assistant":
            continue
        content = (event.get("message") or {}).get("content")
        for item in content if isinstance(content, list) else []:
            if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") != CLAUDE_ONLY_TOOL:
                raise RuntimeError("claude used a tool")
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if result is None or result.get("is_error") or result.get("subtype") != "success":
        raise RuntimeError("claude returned no result")
    answer = result.get("structured_output")
    if not isinstance(answer, (dict, list)):
        raise ValueError("claude returned no structured answer")
    return json.dumps(answer)


def codex_command(workdir: str, image_path: str, schema_path: str, model: str) -> list:
    argv = [
        "codex", "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--ignore-rules",
        "--sandbox", "read-only",
        "-C", workdir,
        "-c", 'web_search="disabled"',
    ]
    for feature in CODEX_DISABLED_FEATURES:
        argv += ["--disable", feature]
    if model:
        argv += ["-m", model]
    # `-i` takes several files: a fixed-arity option must follow it
    argv += ["-i", image_path, "--json", "--output-schema", schema_path, "-"]
    return argv


def codex_schema(schema: dict) -> dict:
    """OpenAI strict structured output wants `additionalProperties: false`."""
    return dict(schema, additionalProperties=False)


def parse_codex_output(output: str, returncode: int = 0) -> str:
    if returncode != 0:
        raise RuntimeError(f"codex exited with {returncode}")
    events = _events(output)
    answer = None
    completed = False
    for event in events:
        kind = event.get("type")
        if kind in ("turn.failed", "error"):
            raise RuntimeError("codex turn failed")
        if kind == "turn.completed":
            completed = True
        item = event.get("item")
        if isinstance(item, dict) and kind in ("item.started", "item.updated", "item.completed"):
            if item.get("type") not in CODEX_ALLOWED_ITEMS:
                raise RuntimeError("codex used a tool")
            if kind == "item.completed" and item.get("type") == "agent_message":
                answer = item.get("text")
    if not completed:
        raise RuntimeError("codex turn did not complete")
    parsed = strict_json(answer)
    if not isinstance(parsed, (dict, list)):
        raise ValueError("codex returned no structured answer")
    return json.dumps(parsed)
