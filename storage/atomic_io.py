import errno
import time
from pathlib import Path


RETRYABLE_ERRNOS = {errno.EACCES, errno.EBUSY, errno.EPERM}
RETRYABLE_WINERRORS = {5, 32, 33}


def replace_with_retry(temp_path: Path, target_path: Path, attempts: int = 10) -> None:
    """Atomically replace a file, tolerating short Windows/OneDrive locks."""
    for attempt in range(max(attempts, 1)):
        try:
            temp_path.replace(target_path)
            return
        except OSError as exc:
            retryable = exc.errno in RETRYABLE_ERRNOS or getattr(exc, "winerror", None) in RETRYABLE_WINERRORS
            if not retryable or attempt >= attempts - 1:
                raise
            time.sleep(min(0.05 * (2 ** attempt), 1.0))
