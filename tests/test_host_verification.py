from fastapi.testclient import TestClient

from rapidq.api.main import app


def test_panga_code_is_public_plain_text() -> None:
    response = TestClient(app).get("/.well-known/panga-verification.txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    # The file must contain only the code, without quotes or a trailing newline
    assert response.text == "panga-RwFe3tm8KdCm8OHHRlJCmGG-s0drPJsQ1gqlXRn4wCk"
