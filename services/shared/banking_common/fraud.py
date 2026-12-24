"""What the fraud check looks at and how it scores it. fraud-ai-service and the training script share this file."""

from collections.abc import Callable
from itertools import product
from math import comb
from typing import Any

FEATURE_NAMES = [
    "amount",
    "time_since_last_txn",
    "location_change_km",
    "merchant_category_encoded",
    "device_seen_before",
    "txn_count_5min",
]

LONGEST_PAUSE = 3600.0  # time_since_last_txn counts up to an hour, and is an hour when there is no earlier payment
OTHER_LOCATION_KM = 650.0  # location_change_km when the place has another name: the real distance is not known
VELOCITY_WINDOW_SECONDS = 300  # txn_count_5min starts again five minutes after the first payment that it counted


def encode_merchant_category(category: str) -> int:
    categories = ["grocery", "travel", "electronics", "cash", "fuel", "gaming", "general"]
    return categories.index(category) if category in categories else len(categories)


def features_of(payment: Any, previous: Any | None, payments_in_five_minutes: int) -> list[float]:
    """What the fraud check sees of a payment. Real ones and those that the model learns from both go through here."""
    if previous is None:
        pause, km, same_device = LONGEST_PAUSE, 0.0, 0.0
    else:
        pause = min(max((payment.created_at - previous.created_at).total_seconds(), 1.0), LONGEST_PAUSE)
        km = 0.0 if payment.location == previous.location else OTHER_LOCATION_KM
        same_device = float(payment.device_id == previous.device_id)
    category = float(encode_merchant_category(payment.merchant_category))
    return [float(payment.amount), pause, km, category, same_device, float(payments_in_five_minutes)]


# An ordinary payment: 90 in a shop, hours after the last one, at the same place and with the same device.
ORDINARY = [90.0, LONGEST_PAUSE, 0.0, float(encode_merchant_category("general")), 1.0, 1.0]


def score_with_reasons(
    features: list[float], score_all: Callable[[list[list[float]]], list[float]]
) -> tuple[float, list[dict]]:
    """The score, and the three features that raise it most.

    A contribution is a Shapley value: what the feature adds when an ordinary payment turns into this one feature by
    feature, on average over every order. The six of them add up to the difference between the two scores, so they also
    explain a score of 1.0 that would stay there if any single feature were ordinary.
    """
    count = len(FEATURE_NAMES)
    steps = list(product([False, True], repeat=count))  # which features have already changed
    rows = [
        [value if changed else usual for value, usual, changed in zip(features, ORDINARY, step, strict=True)]
        for step in steps
    ]
    scores = dict(zip(steps, score_all(rows), strict=True))

    reasons = []
    for i, (name, value) in enumerate(zip(FEATURE_NAMES, features, strict=True)):
        contribution = sum(
            (scores[step] - scores[(*step[:i], False, *step[i + 1 :])]) / (count * comb(count - 1, sum(step) - 1))
            for step in steps
            if step[i]
        )
        # Adding 0.0 turns a rounded -0.0 into 0.0.
        reasons.append({"feature": name, "value": float(value), "contribution": round(contribution, 4) + 0.0})
    score = scores[(True,) * count]
    return round(score, 4), sorted(reasons, key=lambda reason: reason["contribution"], reverse=True)[:3]


def validate_model_artifact(artifact: object) -> dict:
    if not isinstance(artifact, dict):
        raise ValueError("Fraud artifact must be a dict")
    missing_keys = {"model", "scaler", "calibrator", "feature_names"} - artifact.keys()
    if missing_keys:
        raise ValueError(f"Fraud artifact is missing keys: {sorted(missing_keys)}")
    if list(artifact["feature_names"]) != FEATURE_NAMES:
        raise ValueError(f"Fraud artifact feature_names must be {FEATURE_NAMES}")
    return artifact


def model_scores(artifact: dict[str, Any], rows: list[list[float]]) -> list[float]:
    """How likely each transaction is fraud, from 0 to 1.

    The isolation forest only says how unusual a transaction is. The calibrator was fitted on labelled examples and
    turns that into a probability, which can be compared with FRAUD_THRESHOLD.
    """
    ordinariness = artifact["model"].decision_function(artifact["scaler"].transform(rows))
    return [float(p) for p in artifact["calibrator"].predict_proba(ordinariness.reshape(-1, 1))[:, 1]]


def fallback_score(features: list[float]) -> float:
    amount, time_since_last, location_change, _merchant_category, device_seen_before, txn_count_5min = features
    return min(
        1.0,
        (amount / 5000 * 0.40)
        + (1 if time_since_last < 180 else 0) * 0.2
        + (location_change / 1000 * 0.20)
        + (1 - device_seen_before) * 0.1
        + min(txn_count_5min / 10, 1.0) * 0.1,
    )
