"""Dedicated trusted process for durable agent runs.

Run with ``python -m app.harness_main``. The process is disabled by deployment
configuration unless explicitly added as a worker service; it does not expose
an HTTP port and never starts a sandbox with its worker credential or attempt
tokens.

It claims runs from Node's queue (the Mongo run collection) into run slots
and runs each on ``RunDriver``; the message broker only wakes it. Its
container is ``HarnessServices``, not the query service's: it connects no
retrieval, graph, vector or LLM client until a run needs one (P0.9), though it
imports their code at start (C-17).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
from contextlib import suppress
from typing import TYPE_CHECKING

import app.utils.runtime_threads  # noqa: F401 - must precede all ML library imports
from app.core.envelope import configure_from_config as configure_envelope
from app.core.org_context import spawn_detached, spawn_in_request
from app.edition import check_runtime_settings
from app.harness.adapters.pipeshub_object_store import PipesHubBinaryObjectStore
from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.services import (
    ContainerServices,
    HarnessServices,
    close_services,
)
from app.harness.engines.worker import (
    PendingEngineKernel,
    carries_sign_ins,
    engine_runs_enabled,
    engine_worker,
    plan_engines,
    references_job,
)
from app.harness.inline import node_state_url
from app.harness.journal_node import NodeJournal
from app.harness.journal_node.credentials import ConfiguredWorkerCredential
from app.harness.livebus import RedisLiveBus
from app.harness.livebus_node import LiveSinks
from app.harness.mcp_hub.hub import process_mcp_hub
from app.harness.mcp_runner.process import process_mcp_runner
from app.harness.provider_gate import provider_admission
from app.harness.run_policy.live import worker_live_layer
from app.harness.run_policy.select import RunPolicies
from app.harness.run_usage import run_usage
from app.harness.sandbox.client import process_broker_client
from app.harness.supply_chain.revocations import RevocationRefresher, revocations_url
from app.harness.telemetry import harness_tracer
from app.harness.worker.capabilities import (
    WORKER_CAPABILITIES,
    advertised,
    code_execution_configured,
    log_capabilities,
)
from app.harness.worker.claimer import (
    DRAIN_S,
    DispatchHints,
    RunClaimer,
    preempt_min_slice_s,
    preempt_overcommit,
    run_slots,
)
from app.harness.worker.warmup import warm_up
from app.harness.workspace.node_store import node_child_workspaces
from app.modules.transformers.blob_storage import (
    close_shared_redis,
    close_shared_session,
)
from app.plugins import load_plugins
from app.services.messaging.config import ConsumerType, Topic, get_message_broker_type
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.utils import MessagingUtils
from app.utils import error_class
from app.utils.env_flags import validate_env_flags
from app.utils.gc_startup import freeze_startup_heap
from app.utils.loop_lag_monitor import loop_lag_monitor_from_env
from app.utils.process_hardening import mark_process_non_dumpable
from harness_core.access.token_count import preload_in_background
from harness_core.clock import SystemClock
from harness_core.driver import RunDriver
from harness_core.engines.durable.kernel import ENGINE
from harness_core.interactions import NoWakeup
from harness_core.logs import HarnessLog
from harness_core.models.transports.prompt_cache import check_prompt_cache_settings
from harness_core.priority import PreemptRequests
from harness_core.sandbox.ports import close_broker

# Stop at load on a setting this edition does not run.
check_runtime_settings()
check_prompt_cache_settings()

if TYPE_CHECKING:
    from app.harness.engines.org_references import BackgroundJob
    from harness_core.contracts.generated.worker_capabilities import WorkerCapabilities
    from harness_core.driver import RuntimeAssembler

WORKER_LEASE_MS = 60_000
WORKER_RENEW_MS = 20_000
WORKER_GROUP_ID = "agent-harness-workers"
# One group: a wake-up needs one projector, and any worker can project any partition (wake-ups are stateless).
MEMORY_INDEX_GROUP_ID = "memory_index_consumer_group"
WORKER_LOGGER = "app.harness.worker"

# Before anything is built: the harness's metric ports and its /metrics route come from the plug-ins (app.harness.plugin_metrics).
plugin_host = load_plugins("agent_harness_worker")


async def run_worker(
    *,
    assembler: RuntimeAssembler | None = None,
    driver_type: type[RunDriver] = RunDriver,
    lease_ms: int = WORKER_LEASE_MS,
    renew_ms: int = WORKER_RENEW_MS,
    capabilities: WorkerCapabilities = WORKER_CAPABILITIES,
    drain_s: float = DRAIN_S,
) -> None:
    """Serve runs until SIGINT or SIGTERM.

    Production passes no arguments, and imports the assembly's stack before
    it claims (``warm_up``). The L4 fault suite
    (integration-tests/harness/fault) runs this same composition with a
    scripted assembler (so nothing to warm), a recording driver, a short
    lease and drain bound and, for the mixed-release scenarios, another
    build's advertisement.
    """
    validate_env_flags()
    # The worker spawns STDIO MCP servers as the query service does (main #3887).
    mark_process_non_dumpable()
    # The budget's tokenizer for loop runs, loaded off the event loop while the worker starts (R14-LOOP).
    _ = preload_in_background()
    services = HarnessServices()
    logger = services.logger()  # the consumer's own logging
    worker_id = os.getenv("AGENT_HARNESS_WORKER_ID", f"{socket.gethostname()}-{os.getpid()}")
    run_services = ContainerServices(services)
    # The run hints and control-plane changes it consumes are signed envelopes (main #4703): without the key, an
    # enforcing deployment rejects every one of them as no_key.
    await configure_envelope(services.config_service())
    # Skill files live in blob storage (graph_store.py); every service that reads or writes skills needs this.
    from app.agents.agent_loop.skills.resource_blobs import (
        StorageSkillResourceBlobs,
        configure_skill_resource_blobs,
    )

    configure_skill_resource_blobs(StorageSkillResourceBlobs(services.config_service(), logger))
    # The worker writes to the main Redis (live bus, run hints, leases): one that evicts any key refuses to start (#6335).
    from app.modules.indexing.replay_set import check_main_redis_eviction_policy

    await check_main_redis_eviction_policy(services.config_service(), logger, "agent_harness_worker")
    # The engine kernel joins when the sandbox broker answers (`join_engines`, below): the chat's runs never wait for
    # it. A broker that never answered held every run for BROKER_WAIT_S at each start, and chat fell back to legacy.
    pending = PendingEngineKernel() if assembler is None and engine_runs_enabled() else None
    # Whether this worker carries a person's own sign-in needs its relay (SIGNGAP).
    live = await RedisLiveBus.create(services.config_service())
    advertises = capabilities is WORKER_CAPABILITIES

    def advertisement(*, engines: bool) -> WorkerCapabilities:
        return advertised(
            engines=engines, code=code_execution_configured(), signin=carries_sign_ins(relay=live is not None)
        )

    if advertises:
        # No `executor_engine` until the engines join: Node hands this worker none before then.
        capabilities = advertisement(engines=False)
    credentials = ConfiguredWorkerCredential(services.config_service())
    journal = NodeJournal(
        base_url=node_state_url(),
        credentials=credentials,
        role="dispatched",
        lease_ms=lease_ms,
        capabilities=capabilities,
    )
    sinks = LiveSinks(live, journal)
    clock = SystemClock()
    # What pinned runs are narrowed by while they run (CPD-6); nothing is joined or read until one is claimed.
    live_layer = worker_live_layer(services, base_url=node_state_url(), credentials=credentials, clock=clock)
    policies = RunPolicies(run_services, live=live_layer)
    # Without Redis a held approval still sees its decision, at the next journal poll.
    wakeup = live.interaction_wakeup() if live is not None else NoWakeup()
    # G-45: the claimer asks a background run to give its slot to a higher class; the kernels yield it at a boundary.
    overcommit = preempt_overcommit()
    preempt = PreemptRequests() if overcommit > 0 else None
    # G-45: the loop's own model calls take the same provider slots as engine calls at the model gateway.
    admission = await provider_admission(services.config_service(), clock)
    # MEM-V2 V1.3: the memory projector's host (production only: a scripted assembler is a test); its search also serves
    # each run's pre-run memory packet (memory v2 B1).
    memory = None
    if assembler is None:
        from app.modules.memory_index.host import (
            memory_index_host,  # the vector and embedding code only with the host (P0.9)
        )

        memory = memory_index_host(services, run_services, credentials, logger)
    driver = driver_type(
        journal=journal,
        assembler=assembler
        or PipesHubRuntimeAssembler(
            run_services,
            activity=sinks.activity(),
            policies=policies,
            admission=admission,
            memory_search=memory.host.searcher if memory is not None else None,
        ),
        clock=clock,
        live=sinks.chat,
        children=journal,
        child_workspaces=node_child_workspaces(journal),
        renew_interval_s=renew_ms / 1000,
        interactions=wakeup,
        # Stop reaches a model call or reads in flight over Redis (UX3); without Redis, at the next step.
        cancel_wakeup=live.interaction_wakeup() if live is not None else None,
        kernels={ENGINE: pending} if pending is not None else {},
        preempt=preempt,
        tracer=harness_tracer("worker"),
    )
    slots = run_slots()
    # Hears runs Node made claimable (LAT1); without Redis the poll alone claims.
    ready = live.run_ready_signal() if live is not None else None
    claimer = RunClaimer(
        journal=journal,
        driver=driver,
        worker_id=worker_id,
        slots=slots,
        clock=clock,
        drain_s=drain_s,
        ready=ready,
        preempt=preempt,
        overcommit=overcommit,
        min_slice_s=preempt_min_slice_s(),
    )
    config = await MessagingUtils.create_consumer_config(
        services,
        client_id=worker_id,
        group_id=WORKER_GROUP_ID,
        topics=[Topic.AGENT_RUN_EVENTS.value],
    )
    consumer = MessagingFactory.create_consumer(
        logger=logger,
        config=config,
        broker_type=get_message_broker_type(),
        consumer_type=ConsumerType.SIMPLE,
    )
    # MEM-V2 V1.3: the memory projector's wake-ups and reconcile round (production only: a scripted assembler is a test).
    memory_consumer = None
    if memory is not None:
        memory_consumer = MessagingFactory.create_consumer(
            logger=logger,
            config=await MessagingUtils.create_consumer_config(
                services,
                client_id=f"{worker_id}-memory-index",
                group_id=MEMORY_INDEX_GROUP_ID,
                topics=[Topic.MEMORY_INDEX_EVENTS.value],
            ),
            broker_type=get_message_broker_type(),
            consumer_type=ConsumerType.SIMPLE,
            dedupe=False,  # a wake-up is a stateless hint: no inbox row for it, an unsigned one least of all
        )
    log = HarnessLog.named(WORKER_LOGGER, workerId=worker_id, role="dispatched")
    # Before the first claim: a SIGTERM from then on drains (RU-1), however long the broker takes to join.
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):  # Windows
            loop.add_signal_handler(signum, stopped.set)
    # R41SUPPLY-FU-6: the stored revocation list is in force before the first claim verifies any release data; the
    # worker also fetches the published list and stores what is newer, for itself and the broker.
    revocations = RevocationRefresher(services.config_service(), url=revocations_url())
    await revocations.start()
    if assembler is None:
        # Before the first claim, so a fresh worker's first run (often a recovery) does not pay for it (C-17).
        await warm_up(log)
    serving = contextlib.AsyncExitStack()
    jobs: list[BackgroundJob] = []

    async def join_engines(pending: PendingEngineKernel) -> None:
        """The engines, once the sandbox broker answers: the kernel, its tool gateway, then the advertisement."""
        plan = await plan_engines(run_services)
        if plan is None:
            return
        try:
            engines = engine_worker(
                plan,
                services=run_services,
                journal=journal,
                clock=clock,
                objects=PipesHubBinaryObjectStore(await run_services.blob_store()),
                interactions=wakeup,
                renew_interval_s=renew_ms / 1000,
                activity=sinks.activity(),
                policies=policies,
                signin_relay=live.signin_relay() if live is not None else None,
                preempt=preempt,
                admission=admission,
            )
        except BaseException:
            await close_broker(plan.broker)
            raise
        # Pushed first, so its runs' shared clients close after the gateway stops serving them.
        _ = serving.push_async_callback(engines.aclose)
        # The proxy forwards engine runs' tool calls here: up before the first engine claim.
        await serving.enter_async_context(engines.serving())
        # WP84-FU-3: the admins' Git hosts screen shows an unwritable or full repository cache before any clone.
        from app.harness.repositories import publish_cache_status

        await publish_cache_status(services.config_service())
        pending.attach(engines.kernel)
        if advertises:
            joined = advertisement(engines=True)
            journal.advertise(joined)
            # A full worker sends no claim, and Node reads its features from claims: the claimer announces them.
            claimer.capabilities_changed()
            log_capabilities(log, joined)
        # C20.20: the org references' background work (an extension point), beside the runs; none here.
        fills = references_job(plan, journal, worker_id, clock)
        if fills is not None:
            fills.start()
            jobs.append(fills)
        log.info("worker.engines_joined", engines=sorted(r.version.kind for r in plan.releases))

    async def joining(pending: PendingEngineKernel) -> None:
        try:
            await join_engines(pending)
        except Exception as exc:  # the worker serves chat runs without engines, as when the broker never answers
            # Classified, with the stack for a bug, never the text: a broker's or a release's error can quote a URL.
            error_class.log_failure(
                logging.getLogger(WORKER_LOGGER),
                "worker.engines_unavailable",
                exc,
                include_error_text=False,
                reason="join_failed",
                workerId=worker_id,
                role="dispatched",
            )
    # The Tool Gateway's request metrics leave the process as every service's do (a plug-in's; none without one).
    await plugin_host.start(config_service=services.config_service(), logger=logger)
    # Everything imported and built so far lives as long as the process: no gen-2 collection walks it again (WP-77).
    _ = freeze_startup_heap(log)
    # Right before the first claim: what a run's model spend is recorded and checked as beyond its ledger account. From
    # here every exit, a startup step that fails included, reaches the ``finally`` below, which stops it.
    usage = run_usage()
    await usage.start(services.config_service())
    engines_joining = None
    stop = None
    # Every run, lease renewal and tool call here shares this loop: a step that holds it is logged, with its stack when long.
    loop_lag_monitor = loop_lag_monitor_from_env(logger, "harness")
    memory_tasks: tuple[asyncio.Task[object], ...] = ()
    # A run answers a person: indexing steps back on the model it uses.
    from app.services.llm_gateway.chat_presence import bind_and_watch_chat

    chat_watch = await bind_and_watch_chat(services.config_service(), logger)
    try:
        if loop_lag_monitor is not None:
            _ = loop_lag_monitor.start()
        claimer.start()
        log_capabilities(log, capabilities)
        # After the first claim can go out: the chat's runs start now, whatever the broker does.
        engines_joining = spawn_detached(joining(pending)) if pending is not None else None  # pyright: ignore[reportUnknownVariableType]
        log.info(
            "worker.started",
            slots=slots,
            leaseMs=lease_ms,
            livebus=sinks.transport,
        )
        # The worker serves by polling from here; hints only wake it, and joining a Kafka group takes seconds.
        hints = spawn_detached(consumer.start(DispatchHints(claimer).handle))
        if memory is not None and memory_consumer is not None:
            memory_tasks = (
                spawn_detached(memory_consumer.start(memory.host.wake_up_handler())),
                spawn_detached(memory.host.run(stopped)),
            )
        stop = spawn_in_request(stopped.wait())
        _ = await asyncio.wait({hints, stop}, return_when=asyncio.FIRST_COMPLETED)
        if hints.done() and (failure := hints.exception()) is not None:
            log.warning("worker.hints_unavailable", reason="broker_down_polling_only", errorType=type(failure).__name__)
        elif not hints.done():
            _ = hints.cancel()
        await stopped.wait()
    finally:
        try:
            if stop is not None:
                _ = stop.cancel()
            if engines_joining is not None:
                # A broker still waited for is given up; whatever already joined closes with `serving` below.
                _ = engines_joining.cancel()
                with suppress(asyncio.CancelledError):
                    await engines_joining
            try:
                for fills in jobs:
                    await fills.stop()
                await claimer.stop()
                # After the claimer: the runs it drained have recorded their spend.
                await usage.stop()
            finally:
                if chat_watch is not None:
                    await chat_watch.close()
                # Watched through the drain, when the last runs still share the loop; stopped even when the drain
                # raises or is cancelled, or the watchdog thread would outlive the loop.
                if loop_lag_monitor is not None:
                    loop_lag_monitor.stop()
            try:
                _ = await process_mcp_hub.aclose()
            except Exception as exc:
                log.warning("worker.mcp_hub_stop_failed", errorType=type(exc).__name__)
            try:
                _ = await process_mcp_runner.aclose()
            except Exception as exc:
                log.warning("worker.mcp_runners_stop_failed", errorType=type(exc).__name__)
            try:
                await process_broker_client.aclose()
            except Exception as exc:
                log.warning("worker.broker_client_stop_failed", errorType=type(exc).__name__)
            try:
                await consumer.stop()
            except Exception as exc:
                log.warning("worker.hints_stop_failed", errorType=type(exc).__name__)
            if memory is not None:
                await memory.stop(memory_consumer, memory_tasks, logger)
            await serving.aclose()
            await revocations.stop()
            await plugin_host.stop()
            try:
                await live_layer.aclose()
            except Exception as exc:
                log.warning("worker.live_layer_stop_failed", errorType=type(exc).__name__)
            if ready is not None:
                await ready.aclose()
            await sinks.aclose()
            await journal.aclose()
            if live is not None:
                await live.aclose()
            try:
                await close_shared_session()
                await close_shared_redis()
            except Exception as exc:
                log.warning("worker.blob_session_stop_failed", errorType=type(exc).__name__)
            log.info("worker.stopped")
        finally:
            # Last, and also when a step above raised: everything above may still read its settings.
            await close_services(services)


# Read by the agent-loop route checks: this main serves no FastAPI routes.
NO_HTTP_APP = "a queue worker; its runs are admitted by Node for a verified person"

if __name__ == "__main__":
    asyncio.run(run_worker())
