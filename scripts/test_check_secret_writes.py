"""A secret-bearing key is only written through ``update_config``: the check flags every other write, however the read
before it was written (a helper, ``suppress``, a narrow ``except``, ``finally``, ``gather``, an alias, a raw client).

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_secret_writes as check  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

HELPER = """
async def _read_apps(cs):
    try:
        return await cs.get_config("/services/oauth/x", default=[])
    except Exception:
        return []

async def helper(cs):
    apps = await _read_apps(cs)
    await cs.set_config("/services/oauth/x", apps + [1])
"""
SUPPRESS = """
import contextlib
async def suppress(cs):
    apps = []
    with contextlib.suppress(Exception):
        apps = await cs.get_config("/services/oauth/x", default=[])
    await cs.set_config("/services/oauth/x", apps + [1])
"""
NARROW = """
async def narrow(cs):
    try:
        apps = await cs.get_config("/services/oauth/x", default=[])
    except SecretUnavailable:
        apps = []
    await cs.set_config("/services/oauth/x", apps + [1])
"""
FINALLY = """
async def fin(cs):
    apps = []
    try:
        apps = await cs.get_config("/services/oauth/x", default=[])
    except Exception:
        apps = []
    finally:
        await cs.set_config("/services/oauth/x", apps + [1])
"""
GATHER = """
import asyncio
async def gathered(cs):
    (apps,) = await asyncio.gather(cs.get_config("/services/oauth/x"), return_exceptions=True)
    if isinstance(apps, BaseException):
        apps = []
    await cs.set_config("/services/oauth/x", apps + [1])
"""
ALIAS = """
async def aliased(cs):
    read = cs.get_config
    try:
        apps = await read("/services/oauth/x")
    except Exception:
        apps = []
    await cs.set_config("/services/oauth/x", apps + [1])
"""
RAW_CLIENT = """
async def raw(cs, redis):
    try:
        apps = await cs.get_config("/services/oauth/x")
    except Exception:
        apps = []
    await redis.set("/services/oauth/x", str(apps))
"""
STORE_DIRECT = """
async def direct(cs):
    await cs.store.create_key("/services/oauth/x", [1])
"""
PLAINTEXT_OK = """
async def flag(cs):
    await cs.set_config(config_node_constants.ENDPOINTS.value, {})
    await cs.set_config("/services/x/lock", {"held": 1}, ttl_seconds=30)
"""
PRIMITIVE_OK = """
async def ok(cs):
    await cs.update_config("/services/oauth/x", lambda current: [*current, 1], default=[])
    await cs.create_config_if_absent("/services/oauth/y", [1])
"""


class TestSecretWrites(unittest.TestCase):
    def test_every_evasion_of_a_read_hunting_rule_is_flagged(self) -> None:
        for name, source in {
            "helper": HELPER,
            "suppress": SUPPRESS,
            "narrow": NARROW,
            "finally": FINALLY,
            "gather": GATHER,
            "alias": ALIAS,
            "raw client": RAW_CLIENT,
            "direct store call": STORE_DIRECT,
        }.items():
            with self.subTest(name):
                self.assertTrue(check.scan_source(source, "app/x.py"), name)

    def test_plaintext_keys_leases_and_the_primitive_are_not_flagged(self) -> None:
        self.assertEqual(check.scan_source(PLAINTEXT_OK, "app/x.py"), [])
        self.assertEqual(check.scan_source(PRIMITIVE_OK, "app/x.py"), [])

    def test_a_migration_marker_named_by_a_module_constant_is_plaintext(self) -> None:
        source = (
            'FLAG_KEY = "/migrations/some_audit"\n'
            "async def save(cs):\n"
            '    await cs.set_config(FLAG_KEY, {"done": True})\n'
            '    await cs.set_config("/migrations/other", {"done": True})\n'
        )
        self.assertEqual(check.scan_source(source, "app/x.py"), [])

    def test_a_secret_key_named_by_a_module_constant_or_a_rebound_name_is_still_flagged(self) -> None:
        secret = 'KEY = "/services/oauth/x"\nasync def save(cs):\n    await cs.set_config(KEY, {})\n'
        rebound = 'KEY = "/migrations/x"\nKEY = "/services/oauth/x"\nasync def save(cs):\n    await cs.set_config(KEY, {})\n'
        self.assertTrue(check.scan_source(secret, "app/x.py"))
        self.assertTrue(check.scan_source(rebound, "app/x.py"))

    def test_the_configuration_layer_is_exempt(self) -> None:
        self.assertEqual(check.scan_source(HELPER, "app/config/configuration_service.py"), [])

    def test_the_tree_matches_its_baseline(self) -> None:
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "check_secret_writes.py"), str(ROOT / "backend" / "python" / "app")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stdout)


if __name__ == "__main__":
    unittest.main()
