"""Delivery of durable 4K organization registration jobs."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import func

from app.integrations.agent4k import (
    Agent4KPort,
    Agent4KProjectConflictError,
    Agent4KUnavailableError,
)
from app.models import Project, ProjectOrganizationRegistration

logger = logging.getLogger(__name__)


class ProjectOrganizationWorker:
    def __init__(
        self, factory: async_sessionmaker[AsyncSession], adapter: Agent4KPort
    ) -> None:
        self._factory = factory
        self._adapter = adapter

    async def process_next(self) -> bool:
        async with self._factory.begin() as session:
            row = (await session.execute(
                select(ProjectOrganizationRegistration, Project.code)
                .join(Project, Project.id == ProjectOrganizationRegistration.project_id)
                .where(
                    ProjectOrganizationRegistration.organization_ref.is_(None),
                    ProjectOrganizationRegistration.blocked.is_(False),
                    ProjectOrganizationRegistration.next_attempt_at <= func.now(),
                )
                .order_by(
                    ProjectOrganizationRegistration.next_attempt_at,
                    ProjectOrganizationRegistration.project_id,
                )
                .limit(1)
                .with_for_update(of=ProjectOrganizationRegistration, skip_locked=True)
            )).one_or_none()
            if row is None:
                return False
            registration, project_code = row
            registration.attempts += 1
            registration.next_attempt_at = datetime.now(UTC) + timedelta(seconds=60)
            project_id, attempt = registration.project_id, registration.attempts

        organization_ref = None
        blocked = False
        try:
            organization_ref = await self._adapter.register_project_organization(
                project_ref=f"project:{project_id}", project_code=project_code
            )
        except Agent4KProjectConflictError:
            blocked = True
        except Agent4KUnavailableError:
            pass

        delay = min(5 * 2 ** min(attempt - 1, 6), 300)
        async with self._factory.begin() as session:
            await session.execute(
                update(ProjectOrganizationRegistration)
                .where(
                    ProjectOrganizationRegistration.project_id == project_id,
                    ProjectOrganizationRegistration.attempts == attempt,
                )
                .values(
                    organization_ref=organization_ref,
                    blocked=blocked,
                    next_attempt_at=datetime.now(UTC) + timedelta(seconds=delay),
                )
            )
        return True

    async def run(self) -> None:
        while True:
            try:
                if await self.process_next():
                    continue
            except SQLAlchemyError:
                logger.warning("4K project registration queue temporarily unavailable")
            await asyncio.sleep(5)
