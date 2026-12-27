"""process_monitor.sh gives a process its own PostgreSQL login only when that process's login is set."""

import pathlib
import re
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "process_monitor.sh"
SHOW = 'printf "%s|%s|%s" "${PG_RUNTIME_SERVICE-}" "${PG_CORE_URL-}" "${PG_POOL_MAX-}"'


def _env_after(service: str, env: dict[str, str], show: str = SHOW) -> str:
    """The process env after use_own_pg_login, run alone (the script itself starts its monitor loop when sourced)."""
    text = SCRIPT.read_text()
    fn = re.search(r"^use_own_pg_login\(\) \{\n.*?^\}\n", text, re.S | re.M)
    hide = re.search(r"^export -n PG_CORE_QUERY_URL .*$", text, re.M)
    assert fn and hide, "use_own_pg_login or the export -n line not found in process_monitor.sh"
    out = subprocess.run(
        ["bash", "-c", f"{hide.group(0)}\n{fn.group(0)}\n(use_own_pg_login {service}; {show})"],
        env={"PATH": "/usr/bin:/bin", **env}, capture_output=True, text=True, check=True,
    )
    return out.stdout


SHARED = {"PG_CORE_URL": "postgresql://shared", "PG_POOL_MAX": "10"}


@pytest.mark.parametrize("service", ["query", "indexing", "connectors"])
def test_a_process_without_its_own_login_keeps_the_shared_settings(service: str) -> None:
    # Another process's login is set: this one must not pick it up, nor any role.
    other = {"PG_CORE_CONNECTORS_URL": "postgresql://connectors"} if service != "connectors" else {"PG_CORE_QUERY_URL": "postgresql://q"}
    assert _env_after(service, {**SHARED, **other}) == "|postgresql://shared|10"


def test_a_process_with_its_own_login_uses_it_as_its_role_with_its_pool_size() -> None:
    env = {**SHARED, "PG_CORE_QUERY_URL": "postgresql://query", "PG_QUERY_POOL_MAX": "4"}
    assert _env_after("query", env) == "query|postgresql://query|4"


def test_its_own_login_without_a_pool_size_keeps_the_shared_pool_size() -> None:
    assert _env_after("indexing", {**SHARED, "PG_CORE_INDEXING_URL": "postgresql://idx"}) == "indexing|postgresql://idx|10"


def test_a_child_inherits_only_its_own_login() -> None:
    env = {**SHARED, "PG_CORE_QUERY_URL": "postgresql://query", "PG_CORE_INDEXING_URL": "postgresql://idx"}
    # what the started process sees: env(1) lists exported variables only
    seen = _env_after("query", env, show="env | grep ^PG_CORE_ | sort")
    assert seen.split() == ["PG_CORE_URL=postgresql://query"]


def test_each_python_service_start_line_uses_it() -> None:
    text = SCRIPT.read_text()
    for service, module in (("indexing", "indexing_main"), ("connectors", "connectors_main"), ("query", "query_main")):
        assert f"(use_own_pg_login {service}; exec python -m app.{module}) &" in text
    # the configuration-only services take the key-value login but keep their own capacity name; nothing starts a
    # Python service on the shared one
    for name in ("embedding", "docling"):
        assert f"(use_own_pg_login kv; PIPESHUB_SERVICE={name} exec python -m app.{name}_main) &" in text
    for name in ("parsing", "extraction"):
        port = name.upper()
        assert (f"(use_own_pg_login kv; PIPESHUB_SERVICE={name} {port}_SERVICE_PORT=${{{port}_PORT}} "
                f"exec python -m app.{name}_main) &") in text
    # the harness worker and model gateway connect as the connectors role (platform_0012 grants it their keys; no role is named
    # after them, so their own login would name a role that does not exist); the worker's vector store alone takes indexing's
    assert "(use_own_pg_login connectors; PIPESHUB_SERVICE=model_gateway exec python -m app.model_gateway_main) &" in text
    assert ("(use_own_pg_login connectors; use_indexing_vector_login; PIPESHUB_SERVICE=harness exec python -m app.harness_main) &"
            in text)
    assert not re.search(r"^\s*(\w+=\S+ )*python -m app\.", text, re.M)


def test_the_configuration_only_services_use_the_key_value_login_and_role() -> None:
    env = {**SHARED, "PG_CORE_KV_URL": "postgresql://kv", "PG_CORE_QUERY_URL": "postgresql://query"}
    assert _env_after("kv", env) == "kv|postgresql://kv|10"
    assert _env_after("kv", env, show="env | grep ^PG_CORE_ | sort").split() == ["PG_CORE_URL=postgresql://kv"]


def test_the_pgvector_store_uses_the_same_login_as_the_process() -> None:
    env = {**SHARED, "PG_CORE_QUERY_URL": "postgresql://query", "PGVECTOR_DSN": "postgresql://other"}
    assert _env_after("query", env, show='printf "%s" "${PGVECTOR_DSN-}"') == "postgresql://query"


def test_a_process_without_its_own_login_gets_no_pgvector_login() -> None:
    assert _env_after("query", SHARED, show='printf "%s" "${PGVECTOR_DSN-}"') == ""


def _harness_env(env: dict[str, str]) -> str:
    text = SCRIPT.read_text()
    fns = "".join(re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M).group(0)
                  for name in ("use_own_pg_login", "use_indexing_vector_login"))
    hide = re.search(r"^export -n PG_CORE_QUERY_URL .*$", text, re.M).group(0)
    show = 'printf "%s|%s|%s" "${PG_RUNTIME_SERVICE-}" "${PG_CORE_URL-}" "${PGVECTOR_DSN-}"'
    log = "log() { printf 'LOG:%s|' \"$*\"; }"
    return subprocess.run(["bash", "-c", f"{hide}\n{log}\n{fns}\n(use_own_pg_login connectors; use_indexing_vector_login; {show})"],
                          env={"PATH": "/usr/bin:/bin", **env}, capture_output=True, text=True, check=True).stdout


def test_the_harness_workers_vector_store_takes_the_indexing_login_and_nothing_else_does() -> None:
    """The memory projector writes vectors, and the vector write functions admit one writer role (indexing)."""
    env = {**SHARED, "PG_CORE_CONNECTORS_URL": "postgresql://conn", "PG_CORE_INDEXING_URL": "postgresql://idx"}
    assert _harness_env(env) == "connectors|postgresql://conn|postgresql://idx"


def test_without_an_indexing_login_the_harness_keeps_its_own_for_vectors() -> None:
    assert _harness_env({**SHARED, "PG_CORE_CONNECTORS_URL": "postgresql://conn"}) == "connectors|postgresql://conn|postgresql://conn"


def test_on_pgvector_a_missing_indexing_login_is_said_at_start() -> None:
    out = _harness_env({**SHARED, "PG_CORE_CONNECTORS_URL": "postgresql://conn", "VECTOR_DB_TYPE": "pgvector"})
    assert out.startswith("LOG:WARNING: PG_CORE_INDEXING_URL is not set") and out.endswith("|connectors|postgresql://conn|postgresql://conn")
