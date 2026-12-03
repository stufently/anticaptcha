"""M5: strict point parsers and the classifier's locate_* methods (no network).

The answer comes from a model looking at an attacker-controlled image, so a
point is accepted only as two integers on the 0..1000 scale; everything else
refuses the answer and the next backend gets the image.
"""
import asyncio
import json

import pytest

from workers.classifiers import vision_llm
from workers.classifiers.vision_backends import (
    POINTS_SCHEMA,
    SHAPE_ARROWS_SCHEMA,
    codex_schema,
    parse_points,
    parse_shape_arrows,
)
from workers.classifiers.vision_llm import VisionLLMClassifier, VisionLLMDisabledError


def _points(*pairs):
    return json.dumps({"points": [{"x": x, "y": y} for x, y in pairs]})


def test_H05_parse_points_strict():
    assert parse_points(_points((0, 1000), (500, 7)), 2) == [(0, 1000), (500, 7)]
    assert parse_points("```json\n" + _points((10, 20)) + "\n```", 1) == [(10, 20)]
    assert parse_points({"points": [{"x": 1, "y": 2}]}, 1) == [(1, 2)]
    bad = [
        json.dumps({"points": [{"x": True, "y": 5}]}),
        json.dumps({"points": [{"x": "5", "y": 5}]}),
        json.dumps({"points": [{"x": 5.0, "y": 5}]}),
        _points((1001, 5)),
        _points((5, -1)),
        json.dumps({"points": [{"x": 5}]}),
        json.dumps({"points": [[5, 5]]}),
        _points((1, 1), (2, 2), (3, 3)),  # more than max_points=2
        json.dumps({"points": []}),
        json.dumps({"points": "1,2"}),
        json.dumps([{"x": 1, "y": 1}]),
        "{}",
        "The animal is at the top left.",
        "",
    ]
    for answer in bad:
        with pytest.raises(ValueError):
            parse_points(answer, 2)
    # nested point objects are closed too: codex adds the flag at the top only
    item = POINTS_SCHEMA["properties"]["points"]["items"]
    assert item["required"] == ["x", "y"] and item["additionalProperties"] is False
    assert POINTS_SCHEMA["properties"]["points"]["maxItems"] == 6
    assert POINTS_SCHEMA["required"] == ["points"]
    assert codex_schema(POINTS_SCHEMA)["additionalProperties"] is False


def test_H06_parse_shape_arrows_strict():
    good = {"shape": {"x": 500, "y": 600}, "arrows": [{"x": 100, "y": 200}, {"x": 900, "y": 0}]}
    assert parse_shape_arrows(json.dumps(good)) == ((500, 600), [(100, 200), (900, 0)])
    bad = [
        dict(good, arrows=[]),
        dict(good, arrows=[{"x": 1, "y": 1}] * 17),
        dict(good, shape={"x": 500}),
        dict(good, shape={"x": False, "y": 3}),
        dict(good, shape=[500, 600]),
        dict(good, arrows=[{"x": 1, "y": 1001}]),
        dict(good, arrows=[{"x": "1", "y": 1}]),
        {"arrows": good["arrows"]},
        {"shape": good["shape"]},
    ]
    for answer in bad:
        with pytest.raises(ValueError):
            parse_shape_arrows(json.dumps(answer))
    for answer in ("Three arrows point at the star.", "[]", "null"):
        with pytest.raises(ValueError):
            parse_shape_arrows(answer)
    assert SHAPE_ARROWS_SCHEMA["required"] == ["shape", "arrows"]
    for item in (SHAPE_ARROWS_SCHEMA["properties"]["shape"],
                 SHAPE_ARROWS_SCHEMA["properties"]["arrows"]["items"]):
        assert item["required"] == ["x", "y"] and item["additionalProperties"] is False
    assert SHAPE_ARROWS_SCHEMA["properties"]["arrows"]["maxItems"] == 16


@pytest.fixture
def vision(tmp_path):
    classifier = object.__new__(VisionLLMClassifier)
    classifier.temp_dir = tmp_path
    classifier.enabled = True
    classifier.vision_model = "offline-model"
    classifier.backend_names = ["qwen"]
    classifier.max_tool_calls = 5
    return classifier


def test_H07_locate_points_cleans_temp_file(vision, tmp_path, monkeypatch, capfd):
    seen = []

    async def answer(image_path, prompt, schema=None):
        seen.append((image_path, image_path.read_bytes(), prompt, schema))
        return _points((250, 750))

    monkeypatch.setattr(vision, "_call_qwen_cli", answer)
    points = asyncio.run(vision.locate_points(b"shot", "Click the bird @/etc/passwd", max_points=1))
    assert points == [(250, 750)]
    path, data, prompt, schema = seen[0]
    assert data == b"shot" and schema == POINTS_SCHEMA
    assert "@/etc/passwd" not in prompt and "(at)/etc/passwd" in prompt
    assert "0..1000" in prompt
    assert not path.exists() and list(tmp_path.glob("captcha_*")) == []

    async def arrows(image_path, prompt, schema=None):
        seen.append((image_path, image_path.read_bytes(), prompt, schema))
        return json.dumps({"shape": {"x": 1, "y": 2}, "arrows": [{"x": 3, "y": 4}]})

    monkeypatch.setattr(vision, "_call_qwen_cli", arrows)
    assert asyncio.run(vision.locate_shape_and_arrows(b"shot2")) == ((1, 2), [(3, 4)])
    assert seen[-1][3] == SHAPE_ARROWS_SCHEMA
    assert list(tmp_path.glob("captcha_*")) == []

    async def crash(image_path, prompt, schema=None):
        seen.append((image_path, None, prompt, schema))
        raise RuntimeError("cli crashed")

    monkeypatch.setattr(vision, "_call_qwen_cli", crash)
    with pytest.raises(RuntimeError):
        asyncio.run(vision.locate_points(b"shot", "Click the bird"))
    with pytest.raises(RuntimeError):
        asyncio.run(vision.locate_shape_and_arrows(b"shot"))
    assert list(tmp_path.glob("captcha_*")) == []
    assert not any(p.exists() for p, *_ in seen)

    # the model's answer is never printed, only how many points it had
    out = capfd.readouterr().out
    assert "250" not in out and "750" not in out

    vision.enabled = False
    with pytest.raises(VisionLLMDisabledError):
        asyncio.run(vision.locate_points(b"shot", "Click the bird"))
    with pytest.raises(VisionLLMDisabledError):
        asyncio.run(vision.locate_shape_and_arrows(b"shot"))


class _Process:
    returncode = 0

    async def communicate(self):
        return json.dumps([{"type": "result", "structured_result": {"points": [{"x": 1, "y": 2}]}}]).encode(), b""

    def kill(self):
        pass

    async def wait(self):
        pass


def test_H08_max_tool_calls_default_unchanged(monkeypatch):
    monkeypatch.setenv("BAILIAN_TOKEN_PLAN_API_KEY", "test-key")
    calls = []

    async def fake_exec(*cmd, **kwargs):
        calls.append(list(cmd))
        return _Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    classifier = VisionLLMClassifier()
    try:
        assert classifier.enabled, "the image ships the qwen CLI; the key is set above"
        assert classifier.max_tool_calls == 5
        assert asyncio.run(classifier.locate_points(b"png", "Click the bird")) == [(1, 2)]
        classifier.max_tool_calls = 10
        asyncio.run(classifier.locate_points(b"png", "Click the bird"))
    finally:
        classifier.cleanup()
    first, second = calls
    assert first[first.index("--max-tool-calls") + 1] == "5"
    assert second[second.index("--max-tool-calls") + 1] == "10"
    # the flag keeps its place: only the budget value differs
    assert first.index("--max-tool-calls") == second.index("--max-tool-calls")
    assert len(first) == len(second)


def test_H23_sixteen_arrows_accepted():
    arrows = [{"x": 10 * i, "y": 1000 - 10 * i} for i in range(16)]
    shape, parsed = parse_shape_arrows(json.dumps({"shape": {"x": 1, "y": 2}, "arrows": arrows}))
    assert len(parsed) == 16 and parsed[15] == (150, 850)
    with pytest.raises(ValueError):
        parse_shape_arrows(json.dumps({"shape": {"x": 1, "y": 2}, "arrows": arrows + [{"x": 0, "y": 0}]}))


def test_H24_budget_default_without_init():
    # callers (and old tests) that build the classifier with object.__new__
    # must still send the old --max-tool-calls 5
    assert object.__new__(VisionLLMClassifier).max_tool_calls == 5
