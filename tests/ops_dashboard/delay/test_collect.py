"""레포 수집 — 실행 목록 상한 도달 시 판정 창 축소(DN2026_0133 D3-2). 외부 호출 없음."""

from __future__ import annotations

from datetime import timedelta

from ops_dashboard.delay import schedule
from ops_dashboard.delay.collect import PRE_WINDOW, WINDOW, collect_repo
from ops_dashboard.judge import parse_ts
from tests.ops_dashboard.conftest import wf
from tests.ops_dashboard.delay.helpers import NOW, daily_runs, srun
from tests.ops_dashboard.fakes import FakeGitHub

REPO = "acct/a"
PENDING = timedelta(hours=24)
HOURLY_YML = '"on":\n  schedule:\n    - cron: "0 * * * *"\n'
DAILY_YML = '"on":\n  schedule:\n    - cron: "0 1 * * *"\n'
SILENT_YML = '"on":\n  schedule:\n    - cron: "30 2 * * *"\n'
LIMIT = 200  # 가짜 상한(실제 클라이언트는 10페이지×100건)


class TruncatingGitHub(FakeGitHub):
    """GitHub 실행 목록처럼 최신순으로 limit 건만 돌려주고 상한 도달을 알린다."""

    def __init__(self, repos: dict, limit: int | None):
        super().__init__(repos)
        self.limit = limit

    def list_runs_since(self, repo, since):
        runs = sorted(self._repo(repo)["runs"], key=lambda r: r["created_at"], reverse=True)
        if self.limit is None or len(runs) <= self.limit:
            return runs, False
        return runs[: self.limit], True


def _hourly_runs(days: int = 16) -> list[dict]:
    """매시 정각 슬롯마다 2분 뒤 실행(전 슬롯 정상)."""
    out = []
    slot = NOW.replace(minute=0, second=0, microsecond=0) - timedelta(days=days)
    rid = 1
    while slot + timedelta(minutes=2) <= NOW:
        out.append(srun(slot + timedelta(minutes=2), rid=rid, wid=1))
        slot += timedelta(hours=1)
        rid += 1
    return out


def _repo(with_silent: bool = False) -> dict:
    workflows = [wf(".github/workflows/hourly.yml", wid=1, name="Hourly"),
                 wf(".github/workflows/daily.yml", wid=2, name="Daily")]
    files = {".github/workflows/hourly.yml": HOURLY_YML,
             ".github/workflows/daily.yml": DAILY_YML}
    if with_silent:  # 예약은 있으나 창 안에 실행이 한 번도 없는 워크플로(실제 누락)
        workflows.append(wf(".github/workflows/silent.yml", wid=3, name="Silent"))
        files[".github/workflows/silent.yml"] = SILENT_YML
    runs = _hourly_runs() + daily_runs(1, 5, 16, wid=2, start_rid=100000)
    return {"workflows": workflows, "files": files, "runs": runs}


def _collect(data: dict, limit: int | None):
    gh = TruncatingGitHub({REPO: data}, limit)
    rows, truncated = collect_repo(gh, REPO, now=NOW, pending=PENDING, yml_cache={})
    return {r.path.rsplit("/", 1)[-1]: r for r in rows}, truncated, gh


def _window_start(data: dict, limit: int):
    newest = sorted(data["runs"], key=lambda r: r["created_at"], reverse=True)[:limit]
    return min(parse_ts(r["created_at"]) for r in newest) + PRE_WINDOW


def test_truncated_shrinks_window():  # TS-FIX-03
    data = _repo()
    rows, truncated, _ = _collect(data, LIMIT)
    assert truncated is True  # 부분 데이터 표기는 기존대로 호출자에 전달
    assert sum(len(r.dropped) for r in rows.values()) == 0
    start = _window_start(data, LIMIT)
    assert start > NOW - WINDOW  # 창이 실제로 줄었다
    for r in rows.values():
        assert r.matches and min(m.slot for m in r.matches) >= start
        assert r.judged_slots == len([m for m in r.matches if NOW - m.slot >= PENDING])


def test_truncated_keeps_real_drops():  # TS-FIX-04
    data = _repo(with_silent=True)
    rows, truncated, _ = _collect(data, LIMIT)
    assert truncated is True
    assert len(rows["hourly.yml"].dropped) == 0 and len(rows["daily.yml"].dropped) == 0
    start = _window_start(data, LIMIT)
    lines, ok = schedule.parse_cron_lines(SILENT_YML)
    expected = [s for s in schedule.slots_between(lines, start - PRE_WINDOW, NOW)
                if s >= start and NOW - s >= PENDING]
    assert ok and expected
    assert rows["silent.yml"].dropped == expected


def test_not_truncated_unchanged():  # TS-FIX-05
    data = _repo(with_silent=True)
    rows, truncated, _ = _collect(data, None)
    assert truncated is False
    since = NOW - WINDOW
    for name, yml in (("hourly.yml", HOURLY_YML), ("daily.yml", DAILY_YML),
                      ("silent.yml", SILENT_YML)):
        lines, _ = schedule.parse_cron_lines(yml)
        in_window = [s for s in schedule.slots_between(lines, since - PRE_WINDOW, NOW)
                     if s >= since]
        judged = [s for s in in_window if NOW - s >= PENDING]
        row = rows[name]
        assert row.judged_slots == len(judged), name
        if name == "silent.yml":
            assert row.dropped == judged and not row.matches
        else:
            assert not row.dropped and min(m.slot for m in row.matches) == in_window[0]
