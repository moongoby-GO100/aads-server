import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.background import BackgroundScheduler

from app.api import ceo_chat_tools_scheduler as scheduler_tools


KST = ZoneInfo("Asia/Seoul")
FIXED_NOW = datetime(2026, 1, 5, 0, 0, tzinfo=KST)  # Monday


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW.astimezone(tz) if tz else FIXED_NOW.replace(tzinfo=None)


@pytest.fixture
def memory_scheduler(monkeypatch):
    monkeypatch.setattr(scheduler_tools, "datetime", FixedDatetime)
    return BackgroundScheduler(jobstores={"persistent": MemoryJobStore()})


def register(scheduler, hour, minute, day):
    return asyncio.run(scheduler_tools.schedule_task_on(
        scheduler, "kst_test", "cron", "health_check", {},
        {"hour": hour, "minute": minute, "day_of_week": day},
    ))


@pytest.mark.parametrize(
    ("day", "hour", "minute", "first_date", "weekday"),
    [("mon", 5, 50, 5, 0), ("mon", 8, 59, 5, 0),
     ("mon", 9, 0, 5, 0), ("sat", 7, 0, 10, 5)],
)
def test_cron_runs_on_requested_kst_weekday(memory_scheduler, day, hour, minute, first_date, weekday):
    result = register(memory_scheduler, hour, minute, day)
    assert result["status"] == "registered"
    trigger = memory_scheduler.get_job(result["job_id"]).trigger
    previous, now = None, FIXED_NOW
    for index in range(3):
        previous = trigger.get_next_fire_time(previous, now)
        assert previous.tzinfo == KST
        assert (previous.weekday(), previous.hour, previous.minute) == (weekday, hour, minute)
        if index == 0:
            assert previous.day == first_date
        assert previous.strftime("%Y-%m-%d (%a) %H:%M KST") == result["next_runs"][index]
        assert result["next_runs"][index] in result["schedule"]
        now = previous


def test_cron_accepts_hour_range(memory_scheduler):
    result = register(memory_scheduler, "9-15", 0, "mon")
    assert result["status"] == "registered"
    assert result["next_runs"] == [
        "2026-01-05 (Mon) 09:00 KST", "2026-01-05 (Mon) 10:00 KST",
        "2026-01-05 (Mon) 11:00 KST",
    ]


def test_cron_rejects_invalid_hour(memory_scheduler):
    result = register(memory_scheduler, 25, 0, "mon")
    assert "스케줄 등록 실패" in result["error"]
    assert memory_scheduler.get_job("user_kst_test") is None
