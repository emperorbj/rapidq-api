import base64
import json
import uuid
from typing import Any
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from botocore.config import Config
from fastapi.testclient import TestClient

from rapidq.aws import s3

BUCKET = "rapidq-test-bucket"


@pytest.fixture(autouse=True)
def fake_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    # Presigning is local cryptography, so fake credentials never reach AWS
    client = boto3.client(
        "s3",
        region_name="eu-north-1",
        endpoint_url="https://s3.eu-north-1.amazonaws.com",
        aws_access_key_id="AKIATESTTESTTESTTEST",
        aws_secret_access_key="test-secret",
        config=Config(signature_version="s3v4"),
    )
    monkeypatch.setattr(s3, "_s3_client", lambda: client)
    monkeypatch.setattr(s3, "_bucket", lambda: BUCKET)


def project_id_of(client: TestClient, key_headers: dict[str, str]) -> str:
    created = client.post(
        "/v1/files", json={"filename": "probe.csv"}, headers=key_headers
    ).json()["data"]
    return str(created["key"].split("/")[0])


def upload(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    return client.post(
        "/v1/files", json={"filename": "sales.csv", **body}, headers=headers
    )


def test_upload_url_is_scoped_to_project_and_size_capped(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    response = upload(client, key_headers, content_type="text/csv")
    assert response.status_code == 201
    assert "upload_url" in response.json()["message"]
    data = response.json()["data"]

    project_id, folder, file_id, name = data["key"].split("/")
    uuid.UUID(project_id), uuid.UUID(file_id)
    assert (folder, name) == ("uploads", "sales.csv")
    assert data["upload_url"] == f"https://s3.eu-north-1.amazonaws.com/{BUCKET}"
    assert data["max_size_bytes"] == 25 * 1024 * 1024

    fields = data["upload_fields"]
    assert fields["key"] == data["key"] and fields["Content-Type"] == "text/csv"
    policy = json.loads(base64.b64decode(fields["policy"]))
    assert ["content-length-range", 1, 25 * 1024 * 1024] in policy["conditions"]
    assert {"Content-Type": "text/csv"} in policy["conditions"]


def test_each_upload_gets_its_own_key(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    first = upload(client, key_headers).json()["data"]["key"]
    second = upload(client, key_headers).json()["data"]["key"]
    assert first != second


@pytest.mark.parametrize(
    ("filename", "stored_as"),
    [
        ("../../secret report.pdf", "secret_report.pdf"),
        ("a/b\\c.txt", "a_b_c.txt"),
        ("...", "file"),
    ],
)
def test_filenames_cannot_add_path_segments(
    client: TestClient, key_headers: dict[str, str], filename: str, stored_as: str
) -> None:
    key = upload(client, key_headers, filename=filename).json()["data"]["key"]
    assert len(key.split("/")) == 4
    assert key.split("/")[-1] == stored_as


def test_upload_rejects_bad_content_type(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    response = upload(client, key_headers, content_type="text/csv\r\nX-Evil: 1")
    assert response.status_code == 422


def test_files_require_an_api_key(client: TestClient) -> None:
    assert upload(client, {}).status_code == 401
    assert client.get("/v1/files/download", params={"key": "x"}).status_code == 401


def test_download_url_for_own_file(
    client: TestClient, key_headers: dict[str, str]
) -> None:
    key = upload(client, key_headers).json()["data"]["key"]
    response = client.get(
        "/v1/files/download", params={"key": key}, headers=key_headers
    )
    assert response.status_code == 200
    data = response.json()
    url = urlparse(data["url"])
    assert url.path == f"/{BUCKET}/{key}"
    assert parse_qs(url.query)["X-Amz-Expires"] == ["900"]
    assert data["expires_in_seconds"] == 900


@pytest.mark.parametrize(
    "make_key",
    [
        lambda own: f"{uuid.uuid4()}/uploads/x/sales.csv",
        lambda own: f"{own}/../{uuid.uuid4()}/sales.csv",
        lambda own: own,
    ],
    ids=["other-project", "dot-dot", "prefix-without-slash"],
)
def test_download_refuses_keys_outside_the_project(
    client: TestClient, key_headers: dict[str, str], make_key: Any
) -> None:
    own = project_id_of(client, key_headers)
    response = client.get(
        "/v1/files/download", params={"key": make_key(own)}, headers=key_headers
    )
    assert response.status_code == 404
