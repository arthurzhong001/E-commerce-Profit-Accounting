"""Failure policy and process-scoped file leases (released even after a crash)."""
import os
from pathlib import Path


class CaptureFailure(RuntimeError):
    def __init__(self, kind, stage="capture", page=None, retryable=False,
                 pause_session=False, retry_after_seconds=None, detail=""):
        super().__init__(kind + (": " + detail if detail else ""))
        self.kind = kind
        self.stage = stage
        self.page = page
        self.retryable = retryable
        self.pause_session = pause_session
        self.retry_after_seconds = retry_after_seconds


class FileLease:
    """Do not delete a lock file: another process may already have it open."""
    def __init__(self, path):
        self.path = Path(path)
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        self.handle.seek(0, os.SEEK_END)
        if not self.handle.tell():
            self.handle.write(b"0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            raise CaptureFailure("session_busy", stage="startup", pause_session=True) from exc
        return self

    def __exit__(self, *args):
        if self.handle:
            try:
                self.handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            finally:
                self.handle.close()
                self.handle = None


def failure_for(exc, stage="parse"):
    if isinstance(exc, CaptureFailure):
        return exc
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return CaptureFailure("network_error", stage, retryable=True, detail=type(exc).__name__)
    text = str(exc)
    if "page_state:product_unavailable" in text:
        return CaptureFailure("product_unavailable", stage)
    if any("page_state:" + state in text for state in ("challenge", "waf_challenge", "risk_refused")):
        return CaptureFailure("verification_required", stage, pause_session=True)
    return CaptureFailure("parse_error" if stage == "parse" else "source_error", stage, detail=text)
