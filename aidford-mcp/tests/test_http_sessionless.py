"""Real SDK2 HTTP discovery/calls through authenticated loopback transport."""
import json
from starlette.testclient import TestClient
from mcp.server.mcpserver import MCPServer
from aidford_mcp.transport import local_http_app

def test_sessionless_reconnect_and_restart():
    token="fixture-"+"x"*40
    def build():
        mcp=MCPServer("Fixture",version="0.0.1")
        @mcp.tool()
        def probe(sequence:int)->dict:
            return {"sequence":sequence}
        return local_http_app(mcp,token,stateless=True)
    headers={"Authorization":"Bearer "+token,"Accept":"application/json, text/event-stream",
             "MCP-Protocol-Version":"2026-07-28"}
    def rpc(client,ident,method,params=None):
        body={"jsonrpc":"2.0","id":ident,"method":method}
        body["params"]={**(params or {}),"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}
        h={**headers,"MCP-Method":method}
        if params and "name" in params:h["MCP-Name"]=params["name"]
        r=client.post("/mcp",json=body,headers=h)
        assert r.status_code==200,(r.status_code,r.text)
        assert "mcp-session-id" not in r.headers
        data=r.json()
        assert "error" not in data,data
        assert data["id"]==ident
        return data["result"]
    # Recreate the app twice: neither discovery nor calls depend on the old
    # process's session identifier. Authentication still required every time.
    for generation in range(2):
        with TestClient(build(),client=("127.0.0.1",49152),base_url="http://127.0.0.1:18591") as client:
            assert client.post("/mcp",json={"jsonrpc":"2.0","id":1,"method":"server/discover"}).status_code==401
            rpc(client,1,"server/discover")
            names={x["name"] for x in rpc(client,2,"tools/list")["tools"]}
            assert "probe" in names
            for i in range(50):
                result=rpc(client,100+i,"tools/call",{"name":"probe","arguments":{"sequence":generation*50+i}})
                assert not result.get("isError"),result
                assert str(generation*50+i) in json.dumps(result)
