"""The Box connector, its data source and the agent toolset import and build on the shipped SDK, with nothing patched.

A fresh interpreter, so no other test's patch or stand-in module can hide a missing import.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[5]

BUILD = r'''
import asyncio
import importlib.metadata
import logging
from types import SimpleNamespace

from app.agents.actions.box.box import Box
from app.connectors.sources.box.connector import BoxConnector
from app.sources.client.box.box import BoxClient, BoxTokenConfig

assert importlib.metadata.version("boxsdk").split(".")[0] == "10", importlib.metadata.version("boxsdk")


class Config:
    async def get_config(self, path, default=None, **_):
        return {"auth": {"clientId": "cid", "clientSecret": "secret", "enterpriseId": "ent-1"}}


async def main():
    processor = SimpleNamespace(org_id="org-1")
    connector = BoxConnector(logging.getLogger("box"), processor, SimpleNamespace(), Config(), "box-1", "team", "u-1")
    assert await connector.init()
    assert connector.data_source.for_user("u-2").as_user == "u-2"
    assert connector._executor._max_workers == BoxConnector.MAX_CONCURRENCY + 4
    await connector.cleanup()
    assert connector.data_source is None and connector._executor is None

    tools = Box(await BoxClient.build_with_config(BoxTokenConfig(token="t")))
    tools.shutdown()


asyncio.run(main())
print("built")
'''


@pytest.mark.timeout(180)
def test_box_modules_import_and_build_with_nothing_patched() -> None:
    result = subprocess.run(
        [sys.executable, "-c", BUILD], cwd=BACKEND, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout.strip().endswith("built")


SIDE_EFFECTS = r'''
import logging, socket, ssl, warnings
import requests, urllib3

def shared_state():
    return (list(logging.root.handlers), logging.root.level, list(warnings.filters), requests.Session.send,
            requests.adapters.HTTPAdapter.send, socket.getdefaulttimeout(), ssl.create_default_context,
            urllib3.connectionpool.HTTPConnectionPool.urlopen)

before = shared_state()
import box_sdk_gen  # noqa: E402,F401
from box_sdk_gen import BoxCCGAuth, BoxClient, CCGConfig  # noqa: E402,F401
changed = [i for i, (a, b) in enumerate(zip(before, shared_state())) if a != b]
print("changed", changed)
'''


@pytest.mark.timeout(120)
def test_importing_box_s_sdk_changes_nothing_other_connectors_share() -> None:
    """No logging setup, warnings filter, patched requests or urllib3 call, socket timeout or TLS context factory."""
    result = subprocess.run([sys.executable, "-c", SIDE_EFFECTS], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip() == "changed []"

