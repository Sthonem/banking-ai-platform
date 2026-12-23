import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

os.environ["OTEL_SDK_DISABLED"] = "true"  # no Zipkin in unit tests
os.environ["JWT_SECRET"] = "unit-test-secret-at-least-32-bytes-long"

SERVICES = Path(__file__).resolve().parent.parent / "services"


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
