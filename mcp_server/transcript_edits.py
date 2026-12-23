"""Agent edits to the open transcript, made safe against a user editing it too.

The app pushes the user's edits to the backend as they happen, so the transcript
can change under an agent in two places:

- **Between a tool's read and its write.** The write names the revision it read
  and is refused when that is old; the edit is redone on a fresh read.
- **Between `get_transcript` and `update_words`.** The word indices may then point
  at other words. The words last shown to the agent are remembered, and an edit in
  a segment that no longer matches them is refused rather than applied blind.
"""

from __future__ import annotations

from typing import Callable, Optional

from .cleanup import apply_word_edits
from .client import CapForgeClient, StaleTranscript

#: Reads and writes are milliseconds apart, so losing this often means the user
#: is dragging something right now.
MAX_ATTEMPTS = 4

Transform = Callable[[dict], tuple[dict, int]]


def _words_by_segment(result: dict) -> list[list[str]]:
    return [
        [word["word"] for word in seg.get("words", [])] for seg in result.get("segments", [])
    ]


def _segment_words(words: list[list[str]], index: int) -> Optional[list[str]]:
    return words[index] if 0 <= index < len(words) else None


def edit_transcript(client: CapForgeClient, transform: Transform) -> tuple[dict, int]:
    """Read, transform, write; redone on a fresh read when the write comes too late."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        result, rev = client.get_result_with_rev()
        updated, count = transform(result)
        try:
            client.put_result(updated, rev)
            return updated, count
        except StaleTranscript:
            if attempt == MAX_ATTEMPTS:
                raise
    raise AssertionError("unreachable")


class TranscriptEditor:
    """Remembers the words the agent's indices refer to."""

    def __init__(self) -> None:
        self._seen: Optional[list[list[str]]] = None

    def remember(self, result: dict) -> None:
        self._seen = _words_by_segment(result)

    def _require_unmoved(self, result: dict, edits: list[dict]) -> None:
        if self._seen is None:
            return
        current = _words_by_segment(result)
        moved = sorted({
            index for index in (int(edit["segment"]) for edit in edits)
            if _segment_words(self._seen, index) != _segment_words(current, index)
        })
        if moved:
            raise RuntimeError(
                f"Nothing was changed: segment(s) {moved} changed since you read the "
                "transcript, so your word indices may point at other words. Call "
                "get_transcript() again and redo the edits."
            )

    def update_words(self, client: CapForgeClient, edits: list[dict]) -> int:
        def transform(result: dict) -> tuple[dict, int]:
            self._require_unmoved(result, edits)
            return apply_word_edits(result, edits)

        updated, count = edit_transcript(client, transform)
        self.remember(updated)
        return count
