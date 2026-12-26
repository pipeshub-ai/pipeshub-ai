"""Both endpoint classifiers, and the client that dials the endpoint, on thousands of generated URLs.

The golden rows in ``contracts/ai-mode/locality-cases.json`` pin the cases someone thought of; this corpus mixes hosts
in every spelling the URL parsers accept (legacy IPv4 forms, mapped and embedded IPv6, zones, metadata names), user
info, ports, schemes and paths. Two properties must hold for every input:

- Python and Node give the same verdict, so the browser, Node and Python never disagree on whether a model is local.
- An input either classifier calls local is dialled, by httpx, at a host that is itself local, or httpx refuses the
  URL and nothing is dialled. A public or metadata host never passes as local through a parser difference.
"""

from __future__ import annotations

import ipaddress
import json
import os
import random
import subprocess

import httpx
import pytest

from app.ai_mode.locality import endpoint_is_local
from tests.unit.contracts_harness.support import NODE_APP, node_available

LOCALITY_CLI = NODE_APP / "tests" / "support" / "ai_mode" / "locality-cli.ts"
SEEDS = (1796329839, 20261203)
SIZE = 6000

_V4 = ["127.0.0.1", "10.1.2.3", "172.16.0.9", "172.31.255.255", "192.168.1.1", "100.64.0.1", "100.127.255.255",
       "100.100.100.200", "169.254.169.254", "0.0.0.0", "255.255.255.255", "8.8.8.8", "1.1.1.1", "172.32.0.1",
       "100.128.0.1", "224.0.0.1", "192.0.2.1", "198.18.0.1", "127.255.255.254", "168.63.129.16"]
_NAMES = ["localhost", "llm", "ollama", "metadata", "instance-data", "metadata.google.internal",
          "instance-data.ec2.internal", "instance-data.us-east-1.compute.internal", "host.docker.internal",
          "foo.internal", "foo.local", "foo.lan", "foo.home.arpa", "foo.localhost", "api.openai.com", "evil.com",
          "foo.internal.evil.com", "local", "internal", "lan", "ai", "com", "xn--bcher-kva", "foo_bar", "foo-bar.local",
          "kubernetes", "a.b.c.local", "METADATA", "Metadata.Google.Internal", "localhost.", "foo.local.", "metadata.",
          "x.metadata.google.internal", "instance-data-x.local", "metadata-x.internal"]
_V6 = ["[::1]", "[fc00::1]", "[fd12:3456::1]", "[fe80::1]", "[fd00:ec2::254]", "[2001:4860:4860::8888]", "[::]",
       "[ff02::1]", "[2001::1]", "[64:ff9b:1::1]", "[::ffff:127.0.0.1]", "[0:0:0:0:0:ffff:7f00:1]", "[::1%25eth0]",
       "[FC00::1]", "[fd00:ec2::254%25eth0]", "[fd00:ec2::254%eth0]", "[fe80::1%25eth0]"]
_WEIRD = ["", ".", "..local", "foo..local", ".local", ".internal", "foo.local..", "%6c%6f%63%61%6c%68%6f%73%74",
          "127%2E0%2E0%2E1", "evil%2Ecom.local", "locаlhost", "LOCALHOST", "127.1", "127.0.1", "0x7f.1",
          "0177.0.0.1", "2130706433", "4294967296", "1.2.3.4.5", "999.1.1.1", "127.0.0.1.nip.io", "foo.local:abc",
          "a@b", ".metadata.google.internal"]
_SCHEMES = ["http://", "https://", "", "HTTP://", "ftp://", "//", "http:/", "http:\\\\", "http:///"]
_USERINFO = ["", "user@", "u:p@", "evil.com@", "127.0.0.1@", "a@b@", "u%40x@"]
_PORTS = ["", ":8080", ":0", ":65535", ":99999", ":", ":-1", ":abc"]
_PATHS = ["", "/", "/v1", "/v1/chat?x=1", "#@evil.com", "?@evil.com", "/@evil.com", "\\@evil.com", ";@evil.com"]


def _v4_forms(address: str) -> list[str]:
    value = int(ipaddress.IPv4Address(address))
    octets = [int(o) for o in address.split(".")]
    return [address, str(value), hex(value), "0" + oct(value)[2:], ".".join(f"0x{o:x}" for o in octets),
            ".".join(f"0{o:o}" for o in octets), f"{octets[0]}.{octets[1]}.{(octets[2] << 8) | octets[3]}",
            f"{octets[0]}.{(octets[1] << 16) | (octets[2] << 8) | octets[3]}", address + "."]


def _v6_forms(address: str) -> list[str]:
    value = int(ipaddress.IPv4Address(address))
    return [f"[::ffff:{address}]", f"[::ffff:{value >> 16:x}:{value & 0xFFFF:x}]", f"[64:ff9b::{address}]",
            f"[2002:{value >> 16:x}:{value & 0xFFFF:x}::1]", f"[::{address}]"]


def corpus(seed: int, size: int = SIZE) -> list[str]:
    hosts = _NAMES + _V6 + _WEIRD
    for address in _V4:
        hosts += _v4_forms(address) + _v6_forms(address)
    rnd = random.Random(seed)
    out = {f"http://{host}/v1" for host in hosts}
    while len(out) < size:
        out.add(rnd.choice(_SCHEMES) + rnd.choice(_USERINFO) + rnd.choice(hosts) + rnd.choice(_PORTS)
                + rnd.choice(_PATHS))
    return sorted(out)


def _node_verdicts(inputs: list[str]) -> list[bool]:
    missing = node_available()
    if missing is not None:
        if os.environ.get("PXH_REQUIRE_NODE") == "1":
            pytest.fail(f"PXH_REQUIRE_NODE=1 but {missing}")
        pytest.skip(missing)
    env = {**os.environ, "TS_NODE_PROJECT": str(NODE_APP / "tsconfig.test.json"), "TS_NODE_TRANSPILE_ONLY": "true"}
    proc = subprocess.run(
        ["node", "-r", "ts-node/register", str(LOCALITY_CLI)],
        input=json.dumps(inputs), capture_output=True, text=True, cwd=NODE_APP, env=env, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    verdicts = json.loads(proc.stdout)
    assert len(verdicts) == len(inputs)
    return verdicts


def _dialled_host(url: str) -> str | None:
    """The host httpx connects to for ``url``, IDNA-encoded; None when httpx refuses the URL."""
    try:
        host = httpx.URL(url if "://" in url else f"http://{url}").host
    except (httpx.InvalidURL, ValueError, TypeError):
        return None
    return host.encode("idna").decode() if not host.isascii() else host


@pytest.mark.parametrize("seed", SEEDS)
def test_whatever_either_side_calls_local_is_dialled_at_a_local_host(seed: int) -> None:
    leaks = []
    for url in corpus(seed):
        if not endpoint_is_local(url):
            continue
        host = _dialled_host(url)
        if host is not None and not endpoint_is_local(f"http://[{host}]" if ":" in host else f"http://{host}"):
            leaks.append((url, host))
    assert leaks == []


@pytest.mark.timeout(180)
@pytest.mark.parametrize("seed", SEEDS)
def test_python_and_node_agree_on_every_input(seed: int) -> None:
    inputs = corpus(seed)
    python = [endpoint_is_local(url) for url in inputs]
    node = _node_verdicts(inputs)
    disagree = [(url, p, n) for url, p, n in zip(inputs, python, node, strict=True) if p != n]
    assert disagree == [], f"{len(disagree)} of {len(inputs)} differ, first: {disagree[:10]}"
    assert sum(python) > 100, "the corpus no longer reaches the local cases"
