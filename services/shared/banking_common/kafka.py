import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.errors import KafkaConnectionError, KafkaError, MessageSizeTooLargeError

from banking_common.config import get_settings
from banking_common.events import build_event, parse_event
from banking_common.metrics import event_failures_total

logger = logging.getLogger(__name__)

RETRY_SECONDS = 3
WAIT_FOR_KAFKA_SECONDS = 120


def _new_producer() -> AIOKafkaProducer:
    return AIOKafkaProducer(
        bootstrap_servers=get_settings().kafka_bootstrap_servers,
        value_serializer=lambda value: json.dumps(value, default=str).encode("utf-8"),
    )


class KafkaPublisher:
    def __init__(self) -> None:
        self._producer: AIOKafkaProducer | None = None

    async def start(self) -> None:
        """Waits for Kafka, because a service can be back before it, for example after `docker compose restart`."""
        give_up_at = time.monotonic() + WAIT_FOR_KAFKA_SECONDS
        while self._producer is None:
            producer = _new_producer()
            try:
                await producer.start()
                self._producer = producer
            except (KafkaError, OSError):
                await producer.stop()
                if time.monotonic() >= give_up_at:
                    raise
                logger.warning("Kafka is not there yet, trying again in %s seconds", RETRY_SECONDS)
                await asyncio.sleep(RETRY_SECONDS)

    async def stop(self) -> None:
        if self._producer:
            await self._producer.stop()

    async def publish(self, topic: str, payload: dict[str, Any]) -> None:
        if self._producer is None:
            raise RuntimeError("Kafka producer is not started")
        await self._producer.send_and_wait(topic, payload)

    async def publish_event(
        self,
        topic: str,
        event_type: str,
        payload: dict[str, Any],
        correlation_id: str | None = None,
    ) -> None:
        await self.publish(topic, build_event(event_type, payload, correlation_id))


async def consume_forever(
    topics: list[str],
    group_id: str,
    handler: Callable[[str, dict[str, Any]], Awaitable[None]],
    *,
    max_retries: int = 3,
    dlq_suffix: str = ".dlq",
) -> None:
    """Hands every message to the handler until the task is cancelled.

    It runs in the background, where nobody would notice its end. So when the consumer fails, for example because Kafka
    is not there yet, a new one takes over.
    """
    while True:
        try:
            await _consume(topics, group_id, handler, max_retries, dlq_suffix)
        except Exception as exc:
            logger.error(
                "Consumer %s failed, starting again in %s seconds: %r",
                group_id,
                RETRY_SECONDS,
                exc,
                exc_info=not isinstance(exc, KafkaConnectionError),
            )
        await asyncio.sleep(RETRY_SECONDS)


async def _consume(
    topics: list[str],
    group_id: str,
    handler: Callable[[str, dict[str, Any]], Awaitable[None]],
    max_retries: int,
    dlq_suffix: str,
) -> None:
    consumer = AIOKafkaConsumer(
        *topics,
        bootstrap_servers=get_settings().kafka_bootstrap_servers,
        group_id=group_id,
        auto_offset_reset="earliest",
        # A message is committed below, once it is done. With auto-commit it would count as done as soon as it arrives,
        # and stop() would wait for a last commit for ever while Kafka is away.
        enable_auto_commit=False,
    )
    dlq_producer = _new_producer()
    try:
        await consumer.start()
        await dlq_producer.start()
        async for message in consumer:
            event_type = "unknown"
            payload: Any = message.value
            try:
                payload = message.value.decode("utf-8", errors="replace")
                payload = json.loads(payload)
                envelope, _payload = parse_event(payload)
                event_type = envelope.event_type
                for attempt in range(1, max_retries + 1):
                    try:
                        await handler(message.topic, payload)
                        break
                    except Exception:
                        if attempt == max_retries:
                            raise
                        logger.exception("Kafka handler retry topic=%s attempt=%s", message.topic, attempt)
            except Exception as exc:
                event_failures_total.labels(topic=message.topic, event_type=event_type).inc()
                logger.exception("Kafka handler failed topic=%s event_type=%s", message.topic, event_type)
                try:
                    await dlq_producer.send_and_wait(
                        f"{message.topic}{dlq_suffix}",
                        {
                            "source_topic": message.topic,
                            "error": str(exc),
                            "raw_message": payload,
                        },
                    )
                except MessageSizeTooLargeError:
                    logger.error("Message is too large for a dead letter and dropped topic=%s", message.topic)
            await consumer.commit()
    finally:
        await consumer.stop()
        await dlq_producer.stop()
