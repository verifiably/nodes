#!/usr/bin/env python3
"""Hash-verified PyPI pre/post-upload check for the release workflow.

pre:  every file PyPI already has for this version must be one of ours with a
      matching SHA-256 (an absent project/version is the expected empty set on
      first publish). Unexpected filenames or digest mismatches fail closed.
      pre mode never polls.
post: additionally, every local distribution must be present on PyPI. Because
      PyPI's JSON API can lag behind upload completion, post mode polls with a
      bounded deadline while files are absent, failing closed immediately on
      unexpected files, digest mismatches, or fetch errors, and failing if
      files remain absent when the deadline expires.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import hashlib
import json
import math
import os
import sys
import time
from typing import NoReturn
import urllib.error
import urllib.request

DEFAULT_POST_TIMEOUT_S = 180.0
DEFAULT_POLL_INTERVAL_S = 5.0
DEFAULT_HTTP_TIMEOUT_S = 30.0


def fail(msg: str) -> NoReturn:
    print(f"FAIL: {msg}")
    sys.exit(1)


def local_files(dist: str, *, require_attestations: bool) -> dict[str, str]:
    with os.scandir(dist) as iterator:
        entries = sorted(iterator, key=lambda entry: entry.name)
    non_regular = [entry.name for entry in entries if not entry.is_file(follow_symlinks=False)]
    if non_regular:
        fail(f"non-regular entries in distribution directory: {non_regular}")

    names = [entry.name for entry in entries]
    wheels = [name for name in names if name.endswith(".whl")]
    sdists = [name for name in names if name.endswith(".tar.gz")]
    if len(wheels) != 1 or len(sdists) != 1:
        fail(f"expected exactly 1 wheel and 1 sdist, found wheels={wheels}, sdists={sdists}")

    distributions = wheels + sdists
    expected_attestations = {f"{name}.publish.attestation" for name in distributions}
    present_attestations = {name for name in names if name.endswith(".publish.attestation")}
    unexpected = sorted(set(names) - set(distributions) - expected_attestations)
    if unexpected:
        fail(f"unexpected files in distribution directory: {unexpected}")
    if require_attestations:
        missing = sorted(expected_attestations - present_attestations)
        if missing:
            fail(f"missing distribution attestations: {missing}")

    out: dict[str, str] = {}
    for name in distributions:
        with open(os.path.join(dist, name), "rb") as fh:
            out[name] = hashlib.sha256(fh.read()).hexdigest()
    return out


def remote_files(project: str, version: str) -> dict[str, str]:
    url = f"https://pypi.org/pypi/{project}/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=DEFAULT_HTTP_TIMEOUT_S) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {}
        raise
    return {u["filename"]: u["digests"]["sha256"] for u in data["urls"]}


def _check_present_files(
    project: str,
    version: str,
    local: dict[str, str],
    remote: dict[str, str],
) -> None:
    unexpected = sorted(set(remote) - set(local))
    if unexpected:
        fail(f"PyPI has files for {project} {version} that are not ours: {unexpected}")
    mismatched = sorted(n for n in remote if remote[n] != local[n])
    if mismatched:
        fail(f"SHA-256 mismatch against PyPI for: {mismatched}")


def check_upload(
    mode: str,
    project: str,
    version: str,
    dist: str,
    *,
    fetch: Callable[[str, str], dict[str, str]] = remote_files,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = DEFAULT_POST_TIMEOUT_S,
    poll_interval: float = DEFAULT_POLL_INTERVAL_S,
) -> None:
    if mode not in {"pre", "post"}:
        fail(f"invalid mode: {mode}")
    if not math.isfinite(timeout) or timeout < 0:
        fail(f"timeout must be finite and non-negative, got {timeout}")
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        fail(f"poll interval must be finite and positive, got {poll_interval}")

    local = local_files(dist, require_attestations=mode == "post")
    if mode == "pre":
        remote = fetch(project, version)
        _check_present_files(project, version, local, remote)
    else:
        start = clock()
        deadline = start + timeout
        while True:
            remote = fetch(project, version)
            _check_present_files(project, version, local, remote)
            absent = sorted(set(local) - set(remote))
            if not absent:
                break
            now = clock()
            remaining = deadline - now
            if remaining <= 0:
                elapsed = max(0.0, now - start)
                fail(
                    f"files still missing on PyPI after upload: {absent} "
                    f"(timed out after {elapsed:.1f}s)"
                )
            sleep(min(poll_interval, remaining))

    print(f"pypi {mode}-check ok: {len(remote)}/{len(local)} files present and matching")


def main(
    argv: list[str] | None = None,
    *,
    fetch: Callable[[str, str], dict[str, str]] = remote_files,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["pre", "post"])
    parser.add_argument("--project", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--dist", required=True)
    parser.add_argument("--timeout", type=float, default=DEFAULT_POST_TIMEOUT_S)
    parser.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL_S)
    args = parser.parse_args(argv)

    check_upload(
        args.mode,
        args.project,
        args.version,
        args.dist,
        fetch=fetch,
        clock=clock,
        sleep=sleep,
        timeout=args.timeout,
        poll_interval=args.poll_interval,
    )


if __name__ == "__main__":
    main()
