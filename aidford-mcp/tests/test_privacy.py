"""What notes and cards must not hold (MCP-109). Needs no Core: CI runs it with the authorization tests."""
import pytest
from aidford_mcp import privacy

BAD = {
    "call me at +1 202 555 0143": "phone number",
    "mail owner@mailbox.test": "e-mail address",
    "point 12.34567, 45.67891": "coordinates",
    "https://maps.google.com/maps?q=12.3,45.6": "map link",
    "meet at CFGH2345+QR": "plus code",
    "key ghp_" + "a" * 30: "key or token",
    "Authorization: Bearer " + "b" * 30: "key or token",
    "password = not-a-real-one": "key or token",
}


@pytest.mark.parametrize("text,kind", BAD.items())
def test_finds_each_kind(text, kind):
    assert (1, kind) in privacy.find(text)
    with pytest.raises(PermissionError, match="Not written"):
        privacy.guard("clean", text)


def test_ordinary_text_passes():
    clean = ("version 1.2345, 0.98 and 0.9821, 0.9433; 2345+67; user@example.com; git@github.com; "
             "logo@2x.png; ticket 2026-12-07 10:30")
    assert privacy.find(clean) == []
    privacy.guard(clean, None, 42)


def test_refusal_names_line_and_kind_never_the_value():
    with pytest.raises(PermissionError) as refused:
        privacy.guard("first\nmail owner@mailbox.test")
    assert "line 2: e-mail address" in str(refused.value) and "mailbox" not in str(refused.value)


def test_strings_walks_card_data():
    data = {"title": "x", "items": ["y", {"text": "z", "n": 1}], "flag": True}
    assert sorted(privacy.strings(data)) == ["x", "y", "z"]
