"""`update_words` / `remove_filler_words` against a user editing at the same time.

The fake backend keeps the one rule that matters: a write that names an older
revision is refused, exactly as `PUT /api/agent/result` does.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Optional

import httpx
import pytest

from mcp_server import server, transcript_edits
from mcp_server.client import RESULT_REV_HEADER, CapForgeClient, StaleTranscript


def _segment(start: float, *words: str) -> dict:
    return {
        "start": start, "end": start + len(words), "text": " ".join(words),
        "words": [
            {"word": w, "start": start + i, "end": start + i + 1}
            for i, w in enumerate(words)
        ],
    }


def _result(*segments: dict) -> dict:
    return {"language": "en", "duration": 9.0, "audio_path": "/a.wav", "segments": list(segments)}


class FakeBackend:
    def __init__(self, result: dict) -> None:
        self.stored = result
        self.rev = 0
        #: Runs once, between the tool's read and its write: the user's edit.
        self.on_next_read: Optional[Callable[[], None]] = None
        self.puts = 0

    def user_edit(self, result: dict) -> None:
        self.stored = result
        self.rev += 1

    def get_result(self, words: bool = True) -> Any:
        return copy.deepcopy(self.stored)

    def get_result_with_rev(self) -> tuple[dict, Optional[str]]:
        answer = (self.get_result(), str(self.rev))
        hook, self.on_next_read = self.on_next_read, None
        if hook:
            hook()
        return answer

    def put_result(self, result: dict, rev: Optional[str] = None) -> Any:
        self.puts += 1
        if rev is not None and rev != str(self.rev):
            raise StaleTranscript("changed")
        self.stored = result
        self.rev += 1
        return {"status": "ok"}

    def texts(self) -> list[str]:
        return [seg["text"] for seg in self.stored["segments"]]


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    fake = FakeBackend(_result(_segment(0, "um", "teh", "cat"), _segment(5, "it", "sat")))
    monkeypatch.setattr(server, "_client", fake)
    monkeypatch.setattr(server, "_transcript", transcript_edits.TranscriptEditor())
    return fake


def _fix(segment: int, word: int, new: str) -> list[server.WordEdit]:
    return [server.WordEdit(segment=segment, word=word, new=new)]


def test_filler_removal_keeps_an_edit_made_between_read_and_write(backend: FakeBackend) -> None:
    edited = _result(_segment(0, "um", "the", "cat"), _segment(5, "it", "sat"))
    backend.on_next_read = lambda: backend.user_edit(edited)

    assert server.remove_filler_words()["words_removed"] == 1
    assert backend.texts() == ["the cat", "it sat"]
    assert backend.puts == 2


def test_update_words_keeps_an_edit_to_another_segment(backend: FakeBackend) -> None:
    server.get_transcript()
    edited = _result(_segment(0, "um", "teh", "cat"), _segment(5, "it", "slept"))
    backend.on_next_read = lambda: backend.user_edit(edited)

    server.update_words(_fix(0, 1, "the"))
    assert backend.texts() == ["um the cat", "it slept"]


def test_update_words_refuses_indices_the_user_moved(backend: FakeBackend) -> None:
    """The user deleted "um", so word 1 is now "cat": never overwrite that."""
    server.get_transcript()
    backend.user_edit(_result(_segment(0, "teh", "cat"), _segment(5, "it", "sat")))

    with pytest.raises(RuntimeError, match="get_transcript"):
        server.update_words(_fix(0, 1, "the"))
    assert backend.texts() == ["teh cat", "it sat"]
    assert backend.puts == 0


def test_update_words_can_be_called_twice_on_one_read(backend: FakeBackend) -> None:
    server.get_transcript()
    server.update_words(_fix(0, 1, "the"))
    server.update_words(_fix(0, 2, "dog"))
    assert backend.texts()[0] == "um the dog"


def test_update_words_without_a_prior_read_still_works(backend: FakeBackend) -> None:
    server.update_words(_fix(0, 1, "the"))
    assert backend.texts()[0] == "um the cat"


def test_an_endless_race_gives_up_with_the_reason(backend: FakeBackend) -> None:
    def keep_editing() -> None:
        backend.user_edit(copy.deepcopy(backend.stored))
        backend.on_next_read = keep_editing

    backend.on_next_read = keep_editing
    with pytest.raises(StaleTranscript):
        server.remove_filler_words()
    assert backend.puts == transcript_edits.MAX_ATTEMPTS


def _client_answering(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> list[dict]:
    sent: list[dict] = []

    def request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        sent.append({"method": method, "url": url, **kwargs})
        response.request = httpx.Request(method, url)
        return response

    monkeypatch.setattr("mcp_server.client.read_discovery", lambda: {"port": 1, "token": "t"})
    monkeypatch.setattr("mcp_server.client.httpx.request", request)
    return sent


def test_client_reads_the_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    _client_answering(
        monkeypatch, httpx.Response(200, json=_result(), headers={RESULT_REV_HEADER: "ab-3"})
    )
    assert CapForgeClient().get_result_with_rev() == (_result(), "ab-3")


def test_client_names_the_revision_and_reports_a_stale_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _client_answering(
        monkeypatch, httpx.Response(409, json={"detail": "It changed.", "rev": "ab-4"})
    )
    with pytest.raises(StaleTranscript, match="It changed."):
        CapForgeClient().put_result(_result(), "ab-3")
    assert sent[0]["headers"]["If-Match"] == "ab-3"
