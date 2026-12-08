"""The factory's ChatGPT station (MCP-112): the executor contract's /v1 API as the factory calls it, and the chat's side.

Core-free: the station keeps only the factory's tasks and the chats' answers."""
import json
import os
import socket
import time
import uuid

import pytest

from aidford_mcp import station as st
from aidford_mcp.station import PREFIX, Refused, Station, first_job, retry_job

CARD, LEASE = "c" * 32, "l" * 32
JOB = first_job(CARD, LEASE)


def envelope(job=JOB, card=CARD, lease=LEASE, text="Задача: Add mul\n\n## Как ответить\n..."):
    return {"id": card, "title": "[CODE-900] Add mul", "description": text, "criteria": ["tests pass"],
            "version": "aidford.git-candidate.v1", "space": "s", "path": "Проекты/Demo/Задачи/x.md", "lease_id": lease,
            "job_id": job, "artifact": "aidford.git-candidate.v1"}


@pytest.fixture
def station(tmp_path):
    now = [1000.0]
    s = Station(tmp_path / "station.sqlite", clock=lambda: now[0])
    s.now = now
    return s


def test_capabilities_are_what_the_factory_asks_of_a_bridge(station):
    status, cap = station.handle("GET", "/v1/capabilities")
    # aidford_code.chatgpt_executor.factory_bridge and adapter_host.Plugin.capabilities
    assert status == 200 and cap["contract"] == "aidford.executor.v1" and cap["idempotent_jobs"] and cap["cancellation"]
    assert cap["git_candidate"] and cap["stations"] and cap["verbatim_tasks"] and not cap["send_once"]


def test_a_task_waits_for_a_chat_and_the_answer_ends_it(station):
    status, job = station.handle("POST", "/v1/jobs", envelope())
    assert status == 200 and job["job_id"] == JOB and job["state"] == "queued" and job["handoff"]["mode"] == "mcp"
    assert station.handle("POST", "/v1/jobs", envelope()) == (200, job)  # idempotent by job ID and material
    assert station.handle("GET", "/v1/ready")[1]["stations"][0]["card"] == CARD
    taken = station.take(JOB, "owner / chat-one")
    assert taken["state"] == "running" and taken["task"].startswith("Задача: Add mul") and taken["attempt"] == "first"
    assert station.handle("GET", "/v1/jobs/" + JOB)[1]["handoff"]["phase"] == "taken"
    done = station.submit(JOB, "Готово.\n\n### calc.py\n```python\nx = 1\n```", "owner / chat-one")
    assert done["state"] == "done"
    status, job = station.handle("GET", "/v1/jobs/" + JOB)
    assert job["state"] == "done" and job["evidence"] == PREFIX + "Готово.\n\n### calc.py\n```python\nx = 1\n```"
    assert job["handoff"]["by"] == "owner / chat-one"
    # The same answer again is no error; another answer is.
    assert station.submit(JOB, "Готово.\n\n### calc.py\n```python\nx = 1\n```", "owner / chat-one")["state"] == "done"
    with pytest.raises(Refused, match="already has an answer"):
        station.submit(JOB, "other", "owner / chat-two")
    assert station.handle("GET", "/v1/ready")[1]["stations"] == [{"n": 1, "state": "free", "job_id": None, "card": None, "title": None}]


def test_a_rejected_answer_is_asked_again_as_the_retry_job(station):
    station.handle("POST", "/v1/jobs", envelope())
    station.submit(JOB, "no edits here", "chat")
    station.now[0] += 1
    retry = retry_job(JOB)
    assert station.handle("POST", "/v1/jobs", envelope(retry, text="Прошлый ответ не принят. ..."))[0] == 200
    latest = station.latest(CARD)
    assert latest["job_id"] == retry and latest["attempt"] == "retry" and latest["state"] == "queued"


def test_the_envelope_is_the_factory_task_of_this_card_and_lease(station):
    for bad in [{**envelope(), "artifact": "other"}, {k: v for k, v in envelope().items() if k != "artifact"},
                {**envelope(), "extra": 1}, envelope(job=str(uuid.uuid4())), {**envelope(), "criteria": []},
                {**envelope(), "description": "x" * (st.TASK_CHARS + 1)}, {**envelope(), "job_id": "not-a-uuid"}]:
        status, out = station.handle("POST", "/v1/jobs", bad)
        assert status == 422, bad
    station.handle("POST", "/v1/jobs", envelope())
    assert station.handle("POST", "/v1/jobs", envelope(text="Задача: другая"))[0] == 422  # same ID, other material


def test_unknown_jobs_send_once_and_cancel(station):
    other = str(uuid.uuid4())
    assert station.handle("GET", "/v1/jobs/" + other)[0] == 404
    assert station.handle("POST", "/v1/jobs/" + other + "/send_once", {"job_id": other})[0] == 404
    station.handle("POST", "/v1/jobs", envelope())
    # Browser Handoff's Send has no meaning here: the chat takes the task itself.
    assert station.handle("POST", "/v1/jobs/" + JOB + "/send_once", {"job_id": JOB})[0] == 422
    assert station.handle("POST", "/v1/jobs/" + JOB + "/cancel", {"job_id": "x"})[0] == 422
    assert station.handle("POST", "/v1/jobs/" + JOB + "/cancel", {"job_id": JOB})[1]["state"] == "cancelled"
    with pytest.raises(Refused, match="ended"):
        station.submit(JOB, "late answer", "chat")
    assert station.handle("GET", "/v1/jobs?x=1")[0] == 400 and station.handle("GET", "/v2/x")[0] == 404


def test_a_task_nobody_answers_fails_with_why(station):
    station.handle("POST", "/v1/jobs", envelope())
    station.now[0] += st.JOB_TTL + 1
    status, job = station.handle("GET", "/v1/jobs/" + JOB)
    assert job["state"] == "failed" and "within 6 hours" in job["error"]
    with pytest.raises(Refused):
        station.submit(JOB, "too late", "chat")


def test_answers_are_bounded(station):
    station.handle("POST", "/v1/jobs", envelope())
    with pytest.raises(Refused, match="empty"):
        station.submit(JOB, "  ", "chat")
    with pytest.raises(Refused, match="kB"):
        station.submit(JOB, "x" * (st.ANSWER_BYTES + 1), "chat")


def test_other_cards_waiting_are_listed(station):
    station.handle("POST", "/v1/jobs", envelope())
    assert station.others("d" * 32)[0]["card"] == CARD and station.others(CARD) == []


def test_socket_path_rules():
    assert str(st.socket_path("/run/x/station.sock")).replace("\\", "/") == "/run/x/station.sock"
    for bad in ["relative.sock", "/run/../x.sock", "/" + "x" * 120]:
        with pytest.raises(ValueError):
            st.socket_path(bad)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or not hasattr(socket, "SO_PEERCRED"), reason="Linux Unix sockets")
def test_only_the_named_users_reach_the_socket(tmp_path, station):
    import http.client
    run = tmp_path / "run"
    run.mkdir(mode=0o755)
    os.chmod(run, 0o755)
    path = run / "station.sock"

    class Unix(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.connect(str(path))

    def call(method, url, body=None):
        c = Unix("localhost", timeout=5)
        try:
            c.request(method, url, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            r = c.getresponse()
            return r.status, json.loads(r.read())
        finally:
            c.close()

    server = st.listen(path, station, {os.getuid()})
    try:
        assert call("GET", "/v1/capabilities")[1]["contract"] == "aidford.executor.v1"
        assert call("POST", "/v1/jobs", envelope())[1]["state"] == "queued"
        assert call("GET", "/v1/jobs/" + JOB)[1]["job_id"] == JOB
    finally:
        server.shutdown(); server.server_close()
    server = st.listen(path, station, {os.getuid() + 1})  # left behind by the previous run: replaced
    try:
        with pytest.raises((ConnectionError, http.client.HTTPException, OSError)):
            call("GET", "/v1/capabilities")
    finally:
        server.shutdown(); server.server_close()
    os.chmod(run, 0o777)
    with pytest.raises(PermissionError):
        st.listen(path, station, {os.getuid()})


def test_a_draft_waits_for_the_factory_once_and_its_result_comes_back(station):
    """CODE-194: aidford_try_edits queues a draft; the factory reads it on /v1/trials and posts the result."""
    assert station.handle("GET", "/v1/capabilities")[1]["trials"] is True
    t = station.trial(CARD, "### calc.py\n```python\nx = 1\n```", "owner / chat-one")
    assert t["state"] == "queued" and t["card"] == CARD
    assert station.trial(CARD, "### calc.py\n```python\nx = 1\n```", "owner / chat-one") == t  # one trial per draft
    status, out = station.handle("GET", "/v1/trials")
    assert status == 200 and out["trials"] == [{"trial_id": t["trial_id"], "card": CARD, "answer": "### calc.py\n```python\nx = 1\n```",
                                                 "created": 1000.0}]
    result = {"passed": False, "stage": "tests", "total": 1, "failed": ["test_mul"]}
    assert station.handle("POST", "/v1/trials/" + t["trial_id"], {"trial_id": t["trial_id"], "result": result})[0] == 200
    assert station.handle("POST", "/v1/trials/" + t["trial_id"], {"trial_id": t["trial_id"], "result": result})[0] == 200  # same again
    assert station.handle("POST", "/v1/trials/" + t["trial_id"], {"trial_id": t["trial_id"], "result": {"passed": True}})[0] == 422
    assert station.trial_state(t["trial_id"])["result"] == result and station.handle("GET", "/v1/trials")[1]["trials"] == []
    # Asking again with the tested draft returns its result; it is never run twice.
    assert station.trial(CARD, "### calc.py\n```python\nx = 1\n```", "owner / chat-one")["result"] == result


def test_a_newer_draft_replaces_the_waiting_one_and_an_untested_draft_expires(station):
    first = station.trial(CARD, "draft one", "chat")
    second = station.trial(CARD, "draft two", "chat")
    assert station.trial_state(first["trial_id"])["state"] == "replaced"
    assert [x["trial_id"] for x in station.handle("GET", "/v1/trials")[1]["trials"]] == [second["trial_id"]]
    station.now[0] += st.TRIAL_TTL + 1
    gone = station.trial_state(second["trial_id"])
    assert gone["state"] == "failed" and "did not test this draft" in gone["error"]
    assert station.trial(CARD, "draft two", "chat")["state"] == "queued"  # asked again: waits once more


def test_trials_are_bounded(station):
    for n in range(st.TRIALS):
        station.trial("card-%d" % n, "draft", "chat")
    with pytest.raises(Refused, match="drafts to test already"):
        station.trial("card-x", "draft", "chat")
    with pytest.raises(Refused, match="empty"):
        station.trial(CARD, " ", "chat")
    assert station.handle("POST", "/v1/trials/" + "0" * 32, {"trial_id": "0" * 32, "result": {"passed": True}}) == (422, {"error": "No such trial"})
    assert station.handle("POST", "/v1/trials/x", {"trial_id": "x", "result": {"passed": True}})[0] == 422
    assert len(station.handle("GET", "/v1/trials")[1]["trials"]) == st.TRIAL_BATCH


def test_a_read_waits_for_the_factory_once_and_the_file_comes_back(station):
    """CODE-201: aidford_read_file queues a path; the factory reads it on /v1/reads and posts the file back."""
    assert station.handle("GET", "/v1/capabilities")[1]["reads"] is True
    r = station.read(CARD, "ui-preview/app.js", "owner / chat-one", "lease-1")
    assert r["state"] == "queued" and r["path"] == "ui-preview/app.js"
    assert station.read(CARD, "ui-preview/app.js", "owner / chat-one", "lease-1") == r  # one read per path and attempt
    assert station.read(CARD, "ui-preview/app.js", "owner / chat-one", "lease-2")["read_id"] != r["read_id"]
    status, out = station.handle("GET", "/v1/reads")
    assert status == 200 and out["reads"][0] == {"read_id": r["read_id"], "card": CARD, "path": "ui-preview/app.js", "created": 1000.0}
    big = {"path": "ui-preview/app.js", "base": "b" * 40, "text": "ї" * 240_000, "lines": 1, "editable": True}
    body = {"read_id": r["read_id"], "result": big}
    assert len(st.canonical(body).encode()) > 300_000  # a file of 240 kB is more than a task, and fits a read
    assert station.handle("POST", "/v1/reads/" + r["read_id"], body) == (200, {"read_id": r["read_id"], "state": "done"})
    assert station.handle("POST", "/v1/reads/" + r["read_id"], body)[0] == 200  # the same answer again
    assert station.handle("POST", "/v1/reads/" + r["read_id"], {"read_id": r["read_id"], "result": {"error": "x"}})[0] == 422
    assert station.read_state(r["read_id"])["result"] == big
    assert station.read(CARD, "ui-preview/app.js", "owner / chat-one", "lease-1")["result"] == big  # served once
    assert [x["path"] for x in station.handle("GET", "/v1/reads")[1]["reads"]] == ["ui-preview/app.js"]  # lease-2's


def test_reads_expire_are_bounded_and_take_only_a_file_folder_or_why(station):
    r = station.read(CARD, "", "chat")
    station.now[0] += st.READ_TTL + 1
    gone = station.read_state(r["read_id"])
    assert gone["state"] == "failed" and "did not serve this file" in gone["error"]
    assert station.read(CARD, "", "chat")["state"] == "queued"  # asked again: waits once more
    for n in range(st.READS - 1):
        station.read("card-%d" % n, "a.py", "chat")
    with pytest.raises(Refused, match="files to serve already"):
        station.read("card-x", "a.py", "chat")
    with pytest.raises(Refused, match="path"):
        station.read(CARD, "x" * 301, "chat")
    assert len(station.handle("GET", "/v1/reads")[1]["reads"]) == st.READ_BATCH
    ident = station.handle("GET", "/v1/reads")[1]["reads"][0]["read_id"]
    assert station.handle("POST", "/v1/reads/" + ident, {"read_id": ident, "result": {"passed": True}})[0] == 422
    assert station.handle("POST", "/v1/reads/" + ident, {"read_id": "0" * 32, "result": {"error": "x"}})[0] == 422
    assert station.handle("POST", "/v1/reads/" + "0" * 32, {"read_id": "0" * 32, "result": {"error": "x"}}) == (422, {"error": "No such read"})
    assert station.handle("POST", "/v1/reads/" + ident, {"read_id": ident, "result": {"entries": ["a.py"], "more": 0}})[0] == 200
    with pytest.raises(Refused, match="Job exceeds size"):  # the larger request bound is for files, not tasks
        station.create({**envelope(), "description": "x" * 110_000, "title": "y" * 64_000, "space": "z" * 64_000,
                        "path": "w" * 64_000})
