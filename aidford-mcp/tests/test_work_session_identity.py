from types import SimpleNamespace
import pytest
from aidford_mcp.canonical_tools import actor

def test_host_identity_not_caller_label():
    def profile(project,who):
        if who!="approved-one" or project!="demo":raise PermissionError("not approved")
    a=SimpleNamespace(remote=True,tracker=profile)
    g=SimpleNamespace(trusted=True,session=SimpleNamespace(id="approved-one"),authority=a,
                      explicit_session=True,workspace=lambda p: p)
    assert actor(g,"demo")== "approved-one"
    assert actor(g,"demo","approved-one")== "approved-one"
    with pytest.raises(PermissionError):actor(g,"demo","approved-two")
    with pytest.raises(PermissionError):actor(g,"other")
    g.explicit_session=False
    with pytest.raises(PermissionError):actor(g,"demo")
    g.explicit_session=True
    g.session.id="unapproved"
    with pytest.raises(PermissionError):actor(g,"demo")
    g.session.id="approved-one";g.trusted=False
    with pytest.raises(PermissionError):actor(g,"demo")

def test_shared_tunnel_cannot_impersonate_chat():
    g=SimpleNamespace(trusted=True,session=SimpleNamespace(id="shared-transport"),
                      authority=SimpleNamespace(remote=True,tracker=lambda *a:None),
                      explicit_session=False,workspace=lambda p:p)
    with pytest.raises(PermissionError):actor(g,"demo","approved-chat")
    with pytest.raises(PermissionError):actor(g,"demo")
