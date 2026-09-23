"""Q&A domain models (fact-qna-model / fact-qna-mvp-scope).

Text questions post freely to a public thread and are auto-translated (MVP gate).
Voice questions require moderator approval before a push-to-talk mic opens; the
live audio path is out of scope here (needs media infra) — this models only the
approval state machine and moderation.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass


class QuestionMode(str, enum.Enum):
    TEXT = "text"
    VOICE = "voice"


class QuestionStatus(str, enum.Enum):
    POSTED = "posted"        # text: visible immediately; voice: awaiting approval
    APPROVED = "approved"    # voice: moderator approved -> mic may open
    REJECTED = "rejected"
    HIDDEN = "hidden"        # moderator removed from the public thread
    ANSWERED = "answered"


@dataclass(slots=True)
class Question:
    id: str
    session_id: str
    participant_id: str
    mode: QuestionMode
    status: QuestionStatus
    source_text: str | None
    translated_text: str | None
    created_at: float
