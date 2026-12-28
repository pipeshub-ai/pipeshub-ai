"""The PgBouncer pools fit: per database, the pool sizes of the logins that use it add up to at most max_db_connections, and the
Knowledge Hub read service's alias is the same database as the one every other service uses."""

import configparser
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "docker-compose"


def _ini() -> configparser.ConfigParser:
    ini = configparser.ConfigParser(comment_prefixes=(";",), interpolation=None)
    ini.read(ROOT / "postgres" / "pgbouncer.ini")
    return ini


def _pool_sizes(ini: configparser.ConfigParser) -> dict[str, int]:
    return {login: int(re.fullmatch(r"pool_size=(\d+)", v.strip()).group(1)) for login, v in ini["users"].items()}  # type: ignore[union-attr]


def test_each_database_fits_its_cap() -> None:
    ini = _ini()
    cap = int(ini["pgbouncer"]["max_db_connections"])
    sizes = _pool_sizes(ini)
    # pipeshub: every login. pipeshub_kh: the connectors login only (the read service).
    assert sum(sizes.values()) <= cap, sizes
    assert sizes["pipeshub_connectors_login"] <= cap


def test_the_read_alias_is_the_same_database() -> None:
    dbs = _ini()["databases"]
    assert dbs["pipeshub_kh"] == dbs["pipeshub"] == "host=postgres port=5432 dbname=pipeshub"
    assert dbs["pipeshub_signin"] == dbs["pipeshub"] + " max_db_connections=12"      # the sign-in reads' alias: the same database, bounded


def test_the_read_service_reaches_the_alias_as_the_connectors_login() -> None:
    for name in ("docker-compose.postgres-only.yml", "docker-compose.postgres-docstore.yml"):
        text = (ROOT / name).read_text()
        kh = re.search(r"- PG_CORE_KH_READ_URL=postgresql://([a-z_]+):\$\{PG_CONNECTORS_PASSWORD:\?[^}]*\}@pgbouncer:6432/(\w+)\?sslmode=disable$", text, re.M)
        assert kh, name
        assert kh.groups() == ("pipeshub_connectors_login", "pipeshub_kh"), name


def test_every_service_reads_its_sign_in_through_the_alias() -> None:
    for name in ("docker-compose.postgres-only.yml", "docker-compose.postgres-docstore.yml"):
        assert re.search(r"^ +- PG_RESERVED_DATABASE=pipeshub_signin$", (ROOT / name).read_text(), re.M), name
