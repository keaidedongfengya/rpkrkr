# -*- coding: utf-8 -*-
"""Parse KAG .ma province maps.

Numbered entries map values in the province mask to action attributes.
For example, 1: storage="menu.ks"; target="*open";
"""

import re

from .text import decode_text

__all__ = ["parse_ma", "decode_ma", "MaTable"]

#: Numbered action line.
_LINE_RE = re.compile(r"^\s*(\d+)\s*:\s*(.*)$")
#: Quoted action attribute.
_ATTR_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"|\b(autodisable)\s*=\s*([^;\s]+)')


class MaTable(dict):
    """Province indices mapped to action dictionaries."""

    def action(self, number):
        return self.get(int(number))

    def storage(self, number):
        entry = self.get(int(number))
        return entry.get("storage") if entry else None

    def target(self, number):
        entry = self.get(int(number))
        return entry.get("target") if entry else None


def parse_ma(text):
    """Parse .ma text into a MaTable."""
    table = MaTable()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        number = int(m.group(1))
        attrs = {name or option: value if name else setting
                 for name, value, option, setting in _ATTR_RE.findall(m.group(2))}
        if attrs:
            table[number] = attrs
    return table


def decode_ma(raw, encoding="auto"):
    """Decode .ma using the project's text encoding rules."""
    return parse_ma(decode_text(raw, encoding).text)
