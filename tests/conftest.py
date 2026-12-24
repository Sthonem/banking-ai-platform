import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ["OTEL_SDK_DISABLED"] = "true"  # no Zipkin in unit tests
os.environ["JWT_SECRET"] = "unit-test-secret-at-least-32-bytes-long"

from banking_common.database import Base, get_db  # noqa: E402  (reads the settings above)

SERVICES = Path(__file__).resolve().parent.parent / "services"


@compiles(JSONB, "sqlite")
def _jsonb_as_json(element, compiler, **kwargs) -> str:
    return "JSON"


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def publish_event(self, topic, event_type, payload, correlation_id=None) -> None:
        self.events.append((topic, payload))


def load_service(name: str) -> ModuleType:
    """Import a service's main.py by path: the folder names contain dashes."""
    module_name = f"{name.replace('-', '_')}_main"
    if module_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(module_name, SERVICES / name / "app" / "main.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    return sys.modules[module_name]


@pytest.fixture
def gateway() -> ModuleType:
    return load_service("api-gateway")


@pytest.fixture
def onboarding() -> ModuleType:
    return load_service("onboarding-service")


@pytest.fixture
def transactions() -> ModuleType:
    return load_service("transaction-service")


@pytest.fixture
def fraud() -> ModuleType:
    return load_service("fraud-ai-service")


@pytest.fixture
def publisher() -> RecordingPublisher:
    return RecordingPublisher()


@pytest.fixture
def new_session() -> sessionmaker:
    """Opens sessions on an empty in-memory database that lives as long as the test."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture
def start(new_session, monkeypatch, tmp_path):
    """Starts a service on the test's database. It records its events instead of sending them to Kafka."""

    def database():
        with new_session() as session:
            yield session

    def _start(service: ModuleType) -> TestClient:
        monkeypatch.setattr(service, "publisher", RecordingPublisher())
        monkeypatch.setattr(service, "UPLOAD_DIR", tmp_path, raising=False)
        monkeypatch.setitem(service.app.dependency_overrides, get_db, database)
        return TestClient(service.app)

    return _start
