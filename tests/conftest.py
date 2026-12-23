import os
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Engine, create_engine, make_url
from sqlalchemy.orm import Session

# Must run before the app is imported: tests must not report to the developer's Sentry project
os.environ["SENTRY_DSN"] = ""

from rapidq.api.main import app
from rapidq.aws import s3, sqs
from rapidq.db.base import Base
from rapidq.db.session import get_db
from rapidq.models import Job, JobPriority, Project, User
from rapidq.services import email as email_service


class _TestEnv(BaseSettings):
    model_config = SettingsConfigDict(env_file=(".env", ".env.local"), extra="ignore")

    test_database_url: str


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    url = make_url(_TestEnv().test_database_url).set(drivername="postgresql+psycopg")  # type: ignore[call-arg]
    # Guard: this fixture drops every table, so never point it at a real database
    assert url.database and "test" in url.database, (
        "TEST_DATABASE_URL must be a *test* database"
    )
    engine = create_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def db(engine: Engine) -> Iterator[Session]:
    with engine.connect() as connection:
        transaction = connection.begin()
        session = Session(
            bind=connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )
        yield session
        session.close()
        transaction.rollback()


@pytest.fixture
def client(db: Session) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@dataclass
class SentEmail:
    to: str
    subject: str
    text: str

    @property
    def code(self) -> str:
        match = re.search(r"\b\d{6}\b", self.text)
        assert match, f"No 6-digit code in email: {self.text!r}"
        return match.group()


@pytest.fixture(autouse=True)
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[SentEmail]:
    sent: list[SentEmail] = []

    def fake_send_email(to: str, subject: str, text: str, html: str) -> None:
        sent.append(SentEmail(to=to, subject=subject, text=text))

    # Tests must never reach the real email provider
    monkeypatch.setattr(email_service, "send_email", fake_send_email)
    return sent


@dataclass
class SentJobMessage:
    job_id: uuid.UUID
    worker_type: str
    priority: JobPriority
    delay_seconds: int = 0


@pytest.fixture(autouse=True)
def sqs_messages(monkeypatch: pytest.MonkeyPatch) -> list[SentJobMessage]:
    sent: list[SentJobMessage] = []

    def fake_send(
        job_id: uuid.UUID,
        worker_type: str,
        priority: JobPriority,
        delay_seconds: int = 0,
    ) -> None:
        sent.append(SentJobMessage(job_id, worker_type, priority, delay_seconds))

    # Tests must never reach real SQS
    monkeypatch.setattr(sqs, "send_job_message", fake_send)
    return sent


QueueDepths = dict[str, dict[str, int] | None]


@pytest.fixture(autouse=True)
def queue_depths(monkeypatch: pytest.MonkeyPatch) -> QueueDepths:
    depths: QueueDepths = {
        f"{worker_type}-{lane}": {"waiting": 0, "in_flight": 0, "delayed": 0}
        for worker_type in ("data", "documents", "images", "email")
        for lane in ("high", "standard", "dlq")
    }
    monkeypatch.setattr(sqs, "queue_depths", lambda: depths)
    return depths


@dataclass
class StoredObject:
    body: bytes
    content_type: str


@pytest.fixture(autouse=True)
def bucket(monkeypatch: pytest.MonkeyPatch) -> dict[str, StoredObject]:
    objects: dict[str, StoredObject] = {}

    def object_size(key: str) -> int | None:
        return len(objects[key].body) if key in objects else None

    def download_file(key: str, destination: Path) -> None:
        destination.write_bytes(objects[key].body)

    def upload_file(source: Path, key: str, content_type: str) -> None:
        objects[key] = StoredObject(source.read_bytes(), content_type)

    # Tests must never reach real S3
    monkeypatch.setattr(s3, "object_size", object_size)
    monkeypatch.setattr(s3, "download_file", download_file)
    monkeypatch.setattr(s3, "upload_file", upload_file)
    return objects


LoginAs = Callable[[str], dict[str, str]]


@pytest.fixture
def login_as(client: TestClient, outbox: list[SentEmail]) -> LoginAs:
    def register_verify_login(
        email: str, password: str = "s3cure-pass"
    ) -> dict[str, str]:
        credentials = {"email": email, "password": password}
        client.post("/v1/auth/register", json=credentials)
        code = outbox[-1].code
        client.post("/v1/auth/verify-email", json={"email": email, "code": code})
        response = client.post("/v1/auth/login", json=credentials)
        return {"Authorization": f"Bearer {response.json()['data']['access_token']}"}

    return register_verify_login


@pytest.fixture
def auth_headers(login_as: LoginAs) -> dict[str, str]:
    return login_as("owner@example.com")


def make_api_key(
    client: TestClient, user_headers: dict[str, str], name: str
) -> dict[str, str]:
    project = client.post("/v1/projects", json={"name": name}, headers=user_headers)
    project_id = project.json()["data"]["id"]
    key = client.post(
        f"/v1/projects/{project_id}/api-keys", json={"name": "ci"}, headers=user_headers
    )
    return {"X-API-Key": key.json()["data"]["key"]}


@pytest.fixture
def key_headers(client: TestClient, auth_headers: dict[str, str]) -> dict[str, str]:
    return make_api_key(client, auth_headers, "Billing")


MakeJob = Callable[..., Job]


@pytest.fixture
def make_job(db: Session) -> MakeJob:
    user = User(email=f"{uuid.uuid4().hex}@example.com", password_hash="x")
    db.add(user)
    db.flush()
    project = Project(owner_id=user.id, name="Worker")
    db.add(project)
    db.commit()

    def create(**overrides: Any) -> Job:
        values: dict[str, Any] = {
            "project_id": project.id,
            "type": "echo",
            "payload": {"message": "hi", "sleep_seconds": 0, "fail": False},
            "priority": JobPriority.NORMAL,
            "max_attempts": 3,
            "timeout_seconds": 30,
            **overrides,
        }
        job = Job(**values)
        db.add(job)
        db.commit()
        return job

    return create
