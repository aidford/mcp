"""Scoped attachment operations on the existing canonical Core vault.

Chat transfers are deliberately bounded. Large originals are handled by the file UI.
The server remains the authority for permissions, bytes and compare-and-swap.
"""
import base64
import hashlib
import json
import re

from aidford_core.contracts import relative
from aidford_core.memory import Conflict
from aidford_core.spaces import AssetRef, HIDDEN
from aidford_core.sync import managed_work_note

from .privacy import guard

FILE_LIMIT = 256 * 1024
PROTECTED = set(HIDDEN) | {"ключи", "ключница", "keychain", "credentials", "secrets", "секреты"}


def binding(authority, project, path):
    if not isinstance(path, str) or relative(path) != path:
        raise PermissionError("canonical relative file path required")
    if any(part.casefold() in PROTECTED or part.casefold().rsplit(".", 1)[0] in PROTECTED
           for part in path.split("/")):
        raise PermissionError("closed to AI: protected file path")
    bound = authority.binding(project)
    if project == "vault":
        if path.split("/", 1)[0].casefold() == "проекты":
            raise PermissionError("project files go through their project")
    else:
        authority._notes_scope(project)
        if not path.startswith(bound["path"] + "/"):
            raise PermissionError("outside canonical project")
    if path.lower().endswith((".md", ".base")) or managed_work_note(path):
        raise PermissionError("use the note, base or Work interface")
    return bound["space"]


def call(authority, body):
    r = authority.r
    url, credential = getattr(r, "url", None), getattr(r, "credential", None)
    if not (isinstance(url, str) and url.endswith("/v1/spaces") and isinstance(credential, str) and credential):
        # Local authority uses the very same storage methods, not a filesystem fallback.
        sid, op = body["space_id"], body["operation"]
        if op == "search":
            return {"results": [{"path": x["ref"]["path"], "kind": "asset"}
                    for x in r.assets(authority.p, sid) if body["query"].casefold() in x["ref"]["path"].casefold()]}
        ref = AssetRef(space_id=sid, path=body["path"])
        if op == "asset":
            a = r.read_asset(authority.p, ref)
            return {"path": ref.path, "bytes": len(a["data"]), "version": a["version"],
                    "data_b64": base64.b64encode(a["data"]).decode("ascii")}
        a = r.write_asset(authority.p, ref, base64.b64decode(body["data_b64"], validate=True),
                          body["mode"], body.get("expected"))
        return {"path": ref.path, "version": a["version"], "bytes": a["bytes"]}

    from urllib.error import HTTPError
    from urllib.request import Request, build_opener
    from aidford_core.remote import NoRedirect
    req = Request(url[:-len("spaces")] + "vault", json.dumps(body, ensure_ascii=False).encode(),
                  {"Content-Type": "application/json", "Authorization": "Bearer " + credential})
    try:
        with build_opener(NoRedirect()).open(req, timeout=20) as response:
            raw = response.read(24 * 1024 * 1024 + 1)
            if len(raw) > 24 * 1024 * 1024:
                raise ValueError("vault response too large")
            return json.loads(raw)
    except HTTPError as e:
        if e.code in (401, 403):
            raise PermissionError("Core denied file access") from None
        if e.code == 409:
            raise Conflict("file version conflict; read current version") from None
        if e.code == 404:
            raise FileNotFoundError("file or vault operation unavailable") from None
        if e.code == 422:
            raise ValueError("file format, operation or size unsupported by Core") from None
        raise ValueError("Core file request failed") from None


def search(authority, project, query):
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        raise ValueError("file name or path query required (1–500 characters)")
    sid = authority.binding(project)["space"]
    if project != "vault":
        authority._notes_scope(project)
    out = call(authority, {"operation": "search", "space_id": sid, "query": query, "limit": 100})
    rows = []
    for item in out.get("results", []):
        if not isinstance(item, dict) or item.get("kind") != "asset":
            continue
        path = item.get("path")
        try:
            binding(authority, project, path)
        except (PermissionError, ValueError, TypeError):
            continue
        rows.append({"path": path, "kind": "asset"})
        if len(rows) >= 50:
            break
    return rows


def read(authority, project, path, include_data=False, include_text=False):
    if include_data and include_text:
        raise ValueError("choose original bytes or UTF-8 text")
    sid = binding(authority, project, path)
    a = call(authority, {"operation": "asset", "space_id": sid, "path": path})
    data = base64.b64decode(a["data_b64"], validate=True)
    sha = hashlib.sha256(data).hexdigest()
    if a.get("path") != path or a.get("bytes") != len(data) or a.get("version") != sha:
        raise ValueError("Core attachment integrity mismatch")
    result = {"path": path, "bytes": len(data), "version": sha}
    if include_data or include_text:
        if len(data) > FILE_LIMIT:
            raise ValueError("file exceeds chat transfer limit; download the original in My Data")
        if include_text:
            try:
                result["text"] = data.decode("utf-8")
            except UnicodeError:
                raise ValueError("file is not UTF-8; request original bytes") from None
        else:
            result["data_b64"] = base64.b64encode(data).decode("ascii")
    return result


def write(authority, project, path, data_b64, mode, expected=None):
    sid = binding(authority, project, path)
    if mode not in ("create", "replace") or (mode == "replace" and not re.fullmatch("[a-f0-9]{64}", expected or "")):
        raise ValueError("create or replace with the version read is required")
    if not isinstance(data_b64, str) or len(data_b64) > 4 * ((FILE_LIMIT + 2) // 3):
        raise ValueError("bounded base64 file required")
    data = base64.b64decode(data_b64, validate=True)
    if len(data) > FILE_LIMIT:
        raise ValueError("file exceeds chat transfer limit; upload the original in My Data")
    guard(path)
    try:
        plain = data.decode("utf-8")
    except UnicodeError:
        plain = None
    if plain is not None:
        guard(plain)
    body = {"operation": "write_asset", "space_id": sid, "path": path, "mode": mode, "data_b64": data_b64}
    if mode == "replace":
        body["expected"] = expected
    result = call(authority, body)
    sha = hashlib.sha256(data).hexdigest()
    if result.get("path") != path or result.get("version") != sha or result.get("bytes") != len(data):
        raise ValueError("unconfirmed attachment write; read current version before retrying")
    return {"path": path, "bytes": len(data), "version": sha}
