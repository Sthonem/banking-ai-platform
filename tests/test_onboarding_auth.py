import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from banking_common.database import Base, get_db
from banking_common.security import create_access_token, decode_token

USER = {"name": "Ada Example", "email": "ada@example.com", "password": "correct horse battery"}


@compiles(JSONB, "sqlite")
def _jsonb_as_json(element, compiler, **kwargs) -> str:
    return "JSON"


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def publish_event(self, topic, event_type, payload, correlation_id=None) -> None:
        self.events.append((topic, payload))


@pytest.fixture
def client(onboarding, monkeypatch, tmp_path):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    def database():
        with session_factory() as session:
            yield session

    monkeypatch.setattr(onboarding, "publisher", RecordingPublisher())
    monkeypatch.setattr(onboarding, "UPLOAD_DIR", tmp_path)
    monkeypatch.setitem(onboarding.app.dependency_overrides, get_db, database)
    return TestClient(onboarding.app)


def login(client, email: str, password: str):
    return client.post("/auth/login", json={"email": email, "password": password})


def upload(client, user_id: str, token: str):
    return client.post(
        f"/users/{user_id}/documents",
        files={"document": ("id.png", b"not really a png", "image/png")},
        headers={"authorization": f"Bearer {token}"},
    )


def test_register_login_and_upload_a_document(client, onboarding):
    registered = client.post("/users", json=USER)
    assert registered.status_code == 201
    user_id = registered.json()["id"]

    token = login(client, USER["email"], USER["password"]).json()["access_token"]
    assert decode_token(token)["sub"] == user_id

    assert upload(client, user_id, token).status_code == 202
    assert [topic for topic, _ in onboarding.publisher.events] == ["user.registered", "document.uploaded"]


def test_wrong_password_and_unknown_user_get_the_same_answer(client):
    client.post("/users", json=USER)

    wrong_password = login(client, USER["email"], "wrong password")
    unknown_user = login(client, "nobody@example.com", USER["password"])

    assert wrong_password.status_code == unknown_user.status_code == 401
    assert wrong_password.json() == unknown_user.json()


def test_the_same_email_cannot_register_twice(client):
    assert client.post("/users", json=USER).status_code == 201
    assert client.post("/users", json=USER).status_code == 409


def test_a_token_cannot_upload_for_another_user(client):
    user_id = client.post("/users", json=USER).json()["id"]

    assert upload(client, user_id, create_access_token("someone-else")).status_code == 403


@pytest.mark.parametrize("password", ["a" * 73, "ş" * 37])  # 73 bytes, and 37 characters that take 74 bytes
def test_a_password_bcrypt_cannot_hold_is_refused(client, password):
    assert client.post("/users", json={**USER, "password": password}).status_code == 422
    client.post("/users", json=USER)
    assert login(client, USER["email"], password).status_code == 401


def test_the_longest_allowed_password_works(client):
    password = "ş" * 36  # exactly 72 bytes

    assert client.post("/users", json={**USER, "password": password}).status_code == 201
    assert login(client, USER["email"], password).status_code == 200


def test_expired_and_tampered_tokens_are_rejected():
    header, payload, signature = create_access_token("user-1").split(".")
    expired = create_access_token("user-1", minutes=-1)
    tampered = f"{header}.{payload}.{signature[::-1]}"

    for token in (expired, tampered, "not-a-token"):
        with pytest.raises(HTTPException) as error:
            decode_token(token)
        assert error.value.status_code == 401
