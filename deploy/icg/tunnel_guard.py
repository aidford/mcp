#!/usr/bin/env python3
"""Fail closed unless this host owns a distinct, explicitly approved tunnel."""
import argparse
import hashlib
import json
import os
import re
import socket
import stat
from pathlib import Path

import yaml


class GuardError(ValueError):
    pass


class StrictLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node):
    loader.flatten_mapping(node)
    out = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if not isinstance(key, str) or key in out:
            raise GuardError("duplicate or invalid YAML key")
        out[key] = loader.construct_object(value_node, deep=True)
    return out


StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping
)


def fingerprint(value):
    if not isinstance(value, str) or not re.fullmatch(r"tunnel_[0-9a-fA-F]+", value):
        raise GuardError("invalid tunnel identity")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def secure_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise GuardError("configuration must be a root-owned non-writable file")
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = None
            content = f.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            raise GuardError("configuration too large")
        return content
    finally:
        if fd is not None:
            os.close(fd)


def check(config, policy, hostname, env):
    if not isinstance(policy, dict) or set(policy) != {
        "schema", "host", "reserved_fingerprints", "approved_fingerprint"
    } or policy["schema"] != 1 or policy["host"] != hostname:
        raise GuardError("owner policy missing or bound to another host")
    reserved = policy["reserved_fingerprints"]
    if not isinstance(reserved, list) or not reserved or len(set(reserved)) != len(reserved):
        raise GuardError("explicit reserved tunnel identities required")
    if any(not isinstance(x, str) or not re.fullmatch(r"[0-9a-f]{64}", x) for x in reserved):
        raise GuardError("invalid reserved tunnel fingerprint")
    if not isinstance(config, dict) or not isinstance(config.get("control_plane"), dict):
        raise GuardError("invalid tunnel configuration")
    tunnel_id = config["control_plane"].get("tunnel_id")
    actual = fingerprint(tunnel_id)
    override = env.get("CONTROL_PLANE_TUNNEL_ID")
    if override and override != tunnel_id:
        raise GuardError("environment tunnel override denied")
    if actual in reserved:
        raise GuardError("tunnel reserved for another host")
    if policy["approved_fingerprint"] != actual:
        raise GuardError("separate server tunnel has not been approved")
    if not isinstance(config.get("mcp"), dict) or config["mcp"].get("server_urls") != [
        "http://127.0.0.1:18591/mcp"
    ]:
        raise GuardError("unexpected MCP target")
    return actual


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = yaml.load(secure_read(args.config), Loader=StrictLoader)
        policy = json.loads(secure_read(args.policy))
        check(config, policy, socket.gethostname(), os.environ)
    except (GuardError, OSError, ValueError, TypeError, yaml.YAMLError):
        # Never print the configuration, credential or tunnel ID.
        print("MCP tunnel denied: owner-approved distinct host identity required")
        return 1
    print("MCP tunnel ownership verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
