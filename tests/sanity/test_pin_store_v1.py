"""The pin store under the PLAN v1 codegen target: seed.md seeds.

The store's format is fixed when it is made (dev/harness/pin_store.py);
these tests make every store under ``target.using(V1)``.
"""

import hashlib
import os
import sys
import tempfile
import unittest

from bootstrap import target
from bootstrap.target_v1 import V1
from dev.harness.pin_store import PinStore, PinStoreError
from dev.harness.plan import N, L
from marduk.v1 import core, seed as v1seed
from marduk.v1.core import data

sys.setrecursionlimit(max(sys.getrecursionlimit(), 50_000))


def _store(d):
    with target.using(V1):
        return PinStore(d)


def _chain(n):
    """A pin holding a pin holding ... n deep."""
    p = core.pin(0)
    for i in range(n):
        p = core.pin(data(0, i + 1, p))
    return p


class TestPinStoreV1(unittest.TestCase):

    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.d = self._d.name

    def tearDown(self):
        self._d.cleanup()

    def test_roundtrip_reads_the_files(self):
        h = _store(self.d).save(L(2, 0, N(1)))
        got = _store(self.d).resolve(h)            # fresh store: no cache
        self.assertEqual(v1seed.pin_hash(got).hex(), h)
        with open(os.path.join(self.d, h + '.seed'), 'rb') as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), h)

    def test_format_is_fixed_when_made(self):
        s = _store(self.d)
        h = s.save(N(5))                           # outside using(V1)
        self.assertEqual(h, v1seed.pin_hash(core.pin(5)).hex())

    def test_swapped_file_is_refused(self):
        s = _store(self.d)
        a, b = s.save(N(5)), s.save(N(6))
        with open(os.path.join(self.d, b + '.seed'), 'rb') as f:
            bb = f.read()
        with open(os.path.join(self.d, a + '.seed'), 'wb') as f:
            f.write(bb)
        with self.assertRaisesRegex(PinStoreError, 'does not hash to its name'):
            _store(self.d).resolve(a)

    def test_damaged_file_is_refused_and_repaired_by_saving(self):
        s = _store(self.d)
        h = s.save(N(5))
        path = os.path.join(self.d, h + '.seed')
        with open(path, 'wb') as f:
            f.write(b'\x81')
        with self.assertRaises(PinStoreError):
            _store(self.d).resolve(h)
        _store(self.d).save(N(5))
        self.assertEqual(core.deref(_store(self.d).resolve(h).x), 5)

    def test_missing_subpin_names_its_parent(self):
        s = _store(self.d)
        top = _chain(2)
        h = s.save(top)
        sub = v1seed.pin_hash(v1seed.subpins(top)[0]).hex()
        os.unlink(os.path.join(self.d, sub + '.seed'))
        with self.assertRaisesRegex(PinStoreError, 'a subpin of ' + h[:16]):
            _store(self.d).resolve(h)

    def test_subpins_are_written_first(self):
        s = _store(self.d)
        order = []
        real = s._write_v1
        s._write_v1 = lambda h, b: (order.append(h), real(h, b))
        a = core.pin(data(0, 7))
        b = core.pin(data(0, 8, a))
        root = core.pin(data(0, a, b))             # a reached before b depends on it
        s.save(root)
        pos = {h: i for i, h in enumerate(order)}
        for h in order:
            with open(os.path.join(self.d, h + '.seed'), 'rb') as f:
                for x in v1seed.table_hashes(f.read()):
                    self.assertLess(pos[x.hex()], pos[h])

    def test_deep_chain_resolves_without_recursion(self):
        h = _store(self.d).save(_chain(3_000))
        old = sys.getrecursionlimit()
        sys.setrecursionlimit(1000)
        try:
            got = _store(self.d).resolve(h)
        finally:
            sys.setrecursionlimit(old)
        self.assertEqual(v1seed.pin_hash(got).hex(), h)

    def test_manifest_alias_names_follow_the_whole_program(self):
        # One law bound to two names: the first name in compiled order
        # names it, in a module's manifest as in the silo.
        from bootstrap import pin
        from bootstrap.emit_v1 import build_silo, link
        lw = L(1, 0, N(1))
        compiled = {'M.a': lw, 'Z.b': lw}
        with target.using(V1):
            got = pin.build_manifest(compiled, 'M')['pins']['M.a']
            want = build_silo(link(compiled)).manifest['M.a'].hex()
        self.assertEqual(got, want)

    def test_save_all_gives_the_manifest_ids(self):
        from bootstrap import pin
        from tests.bootstrap.test_emit_v1 import _prelude
        compiled, _ = _prelude()
        s = _store(self.d)
        ids = s.save_all(compiled)
        with target.using(V1):
            want = pin.build_manifest(compiled, 'Core.Nat')['pins']
        for fq, h in want.items():
            self.assertEqual(ids[fq], h, fq)
            self.assertTrue(s.has(h))
        fresh = _store(self.d)
        add = fresh.resolve(ids['Core.Nat.add'])
        self.assertEqual(core.norm(core._thunks(add, [3, 4])), 7)


if __name__ == '__main__':
    unittest.main()
