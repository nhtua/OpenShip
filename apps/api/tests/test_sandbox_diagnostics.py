import asyncio
import logging
import os
import shutil
import sys
import time

import pytest

from src.openship.sandboxes.diagnostics import DiagnosticCapture


def _fake_rayloc(tmp_path, exit_code: int, output: str | None = None):
    executable = tmp_path / "rayloc"
    replacement = repr(output.encode()) if output is not None else "None"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "data = sys.stdin.buffer.read()\n"
        f"sys.stdout.buffer.write({replacement} if {output is not None!r} "
        "else data.replace(b'synthetic', b'[REDACTED]'))\n"
        f"raise SystemExit({exit_code})\n"
    )
    executable.chmod(0o755)
    return str(executable)


@pytest.mark.parametrize(
    ("exit_code", "redacted"),
    [(0, False), (1, True)],
)
@pytest.mark.asyncio
async def test_rayloc_exit_zero_or_one_returns_only_its_stdout(
    tmp_path, exit_code, redacted
):
    rayloc = _fake_rayloc(tmp_path, exit_code)
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stdout", "stdout token=synthetic\n")
    capture.feed("stderr", "stderr password=synthetic\n")

    result = await capture.finish(source_name="main.py")

    assert result.diagnostics_available
    assert result.stdout == "stdout token=[REDACTED]\n"
    assert result.stderr == "stderr password=[REDACTED]\n"
    assert result.stdout_redacted is redacted
    assert result.stderr_redacted is redacted


@pytest.mark.asyncio
async def test_rayloc_exit_two_discards_diagnostics_without_exception_detail(
    tmp_path, caplog
):
    rayloc = _fake_rayloc(tmp_path, 2)
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stderr", "token=synthetic-secret\n")

    with caplog.at_level(logging.WARNING):
        result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stderr == result.stdout == ""
    assert "synthetic-secret" not in caplog.text


@pytest.mark.asyncio
async def test_unavailable_rayloc_discards_diagnostics(tmp_path):
    capture = DiagnosticCapture(rayloc_executable=str(tmp_path / "missing-rayloc"))
    capture.feed("stderr", "token=synthetic-secret\n")

    result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stderr == ""


@pytest.mark.asyncio
async def test_oversized_input_or_line_discards_all_diagnostics(tmp_path):
    rayloc = _fake_rayloc(tmp_path, 0)
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stdout", "a" * (64 * 1024 + 1))
    result = await capture.finish(source_name="main.py")
    assert not result.diagnostics_available
    assert result.stdout == ""

    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stdout", "a" * (256 * 1024 + 1))
    result = await capture.finish(source_name="main.py")
    assert not result.diagnostics_available
    assert result.stdout == result.stderr == ""


@pytest.mark.asyncio
async def test_oversized_redactor_output_discards_both_streams(tmp_path):
    rayloc = _fake_rayloc(tmp_path, 0, "x" * (256 * 1024 + 1))
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stdout", "safe stdout\n")
    capture.feed("stderr", "safe stderr\n")

    result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stdout == result.stderr == ""


@pytest.mark.asyncio
async def test_partial_output_with_success_status_is_unavailable(tmp_path):
    rayloc = _fake_rayloc(tmp_path, 0, "partial")
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stderr", "complete diagnostic line\n")

    result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stdout == result.stderr == ""


@pytest.mark.asyncio
async def test_early_stdin_close_without_sentinel_fails_closed(tmp_path):
    executable = tmp_path / "rayloc-early-close"
    executable.write_text(
        f"#!{sys.executable}\nimport os\n"
        "os.close(0)\n"
        "os.write(1, b'partial')\n"
        "raise SystemExit(0)\n"
    )
    executable.chmod(0o755)
    capture = DiagnosticCapture(rayloc_executable=str(executable))
    capture.feed("stdout", ("x" * 60_000 + "\n") * 4)

    result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stdout == result.stderr == ""


@pytest.mark.asyncio
async def test_sandbox_input_cannot_forge_the_generated_end_marker(
    monkeypatch, tmp_path
):
    marker = "OPENSHIP_RAYLOC_END_" + "ab" * 32
    monkeypatch.setattr(
        "src.openship.sandboxes.diagnostics.secrets.token_hex",
        lambda _size: "ab" * 32,
    )
    rayloc = _fake_rayloc(tmp_path, 0)
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stderr", marker + "\n")

    result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stderr == ""


@pytest.mark.asyncio
async def test_child_wait_is_inside_redaction_deadline_and_child_is_reaped(tmp_path):
    executable = tmp_path / "rayloc-close-pipes-then-sleep"
    pid_file = tmp_path / "child.pid"
    executable.write_text(
        f"#!{sys.executable}\nimport os, sys, time\n"
        "sys.stdin.buffer.read()\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "os.close(1)\n"
        "os.close(2)\n"
        "time.sleep(30)\n"
    )
    executable.chmod(0o755)
    capture = DiagnosticCapture(
        rayloc_executable=str(executable), redaction_timeout_seconds=0.05
    )
    capture.feed("stderr", "safe diagnostic\n")

    started = time.monotonic()
    result = await capture.finish(source_name="main.py")
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert not result.diagnostics_available
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.asyncio
async def test_raw_capture_is_combined_bounded_and_discarded_after_finish(tmp_path):
    rayloc = _fake_rayloc(tmp_path, 0)
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stdout", ("a" * 60_000 + "\n") * 2 + "a" * 30_000)
    capture.feed("stderr", ("b" * 60_000 + "\n") * 2 + "b" * 30_000)

    result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stdout == result.stderr == ""
    assert sum(len(value) for value in capture._raw.values()) == 0


@pytest.mark.asyncio
async def test_redacted_head_tail_keeps_traceback_and_marks_omission(tmp_path):
    rayloc = _fake_rayloc(tmp_path, 0)
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    stdout = ("s" * 60_000 + "\n") + ("s" * 40_000)
    stderr = ("noise\n" * 22_000) + "Traceback (most recent call last):\nKeyError: sample\n"
    capture.feed("stdout", stdout)
    capture.feed("stderr", stderr)

    result = await capture.finish(source_name="main.py")

    assert result.diagnostics_available
    assert not result.stdout_truncated and result.stderr_truncated
    assert len(result.stdout.encode()) + len(result.stderr.encode()) <= 256 * 1024
    assert result.stderr.endswith("Traceback (most recent call last):\nKeyError: sample\n")


@pytest.mark.asyncio
async def test_redaction_timeout_kills_and_reaps_child_and_discards_raw(tmp_path):
    executable = tmp_path / "rayloc-timeout"
    pid_file = tmp_path / "child.pid"
    executable.write_text(
        f"#!{sys.executable}\nimport os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    executable.chmod(0o755)
    capture = DiagnosticCapture(
        rayloc_executable=str(executable), redaction_timeout_seconds=0.05
    )
    capture.feed("stderr", "password=synthetic\n")

    result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stderr == ""
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.asyncio
async def test_cancellation_kills_and_reaps_redactor_child(tmp_path):
    executable = tmp_path / "rayloc-cancel"
    pid_file = tmp_path / "child.pid"
    executable.write_text(
        f"#!{sys.executable}\nimport os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    executable.chmod(0o755)
    capture = DiagnosticCapture(rayloc_executable=str(executable))
    capture.feed("stderr", "password=synthetic\n")

    task = asyncio.create_task(capture.finish(source_name="main.py"))
    for _ in range(100):
        if pid_file.exists():
            break
        await asyncio.sleep(0.01)
    assert pid_file.exists()
    pid = int(pid_file.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert sum(len(value) for value in capture._raw.values()) == 0


@pytest.mark.asyncio
async def test_installed_rayloc_detects_synthetic_credential_when_available():
    executable = shutil.which("rayloc")
    if executable is None:
        pytest.skip("Rayloc is not installed in the test environment")
    capture = DiagnosticCapture(rayloc_executable=executable)
    capture.feed("stderr", "token=sk_test_abcdefghijklmnop\n")

    result = await capture.finish(source_name="main.py")

    assert result.diagnostics_available
    assert result.stderr_redacted
    assert "sk_test_abcdefghijklmnop" not in result.stderr


@pytest.mark.asyncio
async def test_installed_rayloc_redacts_unterminated_final_line_when_available():
    executable = shutil.which("rayloc")
    if executable is None:
        pytest.skip("Rayloc is not installed in the test environment")
    capture = DiagnosticCapture(rayloc_executable=executable)
    capture.feed("stderr", "token=sk_test_abcdefghijklmnop")

    result = await capture.finish(source_name="main.py")

    assert result.diagnostics_available
    assert result.stderr_redacted
    assert "sk_test_abcdefghijklmnop" not in result.stderr


@pytest.mark.asyncio
async def test_installed_rayloc_accepts_maximum_unterminated_input_when_available():
    executable = shutil.which("rayloc")
    if executable is None:
        pytest.skip("Rayloc is not installed in the test environment")
    capture = DiagnosticCapture(rayloc_executable=executable)
    # 256 KiB exactly; every line is within the 64 KiB per-line bound.
    data = ("x" * 65_536 + "\n") * 3 + "y" * 65_533
    capture.feed("stderr", data)

    result = await capture.finish(source_name="main.py")

    assert result.diagnostics_available
    assert result.stderr.endswith("y" * 65_533)
    assert not result.stderr.endswith("\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("boundary", ["head", "tail"])
async def test_installed_rayloc_head_tail_preserves_utf8_boundaries(stream, boundary):
    executable = shutil.which("rayloc")
    if executable is None:
        pytest.skip("Rayloc is not installed in the test environment")
    capture = DiagnosticCapture(rayloc_executable=executable)
    other = "stderr" if stream == "stdout" else "stdout"
    # Cross both the 64 KiB head and tail cuts with multibyte UTF-8 characters.
    if boundary == "head":
        data = (
            "a" * 65_534
            + "\n€"
            + "b" * 65_000
            + "\n"
            + "c" * 65_000
            + "\n"
        )
    else:
        data = (
            "a" * 65_535
            + "\n"
            + "b" * 65_534
            + "\n€"
            + "c" * 65_533
            + "\n"
        )
    capture.feed(stream, data)
    capture.feed(other, "diagnostic\n")

    result = await capture.finish(source_name="main.py")
    retained = getattr(result, stream)

    assert result.diagnostics_available
    assert getattr(result, f"{stream}_truncated")
    assert "\ufffd" not in retained
    assert len(result.stdout.encode("utf-8")) + len(result.stderr.encode("utf-8")) <= 256 * 1024
    if boundary == "head":
        assert retained.startswith("a" * 65_534)
    assert retained.endswith("\n")
