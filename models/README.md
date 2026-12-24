# Fraud Model

`python scripts/train_fraud_model.py` writes `fraud_isolation_forest.joblib` into this folder. `fraud-ai-service` loads it
when it starts; without the file it uses the fallback formula. The file is not in the repository.

## How it works

1. `features_of()` in `banking_common/fraud.py` describes a payment by its amount, the seconds since the customer's last
   one (at most an hour), whether the place is another one, the merchant category, whether the device is the same as last
   time, and how many payments there were in a window of five minutes, which starts with the first of them.
2. An isolation forest says how unusual that is. It learned from the payments of 1500 customers. 30 of them were robbed,
   but nobody told the forest which payments are the thief's.
3. A logistic regression turns the answer into the probability that a thief is paying. It learned from another 1500
   customers, 250 of them robbed, and here it is known who paid. From `FRAUD_THRESHOLD` (0.85) on, the service sends an
   alert.

The script invents whole payment histories and describes them with the same function as the service, so the model gets to
see payments the way it learned them. A thief pays one large sum, makes many payments in a row, or pays in another place
within the hour.

## What the numbers mean

With 2000 customers that the model has not seen, 600 of them robbed, 95% of the thefts raise an alert, and 0.14% of the
customers' own payments do. In 20 runs with other random seeds it was 91 to 99% and 0.10 to 0.33%.

- They come from the same generator as the training data. For real payments the model would have to be trained and
  measured with real data.
- The probability belongs to the invented mix, in which one payment in 13 is a thief's. Where thefts are rarer, the same
  score means a lower probability.
- Sums are measured against everyday payments of about 90. A first payment, or one from a new device or in another city,
  raises an alert from about 2000 on, and in another place within 20 minutes from about 700 on.
- The currency is ignored: 2000 lira and 2000 euros are the same. So is the merchant category, because nothing is invented
  about it.
- A payment is only compared with the last one, and places by their names. A customer who changes from the phone in
  "Kadikoy" to a laptop in "Istanbul" and back within minutes looks like a thief, even with small sums.
- A large sum from the customer's own device at the usual place only just reaches the threshold, however large it is.
- Redis counts the payments when the service handles them. Without Redis, most series of payments go unnoticed. After an
  outage, payments that have waited are handled within seconds and look like a series, which can raise false alerts.

## Expected artifact

```python
{
    "model": isolation_forest,
    "scaler": fitted_standard_scaler,
    "calibrator": logistic_regression,  # from the forest's decision_function to the probability
    "feature_names": [
        "amount",
        "time_since_last_txn",
        "location_change_km",
        "merchant_category_encoded",
        "device_seen_before",
        "txn_count_5min",
    ],
}
```

The service calculates one score with it when it starts, and refuses a file that is not complete or comes from a
scikit-learn version that does not fit.
