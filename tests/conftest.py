"""Session-wide test setup.

Importing ``dev.harness.eval`` picks the evaluation backend
(``GALLOWGLASS_BACKEND``) and, for ``v1``, makes the PLAN v1 codegen target
the default, once, before any test compiles, so a test module's result does
not depend on which other modules were imported first.  (Outside the test
harness, ``GALLOWGLASS_BACKEND`` means nothing: the MCP server, Jupyter
kernel and build tools compile for Reaver unless a target is set with
``bootstrap.target``.)

``pytestmark = pytest.mark.reaver_only`` marks a module whose tests hand
codegen output to Reaver-only code: the raw Reaver evaluator
(``dev.harness.plan.evaluate``/``apply``), ``bootstrap.emit_pla``, or
hand-built Reaver-form values.  Such a module compiles under the Reaver
target whatever the backend.  Under ``GALLOWGLASS_BACKEND=v1`` it therefore
tests Reaver, not v1 (as every such test did before codegen could spell v1);
porting it to ``dev.harness.eval.bevaluate``/``apply`` makes it a v1 test.
Everything under ``tests/reaver/`` is treated the same way: it emits Plan
Assembler (``emit_pla``) for the Reaver runtime.  Today the marked module is
``tests/bootstrap/test_emit_pla.py``; single tests that need the Reaver form
(the legacy seed round trips in ``test_codegen.py``, for instance) compile
under ``bootstrap.target.using(target.REAVER)`` at the site.

What runs on v1 under ``GALLOWGLASS_BACKEND=v1``: the modules that evaluate
through ``dev.harness.eval`` (CI's ``plan-v1-shadow`` file list, and the rest
of the suite outside ``reaver_only`` and ``tests/reaver/``).  What tests v1
on every backend: ``tests/bootstrap/test_target_v1.py`` (v1 codegen seed for
seed against the Reaver->v1 oracle), ``test_v1_oracle.py``,
``test_emit_v1.py``, ``tests/sanity/test_pin_store_v1.py``, and
``tests/compiler/test_selfhost_tree.py`` (the self-host's dialect 1 codegen
against ``V1Target``).
"""

import pytest

import dev.harness.eval  # noqa: F401  (chooses the backend and target)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "reaver_only: compile under the Reaver codegen target whatever the "
        "backend (see tests/conftest.py)")


@pytest.fixture(autouse=True, scope="module")
def _reaver_only_target(request):
    """For a ``reaver_only`` module: the Reaver target for the whole module,
    ``setUpClass`` included (a module fixture is set up before class
    ones)."""
    reaver_dir = "tests/reaver/" in str(request.node.path).replace("\\", "/")
    if request.node.get_closest_marker("reaver_only") is None and not reaver_dir:
        yield
        return
    from bootstrap import target
    with target.using(target.REAVER):
        yield
