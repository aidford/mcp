"""HTTP separation and exact-draft submission (MCP-117)."""
import asyncio

import httpx
import pytest

from aidford_mcp.executor_grants import ExecutorGrants
from aidford_mcp.executor_http import PATH, build_executor_server, combine
from aidford_mcp.oauth import owner_server, RedirectPolicy
from aidford_mcp.station import Station, first_job, ARTIFACT
from test_oauth import Running, identity, Browser, Memory, connect


def fixture(tmp_path):
    station = Station(tmp_path / "station.sqlite")
    job = first_job("card", "lease")
    station.create(dict(id="card", title="Fixture", description="UNREVIEWED PRIVATE TEXT",
                        criteria=["test"], version="v1", space="demo", path="card.md",
                        lease_id="lease", job_id=job, artifact=ARTIFACT))
    grants = ExecutorGrants(station, live=lambda job: True)
    token = grants.issue(job, "freebuff", "Public task", {"src/a.py": "print(1)"})
    station.executor_grants = grants
    return station, job, grants, token


def test_trial_and_submit(tmp_path):
    station, job, grants, token = fixture(tmp_path)
    answer = "### src/a.py\n```python\nprint(2)\n```"
    with pytest.raises(PermissionError):
        grants.submit(token, answer)
    trial = grants.trial(token, answer)
    assert grants.trial(token, answer) == trial
    assert station.handle("GET", "/v1/trials")[1] == {"trials": []}
    status, batch = station.handle("GET", "/v1/executor-trials")
    assert status == 200
    assert batch["trials"][0]["job_id"] == job
    assert batch["trials"][0]["lease_id"] == "lease"
    assert batch["trials"][0]["allowed_files"] == ["src/a.py"]
    tid = trial["trial_id"]
    assert station.handle("POST", "/v1/executor-trials/" + tid,
        {"trial_id": tid, "result": {"passed": True, "errors": ["private log"]}})[0] == 200
    assert grants.trial(token, answer) == {"trial_id": tid, "status": "done", "passed": True}
    with pytest.raises(PermissionError):
        grants.submit(token, answer + "changed")
    assert grants.submit(token, answer)["status"] == "submitted"
    assert station.get(job)["handoff"]["by"] == "executor:freebuff"
    assert station.get(job)["state"] == "done"
    with pytest.raises(PermissionError):
        grants.task(token)


def test_http_isolation(tmp_path):
    station, job, grants, token = fixture(tmp_path)

    def build(url):
        owner = owner_server("Owner", "Owner tools", url, tmp_path / "owner", identity(),
                             RedirectPolicy(["http://127.0.0.1:9/callback"]))
        @owner.tool()
        def owner_only() -> str:
            return "OWNER ONLY"
        ext = build_executor_server(grants, url)
        plain = owner.streamable_http_app
        owner.streamable_http_app = lambda: combine(owner, ext, plain())
        return owner

    async def client(url):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False, timeout=10) as http:
            async with streamable_http_client(url + PATH, http_client=http) as (r, w, _):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    names = {t.name for t in (await session.list_tools()).tools}
                    assert names == {"aidford_get_task", "aidford_read_file", "aidford_try_edits", "aidford_submit_edits"}
                    assert "Public task" in str((await session.call_tool("aidford_get_task", {})).content)
                    assert "UNREVIEWED" not in str((await session.call_tool("aidford_get_task", {})).content)
                    assert (await session.call_tool("owner_only", {})).isError
                    assert (await session.call_tool("aidford_read_file", {"path": "secret.txt"})).isError
                    assert not (await session.call_tool("aidford_read_file", {"path": "src/a.py"})).isError

    with Running(build) as srv:
        with httpx.Client(trust_env=False, timeout=10) as http:
            assert http.post(srv.url + PATH, json={}).status_code == 401
            assert http.post(srv.url + "/mcp", json={}, headers={"Authorization": "Bearer " + token}).status_code == 401
        asyncio.run(client(srv.url))
        grants.revoke(job)
        with httpx.Client(trust_env=False, timeout=10) as http:
            assert http.post(srv.url + PATH, json={}, headers={"Authorization": "Bearer " + token}).status_code == 401
