from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/scripts/pypi_upload_check.py"
WHEEL = "verifiably_nodes-0.3.0-py3-none-any.whl"
SDIST = "verifiably_nodes-0.3.0.tar.gz"
WHEEL_BYTES = b"wheel"
SDIST_BYTES = b"sdist"
WHEEL_SHA = hashlib.sha256(WHEEL_BYTES).hexdigest()
SDIST_SHA = hashlib.sha256(SDIST_BYTES).hexdigest()


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pypi_upload_check", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHECK = _load_script()


def _write_distributions(dist: Path, *, signed: bool = False) -> None:
    dist.mkdir()
    (dist / WHEEL).write_bytes(WHEEL_BYTES)
    (dist / SDIST).write_bytes(SDIST_BYTES)
    if signed:
        (dist / f"{WHEEL}.publish.attestation").write_text("wheel attestation")
        (dist / f"{SDIST}.publish.attestation").write_text("sdist attestation")


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_local_files_accepts_unsigned_precheck_directory(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist)

    files = CHECK.local_files(str(dist), require_attestations=False)

    assert set(files) == {WHEEL, SDIST}


def test_local_files_accepts_matching_signed_postcheck_directory(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist)
    (dist / f"{WHEEL}.publish.attestation").write_text("wheel attestation")
    (dist / f"{SDIST}.publish.attestation").write_text("sdist attestation")

    files = CHECK.local_files(str(dist), require_attestations=True)

    assert set(files) == {WHEEL, SDIST}


def test_local_files_rejects_attestation_directories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist)
    (dist / f"{WHEEL}.publish.attestation").mkdir()
    (dist / f"{SDIST}.publish.attestation").mkdir()

    with pytest.raises(SystemExit, match="1"):
        CHECK.local_files(str(dist), require_attestations=True)

    assert capsys.readouterr().out == (
        "FAIL: non-regular entries in distribution directory: "
        f"['{WHEEL}.publish.attestation', '{SDIST}.publish.attestation']\n"
    )


def test_local_files_requires_both_postcheck_attestations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist)
    (dist / f"{WHEEL}.publish.attestation").write_text("wheel attestation")

    with pytest.raises(SystemExit, match="1"):
        CHECK.local_files(str(dist), require_attestations=True)

    assert capsys.readouterr().out == (
        f"FAIL: missing distribution attestations: "
        f"['{SDIST}.publish.attestation']\n"
    )


@pytest.mark.parametrize(
    "extra_name",
    ["notes.txt", "other.whl.publish.attestation"],
)
def test_local_files_rejects_unrelated_entries(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra_name: str,
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist)
    (dist / extra_name).write_text("unexpected")

    with pytest.raises(SystemExit, match="1"):
        CHECK.local_files(str(dist), require_attestations=False)

    assert capsys.readouterr().out == (
        f"FAIL: unexpected files in distribution directory: ['{extra_name}']\n"
    )


def test_post_mode_succeeds_immediately_without_sleeping_when_all_files_present(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    calls: list[tuple[str, str]] = []

    def fetch(project: str, version: str) -> dict[str, str]:
        calls.append((project, version))
        return {WHEEL: WHEEL_SHA, SDIST: SDIST_SHA}

    CHECK.check_upload(
        "post",
        "verifiably-nodes",
        "0.3.0",
        str(dist),
        fetch=fetch,
        clock=clock,
        sleep=clock.sleep,
        timeout=180.0,
        poll_interval=5.0,
    )

    assert calls == [("verifiably-nodes", "0.3.0")]
    assert clock.sleeps == []
    assert capsys.readouterr().out == "pypi post-check ok: 2/2 files present and matching\n"


def test_post_mode_polls_until_all_local_files_appear(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    responses = [
        {},
        {WHEEL: WHEEL_SHA},
        {WHEEL: WHEEL_SHA, SDIST: SDIST_SHA},
    ]
    calls: list[tuple[str, str]] = []

    def fetch(project: str, version: str) -> dict[str, str]:
        calls.append((project, version))
        return responses[len(calls) - 1]

    CHECK.check_upload(
        "post",
        "verifiably-nodes",
        "0.3.0",
        str(dist),
        fetch=fetch,
        clock=clock,
        sleep=clock.sleep,
        timeout=180.0,
        poll_interval=5.0,
    )

    assert len(calls) == 3
    assert clock.sleeps == [5.0, 5.0]
    assert capsys.readouterr().out == "pypi post-check ok: 2/2 files present and matching\n"


def test_post_mode_fails_when_deadline_expires_with_missing_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {WHEEL: WHEEL_SHA}

    with pytest.raises(SystemExit, match="1"):
        CHECK.check_upload(
            "post",
            "verifiably-nodes",
            "0.3.0",
            str(dist),
            fetch=fetch,
            clock=clock,
            sleep=clock.sleep,
            timeout=12.0,
            poll_interval=5.0,
        )

    assert calls == 4
    assert clock.sleeps == [5.0, 5.0, 2.0]
    assert capsys.readouterr().out == (
        f"FAIL: files still missing on PyPI after upload: ['{SDIST}'] (timed out after 12.0s)\n"
    )


def test_post_mode_succeeds_on_final_check_at_deadline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    responses = [
        {},
        {},
        {WHEEL: WHEEL_SHA},
        {WHEEL: WHEEL_SHA, SDIST: SDIST_SHA},
    ]
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return responses[calls - 1]

    CHECK.check_upload(
        "post",
        "verifiably-nodes",
        "0.3.0",
        str(dist),
        fetch=fetch,
        clock=clock,
        sleep=clock.sleep,
        timeout=12.0,
        poll_interval=5.0,
    )

    assert calls == 4
    assert clock.sleeps == [5.0, 5.0, 2.0]
    assert capsys.readouterr().out == "pypi post-check ok: 2/2 files present and matching\n"


def test_post_mode_fails_immediately_on_unexpected_file_without_polling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    responses = [
        {},
        {"other-0.3.0.tar.gz": "deadbeef"},
    ]
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return responses[calls - 1]

    with pytest.raises(SystemExit, match="1"):
        CHECK.check_upload(
            "post",
            "verifiably-nodes",
            "0.3.0",
            str(dist),
            fetch=fetch,
            clock=clock,
            sleep=clock.sleep,
            timeout=180.0,
            poll_interval=5.0,
        )

    assert calls == 2
    assert clock.sleeps == [5.0]
    assert capsys.readouterr().out == (
        "FAIL: PyPI has files for verifiably-nodes 0.3.0 that are not ours: ['other-0.3.0.tar.gz']\n"
    )


def test_post_mode_fails_immediately_on_digest_mismatch_without_polling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {WHEEL: "0" * 64}

    with pytest.raises(SystemExit, match="1"):
        CHECK.check_upload(
            "post",
            "verifiably-nodes",
            "0.3.0",
            str(dist),
            fetch=fetch,
            clock=clock,
            sleep=clock.sleep,
            timeout=180.0,
            poll_interval=5.0,
        )

    assert calls == 1
    assert clock.sleeps == []
    assert capsys.readouterr().out == f"FAIL: SHA-256 mismatch against PyPI for: ['{WHEEL}']\n"


def test_post_mode_propagates_fetch_error_without_polling(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        raise RuntimeError("503 Service Unavailable")

    with pytest.raises(RuntimeError, match="503 Service Unavailable"):
        CHECK.check_upload(
            "post",
            "verifiably-nodes",
            "0.3.0",
            str(dist),
            fetch=fetch,
            clock=clock,
            sleep=clock.sleep,
            timeout=180.0,
            poll_interval=5.0,
        )

    assert calls == 1
    assert clock.sleeps == []


def test_pre_mode_does_not_poll_when_version_is_absent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=False)
    clock = _FakeClock()
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {}

    CHECK.check_upload(
        "pre",
        "verifiably-nodes",
        "0.3.0",
        str(dist),
        fetch=fetch,
        clock=clock,
        sleep=clock.sleep,
        timeout=180.0,
        poll_interval=5.0,
    )

    assert calls == 1
    assert clock.sleeps == []
    assert capsys.readouterr().out == "pypi pre-check ok: 0/2 files present and matching\n"


@pytest.mark.parametrize(
    ("remote", "expected_out"),
    [
        (
            {"other-0.3.0.tar.gz": "deadbeef"},
            "FAIL: PyPI has files for verifiably-nodes 0.3.0 that are not ours: ['other-0.3.0.tar.gz']\n",
        ),
        (
            {WHEEL: "0" * 64},
            f"FAIL: SHA-256 mismatch against PyPI for: ['{WHEEL}']\n",
        ),
    ],
)
def test_pre_mode_fails_closed_without_polling(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    remote: dict[str, str],
    expected_out: str,
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=False)
    clock = _FakeClock()
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return remote

    with pytest.raises(SystemExit, match="1"):
        CHECK.check_upload(
            "pre",
            "verifiably-nodes",
            "0.3.0",
            str(dist),
            fetch=fetch,
            clock=clock,
            sleep=clock.sleep,
            timeout=180.0,
            poll_interval=5.0,
        )

    assert calls == 1
    assert clock.sleeps == []
    assert capsys.readouterr().out == expected_out


@pytest.mark.parametrize(
    ("timeout", "poll_interval"),
    [
        (-1.0, 5.0),
        (float("inf"), 5.0),
        (float("nan"), 5.0),
        (10.0, 0.0),
        (10.0, -1.0),
        (10.0, float("inf")),
        (10.0, float("nan")),
    ],
)
def test_check_upload_rejects_invalid_timing_bounds(
    tmp_path: Path,
    timeout: float,
    poll_interval: float,
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    called = False

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal called
        called = True
        return {}

    with pytest.raises(SystemExit, match="1"):
        CHECK.check_upload(
            "post",
            "verifiably-nodes",
            "0.3.0",
            str(dist),
            fetch=fetch,
            clock=clock,
            sleep=clock.sleep,
            timeout=timeout,
            poll_interval=poll_interval,
        )

    assert not called
    assert clock.sleeps == []


def test_main_forwards_cli_timing_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    responses = [{}, {WHEEL: WHEEL_SHA, SDIST: SDIST_SHA}]
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return responses[calls - 1]

    CHECK.main(
        [
            "post",
            "--project",
            "verifiably-nodes",
            "--version",
            "0.3.0",
            "--dist",
            str(dist),
            "--timeout",
            "10",
            "--poll-interval",
            "2",
        ],
        fetch=fetch,
        clock=clock,
        sleep=clock.sleep,
    )

    assert calls == 2
    assert clock.sleeps == [2.0]
    assert capsys.readouterr().out == "pypi post-check ok: 2/2 files present and matching\n"


def test_post_mode_zero_timeout_fails_immediately_without_sleeping(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {}

    with pytest.raises(SystemExit, match="1"):
        CHECK.check_upload(
            "post",
            "verifiably-nodes",
            "0.3.0",
            str(dist),
            fetch=fetch,
            clock=clock,
            sleep=clock.sleep,
            timeout=0.0,
            poll_interval=5.0,
        )

    assert calls == 1
    assert clock.sleeps == []
    assert capsys.readouterr().out == (
        f"FAIL: files still missing on PyPI after upload: ['{WHEEL}', '{SDIST}'] (timed out after 0.0s)\n"
    )


def test_post_mode_counts_fetch_duration_against_deadline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dist = tmp_path / "dist"
    _write_distributions(dist, signed=True)
    clock = _FakeClock()
    calls = 0

    def fetch(project: str, version: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        clock.now += 15.0
        return {}

    with pytest.raises(SystemExit, match="1"):
        CHECK.check_upload(
            "post",
            "verifiably-nodes",
            "0.3.0",
            str(dist),
            fetch=fetch,
            clock=clock,
            sleep=clock.sleep,
            timeout=10.0,
            poll_interval=5.0,
        )

    assert calls == 1
    assert clock.sleeps == []
    assert capsys.readouterr().out == (
        f"FAIL: files still missing on PyPI after upload: ['{WHEEL}', '{SDIST}'] (timed out after 15.0s)\n"
    )
