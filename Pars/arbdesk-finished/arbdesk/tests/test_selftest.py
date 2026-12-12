"""Executa o selftest do pacote como testes unittest (também funciona com pytest).

    python -m unittest discover -s tests
    pytest -q            # se pytest estiver instalado
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbdesk.selftest import TESTS  # noqa: E402


def _make(fn):
    def test(self: unittest.TestCase) -> None:
        err = fn()
        self.assertIsNone(err, err)

    return test


class Selftest(unittest.TestCase):
    """Uma verificação do selftest por método de teste."""


for _name, _fn in TESTS:
    _method = "test_" + re.sub(r"\W+", "_", _name).strip("_")
    setattr(Selftest, _method, _make(_fn))


if __name__ == "__main__":
    unittest.main()