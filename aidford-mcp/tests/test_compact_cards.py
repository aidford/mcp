from types import SimpleNamespace
from aidford_mcp.gateway import Gateway

def test_card_paging_preserves_identity_and_omits_history():
    cards=[{"path":f"project/tasks/{i}.md","title":f"Card {i}","version":str(i),
            "properties":{"id":str(i),"status":"working","priority":"high",
                          "workflow":{"transitions":["large"]*1000},"events":["large"]*1000}}
           for i in range(21)]
    g=object.__new__(Gateway)
    g.default="Demo"
    g.workspaces={"Demo":SimpleNamespace(project="Demo")}
    g.authority=SimpleNamespace(tasks=lambda project:cards)
    first=g.cards("Demo",0,10)
    second=g.cards("Demo",first["next_offset"],10)
    last=g.cards("Demo",second["next_offset"],10)
    assert first["total_cards"]==21 and first["status_counts"]=={"working":21}
    assert first["more"] and second["more"] and not last["more"]
    combined=first["cards"]+second["cards"]+last["cards"]
    assert [c["path"] for c in combined]==[c["path"] for c in cards]
    assert [c["version"] for c in combined]==[c["version"] for c in cards]
    assert all("workflow" not in c["properties"] and "events" not in c["properties"] for c in combined)
    assert g.cards("Demo",0,1,True)["cards"]==cards[:1]
