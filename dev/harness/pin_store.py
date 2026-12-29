"""
Pin store — local directory of seed files indexed by PinId.

Provides save/resolve for content-addressed PLAN values:

    store = PinStore('/path/to/pins')
    store.save(plan_value)          # writes {pin_id}.seed
    val = store.resolve(pin_id)     # loads and caches

Real lazy loading happens in planvm; this is the Python harness
equivalent for testing the pin-store mechanism.

A store made under the PLAN v1 codegen target (``bootstrap.target_v1.V1``)
holds ``seed.md`` seeds instead: a value is read into a ``marduk.v1`` pin
(a value that is not a pin is pinned, so ``N(42)`` and ``P(N(42))`` share
an id), each of its subpins is saved under its own hash first, and
:meth:`PinStore.resolve` rebuilds the pin from its seed and its subpins
(``marduk.v1.seed.unseed``), returning the ``marduk.v1`` pin.  Every file
is checked against its name when read; one that does not hash to it
raises :class:`PinStoreError`, and saving the value again rewrites it.
Reading the Reaver format does not check hashes.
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
    """Directory-backed pin store with in-memory cache.

    The store's format follows the codegen target current when it is made
    (``bootstrap.target``): Reaver seeds by default, ``seed.md`` seeds under
    the v1 target.  A store keeps that format for its life, whatever target
    is current later or in another thread.
    """

    def __init__(self, store_dir: str):
        from bootstrap import target
        self.store_dir = store_dir
        self._cache: dict[str, Any] = {}
        self.v1 = target.current().name == "v1"

    # -- PLAN v1 (seed.md) ------------------------------------------------

    def _path(self, pin_id: str) -> str:
        return os.path.join(self.store_dir, f'{pin_id}.seed')

    def _write_v1(self, pin_id: str, data: bytes) -> None:
        """Write ``data`` as ``pin_id``'s seed: atomically (temp file,
        ``fsync``, ``os.replace``), and again if a file is there with other
        bytes (a damaged or truncated seed is repaired by saving again)."""
        path = self._path(pin_id)
        os.makedirs(self.store_dir, exist_ok=True)
        if os.path.exists(path):
            with open(path, 'rb') as f:
                if f.read() == data:
                    return
        tmp_path = f'{path}.tmp.{os.getpid()}.{secrets.token_hex(4)}'
        try:
            with open(tmp_path, 'wb') as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _save_v1_pin(self, p) -> str:
        """Save the ``marduk.v1`` pin ``p`` and every pin in it, each
        after the pins it holds (a postorder, so a reader that finds a
        seed finds its subpins)."""
        from marduk.v1 import seed as v1seed
        order, seen = [], set()
        stack = [(p, False)]
        while stack:
            q, done = stack.pop()
            if done:
                order.append(q)
                continue
            h = v1seed.pin_hash(q)
            if h in seen:
                continue
            seen.add(h)
            stack.append((q, True))
            stack.extend((s, False) for s in reversed(v1seed.subpins(q)))
        for q in order:
            h = v1seed.pin_hash(q).hex()
            self._write_v1(h, v1seed.seed(q))
            self._cache[h] = q
        return v1seed.pin_hash(p).hex()

    def _read_v1(self, pin_id: str, wanted_by: str | None) -> bytes:
        import hashlib
        path = self._path(pin_id)
        if not os.path.exists(path):
            by = f" (a subpin of {wanted_by[:16]}...)" if wanted_by else ""
            raise PinStoreError(f"pin {pin_id[:16]}... not found in {self.store_dir}{by}")
        with open(path, 'rb') as f:
            data = f.read()
        if hashlib.sha256(data).hexdigest() != pin_id:
            raise PinStoreError(
                f"pin {pin_id[:16]}...: the file in {self.store_dir} does not "
                f"hash to its name (damaged or misfiled; save the value again)")
        return data

    def _resolve_v1(self, pin_id: str):
        """Rebuild ``pin_id`` from its seed and its subpins' seeds, with an
        explicit stack (no recursion limit on DAG depth).  Each file is
        checked against its name before use."""
        from marduk.v1 import seed as v1seed
        from marduk.v1.core import PlanCrash
        datas: dict[str, bytes] = {}
        stack: list[tuple[str, bool, str | None]] = [(pin_id, False, None)]
        while stack:
            h, done, parent = stack.pop()
            if h in self._cache:
                continue
            if done:
                data = datas[h]
                subs = [self._cache[x.hex()] for x in v1seed.table_hashes(data)]
                try:
                    self._cache[h] = v1seed.unseed(subs, data)
                except PlanCrash as e:
                    raise PinStoreError(f"pin {h[:16]}...: bad seed: {e}") from e
                continue
            if h not in datas:
                datas[h] = self._read_v1(h, parent)
                try:
                    subs = v1seed.table_hashes(datas[h])
                except PlanCrash as e:
                    raise PinStoreError(f"pin {h[:16]}...: bad seed: {e}") from e
            else:
                subs = v1seed.table_hashes(datas[h])
            stack.append((h, True, parent))
            stack.extend((x.hex(), False, h) for x in subs if x.hex() not in self._cache)
        return self._cache[pin_id]

    def save_all(self, compiled: dict[str, Any],
                 context: dict[str, Any] | None = None) -> dict[str, str]:
        """Save each value of ``compiled`` (FQ name -> PLAN value); return
        FQ name -> PinId, the ids ``bootstrap.pin.pin_ids(compiled,
        context)`` and the manifests give.  Under v1 the values are linked
        first (``bootstrap.emit_v1.link``, with ``context``), which runs
        top-level computations: one that diverges does not return."""
        if not self.v1:
            return {fq: self.save(v) for fq, v in compiled.items()}
        from bootstrap.emit_v1 import link
        from bootstrap.pin import _v1_pin
        linked = link({**(context or {}), **compiled})
        return {fq: self._save_v1_pin(_v1_pin(linked[fq])) for fq in compiled}

    # -- both formats -----------------------------------------------------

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

        Under v1 the id is the seed.md hash of the value as given, unlinked
        (laws keep codegen's names); :meth:`save_all` gives the ids the
        manifests use.
        """
        if self.v1:
            from bootstrap.emit_v1 import read
            from bootstrap.pin import _v1_pin
            return self._save_v1_pin(_v1_pin(read(plan_value)))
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
        if self.v1:
            return self._resolve_v1(pin_id)
        path = os.path.join(self.store_dir, f'{pin_id}.seed')
        if not os.path.exists(path):
            raise PinStoreError(
                f"pin {pin_id[:16]}... not found in {self.store_dir}"
            )
        with open(path, 'rb') as f:
            data = f.read()
        val = load_seed(data)
        self._cache[pin_id] = val
        return val

    def has(self, pin_id: str) -> bool:
        """Check if a pin exists in the store."""
        if pin_id in self._cache:
            return True
        path = os.path.join(self.store_dir, f'{pin_id}.seed')
        return os.path.exists(path)
