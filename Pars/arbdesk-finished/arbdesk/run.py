#!/usr/bin/env python3
# run.py — atalho de execução: `python run.py <comando>` (equivale a `python -m arbdesk <comando>`)
# Linguagem: Python 3.11+ | Plataforma: cross | Deps: stdlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from arbdesk.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
