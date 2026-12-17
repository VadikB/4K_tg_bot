from dataclasses import replace
from types import SimpleNamespace

from aiogram.filters import Command

from app.application.assessments import StudentChannelAssignmentView, SubmittedChannelInput
from app.bot import (
    bot_commands,
    case_command,
    channel_text_answer,
    progress,
    projects,
    router,
)
from app.config import SingleParticipantAssessmentPilot
from app.integrations.agent4k import (
    ChannelNextAction,
    ChannelProgress,
    EducationalChannelState,
)


def channel_state(*, revision: int = 3, text_action: bool = True) -> EducationalChannelState:
    return EducationalChannelState(
        assignment_ref="edu:4k-tg-bot:p1:a7",
        cycle_id="cycle-7",
        state="action_required",
        revision=revision,
        next_action=ChannelNextAction(
            action_id="action-7",
            action_type="case_turn",
            participant_payload={"title": "Ситуация"},
            trace={"private": "must not be rendered"},
            input={"kind": "text" if text_action else "confirm"},
        ),
        progress=ChannelProgress(
            status="active",
            completed=0,
            required=3,
            remaining=3,
            next_available_at=None,
        ),
    )


def test_channel_renders_public_text_without_transport_metadata() -> None:
    from app.bot import _channel_state_text

    state = channel_state()
    action = state.next_action
    assert action is not None
    consent = replace(state, next_action=replace(
        action, action_type="acquaintance_consent", input={"kind": "confirm"},
        participant_payload={"purpose": "Цель проекта", "consent_text": "Текст согласия",
                             "consent_version": 1},
    ))
    text = _channel_state_text(consent, 7)
    assert "Цель: Цель проекта" in text and "Текст согласия" in text
    assert "consent_version" not in text and "acquaintance_consent" not in text
    case = replace(state, next_action=replace(action,
        participant_payload={"title": "Кейс", "introduction": "Описание ситуации",
                             "case_id": "technical-id"},
        trace={"private": "hidden", "turns": [
            {"speaker_type": "character", "content_text": "Реплика персонажа"}]},
    ))
    text = _channel_state_text(case, 7)
    assert "Описание ситуации" in text and "Реплика персонажа" in text
    assert "technical-id" not in text and "hidden" not in text


def test_get_case_reports_time_limit_when_collection_is_closed() -> None:
    from app.bot import _channel_state_text
    from app.integrations.agent4k import _parse_channel_state

    state = _parse_channel_state({
        "assignment_ref": "edu:4k-tg-bot:p1:a7", "state": "waiting_for_result", "revision": 4,
        "next_action": None, "runtime": {"close_reason": "time_budget"},
    })
    assert _channel_state_text(state, 7) == "Время оценки истекло. Прохождение закрыто."


def test_case_refresh_deduplicates_material_deliveries_but_keeps_character_turns() -> None:
    from app.bot import _channel_state_text

    fragment = {"material_id": "summary", "event_id": "clarification", "text": "Новая сводка"}
    deliveries = [
        {"kind": "material", "recipients": ["participant", actor], "payload": fragment}
        for actor in ("C1", "C2", "C3")
    ]
    state = replace(channel_state(), next_action=ChannelNextAction(
        action_id="continue", action_type="assessment_command", trace=None,
        input={"kind": "assessment_command", "commands": ["turn"]},
        participant_payload={"state": "active", "current_situation": {
            "scene": "Исходная ситуация", "assignment": "Первый вопрос",
            "materials": {"initial": "Исходные материалы", "new": "Новая сводка"},
            "history": [
                {"kind": "turn", "author": "character", "text": "Первая реплика"},
                {"kind": "turn", "author": "participant", "text": "Ответ участника"},
                *deliveries,
                {"kind": "material", "payload": {**fragment, "text": "Дополнение к сводке"}},
                {"kind": "turn", "author": "C1", "text": "Подтверждаю"},
                {"kind": "turn", "author": "C2", "text": "Подтверждаю"},
            ],
        }},
    ))

    assert _channel_state_text(state, 7) == (
        "Новая сводка\n\nДополнение к сводке\n\nПодтверждаю\n\nПодтверждаю\n\n"
        "Отправьте ответ следующим сообщением."
    )


class FakeMessage:
    def __init__(self, text: str, message_id: int = 101) -> None:
        self.text = text
        self.message_id = message_id
        self.chat = SimpleNamespace(id=2002, type="private")
        self.from_user = SimpleNamespace(
            id=2002,
            username="student",
            full_name="Студент",
        )
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs) -> None:
        self.answers.append(text)
        self.markup = kwargs.get("reply_markup")

    async def edit_reply_markup(self, **kwargs) -> None:
        self.markup = kwargs.get("reply_markup")


async def test_case_can_be_submitted_from_the_saved_answer_view(monkeypatch) -> None:
    import app.bot as bot_module

    monkeypatch.setattr(bot_module, "Message", FakeMessage)
    action = ChannelNextAction(
        action_id="submit-step", action_type="assessment_command", trace=None,
        input={"kind": "assessment_command", "commands": ["turn", "submit", "finish"]},
        participant_payload={"state": "active", "current_situation": {
            "scene": "Исходная ситуация", "history": [
                {"kind": "turn", "author": "participant", "text": "Сохранённый ответ"},
            ],
        }},
    )
    current = replace(channel_state(), next_action=action)
    closed = replace(current, revision=4, next_action=replace(
        action, action_id="next-step",
        participant_payload={"state": "between"},
        input={"kind": "assessment_command", "commands": ["next", "finish"]},
    ))

    class Service:
        async def read_my_channel_state(self, *args, **kwargs):
            return current

        async def apply_my_channel_action(self, *args, **kwargs):
            assert kwargs["action_input"] == {"command": "submit"}
            return closed

    class Callback:
        async def answer(self):
            pass

    message = FakeMessage("/get_case 7")
    await bot_module._send_channel_state(message, current, 7)
    assert message.answers[-1].startswith("Ответ сохранён.")
    [[button]] = message.markup.inline_keyboard
    assert button.text == "Завершить кейс"
    callback = Callback()
    callback.message = message
    callback.from_user = message.from_user
    callback.data = button.callback_data
    await bot_module.confirm_channel_action(callback, Service(), SimpleNamespace())
    assert message.answers[-1] == "Кейс завершён. Можно открыть следующий."
    assert message.markup.inline_keyboard[0][0].text == "Открыть следующий кейс"


async def test_character_reply_is_sent_after_processing_without_get_case(monkeypatch) -> None:
    import app.bot as bot_module

    monkeypatch.setattr(bot_module, "CASE_REPLY_POLL_SECONDS", 0)
    history = [{"kind": "turn", "author": "participant", "sequence_no": 8, "text": "Ответ"}]
    situation = {"situation_id": "case-7", "scene": "Вводная", "history": history}
    action = ChannelNextAction(
        action_id="pending", action_type="assessment_command", trace=None,
        input={"kind": "assessment_command", "commands": []},
        participant_payload={
            "current_situation": situation, "pending_action": {"state": "pending"},
        },
    )
    pending = replace(channel_state(), next_action=action)
    ready = replace(pending, revision=4, next_action=replace(
        action, action_id="ready", input={"kind": "assessment_command", "commands": ["turn"]},
        participant_payload={"current_situation": {**situation, "history": [
            *history, {"kind": "turn", "author": "character", "text": "Уточняющая реплика"},
        ]}},
    ))

    class Service:
        states = iter([pending, ready])

        async def submit_my_pending_channel_text(self, *args, **kwargs):
            return SubmittedChannelInput(assignment_id=7, state=pending)

        async def read_my_channel_state(self, *args, **kwargs):
            assert kwargs["assignment_id"] == 7
            return next(self.states)

        async def bind_my_channel_text_action(self, *args, **kwargs):
            assert kwargs["action_id"] == "ready"

    message = FakeMessage("Ответ")
    await bot_module.channel_text_answer(message, Service(), SimpleNamespace())
    assert message.answers == [
        "Ответ принят. 4К готовит реплику.",
        "Уточняющая реплика\n\nОтправьте ответ следующим сообщением.",
    ]


async def test_get_case_dispatches_the_4k_start_command_and_renders_the_case(monkeypatch) -> None:
    import app.bot as bot_module

    monkeypatch.setattr(bot_module, "Message", FakeMessage)
    state = replace(channel_state(), next_action=ChannelNextAction(
        action_id="assessment-start", action_type="assessment_command",
        participant_payload={"state": "ready", "current_situation": None},
        trace=None, input={"kind": "assessment_command", "commands": ["start", "finish"]},
    ))
    opened = replace(state, revision=4, next_action=ChannelNextAction(
        action_id="opened", action_type="assessment_command",
        participant_payload={"state": "active", "current_situation": {
            "scene": "Ситуация", "assignment": "Задача участника",
            "materials": {"private-key": "Вводные данные"}, "case_id": "technical-id",
        }},
        trace=None, input={"kind": "assessment_command", "commands": ["turn", "submit"]},
    ))

    class Service:
        async def read_my_channel_state(self, *args, **kwargs):
            return state

        async def apply_my_channel_action(self, *args, **kwargs):
            assert kwargs["action_input"] == {"command": "start"}
            assert kwargs["expected_revision"] == state.revision
            return opened

        async def bind_my_channel_text_action(self, *args, **kwargs):
            assert kwargs["idempotency_key"].startswith("tg-assessment-turn:")
            assert kwargs["action_id"] == "opened"

    message = FakeMessage("/get_case 7")
    await bot_module._send_channel_state(message, state, 7)
    [[button]] = message.markup.inline_keyboard
    assert button.text == "Открыть первый кейс"

    class Callback:
        async def answer(self):
            pass

    callback = Callback()
    callback.message = message
    callback.from_user = message.from_user
    callback.data = button.callback_data
    await bot_module.confirm_channel_action(callback, Service(), SimpleNamespace())
    assert message.answers[-1] == (
        "Ситуация\n\nЗадача участника\n\nВводные данные\n\n"
        "Отправьте ответ следующим сообщением."
    )


class FakeChannelService:
    def __init__(self) -> None:
        self.bindings: list[dict[str, object]] = []
        self.submissions: list[dict[str, object]] = []
        self.read_count = 0

    async def read_my_channel_state(self, *args: object, **kwargs: object):
        self.read_count += 1
        return channel_state()

    async def bind_my_channel_text_action(self, *args: object, **kwargs: object):
        self.bindings.append(kwargs)

    async def submit_my_pending_channel_text(self, *args: object, **kwargs: object):
        self.submissions.append(kwargs)
        return SubmittedChannelInput(assignment_id=7, state=channel_state(revision=4))


async def test_pilot_button_appears_only_in_owners_private_project_card() -> None:
    class ProjectCards:
        async def ensure_actor(self, identity):
            return SimpleNamespace(id=identity.telegram_user_id), True

        async def list_projects(self, identity):
            return [SimpleNamespace(
                code="PRJ-SYNTHETIC", name="Проект", course="Курс",
                status="active", created_by_user_id=2002,
            )]

    pilot = SingleParticipantAssessmentPilot(
        project_code="PRJ-SYNTHETIC", organization_id=31, spec_checksum="a" * 64,
        project_role_code="business_analyst", role_profile_version_id=17,
        program_code="student-4k", program_version="2.3",
    )
    message = FakeMessage("/projects")
    await projects(message, ProjectCards(), pilot)  # type: ignore[arg-type]
    assert message.markup.inline_keyboard[0][0].text == "Назначить оценку 4К"
    message.from_user.id = 2003
    await projects(message, ProjectCards(), pilot)  # type: ignore[arg-type]
    assert message.markup is None
    message.from_user.id = 2002
    message.chat.type = "group"
    await projects(message, ProjectCards(), pilot)  # type: ignore[arg-type]
    assert message.markup is None

def test_get_case_appears_in_telegram_commands_and_uses_case_handler() -> None:
    assert "get_case" in [item.command for item in bot_commands()]
    handler = next(item for item in router.message.handlers if item.callback is case_command)
    assert any(
        isinstance(item.callback, Command) and item.callback.commands == ("case", "get_case")
        for item in handler.filters
    )


async def test_case_binds_text_action_without_rendering_trace() -> None:
    message = FakeMessage("/get_case 7")
    service = FakeChannelService()
    await case_command(  # type: ignore[arg-type]
        message,
        SimpleNamespace(args="7"),
        service,
        SimpleNamespace(),
    )
    assert service.bindings[0]["assignment_id"] == 7
    assert service.bindings[0]["action_id"] == "action-7"
    assert service.bindings[0]["expected_revision"] == 3
    assert "Ситуация" in message.answers[0]
    assert "must not be rendered" not in message.answers[0]
    assert "следующим сообщением" in message.answers[0]


async def test_text_handler_forwards_answer_transiently() -> None:
    message = FakeMessage("Мой ответ", message_id=501)
    service = FakeChannelService()
    await channel_text_answer(  # type: ignore[arg-type]
        message,
        service,
        SimpleNamespace(),
    )
    assert service.submissions[0]["text"] == "Мой ответ"
    assert service.submissions[0]["telegram_chat_id"] == 2002
    assert service.submissions[0]["telegram_message_id"] == 501
    assert service.bindings[0]["assignment_id"] == 7
    assert service.bindings[0]["expected_revision"] == 4
    assert message.answers


async def test_case_rejects_group_chat_before_reading_4k() -> None:
    message = FakeMessage("/case 7")
    message.chat.type = "group"
    service = FakeChannelService()
    await case_command(  # type: ignore[arg-type]
        message,
        SimpleNamespace(args="7"),
        service,
        SimpleNamespace(),
    )
    assert message.answers == ["Кейс доступен только в личном чате с ботом."]
    assert service.read_count == 0
    assert not service.bindings


async def test_case_sends_long_participant_payload_in_telegram_sized_messages() -> None:
    class LongPayloadService(FakeChannelService):
        async def read_my_channel_state(self, *args: object, **kwargs: object):
            state = await super().read_my_channel_state(*args, **kwargs)
            assert state.next_action is not None
            return replace(
                state,
                next_action=replace(
                    state.next_action,
                    participant_payload={"text": "X" * 8000},
                ),
            )

    message = FakeMessage("/case 7")
    service = LongPayloadService()
    await case_command(  # type: ignore[arg-type]
        message,
        SimpleNamespace(args="7"),
        service,
        SimpleNamespace(),
    )
    assert len(message.answers) > 1
    assert all(len(part) <= 3500 for part in message.answers)
    assert sum(part.count("X") for part in message.answers) == 8000


async def test_fake_acquaintance_profile_and_first_case_flow(monkeypatch) -> None:
    import app.bot as bot_module

    monkeypatch.setattr(bot_module, "Message", FakeMessage)

    def action_state(revision: int, action_type: str, input_kind: str):
        state = channel_state(revision=revision)
        assert state.next_action is not None
        return replace(
            state,
            next_action=replace(
                state.next_action,
                action_id=f"action-{revision}",
                action_type=action_type,
                participant_payload={"step": action_type},
                input={"kind": input_kind},
            ),
        )

    class FlowService(FakeChannelService):
        def __init__(self) -> None:
            super().__init__()
            self.states = [
                action_state(0, "acquaintance_consent", "confirm"),
                action_state(1, "acquaintance_answer", "text"),
                action_state(2, "acquaintance_answer", "text"),
                action_state(3, "acquaintance_answer", "text"),
                action_state(4, "acquaintance_confirm", "confirm"),
                action_state(5, "personalized_profile_resolve", "confirm"),
                action_state(6, "case_continue", "confirm"),
                action_state(7, "case_turn", "text"),
                replace(
                    channel_state(revision=8),
                    state="waiting",
                    next_action=None,
                    progress=ChannelProgress(
                        status="active",
                        completed=1,
                        required=3,
                        remaining=2,
                        next_available_at="2026-11-11T12:00:00+03:00",
                    ),
                ),
            ]
            self.position = 0
            self.applied: list[dict[str, object]] = []

        async def read_my_channel_state(self, *args: object, **kwargs: object):
            return self.states[self.position]

        async def my_channel_assignments(self, *args: object, **kwargs: object):
            return [
                StudentChannelAssignmentView(
                    assignment_id=7,
                    assignment_ref="edu:4k-tg-bot:p1:a7",
                    project_code="SYNTH-DEMAND",
                    project_name="Прогноз спроса",
                    role_code="business_analyst",
                    role_name="Бизнес-аналитик",
                    role_version=1,
                )
            ]

        async def apply_my_channel_action(self, *args: object, **kwargs: object):
            self.applied.append(kwargs)
            self.position += 1
            return self.states[self.position]

        async def submit_my_pending_channel_text(self, *args: object, **kwargs: object):
            self.applied.append(kwargs)
            self.position += 1
            return SubmittedChannelInput(assignment_id=7, state=self.states[self.position])

    service = FlowService()
    outputs: list[str] = []
    for step in range(9):
        if step in (1, 2, 3, 7):
            message = FakeMessage(f"Ответ {step}", message_id=500 + step)
            await channel_text_answer(  # type: ignore[arg-type]
                message,
                service,
                SimpleNamespace(),
            )
        else:
            message = FakeMessage("/case 7")
            await case_command(  # type: ignore[arg-type]
                message,
                SimpleNamespace(args="7"),
                service,
                SimpleNamespace(),
            )
            current = await service.read_my_channel_state()
            if current.next_action and current.next_action.input.get("kind") == "confirm":
                before = len(service.applied)
                assert message.markup is not None
                # Reading /case never accepts consent; only an actual callback does.
                button_data = message.markup.inline_keyboard[0][0].callback_data

                class Callback:
                    data = button_data
                    from_user = message.from_user

                    async def answer(self, *args, **kwargs):
                        pass

                callback = Callback()
                callback.message = message
                await bot_module.confirm_channel_action(callback, service, SimpleNamespace())
                assert len(service.applied) == before + 1
        outputs.extend(message.answers)
    assert service.position == 8
    assert [item["expected_revision"] for item in service.bindings] == [1, 2, 3, 7]
    assert [item["action_input"] for item in service.applied if "action_input" in item] == [
        {"kind": "confirm"},
        {"kind": "confirm"},
        {"kind": "confirm"},
        {"kind": "confirm"},
    ]
    assert any("кнопку под сообщением" in item for item in outputs)
    assert any("Ваш кейс:" in item for item in outputs)
    assert all("must not be rendered" not in item for item in outputs)
    progress_message = FakeMessage("/progress 7")
    await progress(  # type: ignore[arg-type]
        progress_message,
        SimpleNamespace(args="7"),
        service,
        SimpleNamespace(),
    )
    assert "Пройдено: 1 из 3" in progress_message.answers[0]
    assert "Следующий кейс доступен: 2026-11-11T12:00:00+03:00" in progress_message.answers[0]
