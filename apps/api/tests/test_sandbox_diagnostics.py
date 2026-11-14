from src.openship.sandboxes.diagnostics import DiagnosticCapture


def test_capture_sanitizes_secrets_split_across_chunks_and_bounds_combined_bytes():
    capture = DiagnosticCapture()
    capture.feed("stderr", "token=very-sec")
    capture.feed("stderr", "ret-value\n\x1b[31mred\x1b[0m /outputs/abc/main.py:8\n")
    result = capture.finish(source_name="main.py")
    assert "very-secret" not in result.stderr
    assert "[REDACTED]" in result.stderr
    assert "\x1b" not in result.stderr
    assert "/outputs/abc" not in result.stderr
    assert "main.py:8" in result.stderr

    capture = DiagnosticCapture()
    capture.feed("stdout", "x" * (300 * 1024))
    result = capture.finish(source_name="main.py")
    assert len((result.stdout + result.stderr).encode()) <= 256 * 1024
    assert result.stdout_truncated
    assert result.stdout.endswith("x" * 1024)


def test_secret_split_after_capture_carry_does_not_leak_continuation():
    capture = DiagnosticCapture()
    capture.feed("stderr", "token=" + "s" * 300)
    capture.feed("stderr", "s" * 400 + " done\n")
    result = capture.finish(source_name="main.py")
    assert "s" * 20 not in result.stderr
    assert "[REDACTED]" in result.stderr
    assert "done" in result.stderr
