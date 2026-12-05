import importlib.util
from pathlib import Path
import unittest

p = Path(__file__).resolve().parents[1] / "tunnel_guard.py"
spec = importlib.util.spec_from_file_location("tunnel_guard", p)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "control_plane": {"tunnel_id": "tunnel_abcdef"},
            "mcp": {"server_urls": ["http://127.0.0.1:18591/mcp"]},
        }
        self.policy = {
            "schema": 1,
            "host": "icg-micro-2",
            "reserved_fingerprints": [guard.fingerprint("tunnel_111111")],
            "approved_fingerprint": guard.fingerprint("tunnel_abcdef"),
        }

    def verify(self, host="icg-micro-2", env=None):
        return guard.check(self.config, self.policy, host, env or {})

    def test_approved_distinct(self):
        self.assertEqual(self.verify(), self.policy["approved_fingerprint"])

    def test_same_as_laptop_even_when_approved(self):
        self.policy["reserved_fingerprints"] = [self.policy["approved_fingerprint"]]
        with self.assertRaises(guard.GuardError):
            self.verify()

    def test_no_approval(self):
        self.policy["approved_fingerprint"] = None
        with self.assertRaises(guard.GuardError):
            self.verify()

    def test_wrong_host(self):
        with self.assertRaises(guard.GuardError):
            self.verify("librebook")

    def test_override(self):
        with self.assertRaises(guard.GuardError):
            self.verify(env={"CONTROL_PLANE_TUNNEL_ID": "tunnel_111111"})

    def test_wrong_target(self):
        self.config["mcp"]["server_urls"] = ["http://localhost:1234/mcp"]
        with self.assertRaises(guard.GuardError):
            self.verify()

    def test_duplicate_yaml(self):
        with self.assertRaises(guard.GuardError):
            guard.yaml.load("control_plane: {tunnel_id: tunnel_1, tunnel_id: tunnel_2}", Loader=guard.StrictLoader)

    def test_missing_reserved_list(self):
        self.policy["reserved_fingerprints"] = []
        with self.assertRaises(guard.GuardError):
            self.verify()


if __name__ == "__main__":
    unittest.main()
