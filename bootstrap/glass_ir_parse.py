"""
Glass IR mode front end (spec/01-glass-ir.md §2.3, §3.1, §8).

A text is in Glass IR mode when it begins with a `FragmentMeta` header:

    -- Snapshot: pin#<hex>
    -- Source: <QualName>:<line>:<col>
    -- Budget: <nat> tokens        (optional)

The lexer drops comments, so the header is read here, from the text,
before lexing.  The module of the fragment is the `Source` name without
its last component; every declared name must be qualified with it.  The
rest of the text is parsed by `bootstrap.parser.Parser` in Glass IR mode
into a resolved-form `Program` (the same shape `bootstrap.scope.resolve`
produces), so it goes straight to codegen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from bootstrap.ast import Program
from bootstrap.lexer import lex, Loc
from bootstrap.parser import Parser, ParseError, GirPinDecl

_SNAPSHOT = re.compile(r'--\s*Snapshot:\s*pin#([0-9a-fA-F]+)\s*$')
_SOURCE = re.compile(r'--\s*Source:\s*([A-Za-z_][A-Za-z0-9_.]*):(\d+):(\d+)'
                     r'(?::(\d+):(\d+))?\s*$')
_BUDGET = re.compile(r'--\s*Budget:\s*(\d+)\s+tokens\s*$')


@dataclass
class FragmentMeta:
    snapshot: str            # hex
    source: str              # QualName of the focus
    line: int
    col: int
    budget: int | None


@dataclass
class GlassIRDocument:
    meta: FragmentMeta
    module: str
    program: Program                      # resolved form, no pin decls
    pins: list[GirPinDecl] = field(default_factory=list)
    pin_labels: dict[str, str] = field(default_factory=dict)  # let short name → hex


def is_glass_ir(text: str) -> bool:
    """Whether `text` begins with a FragmentMeta header (§8.1)."""
    for line in text.splitlines():
        if line.strip():
            return bool(_SNAPSHOT.match(line.strip()))
    return False


def read_meta(text: str, filename: str = '<glass-ir>') -> FragmentMeta:
    lines = [l.strip() for l in text.splitlines()]
    lines = [l for l in lines if l]
    if not lines or not _SNAPSHOT.match(lines[0]):
        raise ParseError('Glass IR: missing "-- Snapshot: pin#…" header', Loc(filename, 1, 1))
    snap = _SNAPSHOT.match(lines[0]).group(1)
    if len(lines) < 2 or not _SOURCE.match(lines[1]):
        raise ParseError('Glass IR: missing "-- Source: Name:line:col" header', Loc(filename, 2, 1))
    m = _SOURCE.match(lines[1])
    budget = None
    if len(lines) > 2 and _BUDGET.match(lines[2]):
        budget = int(_BUDGET.match(lines[2]).group(1))
    return FragmentMeta(snap, m.group(1), int(m.group(2)), int(m.group(3)), budget)


def parse_glass_ir(text: str, filename: str = '<glass-ir>') -> GlassIRDocument:
    """Parse a Glass IR fragment into its metadata, pins and program."""
    meta = read_meta(text, filename)
    if '.' not in meta.source:
        raise ParseError(f'Glass IR: Source {meta.source!r} is not qualified', Loc(filename, 2, 1))
    module = meta.source.rsplit('.', 1)[0]
    parser = Parser(lex(text, filename), filename, glass_ir=True, module=module)
    prog = parser.parse_program()
    pins = [d for d in prog.decls if isinstance(d, GirPinDecl)]
    decls = [d for d in prog.decls if not isinstance(d, GirPinDecl)]
    return GlassIRDocument(meta, module, Program(decls, prog.loc), pins,
                           dict(parser.pin_labels))
