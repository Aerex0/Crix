"""Perception: how Incanta sees the desktop.

  screen       capture() with logical-coordinate mapping, OCR (optional tesseract)
  atspi        accessibility tree via a system-Python helper (atspi_helper.py)
  marks        set-of-marks: numbered boxes for vision-model grounding
  vision       locate("the Save button") pipeline and describe() for screen questions

Heavy imports stay inside the submodules; ``doctor_checks()`` is re-exported for ``incanta doctor``.
"""

from __future__ import annotations


def doctor_checks() -> list[tuple[bool, str, str]]:
    from incanta.perception.atspi import doctor_checks as _dc

    return _dc()


__all__ = ["doctor_checks"]
