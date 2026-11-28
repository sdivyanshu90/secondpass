"""Allowlisted observable telemetry and recursive content minimization."""

from __future__ import annotations

import base64
import binascii
import re
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

Id = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:@-]+$")]
Short = Annotated[str, Field(min_length=1, max_length=160)]
Content = Annotated[str, Field(max_length=16000)]
Count = Annotated[int, Field(ge=0, le=10**12)]
Duration = Annotated[float, Field(ge=0, le=10**12, allow_inf_nan=False)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Message(Record):
    role: Literal["user", "assistant", "system", "tool"]
    content: Content


class Span(Record):
    id: Id
    parent: Id | None = None
    name: Short
    kind: Literal["agent", "llm", "tool", "retrieval", "other"] = "other"
    status: Literal["ok", "error", "timeout", "unknown"] = "unknown"
    offset_ms: Duration = 0
    duration_ms: Duration = 0
    input: JsonValue = None
    output: JsonValue = None
    retry: Count = 0


class Outcome(Record):
    source: Short
    success: bool
    detail: Content = ""


class Trace(Record):
    id: Id
    session: Id
    conversation: Id | None = None
    user: Id | None = None
    agent: Short
    version: Short = "unknown"
    prompt_version: Short = "unknown"
    model: Short = "unknown"
    intent: Short = "unknown"
    mode: Literal["historical", "simulated", "live-model"] = "historical"
    messages: list[Message] = Field(default_factory=list, max_length=100)
    spans: list[Span] = Field(default_factory=list, max_length=256)
    outcome: Outcome | None = None
    feedback: Literal["positive", "negative"] | None = None
    duration_ms: Duration | None = None
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    cost_usd: Duration | None = None
    cost_kind: Literal["recorded", "estimated"] | None = None

    @model_validator(mode="after")
    def check(self):
        if (self.cost_usd is None) != (self.cost_kind is None):
            raise ValueError("cost_usd and cost_kind must be supplied together")
        parents = {s.id: s.parent for s in self.spans}
        if len(parents) != len(self.spans):
            raise ValueError("duplicate span ID")
        for span in self.spans:
            seen = {span.id}
            parent = span.parent
            while parent is not None:
                if parent not in parents or parent in seen:
                    raise ValueError("invalid span parent")
                seen.add(parent)
                parent = parents[parent]
        return self


class Batch(Record):
    traces: list[Trace] = Field(min_length=1, max_length=64)


SENSITIVE_KEY = re.compile(
    r"api[ ._-]?key|(?:access|refresh|auth|session|id)[ ._-]?token|(?:^|[ ._-])token$|"
    r"password|passwd|authorization|cookie|secret|private[ ._-]?key|credential|"
    r"chain[ ._-]?of[ ._-]?thought|reasoning[ ._-]?content|private[ ._-]?reasoning",
    re.IGNORECASE,
)
SECRET = re.compile(
    r"\b(?:bearer[ \t]+[^\s,;\"'<>]+|basic[ \t]+[A-Za-z0-9+/=]+|"
    r"(?:sk-|gh[pousr]_|github_pat_|sp_)[A-Za-z0-9_-]{8,}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
ASSIGNMENT = re.compile(
    r"""(?ix)(?P<prefix>(?<![a-z0-9])
    (?:password|passwd|api[._-]?key|(?:access|refresh|auth|session|id)[._-]?token|token|
    client[._-]?secret|secret|authorization|cookie|private[._-]?key|credentials?|
    chain[._-]?of[._-]?thought|reasoning[._-]?content|private[._-]?reasoning)
    ["']?\s*[:=]\s*)
    (?P<value>"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|[^\s,;&}]+)"""
)
PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?"
    r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
URI_CREDENTIALS = re.compile(
    r"(\b[a-z][a-z0-9+.\-]{0,31}://)[^/@?#\s]+@", re.IGNORECASE
)
HEADER = re.compile(
    r"^(?:authorization|proxy-authorization|cookie|set-cookie)[ \t]*:[^\r\n]*",
    re.IGNORECASE | re.MULTILINE,
)
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")
PHONE = re.compile(r"(?<!\w)(?:\+?\d[ .()-]?){10,15}(?!\w)")
OPAQUE_ID = re.compile(
    r"(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?:anon-)?[0-9a-f]{32}|[0-9a-f]{16}|[0-9a-f]{40}|[0-9a-f]{64})",
    re.IGNORECASE,
)


def _mask_secret(match):
    text = match.group()
    if text.lower().startswith(("basic ", "basic\t")):
        try:
            credential = base64.b64decode(text.split()[1], validate=True)
        except (ValueError, binascii.Error):
            return text
        if b":" not in credential:
            return text
    return "[redacted]"


def _mask_assignment(match):
    quote = match["value"][:1]
    if quote in ('"', "'"):
        return match["prefix"] + quote + "[redacted]" + quote
    return match["prefix"] + "[redacted]"


def redact(value, pii=True):
    if isinstance(value, dict):
        # Header and telemetry adapters often encode sensitive fields as name/value pairs.
        hide_value = any(
            isinstance(value.get(k), str) and SENSITIVE_KEY.search(value[k])
            for k in ("key", "name")
        )
        return {
            redact(k, pii): "[redacted]"
            if SENSITIVE_KEY.search(k) or (k == "value" and hide_value)
            else redact(v, pii)
            for k, v in value.items()
        }
    if isinstance(value, list):
        if (
            len(value) == 2
            and isinstance(value[0], str)
            and re.fullmatch(r"[\w.-]{1,128}", value[0])
            and SENSITIVE_KEY.search(value[0])
        ):
            return [redact(value[0], pii), "[redacted]"]
        return [redact(v, pii) for v in value]
    if isinstance(value, str):
        value = PRIVATE_KEY.sub("[redacted]", value)
        value = URI_CREDENTIALS.sub(r"\1[redacted]@", value)
        value = HEADER.sub("[redacted]", value)
        value = SECRET.sub(_mask_secret, value)
        value = ASSIGNMENT.sub(_mask_assignment, value)
        if pii:
            value = PHONE.sub("[phone]", EMAIL.sub("[email]", value))
    return value


def private_id(value, pii=True):
    """Keep links stable when an identifier itself contains sensitive text."""
    if value is None or OPAQUE_ID.fullmatch(value) or redact(value, pii) == value:
        return value
    return "anon-" + sha256(value.encode()).hexdigest()[:32]
