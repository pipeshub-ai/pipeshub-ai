import asyncio
import os
import ssl
from time import monotonic
from typing import TYPE_CHECKING

import aiohttp  # type: ignore
from arango.exceptions import ServerVersionError  # type: ignore

from app.config.configuration_service import ConfigurationService
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import (
    DefaultEndpoints,
    HealthCheckConfig,
    config_node_constants,
)
from app.config.providers.etcd.etcd_env import etcd_store_config
from app.services.messaging.kafka.config.kafka_config import kafka_security_kwargs
from app.services.redis.config import RedisConnectionConfig
from app.services.redis.connection_provider_factory import get_redis_provider
from app.utils.env_utils import env_positive_int
from app.utils.error_class import error_text
from app.utils.http_client_events import aiohttp_tracing

if TYPE_CHECKING:
    from app.containers.container import BaseAppContainer

# The defaults of STARTUP_POLL_SECONDS, STARTUP_STALL_SECONDS and STARTUP_MAX_SECONDS in deployment/process_monitor.sh,
# which does not export them.
_STARTUP_POLL_SECONDS_DEFAULT = 2
_STARTUP_STALL_SECONDS_DEFAULT = 120
_STARTUP_MAX_SECONDS_DEFAULT = 900


def _startup_max_seconds() -> int:
    """The limit the process monitor applies: like its check_startup_limits, a setting below the one before it is
    unusable and its default is used. The monitor keeps the repaired value to itself, so it is worked out again here."""
    poll = env_positive_int("STARTUP_POLL_SECONDS", _STARTUP_POLL_SECONDS_DEFAULT)
    stall = env_positive_int("STARTUP_STALL_SECONDS", _STARTUP_STALL_SECONDS_DEFAULT)
    if stall < poll:
        stall = _STARTUP_STALL_SECONDS_DEFAULT
    longest = env_positive_int("STARTUP_MAX_SECONDS", _STARTUP_MAX_SECONDS_DEFAULT)
    return longest if longest >= stall else _STARTUP_MAX_SECONDS_DEFAULT


def _redis_error() -> type[Exception]:
    """redis-py's base error, or a stand-in nothing raises when the Redis client is not installed."""
    try:
        from redis.exceptions import RedisError  # type: ignore
    except ImportError:
        return type("RedisError", (Exception,), {})
    return RedisError


def arango_server_version(client: object, config: dict) -> str:
    """ArangoDB's version, asked through the app's own database (config ``db``): the app's own login has no access to
    _system. Before that database exists (root creates it at the first start) the question goes to _system."""
    name = config.get("db") or "_system"
    try:
        return client.db(name, username=config["username"], password=config["password"]).version()
    except ServerVersionError as e:
        if e.http_code != HttpStatusCode.NOT_FOUND.value or name == "_system":
            raise
        return client.db("_system", username=config["username"], password=config["password"]).version()


def _stored_connector_endpoint(endpoints: object) -> str:
    """The connector service's address in the stored endpoints document, or "" when it holds none."""
    stored = endpoints.get("connectors") if isinstance(endpoints, dict) else None
    endpoint = stored.get("endpoint") if isinstance(stored, dict) else None
    return endpoint.strip().rstrip("/") if isinstance(endpoint, str) else ""


def _unstored_connector_endpoint() -> str:
    """Where to look for the connector service before its address is stored: ``CONNECTOR_BACKEND`` (the address the
    Node app stores when it starts; the native launcher and the Compose files give it to the Python services too), else
    the default port."""
    return (os.getenv("CONNECTOR_BACKEND") or "").strip().rstrip("/") or DefaultEndpoints.CONNECTOR_ENDPOINT.value


class Health:

    @staticmethod
    async def system_health_check(container) -> None:
        """Health check method that verifies external services health"""
        logger = container.logger()
        logger.info("Starting system health check...")
        await Health.health_check_kv_store(container)
        await Health.health_check_arango(container)
        await Health.health_check_kafka(container)
        await Health.health_check_redis(container)
        await Health.health_check_vector_db(container)
        logger.info("External services health check passed")

    @staticmethod
    async def health_check_connector_service(container) -> None:
        """Wait for the connector service to answer /health, polling at a fixed interval.

        Raises once STARTUP_MAX_SECONDS have passed, also while a probe is unanswered. That is the limit
        deployment/process_monitor.sh gives the connector to start: a shorter wait here ends this service while the
        connector is still starting normally.
        """
        logger = container.logger()
        logger.info("Starting Connector service health check...")

        config_service: ConfigurationService = container.config_service()
        max_wait = _startup_max_seconds()
        retry_interval = HealthCheckConfig.CONNECTOR_HEALTH_CHECK_RETRY_INTERVAL_SECONDS.value
        deadline = monotonic() + max_wait
        attempt = 0
        connector_url = ""
        stored_endpoint = ""

        while True:
            attempt += 1
            try:
                # Read on every attempt: on a first start the Node app may not have stored the endpoints yet, and an
                # address chosen before it does is one this wait would otherwise keep probing until it gives up.
                async with asyncio.timeout(max(deadline - monotonic(), 0)):
                    endpoints = await config_service.get_config(config_node_constants.ENDPOINTS.value)
                # A store that cannot be read answers like one that holds no address: keep the address read before.
                stored_endpoint = _stored_connector_endpoint(endpoints) or stored_endpoint
                url = f"{stored_endpoint or _unstored_connector_endpoint()}/health"
                if url != connector_url:
                    if connector_url:
                        logger.info(f"Connector service address changed to {url}")
                    connector_url = url
                logger.debug(
                    f"Checking connector service health at endpoint: {connector_url} "
                    f"(attempt {attempt}, waiting up to {max_wait}s)"
                )

                # TODO: remove aiohttp dependency and use http client from sources module
                async with (
                    asyncio.timeout(max(deadline - monotonic(), 0)),
                    aiohttp.ClientSession(**aiohttp_tracing("health_probe")) as session,
                ):
                    async with session.get(connector_url) as response:
                        if response.status == HttpStatusCode.SUCCESS.value:
                            logger.info("Connector service health check passed")
                            return
                        else:
                            error_body = await response.text()
                            last_error_msg = (
                                f"Connector service health check failed with status "
                                f"{response.status}: {error_body}"
                            )
                            logger.warning(f"{last_error_msg}")

            except TimeoutError:
                last_error_msg = "Connector service health check failed: no answer in time"
                # Retried like a refused connection, until the deadline that may have ended it.
                logger.info(f"{last_error_msg}")
            except aiohttp.ClientError as e:
                last_error_msg = (
                    f"Connection error during connector service health check: {str(e)}"
                )
                # One attempt of the start-up wait for the connector service: retried below,
                # and logged at ERROR after the loop when every attempt has failed.
                logger.info(f"{last_error_msg}")
            except Exception as e:
                last_error_msg = f"Connector service health check failed: {str(e)}"
                logger.error(f"{last_error_msg}")

            if deadline - monotonic() <= retry_interval:
                break
            logger.info(f"Retrying connector service health check in {retry_interval} seconds...")
            await asyncio.sleep(retry_interval)

        # All attempts failed
        logger.error(f"{last_error_msg}")
        raise Exception(last_error_msg)

    @staticmethod
    async def health_check_kv_store(container) -> None:
        """Health check method that verifies KV store health based on KV_STORE_TYPE.

        Checks either etcd or Redis depending on the configured store type.
        """
        logger = container.logger()
        kv_store_type = (os.getenv("KV_STORE_TYPE") or "redis").lower()
        logger.info(f"Starting KV store health check (type: {kv_store_type})...")

        if kv_store_type == "postgres":
            await Health._health_check_postgres_kv_store(container)
        elif kv_store_type == "redis":
            await Health._health_check_redis_kv_store(container)
        else:
            # TODO: Remove health_check_etcd when all deployments migrate to Redis KV store
            await Health.health_check_etcd(container)

    @staticmethod
    async def _health_check_postgres_kv_store(container: "BaseAppContainer") -> None:
        """Waits for the PostgreSQL runtime tables (``platform.kv_entries``) to answer."""
        from app.config.providers.postgres_store import PostgresKeyValueStore

        logger = container.logger()
        store = PostgresKeyValueStore(lambda v: b"", lambda b: None)
        timeout = HealthCheckConfig.CONNECTOR_HEALTH_CHECK_MAX_RETRIES.value * 2.0
        if not await store.wait_for_connection(timeout=timeout):
            raise Exception("PostgreSQL KV store health check failed: platform.kv_entries is not reachable")
        logger.info("PostgreSQL KV store is healthy")

    @staticmethod
    async def _health_check_redis_kv_store(container) -> None:
        """Health check method that verifies Redis KV store health with retry logic.

        Uses environment variables directly to avoid circular dependency
        with config service (which depends on Redis as KV store).

        Retries connection with linear 1 second backoff before failing.
        """
        logger = container.logger()
        logger.info("Starting Redis KV store health check...")

        redis_host = os.getenv("REDIS_HOST", "localhost")
        redis_port = int(os.getenv("REDIS_PORT", "6379"))
        redis_password = os.getenv("REDIS_PASSWORD") or None
        redis_db = int(os.getenv("REDIS_DB", "0"))

        max_retries = HealthCheckConfig.CONNECTOR_HEALTH_CHECK_MAX_RETRIES.value
        last_error_msg = None

        for attempt in range(1, max_retries + 1):
            try:
                logger.debug(
                    f"Checking Redis KV store at: {redis_host}:{redis_port}, db={redis_db} "
                    f"(attempt {attempt}/{max_retries})"
                )

                provider = get_redis_provider(
                    RedisConnectionConfig.from_host_port(
                        host=redis_host, port=redis_port, password=redis_password, db=redis_db
                    )
                )
                # `get_client().ping()`, not `provider.ping()`: the provider
                # swallows the exception and returns False, which would make
                # every failure here read as the same useless message instead
                # of the connection error an operator needs.
                if not await provider.get_client().ping():
                    raise _redis_error()("Redis PING returned a falsy reply")
                logger.info("Redis KV store health check passed")
                return

            except _redis_error() as re:
                last_error_msg = f"Failed to connect to Redis KV store: {str(re)}"
                logger.warning(f"{last_error_msg}")
            except Exception as e:
                last_error_msg = f"Redis KV store health check failed: {str(e)}"
                logger.warning(f"{last_error_msg}")

            # If not the last attempt, wait before retrying with linear backoff
            if attempt < max_retries:
                logger.info("Retrying Redis KV store health check in 1 second...")
                await asyncio.sleep(1)

        # All attempts failed
        final_msg = last_error_msg or "Redis KV store health check failed after retries"
        logger.error(f"{final_msg}")
        raise Exception(final_msg)

    @staticmethod
    async def health_check_etcd(container) -> None:
        """Health check method that verifies etcd service health with retry logic.

        TODO: Remove this method when all deployments migrate to Redis KV store.
        """
        logger = container.logger()
        logger.info("Starting etcd health check...")

        etcd_url = os.getenv("ETCD_URL")
        if not etcd_url:
            error_msg = "ETCD_URL environment variable is not set"
            logger.error(f"{error_msg}")
            raise Exception(error_msg)

        # SEC-D-06: the bundled etcd accepts only TLS clients with this component's certificate.
        tls_context = None
        store_config = etcd_store_config()
        if store_config is not None and store_config.ca_cert:
            tls_context = ssl.create_default_context(cafile=store_config.ca_cert)
            tls_context.load_cert_chain(store_config.cert_cert, store_config.cert_key)

        max_retries = HealthCheckConfig.CONNECTOR_HEALTH_CHECK_MAX_RETRIES.value
        last_error_msg = None

        for attempt in range(1, max_retries + 1):
            try:
                logger.debug(
                    f"Checking etcd health at endpoint: {etcd_url}/health "
                    f"(attempt {attempt}/{max_retries})"
                )

                # TODO: remove aiohttp dependency and use http client from sources module
                async with aiohttp.ClientSession(**aiohttp_tracing("health_probe")) as session:
                    async with session.get(
                        f"{etcd_url}/health", timeout=aiohttp.ClientTimeout(total=5.0), ssl=tls_context or True
                    ) as response:
                        if response.status == HttpStatusCode.SUCCESS.value:
                            response_text = await response.text()
                            logger.info("etcd health check passed")
                            logger.debug(f"etcd health response: {response_text}")
                            return
                        else:
                            last_error_msg = (
                                f"etcd health check failed with status {response.status}"
                            )
                            logger.warning(f"{last_error_msg}")

            except aiohttp.ClientError as e:
                last_error_msg = f"Connection error during etcd health check: {str(e)}"
                logger.warning(f"{last_error_msg}")
            except Exception as e:
                last_error_msg = f"etcd health check failed: {str(e)}"
                logger.warning(f"{last_error_msg}")

            # If not the last attempt, wait before retrying with linear backoff
            if attempt < max_retries:
                logger.info("Retrying etcd health check in 1 second...")
                await asyncio.sleep(1)

        # All attempts failed
        final_msg = last_error_msg or "etcd health check failed after retries"
        logger.error(f"{final_msg}")
        raise Exception(final_msg)

    @staticmethod
    async def health_check_arango(container) -> None:
        """Health check method that verifies arango service health"""
        logger = container.logger()

        # Skip ArangoDB health check if using a different graph database
        data_store = os.getenv("DATA_STORE", "arangodb").lower()
        if data_store != "arangodb":
            logger.info(f"Skipping ArangoDB health check (DATA_STORE={data_store})")
            return

        logger.info("Starting ArangoDB health check...")
        try:
            # Get the config_service instance first, then call get_config
            config_service = container.config_service()
            arangodb_config = await config_service.get_config(
                config_node_constants.ARANGODB.value
            )
            logger.debug("Checking ArangoDB connection using ArangoClient")

            # Get the ArangoClient from the container
            client = await container.arango_client()

            # python-arango is a synchronous library; offload blocking calls
            # so the event loop stays responsive during startup health checks.
            server_version = await asyncio.to_thread(arango_server_version, client, arangodb_config)
            logger.info("ArangoDB health check passed")
            logger.debug(f"ArangoDB server version: {server_version}")

        except Exception as e:
            error_msg = f"ArangoDB health check failed: {str(e)}"
            logger.error(f"{error_msg}")
            raise Exception(error_msg)

    @staticmethod
    async def health_check_kafka(container) -> None:
        """Health check method that verifies message broker health (Kafka or Redis Streams)"""
        from app.services.messaging.config import (
            MessageBrokerType,
            get_message_broker_type,
        )
        logger = container.logger()
        broker_type = get_message_broker_type()
        logger.info(f"Starting message broker health check (type: {broker_type.value})...")

        if broker_type == MessageBrokerType.REDIS:
            await Health._health_check_redis_streams(container)
        elif broker_type == MessageBrokerType.POSTGRES:
            await Health._health_check_postgres_broker(container)
        else:
            await Health._health_check_kafka(container)

    @staticmethod
    async def _health_check_postgres_broker(container: "BaseAppContainer") -> None:
        """Waits for the work queue tables (``platform.queue_*``) to answer with this process's own login."""
        from app.services.pg_runtime import RuntimeDb

        logger = container.logger()
        deadline = asyncio.get_running_loop().time() + HealthCheckConfig.CONNECTOR_HEALTH_CHECK_MAX_RETRIES.value * 2.0
        rt = RuntimeDb()
        while True:
            try:
                db = await rt.db()
                async with db.runtime_uow() as tx:
                    await tx.fetchval("/* pipeshub:health.broker */ SELECT count(*) FROM (SELECT 1 FROM platform.queue_deliveries LIMIT 1) q")
                logger.info("PostgreSQL message broker is healthy")
                return
            except Exception as e:
                if asyncio.get_running_loop().time() > deadline:
                    raise Exception(f"PostgreSQL message broker health check failed: {e}") from e
                await asyncio.sleep(1)

    @staticmethod
    async def _health_check_redis_streams(container) -> None:
        """Health check for Redis Streams message broker"""
        logger = container.logger()
        try:
            config_service: ConfigurationService = container.config_service()
            redis_config = await config_service.get_redis_config()

            provider = get_redis_provider(
                RedisConnectionConfig.from_host_port(
                    host=redis_config.host,
                    port=redis_config.port,
                    password=redis_config.password,
                    db=redis_config.db,
                    tls=redis_config.tls,
                )
            )
            if not await provider.get_client().ping():
                raise _redis_error()("Redis PING returned a falsy reply")
            logger.info("Redis Streams message broker health check passed")
        except Exception as e:
            error_msg = f"Redis Streams health check failed: {str(e)}"
            logger.error(f"{error_msg}")
            raise Exception(error_msg)

    @staticmethod
    async def _health_check_kafka(container) -> None:
        """Health check for Kafka message broker"""
        logger = container.logger()
        consumer = None
        try:
            kafka_config = await container.config_service().get_config(
                config_node_constants.KAFKA.value
            )
            brokers = kafka_config["brokers"]
            logger.debug(f"Checking Kafka connection at: {brokers}")

            try:
                config = {
                    "bootstrap_servers": ",".join(brokers),
                    "group_id": "health_check_test",
                    "auto_offset_reset": "earliest",
                    "enable_auto_commit": True,
                }

                config.update(
                    kafka_security_kwargs(ssl_enabled=bool(kafka_config.get("ssl")), sasl=kafka_config.get("sasl"))
                )

                from aiokafka import (
                    AIOKafkaConsumer,  # type: ignore   # only when Kafka is the broker
                )

                consumer = AIOKafkaConsumer(**config)
                await consumer.start()

                try:
                    cluster_metadata = consumer._client.cluster
                    available_topics = list(cluster_metadata.topics())
                    logger.debug(f"Available Kafka topics: {available_topics}")
                except Exception as e:
                    logger.warning(f"Error getting Kafka cluster metadata: {error_text(e)}")
                    logger.debug("Basic Kafka connection test passed")

                logger.info("Kafka health check passed")

            except Exception as e:
                error_msg = f"Failed to connect to Kafka: {str(e)}"
                logger.error(f"{error_msg}")
                raise Exception(error_msg)

        except Exception as e:
            error_msg = f"Kafka health check failed: {str(e)}"
            logger.error(f"{error_msg}")
            raise
        finally:
            if consumer:
                try:
                    await consumer.stop()
                    logger.debug("Health check consumer stopped")
                except Exception as e:
                    logger.warning(f"Error stopping health check consumer: {error_text(e)}")

    @staticmethod
    async def health_check_redis(container) -> None:
        """Health check method that verifies redis service health with retry logic."""
        logger = container.logger()
        from app.services.redis.connection_provider_factory import default_redis_mode

        if default_redis_mode() in ("postgres", "inprocess"):
            logger.info("Skipping Redis health check (REDIS_MODE=%s: no Redis server)", default_redis_mode())
            return
        logger.info("Starting Redis health check...")

        max_retries = HealthCheckConfig.CONNECTOR_HEALTH_CHECK_MAX_RETRIES.value
        last_error_msg = None

        for attempt in range(1, max_retries + 1):
            try:
                config_service: ConfigurationService = container.config_service()
                redis_config = await config_service.get_redis_config()
                logger.debug(
                    f"Checking Redis connection at: {redis_config.host}:{redis_config.port} "
                    f"(attempt {attempt}/{max_retries})"
                )

                provider = get_redis_provider(
                    RedisConnectionConfig.from_host_port(
                        host=redis_config.host,
                        port=redis_config.port,
                        password=redis_config.password,
                        db=redis_config.db,
                        tls=redis_config.tls,
                    )
                )
                if not await provider.get_client().ping():
                    raise _redis_error()("Redis PING returned a falsy reply")
                logger.info("Redis health check passed")
                return

            except _redis_error() as re:
                last_error_msg = f"Failed to connect to Redis: {str(re)}"
                logger.warning(f"{last_error_msg}")
            except Exception as e:
                last_error_msg = f"Redis health check failed: {str(e)}"
                logger.warning(f"{last_error_msg}")

            # If not the last attempt, wait before retrying with linear backoff
            if attempt < max_retries:
                logger.info("Retrying Redis health check in 1 second...")
                await asyncio.sleep(1)

        # All attempts failed
        final_msg = last_error_msg or "Redis health check failed after retries"
        logger.error(f"{final_msg}")
        raise Exception(final_msg)

    @staticmethod
    async def health_check_vector_db(container) -> None:
        """Health check method that verifies vector db service health using provider health_check()."""
        logger = container.logger()
        logger.info("Starting vector db service health check...")
        try:
            if not hasattr(container, "vector_db_service"):
                logger.info(
                    "vector_db_service not available in this container, skipping health check"
                )
                return

            vector_db_service = await container.vector_db_service()
            provider_name = vector_db_service.get_service_name()

            from app.services.vector_db.models import HealthStatus
            result = await vector_db_service.health_check()

            if result.status == HealthStatus.HEALTHY:
                logger.info(
                    f"Vector DB ({provider_name}) is healthy! "
                    f"version={result.server_version}, latency={result.latency_ms}ms, "
                    f"message={result.message}"
                )
            else:
                error_msg = (
                    f"Vector DB ({provider_name}) health check returned "
                    f"status={result.status.value}: {result.message}"
                )
                logger.error(f"{error_msg}")
                raise Exception(error_msg)
        except Exception as e:
            error_msg = f"Vector DB health check failed: {str(e)}"
            logger.error(f"{error_msg}")
            raise
