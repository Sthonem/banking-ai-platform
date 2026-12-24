"""What the services do while Kafka is not there, tried with a stand-in for Kafka."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiokafka.errors import KafkaConnectionError, KafkaTimeoutError, MessageSizeTooLargeError

from banking_common import kafka
from banking_common.events import build_event


class FakeKafka:
    """One topic with one consumer group. `away` says how often connecting or sending still fails, and with what."""

    def __init__(self, messages: tuple = (), away: tuple = ()) -> None:
        self.messages, self.away, self.committed = list(messages), list(away), 0
        self.clients: list[FakeClient] = []
        self.sent: list[tuple[str, dict]] = []

    def client(self, *args, **settings) -> "FakeClient":
        self.clients.append(FakeClient(self, settings))
        return self.clients[-1]


class FakeClient:
    def __init__(self, broker: FakeKafka, settings: dict) -> None:
        self.broker, self.settings, self.position, self.stopped = broker, settings, broker.committed, False

    async def start(self) -> None:
        if self.broker.away:
            raise self.broker.away.pop(0)

    async def stop(self) -> None:
        if self.settings.get("enable_auto_commit"):
            await asyncio.Event().wait()  # aiokafka waits for a last commit for ever, if Kafka is away
        self.stopped = True

    async def send_and_wait(self, topic: str, payload: dict) -> None:
        if self.broker.away:
            raise self.broker.away.pop(0)
        self.broker.sent.append((topic, payload))

    async def __aiter__(self):
        while self.position < len(self.broker.messages):
            self.position += 1
            yield SimpleNamespace(topic="txn.created", value=self.broker.messages[self.position - 1])
        await asyncio.Event().wait()  # no more messages, but the consumer stays

    async def commit(self) -> None:
        self.broker.committed = self.position


def as_message(number: int) -> bytes:
    fields = {"number": number}
    payload = {"user_id": uuid4(), "kyc_result_id": uuid4(), "status": "approved", "extracted_fields": fields}
    return json.dumps(build_event("user.kyc.completed", payload), default=str).encode()


def number_of(event: dict) -> int:
    return event["payload"]["extracted_fields"]["number"]


@pytest.fixture
def broker(monkeypatch):
    def start(**settings) -> FakeKafka:
        fake = FakeKafka(**settings)
        monkeypatch.setattr(kafka, "AIOKafkaProducer", fake.client)
        monkeypatch.setattr(kafka, "AIOKafkaConsumer", fake.client)
        monkeypatch.setattr(kafka, "RETRY_SECONDS", 0)
        return fake

    return start


def consume(handler, until) -> None:
    """Runs a consumer in the background, like the services, until something has happened, and cancels it."""

    async def run() -> None:
        task = asyncio.create_task(kafka.consume_forever(["txn.created"], "a-service", handler))
        async with asyncio.timeout(5):
            while not until():
                await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()

    asyncio.run(run())


def test_a_publisher_waits_until_kafka_is_there(broker):
    # The second error comes when Kafka goes away in the middle of connecting.
    fake = broker(away=[KafkaConnectionError(), ConnectionRefusedError()])
    publisher = kafka.KafkaPublisher()

    async def run() -> None:
        await publisher.start()
        await publisher.publish("txn.created", {"amount": 1})
        await publisher.stop()

    asyncio.run(run())

    assert fake.sent == [("txn.created", {"amount": 1})]
    assert [client.stopped for client in fake.clients] == [True, True, True]


def test_a_publisher_gives_up_when_kafka_does_not_come(broker, monkeypatch):
    fake = broker(away=[KafkaConnectionError()] * 100_000)
    monkeypatch.setattr(kafka, "WAIT_FOR_KAFKA_SECONDS", 0.05)

    with pytest.raises(KafkaConnectionError):
        asyncio.run(asyncio.wait_for(kafka.KafkaPublisher().start(), timeout=5))

    assert fake.clients and all(client.stopped for client in fake.clients)


def test_a_consumer_waits_until_kafka_is_there(broker):
    fake, handled = broker(messages=[as_message(1)], away=[KafkaConnectionError()] * 3), []

    async def handler(topic: str, payload: dict) -> None:
        handled.append(number_of(payload))

    consume(handler, until=lambda: handled)

    assert handled == [1]
    assert all(client.stopped for client in fake.clients)


def test_a_message_that_cannot_be_handled_goes_to_the_dead_letters_and_the_next_one_is_handled(broker):
    broken = b"no json \xff"
    fake, tries, handled = broker(messages=[broken, as_message(1), as_message(2)]), [], []

    async def handler(topic: str, payload: dict) -> None:
        tries.append(number_of(payload))
        if number_of(payload) == 1:
            raise ValueError("cannot be handled")
        handled.append(number_of(payload))

    consume(handler, until=lambda: handled)

    assert tries == [1, 1, 1, 2]
    assert [(topic, letter["raw_message"]) for topic, letter in fake.sent] == [
        ("txn.created.dlq", "no json \ufffd"),
        ("txn.created.dlq", json.loads(fake.messages[1])),
    ]


def test_a_new_consumer_takes_over_when_one_fails_and_no_message_is_lost(broker):
    fake, handled = broker(messages=[as_message(1), b"no json", as_message(2)]), []

    async def handler(topic: str, payload: dict) -> None:
        handled.append(number_of(payload))
        if number_of(payload) == 1:  # Kafka goes away, so the dead letter fails and then the first new consumer
            fake.away = [KafkaTimeoutError(), KafkaConnectionError()]

    consume(handler, until=lambda: 2 in handled)

    assert handled == [1, 2]
    assert [letter["raw_message"] for _, letter in fake.sent] == ["no json"]
    assert len(fake.clients) == 6  # three times a consumer and a producer for dead letters


def test_a_message_counts_as_done_only_after_it_was_handled(broker):
    fake, started = broker(messages=[as_message(1), as_message(2)]), []

    async def handler(topic: str, payload: dict) -> None:
        started.append(number_of(payload))
        if number_of(payload) == 2:
            await asyncio.Event().wait()  # still at work when the service stops

    consume(handler, until=lambda: 2 in started)

    assert fake.committed == 1


def test_a_message_too_large_for_the_dead_letters_does_not_block_the_next_one(broker, monkeypatch):
    fake, handled = broker(messages=[b"no json", as_message(1)]), []

    async def handler(topic: str, payload: dict) -> None:
        handled.append(number_of(payload))

    async def too_large(self, topic: str, payload: dict) -> None:
        raise MessageSizeTooLargeError

    monkeypatch.setattr(FakeClient, "send_and_wait", too_large)
    consume(handler, until=lambda: handled)

    assert (handled, fake.sent, fake.committed) == ([1], [], 2)
