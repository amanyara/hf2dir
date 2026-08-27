"""Child entry point that runs exactly one huggingface_hub snapshot_download.

It lives in its own process so the parent can stop a snapshot: the hub library
offers no abort hook, and an uninterruptible download makes "cancel" meaningless
on a repo of 100k small files. Arguments arrive as one json object on stdin, so
the access token never shows up in the process list.

Failures are left to propagate: the traceback goes to whatever stderr the parent
handed us and the exit code tells it something went wrong.
"""
from __future__ import annotations

import json
import sys


def main() -> int:
    """Read the snapshot kwargs from stdin and run the download."""
    from huggingface_hub import snapshot_download

    kwargs = json.load(sys.stdin)
    snapshot_download(**kwargs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
