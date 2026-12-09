"""A ChatGPT chat takes a factory card and does it (MCP-112): aidford_take_card and aidford_submit_edits.

Core-free: a fake canonical authority with one board; the station is real. tests/test_remote.py runs the same tools
against a real Core service with the owner's Work key."""
import copy
import time
from types import SimpleNamespace

import pytest

from aidford_mcp import cards
from aidford_mcp.station import DISPUTED, PREFIX, Station, first_job, retry_job

PROJECT = "Demo"
BOARD = "Проекты/Demo/Задачи/"
PROBLEM = ("tests/test_per_109.py:161 looks for outbox dedupe update:1, but Store.queue (store.py:324) always "
           "writes {key}:{part}, update:1:0")


class Authority:
    """The canonical authority as cards.py uses it: the board, one card, owner-key commands."""
    remote = False

    def __init__(self, *rows):
        self.rows = {c["path"]: c for c in rows}
        self.calls = []
        self.refuse = None

    def tasks(self, project):
        return [{"path": c["path"], "title": c["title"], "properties": {"id": c["id"], "tags": c.get("tags", [])}, "version": c["version"]}
                for c in self.rows.values()]

    def card(self, project, path):
        return copy.deepcopy(self.rows[path])

    def check(self, project):
        return {}

    def command(self, project, path, expected, action, data, who, command_id):
        if self.refuse:
            raise PermissionError(self.refuse)
        c = self.rows[path]
        assert expected == c["version"], "stale card"
        self.calls.append((action, data, who, command_id))
        if action == "properties":
            c["tags"] = list(data["tags"])
        elif action == "comment":
            c.setdefault("comments", []).append(data["text"])
        else:
            raise AssertionError(action)
        c["version"] = "v" + str(len(self.calls))
        return copy.deepcopy(c)


def card(name="[CODE-900] Add mul", ident="a" * 32, execution="running", tags=(), lease=None, mode="bot", **more):
    out = {"id": ident, "title": name, "path": BOARD + ident + ".md", "version": "v0", "mode": mode, "execution": execution,
           "status": "queued", "tags": list(tags), **more}
    if lease:
        out["lease"] = {"actor": "worker", "role": "bot", "id": lease, "expires": time.time() + 600}
    return out


def gateway(authority):
    return SimpleNamespace(authority=authority, trusted=True, explicit_session=True, session=SimpleNamespace(id="owner-web"),
                           workspace=lambda project: SimpleNamespace(project=project), signer=lambda: "owner-web / chat-one")


def envelope(c, lease, retry=False):
    job = first_job(c["id"], lease)
    return {"id": c["id"], "title": c["title"], "description": "Задача: Add mul\n\n## Как ответить\n...", "criteria": ["tests pass"],
            "version": "aidford.git-candidate.v1", "space": "s", "path": c["path"], "lease_id": lease,
            "job_id": retry_job(job) if retry else job, "artifact": "aidford.git-candidate.v1"}


@pytest.fixture
def station(tmp_path):
    return Station(tmp_path / "station.sqlite")


def test_a_chat_names_the_card_by_key_id_or_path():
    a = Authority(card(), card("[CODE-901] Other", "b" * 32), card("Same", "c" * 32), card("Same", "d" * 32))
    assert cards.find(a, PROJECT, "CODE-900")["id"] == "a" * 32
    assert cards.find(a, PROJECT, "[code-901]")["id"] == "b" * 32
    assert cards.find(a, PROJECT, "b" * 32)["id"] == "b" * 32
    assert cards.find(a, PROJECT, BOARD + "a" * 32 + ".md")["id"] == "a" * 32
    with pytest.raises(cards.NotFound, match="No card"):
        cards.find(a, PROJECT, "CODE-999")
    with pytest.raises(cards.NotFound, match="2 cards"):
        cards.find(a, PROJECT, "Same")


def test_taking_an_unstarted_card_marks_it_and_says_the_owner_starts_it(station):
    a = Authority(card(execution="idle"))
    out = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    assert out["status"] == "waiting" and "Start" in out["next"]
    c = a.rows[BOARD + "a" * 32 + ".md"]
    assert c["tags"] == ["chatgpt-mcp"]
    # The card history says ChatGPT takes it, signed with this chat.
    assert "ChatGPT" in c["comments"][0] and c["comments"][0].endswith("_— owner-web / chat-one_")
    assert [x[0] for x in a.calls] == ["properties", "comment"] and all(x[2] == "owner-web" for x in a.calls)
    # Asked again: already marked, nothing written twice.
    cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    assert len(a.calls) == 2


def test_a_planned_card_waits_for_the_factory_then_returns_its_task(station):
    c = card(tags=["chatgpt-mcp"])
    a = Authority(c)
    out = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    assert out["status"] == "waiting" and out["retry_after"] == 30
    # The factory claims the card and hands its task over while the chat waits.
    ticks = []

    def sleep(_):
        ticks.append(1)
        if len(ticks) == 2:
            a.rows[c["path"]]["lease"] = {"actor": "worker", "role": "bot", "id": "l" * 32, "expires": time.time() + 600}
            station.create(envelope(c, "l" * 32))
    clock = iter(range(100)).__next__
    out = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=10, clock=clock, sleep=sleep)
    assert out["status"] == "task" and out["attempt"] == "first" and out["task"].startswith("Задача: Add mul")
    assert out["job_id"] == first_job(c["id"], "l" * 32) and "aidford_submit_edits" in out["next"]
    job = station.job(out["job_id"])
    assert job["state"] == "running" and job["by"] == "owner-web / chat-one"


def test_the_answer_goes_to_the_factory_and_a_retry_comes_back_as_the_task(station):
    c = card(tags=["chatgpt-mcp"], lease="l" * 32)
    a = Authority(c)
    station.create(envelope(c, "l" * 32))
    out = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    answer = "Готово.\n\n### calc.py\n```python\ndef mul(a, b):\n    return a * b\n```"
    with pytest.raises(PermissionError, match="key or token"):
        cards.submit(gateway(a), station, PROJECT, "CODE-900", out["job_id"], answer + "\n# api_key = abcdef")
    sent = cards.submit(gateway(a), station, PROJECT, "CODE-900", out["job_id"], answer)
    assert sent["status"] == "submitted"
    assert station.handle("GET", "/v1/jobs/" + out["job_id"])[1]["evidence"] == PREFIX + answer
    again = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    assert again["status"] == "waiting" and "answer is in" in again["reason"]
    # The factory did not accept it: its retry is the card's task now.
    station.create(envelope(c, "l" * 32, retry=True))
    retry = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    assert retry["status"] == "task" and retry["attempt"] == "retry" and "note" in retry
    other = card("[CODE-901] Other", "b" * 32)
    a.rows[other["path"]] = other
    with pytest.raises(ValueError, match="another card"):
        cards.submit(gateway(a), station, PROJECT, "CODE-901", retry["job_id"], answer)


def test_a_plan_that_cannot_be_done_is_reported_instead_of_answered(station):
    """CODE-208: PER-109's test looked for outbox key update:1 where Store.queue writes update:1:0; the chat could only
    wait for another card. Its report ends the task with its words, which the factory reads as a disputed plan."""
    c = card(tags=["chatgpt-mcp"], lease="l" * 32)
    a = Authority(c)
    station.create(envelope(c, "l" * 32))
    out = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    assert "aidford_report_plan" in out["next"]
    with pytest.raises(ValueError, match="40 characters"):
        cards.report_plan(gateway(a), station, PROJECT, "CODE-900", out["job_id"], "test is wrong")
    with pytest.raises(PermissionError, match="key or token"):
        cards.report_plan(gateway(a), station, PROJECT, "CODE-900", out["job_id"], PROBLEM + " api_key = abcdef")
    told = cards.report_plan(gateway(a), station, PROJECT, "CODE-900", out["job_id"], PROBLEM)
    assert told["status"] == "reported" and "new plan" in told["next"]
    job = station.handle("GET", "/v1/jobs/" + out["job_id"])[1]
    assert job["state"] == "failed" and job["error"] == DISPUTED + " ".join(PROBLEM.split())
    assert cards.report_plan(gateway(a), station, PROJECT, "CODE-900", out["job_id"], PROBLEM)["status"] == "reported"
    with pytest.raises(ValueError, match="has ended"):
        cards.submit(gateway(a), station, PROJECT, "CODE-900", out["job_id"], "Готово.")
    with pytest.raises(ValueError, match="has ended"):
        cards.report_plan(gateway(a), station, PROJECT, "CODE-900", out["job_id"], PROBLEM + " Also line 9.")


def test_an_answered_task_is_not_reported(station):
    c = card(tags=["chatgpt-mcp"], lease="l" * 32)
    a = Authority(c)
    station.create(envelope(c, "l" * 32))
    out = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    cards.submit(gateway(a), station, PROJECT, "CODE-900", out["job_id"], "Готово.\n\n### calc.py\n```python\nX = 1\n```")
    with pytest.raises(ValueError, match="already has an answer"):
        cards.report_plan(gateway(a), station, PROJECT, "CODE-900", out["job_id"], PROBLEM)


def test_an_earlier_attempts_task_is_never_handed_out(station):
    c = card(tags=["chatgpt-mcp"], lease="n" * 32)
    station.create(envelope(c, "o" * 32))  # the old lease's task, not yet cancelled
    out = cards.take(gateway(Authority(c)), station, PROJECT, "CODE-900", wait=0)
    assert out["status"] == "waiting" and "lease of worker" in out["reason"]


def test_another_executors_card_is_not_taken(station):
    a = Authority(card(lease="x" * 32))
    out = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    assert out["status"] == "not_available" and "worker" in out["reason"] and not a.calls


@pytest.mark.parametrize("fields,status,word", [
    ({"mode": "manual"}, "not_available", "manual"),
    ({"execution": "verification"}, "checking", "verifier"),
    ({"execution": "accepted"}, "done", "accepted"),
    ({"execution": "cancelled"}, "not_available", "cancelled"),
    ({"execution": "blocked", "blocker": "tests failed"}, "not_available", "tests failed"),
    ({"execution": "shaping"}, "waiting", "planner"),
    ({"execution": "waiting"}, "waiting", "question"),
    ({"execution": "paused"}, "waiting", "paused"),
])
def test_every_card_state_has_an_honest_answer(station, fields, status, word):
    out = cards.take(gateway(Authority(card(**fields))), station, PROJECT, "CODE-900", wait=0)
    assert out["status"] == status and word in out["reason"]


def test_a_server_without_the_owner_key_says_who_marks_the_card(station):
    a = Authority(card())
    a.refuse = "executor action"
    out = cards.take(gateway(a), station, PROJECT, "CODE-900", wait=0)
    assert out["status"] == "not_available" and "chatgpt-mcp" in out["next"]


def test_the_wait_is_bounded(station):
    with pytest.raises(ValueError):
        cards.take(gateway(Authority(card())), station, PROJECT, "CODE-900", wait=46)


def test_one_card_at_a_time_is_said_while_waiting(station):
    busy = card("[CODE-901] Busy", "b" * 32, tags=["chatgpt-mcp"], lease="l" * 32)
    station.create(envelope(busy, "l" * 32))
    out = cards.take(gateway(Authority(card(tags=["chatgpt-mcp"]), busy)), station, PROJECT, "CODE-900", wait=0)
    assert "[CODE-901] Busy" in out["queue"]


def test_a_chat_tests_its_draft_through_the_factory_before_it_answers(station):
    """CODE-194: aidford_try_edits queues the draft, waits for the factory's result and says what to do next."""
    c = card(tags=["chatgpt-mcp"], lease="l" * 32)
    a = Authority(c)
    draft = "Готово.\n\n### calc.py\n```python\nx = 1\n```"
    ticks = []

    def sleep(_):  # the factory tests the draft while the chat waits
        ticks.append(1)
        t = station.waiting_trials()["trials"][0]
        station.tested(t["trial_id"], {"trial_id": t["trial_id"], "result": {"passed": False, "stage": "tests", "total": 1,
                                                                             "failed": ["test_mul"]}})
    clock = iter(range(100)).__next__
    out = cards.try_edits(gateway(a), station, "Проекты/" + PROJECT, "CODE-900", draft, wait=10, clock=clock, sleep=sleep)
    assert out["status"] == "failed" and out["result"]["failed"] == ["test_mul"] and "Fix what failed" in out["next"], out
    assert ticks == [1]
    again = cards.try_edits(gateway(a), station, PROJECT, "CODE-900", draft, wait=0)
    assert again["status"] == "failed" and again["trial_id"] == out["trial_id"]  # the same draft is not run twice
    fresh = cards.try_edits(gateway(a), station, PROJECT, "CODE-900", draft + "\n", wait=0)
    assert fresh["status"] == "testing" and fresh["retry_after"] == 30
    t = station.waiting_trials()["trials"][0]
    station.tested(t["trial_id"], {"trial_id": t["trial_id"], "result": {"passed": True, "stage": "tests", "total": 1, "failed": []}})
    done = cards.try_edits(gateway(a), station, PROJECT, "CODE-900", draft + "\n", wait=0)
    assert done["status"] == "passed" and "aidford_submit_edits" in done["next"]


def test_a_draft_is_tested_only_while_the_factory_builds_the_card(station):
    a = Authority(card(execution="shaping"))
    out = cards.try_edits(gateway(a), station, PROJECT, "CODE-900", "draft", wait=0)
    assert out["status"] == "not_available" and station.waiting_trials()["trials"] == []
    a = Authority(card())
    with pytest.raises(PermissionError, match="key or token"):
        cards.try_edits(gateway(a), station, PROJECT, "CODE-900", "token = ghp_" + "a" * 36, wait=0)
    with pytest.raises(ValueError, match="wait"):
        cards.try_edits(gateway(a), station, PROJECT, "CODE-900", "draft", wait=101)


def test_a_chat_reads_a_file_the_task_does_not_show_in_parts(station):
    """CODE-201: aidford_read_file queues the path, the factory serves the file at the plan base, the chat reads it in
    parts and learns whether its answer may change it."""
    c = card(tags=["chatgpt-mcp"], lease="l" * 32)
    a = Authority(c)
    text = "".join("line %05d %s\n" % (n, "x" * 60) for n in range(1, 1501))  # about 105 kB
    served = []

    def sleep(_):  # the factory serves the read while the chat waits
        for r in station.waiting_reads()["reads"]:
            served.append(r["path"])
            station.served(r["read_id"], {"read_id": r["read_id"], "result": {"path": r["path"], "base": "b" * 40, "text": text,
                                                                              "lines": 1500, "editable": True}})
    clock = iter(range(100)).__next__
    out = cards.read_file(gateway(a), station, "Проекты/" + PROJECT, "CODE-900", "ui-preview\\app.js", wait=10, clock=clock, sleep=sleep)
    assert out["status"] == "file" and out["path"] == "ui-preview/app.js" and served == ["ui-preview/app.js"], out
    assert out["start_line"] == 1 and out["text"].startswith("line 00001") and len(out["text"]) <= cards.PART_CHARS
    assert out["editable"] and "word for word" in out["next"] and "start_line=%d" % out["next_line"] in out["next"]
    parts, start = [out["text"]], out["next_line"]
    while start:
        more = cards.read_file(gateway(a), station, PROJECT, "CODE-900", "ui-preview/app.js", start_line=start, wait=0)
        assert more["start_line"] == start
        parts.append(more["text"]); start = more["next_line"]
    assert "".join(parts) == text and served == ["ui-preview/app.js"] and "end of the file" in more["next"]
    with pytest.raises(ValueError, match="1500 lines"):
        cards.read_file(gateway(a), station, PROJECT, "CODE-900", "ui-preview/app.js", start_line=1501, wait=0)


def test_a_read_says_what_is_there_and_why_not(station):
    a = Authority(card(tags=["chatgpt-mcp"], lease="l" * 32))
    waiting = cards.read_file(gateway(a), station, PROJECT, "CODE-900", "", wait=0)
    assert waiting["status"] == "reading" and waiting["retry_after"] == 15
    answers = {"": {"path": "", "base": "b" * 40, "entries": ["calc.py", "tests"], "more": 0},
               "tests/test_calc.py": {"path": "tests/test_calc.py", "base": "b" * 40, "text": "def test(): pass\n", "lines": 1,
                                      "editable": False},
               ".github/workflows/ci.yml": {"error": "This path is the owner's only; the factory does not read it"}}
    for p in answers:
        cards.read_file(gateway(a), station, PROJECT, "CODE-900", p, wait=0)
    for r in station.waiting_reads()["reads"]:
        station.served(r["read_id"], {"read_id": r["read_id"], "result": answers[r["path"]]})
    root = cards.read_file(gateway(a), station, PROJECT, "CODE-900", "/", wait=0)
    assert root["status"] == "folder" and root["entries"] == ["calc.py", "tests"]
    test = cards.read_file(gateway(a), station, PROJECT, "CODE-900", "tests/test_calc.py", wait=0)
    assert test["status"] == "file" and not test["editable"] and "takes no edits" in test["next"] and test["next_line"] is None
    owner = cards.read_file(gateway(a), station, PROJECT, "CODE-900", ".github/workflows/ci.yml", wait=0)
    assert owner["status"] == "not_read" and "owner's only" in owner["reason"]
    idle = cards.read_file(gateway(Authority(card(execution="shaping"))), station, PROJECT, "CODE-900", "calc.py", wait=0)
    assert idle["status"] == "not_available"
    with pytest.raises(ValueError, match="wait"):
        cards.read_file(gateway(a), station, PROJECT, "CODE-900", "calc.py", wait=101)
    with pytest.raises(ValueError, match="start_line"):
        cards.read_file(gateway(a), station, PROJECT, "CODE-900", "calc.py", start_line=0, wait=0)
