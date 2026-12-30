"""
Glass IR elaboration: turn what codegen decided into explicit syntax.

The resolved AST leaves some decisions implicit; codegen makes them while
it emits PLAN.  With `Compiler(record_elaboration=True)` it records them
in an `ElabLog` (bootstrap/codegen.py), and this module rewrites the
resolved AST so Glass IR shows them (spec/01-glass-ir.md §1.3, §4).
"""

from __future__ import annotations

from typing import Any, Callable

from bootstrap.scope import (BindingType, BindingExtType, BindingClass,
                             BindingCon)


def qualifiers(module: str, scope_env: Any) -> tuple[Callable[[str], str],
                                                      Callable[[str], str]]:
    """(qualify_type, qualify_class): map a short type / class name as it
    appears in a declaration slot the resolver leaves unresolved to its
    fully-qualified name, using the module's scope environment.  Names
    with no binding (builtins such as `Nat`, type variables) stay as they
    are."""
    types: dict[str, list[str]] = {}
    classes: dict[str, list[str]] = {}
    for fq, b in getattr(scope_env, 'bindings', {}).items():
        short = fq.rsplit('.', 1)[-1]
        if isinstance(b, (BindingType, BindingExtType)):
            types.setdefault(short, []).append(fq)
        elif isinstance(b, BindingClass):
            classes.setdefault(short, []).append(fq)

    def pick(table: dict, short: str) -> str:
        if '.' in short:
            return short
        cands = table.get(short, [])
        local = f'{module}.{short}'
        if local in cands:
            return local
        if len(cands) == 1:
            return cands[0]
        return short

    return (lambda s: pick(types, s)), (lambda s: pick(classes, s))
