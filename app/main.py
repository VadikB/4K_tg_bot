import asyncio
import logging
from contextlib import suppress

from aiogram import Bot

from app.application.assessments import AssessmentService
from app.application.participants import ParticipantService
from app.application.project_organizations import ProjectOrganizationWorker
from app.application.projects import ProjectService
from app.application.roles import RoleService
from app.bot import bot_commands, build_dispatcher
from app.config import IntegrationMode, Settings
from app.db import session_factory
from app.integrations.agent4k import Agent4KPort, DisabledAgent4KAdapter, HttpAgent4KAdapter


def make_agent4k_adapter(settings: Settings) -> Agent4KPort:
    if settings.agent4k_integration_mode in {IntegrationMode.HTTP, IntegrationMode.MOCK}:
        return HttpAgent4KAdapter(
            base_url=settings.agent4k_api_url,
            token=settings.agent4k_api_token,
        )
    return DisabledAgent4KAdapter()


async def run() -> None:
    settings = Settings()
    settings.validate_runtime()
    logging.basicConfig(level=settings.log_level)
    bot = Bot(token=settings.telegram_bot_token)
    factory = session_factory(settings.database_url)
    register_organizations = settings.agent4k_project_organization_registration_enabled
    project_service = ProjectService(
        factory,
        bootstrap_admin_ids=settings.bootstrap_admin_telegram_ids,
        superadmin_ids=settings.superadmin_telegram_ids,
        register_organizations=register_organizations,
    )
    participant_service = ParticipantService(
        factory, invitation_ttl_hours=settings.invitation_ttl_hours,
    )
    role_service = RoleService(factory)
    assessment_service = AssessmentService(factory)
    agent4k_adapter = make_agent4k_adapter(settings)
    registration_worker = (
        asyncio.create_task(ProjectOrganizationWorker(factory, agent4k_adapter).run())
        if register_organizations else None
    )
    try:
        await bot.set_my_commands(bot_commands())
        await build_dispatcher(
            project_service,
            participant_service,
            role_service,
            assessment_service,
            agent4k_adapter,
            settings.default_project_timezone,
        ).start_polling(bot)
    finally:
        if registration_worker is not None:
            registration_worker.cancel()
            with suppress(asyncio.CancelledError):
                await registration_worker
        if isinstance(agent4k_adapter, HttpAgent4KAdapter):
            await agent4k_adapter.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run())
