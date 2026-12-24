# Banking AI Mini Platform

Portfolio-grade banking microservice platform focused on enterprise integration patterns, event-driven architecture, and AI pipelines.

## Architecture

- `api-gateway`: JWT verification, Redis-backed rate limiting, downstream routing.
- `onboarding-service`: user registration, KYC document intake, `user.registered` event producer.
- `transaction-service`: transaction persistence, `txn.created` event producer.
- `alert-service`: Kafka consumer for fraud/KYC events, simulated notifications.
- `kyc-ai-service`: document OCR + NLP extraction, `user.kyc.completed` event producer.
- `fraud-ai-service`: transaction anomaly scoring, top-feature explanation, `fraud.detected` event producer.

## Event Topics

- `user.registered`
- `document.uploaded` — internal KYC document trigger
- `user.kyc.completed`
- `txn.created`
- `fraud.detected`

## Quick Start

```bash
cp .env.example .env
docker compose up --build
```

If a local PostgreSQL already uses port 5432, first set `POSTGRES_HOST_PORT` in `.env` to a free port.

Main entrypoints:

- API Gateway: http://localhost:8080/docs
- Onboarding service: http://localhost:8001/docs
- Transaction service: http://localhost:8002/docs
- Prometheus: http://localhost:9090
- Grafana: http://localhost:3000
- Zipkin: http://localhost:9411

Default Grafana credentials are `admin` / `admin`.

## Demo Flow

1. Register a user through `POST /onboarding/users` on the gateway.
2. Upload a KYC document through `POST /onboarding/users/{user_id}/documents`.
3. Create a transaction through `POST /transactions`.
4. Watch Kafka-driven KYC and fraud events update the database and alert logs.

## Local Development

Create a virtualenv with Python 3.12 (the pinned spaCy has no build for newer versions) and install dependencies:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements/dev.txt
```

Train or refresh the fraud model, and let the running service load it:

```bash
python scripts/train_fraud_model.py
docker compose restart fraud-ai-service
```

The model learns from invented customers and thieves: an isolation forest says how unusual a payment is, and a logistic
regression turns that into the probability that a thief is paying, which is compared with `FRAUD_THRESHOLD`. The script
also prints how the model does with invented customers that it has not seen: with the default threshold, 95% of the thefts
raise an alert, and 0.14% of the customers' own payments do (with other random seeds 91 to 99% and 0.10 to 0.33%). That
says nothing about real payments, see [models/README.md](models/README.md).

The service does not train a model itself. It loads `models/fraud_isolation_forest.joblib`, or the file that
`FRAUD_MODEL_PATH` names. Without one it uses a simple fallback formula, so the demo also works without training. With the
default threshold, that formula raises no alert for less than about 4000.

Docker runtime images keep heavy AI dependencies lean for fast portfolio demos. `spaCy` and `SHAP` are included in
`requirements/dev.txt` for local AI work, while the containers can run with OCR/regex KYC extraction and fraud fallback
until you provide the trained model pipeline.

Run one service locally, for example to debug it. Stop its container first, because both use port 8001:

```bash
docker compose stop onboarding-service
PYTHONPATH=services/shared uvicorn app.main:app --app-dir services/onboarding-service --reload --port 8001
```

The service is then at http://localhost:8001/docs and uses PostgreSQL and Kafka of the running stack. Documents uploaded
to it stay pending, because the KYC container cannot see files on your computer. The gateway does not reach it either, so
start the container again before you run the demo: `docker compose start onboarding-service`.

If you changed `POSTGRES_*` values in `.env`, put
`DATABASE_URL=postgresql+psycopg://<user>:<password>@localhost:<port>/<db>` in front of the `uvicorn` command.

## API Coverage

- `POST /onboarding/users`
- `GET /onboarding/users`
- `GET /onboarding/users/{user_id}`
- `POST /onboarding/auth/login`
- `POST /onboarding/users/{user_id}/documents`
- `GET /onboarding/users/{user_id}/kyc-results`
- `GET /onboarding/kyc-results/{kyc_result_id}`
- `POST /transactions`
- `GET /transactions`
- `GET /transactions/{transaction_id}`
- `GET /transactions/{transaction_id}/fraud-scores`

Everything except registration and login needs the token from the login, and a token only opens its owner's data. The
services check that themselves, so it also holds for requests that do not come through the gateway: naming somebody
else's user id is answered with 403, somebody else's KYC result or transaction with 404, and lists only hold the caller's
own data. There is no staff role yet.

## Smoke Demo

With the stack running, open a second terminal and run:

```bash
bash scripts/demo_flow.sh
```

The script needs `curl` and `python3`. It registers a user, logs in, uploads a KYC document, creates a high-risk
transaction, and lets the Kafka fraud pipeline emit a simulated alert:

```bash
docker compose logs alert-service | grep "SIMULATED ALERT"
```

CI runs the same steps on a clean machine for every push to `main`.

## Reliability Patterns

- Pydantic event envelopes with `event_id`, `event_type`, `occurred_at`, and `correlation_id`.
- Consumer retry and dead-letter publishing to `<topic>.dlq`. A message is committed only when it is done, and a consumer that fails is replaced by a new one.
- Idempotent fraud and KYC consumers through the `processed_events` table.
- Services that wait for Kafka, so the containers can start in any order.
- Gateway upstream timeouts, with up to three attempts. A `POST` or `PATCH` is sent again only when the connection never opened, so the gateway itself never duplicates a payment.
- Correlation ID propagation through HTTP and Kafka.

## Notes

- The KYC service uses `pytesseract` when the Tesseract binary is available and falls back to a deterministic text stub for demo reliability.
- Document uploads are limited by `MAX_DOCUMENT_UPLOAD_BYTES` and stored with collision-resistant names.
- Every fraud score comes with the three features that raise it most. Their contributions are Shapley values: what each feature adds to the score of an ordinary payment. The service calculates them itself, the `shap` package in `requirements/dev.txt` is only for local experiments.

## More Docs

- [Architecture Diagram](docs/architecture.md)
- [Architecture Runbook](docs/architecture-runbook.md)
- [Event Contracts](docs/event-contracts.md)
- [API Examples](docs/api-examples.http)
- [Project Status](docs/project-status.md)
- [Postman Collection](docs/postman_collection.json)
