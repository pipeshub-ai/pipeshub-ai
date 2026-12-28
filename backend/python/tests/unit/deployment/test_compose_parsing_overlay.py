"""The Compose parsing overlay shares the app's configuration store and lets a parse finish on stop."""

import pathlib

import yaml

COMPOSE = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "docker-compose"


def _env(service: dict) -> dict[str, str]:
    # A bare NAME passes the variable only when it is set: it carries no value to read here.
    return dict(item.split("=", 1) for item in service["environment"] if isinstance(item, str) and "=" in item)


def _services() -> tuple[dict, dict]:
    base = yaml.safe_load((COMPOSE / "docker-compose.yml").read_text())["services"]["pipeshub-ai"]
    parsing = yaml.safe_load((COMPOSE / "docker-compose.parsing.yml").read_text())["services"]["parsing"]
    return base, parsing


def test_parsing_reads_the_apps_redis_key_space_and_database() -> None:
    base, parsing = _services()
    for key in ("REDIS_KV_PREFIX", "REDIS_DB", "PIPESHUB_BLOCK_PRIVATE_ADDRESSES", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION", "AWS_DEFAULT_REGION", "OLLAMA_API_URL"):
        assert _env(parsing)[key] == _env(base)[key], key


def test_parsing_has_time_to_drain_before_the_kill() -> None:
    _, parsing = _services()
    assert "120s" in parsing["stop_grace_period"]


def test_parsing_is_healthy_only_when_docling_answers() -> None:
    _, parsing = _services()
    assert parsing["healthcheck"]["test"][-1].endswith("/health/ready")


def test_parsing_gets_every_redis_connection_setting_the_app_has() -> None:
    """Parsing reads the app's configuration store, so it needs the app's whole Redis setup (mode, cluster, TLS, user)."""
    base, parsing = _services()
    wanted = {key for key in _env(base) if key.startswith("REDIS_") and not key.startswith("REDIS_STREAMS_")}
    assert wanted <= set(_env(parsing)), sorted(wanted - set(_env(parsing)))
    for key in wanted:
        assert _env(parsing)[key] == _env(base)[key], key


def test_the_concurrency_settings_reach_the_containers_that_read_them() -> None:
    """Compose does not pass `.env` values into a container: each setting has to be listed."""
    overlay = yaml.safe_load((COMPOSE / "docker-compose.parsing.yml").read_text())["services"]
    assert "PARSING_SERVICE_CONCURRENCY" in _env(overlay["pipeshub-ai"])
    assert "PARSING_MAX_CONCURRENT" in _env(overlay["parsing"])


def test_the_drain_settings_reach_the_containers_that_read_them() -> None:
    """Indexing reads the hand-back limit; the parsing container reads when to answer a parse it is cutting."""
    base, parsing = _services()
    assert _env(base)["PARSE_DRAIN_REQUEUE_LIMIT"] == "${PARSE_DRAIN_REQUEUE_LIMIT:-}"
    assert _env(parsing)["PARSING_DRAIN_ANSWER_SECONDS"] == "${PARSING_DRAIN_ANSWER_SECONDS:-}"


def test_parsing_resolves_host_docker_internal_like_the_app() -> None:
    base, parsing = _services()
    assert "host.docker.internal:host-gateway" in base["extra_hosts"]
    assert "host.docker.internal:host-gateway" in parsing["extra_hosts"]


def test_page_ocr_settings_reach_the_parsing_container() -> None:
    """The PDF parser settings are listed for the parsing container, which does not inherit the app's environment."""
    base, parsing = _services()
    for key in ("PDF_PAGE_OCR_MAX_PAGES", "ENABLE_PDFPLUMBER_PROCESSOR", "PDF_DOCLING_MAX_PAGES"):
        assert key in _env(parsing), key
    assert "PDF_PAGE_OCR_MAX_PAGES" in _env(base)
    overlay = yaml.safe_load((COMPOSE / "docker-compose.parsing.yml").read_text())["services"]
    assert "PDF_PAGE_OCR_MAX_PAGES" in _env(overlay["pipeshub-ai"])
    assert "PDF_PAGE_OCR_MAX_PAGES" in (COMPOSE / "env.template").read_text()


def test_the_parsing_memory_limit_is_set_from_the_environment() -> None:
    _, parsing = _services()
    assert parsing["deploy"]["resources"]["limits"]["memory"] == "${PARSING_MEMORY_LIMIT:-8G}"


def test_the_integration_parsing_overlay_splits_parsing_off_the_app() -> None:
    """The page OCR container job's overlay points the app at a parsing container that reads the same settings."""
    services = yaml.safe_load((COMPOSE / "integration" / "docker-compose.integration.parsing.yml").read_text())["services"]
    app, parsing = _env(services["pipeshub-ai"]), _env(services["parsing"])
    assert app["USE_PARSING_SERVICE"] == "true" and app["PARSING_SERVICE_URL"] == "http://parsing:8092"
    assert parsing["PIPESHUB_ROLE"] == "parsing" and parsing["PARSING_SERVICE_PORT"] == "8092"
    for key in ("PDF_PAGE_OCR_MAX_PAGES", "ENABLE_PDFPLUMBER_PROCESSOR", "REDIS_KV_PREFIX", "SECRET_KEY"):
        assert key in parsing, key
    assert services["parsing"]["mem_limit"] == "${PARSING_MEMORY_LIMIT:-8G}"


def test_parsing_calls_the_apps_node_api_not_its_own_loopback() -> None:
    """A parsing container runs no Node API: the stored endpoints name Node as http://localhost:3000, which in that
    container is nothing, so it is given the app container's address (the service name on the Compose network)."""
    overlay = yaml.safe_load((COMPOSE / "docker-compose.parsing.yml").read_text())["services"]
    assert _env(overlay["parsing"])["PIPESHUB_NODE_ENDPOINT"] == "${PIPESHUB_NODE_ENDPOINT:-http://pipeshub-ai:3000}"
    assert "PIPESHUB_NODE_ENDPOINT" not in _env(overlay["pipeshub-ai"])
    # A trusted-network peer reaches only the paid-result routes the parsing container calls.
    paths = _env(overlay["pipeshub-ai"])["INTERNAL_ROUTES_TRUSTED_PATHS"]
    assert paths == "${INTERNAL_ROUTES_TRUSTED_PATHS:-/api/v1/document/internal/paid-results/}"
    integration = yaml.safe_load((COMPOSE / "integration" / "docker-compose.integration.parsing.yml").read_text())["services"]
    assert _env(integration["parsing"])["PIPESHUB_NODE_ENDPOINT"] == "http://pipeshub-ai:3000"
    # The app listens on 3000 in its container (the port it publishes and its own health check).
    base = yaml.safe_load((COMPOSE / "docker-compose.yml").read_text())["services"]["pipeshub-ai"]
    assert any(str(p).endswith(":3000") for p in base["ports"])
