"""Owner-authorized local Streamable HTTP transport. Not a public OAuth endpoint."""
import hmac,os

class LocalBearer:
    def __init__(self,app,credential):
        if len(credential)<32 or not credential.isascii() or not credential.isprintable() or any(x.isspace() for x in credential):
            raise ValueError("Configure a random ASCII AIDFORD_MCP_HTTP_TOKEN of at least 32 characters.")
        self.app=app
        self.expected=b"Bearer "+credential.encode("ascii")
    async def __call__(self,scope,receive,send):
        if scope["type"]=="http":
            values=[v for k,v in scope.get("headers",[]) if k.lower()==b"authorization"]
            host=scope.get("client",("",0))[0] if scope.get("client") else ""
            if host not in {"127.0.0.1","::1"} or len(values)!=1 or not hmac.compare_digest(values[0],self.expected):
                await send({"type":"http.response.start","status":401,"headers":[(b"www-authenticate",b"Bearer"),(b"cache-control",b"no-store"),(b"content-type",b"text/plain")]})
                await send({"type":"http.response.body","body":b"Local MCP authorization required"})
                return
        await self.app(scope,receive,send)

def local_http_app(mcp,credential,stateless=False):
    # Server-side job state belongs to the independent runtime; HTTP session
    # state must not be needed to discover tools or inspect durable job IDs.
    app=mcp.streamable_http_app(stateless_http=stateless,json_response=stateless)
    return LocalBearer(app,credential)

def serve_local_http(mcp,port,stateless=False):
    if not 1024<=port<=65535:raise ValueError("Choose an unprivileged local port.")
    import uvicorn
    token_file=os.environ.get("AIDFORD_MCP_HTTP_TOKEN_FILE")
    credential=os.environ.get("AIDFORD_MCP_HTTP_TOKEN","")
    if token_file:
        if credential:raise ValueError("configure only one MCP HTTP credential source")
        from pathlib import Path
        credential=Path(token_file).read_text(encoding="ascii").rstrip("\r\n")
    app=local_http_app(mcp,credential,stateless)
    uvicorn.run(app,host="127.0.0.1",port=port,proxy_headers=False,access_log=False)
