"""A read that raises (``get_config(raise_on_error=True)``) and cannot reach the store answers 503
(``ConfigStoreUnavailable``), never a 500. The store being unreachable is the same condition on a read as on a write.

Two places carry it: the service raises the 503 type, so a route that lets an ``HTTPException`` through answers 503;
and the installed handler answers a route's 500 raised from (or while handling) that outage as the 503, so a route that
ends in ``except Exception: raise HTTPException(500, ...)`` does too. A status a route chose on purpose is kept.
"""

import contextlib
import hashlib
import logging
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.middlewares.request_log import install_request_logging
from app.config.configuration_service import (
    ConfigStoreUnavailable,
    ConfigurationService,
    delete_config_confirmed,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.secret_unavailable_handler import install, store_outage_behind
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable
from app.utils.error_class import classify_error

log = logging.getLogger("get-config-store-unavailable")
KEY = "/services/toolsets/instances"
REQUEST_LOG = "app.api.middlewares.request_log"
READ_DETAIL = "The settings store couldn't be reached. Please try again in a moment."


def make() -> ConfigurationService:
    inner = InMemoryKeyValueStore(log)
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv)


def _down(*_args: object, **_kwargs: object) -> None:
    raise ConnectionError("Failed to get key: connection refused")


def _store_down(svc: ConfigurationService):  # noqa: ANN202
    return patch.object(type(svc.store.store), "get_key", new_callable=AsyncMock, side_effect=_down)


# ---- the service ----


async def test_a_raising_read_of_an_unreachable_store_is_503_not_500() -> None:
    svc = make()
    with _store_down(svc), pytest.raises(ConfigStoreUnavailable) as exc:
        await svc.get_config(KEY, default=[], raise_on_error=True)
    err = exc.value
    assert isinstance(err, HTTPException) and isinstance(err, ConnectionError)
    assert err.status_code == 503 and err.key == KEY
    # A read wrote nothing, so its answer doesn't speak of a change.
    assert err.detail == READ_DETAIL
    assert isinstance(err.__cause__, ConnectionError) and not isinstance(err.__cause__, ConfigStoreUnavailable)
    assert classify_error(err) == "unavailable"


async def test_a_plain_read_still_answers_its_default() -> None:
    svc = make()
    with _store_down(svc):
        assert await svc.get_config(KEY, default=[]) == []


async def test_a_failure_that_is_not_an_outage_keeps_its_type() -> None:
    svc = make()
    with patch.object(type(svc.store.store), "get_key", new_callable=AsyncMock, side_effect=ValueError("bug")), \
         pytest.raises(ValueError):
        await svc.get_config(KEY, raise_on_error=True)
    with patch.object(type(svc.store), "get_key", new_callable=AsyncMock, side_effect=SecretUnavailable(KEY, "wrong_key")), \
         pytest.raises(SecretUnavailable):
        await svc.get_config(KEY, raise_on_error=True)


async def test_a_delete_confirmed_by_a_read_that_fails_is_503() -> None:
    svc = make()
    with patch.object(type(svc.store), "delete_key", new_callable=AsyncMock, return_value=False), _store_down(svc), \
         pytest.raises(ConfigStoreUnavailable):
        await delete_config_confirmed(svc, KEY)


# ---- the handler ----


def _app(svc: ConfigurationService) -> FastAPI:
    """Installed in the services' order: request logging first, then these handlers (query_main, connectors_main)."""
    app = FastAPI()
    install_request_logging(app)
    install(app)

    async def read() -> object:
        return await svc.get_config(KEY, default=[], raise_on_error=True)

    @app.get("/let-through")
    async def let_through() -> object:
        return await read()

    @app.get("/caught-500")
    async def caught_500() -> object:
        try:
            return await read()
        except Exception as e:
            raise HTTPException(status_code=500, detail="Failed to access toolset instances.") from e

    @app.get("/caught-500-implicit")
    async def caught_500_implicit() -> object:
        try:
            return await read()
        except Exception:
            raise HTTPException(status_code=500, detail="Failed to access toolset instances.")  # noqa: B904

    @app.get("/caught-500-deep")
    async def caught_500_deep() -> object:
        try:
            try:
                return await read()
            except ConnectionError as e:
                raise RuntimeError("could not load") from e
        except Exception as e:
            raise HTTPException(status_code=500, detail="Failed") from e

    @app.get("/chose-404")
    async def chose_404() -> object:
        try:
            return await read()
        except Exception as e:
            raise HTTPException(status_code=404, detail="Not found") from e

    @app.get("/other-500")
    async def other_500() -> object:
        try:
            raise KeyError("a bug")
        except KeyError as e:
            raise HTTPException(status_code=500, detail="Internal error") from e

    @app.get("/handled-then-500")
    async def handled_then_500() -> object:
        with contextlib.suppress(ConnectionError):  # the route chose a fallback; a later, unrelated failure is its own 500
            await read()
        try:
            raise KeyError("a bug")
        except KeyError as e:
            raise HTTPException(status_code=500, detail="Internal error") from e

    @app.get("/ok")
    async def ok() -> object:
        return await read()

    return app


@pytest.mark.parametrize("route", ["/let-through", "/caught-500", "/caught-500-implicit", "/caught-500-deep"])
def test_a_route_that_reads_an_unreachable_store_answers_503(route: str, caplog: pytest.LogCaptureFixture) -> None:
    svc = make()
    caplog.set_level(logging.DEBUG, logger=REQUEST_LOG)
    with _store_down(svc), TestClient(_app(svc), raise_server_exceptions=False) as client:
        response = client.get(route)
    assert response.status_code == 503
    assert response.json() == {"detail": READ_DETAIL}
    # The request's line records the outage under its own class, not a server bug.
    ends = [r for r in caplog.records if r.getMessage() == "http.request.end"]
    assert len(ends) == 1
    assert ends[0].status == 503 and ends[0].error_class == "unavailable"


@pytest.mark.parametrize(
    ("route", "status"), [("/chose-404", 404), ("/other-500", 500), ("/handled-then-500", 500)],
)
def test_a_status_the_route_chose_or_an_unrelated_500_is_kept(route: str, status: int) -> None:
    svc = make()
    with _store_down(svc), TestClient(_app(svc), raise_server_exceptions=False) as client:
        assert client.get(route).status_code == status


def test_a_reachable_store_answers_as_before() -> None:
    svc = make()
    with TestClient(_app(svc)) as client:
        response = client.get("/ok")
    assert response.status_code == 200 and response.json() == []


def test_only_a_500_is_read_from_its_chain() -> None:
    outage = ConfigStoreUnavailable(KEY, read=True)
    for status, expected in ((500, outage), (502, None), (503, None), (409, None)):
        try:
            try:
                raise outage
            except ConfigStoreUnavailable as e:
                raise HTTPException(status_code=status) from e
        except HTTPException as http:
            assert store_outage_behind(http) is expected
    assert store_outage_behind(outage) is None
