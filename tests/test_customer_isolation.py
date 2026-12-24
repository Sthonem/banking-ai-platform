"""A customer sees and changes their own data only. The services check that, whether or not the gateway was asked."""

import re
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from banking_common.models import FraudScore, KycResult, KycStatus, Transaction, User
from banking_common.security import create_access_token

PAYMENT = {"amount": 9500, "currency": "TRY", "merchant": "ATM", "location": "Berlin", "device_id": "phone-1"}
PUBLIC = {("POST", "/users"), ("POST", "/auth/login"), ("GET", "/health"), ("GET", "/metrics")}

# service, path, what the owner finds there, answer to anybody who asks for somebody else's
ENDPOINTS = [
    ("onboarding", "/users", "user", None),
    ("onboarding", "/users/{user}", "user", 403),
    ("onboarding", "/users/{user}/kyc-results", "kyc", 403),
    ("onboarding", "/kyc-results/{kyc}", "kyc", 404),
    ("transactions", "/transactions", "txn", None),
    ("transactions", "/transactions?user_id={user}", "txn", 403),
    ("transactions", "/transactions/{txn}", "txn", 404),
    ("transactions", "/transactions/{txn}/fraud-scores", "score", 404),
]


def new_ids() -> dict[str, UUID]:
    return {name: uuid4() for name in ("user", "kyc", "txn", "score")}


def token(user_id: object) -> dict[str, str]:
    return {"authorization": f"Bearer {create_access_token(str(user_id))}"}


@pytest.fixture
def bank(onboarding, transactions, start, new_session):
    """Both services on one database. Ada and Bob each have a KYC result, a transaction and its fraud score."""
    ada, bob = new_ids(), new_ids()
    with new_session() as db:
        for number, ids in enumerate((ada, bob)):
            db.add(User(id=ids["user"], name="Customer", email=f"{number}@example.com", password_hash="-"))
            db.add(KycResult(id=ids["kyc"], user_id=ids["user"], status=KycStatus.approved, ocr_text="TC No: ..."))
            db.add(Transaction(id=ids["txn"], user_id=ids["user"], merchant_category="cash", **PAYMENT))
            db.add(FraudScore(id=ids["score"], transaction_id=ids["txn"], score=0.87, is_fraud=True))
        db.commit()
    return SimpleNamespace(
        onboarding=start(onboarding), transactions=start(transactions), new_session=new_session, ada=ada, bob=bob
    )


@pytest.mark.parametrize("service, path, finds, _refusal", ENDPOINTS)
def test_the_owner_gets_their_own_data_and_nothing_else(bank, service, path, finds, _refusal):
    answer = getattr(bank, service).get(path.format(**bank.ada), headers=token(bank.ada["user"]))

    items = answer.json() if isinstance(answer.json(), list) else [answer.json()]
    assert answer.status_code == 200
    assert [item["id"] for item in items] == [str(bank.ada[finds])]


@pytest.mark.parametrize("service, path, _finds, refusal", [e for e in ENDPOINTS if e[3]])
def test_somebody_elses_data_is_refused_like_data_that_does_not_exist(bank, service, path, _finds, refusal):
    get, as_bob = getattr(bank, service).get, token(bank.bob["user"])

    adas = get(path.format(**bank.ada), headers=as_bob)
    made_up = get(path.format(**new_ids()), headers=as_bob)

    assert adas.status_code == refusal
    assert (made_up.status_code, made_up.json()) == (refusal, adas.json())  # so nobody can find out which ids exist


@pytest.mark.parametrize("exists", [True, False])
def test_nobody_can_pay_or_upload_for_somebody_else(bank, onboarding, transactions, tmp_path, exists):
    user_id, as_bob = str(bank.ada["user"] if exists else uuid4()), token(bank.bob["user"])

    payment = bank.transactions.post("/transactions", json={**PAYMENT, "user_id": user_id}, headers=as_bob)
    document = {"document": ("id.png", b"not really a png", "image/png")}
    upload = bank.onboarding.post(f"/users/{user_id}/documents", files=document, headers=as_bob)

    assert (payment.status_code, upload.status_code) == (403, 403)
    assert transactions.publisher.events == onboarding.publisher.events == list(tmp_path.iterdir()) == []
    with bank.new_session() as db:
        assert (db.query(Transaction).count(), db.query(KycResult).count()) == (2, 2)


def test_a_customer_can_pay_from_their_own_account(bank, transactions):
    payment = {**PAYMENT, "user_id": str(bank.ada["user"])}

    assert bank.transactions.post("/transactions", json=payment, headers=token(bank.ada["user"])).status_code == 201
    assert [topic for topic, _ in transactions.publisher.events] == ["txn.created"]


@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer not-a-token"}, token("not-an-id")])
def test_every_endpoint_that_is_not_public_wants_a_token(bank, onboarding, transactions, headers):
    """Takes the endpoints from the services' own API description, so that a new one cannot be forgotten."""
    checked = 0
    for client, service in ((bank.onboarding, onboarding), (bank.transactions, transactions)):
        for path, operations in service.app.openapi()["paths"].items():
            for method in map(str.upper, operations):
                if (method, path) not in PUBLIC:
                    url = re.sub(r"{\w+}", str(uuid4()), path)
                    assert client.request(method, url, headers=headers).status_code == 401, (method, path)
                    checked += 1
    assert checked == 9
