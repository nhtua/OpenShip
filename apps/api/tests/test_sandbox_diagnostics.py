import asyncio
import logging
import os
import shutil
import sys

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
async def test_raw_capture_is_combined_bounded_and_discarded_after_finish(tmp_path):
    rayloc = _fake_rayloc(tmp_path, 0)
    capture = DiagnosticCapture(rayloc_executable=rayloc)
    capture.feed("stdout", "a" * 150_000)
    capture.feed("stderr", "b" * 120_000)

    result = await capture.finish(source_name="main.py")

    assert not result.diagnostics_available
    assert result.stdout == result.stderr == ""
    assert sum(len(value) for value in capture._raw.values()) == 0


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
