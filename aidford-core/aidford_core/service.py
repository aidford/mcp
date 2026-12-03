"""Authenticated network boundary for the shared Core memory contract.

The server, not a request body, binds credentials to principals and capabilities.
Run on loopback behind a trusted private TLS transport.
"""
from __future__ import annotations
import argparse,hashlib,hmac,json,base64,os,re
from pathlib import Path
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field
from .spaces import SpaceRegistry,Principal,NoteRef,AssetRef,safe_node
from .memory import Conflict

READ={"get","rights","notes","read","search","graph","changes","assets","read_asset"}
WRITE={"write","delete","write_asset"}
ADMIN={"create","grant","revoke","members","audit"}
EXPORT={"export"}
OPS=READ|WRITE|ADMIN|EXPORT|{"list"}
class Credential(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True)
    subject:str
    digest:str=Field(pattern=r"^[a-f0-9]{64}$")
    spaces:list[str]|None
    capabilities:list[Literal["read","write","admin","export"]]
class Request(BaseModel):
    model_config=ConfigDict(extra="forbid")
    operation:str
    space_id:str|None=None
    path:str|None=None
    text:str|None=None
    section:str|None=None
    mode:str="create"
    expected:str|None=None
    since:int=Field(default=0,ge=0)
    query:str=""
    limit:int=Field(default=10,ge=1,le=100)
    member:str|None=None
    rights:list[str]=Field(default_factory=list)
    expected_revision:int|None=None
    kind:Literal["private","shared","project","system"]="private"
    title:str|None=None
    data_b64:str|None=None

def make_app(root,credentials):
    from fastapi import FastAPI,Request as HTTPRequest
    from fastapi.responses import JSONResponse
    from fastapi.exceptions import RequestValidationError
    import fastapi
    # Resolve the Request annotation under postponed annotations.
    globals()["HTTPRequest"]=HTTPRequest
    registry=SpaceRegistry(root)
    credentials=Path(credentials)
    app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    @app.exception_handler(RequestValidationError)
    async def invalid(request,exc):return JSONResponse({"error":"invalid request"},status_code=422)
    @app.get("/health")
    def health():return {"status":"ok","contract":"aidford.space.v1"}
    @app.middleware("http")
    async def boundary(request:HTTPRequest,call_next):
        if request.url.path=="/health" and request.method=="GET":return await call_next(request)
        if request.url.path!="/v1/spaces" or request.method!="POST":return JSONResponse({"error":"not found"},status_code=404)
        if request.headers.get("origin") or request.headers.get("sec-fetch-site"):
            return JSONResponse({"error":"use an authenticated application host"},status_code=403)
        try:
            size=int(request.headers.get("content-length","-1"))
            if not 0<=size<=90*1024*1024:return JSONResponse({"error":"request size"},status_code=413)
        except ValueError:return JSONResponse({"error":"invalid size"},status_code=400)
        auth=request.headers.get("authorization","")
        if not auth.startswith("Bearer ") or not 32<=len(auth[7:])<=256:
            return JSONResponse({"error":"unauthorized"},status_code=401)
        # Reload bindings on every request so revocation takes effect immediately.
        try:
            safe_node(credentials,True)
            bindings=[Credential.model_validate(x) for x in json.loads(credentials.read_text(encoding="utf8"))]
            digest=hashlib.sha256(auth[7:].encode()).hexdigest()
            found=[x for x in bindings if hmac.compare_digest(x.digest,digest)]
            if len(found)!=1:return JSONResponse({"error":"unauthorized"},status_code=401)
            request.state.credential=found[0]
        except (OSError,ValueError,PermissionError):return JSONResponse({"error":"authorization unavailable"},status_code=503)
        response=await call_next(request)
        response.headers["Cache-Control"]="no-store"
        return response
    @app.post("/v1/spaces")
    def execute(q:Request,request:HTTPRequest):
        c=request.state.credential
        try:
            principal=Principal(subject=c.subject)
            op=q.operation;sid=q.space_id
            if op not in OPS:raise ValueError("operation")
            cap="read" if op in READ|{"list"} else "write" if op in WRITE else "admin" if op in ADMIN else "export"
            if cap not in c.capabilities:raise PermissionError("capability")
            if op=="list":
                return [x.model_dump() for x in registry.list(principal) if c.spaces is None or x.id in c.spaces]
            if op=="create":
                if c.spaces is not None:raise PermissionError("scope")
                return registry.create(principal,q.kind,q.title).model_dump()
            if not sid or (c.spaces is not None and sid not in c.spaces):raise PermissionError("scope")
            if op=="get":return registry.get(principal,sid).model_dump()
            if op in {"rights","notes","graph","assets","export","members"}:return getattr(registry,op)(principal,sid)
            if op=="search":return registry.search(principal,sid,q.query,q.limit)
            if op in {"changes","audit"}:return getattr(registry,op)(principal,sid,q.since)
            if op=="grant":return registry.grant(principal,sid,q.member,q.rights,q.expected_revision).model_dump()
            if op=="revoke":return registry.revoke(principal,sid,q.member,q.expected_revision).model_dump()
            if op in {"read_asset","write_asset"}:
                ref=AssetRef(space_id=sid,path=q.path)
                if op=="read_asset":
                    a=registry.read_asset(principal,ref)
                    return {**a,"data":None,"data_b64":base64.b64encode(a["data"]).decode("ascii")}
                return registry.write_asset(principal,ref,base64.b64decode(q.data_b64 or "",validate=True),q.mode,q.expected)
            ref=NoteRef(space_id=sid,path=q.path)
            if op=="read":return registry.read(principal,ref,q.section)
            if op=="write":return registry.write(principal,ref,q.text,q.mode,q.expected)
            if op=="delete":return registry.delete(principal,ref,q.expected)
            raise ValueError("operation")
        except PermissionError:return JSONResponse({"error":"access denied"},status_code=403)
        except FileNotFoundError:return JSONResponse({"error":"not found"},status_code=404)
        except Conflict:return JSONResponse({"error":"version conflict"},status_code=409)
        except (ValueError,TypeError):return JSONResponse({"error":"invalid operation"},status_code=422)
        except Exception:
            # Avoid returning absolute paths, note contents or SQL details.
            return JSONResponse({"error":"operation failed"},status_code=500)
    return app

def main():
    import uvicorn
    p=argparse.ArgumentParser()
    p.add_argument("--root",required=True);p.add_argument("--credentials",required=True)
    p.add_argument("--port",type=int,default=18520)
    a=p.parse_args()
    uvicorn.run(make_app(a.root,a.credentials),host="127.0.0.1",port=a.port,proxy_headers=False,access_log=False)
if __name__=="__main__":main()
