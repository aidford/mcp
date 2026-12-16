"""MCP-117: grant scope and revocation are enforced independently of clients."""
import pytest
from aidford_mcp.station import Station, first_job, ARTIFACT
from aidford_mcp.executor_grants import ExecutorGrants


def create(station, card="card-one", lease="lease-one"):
    job = first_job(card, lease)
    station.create(dict(id=card, title="Fixture", description="RAW NOT REVIEWED",
                        criteria=["test"], version="v1", space="demo", path="card.md",
                        lease_id=lease, job_id=job, artifact=ARTIFACT))
    return job


@pytest.fixture
def setup(tmp_path):
    now = [1000]
    station = Station(tmp_path / "station.sqlite", clock=lambda: now[0])
    job = create(station)
    grants = ExecutorGrants(station, live=lambda job: True, clock=lambda: now[0])
    token = grants.issue(job, "freebuff", "Reviewed public task", {"src/a.py": "print(1)"}, ttl=60)
    return now, station, job, grants, token


def test_reviewed_packet_and_digest(setup):
    _, station, job, grants, token = setup
    assert grants.task(token) == {"job_id": job, "task": "Reviewed public task", "files": ["src/a.py"]}
    assert grants.read(token, "src/a.py") == "print(1)"
    with station.db() as c:
        row = c.execute("SELECT * FROM executor_grants").fetchone()
        assert token not in str(dict(row))
        assert len(row["digest"]) == 64
    assert grants.scope(token)["lease"] == "lease-one"


def test_wrong_job_and_files_denied(setup):
    _, station, job, grants, token = setup
    other = create(station, "card-two")
    with pytest.raises(PermissionError):
        grants.scope(token, other)
    with pytest.raises(PermissionError):
        grants.read(token, "src/secret.py")
    for path in ("", "../src/a.py", "/src/a.py", "src/../src/a.py", "src\\a.py", "C:/src/a.py"):
        with pytest.raises(ValueError):
            grants.read(token, path)
    with pytest.raises(PermissionError):
        grants.task("not-an-executor-token")


def test_revocation_and_expiry(setup):
    now, _, job, grants, token = setup
    now[0] += 60
    with pytest.raises(PermissionError):
        grants.task(token)
    now[0] -= 60
    assert grants.revoke(job)
    assert not grants.revoke(job)
    with pytest.raises(PermissionError):
        grants.read(token, "src/a.py")


def test_new_attempt_or_other_executor_denies_access(setup):
    _, station, job, grants, token = setup
    from aidford_mcp.station import Refused
    with pytest.raises(Refused):
        station.take(job, "owner-chat")
    with pytest.raises(Refused):
        station.submit(job, "not the assigned executor", "owner-chat")
    grants.live = lambda job: False
    with pytest.raises(PermissionError):
        grants.task(token)


def test_new_lease_denies_old_grant(setup):
    _, station, job, grants, token = setup
    create(station, lease="lease-two")
    with pytest.raises(PermissionError):
        grants.task(token)


def test_cancel_and_duplicate_issue(setup):
    _, station, job, grants, token = setup
    with pytest.raises(PermissionError):
        grants.issue(job, "freebuff", "Another task", {})
    station.cancel(job)
    with pytest.raises(PermissionError):
        grants.task(token)
