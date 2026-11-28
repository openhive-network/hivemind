#!/usr/bin/env python3
"""Copy a HAF image into hivemind's registry, unchanged, under a tag its policy keeps.

    GITLAB_TOKEN=... copy_haf_image.py SOURCE_REPO DIGEST TARGET_REPO TAG

e.g. `copy_haf_image.py hive/haf/testnet sha256:b4e2… hive/hivemind/haf-testnet
v-haf-bd170b60`. hive/haf's container expiration policy deletes commit tags after
about a week, so the HAF test stack, the shared hivemind and the mainnet shape pin
these copies (see .aidev/README.md, "The HAF test stack" and "The mainnet shape").

The copy is made inside registry.gitlab.syncad.com: every blob is cross-repository
mounted from SOURCE_REPO (no layer is downloaded), and each manifest, an index's
children first, is put back byte for byte, so the copy has the source's digest.
The token needs push access to TARGET_REPO's project; GITLAB_USER names its user
(any name works for a personal access token).

Exits non-zero with the registry's answer when a request fails, or when the
registry stores a manifest under another digest than the source's.
"""

import base64
import json
import os
import sys
import urllib.error
import urllib.request
from email.message import Message

_REGISTRY = "https://registry.gitlab.syncad.com"
_AUTH = "https://gitlab.syncad.com/jwt/auth"
_KEEP_TAG = "v-"
_MANIFEST_TYPES = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


class CopyError(Exception):
    pass


def _token(source: str, target: str) -> str:
    user = os.environ.get("GITLAB_USER", "aidev")
    credential = base64.b64encode(f"{user}:{os.environ['GITLAB_TOKEN']}".encode()).decode()
    url = f"{_AUTH}?service=container_registry&scope=repository:{source}:pull&scope=repository:{target}:push,pull"
    request = urllib.request.Request(url, headers={"Authorization": f"Basic {credential}"})
    with urllib.request.urlopen(request) as response:
        token: str = json.load(response)["token"]
        return token


def _call(
    method: str, path: str, token: str, data: bytes | None = None, headers: dict[str, str] | None = None
) -> tuple[int, Message, bytes]:
    request = urllib.request.Request(
        f"{_REGISTRY}/v2/{path}",
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {token}", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def _expect(status: int, wanted: int, what: str, body: bytes) -> None:
    if status != wanted:
        raise CopyError(f"{what}: HTTP {status}: {body[:300].decode(errors='replace')}")


def _copy(source: str, target: str, reference: str, token: str, tag: str | None = None) -> str:
    status, headers, body = _call("GET", f"{source}/manifests/{reference}", token, headers={"Accept": _MANIFEST_TYPES})
    _expect(status, 200, f"get {source}@{reference}", body)
    digest = str(headers["Docker-Content-Digest"])
    manifest = json.loads(body)
    if "manifests" in manifest:
        for child in manifest["manifests"]:
            _copy(source, target, child["digest"], token)
    else:
        for blob in [manifest["config"], *manifest["layers"]]:
            if _call("HEAD", f"{target}/blobs/{blob['digest']}", token)[0] == 200:
                continue
            status, _, answer = _call(
                "POST", f"{target}/blobs/uploads/?mount={blob['digest']}&from={source}", token, data=b""
            )
            _expect(status, 201, f"mount {blob['digest']} from {source}", answer)
    for name in [digest, *([tag] if tag else [])]:
        status, put_headers, answer = _call(
            "PUT", f"{target}/manifests/{name}", token, data=body, headers={"Content-Type": headers["Content-Type"]}
        )
        _expect(status, 201, f"put {target}:{name}", answer)
        if put_headers["Docker-Content-Digest"] != digest:
            raise CopyError(f"{target}:{name} stored as {put_headers['Docker-Content-Digest']}, not {digest}")
    return digest


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    source, digest, target, tag = argv
    if not digest.startswith("sha256:"):
        print(f"DIGEST must be sha256:<hex>, got {digest!r}", file=sys.stderr)
        return 2
    if not tag.startswith(_KEEP_TAG):
        print(f"TAG must start with {_KEEP_TAG!r} for hive/hivemind's policy to keep it, got {tag!r}", file=sys.stderr)
        return 2
    try:
        copied = _copy(source, target, digest, _token(source, target), tag)
    except (CopyError, urllib.error.URLError) as error:
        print(error, file=sys.stderr)
        return 1
    print(f"registry.gitlab.syncad.com/{target}:{tag}@{copied}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
