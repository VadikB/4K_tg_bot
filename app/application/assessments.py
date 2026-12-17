import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.participants import ParticipantService
from app.application.projects import (
    AccessDeniedError,
    TelegramIdentity,
    normalize_project_code,
)
from app.application.roles import RoleView, definition_checksum
from app.config import AssessmentLaunchTarget, SingleParticipantAssessmentPilot
from app.integrations.agent4k import (
    Agent4KChannelActionError,
    Agent4KPort,
    Agent4KUnavailableError,
    EducationalChannelState,
    EducationalProgramConnection,
    EducationalProgramOption,
)
from app.models import (
    AssessmentAssignment,
    AssessmentContextPreparation,
    AuditEvent,
    CaseDelivery,
    ParticipantRole,
    Project,
    ProjectAssessmentContextSnapshot,
    ProjectAssessmentSpec,
    ProjectParticipant,
    ProjectRole,
    ProjectRoleVersion,
    ProjectStage,
    RoleProfileBinding,
    StudentChannelInputBinding,
    User,
    UserSystemRole,
)
from app.role_catalog import load_role_catalog

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
RECIPIENT_POLICIES = frozenset({"participant", "instructor", "participant_and_instructor"})
CHANNEL_SEND_LEASE = timedelta(minutes=5)
ASSESSMENT_TURN_KEY_PREFIX = "tg-assessment-turn:"


class AssessmentError(RuntimeError):
    pass


@dataclass(frozen=True)
class AssessmentSpecDraft:
    assessment_configuration_ref: str
    assessment_configuration_checksum: str
    methodology_ref: str
    required_case_count: int | None
    available_from: date | None
    available_until: date | None
    result_recipient_policy: str


@dataclass(frozen=True)
class AssessmentSpecView:
    project_code: str
    version: int
    status: str
    required_case_count: int | None
    checksum: str
    runtime_admission: str


@dataclass(frozen=True)
class AssessmentAssignmentView:
    id: int
    project_code: str
    role_code: str
    role_version: int
    spec_version: int
    status: str
    required_cases: int | None
    completed_cases: int
    remaining_cases: int | None
    has_active_case: bool
    runtime_connected: bool


@dataclass(frozen=True)
class AssessmentSelection:
    spec_version: int
    role_version: int


@dataclass(frozen=True)
class AssessmentContextSnapshotView:
    id: int
    assignment_id: int
    assignment_ref: str
    status: str
    checksum: str


@dataclass(frozen=True)
class AssessmentContextPreparationView:
    assignment_id: int
    operation_id: str
    status: str
    reasons: tuple[str, ...]
    cycle_id: str | None


@dataclass(frozen=True)
class StudentChannelAssignmentView:
    assignment_id: int
    assignment_ref: str
    project_code: str
    project_name: str
    role_code: str
    role_name: str
    role_version: int


@dataclass(frozen=True)
class SubmittedChannelInput:
    assignment_id: int
    state: EducationalChannelState


def validate_spec_draft(draft: AssessmentSpecDraft) -> AssessmentSpecDraft:
    configuration_ref = draft.assessment_configuration_ref.strip()
    methodology_ref = draft.methodology_ref.strip()
    checksum = draft.assessment_configuration_checksum.strip().lower()
    if not configuration_ref or len(configuration_ref) > 255:
        raise ValueError("Укажите ссылку на конфигурацию оценки длиной до 255 символов.")
    if not SHA256_RE.fullmatch(checksum):
        raise ValueError("Checksum конфигурации должен быть SHA-256 из 64 hex-символов.")
    if not methodology_ref or len(methodology_ref) > 255:
        raise ValueError("Укажите ссылку на версию методологии.")
    if draft.required_case_count is not None and not 1 <= draft.required_case_count <= 100:
        raise ValueError("Число кейсов должно быть от 1 до 100.")
    if draft.available_from and draft.available_until:
        if draft.available_until < draft.available_from:
            raise ValueError("Конец периода оценки не может быть раньше начала.")
    if draft.result_recipient_policy not in RECIPIENT_POLICIES:
        raise ValueError("Неизвестная политика получателей результата.")
    return AssessmentSpecDraft(
        assessment_configuration_ref=configuration_ref,
        assessment_configuration_checksum=checksum,
        methodology_ref=methodology_ref,
        required_case_count=draft.required_case_count,
        available_from=draft.available_from,
        available_until=draft.available_until,
        result_recipient_policy=draft.result_recipient_policy,
    )


async def _require_admin(session: AsyncSession, identity: TelegramIdentity) -> User:
    actor = await session.scalar(
        select(User).where(User.telegram_user_id == identity.telegram_user_id)
    )
    if actor is None or not actor.is_active:
        raise AccessDeniedError("Пользователь не зарегистрирован.")
    if await session.get(UserSystemRole, (actor.id, "admin")) is None:
        raise AccessDeniedError("Управлять оценками может только администратор.")
    return actor


async def _project(session: AsyncSession, code: str) -> Project:
    project = await session.scalar(
        select(Project).where(Project.code == normalize_project_code(code))
    )
    if project is None:
        raise AssessmentError("Проект с таким кодом не найден.")
    return project


async def _published_spec(session: AsyncSession, project_id: int) -> ProjectAssessmentSpec | None:
    return await session.scalar(
        select(ProjectAssessmentSpec)
        .where(
            ProjectAssessmentSpec.project_id == project_id,
            ProjectAssessmentSpec.status == "published",
        )
        .order_by(ProjectAssessmentSpec.version.desc())
    )


async def _assigned_role_versions(
    session: AsyncSession, *, participant_id: int, role_code: str | None = None,
) -> list[tuple[ProjectRoleVersion, ProjectRole]]:
    query = (
        select(ProjectRoleVersion, ProjectRole)
        .join(ParticipantRole, ParticipantRole.project_role_version_id == ProjectRoleVersion.id)
        .join(ProjectRole, ProjectRole.id == ProjectRoleVersion.project_role_id)
        .where(
            ParticipantRole.participant_id == participant_id,
            ProjectRoleVersion.status == "published",
        )
        .order_by(ProjectRoleVersion.version.desc())
    )
    if role_code is not None:
        query = query.where(ProjectRole.code == role_code.strip().lower()).limit(1)
    return [(version, role) for version, role in await session.execute(query)]


def _period(
    draft: AssessmentSpecDraft, timezone_name: str
) -> tuple[datetime | None, datetime | None]:
    timezone = ZoneInfo(timezone_name)
    start = (
        datetime.combine(draft.available_from, time.min, timezone).astimezone(UTC)
        if draft.available_from
        else None
    )
    end = (
        datetime.combine(draft.available_until, time.max, timezone).astimezone(UTC)
        if draft.available_until
        else None
    )
    return start, end


class AssessmentService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create_spec_draft(
        self,
        identity: TelegramIdentity,
        *,
        project_code: str,
        draft: AssessmentSpecDraft,
    ) -> AssessmentSpecView:
        validated = validate_spec_draft(draft)
        async with self._session_factory.begin() as session:
            actor = await _require_admin(session, identity)
            project = await _project(session, project_code)
            existing_draft = await session.scalar(
                select(ProjectAssessmentSpec.id).where(
                    ProjectAssessmentSpec.project_id == project.id,
                    ProjectAssessmentSpec.status == "draft",
                )
            )
            if existing_draft is not None:
                raise AssessmentError("У проекта уже есть draft спецификации.")
            latest = await session.scalar(
                select(func.max(ProjectAssessmentSpec.version)).where(
                    ProjectAssessmentSpec.project_id == project.id
                )
            )
            version = int(latest or 0) + 1
            available_from, available_until = _period(validated, project.timezone)
            snapshot = {
                "schema_version": 2 if validated.required_case_count is None else 1,
                "kind": "project_assessment_spec",
                "project_code": project.code,
                "version": version,
                "assessment_configuration": {
                    "ref": validated.assessment_configuration_ref,
                    "checksum": validated.assessment_configuration_checksum,
                },
                "methodology_ref": validated.methodology_ref,
                "daily_case_limit": 1,
                "timezone": project.timezone,
                "available_from": available_from.isoformat() if available_from else None,
                "available_until": available_until.isoformat() if available_until else None,
                "result_recipient_policy": validated.result_recipient_policy,
                "runtime_admission": "pending_agent4k_verification",
            }
            if validated.required_case_count is not None:
                snapshot["required_case_count"] = validated.required_case_count
            checksum = definition_checksum(snapshot)
            spec = ProjectAssessmentSpec(
                project_id=project.id,
                version=version,
                status="draft",
                assessment_configuration_ref=validated.assessment_configuration_ref,
                assessment_configuration_checksum=validated.assessment_configuration_checksum,
                methodology_ref=validated.methodology_ref,
                required_case_count=validated.required_case_count,
                daily_case_limit=1,
                timezone=project.timezone,
                available_from=available_from,
                available_until=available_until,
                result_recipient_policy=validated.result_recipient_policy,
                snapshot_json=snapshot,
                checksum=checksum,
            )
            session.add(spec)
            await session.flush()
            session.add(
                AuditEvent(
                    actor_user_id=actor.id,
                    project_id=project.id,
                    entity_type="project_assessment_spec",
                    entity_id=str(spec.id),
                    action="draft_created",
                    payload_json={
                        "version": version,
                        "runtime_admission": snapshot["runtime_admission"],
                    },
                )
            )
            return AssessmentSpecView(
                project.code, version, "draft", validated.required_case_count, checksum,
                str(snapshot["runtime_admission"]),
            )

    async def publish_spec(
        self, identity: TelegramIdentity, *, project_code: str,
        expected_version: int | None = None,
    ) -> AssessmentSpecView:
        async with self._session_factory.begin() as session:
            actor = await _require_admin(session, identity)
            project = await _project(session, project_code)
            spec = await session.scalar(
                select(ProjectAssessmentSpec)
                .where(
                    ProjectAssessmentSpec.project_id == project.id,
                    ProjectAssessmentSpec.status == "draft",
                    *([ProjectAssessmentSpec.version == expected_version]
                      if expected_version is not None else []),
                )
                .order_by(ProjectAssessmentSpec.version.desc())
                .with_for_update()
            )
            if spec is None:
                raise AssessmentError(
                    "Эти настройки уже утверждены или недоступны. Проверьте /specs."
                )
            if definition_checksum(dict(spec.snapshot_json)) != spec.checksum:
                raise AssessmentError("Checksum snapshot спецификации не совпадает.")
            spec.status = "published"
            spec.published_at = datetime.now(UTC)
            session.add(
                AuditEvent(
                    actor_user_id=actor.id,
                    project_id=project.id,
                    entity_type="project_assessment_spec",
                    entity_id=str(spec.id),
                    action="published",
                    payload_json={"version": spec.version, "runtime_admission": "pending"},
                )
            )
            return AssessmentSpecView(
                project.code,
                spec.version,
                spec.status,
                spec.required_case_count,
                spec.checksum,
                str(spec.snapshot_json["runtime_admission"]),
            )

    async def list_assignment_choices(
        self, identity: TelegramIdentity, *, project_code: str, participant_id: int,
    ) -> tuple[int, list[RoleView]]:
        catalog = load_role_catalog()
        async with self._session_factory() as session:
            actor = await _require_admin(session, identity)
            project = await _project(session, project_code)
            if project.created_by_user_id != actor.id:
                raise AccessDeniedError("Назначение доступно владельцу проекта.")
            participant = await session.get(ProjectParticipant, participant_id)
            if (
                participant is None or participant.project_id != project.id
                or participant.status != "active"
            ):
                raise AssessmentError("Активный участник не найден в проекте.")
            spec = await _published_spec(session, project.id)
            if spec is None:
                raise AssessmentError(
                    "У проекта нет опубликованной спецификации. Откройте /new_spec."
                )
            rows = await _assigned_role_versions(session, participant_id=participant.id)
            latest: dict[str, tuple[ProjectRoleVersion, str]] = {}
            for version, role in rows:
                if catalog.find(role.code):
                    latest.setdefault(role.code, (version, role.name))
            if not latest:
                return spec.version, []
            mapped_ids = set(await session.scalars(
                select(RoleProfileBinding.project_role_version_id).where(
                    RoleProfileBinding.project_role_version_id.in_(
                        [version.id for version, _ in latest.values()]
                    )
                )
            ))
            return spec.version, [
                RoleView(code, name, version.version, version.status, version.checksum)
                for code, (version, name) in sorted(latest.items())
                if version.id in mapped_ids or (
                    version.agent4k_role_profile_version_id is not None
                    and version.agent4k_role_profile_checksum is not None
                )
            ]

    async def assign(
        self,
        identity: TelegramIdentity,
        *,
        project_code: str,
        participant_id: int,
        role_code: str,
        launch_target: AssessmentLaunchTarget | None = None,
        selection: AssessmentSelection | None = None,
    ) -> AssessmentAssignmentView:
        if load_role_catalog().find(role_code) is None:
            raise AssessmentError("Для этой роли оценка в текущем семестре не предусмотрена.")
        async with self._session_factory.begin() as session:
            actor = await _require_admin(session, identity)
            project = await _project(session, project_code)
            participant = await session.get(
                ProjectParticipant, participant_id, with_for_update=True,
            )
            if participant is None or participant.project_id != project.id:
                raise AssessmentError("Участник не найден в этом проекте.")
            if selection and project.created_by_user_id != actor.id:
                raise AccessDeniedError("Назначение доступно владельцу проекта.")
            if selection and participant.status != "active":
                raise AssessmentError("Участник больше не активен в проекте.")
            spec = await _published_spec(session, project.id)
            if spec is None:
                raise AssessmentError("У проекта нет опубликованной спецификации.")
            if selection and spec.version != selection.spec_version:
                raise AssessmentError(
                    "Спецификация изменилась. Откройте /assign_assessment заново."
                )
            if launch_target and (
                project.code != launch_target.project_code
                or project.created_by_user_id != actor.id
                or participant.status != "active"
                or role_code != launch_target.project_role_code
                or spec.checksum != launch_target.spec_checksum
                or definition_checksum(dict(spec.snapshot_json)) != spec.checksum
            ):
                raise AssessmentError("Проверьте утверждённую роль и спецификацию оценки.")
            assigned_roles = await _assigned_role_versions(
                session, participant_id=participant.id, role_code=role_code,
            )
            if not assigned_roles:
                raise AssessmentError("Участнику не назначена опубликованная версия роли.")
            role_version, role = assigned_roles[0]
            if selection and role_version.version != selection.role_version:
                raise AssessmentError("Роль изменилась. Откройте /assign_assessment заново.")
            binding = await session.scalar(
                select(RoleProfileBinding)
                .where(RoleProfileBinding.project_role_version_id == role_version.id)
                .order_by(RoleProfileBinding.version.desc())
            )
            if binding is None and (
                role_version.agent4k_role_profile_version_id is None
                or role_version.agent4k_role_profile_checksum is None
            ):
                raise AssessmentError(
                    "Оценка для этой роли ожидает сопоставления с опубликованной ролью 4К."
                )
            target_role_id = (
                binding.agent4k_role_profile_version_id
                if binding is not None
                else role_version.agent4k_role_profile_version_id
            )
            if launch_target and target_role_id != launch_target.role_profile_version_id:
                raise AssessmentError("Для запуска требуется утверждённое сопоставление роли 4К.")
            assignment = await session.scalar(
                select(AssessmentAssignment).where(
                    AssessmentAssignment.participant_id == participant.id,
                    AssessmentAssignment.project_assessment_spec_id == spec.id,
                    AssessmentAssignment.project_role_version_id == role_version.id,
                )
            )
            if launch_target and assignment is not None and (
                assignment.status not in {"assigned", "active"}
                or assignment.role_profile_binding_id != (binding.id if binding else None)
            ):
                raise AssessmentError("Проверьте статус и роль ранее созданного назначения.")
            if assignment is None:
                assignment = AssessmentAssignment(
                    participant_id=participant.id,
                    project_assessment_spec_id=spec.id,
                    project_role_version_id=role_version.id,
                    role_profile_binding_id=binding.id if binding else None,
                    status="assigned",
                    assigned_by_user_id=actor.id,
                )
                session.add(assignment)
                await session.flush()
                session.add(
                    AuditEvent(
                        actor_user_id=actor.id,
                        project_id=project.id,
                        entity_type="assessment_assignment",
                        entity_id=str(assignment.id),
                        action="assigned",
                        payload_json={
                            "spec_version": spec.version,
                            "role_version_id": role_version.id,
                            "runtime_connected": False,
                        },
                    )
                )
            return AssessmentAssignmentView(
                assignment.id, project.code, role.code, role_version.version, spec.version,
                assignment.status, spec.required_case_count, 0, spec.required_case_count,
                False, assignment.external_cycle_id is not None,
            )

    async def start_single_participant_pilot(
        self,
        identity: TelegramIdentity,
        *,
        pilot: SingleParticipantAssessmentPilot,
        participants: ParticipantService,
        adapter: Agent4KPort,
    ) -> AssessmentContextPreparationView:
        async with self._session_factory() as session:
            actor = await _require_admin(session, identity)
            project = await _project(session, pilot.project_code)
            if project.created_by_user_id != actor.id:
                raise AccessDeniedError("Назначение доступно владельцу проекта.")
            active_ids = list(await session.scalars(
                select(ProjectParticipant.id)
                .join(User, User.id == ProjectParticipant.user_id)
                .where(
                    ProjectParticipant.project_id == project.id,
                    ProjectParticipant.status == "active",
                    User.is_active.is_(True),
                )
                .limit(2)
            ))
        if len(active_ids) != 1:
            raise AssessmentError("Для пилота нужен один активный участник.")
        participant_id = active_ids[0]
        assignment = await self.assign(
            identity, project_code=pilot.project_code, participant_id=participant_id,
            role_code=pilot.project_role_code, launch_target=pilot,
        )
        await participants.link_assessment_subject(
            identity, project_code=pilot.project_code, participant_id=participant_id,
            organization_ref=f"organization:{pilot.organization_id}", adapter=adapter,
            registered_project=True,
        )
        return await self.launch_assigned_assessment(
            identity, assignment_id=assignment.id, target=pilot, adapter=adapter,
        )

    async def launch_assigned_assessment(
        self,
        identity: TelegramIdentity,
        *,
        assignment_id: int,
        target: AssessmentLaunchTarget,
        adapter: Agent4KPort,
    ) -> AssessmentContextPreparationView:
        await self.publish_context_snapshot(identity, assignment_id=assignment_id)
        preparation = await self.prepare_external_context(
            identity, assignment_id=assignment_id, adapter=adapter,
            expected_organization_id=target.organization_id,
        )
        if (
            preparation.status != "awaiting_admission"
            or "PROGRAM_NOT_CONNECTED" not in preparation.reasons
        ):
            return preparation
        compatible = await self.list_compatible_programs(
            identity, assignment_id=assignment_id, adapter=adapter,
        )
        approved = [
            item for item in compatible
            if item.code == target.program_code and item.version == target.program_version
        ]
        if len(approved) != 1:
            raise AssessmentError(
                f"Нужно проверить допуск программы "
                f"{target.program_code} v{target.program_version} для этого проекта."
            )
        option = approved[0]
        connected = await self.connect_compatible_program(
            identity, assignment_id=assignment_id, program_definition_id=option.id,
            adapter=adapter,
        )
        if (connected.program_definition_id, connected.program_code, connected.program_version) != (
            option.id, option.code, option.version,
        ):
            raise AssessmentError("4К вернул другую программу. Проверьте подключение.")
        return await self.prepare_external_context(
            identity, assignment_id=assignment_id, adapter=adapter,
            expected_organization_id=target.organization_id,
        )

    async def publish_context_snapshot(
        self, identity: TelegramIdentity, *, assignment_id: int
    ) -> AssessmentContextSnapshotView:
        async with self._session_factory.begin() as session:
            actor = await _require_admin(session, identity)
            assignment = await session.scalar(
                select(AssessmentAssignment)
                .where(AssessmentAssignment.id == assignment_id)
                .with_for_update()
            )
            if assignment is None:
                raise AssessmentError("Назначение оценки не найдено.")
            existing = await session.scalar(
                select(ProjectAssessmentContextSnapshot).where(
                    ProjectAssessmentContextSnapshot.assessment_assignment_id
                    == assignment.id
                )
            )
            if existing is not None:
                if definition_checksum(dict(existing.snapshot_json)) != existing.checksum:
                    raise AssessmentError("Checksum snapshot контекста не совпадает.")
                return AssessmentContextSnapshotView(
                    existing.id,
                    assignment.id,
                    existing.assignment_ref,
                    existing.status,
                    existing.checksum,
                )
            if assignment.status not in {"assigned", "active"}:
                raise AssessmentError(
                    "Контекст можно опубликовать только для активного назначения."
                )

            participant = await session.get(ProjectParticipant, assignment.participant_id)
            spec = await session.get(
                ProjectAssessmentSpec, assignment.project_assessment_spec_id
            )
            role_version = await session.get(
                ProjectRoleVersion, assignment.project_role_version_id
            )
            if participant is None or spec is None or role_version is None:
                raise AssessmentError("Контекст назначения неполон.")
            project = await session.get(Project, participant.project_id)
            role = await session.get(ProjectRole, role_version.project_role_id)
            if project is None or role is None or spec.project_id != project.id:
                raise AssessmentError("Контекст назначения противоречив.")
            if participant.agent4k_user_id is None and (
                participant.external_subject_ref is None or participant.agent4k_linked_at is None
            ):
                raise AssessmentError(
                    "Непрозрачная связь участника с контуром оценки ещё не настроена."
                )
            if not project.course_external_id:
                raise AssessmentError("У проекта отсутствует идентификатор курса.")
            if spec.status != "published":
                raise AssessmentError("Спецификация оценки не опубликована.")
            if role_version.status != "published":
                raise AssessmentError("Версия проектной роли не опубликована.")
            binding = (
                await session.get(RoleProfileBinding, assignment.role_profile_binding_id)
                if assignment.role_profile_binding_id is not None
                else None
            )
            if assignment.role_profile_binding_id is not None and binding is None:
                raise AssessmentError("Закреплённое сопоставление роли не найдено.")
            if binding is not None and binding.project_role_version_id != role_version.id:
                raise AssessmentError("Сопоставление роли противоречит назначению.")
            role_profile_id = (
                binding.agent4k_role_profile_version_id
                if binding is not None
                else role_version.agent4k_role_profile_version_id
            )
            role_profile_checksum = (
                binding.agent4k_role_profile_checksum
                if binding is not None
                else role_version.agent4k_role_profile_checksum
            )
            if role_profile_id is None or role_profile_checksum is None:
                raise AssessmentError("Проектная роль не связана с RoleProfileVersion 4К.")

            stages = list(
                await session.scalars(
                    select(ProjectStage)
                    .where(ProjectStage.project_id == project.id)
                    .order_by(ProjectStage.id)
                )
            )
            assignment_ref = f"edu:4k-tg-bot:p{project.id}:a{assignment.id}"
            assessment_spec_snapshot: dict[str, object] = {
                "version": spec.version,
                "checksum": spec.checksum,
                "assessment_configuration_ref": spec.assessment_configuration_ref,
                "assessment_configuration_checksum": spec.assessment_configuration_checksum,
                "methodology_ref": spec.methodology_ref,
                "daily_case_limit": spec.daily_case_limit,
                "timezone": spec.timezone,
                "available_from": (
                    spec.available_from.isoformat() if spec.available_from else None
                ),
                "available_until": (
                    spec.available_until.isoformat() if spec.available_until else None
                ),
                "result_recipient_policy": spec.result_recipient_policy,
            }
            if spec.required_case_count is not None:
                assessment_spec_snapshot["required_case_count"] = spec.required_case_count
            snapshot = {
                "schema_version": 1,
                "kind": "educational_project_assessment_context",
                "assignment_ref": assignment_ref,
                "course": {
                    "external_id": project.course_external_id,
                    "name": project.course,
                    "cohort": project.cohort,
                },
                "project": {
                    "local_ref": f"project:{project.id}",
                    "code": project.code,
                    "name": project.name,
                    "business_problem": project.business_problem,
                    "expected_result": project.expected_result,
                    "description": project.description,
                    "timezone": project.timezone,
                    "stages": [
                        {
                            "stage": stage.stage,
                            "description": stage.description,
                            "expected_artifacts": list(stage.expected_artifacts_json),
                            "status": stage.status,
                        }
                        for stage in stages
                    ],
                },
                "participant": {
                    "local_ref": f"participant:{participant.id}",
                    **({"external_subject_ref": participant.external_subject_ref}
                       if participant.external_subject_ref else
                       {"agent4k_user_id": participant.agent4k_user_id}),
                },
                "role": {
                    "code": role.code,
                    "name": role.name,
                    "project_role_version": role_version.version,
                    "project_role_checksum": role_version.checksum,
                    "definition": dict(role_version.definition_json),
                    "agent4k_role_profile_version_id": role_profile_id,
                    "agent4k_role_profile_checksum": role_profile_checksum,
                },
                "assessment_spec": assessment_spec_snapshot,
            }
            checksum = definition_checksum(snapshot)
            context = ProjectAssessmentContextSnapshot(
                assessment_assignment_id=assignment.id,
                assignment_ref=assignment_ref,
                status="published",
                snapshot_json=snapshot,
                checksum=checksum,
                published_by_user_id=actor.id,
            )
            session.add(context)
            await session.flush()
            session.add(
                AuditEvent(
                    actor_user_id=actor.id,
                    project_id=project.id,
                    entity_type="project_assessment_context_snapshot",
                    entity_id=str(context.id),
                    action="published",
                    payload_json={
                        "assignment_id": assignment.id,
                        "assignment_ref": assignment_ref,
                        "checksum": checksum,
                    },
                )
            )
            return AssessmentContextSnapshotView(
                context.id, assignment.id, assignment_ref, context.status, checksum
            )

    async def prepare_external_context(
        self,
        identity: TelegramIdentity,
        *,
        assignment_id: int,
        adapter: Agent4KPort,
        expected_organization_id: int | None = None,
    ) -> AssessmentContextPreparationView:
        async with self._session_factory() as session:
            await _require_admin(session, identity)
            context = await session.scalar(
                select(ProjectAssessmentContextSnapshot)
                .join(
                    AssessmentAssignment,
                    AssessmentAssignment.id
                    == ProjectAssessmentContextSnapshot.assessment_assignment_id,
                )
                .where(AssessmentAssignment.id == assignment_id)
            )
            if context is None:
                raise AssessmentError("Сначала опубликуйте контекст назначения.")
            snapshot = dict(context.snapshot_json)
            checksum = context.checksum
            context_id = context.id
            if definition_checksum(snapshot) != checksum:
                raise AssessmentError("Checksum snapshot контекста не совпадает.")

        try:
            external = await adapter.prepare_educational_context(
                snapshot=snapshot, checksum=checksum
            )
        except Agent4KUnavailableError as exc:
            raise AssessmentError("4К недоступен; подготовку можно повторить позже.") from exc
        if external.assignment_ref != str(snapshot["assignment_ref"]):
            raise AssessmentError("4К вернул другой assignment_ref.")
        if (
            expected_organization_id is not None
            and external.organization_id != expected_organization_id
        ):
            raise AssessmentError("4К вернул другую организацию. Проверьте настройку проекта.")
        if external.status == "prepared" and not external.cycle_id:
            raise AssessmentError("4К вернул prepared без cycle_id.")

        async with self._session_factory.begin() as session:
            actor = await _require_admin(session, identity)
            current = await session.scalar(
                select(ProjectAssessmentContextSnapshot)
                .where(ProjectAssessmentContextSnapshot.id == context_id)
                .with_for_update()
            )
            if current is None or current.checksum != checksum:
                raise AssessmentError("Snapshot контекста изменился во время подготовки.")
            state = await session.scalar(
                select(AssessmentContextPreparation).where(
                    AssessmentContextPreparation.context_snapshot_id == context_id
                )
            )
            if state is None:
                state = AssessmentContextPreparation(
                    context_snapshot_id=context_id,
                    external_operation_id=external.operation_id,
                    external_organization_id=external.organization_id,
                    external_assignment_id=external.assignment_id,
                    status=external.status,
                    reasons_json=list(external.reasons),
                    external_cycle_id=external.cycle_id,
                )
                session.add(state)
            else:
                state.external_operation_id = external.operation_id
                state.external_organization_id = external.organization_id
                state.external_assignment_id = external.assignment_id
                state.status = external.status
                state.reasons_json = list(external.reasons)
                state.external_cycle_id = external.cycle_id
                state.checked_at = datetime.now(UTC)
            assignment = await session.get(AssessmentAssignment, assignment_id)
            if assignment is None:
                raise AssessmentError("Назначение оценки не найдено.")
            if external.status == "prepared" and external.cycle_id:
                assignment.external_cycle_id = external.cycle_id
            session.add(
                AuditEvent(
                    actor_user_id=actor.id,
                    project_id=None,
                    entity_type="assessment_context_preparation",
                    entity_id=str(context_id),
                    action="checked",
                    payload_json={
                        "status": external.status,
                        "operation_id": external.operation_id,
                        "reasons": list(external.reasons),
                    },
                )
            )
        return AssessmentContextPreparationView(
            assignment_id,
            external.operation_id,
            external.status,
            external.reasons,
            external.cycle_id,
        )

    async def list_compatible_programs(
        self, identity: TelegramIdentity, *, assignment_id: int, adapter: Agent4KPort
    ) -> tuple[EducationalProgramOption, ...]:
        async with self._session_factory() as session:
            await _require_admin(session, identity)
            context = await session.scalar(
                select(ProjectAssessmentContextSnapshot).where(
                    ProjectAssessmentContextSnapshot.assessment_assignment_id
                    == assignment_id
                )
            )
            if context is None:
                raise AssessmentError("Сначала опубликуйте контекст назначения.")
            assignment_ref = context.assignment_ref
        try:
            return await adapter.list_educational_programs(
                assignment_ref=assignment_ref
            )
        except Agent4KUnavailableError as exc:
            raise AssessmentError("4К недоступен; запрос можно повторить позже.") from exc

    async def connect_compatible_program(
        self,
        identity: TelegramIdentity,
        *,
        assignment_id: int,
        program_definition_id: int,
        adapter: Agent4KPort,
    ) -> EducationalProgramConnection:
        async with self._session_factory() as session:
            actor = await _require_admin(session, identity)
            context = await session.scalar(
                select(ProjectAssessmentContextSnapshot).where(
                    ProjectAssessmentContextSnapshot.assessment_assignment_id
                    == assignment_id
                )
            )
            if context is None:
                raise AssessmentError("Сначала опубликуйте контекст назначения.")
            assignment_ref = context.assignment_ref
            context_id = context.id
            operation_id = f"tg-connect-program:{context_id}:{program_definition_id}"
            actor_id = actor.id
        try:
            connected = await adapter.connect_educational_program(
                assignment_ref=assignment_ref,
                program_definition_id=program_definition_id,
                operation_id=operation_id,
            )
        except Agent4KUnavailableError as exc:
            raise AssessmentError("Программа несовместима или 4К недоступен.") from exc
        async with self._session_factory.begin() as session:
            await _require_admin(session, identity)
            session.add(
                AuditEvent(
                    actor_user_id=actor_id,
                    project_id=None,
                    entity_type="assessment_program_connection",
                    entity_id=str(context_id),
                    action="connected",
                    payload_json={
                        "assignment_id": assignment_id,
                        "program_definition_id": connected.program_definition_id,
                        "operation_id": operation_id,
                    },
                )
            )
        return connected

    async def my_progress(self, identity: TelegramIdentity) -> list[AssessmentAssignmentView]:
        async with self._session_factory() as session:
            user = await session.scalar(
                select(User).where(User.telegram_user_id == identity.telegram_user_id)
            )
            if user is None or not user.is_active:
                return []
            rows = (
                await session.execute(
                    select(
                        AssessmentAssignment,
                        Project,
                        ProjectAssessmentSpec,
                        ProjectRole,
                        ProjectRoleVersion,
                    )
                    .join(
                        ProjectParticipant,
                        ProjectParticipant.id == AssessmentAssignment.participant_id,
                    )
                    .join(Project, Project.id == ProjectParticipant.project_id)
                    .join(
                        ProjectAssessmentSpec,
                        ProjectAssessmentSpec.id
                        == AssessmentAssignment.project_assessment_spec_id,
                    )
                    .join(
                        ProjectRoleVersion,
                        ProjectRoleVersion.id == AssessmentAssignment.project_role_version_id,
                    )
                    .join(ProjectRole, ProjectRole.id == ProjectRoleVersion.project_role_id)
                    .where(ProjectParticipant.user_id == user.id)
                    .order_by(Project.code, AssessmentAssignment.id)
                )
            ).all()
            result = []
            for assignment, project, spec, role, role_version in rows:
                completed = int(
                    await session.scalar(
                        select(func.count()).select_from(CaseDelivery).where(
                            CaseDelivery.assessment_assignment_id == assignment.id,
                            CaseDelivery.status == "completed",
                        )
                    )
                    or 0
                )
                active = bool(
                    await session.scalar(
                        select(func.count()).select_from(CaseDelivery).where(
                            CaseDelivery.assessment_assignment_id == assignment.id,
                            CaseDelivery.status.in_(("reserved", "issued")),
                        )
                    )
                )
                result.append(
                    AssessmentAssignmentView(
                        assignment.id,
                        project.code,
                        role.code,
                        role_version.version,
                        spec.version,
                        assignment.status,
                        spec.required_case_count,
                        completed,
                        max(spec.required_case_count - completed, 0)
                        if spec.required_case_count is not None else None,
                        active,
                        assignment.external_cycle_id is not None,
                    )
                )
            return result

    async def my_channel_assignments(
        self, identity: TelegramIdentity
    ) -> list[StudentChannelAssignmentView]:
        async with self._session_factory() as session:
            user = await session.scalar(
                select(User).where(User.telegram_user_id == identity.telegram_user_id)
            )
            if user is None or not user.is_active:
                return []
            rows = (
                await session.execute(
                    select(
                        AssessmentAssignment,
                        ProjectAssessmentContextSnapshot,
                        Project,
                        ProjectRole,
                        ProjectRoleVersion,
                    )
                    .join(
                        ProjectParticipant,
                        ProjectParticipant.id == AssessmentAssignment.participant_id,
                    )
                    .join(Project, Project.id == ProjectParticipant.project_id)
                    .join(
                        ProjectRoleVersion,
                        ProjectRoleVersion.id == AssessmentAssignment.project_role_version_id,
                    )
                    .join(ProjectRole, ProjectRole.id == ProjectRoleVersion.project_role_id)
                    .join(
                        ProjectAssessmentContextSnapshot,
                        ProjectAssessmentContextSnapshot.assessment_assignment_id
                        == AssessmentAssignment.id,
                    )
                    .where(
                        ProjectParticipant.user_id == user.id,
                        ProjectParticipant.status == "active",
                        ProjectAssessmentContextSnapshot.status == "published",
                    )
                    .order_by(Project.code, ProjectRole.code, AssessmentAssignment.id)
                )
            ).all()
            return [
                StudentChannelAssignmentView(
                    assignment_id=assignment.id,
                    assignment_ref=context.assignment_ref,
                    project_code=project.code,
                    project_name=project.name,
                    role_code=role.code,
                    role_name=role.name,
                    role_version=role_version.version,
                )
                for assignment, context, project, role, role_version in rows
            ]

    async def _owned_channel_assignment_ref(
        self, identity: TelegramIdentity, *, assignment_id: int
    ) -> str:
        assignments = await self.my_channel_assignments(identity)
        selected = next(
            (item for item in assignments if item.assignment_id == assignment_id), None
        )
        if selected is None:
            raise AccessDeniedError("Назначение недоступно или его контекст не опубликован.")
        return selected.assignment_ref

    async def read_my_channel_state(
        self,
        identity: TelegramIdentity,
        *,
        assignment_id: int,
        adapter: Agent4KPort,
    ) -> EducationalChannelState:
        assignment_ref = await self._owned_channel_assignment_ref(
            identity, assignment_id=assignment_id
        )
        try:
            state = await adapter.read_educational_channel_state(
                assignment_ref=assignment_ref
            )
        except Agent4KUnavailableError as exc:
            raise AssessmentError("4К временно недоступен; повторите команду позже.") from exc
        if state.assignment_ref != assignment_ref:
            raise AssessmentError("4К вернул состояние другого назначения.")
        return state

    async def apply_my_channel_action(
        self,
        identity: TelegramIdentity,
        *,
        assignment_id: int,
        action_id: str,
        expected_revision: int,
        action_input: dict[str, object],
        idempotency_key: str,
        adapter: Agent4KPort,
    ) -> EducationalChannelState:
        assignment_ref = await self._owned_channel_assignment_ref(
            identity, assignment_id=assignment_id
        )
        try:
            state = await adapter.apply_educational_channel_action(
                assignment_ref=assignment_ref,
                action_id=action_id,
                expected_revision=expected_revision,
                action_input=action_input,
                idempotency_key=idempotency_key,
            )
        except Agent4KChannelActionError as exc:
            raise AssessmentError(
                "Действие 4К устарело или отклонено; откройте /case заново."
            ) from exc
        except Agent4KUnavailableError as exc:
            raise AssessmentError("4К временно недоступен; повторите команду позже.") from exc
        if state.assignment_ref != assignment_ref:
            raise AssessmentError("4К вернул состояние другого назначения.")
        return state

    async def bind_my_channel_text_action(
        self,
        identity: TelegramIdentity,
        *,
        assignment_id: int,
        action_id: str,
        expected_revision: int,
        idempotency_key: str,
    ) -> None:
        assignment_ref = await self._owned_channel_assignment_ref(
            identity, assignment_id=assignment_id
        )
        async with self._session_factory.begin() as session:
            user = await session.scalar(
                select(User)
                .where(User.telegram_user_id == identity.telegram_user_id)
                .with_for_update()
            )
            if user is None or not user.is_active:
                raise AccessDeniedError("Пользователь не зарегистрирован.")
            existing = await session.scalar(
                select(StudentChannelInputBinding)
                .where(StudentChannelInputBinding.idempotency_key == idempotency_key)
                .with_for_update()
            )
            if existing is not None:
                if (
                    existing.user_id != user.id
                    or existing.assessment_assignment_id != assignment_id
                    or existing.assignment_ref != assignment_ref
                    or existing.action_id != action_id
                    or existing.expected_revision != expected_revision
                ):
                    raise AssessmentError("Ключ текущего действия не совпадает.")
                if existing.status != "stale":
                    return
            pending = await session.scalar(
                select(StudentChannelInputBinding)
                .where(
                    StudentChannelInputBinding.user_id == user.id,
                    StudentChannelInputBinding.status.in_(("pending", "sending")),
                )
                .with_for_update()
            )
            if pending is not None:
                same_action = (
                    pending.assessment_assignment_id == assignment_id
                    and pending.assignment_ref == assignment_ref
                    and pending.action_id == action_id
                    and pending.expected_revision == expected_revision
                )
                if same_action:
                    if pending.idempotency_key != idempotency_key:
                        raise AssessmentError("Ключ текущего действия не совпадает.")
                    return
                if pending.status == "sending":
                    raise AssessmentError("Предыдущий ответ ещё отправляется; повторите позже.")
                pending.status = "stale"
                await session.flush()
            if existing is not None:
                # Reopening an abandoned step preserves the key and any prior delivery attempt.
                existing.status = "pending"
                return
            session.add(StudentChannelInputBinding(
                user_id=user.id,
                assessment_assignment_id=assignment_id,
                assignment_ref=assignment_ref,
                action_id=action_id,
                expected_revision=expected_revision,
                input_kind="text",
                idempotency_key=idempotency_key,
                status="pending",
            ))

    async def submit_my_pending_channel_text(
        self,
        identity: TelegramIdentity,
        *,
        text: str,
        telegram_chat_id: int,
        telegram_message_id: int,
        adapter: Agent4KPort,
    ) -> SubmittedChannelInput | None:
        if not text.strip():
            raise AssessmentError("Ответ не может быть пустым.")
        if len(text) > 4000:
            raise AssessmentError("Ответ не должен превышать 4000 символов.")
        payload_checksum = hashlib.sha256(
            json.dumps(
                {"kind": "text", "text": text},
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        async with self._session_factory.begin() as session:
            user = await session.scalar(
                select(User).where(User.telegram_user_id == identity.telegram_user_id)
            )
            if user is None or not user.is_active:
                return None
            binding = await session.scalar(
                select(StudentChannelInputBinding)
                .where(
                    StudentChannelInputBinding.user_id == user.id,
                    StudentChannelInputBinding.status.in_(("pending", "sending")),
                )
                .with_for_update()
            )
            if binding is None:
                return None
            owned_ref = await session.scalar(
                select(ProjectAssessmentContextSnapshot.assignment_ref)
                .join(
                    AssessmentAssignment,
                    AssessmentAssignment.id
                    == ProjectAssessmentContextSnapshot.assessment_assignment_id,
                )
                .join(
                    ProjectParticipant,
                    ProjectParticipant.id == AssessmentAssignment.participant_id,
                )
                .where(
                    ProjectParticipant.user_id == user.id,
                    ProjectParticipant.status == "active",
                    ProjectAssessmentContextSnapshot.status == "published",
                    AssessmentAssignment.id == binding.assessment_assignment_id,
                )
            )
            if owned_ref != binding.assignment_ref:
                raise AccessDeniedError("Назначение больше недоступно.")
            if binding.payload_checksum not in (None, payload_checksum):
                raise AssessmentError(
                    "Ожидается повтор того же ответа. Для нового действия откройте /case."
                )
            if binding.telegram_chat_id not in (None, telegram_chat_id):
                raise AssessmentError("Ответ ожидается в исходном чате.")
            now = datetime.now(UTC)
            if binding.status == "sending" and (
                binding.attempt_started_at is None
                or now - binding.attempt_started_at < CHANNEL_SEND_LEASE
            ):
                raise AssessmentError("Ответ уже отправляется; повторите позже.")
            binding_id = binding.id
            assignment_id = binding.assessment_assignment_id
            assignment_ref = binding.assignment_ref
            action_id = binding.action_id
            expected_revision = binding.expected_revision
            idempotency_key = binding.idempotency_key
            binding.payload_checksum = payload_checksum
            if binding.telegram_message_id is None:
                binding.telegram_chat_id = telegram_chat_id
                binding.telegram_message_id = telegram_message_id
            binding.status = "sending"
            binding.attempt_started_at = now

        try:
            # The persisted key keeps the same protocol after a retry or bot restart.
            action_input: dict[str, object]
            if idempotency_key.startswith(ASSESSMENT_TURN_KEY_PREFIX):
                action_input = {"command": "turn", "text": text}
            else:
                action_input = {"kind": "text", "text": text}
            state = await adapter.apply_educational_channel_action(
                assignment_ref=assignment_ref,
                action_id=action_id,
                expected_revision=expected_revision,
                action_input=action_input,
                idempotency_key=idempotency_key,
            )
        except Agent4KChannelActionError as exc:
            async with self._session_factory.begin() as session:
                current = await session.get(StudentChannelInputBinding, binding_id)
                if current is not None and current.status == "sending":
                    current.status = "stale"
            raise AssessmentError(
                "Действие 4К устарело или отклонено; откройте /case заново."
            ) from exc
        except Agent4KUnavailableError as exc:
            async with self._session_factory.begin() as session:
                current = await session.get(StudentChannelInputBinding, binding_id)
                if current is not None and current.status == "sending":
                    current.status = "pending"
            raise AssessmentError(
                "4К временно недоступен; отправьте тот же ответ ещё раз позже."
            ) from exc
        if state.assignment_ref != assignment_ref:
            async with self._session_factory.begin() as session:
                current = await session.get(StudentChannelInputBinding, binding_id)
                if current is not None and current.status == "sending":
                    current.status = "stale"
            raise AssessmentError("4К вернул состояние другого назначения.")

        async with self._session_factory.begin() as session:
            current = await session.scalar(
                select(StudentChannelInputBinding)
                .where(StudentChannelInputBinding.id == binding_id)
                .with_for_update()
            )
            if current is None:
                raise AssessmentError("Техническая привязка ответа потеряна.")
            if current.status == "sending":
                current.status = "completed"
                current.response_revision = state.revision
                current.completed_at = datetime.now(UTC)
        return SubmittedChannelInput(assignment_id=assignment_id, state=state)

    async def cancel_my_pending_channel_input(
        self, identity: TelegramIdentity
    ) -> bool:
        async with self._session_factory.begin() as session:
            user = await session.scalar(
                select(User).where(User.telegram_user_id == identity.telegram_user_id)
            )
            if user is None:
                return False
            binding = await session.scalar(
                select(StudentChannelInputBinding)
                .where(
                    StudentChannelInputBinding.user_id == user.id,
                    StudentChannelInputBinding.status.in_(("pending", "sending")),
                )
                .with_for_update()
            )
            if binding is None:
                return False
            if binding.status == "sending":
                raise AssessmentError("Ответ уже отправляется; проверьте /case позже.")
            binding.status = "stale"
            return True

    async def list_specs(
        self, identity: TelegramIdentity, *, project_code: str
    ) -> list[AssessmentSpecView]:
        async with self._session_factory() as session:
            await _require_admin(session, identity)
            project = await _project(session, project_code)
            rows = await session.scalars(
                select(ProjectAssessmentSpec)
                .where(ProjectAssessmentSpec.project_id == project.id)
                .order_by(ProjectAssessmentSpec.version.desc())
            )
            return [
                AssessmentSpecView(
                    project.code,
                    spec.version,
                    spec.status,
                    spec.required_case_count,
                    spec.checksum,
                    str(spec.snapshot_json["runtime_admission"]),
                )
                for spec in rows
            ]
