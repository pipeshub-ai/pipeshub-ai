from typing import Optional

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import EventTypes
from app.connectors.core.sync.run_context import get_run_sync_id
from app.services.messaging.config import Topic
from app.services.messaging.interface.producer import IMessagingProducer
from app.utils.time_conversion import get_epoch_timestamp_in_ms


class KafkaService:
    """Messaging service for connectors that delegates to IMessagingProducer.

    Despite the name (kept for backward compatibility), this class now works
    with any IMessagingProducer implementation (Kafka or Redis Streams).
    """

    def __init__(
        self,
        config_service: ConfigurationService,
        logger,
        producer: Optional[IMessagingProducer] = None,
    ) -> None:
        self.config_service = config_service
        self.logger = logger
        self._producer = producer
        self._producer_started = False

    async def _ensure_producer(self) -> None:
        """Ensure the producer is initialized and started"""
        if self._producer is None:
            raise RuntimeError(
                "No messaging producer configured. "
                "Set producer via constructor or set_producer()."
            )
        if not self._producer_started:
            await self._producer.start()
            self._producer_started = True

    def set_producer(self, producer: IMessagingProducer) -> None:
        """Set the messaging producer (for deferred initialization)"""
        self._producer = producer
        self._producer_started = False

    async def publish_notification(self, notification: dict) -> bool:
        """Publish a Mongo notification-shaped document to the notification topic/stream."""
        try:
            await self._ensure_producer()
            payload = notification.get("payload")
            inner = payload.get("notification") if isinstance(payload, dict) else None
            source = inner if isinstance(inner, dict) else notification
            key = f"{source.get('type')}-{get_epoch_timestamp_in_ms()}"
            return await self._producer.send_message(  # type: ignore
                topic=Topic.NOTIFICATION.value,
                message=notification,
                key=key,
            )
        except Exception as e:
            self.logger.error(
                "Failed to publish notification to topic %s: %s",
                Topic.NOTIFICATION.value,
                str(e),
            )
            raise

    @staticmethod
    def _event_key(event: dict) -> str:
        payload = event.get("payload", {})
        # A membership refresh is keyed by its virtual record, as the sync that moves a record publishes it, so that two refreshes of one
        # record keep their order wherever the broker routes by key.
        if event.get("eventType") == EventTypes.SYNC_VECTOR_MEMBERSHIP.value and payload.get("virtualRecordId"):
            return str(payload["virtualRecordId"])
        record_id = payload.get("recordId")
        return str(record_id) if record_id else str(event.get("timestamp", ""))

    async def publish_events(self, topic: str, events: list[dict]) -> list[bool]:
        """
        Publish many events to one topic in a single batch.
        :return: Per-event success flags, in input order.
        """
        if not events:
            return []
        await self._ensure_producer()
        return await self._producer.send_messages(  # type: ignore
            topic,
            [(self._event_key(event), event) for event in events],
        )

    async def publish_event(self, topic: str, event: dict) -> bool:
        """
        Publish an event to a specified topic.
        :param topic: The topic/stream to publish to
        :param event: Dictionary containing the event data
        :return: True if successful, False otherwise
        """
        try:
            await self._ensure_producer()

            key = self._event_key(event)

            return await self._producer.send_message(  # type: ignore
                topic=topic,
                message=event,
                key=key,
            )
        except Exception as e:
            self.logger.error("Failed to publish event to topic %s: %s", topic, str(e))
            raise

    async def send_event_to_kafka(self, event_data) -> bool | None:
        """
        Send an event to the record-events topic.
        :param event_data: Dictionary containing file processing details
        """
        try:
            await self._ensure_producer()

            formatted_event = {
                "eventType": event_data.get("eventType", EventTypes.NEW_RECORD.value),
                "timestamp": get_epoch_timestamp_in_ms(),
                "payload": {
                    "orgId": event_data.get("orgId"),
                    "recordId": event_data.get("recordId"),
                    "virtualRecordId": event_data.get("virtualRecordId", None),
                    "recordName": event_data.get("recordName"),
                    "recordType": event_data.get("recordType"),
                    "version": event_data.get("recordVersion", 0),
                    "connectorName": event_data.get("connectorName"),
                    "origin": event_data.get("origin"),
                    "extension": event_data.get("extension"),
                    "mimeType": event_data.get("mimeType"),
                    "body": event_data.get("body"),
                    "createdAtTimestamp": event_data.get("createdAtSourceTimestamp"),
                    "updatedAtTimestamp": event_data.get("modifiedAtSourceTimestamp"),
                    "sourceCreatedAtTimestamp": event_data.get(
                        "createdAtSourceTimestamp"
                    ),
                    "runSyncId": event_data.get("runSyncId") or get_run_sync_id(),
                },
            }

            key = str(formatted_event["payload"]["recordId"])

            result = await self._producer.send_message(  # type: ignore
                topic=Topic.RECORD_EVENTS.value,
                message=formatted_event,
                key=key,
            )

            if result:
                self.logger.info(
                    "Record %s successfully produced to record-events",
                    formatted_event["payload"]["recordId"],
                )

            return result

        except Exception as e:
            self.logger.error("Failed to send event: %s", str(e))
            raise

    async def stop_producer(self) -> None:
        """Stop the producer and clean up resources"""
        if self._producer:
            try:
                await self._producer.cleanup()
                self.logger.info("Messaging producer stopped successfully")
            except Exception as e:
                self.logger.error(f"Error stopping messaging producer: {str(e)}")

    async def __aenter__(self) -> "KafkaService":
        await self._ensure_producer()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.stop_producer()
