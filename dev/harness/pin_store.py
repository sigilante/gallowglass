"""
Pin store — local directory of seed files indexed by PinId.

Provides save/resolve for content-addressed PLAN values:

    store = PinStore('/path/to/pins')
    store.save(plan_value)          # writes {pin_id}.seed
    val = store.resolve(pin_id)     # loads and caches

Real lazy loading happens in planvm; this is the Python harness
equivalent for testing the pin-store mechanism.

Under the PLAN v1 codegen target (``bootstrap.target_v1.V1``) the store
holds ``seed.md`` seeds instead: a value is read into a ``marduk.v1`` pin,
each of its subpins is saved first under its own hash, and
:meth:`PinStore.resolve` rebuilds the pin from its seed and its subpins
(``marduk.v1.seed.unseed``), returning the ``marduk.v1`` pin.
"""

from __future__ import annotations

import os
import secrets
from typing import Any

from bootstrap.pin import compute_pin_id
from dev.harness.seed import save_seed, load_seed


class PinStoreError(Exception):
    """Raised when a pin cannot be resolved."""


class PinStore:
    """Directory-backed pin store with in-memory cache."""

    def __init__(self, store_dir: str):
        self.store_dir = store_dir
        self._cache: dict[str, Any] = {}

    def _write(self, pin_id: str, data: bytes) -> None:
        path = os.path.join(self.store_dir, f'{pin_id}.seed')
        os.makedirs(self.store_dir, exist_ok=True)
        if os.path.exists(path):
            return
        tmp_path = f'{path}.tmp.{os.getpid()}.{secrets.token_hex(4)}'
        try:
            with open(tmp_path, 'wb') as f:
                f.write(data)
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _save_v1(self, plan_value) -> str:
        from bootstrap.emit_v1 import read
        from bootstrap.pin import _v1_pin
        from marduk.v1 import seed as v1seed
        p = _v1_pin(read(plan_value))
        stack, order, seen = [p], [], set()
        while stack:                     # every subpin, dependencies first
            q = stack.pop()
            h = v1seed.pin_hash(q)
            if h in seen:
                continue
            seen.add(h)
            order.append(q)
            stack.extend(v1seed.subpins(q))
        for q in reversed(order):
            self._write(v1seed.pin_hash(q).hex(), v1seed.seed(q))
            self._cache[v1seed.pin_hash(q).hex()] = q
        return v1seed.pin_hash(p).hex()

    def _resolve_v1(self, pin_id: str, data: bytes):
        from marduk.v1 import seed as v1seed
        subs = [self.resolve(h.hex()) for h in v1seed.table_hashes(data)]
        return v1seed.unseed(subs, data)

    def save(self, plan_value) -> str:
        """Save a PLAN value to the store. Returns its PinId.

        Writes are atomic: the seed is written to a per-process temp path
        first, then `os.replace`'d into the final location.  This closes
        the TOCTOU window between the existence check and the file open
        that previously allowed two concurrent writers (e.g. under
        `make -j`) to leave a half-written seed visible to readers
        (AUDIT.md B2).  Pins are content-addressed, so concurrent writers
        produce identical bytes; the worst case is a redundant temp-file
        write, not corruption.
        """
        from bootstrap.pin import _v1_active
        if _v1_active():
            return self._save_v1(plan_value)
        pin_id = compute_pin_id(plan_value)
        path = os.path.join(self.store_dir, f'{pin_id}.seed')
        os.makedirs(self.store_dir, exist_ok=True)
        if not os.path.exists(path):
            # Per-process unique temp suffix prevents racing writers from
            # clobbering each other's tmp files.
            tmp_path = f'{path}.tmp.{os.getpid()}.{secrets.token_hex(4)}'
            try:
                with open(tmp_path, 'wb') as f:
                    f.write(save_seed(plan_value))
                os.replace(tmp_path, path)
            except BaseException:
                # Best-effort cleanup of the tmp file on any failure
                # (KeyboardInterrupt, disk-full, etc.).  Suppress the
                # cleanup error so the original exception propagates.
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        self._cache[pin_id] = plan_value
        return pin_id

    def resolve(self, pin_id: str) -> Any:
        """Resolve a PinId to its PLAN value. Raises PinStoreError if missing."""
        if pin_id in self._cache:
            return self._cache[pin_id]
        path = os.path.join(self.store_dir, f'{pin_id}.seed')
        if not os.path.exists(path):
            raise PinStoreError(
                f"pin {pin_id[:16]}... not found in {self.store_dir}"
            )
        with open(path, 'rb') as f:
            data = f.read()
        from bootstrap.pin import _v1_active
        val = self._resolve_v1(pin_id, data) if _v1_active() else load_seed(data)
        self._cache[pin_id] = val
        return val

    def has(self, pin_id: str) -> bool:
        """Check if a pin exists in the store."""
        if pin_id in self._cache:
            return True
        path = os.path.join(self.store_dir, f'{pin_id}.seed')
        return os.path.exists(path)
