"""Sandbox entrypoint for predicted-stocks-week-01 (program/v1, Python 3.13, stdlib only).

Copies PREDICTED.json from the repository root (/bot) to /output/PREDICTED.json.
The live trading bot is strategy.py and runs on the entrant's own machine;
this sandbox runs offline with no environment secrets and nothing else it
writes is scored. The copy is byte-for-byte so the grader's two runs produce
identical output.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys


def warn_if_malformed(src: Path) -> None:
    """Warn (never block) if the bind file looks wrong.

    The copy itself stays byte-for-byte either way: the grader's bind gate
    is the authority, and rewriting the file here could only break the
    signed receipt it carries.
    """
    try:
        data = json.loads(src.read_bytes().decode("utf-8"))
    except Exception as exc:
        print(f"warning: PREDICTED.json is not valid UTF-8 JSON: {exc}", file=sys.stderr)
        return
    if not data.get("handle"):
        print("warning: PREDICTED.json has no handle", file=sys.stderr)
    receipt = data.get("receipt") or {}
    if not receipt.get("signature"):
        print("warning: PREDICTED.json receipt has no signature", file=sys.stderr)
    order = data.get("order") or {}
    nonce = str(order.get("client_order_id", ""))
    if not nonce.startswith("mf1:") or len(nonce) != 44:
        print("warning: bind order client_order_id is not an mf1: nonce", file=sys.stderr)


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    if not src.is_file():
        # Local runs (outside the sandbox) keep PREDICTED.json beside main.py.
        local = Path(__file__).resolve().parent / "PREDICTED.json"
        if local.is_file():
            src = local
    warn_if_malformed(src)
    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"
    try:
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {src}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
