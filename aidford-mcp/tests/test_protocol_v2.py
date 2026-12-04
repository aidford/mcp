import asyncio,os,sys
from mcp import Client,StdioServerParameters
from aidford_core.workspace import Workspace
from aidford_core.gates import git

def test_modern_and_legacy_protocol(tmp_path):
    repo=tmp_path/"repo";repo.mkdir()
    git(repo,"init");git(repo,"config","user.name","Fixture");git(repo,"config","user.email","fixture@example.invalid")
    (repo/"app.py").write_text("answer=42\n")
    git(repo,"add",".");git(repo,"commit","-m","fixture")
    w=Workspace(repo,"Fixture",tmp_path/"data");w.init_notes()
    params=StdioServerParameters(command=sys.executable,args=["-m","aidford_mcp.cli","--repo",str(repo),"--project","Fixture","--data",str(w.data),"serve"],env=dict(os.environ))
    async def run(mode,version):
        async with Client(params,mode=mode,read_timeout_seconds=20) as c:
            assert c.protocol_version==version
            names={t.name for t in (await c.list_tools()).tools}
            assert "aidford_projects" in names and "aidford_run" not in names
            for _ in range(6):
                result=await c.call_tool("aidford_projects",{})
                assert not result.is_error,result
                assert "Fixture" in str(result)
    async def both():
        await run("auto","2026-07-28")
        await run("legacy","2025-11-25")
        await run("auto","2026-07-28")
    asyncio.run(both())
