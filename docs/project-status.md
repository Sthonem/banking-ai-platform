# Project Status

## Completed

### Infrastructure
- FastAPI microservice scaffold: api-gateway, onboarding-service, transaction-service, alert-service, kyc-ai-service, fraud-ai-service.
- Docker Compose with PostgreSQL, Kafka, Zookeeper, Redis, Prometheus, Grafana, Zipkin.
- Single shared Dockerfile (`docker/python-service.Dockerfile`) for all Python services.
- PostgreSQL schema and Alembic migration: users, kyc_results, transactions, fraud_scores, processed_events.
- `lifespan` context managers on all services (FastAPI 0.93+ pattern).

### Auth & Security
- The gateway refuses requests without a valid token, except for registration and login.
- `onboarding-service` and `transaction-service` check the token again and compare its `sub` with the owner of the data, so a customer only reaches their own account, KYC results, transactions and fraud scores.
- Redis-backed gateway rate limiting (per IP per path, 120 req/min default).

### Kafka / Event Bus
- Typed event envelopes: `event_id`, `event_type`, `occurred_at`, `correlation_id`, `payload`.
- Consumer retry (3 attempts) + dead-letter publishing to `<topic>.dlq`.
- Idempotency via `processed_events` table (`unique event_id + consumer_name`).
- Graceful shutdown: consumer task cancellation with `asyncio.gather`.
- DLQ producer cleanup on startup failure.
- Unknown event types handled gracefully (returns `None` payload, consumer skips).

### KYC Pipeline (Faz 2)
- `POST /users` registration + `POST /users/{id}/documents` upload.
- pytesseract OCR + spaCy NER + regex extraction, deterministic fallback.
- `document.uploaded` → kyc-ai-service → `user.kyc.completed` Kafka flow.
- KYC result and user status persisted to PostgreSQL.

### Fraud Detection Pipeline (Faz 3)
- `POST /transactions` + `txn.created` → fraud-ai-service → `fraud.detected` Kafka flow.
- IsolationForest with a logistic calibration to a probability, and a deterministic fallback scorer when no model is there.
- 6-feature vector: amount, time_since_last_txn, location_change_km, merchant_category_encoded, device_seen_before, txn_count_5min.
- Redis velocity check: per-user transaction count in a 5-minute window that starts with the first payment.
- The three features that raise the score most, with their Shapley values, saved to `fraud_scores.explanation`.
- `/model/status` endpoint.
- `scripts/train_fraud_model.py` invents payment histories of customers and thieves, turns them into features with the same function as the service, and prints the alert rates for customers that the model has not seen.

### Observability (Faz 4)
- `prometheus-fastapi-instrumentator` on all services, `/metrics` exposed.
- Grafana dashboard provisioned from `infra/grafana/dashboards/banking-ai-overview.json`.
- OpenTelemetry + Zipkin distributed tracing on all services.
- `x-correlation-id` propagated through HTTP headers and Kafka event payloads.

### Developer Experience
- `Makefile`: `make up/down/build/logs/train/demo/test/lint/fmt`.
- `scripts/demo_flow.sh`: 6-step end-to-end flow (register → login → KYC upload → poll → transaction → poll fraud score).
- `docs/architecture.md`: full ASCII component and flow diagram.
- `docs/architecture-runbook.md`: Mermaid diagram, service responsibility table, startup order.
- CI pipeline: ruff lint + compileall + pytest + docker compose config validation, and the whole stack with the demo flow, first with the fallback scorer and then with a trained model.
- Unit tests: event roundtrip, unknown event type, KYC extraction, fraud fallback (high/low risk), trained model (alerts, reasons, alert rates, same features in training and service), artifact contract, registration and login, access tokens, customer isolation, gateway retry rules, services without Kafka (waiting, dead letters, a new consumer).

## Remaining User Actions

- Optional: run `make train` to generate `models/fraud_isolation_forest.joblib`. Then restart `fraud-ai-service`. The demo works without it, with the fallback scorer.
- Capture Grafana / Zipkin screenshots for portfolio presentation after `make up && make demo`.

## Known Limitations (Intentional for Portfolio Scope)

- Single PostgreSQL instance shared across all services (production would use per-service DBs).
- Alert service logs simulated notifications; no real email/SMS integration.
- There are only customers and no staff role, so nobody can list all users or look at another customer's case.
- KYC confidence threshold (0.67) tuned for demo reliability, not production accuracy.
- A transaction is committed before its `txn.created` event is published. If Kafka is down at that moment the client gets an error, the transaction exists, and no fraud score is computed (production would use a transactional outbox).
- A fraud score is committed before its `fraud.detected` event is published, too. If Kafka is down at that moment, the retry skips the transaction as already handled, and no alert is sent.
- `POST /transactions` takes no idempotency key, so a client that retries after an error can still create a duplicate.
- PaySim dataset not used; the fraud model trains on invented customers, so its alert rates say nothing about real payments.
