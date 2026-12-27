import json
from types import SimpleNamespace
import pytest
pytest.importorskip("aidford_core", reason="owner and remote modes need the private Core package")
from aidford_mcp import canonical

def test_worker_uses_explicit_authority(tmp_path,monkeypatch):
    path=tmp_path/"authority.json"
    path.write_text(json.dumps({"projects":{"demo":{"repo":str(tmp_path)}}}),encoding="utf8")
    monkeypatch.setenv("AIDFORD_MEMORY_AUTHORITY",str(path))
    monkeypatch.delenv("LOCALAPPDATA",raising=False)
    class StopHere(Exception):pass
    def inspect_policy(actual,workspaces):
        assert actual==path
        assert workspaces["demo"].repo==str(tmp_path)
        raise StopHere()
    monkeypatch.setattr(canonical,"Authority",inspect_policy)
    with pytest.raises(StopHere):canonical.validate_worker_binding({},tmp_path)
