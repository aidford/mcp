import os,sys,time,subprocess
from pathlib import Path
from types import SimpleNamespace
import pytest
from aidford_mcp.gateway import Runtime,worker

def make(tmp_path,external=True):
    repo=tmp_path/"repo";repo.mkdir()
    data=tmp_path/"data";data.mkdir()
    return Runtime(SimpleNamespace(repo=repo,data=data),external=external)

def host(r):
    with r.connect() as c:c.execute("INSERT OR REPLACE INTO runtime_host VALUES(1,?)",(time.time(),))

def test_offline_queue_remains_recoverable_and_cancellable(tmp_path):
    r=make(tmp_path);host(r)
    cmd=["print('safe')"]
    r.start("queued01",cmd,"python",10)
    with r.connect() as c:c.execute("UPDATE runtime_host SET heartbeat=0")
    s=Runtime(SimpleNamespace(repo=r.repo,data=r.root.parent),external=True).status("queued01")
    assert s["state"]=="queued" and "offline" in s["detail"]
    assert r.start("queued01",cmd,"python",10)["state"]=="queued"
    assert r.cancel("queued01")["state"]=="cancelled"
    assert r.row("queued01")["cancel"]==1
    r.host_tick({})
    assert r.status("queued01")["state"]=="cancelled"

def test_stale_running_persists_and_blocks_both_modes(tmp_path,monkeypatch):
    r=make(tmp_path);host(r)
    cmd=["print('first')"]
    r.start("running01",cmd,"python",10)
    with r.connect() as c:c.execute("UPDATE jobs SET state='running',heartbeat=0 WHERE id='running01'")
    assert r.start("running01",cmd,"python",10)["state"]=="unknown"
    assert r.row("running01")["state"]=="unknown"
    assert r.status("running01")["requires_reconciliation"]
    for parallel,i in [(False,"serial01"),(True,"parallel1")]:
        assert r.start(i,cmd,"python",10,parallel)["state"]=="queued"
        assert "blocked" in r.status(i)["detail"]
    monkeypatch.setattr(r,"launch",lambda *_:pytest.fail("unsafe launch"))
    r.host_tick({})
    assert r.cancel("running01")["state"]=="unknown"
    with pytest.raises(ValueError):r.acknowledge_uncertain("running01","")
    r.acknowledge_uncertain("running01","fixture: no process started")
    assert not r.status("running01")["requires_reconciliation"]
    assert r.start("running01",cmd,"python",10)["state"]=="unknown"
    with pytest.raises(ValueError):r.acknowledge_uncertain("running01","different evidence")

def test_losing_launcher_cannot_fence_owner(tmp_path):
    r=make(tmp_path);host(r)
    r.start("running02",["print(1)"],"python",10)
    with r.connect() as c:
        c.execute("UPDATE jobs SET state='running',heartbeat=? WHERE id='running02'",(time.time(),))
        c.execute("INSERT INTO runtime_claims VALUES('running02',123)")
    r.host_tick({"running02":SimpleNamespace(pid=456,poll=lambda:0)})
    assert r.status("running02")["state"]=="running"
    r.host_tick({"running02":SimpleNamespace(pid=123,poll=lambda:1)})
    assert r.status("running02")["requires_reconciliation"]

def wait_until(check,timeout=12):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if check():return
        time.sleep(.05)
    raise AssertionError("condition timed out")

def test_real_worker_kill_and_restart(tmp_path,monkeypatch):
    r=make(tmp_path);host(r)
    cmd=["from pathlib import Path; import time; p=Path('effect'); p.open('a').write('x'); time.sleep(3); Path('child_done').write_text('done')","from pathlib import Path; Path('second').write_text('bad')"]
    r.start("crash001",cmd,"python",15)
    children={}
    r.host_tick(children)
    process=children["crash001"]
    try:
        wait_until(lambda:(r.repo/"effect").exists())
        # Windows venv pythonw may be a launcher with a different PID.
        # Terminate the actual SQLite-claimed worker, not just the launcher.
        import signal
        with r.connect() as c:pid=c.execute("SELECT pid FROM runtime_claims WHERE id='crash001'").fetchone()[0]
        os.kill(pid,signal.SIGTERM)
        process.wait(timeout=10)
        monkeypatch.setattr("aidford_mcp.gateway.UNKNOWN_AFTER",1)
        wait_until(lambda:(r.host_tick(children),r.row("crash001")["state"]=="unknown")[1])
        assert r.row("crash001")["state"]=="unknown"
        assert r.status("crash001")["requires_reconciliation"]
        assert r.start("crash001",cmd,"python",15)["state"]=="unknown"
        # The worker was killed, not necessarily its subprocess. Wait for the
        # deliberately short fixture child to finish before acknowledgement.
        wait_until(lambda:(r.repo/"child_done").exists())
        assert (r.repo/"effect").read_text()=="x"
        assert not (r.repo/"second").exists()
        restarted=Runtime(SimpleNamespace(repo=r.repo,data=r.root.parent),external=True)
        restarted.host_tick({})
        restarted.start("next0001",["from pathlib import Path; Path('next').write_text('ok')"],"python",10)
        blocked={};restarted.host_tick(blocked);assert not blocked
        restarted.acknowledge_uncertain("crash001","fixture worker reaped, child completion and partial effects inspected")
        restarted.host_tick(blocked)
        wait_until(lambda:restarted.status("next0001")["state"]=="succeeded")
        assert (r.repo/"next").read_text()=="ok"
        assert restarted.status("crash001")["state"]=="unknown"
    finally:
        if process.poll() is None:process.kill();process.wait(timeout=10)
