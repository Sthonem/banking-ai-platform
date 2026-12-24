import pytest

from banking_common.fraud import FEATURE_NAMES, fallback_score, score_with_reasons, validate_model_artifact


def test_fallback_score_high_for_risky_transaction() -> None:
    features = [9000, 60, 900, 3, 0, 8]  # txn_count_5min=8

    assert fallback_score(features) >= 0.85


def fallback_reasons(features: list[float]) -> tuple[float, list[tuple[str, float]]]:
    score, reasons = score_with_reasons(features, lambda rows: [fallback_score(row) for row in rows])
    return score, [(reason["feature"], reason["contribution"]) for reason in reasons]


def test_reasons_say_how_much_each_feature_adds_to_the_score() -> None:
    assert fallback_reasons([9500, 86400, 0, 3, 0, 1]) == (
        0.87,
        [
            ("amount", 0.7528),  # 9500 instead of 90, at 0.4 for every 5000
            ("device_seen_before", 0.1),
            ("time_since_last_txn", 0),
        ],
    )


def test_reasons_share_a_score_that_one_feature_would_reach_alone() -> None:
    # The amount alone gives 0.97. After it, the place and the device add almost nothing; before it, 0.13 and 0.1.
    assert fallback_reasons([12000, 86400, 650, 6, 0, 1]) == (
        1.0,
        [("amount", 0.8578), ("location_change_km", 0.07), ("device_seen_before", 0.055)],
    )


def test_validate_model_artifact_rejects_wrong_shape() -> None:
    with pytest.raises(ValueError, match="missing keys"):
        validate_model_artifact({"model": object()})


def test_validate_model_artifact_accepts_expected_contract() -> None:
    artifact = {"model": object(), "scaler": object(), "calibrator": object(), "feature_names": FEATURE_NAMES}
    assert validate_model_artifact(artifact) is artifact


def test_fallback_score_low_for_safe_transaction() -> None:
    features = [50, 86400, 0, 0, 1, 1]  # düşük tutar, uzun süre, aynı konum, tanıdık cihaz
    score = fallback_score(features)
    assert score < 0.2
