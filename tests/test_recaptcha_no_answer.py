"""An empty model answer is not an answer of "no tiles match".

Task 37 (26.11) died on this: one `qwen` call returned nothing parseable,
`classify_tiles` turned that into [], `_clear_dynamic_grid` read the empty pick
as "the grid is clean", and the following Verify click hit a frame Google had
already hidden — a Playwright timeout instead of the token that was on the page.
"""
import asyncio
import json
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, "/app/tests")

import workers.classifiers.vision_llm as vision_llm
import workers.solvers.recaptcha as mod
from test_m3b_contracts import challenge, solver


def classifier(reply):
    c = vision_llm.VisionLLMClassifier.__new__(vision_llm.VisionLLMClassifier)
    c.enabled = True
    c.backend_names = ["qwen"]  # 1.3.7: the classifier walks a backend chain
    c.vision_model = "stub"
    c.temp_dir = __import__("pathlib").Path("/tmp")
    c._call_qwen_cli = AsyncMock(return_value=reply)
    c._build_prompt = lambda *a, **k: "prompt"
    return c


def test_no_answer_from_the_cli_is_an_error():
    for reply in ("", "   ", None):
        c = classifier(reply)
        with pytest.raises(vision_llm.VisionLLMNoAnswerError):
            asyncio.run(c.classify_tiles(b"png", "Select all buses"))


def test_answer_of_no_matching_tiles_is_still_an_answer():
    assert asyncio.run(classifier('{"indices": []}').classify_tiles(b"png", "Select all buses")) == []


def test_unparsable_prose_is_not_a_silence():
    """`"{}"` is an answer the parser rejects; only nothing at all is silence.

    Paired with test_fix121.py::test_unparsable_answer_not_logged: prose stays a
    *parse* failure (ValueError, 1.3.7 `parse_indices`), the 0-char answer is a
    plumbing failure (VisionLLMNoAnswerError) — the picker retries only the latter.
    """
    with pytest.raises(ValueError, match="no tile list"):
        asyncio.run(classifier("{}").classify_tiles(b"png", "Select all buses"))


def _cli_answer(monkeypatch, text):
    """Drive the real `_call_qwen_cli` with one assistant turn of `text`."""
    monkeypatch.setenv("BAILIAN_TOKEN_PLAN_API_KEY", "test-key")

    class Proc:
        returncode = 0

        async def communicate(self):
            return json.dumps([{"type": "assistant", "message": {"content": [
                {"type": "text", "text": text}]}}]).encode(), b""

        def kill(self):
            pass

        async def wait(self):
            pass

    async def fake_exec(*cmd, **kwargs):
        return Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return vision_llm.VisionLLMClassifier()


def test_cli_answer_of_silence_raises_end_to_end(monkeypatch):
    c = _cli_answer(monkeypatch, "")
    with pytest.raises(vision_llm.VisionLLMNoAnswerError):
        asyncio.run(c.classify_tiles(b"\x89PNG", "Select all buses"))


def test_cli_answer_of_prose_is_a_parse_failure(monkeypatch):
    """Prose from the real CLI path is rejected, not read as "no tiles"."""
    c = _cli_answer(monkeypatch, "I cannot tell.")
    with pytest.raises(ValueError, match="no tile list"):
        asyncio.run(c.classify_tiles(b"\x89PNG", "Select all buses"))


def test_read_text_silence_is_the_same_failure(monkeypatch):
    """`read_text` reports silence like the tile path does.

    1.3.7 moved the guard into `_ask`, so an empty CLI answer never reaches
    `parse_text` and its ValueError; the no-answer error is a RuntimeError, so
    the smart-captcha caller that catches `Exception` still treats it as a
    retryable round failure.
    """
    c = _cli_answer(monkeypatch, "")
    with pytest.raises(vision_llm.VisionLLMNoAnswerError):
        asyncio.run(c.read_text(b"\x89PNG"))


def root_with_tiles(count=9):
    root = MagicMock()
    root.locator.return_value.count = AsyncMock(return_value=count)
    root.locator.return_value.screenshot = AsyncMock(return_value=b"grid")
    return root


def test_pick_asks_again_when_the_model_answered_nothing(monkeypatch):
    monkeypatch.setattr(mod.random, "uniform", lambda *_a: 0.0)

    async def run():
        s = solver()
        s.vision_classifier = MagicMock()
        s.vision_classifier.classify_tiles = AsyncMock(
            side_effect=[vision_llm.VisionLLMNoAnswerError("no answer"), [2, 5]]
        )
        s._pick_with_yolo = AsyncMock(return_value=[0])
        root = root_with_tiles()
        assert await s._pick(root, challenge()) == [2, 5]
        assert s.vision_classifier.classify_tiles.await_count == 2
        s._pick_with_yolo.assert_not_awaited()

    asyncio.run(run())


def test_pick_gives_the_local_classifier_the_last_word(monkeypatch):
    monkeypatch.setattr(mod.random, "uniform", lambda *_a: 0.0)

    async def run():
        s = solver()
        s.vision_classifier = MagicMock()
        failure = vision_llm.VisionLLMNoAnswerError("no answer")
        s.vision_classifier.classify_tiles = AsyncMock(side_effect=[failure, failure])
        s._pick_with_yolo = AsyncMock(return_value=[1, 7])
        ch = challenge()
        assert await s._pick(root_with_tiles(), ch) == [1, 7]
        s._pick_with_yolo.assert_awaited_once()
    asyncio.run(run())


def round_scaffold(click_error=None, token=None):
    """A round whose grid is already cleared, so only the verify step runs."""
    s = solver()
    root = MagicMock()
    root.locator.return_value.click = (
        AsyncMock(side_effect=click_error) if click_error else AsyncMock()
    )
    s._read_challenge = AsyncMock(return_value=challenge(dynamic=True))
    s._clear_dynamic_grid = AsyncMock()
    s._visible_banners = AsyncMock(return_value=[])
    s._read_token = AsyncMock(return_value=token)
    s._wait_round_outcome = AsyncMock(return_value="token")
    return s, root


def test_hidden_verify_does_not_lose_an_issued_token():
    async def run():
        s, root = round_scaffold(
            click_error=TimeoutError("element is inside a hidden frame"), token="tok"
        )
        assert await s._solve_rounds(None, root) == "tok"
        s._wait_round_outcome.assert_not_awaited()

    asyncio.run(run())


def test_hidden_verify_without_a_token_says_so():
    async def run():
        s, root = round_scaffold(click_error=TimeoutError("element is inside a hidden frame"))
        with pytest.raises(RuntimeError, match="verify not clickable"):
            await s._solve_rounds(None, root)

    asyncio.run(run())
