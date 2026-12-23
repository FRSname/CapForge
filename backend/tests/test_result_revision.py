"""The transcript's revision: how the app and an agent avoid erasing each other.

The renderer owns the transcript and pushes user edits to ``PUT /api/result``;
an agent writes ``PUT /api/agent/result``. Both replace the whole transcript, so
each names the revision it was built on in ``If-Match`` and a write built on an
older one is refused instead of silently dropping the other side's edit.
"""

from __future__ import annotations

import copy
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

AGENT = {"X-CapForge-Agent-Token": "test-agent-token"}
LOCAL = {"X-CapForge-Local-Token": "test-local-token"}
REV_HEADER = "X-CapForge-Result-Rev"


@pytest.fixture
def main_module():
    """Import backend.main with heavy ML deps stubbed (dev venv lacks whisperx)."""
    inserted = []
    for name in ("whisperx", "torch", "torchaudio"):
        if name not in sys.modules:
            sys.modules[name] = types.ModuleType(name)
            inserted.append(name)
    import backend.main as m

    yield m

    for name in inserted:
        sys.modules.pop(name, None)


def _transcript(audio_path: Path, *words: str) -> dict:
    return {
        "segments": [
            {
                "start": 0.0,
                "end": float(len(words)),
                "text": " ".join(words),
                "words": [
                    {"word": word, "start": float(i), "end": float(i + 1)}
                    for i, word in enumerate(words)
                ],
            }
        ],
        "language": "en",
        "duration": 10.0,
        "audio_path": str(audio_path),
    }


@pytest.fixture
def audio(tmp_path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"0")
    return path


@pytest.fixture
def client(main_module, monkeypatch, audio):
    m = main_module
    monkeypatch.setattr(m, "AGENT_TOKEN", AGENT["X-CapForge-Agent-Token"])
    monkeypatch.setattr(m, "LOCAL_TOKEN", LOCAL["X-CapForge-Local-Token"])
    monkeypatch.setattr(m, "current_result", None)
    test_client = TestClient(m.app)
    seeded = test_client.put(
        "/api/result", json=_transcript(audio, "Hello", "wrold"), headers=LOCAL
    )
    assert seeded.status_code == 200
    return test_client


def _agent_read(client) -> tuple[dict, str]:
    res = client.get("/api/agent/result", headers=AGENT)
    assert res.status_code == 200
    return res.json(), res.headers[REV_HEADER]


def _push(client, body: dict, rev: str):
    return client.put("/api/result", json=body, headers={**LOCAL, "If-Match": rev})


def _agent_write(client, body: dict, rev: str):
    return client.put("/api/agent/result", json=body, headers={**AGENT, "If-Match": rev})


def test_a_user_edit_reaches_the_agent_read_and_the_agent_export(client, audio):
    _, rev = _agent_read(client)
    pushed = _push(client, _transcript(audio, "Hello", "world"), rev)
    assert pushed.status_code == 200

    body, new_rev = _agent_read(client)
    assert body["segments"][0]["text"] == "Hello world"
    assert new_rev == pushed.json()["rev"] != rev

    # Exactly what the MCP `export` tool sends for the source track.
    res = client.post(
        "/api/export", json={"formats": ["srt_word"], "output_dir": str(audio.parent)},
        headers=AGENT,
    )
    text = Path(res.json()["files"][0]).read_text(encoding="utf-8")
    assert "world" in text and "wrold" not in text


def test_a_late_push_does_not_drop_the_agents_edit(client, audio):
    """The race: the agent wrote, and the app has not fetched it yet."""
    body, rev = _agent_read(client)
    edited = copy.deepcopy(body)
    edited["segments"][0]["text"] = "Agent edit"
    agent_rev = _agent_write(client, edited, rev).json()["rev"]

    late = _push(client, _transcript(audio, "User", "edit"), rev)
    assert late.status_code == 409
    assert late.json()["rev"] == agent_rev
    assert _agent_read(client)[0]["segments"][0]["text"] == "Agent edit"


def test_an_agent_write_on_an_old_read_does_not_drop_the_users_edit(client, audio):
    body, rev = _agent_read(client)
    assert _push(client, _transcript(audio, "User", "edit"), rev).status_code == 200

    assert _agent_write(client, body, rev).status_code == 409
    assert _agent_read(client)[0]["segments"][0]["text"] == "User edit"


def test_a_refused_agent_write_is_not_announced(client, main_module, audio, monkeypatch):
    events: list[dict] = []

    async def record(payload: dict) -> None:
        events.append(payload)

    monkeypatch.setattr(main_module, "broadcast_event", record)
    body, rev = _agent_read(client)
    _push(client, _transcript(audio, "User", "edit"), rev)
    _agent_write(client, body, rev)
    assert events == [], "a user push must not echo back to the app either"

    _agent_write(client, body, _agent_read(client)[1])
    assert [event["type"] for event in events] == ["result_updated"]


def test_a_write_without_a_revision_still_replaces(client, audio):
    """A project restore, and an MCP server older than the revision."""
    assert client.put(
        "/api/result", json=_transcript(audio, "Restored"), headers=LOCAL
    ).status_code == 200
    assert client.put(
        "/api/agent/result", json=_transcript(audio, "Old", "server"), headers=AGENT
    ).status_code == 200


def test_a_restarted_backend_takes_any_push(client, main_module, audio, monkeypatch):
    """With nothing stored there is nothing to lose, whatever revision is named."""
    monkeypatch.setattr(main_module, "current_result", None)
    assert _push(client, _transcript(audio, "Live"), "previous-launch-7").status_code == 200


def test_the_app_can_read_the_revision_cross_origin(client):
    res = client.get("/api/result", headers={"Origin": "http://localhost:5173"})
    assert res.headers[REV_HEADER]
    assert REV_HEADER.lower() in res.headers["access-control-expose-headers"].lower()
