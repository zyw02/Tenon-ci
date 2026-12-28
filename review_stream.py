"""Read the provider's event stream. Only counters and fixed phase labels leave the reader."""

from __future__ import annotations

from http.client import IncompleteRead
import json
import os
import ssl
from threading import local
import time


class Progress:
    """The optional side channel cannot change the verdict, the call budget or stdout."""
    active = False
    lane = local()

    def send(self, phase, **counters):
        if not self.active:
            return
        part = getattr(self.lane, "part", 0)
        if part:
            counters.update(part=part, parts=2)
        data = {k: v for k, v in counters.items() if type(v) is int and 0 <= v < 2**53}
        line = json.dumps(dict(phase=phase, **data), separators=(",", ":"))
        print("Review progress " + line, flush=True)
        try:
            os.write(3, (line + "\n").encode())
        except OSError:
            pass  # The Actions log remains available if the observer disappears.


progress = Progress()


class StreamInterrupted(ValueError):
    """Only a lost connection before any answer or finish may be retried."""
    def __init__(self, cause, *, chunks, reasoning, answers, finished, elapsed_ms):
        super().__init__("review stream interrupted")
        self.retryable = not answers and not finished
        self.metrics = dict(chunks=chunks, reasoning_bytes=reasoning, answer_bytes=answers,
                            elapsed_ms=elapsed_ms, finished=int(finished), **{cause: 1})


def require(condition):
    if not condition:
        raise ValueError("invalid review stream")


def read_stream(res, model, identities, unique_object, *, start=None):
    """Consume DeepSeek SSE without retaining private reasoning or assuming tokens per packet."""
    start = start if start is not None else time.monotonic()
    last_sample = start
    first_ms = None
    seen = False
    chunks = reasoning = answers = size = 0
    message = []
    finish = usage = None
    phase = None

    def sample(state):
        nonlocal phase, last_sample
        now = time.monotonic()
        if state != phase or now - last_sample >= 15:
            last_sample, phase = now, state
            progress.send(state, **identities, chunks=chunks, reasoning_bytes=reasoning,
                          answer_bytes=answers, first_ms=first_ms)

    def lost(cause):
        return StreamInterrupted(cause, chunks=chunks, reasoning=reasoning, answers=answers,
                                 finished=finish is not None,
                                 elapsed_ms=round((time.monotonic() - start) * 1000))

    sample("waiting")
    while True:
        # Bound both wire traffic and accumulated content. Never buffer the event stream.
        try:
            raw = res.readline(4_000_001)
        except IncompleteRead:
            raise lost("incomplete_read") from None
        except (ConnectionError, ssl.SSLEOFError):
            raise lost("connection_lost") from None
        if not raw:
            raise lost("eof")
        size += len(raw)
        require(len(raw) <= 4_000_000 and size <= 512 * 1024 * 1024)
        line = raw.strip()
        if not line or line.startswith(b":"):
            continue  # A keep-alive is not model progress.
        require(line.startswith(b"data:"))
        payload = line[5:].strip()
        if payload == b"[DONE]":
            require(finish is not None and usage is not None)
            break
        try:
            item = json.loads(payload, object_pairs_hook=unique_object)
        except (ValueError, UnicodeError) as err:
            raise ValueError("invalid review stream") from err
        require(type(item) is dict and item.get("model") == model and not item.get("error"))
        choices = item.get("choices")
        require(type(choices) is list and len(choices) == 1 and type(choices[0]) is dict)
        choice = choices[0]
        require(finish is None and choice.get("index", 0) == 0)
        delta = choice.get("delta")
        require(type(delta) is dict and delta.get("role") in (None, "assistant")
                and not any(delta.get(key) for key in ("refusal", "tool_calls", "function_call")))
        thought = delta.get("reasoning_content")
        answer = delta.get("content")
        require((thought is None or type(thought) is str) and (answer is None or type(answer) is str))
        if thought:
            seen |= bool(thought.strip())
            reasoning += len(thought.encode())
        if answer:
            message.append(answer)
            answers += len(answer.encode())
        require(reasoning + answers <= 4_000_000)
        if thought or answer:
            if first_ms is None:
                first_ms = round((time.monotonic() - start) * 1000)
            chunks += 1
            sample("writing" if answers else "thinking")
        finish = choice.get("finish_reason")
        if finish is not None:
            require(type(finish) is str and type(item.get("usage")) is dict)
            usage = item["usage"]

    sample("received")
    return {"model": model, "usage": usage, "choices": [{"finish_reason": finish, "message": {
        "role": "assistant", "content": "".join(message), "reasoning_content": "present" if seen else ""}}]}
