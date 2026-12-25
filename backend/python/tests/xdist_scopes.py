"""Let a slow file's independent tests spread over the xdist workers under `--dist loadfile`."""

import pytest

# `--dist loadfile` sends a whole file to one worker. These files' tests share no state, and together they take
# longer than the rest of their unit-test.yml shard on one worker, so each of their tests is a work unit of its own.
PER_TEST_FILES = frozenset({
    # ~150 schemas, 10-15 min on one CI worker: the harness-contracts shard's floor, past its job's 30-minute limit.
    "tests/unit/contracts_harness/test_c4_generative.py",
    # ~95 independent closed-loop simulations (2.6 min serial on a laptop, 8-10 on a CI worker under coverage): scheduled last
    # on one worker they ran past the modules shard's job limit. The terminal prints a row of dots only when 72 tests have
    # finished, so the remaining few looked like a silent hang for nine minutes.
    "tests/unit/services/resource_governor/qa/test_record_concurrency_sim.py",
    # 11 to 14 min each on one worker, longer than the rest of their job. Each test builds its own fakes and stores: no
    # module state and no fixture wider than a test.
    "tests/unit/connectors/sources/google/behaviour/test_drive_workspace_sync_behaviour.py",
    "tests/unit/connectors/sources/microsoft/behaviour/test_onedrive_sync_behaviour.py",
    "tests/unit/connectors/sources/microsoft/behaviour/test_sharepoint_folder_filter_behaviour.py",
    "tests/unit/modules/pipeline/test_followers_model.py",
    # Each case runs up to 55,000 orders of one world's steps. On one worker the file had not finished when its job was
    # cancelled at 30 minutes. Each case builds its own world: no module state and no fixture.
    "tests/unit/connectors/core/links/test_link_interleavings.py",
})


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config: pytest.Config, log: object) -> object | None:
    if config.getvalue("dist") != "loadfile":
        return None
    from xdist.scheduler import LoadFileScheduling

    class LoadFileExceptPerTestFiles(LoadFileScheduling):
        def _split_scope(self, nodeid: str) -> str:
            scope = super()._split_scope(nodeid)
            return nodeid if scope in PER_TEST_FILES else scope

    return LoadFileExceptPerTestFiles(config, log)
