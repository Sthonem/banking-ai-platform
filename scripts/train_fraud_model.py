"""Trains the fraud model on invented customers and saves it where fraud-ai-service looks for it.

Run it from the project folder. It invents what customers and thieves pay, and turns every payment into features the way
fraud-ai-service does. An isolation forest learns what is ordinary, and a logistic regression turns its answer into the
probability that a thief is paying.
"""

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import joblib
import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "services" / "shared"))

from banking_common.config import get_settings  # noqa: E402
from banking_common.fraud import FEATURE_NAMES, VELOCITY_WINDOW_SECONDS, features_of, model_scores  # noqa: E402

START = datetime(2026, 1, 1, 9)


@dataclass
class Payment:
    created_at: datetime
    amount: float
    location: str
    device_id: str
    merchant_category: str = "general"  # nothing is invented about merchants, so the forest never asks for them


def pause(rng: np.random.Generator) -> timedelta:
    kind = rng.random()
    if kind < 0.05:
        return timedelta(seconds=rng.uniform(20, 300))
    if kind < 0.45:
        return timedelta(minutes=rng.uniform(10, 720))
    return timedelta(days=int(rng.integers(1, 10)))


def own_payments(rng: np.random.Generator) -> list[Payment]:
    """Up to 20 payments of a customer, mostly at home. Three out of ten customers also pay with a second device."""
    share_of_laptop = 0.3 if rng.random() < 0.3 else 0.0
    payments, now, place, device = [], START, "home", "phone"
    for amount in rng.lognormal(np.log(90), 1.0, rng.integers(0, 21)):
        wait = pause(rng)
        now += wait
        if wait > timedelta(minutes=5) or rng.random() < 0.1:  # within minutes, hardly anybody is somewhere else
            place = "home" if rng.random() < 0.85 else f"place {rng.integers(50)}"
            device = "laptop" if rng.random() < share_of_laptop else "phone"
        payments.append(Payment(now, amount, place, device))
    return payments


def stolen_payments(rng: np.random.Generator, own: list[Payment]) -> list[Payment]:
    """What a thief pays next: a large sum, many payments in a row, or a few in another place within the hour."""
    device = "phone" if rng.random() < 0.25 else "thief's device"
    place = "home" if rng.random() < 0.5 else "elsewhere"
    now = own[-1].created_at if own else START
    kind = rng.integers(3)
    if kind == 0:
        now += pause(rng)
        amounts, gap = rng.lognormal(np.log(6000), 0.5, 1), (0, 0)
    elif kind == 1:
        now += pause(rng)
        amounts, gap = rng.lognormal(np.log(rng.choice([10, 300])), 0.6, rng.integers(8, 21)), (1, 40)
    else:
        place = "elsewhere"
        now += timedelta(minutes=rng.uniform(1, 60))
        amounts, gap = rng.lognormal(np.log(1500), 0.8, rng.integers(1, 4)), (30, 900)

    payments = []
    for amount in amounts:
        payments.append(Payment(now, amount, place, device))
        now += timedelta(seconds=rng.uniform(*gap))
    return payments


def as_the_service_sees_them(payments: list[Payment]) -> list[list[float]]:
    rows, previous, window, count = [], None, None, 0
    for payment in payments:
        if window is None or payment.created_at >= window + timedelta(seconds=VELOCITY_WINDOW_SECONDS):
            window, count = payment.created_at, 0
        count += 1
        rows.append(features_of(payment, previous, count))
        previous = payment
    return rows


def customers(seed: int, count: int, robbed: int) -> tuple[np.ndarray, np.ndarray]:
    """The features of all their payments, and for each payment the number of the theft it belongs to, or -1."""
    rng = np.random.default_rng(seed)
    rows, thefts = [], []
    for number in range(count):
        own = own_payments(rng)
        stolen = stolen_payments(rng, own) if number < robbed else []
        rows += as_the_service_sees_them(own + stolen)
        thefts += [-1] * len(own) + [number] * len(stolen)
    return np.array(rows), np.array(thefts)


def train() -> dict:
    # The forest gets no labels: a few thefts are always among the payments that nobody has reported.
    seen, _ = customers(seed=1, count=1500, robbed=30)
    scaler = StandardScaler().fit(seen)
    model = IsolationForest(n_estimators=300, random_state=42).fit(scaler.transform(seen))

    labelled, thefts = customers(seed=2, count=1500, robbed=250)
    ordinariness = model.decision_function(scaler.transform(labelled))
    calibrator = LogisticRegression(penalty=None, solver="newton-cholesky")
    calibrator.fit(ordinariness.reshape(-1, 1), thefts >= 0)
    return {"model": model, "scaler": scaler, "calibrator": calibrator, "feature_names": FEATURE_NAMES}


def alert_rates(artifact: dict, threshold: float) -> tuple[float, float]:
    """The share of thefts that raise an alert, and of the customers' own payments that do, among new customers."""
    robbed = 600
    rows, thefts = customers(seed=3, count=2000, robbed=robbed)
    alerts = np.array(model_scores(artifact, rows)) >= threshold
    noticed = [alerts[thefts == number].any() for number in range(robbed)]
    return float(np.mean(noticed)), float(alerts[thefts < 0].mean())


def main() -> None:
    settings = get_settings()
    path = Path(settings.fraud_model_path)
    artifact = train()
    path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(artifact, path)
    noticed, false_alerts = alert_rates(artifact, settings.fraud_threshold)
    print(f"Saved {path.resolve()}")
    print(f"With the alert threshold {settings.fraud_threshold} and invented customers that the model has not seen:")
    print(f"{noticed:.0%} of the thefts raise an alert, and {false_alerts:.2%} of the customers' own payments do.")


if __name__ == "__main__":
    main()
