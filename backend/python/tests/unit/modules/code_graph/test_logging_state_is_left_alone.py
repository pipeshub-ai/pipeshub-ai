"""The generated-world helpers do not change the process's logging for the tests that run after them.

``partition_worlds`` quietened the builder's warnings with ``logging.disable`` at import, which stayed in effect for every later test in the
same worker: the log-capturing tests of other directories saw no records (``test_arango_query_log``, ``test_neo4j_query_log``).
"""
from __future__ import annotations

import importlib
import logging
import sys


def test_importing_the_world_generators_leaves_logging_enabled() -> None:
    muted = logging.root.manager.disable          # what this directory's fixture set for the test
    logging.disable(logging.NOTSET)
    name = f"{__package__}.partition_worlds"
    saved = sys.modules.pop(name, None)           # the module object the other tests hold is put back after the fresh import
    try:
        importlib.import_module(name)
        assert logging.root.manager.disable == logging.NOTSET
    finally:
        logging.disable(muted)
        if saved is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = saved
