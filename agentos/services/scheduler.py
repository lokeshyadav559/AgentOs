from __future__ import annotations
"""
Scheduler: fires scheduled/recurring tasks and cron automations. Port of
src/services/scheduler.ts. A plain asyncio tick loop; `now` is injectable so
tests can drive cron on a fake clock.
"""
import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from sqlalchemy import select

from agentos.db.client import get_session
from agentos.db.models import Agent as AgentRow, Automation as AutomationRow, Task as TaskRow
from agentos.errors import HttpError


def _in_tz(now_utc: datetime, tz: str | None) -> datetime:
    """Wall-clock time in `tz` (IANA name or UTC±HH[:MM]); UTC when unset/unknown."""
    if not tz or tz.upper() in ("UTC", "Z"):
        return now_utc
    m = re.fullmatch(r"(?:UTC|GMT)([+-])(\d{1,2})(?::?(\d{2}))?", tz.strip(), re.I)
    if m:
        delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))
        return now_utc.astimezone(timezone(delta if m.group(1) == "+" else -delta))
    try:
        return now_utc.astimezone(ZoneInfo(tz))
    except Exception:
        return now_utc


def _parse_instant(value: str) -> datetime:
    """ISO timestamp → aware datetime (naive values are taken as UTC)."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cron_matches(expr: str, date: datetime) -> bool:
    """5-field cron matcher (minute hour dom month dow)."""
    fields = expr.strip().split()
    if len(fields) != 5:
        return False

    def parse_field(field: str, lo: int, hi: int):
        vals: set[int] = set()
        for part in field.split(","):
            step = 1
            if "/" in part:
                body, step_s = part.rsplit("/", 1)
                step = int(step_s)
            else:
                body = part
            if body == "*":
                for v in range(lo, hi + 1, step):
                    vals.add(v)
            elif "-" in body:
                a, b = body.split("-")
                for v in range(int(a), int(b) + 1, step):
                    vals.add(v)
            else:
                vals.add(int(body))
        return vals

    minute, hour, dom, month, dow = fields
    return (
        date.minute in parse_field(minute, 0, 59)
        and date.hour in parse_field(hour, 0, 23)
        and date.day in parse_field(dom, 1, 31)
        and date.month in parse_field(month, 1, 12)
        # cron: 0 (or 7) = Sunday; Python weekday(): 0 = Monday
        and (date.weekday() + 1) % 7 in {v % 7 for v in parse_field(dow, 0, 7)}
    )


class SchedulerService:
    def __init__(self, services: object, interval_ms: int = 1000,
                 now: Callable[[], datetime] | None = None) -> None:
        self._svc = services
        self._interval = interval_ms / 1000
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._cloud_busy = False
        self._ticking = False
        self._due_marked: set[str] = set()
        self._last_fires: dict[str, str] = {}
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.ensure_future(self._loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    def is_cloud_busy(self) -> bool:
        return self._cloud_busy

    def set_cloud_busy(self, busy: bool) -> None:
        self._cloud_busy = busy

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.tick()
            except Exception as e:
                try:
                    await self._svc.activity.emit(  # type: ignore[attr-defined]
                        type="system", actor="scheduler", message=f"tick error: {e}"
                    )
                except Exception:
                    pass

    async def tick(self) -> None:
        if self._ticking:
            return
        self._ticking = True
        try:
            await self._dispatch_due_tasks()
            await self._fire_automations()
        finally:
            self._ticking = False

    async def _dispatch_due_tasks(self) -> None:
        now = self._now()
        async with get_session() as db:
            result = await db.execute(select(TaskRow))
            all_tasks = result.scalars().all()

        for row in all_tasks:
            # Recurring cron: reset done → todo
            if row.status == "done" and row.schedule_kind == "cron":
                async with get_session() as db:
                    result = await db.execute(select(TaskRow).where(TaskRow.id == row.id))
                    t = result.scalar_one_or_none()
                    if t:
                        activity = list(t.activity or [])
                        activity.append({"at": now.isoformat(), "actor": "scheduler",
                                         "message": "recurring task reset for next run"})
                        t.status = "todo"
                        t.activity = activity
                        await db.commit()
                row.status = "todo"

            if row.status != "todo":
                self._due_marked.discard(row.id)
                continue
            if row.assignee_type != "agent" or not row.assignee_agent_id:
                continue
            if row.id in self._due_marked:
                continue
            if self._svc.sessions.is_task_running(row.id):  # type: ignore[attr-defined]
                continue

            # Chain blocking
            if row.chain_id and row.chain_index and row.chain_index > 0:
                prev = next(
                    (t for t in all_tasks
                     if t.chain_id == row.chain_id and t.chain_index == row.chain_index - 1),
                    None,
                )
                if not prev or prev.status != "done":
                    continue

            due = False
            try:
                # One-shot tasks fire only if they never ran: a task left todo by a
                # cancelled/blocked/manual session is re-run by the operator, not here.
                if row.schedule_kind in ("now", "at") and row.session_ids:
                    continue
                if row.schedule_kind == "now":
                    due = True
                elif row.schedule_kind == "at" and row.run_at:
                    due = now >= _parse_instant(row.run_at)
                elif row.schedule_kind == "cron" and row.cron:
                    # Once per matching minute: a fast run must not re-fire in the same minute.
                    minute = now.strftime("%Y-%m-%dT%H:%M")
                    due = (self._last_fires.get(f"task:{row.id}") != minute
                           and _cron_matches(row.cron, _in_tz(now, row.timezone)))
                    if due:
                        self._last_fires[f"task:{row.id}"] = minute
            except ValueError as e:  # a bad schedule must not abort the whole tick
                await self._svc.activity.emit(  # type: ignore[attr-defined]
                    project_id=row.project_id, type="task", actor="scheduler",
                    message=f'task "{row.name}" has an invalid schedule: {e}', task_id=row.id,
                )
                self._due_marked.add(row.id)
                continue

            if not due:
                continue
            if row.schedule_kind != "cron":
                self._due_marked.add(row.id)

            try:
                session = await self._svc.sessions.request(  # type: ignore[attr-defined]
                    project_id=row.project_id, agent_id=row.assignee_agent_id, task_id=row.id
                )
                await self._svc.activity.emit(  # type: ignore[attr-defined]
                    project_id=row.project_id, type="task", actor="scheduler",
                    message=f'dispatching task "{row.name}" to agent', task_id=row.id,
                )
                asyncio.ensure_future(self._start_session(session["id"], row.project_id, row.id, row.name))
            except HttpError as e:
                if e.status == 409:  # a manual run / webhook already has it in flight
                    continue
                await self._dispatch_failed(row, e)
            except Exception as e:
                await self._dispatch_failed(row, e)

    async def _dispatch_failed(self, row, e: Exception) -> None:
        # Stay marked: retrying every tick would spam the feed (e.g. no LLM backend
        # configured). "Run now" or a server restart (config change) retries.
        await self._svc.tasks.append_activity(row.id, "scheduler", f"not started: {e}")  # type: ignore[attr-defined]
        await self._svc.activity.emit(  # type: ignore[attr-defined]
            project_id=row.project_id, type="task", actor="scheduler",
            message=f"dispatch failed: {e}", task_id=row.id,
        )

    async def _start_session(self, session_id: str, project_id: str, task_id: str, task_name: str) -> None:
        try:
            await self._svc.sessions.start(session_id)  # type: ignore[attr-defined]
        except Exception as e:
            await self._svc.activity.emit(  # type: ignore[attr-defined]
                project_id=project_id, type="task", actor="scheduler",
                message=f"session start failed: {e}", task_id=task_id,
            )

    async def _fire_automations(self) -> None:
        now = self._now()
        async with get_session() as db:
            result = await db.execute(select(AutomationRow))
            autos = result.scalars().all()

        for a in autos:
            try:
                matches = bool(a.cron) and _cron_matches(a.cron, _in_tz(now, a.timezone))
            except ValueError:
                matches = False
            if not matches:
                continue
            key = f"{now.year}-{now.month}-{now.day}-{now.hour}-{now.minute}"
            if self._last_fires.get(a.id) == key:
                continue
            self._last_fires[a.id] = key
            try:
                await self._fire_automation(a.id)
            except Exception as e:
                await self._svc.activity.emit(  # type: ignore[attr-defined]
                    project_id=a.project_id, type="automation", actor="scheduler",
                    message=f'automation "{a.name}" failed: {e}',
                )

    async def _fire_automation(self, automation_id: str) -> None:
        async with get_session() as db:
            result = await db.execute(select(AutomationRow).where(AutomationRow.id == automation_id))
            a = result.scalar_one_or_none()
            if not a:
                return
            result2 = await db.execute(select(AgentRow).where(AgentRow.id == a.agent_id))
            agent = result2.scalar_one_or_none()
            if not agent:
                raise ValueError(f"automation agent missing: {a.agent_id}")

        now = self._now().isoformat()
        if a.task_template_id:
            chain = await self._svc.tasks.instantiate_template(  # type: ignore[attr-defined]
                a.project_id, a.task_template_id,
                {"branchName": f"auto-{a.id[:8]}", "featureTitle": a.name},
            )
            task = chain[0]
        else:
            task = await self._svc.tasks.create(a.project_id, {  # type: ignore[attr-defined]
                "name": a.name,
                "description": a.task_body or f'Automation "{a.name}" fired at {now}',
                "assigneeAgentId": agent.id,
                "scheduleKind": "now",
            })
        await self._svc.activity.emit(  # type: ignore[attr-defined]
            project_id=a.project_id, type="automation", actor="scheduler",
            message=f'automation "{a.name}" fired → task "{task["name"]}"', task_id=task["id"],
        )

    async def poke_task(self, task_id: str) -> None:
        self._due_marked.discard(task_id)
        await self.tick()
