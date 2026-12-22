import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from rapidq.core.errors import AuthenticationError
from rapidq.models import ApiKey
from rapidq.services.api_keys import authenticate_api_key
from tests.conftest import LoginAs


def create_project(
    client: TestClient, headers: dict[str, str], name: str = "Billing"
) -> str:
    response = client.post("/v1/projects", json={"name": name}, headers=headers)
    assert response.status_code == 201
    project_id: str = response.json()["data"]["id"]
    return project_id


def create_key(
    client: TestClient, headers: dict[str, str], project_id: str
) -> dict[str, str]:
    response = client.post(
        f"/v1/projects/{project_id}/api-keys", json={"name": "ci"}, headers=headers
    )
    assert response.status_code == 201
    assert "not be shown again" in response.json()["message"]
    body: dict[str, str] = response.json()["data"]
    return body


def test_projects_require_auth(client: TestClient) -> None:
    assert client.get("/v1/projects").status_code == 401


def test_users_only_see_their_own_projects(
    client: TestClient, auth_headers: dict[str, str], login_as: LoginAs
) -> None:
    create_project(client, auth_headers, "Billing")
    other_headers = login_as("other@example.com")
    create_project(client, other_headers, "Billing")

    names = [p["name"] for p in client.get("/v1/projects", headers=auth_headers).json()]
    assert names == ["Billing"]


def test_duplicate_project_name_for_same_owner_conflicts(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    create_project(client, auth_headers, "Billing")
    response = client.post(
        "/v1/projects", json={"name": "Billing"}, headers=auth_headers
    )
    assert response.status_code == 409


def test_blank_project_name_is_rejected(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    response = client.post("/v1/projects", json={"name": "   "}, headers=auth_headers)
    assert response.status_code == 422


def test_api_key_is_shown_once_and_stored_hashed(
    client: TestClient, auth_headers: dict[str, str], db: Session
) -> None:
    project_id = create_project(client, auth_headers)
    created = create_key(client, auth_headers, project_id)

    assert created["key"].startswith("rq_")
    assert created["prefix"] == created["key"][:11]
    stored = db.scalars(select(ApiKey)).one()
    assert stored.key_hash != created["key"]

    listed = client.get(
        f"/v1/projects/{project_id}/api-keys", headers=auth_headers
    ).json()
    assert len(listed) == 1 and "key" not in listed[0]


def test_api_key_authenticates_until_revoked(
    client: TestClient, auth_headers: dict[str, str], db: Session
) -> None:
    project_id = create_project(client, auth_headers)
    created = create_key(client, auth_headers, project_id)
    assert str(authenticate_api_key(db, created["key"]).project_id) == project_id

    url = f"/v1/projects/{project_id}/api-keys/{created['id']}"
    first = client.delete(url, headers=auth_headers)
    assert first.status_code == 200
    assert "revoked" in first.json()["message"]
    assert first.json()["data"]["id"] == created["id"]
    assert first.json()["data"]["revoked_at"] is not None
    assert "key" not in first.json()["data"]
    second = client.delete(url, headers=auth_headers)
    assert second.status_code == 200
    assert second.json()["data"]["revoked_at"] == first.json()["data"]["revoked_at"]

    with pytest.raises(AuthenticationError):
        authenticate_api_key(db, created["key"])
    listed = client.get(
        f"/v1/projects/{project_id}/api-keys", headers=auth_headers
    ).json()
    assert listed[0]["revoked_at"] is not None


def test_unknown_api_key_is_rejected(db: Session) -> None:
    with pytest.raises(AuthenticationError):
        authenticate_api_key(db, "rq_does-not-exist")


def test_other_users_cannot_touch_my_project_keys(
    client: TestClient, auth_headers: dict[str, str], login_as: LoginAs
) -> None:
    project_id = create_project(client, auth_headers)
    created = create_key(client, auth_headers, project_id)
    intruder = login_as("intruder@example.com")

    base = f"/v1/projects/{project_id}/api-keys"
    assert client.post(base, json={"name": "x"}, headers=intruder).status_code == 404
    assert client.get(base, headers=intruder).status_code == 404
    assert client.delete(f"{base}/{created['id']}", headers=intruder).status_code == 404


def test_revoking_unknown_key_returns_404(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, auth_headers)
    response = client.delete(
        f"/v1/projects/{project_id}/api-keys/{uuid.uuid4()}", headers=auth_headers
    )
    assert response.status_code == 404


def test_project_list_includes_masked_keys_only(
    client: TestClient, auth_headers: dict[str, str], login_as: LoginAs
) -> None:
    project_id = create_project(client, auth_headers, "Billing")
    created = create_key(client, auth_headers, project_id)
    create_project(client, auth_headers, "Empty")
    other_headers = login_as("other@example.com")
    create_key(client, other_headers, create_project(client, other_headers, "Theirs"))

    projects = client.get("/v1/projects", headers=auth_headers).json()
    assert [p["name"] for p in projects] == ["Billing", "Empty"]
    assert projects[1]["api_keys"] == []

    (listed,) = projects[0]["api_keys"]
    assert listed["id"] == created["id"]
    assert listed["masked_key"] == created["prefix"] + "********"
    assert created["key"] not in str(projects)
    assert "key" not in listed and "key_hash" not in listed


def test_rotate_replaces_key_atomically(
    client: TestClient, auth_headers: dict[str, str], db: Session
) -> None:
    project_id = create_project(client, auth_headers)
    old = create_key(client, auth_headers, project_id)

    response = client.post(
        f"/v1/projects/{project_id}/api-keys/{old['id']}/rotate", headers=auth_headers
    )
    assert response.status_code == 201
    assert "old key no longer works" in response.json()["message"]
    new = response.json()["data"]
    assert new["key"].startswith("rq_") and new["key"] != old["key"]
    assert new["name"] == old["name"]

    with pytest.raises(AuthenticationError):
        authenticate_api_key(db, old["key"])
    assert str(authenticate_api_key(db, new["key"]).id) == new["id"]

    keys = client.get("/v1/projects", headers=auth_headers).json()[0]["api_keys"]
    active = [k["id"] for k in keys if k["revoked_at"] is None]
    assert active == [new["id"]]


def test_rotating_revoked_key_conflicts(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, auth_headers)
    key = create_key(client, auth_headers, project_id)
    base = f"/v1/projects/{project_id}/api-keys/{key['id']}"
    client.delete(base, headers=auth_headers)
    assert client.post(f"{base}/rotate", headers=auth_headers).status_code == 409


def test_cannot_rotate_another_users_key(
    client: TestClient, auth_headers: dict[str, str], login_as: LoginAs
) -> None:
    project_id = create_project(client, auth_headers)
    key = create_key(client, auth_headers, project_id)
    intruder = login_as("intruder@example.com")
    url = f"/v1/projects/{project_id}/api-keys/{key['id']}/rotate"
    assert client.post(url, headers=intruder).status_code == 404
    assert (
        client.post(
            f"/v1/projects/{project_id}/api-keys/{uuid.uuid4()}/rotate",
            headers=auth_headers,
        ).status_code
        == 404
    )
