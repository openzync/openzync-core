"""QuickAction domain value object."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class QuickAction:
    """A single dashboard quick-action link."""

    label: str
    href: str
    icon: str
    description: str | None = None
