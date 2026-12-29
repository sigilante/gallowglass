"""Session-wide test setup.

Importing ``dev.harness.eval`` picks the evaluation backend
(``GALLOWGLASS_BACKEND``) and, for ``v1``, makes the PLAN v1 codegen target
the default, once, before any test compiles, so a test module's result does
not depend on which other modules were imported first.

``pytestmark = pytest.mark.reaver_only`` marks a module whose tests hand
codegen output to Reaver-only code: the raw Reaver evaluator
(``dev.harness.plan.evaluate``/``apply``), ``bootstrap.emit_pla``, or
hand-built Reaver-form values.  Such a module compiles under the Reaver
target whatever the backend.  Under ``GALLOWGLASS_BACKEND=v1`` it therefore
tests Reaver, not v1 (as every such test did before codegen could spell v1);
porting it to ``dev.harness.eval.bevaluate``/``apply`` makes it a v1 test.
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
    if request.node.get_closest_marker("reaver_only") is None:
        yield
        return
    from bootstrap import target
    with target.using(target.REAVER):
        yield
