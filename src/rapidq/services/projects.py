import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from rapidq.core.errors import ConflictError, NotFoundError
from rapidq.db.base import violated_constraint
from rapidq.models import Project


def create_project(db: Session, owner_id: uuid.UUID, name: str) -> Project:
    project = Project(owner_id=owner_id, name=name)
    db.add(project)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if violated_constraint(exc) == "uq_projects_owner_id_name":
            raise ConflictError("You already have a project with this name") from exc
        raise
    return project


def list_projects(db: Session, owner_id: uuid.UUID) -> Sequence[Project]:
    # selectinload fetches all projects' keys in one extra query instead of one per project
    query = (
        select(Project)
        .where(Project.owner_id == owner_id)
        .order_by(Project.created_at)
        .options(selectinload(Project.api_keys))
    )
    return db.scalars(query).all()


def get_owned_project(
    db: Session, owner_id: uuid.UUID, project_id: uuid.UUID
) -> Project:
    project = db.get(Project, project_id)
    # Same 404 for "missing" and "not yours" so project IDs can't be probed
    if project is None or project.owner_id != owner_id:
        raise NotFoundError("Project not found")
    return project
