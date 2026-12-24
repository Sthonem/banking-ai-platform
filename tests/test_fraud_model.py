"""The trained model: from the invented customers that it learns from to the alert that fraud-ai-service sends."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import joblib
import numpy as np
import pytest

from banking_common.config import get_settings
from banking_common.events import build_event
from banking_common.fraud import LONGEST_PAUSE, model_scores, score_with_reasons, validate_model_artifact
from banking_common.models import FraudScore, Transaction
from scripts import train_fraud_model
from scripts.train_fraud_model import START, Payment, as_the_service_sees_them, own_payments, stolen_payments

DAY = 24 * 60
# Payments as (minutes after the start, amount, place, device). The last one is the one that counts.
EVERYDAY = {
    "first purchase of a new customer": [(0, 100, "home", "phone")],
    "first purchase of 1000": [(0, 1000, "home", "phone")],
    "groceries a day later": [(0, 90, "home", "phone"), (DAY, 80, "home", "phone")],
    "1200 after nine days": [(0, 90, "home", "phone"), (9 * DAY, 1200, "home", "phone")],
    "new phone": [(0, 90, "home", "phone"), (DAY, 90, "home", "new phone")],
    "another district after ten minutes": [(0, 90, "home", "phone"), (10, 60, "market", "phone")],
    "a hotel on a journey": [(0, 90, "home", "phone"), (DAY, 1000, "Izmir", "phone")],
    "three quick purchases": [(0, 60, "home", "phone"), (1, 40, "home", "phone"), (3, 25, "home", "phone")],
}
THEFTS = {
    "the demo: 9500 from a new customer": ([(0, 9500, "Berlin", "new-device-001")], "amount"),
    "9500 from an unknown phone": ([(0, 90, "home", "phone"), (DAY, 9500, "home", "thief's phone")], "amount"),
    "another phone in another place after ten minutes": (
        [(0, 90, "home", "phone"), (10, 900, "Berlin", "thief's phone")],
        "time_since_last_txn",
    ),
    "twelve payments of 300 in four minutes": (
        [(0, 90, "home", "phone"), *[(DAY + i / 3, 300, "home", "thief's phone") for i in range(12)]],
        "txn_count_5min",
    ),
    "testing a stolen card": (
        [(0, 90, "home", "phone"), *[(DAY + i / 12, 5, "home", "thief's phone") for i in range(15)]],
        "txn_count_5min",
    ),
}


def features_of_all(payments: list[tuple]) -> list[list[float]]:
    return as_the_service_sees_them(
        [Payment(START + timedelta(minutes=minutes), *payment) for minutes, *payment in payments]
    )


def features_of_the_last(payments: list[tuple]) -> list[float]:
    return features_of_all(payments)[-1]


def test_features_compare_a_payment_with_the_one_before():
    payments = [
        (0, 120, "Istanbul", "her phone"),
        (2, 85, "Istanbul", "her phone"),
        (9 * DAY, 1200, "Istanbul", "her phone"),
        (9 * DAY + 12, 900, "Berlin", "another phone"),
    ]
    # amount, seconds since the last one, km, category, device seen before, payments in five minutes
    assert features_of_all(payments) == [
        [120, 3600, 0, 6, 0, 1],
        [85, 120, 0, 6, 1, 2],
        [1200, 3600, 0, 6, 1, 1],
        [900, 720, 650, 6, 0, 1],
    ]


@pytest.fixture(scope="module")
def artifact() -> dict:
    return validate_model_artifact(train_fraud_model.train())


@pytest.fixture
def threshold() -> float:
    return get_settings().fraud_threshold


@pytest.mark.parametrize("payments", EVERYDAY.values(), ids=EVERYDAY)
def test_everyday_payments_raise_no_alert(artifact, threshold, payments):
    assert model_scores(artifact, [features_of_the_last(payments)])[0] < threshold


@pytest.mark.parametrize("payments, reason", THEFTS.values(), ids=THEFTS)
def test_thefts_raise_an_alert_for_the_right_reason(artifact, threshold, payments, reason):
    score, reasons = score_with_reasons(features_of_the_last(payments), lambda rows: model_scores(artifact, rows))

    assert score >= threshold
    assert reason in [main["feature"] for main in reasons[:2]]


def test_the_clearest_theft_has_reasons_too(artifact):
    payments = [(0, 90, "home", "phone"), (1, 9500, "Berlin", "thief's phone")]
    score, reasons = score_with_reasons(features_of_the_last(payments), lambda rows: model_scores(artifact, rows))

    assert score > 0.98
    assert all(reason["contribution"] > 0.05 for reason in reasons)


def test_the_category_counts_for_nothing_because_nothing_is_invented_about_it(artifact):
    amount, pause, km, _, same_device, count = features_of_the_last([(0, 2500, "home", "phone")])
    rows = [[amount, pause, km, category, same_device, count] for category in range(8)]

    assert len(set(model_scores(artifact, rows))) == 1


def test_most_thefts_are_noticed_and_hardly_any_customer_is_bothered(artifact, threshold):
    noticed, false_alerts = train_fraud_model.alert_rates(artifact, threshold)

    assert noticed > 0.85
    assert false_alerts < 0.003


class FakeRedis:
    """Counts and forgets like Redis, on the clock of the payments."""

    def __init__(self) -> None:
        self.now, self.counts, self.ends = START, {}, {}

    async def incr(self, key: str) -> int:
        if key in self.ends and self.now >= self.ends[key]:
            del self.counts[key], self.ends[key]
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key: str, seconds: int) -> None:
        self.ends[key] = self.now + timedelta(seconds=seconds)


@pytest.fixture
def redis(fraud, monkeypatch) -> FakeRedis:
    monkeypatch.setattr(fraud, "redis_client", FakeRedis())
    return fraud.redis_client


def as_transaction(payment: Payment, customer) -> Transaction:
    return Transaction(user_id=customer, currency="TRY", merchant="Shop", **vars(payment))


def test_the_service_sees_payments_the_way_the_training_data_does(fraud, new_session, redis):
    rng = np.random.default_rng(5)
    own = [own_payments(rng) for _ in range(12)]
    histories = {uuid4(): payments + stolen_payments(rng, payments) for payments in own}
    seen = {customer: [] for customer in histories}
    with new_session() as db:
        # All payments are stored before the first event is handled, so later ones are already there.
        db.add_all(as_transaction(payment, customer) for customer in histories for payment in histories[customer])
        db.commit()
        for transaction in db.query(Transaction).order_by(Transaction.created_at):
            redis.now = transaction.created_at
            seen[transaction.user_id].append(asyncio.run(fraud.derive_features(db, transaction)))

    for customer, payments in histories.items():
        np.testing.assert_allclose(seen[customer], as_the_service_sees_them(payments), atol=0.01)  # amounts are rounded


def test_fraud_ai_service_alerts_on_the_thief_and_not_on_the_customer(
    fraud, artifact, threshold, publisher, new_session, redis, monkeypatch
):
    monkeypatch.setattr(fraud, "artifact", artifact)
    monkeypatch.setattr(fraud, "SessionLocal", new_session)
    monkeypatch.setattr(fraud, "publisher", publisher)
    customer = uuid4()

    def pay(minutes: float, amount: float, location: str, device: str) -> FraudScore:
        """Stores a payment like transaction-service and hands its event to fraud-ai-service like Kafka."""
        payment = Payment(START + timedelta(minutes=minutes), amount, location, device)
        redis.now = payment.created_at
        with new_session() as db:
            transaction = as_transaction(payment, customer)
            db.add(transaction)
            db.commit()
            details = {"transaction_id": transaction.id, "user_id": customer, "currency": "TRY", "merchant": "Shop"}
            asyncio.run(fraud.handle_event("txn.created", build_event("txn.created", details | vars(payment))))
            return db.query(FraudScore).filter(FraudScore.transaction_id == transaction.id).one()

    shopping = [(0, 120), (2, 85), (9 * DAY, 1200), (10 * DAY, 60)]
    assert not any(pay(minutes, amount, "Istanbul", "her phone").is_fraud for minutes, amount in shopping)
    assert publisher.events == []

    thief = [pay(11 * DAY + i / 3, 300, "Istanbul", "another phone") for i in range(12)]
    assert [score.is_fraud for score in thief] == [score.score >= threshold for score in thief]
    assert 0.5 < min(score.score for score in thief[4:]) < threshold <= thief[-1].score
    assert publisher.events == [
        (
            "fraud.detected",
            {
                "transaction_id": score.transaction_id,
                "user_id": customer,
                "score": score.score,
                "explanation": score.explanation["top_features"],
            },
        )
        for score in thief
        if score.is_fraud
    ]


def test_the_script_saves_the_model_where_the_service_loads_it(fraud, artifact, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(get_settings(), "fraud_model_path", str(tmp_path / "models" / "fraud.joblib"))
    monkeypatch.setattr(train_fraud_model, "train", lambda: artifact)

    train_fraud_model.main()

    assert model_scores(fraud.load_model(), [[9500, LONGEST_PAUSE, 0, 3, 0, 1]])[0] > 0.85
    assert "95% of the thefts raise an alert, and 0.14% of the" in capsys.readouterr().out  # as in the README


@pytest.mark.parametrize(
    "calibrator, problem",
    [({}, "missing keys: \\['calibrator'\\]"), ({"calibrator": "from another version"}, "predict_proba")],
    ids=["from before the calibration", "from another version"],
)
def test_a_model_that_cannot_score_is_refused_at_the_start(
    fraud, artifact, monkeypatch, tmp_path, calibrator, problem
):
    path = tmp_path / "old.joblib"
    joblib.dump({name: part for name, part in artifact.items() if name != "calibrator"} | calibrator, path)
    monkeypatch.setattr(get_settings(), "fraud_model_path", str(path))

    with pytest.raises(RuntimeError, match=f"{problem}.*Train it again"):
        fraud.load_model()
