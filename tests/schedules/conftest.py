import asyncio
import uuid
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from megent.cards import CardService
from megent.control.commands import HarnessCommands
from megent.control.intake import InboundMessage, Intake
from megent.control.router import MessageRouter
from megent.harness.budget import Budget
from megent.harness.calls import ToolCallLog
from megent.harness.inbox import Inbox
from megent.harness.lists import NumberedLists
from megent.harness.pause import PauseService
from megent.harness.route import TaskRouter
from megent.harness.summary import TaskSummaries
from megent.memory.worker import Summaries
from megent.notes.store import NoteStore
from megent.outbox import Notifier
from megent.schedules.runner import ScheduleRunner
from megent.schedules.store import ScheduleStore
from tests.fakes import FakeBg, FakeClock


@pytest.fixture
def harness2_sched(conn, settings, tasks, history, home, memory, redactor, monkeypatch):
    tz = ZoneInfo("Asia/Shanghai")
    monkeypatch.setattr("megent.schedules.rules.local_tz", lambda: tz)
    settings.set("prompts.task_version", "stage2-1")
    clock = FakeClock(datetime(2026, 11, 14, 10, 0, tzinfo=tz).timestamp())
    outgoing = []

    async def push(method, params):
        if method == "chat.appended":
            outgoing.append(params["item"])

    async def stop_all(via, request):
        raise AssertionError("unexpected stop command")

    notifier = Notifier(conn, lambda: [], push, clock=clock, redactor=redactor)
    cards = CardService(conn, notifier, push)
    schedules = ScheduleStore(conn, settings, cards, notifier, Budget(conn, settings), tasks, clock=clock)
    wakeup = asyncio.Event()
    inbox = Inbox(conn, tasks, history, notifier, home, wake=wakeup.set)
    bg = FakeBg([])
    task_router = TaskRouter(conn, tasks, history, cards, bg, notifier)
    stub = SimpleNamespace(active=lambda: False, has_open_draft=lambda: False, pending_tell=lambda: False)
    router = MessageRouter(conn, settings=settings, notifier=notifier, cards=cards, history=history,
                           tasks=tasks, copyme=stub, review=stub, noted=stub, forgetter=stub,
                           summaries=Summaries(conn), profile=stub, exam=stub, memory=memory, push=push)
    commands = HarnessCommands(conn, tasks=tasks, history=history, notifier=notifier, cards=cards,
                               inbox=inbox, task_router=task_router)
    commands.schedules, commands.bg = schedules, bg
    commands.pause = PauseService(conn, tasks, settings, notifier, wake=wakeup.set)
    commands.lists = NumberedLists(conn)
    router.add_commands(commands)
    intake = Intake(conn, home, tasks, history, stop_all, wakeup.set,
                    push=push, router=router, task_router=task_router, inbox=inbox)

    async def say(text):
        return await intake.handle(InboundMessage("client", uuid.uuid4().hex, text, clock()))

    return SimpleNamespace(conn=conn, tasks=tasks, history=history, notifier=notifier, cards=cards,
                           outgoing=outgoing, wakeup=wakeup, schedules=schedules, clock=clock, bg=bg, say=say,
                           calls=ToolCallLog(conn), commands=commands)


@pytest.fixture
def sched_env(harness2_sched, conn, settings, tasks, history, redactor):
    h = harness2_sched
    runner = ScheduleRunner(conn, settings, h.schedules, tasks, history, h.notifier,
                            TaskSummaries(conn, tasks, history, h.bg), NoteStore(conn, redactor, h.calls),
                            h.commands.lists, wake=h.wakeup.set, clock=h.clock)
    h.commands.schedule_runner = runner
    h.commands.pause.after_continue_all = runner.tell_missed
    h.runner = runner
    return h
