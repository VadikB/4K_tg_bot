import asyncio
import logging

from aiogram import Bot

from app.application.assessments import AssessmentService
from app.application.participants import ParticipantService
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
    project_service = ProjectService(
        session_factory(settings.database_url),
        bootstrap_admin_ids=settings.bootstrap_admin_telegram_ids,
        superadmin_ids=settings.superadmin_telegram_ids,
    )
    participant_service = ParticipantService(
        session_factory(settings.database_url),
        invitation_ttl_hours=settings.invitation_ttl_hours,
    )
    role_service = RoleService(session_factory(settings.database_url))
    assessment_service = AssessmentService(session_factory(settings.database_url))
    agent4k_adapter = make_agent4k_adapter(settings)
    try:
        await bot.set_my_commands(bot_commands())
        await build_dispatcher(
            project_service,
            participant_service,
            role_service,
            assessment_service,
            agent4k_adapter,
            settings.default_project_timezone,
            settings.single_participant_assessment_pilot,
            settings.assessment_menu_launch_targets,
        ).start_polling(bot)
    finally:
        if isinstance(agent4k_adapter, HttpAgent4KAdapter):
            await agent4k_adapter.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run())
