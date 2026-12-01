import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import secret_scan_session  # noqa: E402
from stack import GATEWAY_BIN, MOCK_BIN, ROOT, Stack  # noqa: E402

LIVE_IDP_TESTS = ["test_identity_gate.py", "test_self_service.py"]
collect_ignore = [] if os.environ.get("E2E_IDENTITY") == "1" else LIVE_IDP_TESTS

# scripts/e2e-core.sh builds these with gateway/plugins/build.sh. Each strategy test starts
# its own gateway with LUMEWARP_ROUTER_PLUGIN_DIR pointing here; the default gateway has no
# plugin directory, so the other tests see only the built-in strategies.
ROUTER_PLUGIN_DIR = ROOT / "gateway/target/plugins/router"
ROUTER_PLUGINS = ("priority-failover.wasm", "cheapest-first.wasm")

# The llm-middleware example and the trap fixture. A gateway loads one directory per kind,
# so a test that uses both copies them into one directory.
LLM_MIDDLEWARE_SOURCES = (
    ROOT / "gateway/target/plugins/llm-middleware/pii-redact.wasm",
    ROOT / "gateway/target/plugins-test/llm-middleware/misbehave.wasm",
)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    setattr(item, f"rep_{report.when}", report)
    return report


@pytest.fixture(scope="session", autouse=True)
def secret_scan_run() -> None:
    """Create the scan's run context even when `pytest` ran without a script."""
    secret_scan_session.ensure_run_context()


@pytest.fixture(scope="session")
def binaries() -> None:
    for binary in (GATEWAY_BIN, MOCK_BIN):
        if not binary.exists():
            pytest.exit(
                f"missing {binary}; build it first (scripts/e2e-core.sh does)", returncode=2
            )


@pytest.fixture(scope="session")
def router_plugin_dir() -> Path:
    """The WASM router plugins scripts/e2e-core.sh builds, before any test starts a gateway."""
    missing = [name for name in ROUTER_PLUGINS if not (ROUTER_PLUGIN_DIR / name).exists()]
    if missing:
        pytest.exit(
            f"missing {', '.join(missing)} in {ROUTER_PLUGIN_DIR}; "
            "build them with bash gateway/plugins/build.sh (scripts/e2e-core.sh does)",
            returncode=2,
        )
    return ROUTER_PLUGIN_DIR


@pytest.fixture(scope="session")
def llm_plugin_dir(tmp_path_factory) -> Path:
    """The redaction example and the trap fixture in one directory for one gateway."""
    missing = [path for path in LLM_MIDDLEWARE_SOURCES if not path.exists()]
    if missing:
        pytest.exit(
            f"missing {', '.join(str(path) for path in missing)}; "
            "build them with bash gateway/plugins/build.sh --tests (scripts/e2e-core.sh does)",
            returncode=2,
        )
    directory = tmp_path_factory.mktemp("llm-middleware")
    for source in LLM_MIDDLEWARE_SOURCES:
        shutil.copy2(source, directory / source.name)
    return directory


@pytest.fixture
def stack(request, binaries):
    s = Stack()
    try:
        s.setup()
        yield s
    finally:
        failed = any(
            getattr(request.node, f"rep_{when}", None) is not None
            and getattr(request.node, f"rep_{when}").failed
            for when in ("setup", "call")
        ) or not hasattr(request.node, "rep_call")
        if failed:
            print("\n" + s.logs(), file=sys.stderr)
        try:
            s.teardown()
        finally:
            # teardown raises on a secret-scan hit; the directory still has to go.
            s.cleanup_dir()


def pytest_sessionfinish(session, exitstatus) -> None:
    """Finalize the scan; a hit or an unchecked database fails the session.

    The no-database exemption is decided here, from the collected tests: only a run whose
    every test is marked `stack_free` may skip the Postgres lookup.
    """
    session.exitstatus = secret_scan_session.finish_run_context(
        exitstatus, stack_free=secret_scan_session.run_is_stack_free(session.items)
    )
