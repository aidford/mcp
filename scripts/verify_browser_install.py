import argparse, asyncio, json, os, time, urllib.request
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

def result(r):
    if r.isError: raise RuntimeError("MCP call failed")
    return r.structuredContent or json.loads(r.content[0].text)

async def check(root):
    e=json.loads((root/"owner-mcp-client.json").read_text(encoding="utf-8-sig"))["mcpServers"]["aidford"]
    params=StdioServerParameters(command=e["command"],args=e["args"])
    report={}
    async with stdio_client(params) as (rd,wr):
        async with ClientSession(rd,wr) as c:
            await c.initialize()
            names={t.name for t in (await c.list_tools()).tools}
            required={"aidford_projects","aidford_context","aidford_run","aidford_status","aidford_checkpoint","aidford_resume"}
            assert required<=names,sorted(required-names)
            projects=result(await c.call_tool("aidford_projects",{}))
            assert projects["trusted_runtime"]
            project=projects["default"]
            context=result(await c.call_tool("aidford_context",{"project":project}))
            assert context["project"]==project
            report.update(projects=projects["projects"],tools=len(names),context_ok=True)
            job="cutover-smoke-"+str(time.time_ns())
            args={"project":project,"job_id":job,"command":"print('AIDFORD_SMOKE_OK')","shell":"python","timeout":15}
            result(await c.call_tool("aidford_run",args))
    async with stdio_client(params) as (rd,wr):
        async with ClientSession(rd,wr) as c:
            await c.initialize()
            for _ in range(100):
                s=result(await c.call_tool("aidford_status",{"project":project,"job_id":job}))
                if s["state"] not in ("queued","running"): break
                await asyncio.sleep(.25)
            assert s["state"]=="succeeded" and "AIDFORD_SMOKE_OK" in s["output"]
            again=result(await c.call_tool("aidford_run",args))
            assert again["state"]=="succeeded" and again["job_id"]==job
            report.update(runtime_ok=True,reconnect_ok=True,idempotency_ok=True)
    config=json.loads((root/"tunnel-profile.json").read_text(encoding="utf-8-sig"))
    report["authorization_configured"]=(root/"tunnel-authorization.dpapi").is_file()
    try:
        with urllib.request.urlopen("http://127.0.0.1:"+str(config["health_port"])+"/readyz",timeout=3) as response:
            report["tunnel_ready"]=response.status==200
    except OSError: report["tunnel_ready"]=False
    report["browser_call_verified"]=False
    report["next_step"]="Verify actual ChatGPT connector tool call" if report["tunnel_ready"] else "Complete local tunnel authorization and startup"
    print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--root",type=Path,default=Path(os.environ.get("LOCALAPPDATA","."))/"Aidford"/"mcp-0.3.0")
    args=p.parse_args()
    asyncio.run(check(args.root))
