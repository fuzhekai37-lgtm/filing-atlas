"""Filesystem transport for prompt batches answered by the active Codex session."""
from hashlib import sha256
import json
import os
import errno
from pathlib import Path
from tempfile import NamedTemporaryFile


class SessionPending(RuntimeError):
    """The complete prompt is on disk and the corresponding answer is not available."""

    def __init__(self, prompt_id, request_path, answer_path):
        self.prompt_id = prompt_id
        self.request_path = request_path
        self.answer_path = answer_path
        super().__init__(f"Session answer pending for {prompt_id}. Read {request_path} and save a JSON object at {answer_path}.")


def _publish(path, payload):
    """Publish a complete, content-addressed request. Concurrent writers have the same bytes."""
    if path.is_file() and path.read_bytes() == payload:
        return
    # A same-directory temporary file ensures replacement stays on the same filesystem.
    tmp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(payload)
        # Linking a finished file publishes only the first writer. In particular, a
        # second writer never replaces a good request that a Windows reader has open.
        try:
            os.link(tmp, path)
        except FileExistsError:
            if path.read_bytes() != payload:
                os.replace(tmp, path)
        except OSError as exc:
            if exc.errno not in {errno.ENOTSUP, errno.ENOSYS, errno.EPERM, errno.EACCES}:
                raise
            try:
                os.replace(tmp, path)
            except PermissionError:
                if not path.is_file() or path.read_bytes() != payload:
                    raise
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def make_session_call(cache_dir):
    """Return call(prompt) -> dict. Missing answers raise SessionPending without waiting.

    Producers should atomically publish UTF-8 JSON objects to answers/<prompt SHA-256>.json.
    Model response validation and any follow-up repair prompts remain the semantic engine's job.
    """
    root = Path(cache_dir)
    requests, answers = root / "requests", root / "answers"
    for folder in (requests, answers):
        folder.mkdir(parents=True, exist_ok=True)

    def call(prompt):
        payload = prompt.encode("utf-8")
        prompt_id = sha256(payload).hexdigest()
        request_path = requests / (prompt_id + ".txt")
        answer_path = answers / (prompt_id + ".json")
        _publish(request_path, payload)
        try:
            raw = answer_path.read_bytes()
        except FileNotFoundError:
            raise SessionPending(prompt_id, request_path, answer_path) from None
        try:
            answer = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(answer, dict):
                raise ValueError("expected a JSON object")
        except (UnicodeError, ValueError) as exc:
            raise ValueError(f"Invalid session answer at {answer_path}: {exc}. Replace it with a UTF-8 JSON object.") from exc
        return answer

    return call
