import pytest
from fastapi.testclient import TestClient

from solvestar_api.main import app, create_app
from solvestar_api.settings import Settings


def test_healthz() -> None:
    response = TestClient(app).get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "dev"}  # an image's: its commit


@pytest.mark.parametrize("key", [None, ""], ids=["missing", "empty"])
def test_the_api_doesnt_start_without_an_encryption_key(key: str | None) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        gateway_api_key="k",  # type: ignore[arg-type]
        pii_encryption_key=key,  # type: ignore[arg-type]
    )
    with (
        pytest.raises(RuntimeError, match="PII_ENCRYPTION_KEY is not set"),
        TestClient(create_app(settings)),
    ):
        pass
