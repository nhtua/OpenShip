import pytest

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
    capture.feed("stdout", "a" * (100 * 1024))
    below_per_stream_capacity = capture.finish(source_name="main.py")
    assert not below_per_stream_capacity.stdout_truncated
    assert len(below_per_stream_capacity.stdout) == 100 * 1024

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


def test_long_secret_cannot_escape_when_capture_splits_inside_credential_prefix():
    capture = DiagnosticCapture()
    capture.feed("stderr", "token=secret" + "x" * 250)
    retained = (
        "".join(capture._head.values()) + "".join(capture._tail.values())
        + "".join(capture._pending.values())
    )
    assert "secret" not in retained
    result = capture.finish(source_name="main.py")
    assert "secret" not in result.stderr
    assert "x" * 20 not in result.stderr


def test_long_secret_and_osc_path_are_safe_across_feed_boundaries():
    capture = DiagnosticCapture()
    capture.feed("stderr", "api_key=" + "z" * 700)
    capture.feed("stderr", "\x1b]0;ignored title")
    capture.feed("stderr", "\x07 /home/private-user/job/main.py:12\n")
    result = capture.finish(source_name="analysis.py")
    assert "z" * 20 not in result.stderr
    assert "/home/private-user" not in result.stderr
    assert "\x1b" not in result.stderr
    assert "analysis.py:12" in result.stderr


def test_quoted_secret_with_spaces_and_boundary_split_is_fully_redacted():
    capture = DiagnosticCapture()
    capture.feed("stderr", 'password="first')
    capture.feed("stderr", ' private word" done\n')
    result = capture.finish(source_name="main.py")
    assert "first" not in result.stderr
    assert "private" not in result.stderr
    assert "done" in result.stderr


def test_secret_is_sanitized_when_it_crosses_the_head_tail_capture_boundary():
    capture = DiagnosticCapture()
    capture.feed("stderr", "a" * 65_530 + "token=secret" + "x" * 1000 + " done\n")
    result = capture.finish(source_name="main.py")
    assert "secret" not in result.stderr
    assert "x" * 20 not in result.stderr
    assert result.stderr.endswith("done\n")


def test_common_compound_credential_names_are_sanitized():
    capture = DiagnosticCapture()
    capture.feed(
        "stderr",
        "AWS_SECRET_ACCESS_KEY=synthetic-one "
        "client_secret:synthetic-two "
        "OPENAI_API_KEY=synthetic-three\n",
    )
    result = capture.finish(source_name="main.py")
    for value in ("synthetic-one", "synthetic-two", "synthetic-three"):
        assert value not in result.stderr
    assert result.stderr_redacted


def test_windows_host_script_path_is_normalized_across_frames():
    capture = DiagnosticCapture()
    capture.feed("stderr", '  File "C:\\Users\\private\\')
    retained = repr(capture.__dict__)
    assert "private" not in retained
    capture.feed("stderr", 'job\\main.py", line 19, in <module>\n')
    result = capture.finish(source_name="analysis.py")
    assert "C:\\Users" not in result.stderr
    assert "private" not in result.stderr
    assert "analysis.py" in result.stderr
    assert "19" in result.stderr


@pytest.mark.parametrize(
    "chunks",
    [
        ("token= secretvalue",),
        ("Bearer  secretvalue",),
        ("token" + " " * 12 + "=secretvalue",),
        ('token="first \\"quoted\\" secretvalue" safe',),
        ("/Users/private name/project/main.py:8\n",),
        ("/uSeRs/private name/project/main.py:8\n",),
    ],
)
def test_adversarial_credentials_and_paths_never_escape(chunks):
    capture = DiagnosticCapture()
    for chunk in chunks:
        capture.feed("stderr", chunk)
    result = capture.finish(source_name="main.py")
    for forbidden in ("secretvalue", "first", "quoted", "/Users/", "private name"):
        assert forbidden not in result.stderr


@pytest.mark.parametrize("split", range(1, len("token= secretvalue")))
def test_whitespace_token_is_safe_at_every_chunk_boundary(split):
    text = "token= secretvalue"
    capture = DiagnosticCapture()
    capture.feed("stderr", text[:split])
    capture.feed("stderr", text[split:])
    result = capture.finish(source_name="main.py")
    assert "secretvalue" not in result.stderr


def test_long_key_separator_whitespace_does_not_create_unbounded_raw_carry():
    capture = DiagnosticCapture()
    capture.feed("stderr", "token" + " " * 100_000)
    assert len(capture._pending["stderr"]) <= 32
    capture.feed("stderr", "=synthetic_secret\n")
    result = capture.finish(source_name="main.py")
    assert "synthetic_secret" not in result.stderr

    capture = DiagnosticCapture()
    capture.feed("stderr", "Bearer" + " " * 100_000)
    assert len(capture._pending["stderr"]) <= 8
    capture.feed("stderr", "synthetic_bearer_secret\n")
    assert "synthetic_bearer_secret" not in capture.finish(source_name="main.py").stderr


def test_multibyte_character_at_head_boundary_is_retained_without_false_truncation():
    text = "a" * 65_535 + "é" + "b" * 100
    capture = DiagnosticCapture()
    capture.feed("stdout", text)
    result = capture.finish(source_name="main.py")
    assert result.stdout == text
    assert not result.stdout_truncated


def test_large_source_name_substitution_cannot_expand_final_capture():
    capture = DiagnosticCapture()
    capture.feed("stderr", 'File "/outputs/main.py", ' * 10_000)
    result = capture.finish(source_name="N" * 1_000_000)
    assert len(result.stderr.encode("utf-8")) <= 128 * 1024
    assert result.stderr_truncated


@pytest.mark.parametrize(
    "text",
    [
        '"token": "synthetic_secret"',
        '"password" : "synthetic_secret"',
        '"ToKeN"\t:\t"synthetic_secret"',
        'token=prefix\\ secret_continuation safe-tail',
    ],
)
def test_json_quoted_credential_pairs_and_escaped_whitespace_are_redacted(text):
    capture = DiagnosticCapture()
    for char in text:
        capture.feed("stderr", char)
    result = capture.finish(source_name="main.py")
    assert "synthetic_secret" not in result.stderr
    assert "secret_continuation" not in result.stderr
    if "safe-tail" in text:
        assert "safe-tail" in result.stderr


@pytest.mark.parametrize("slashes", [1, 2, 3, 100_000])
def test_quoted_secret_escape_parity_has_bounded_state_and_accurate_discard_flag(slashes):
    capture = DiagnosticCapture()
    capture.feed("stderr", 'token="synthetic_secret' + "\\" * slashes)
    assert len(capture._secret_quote["stderr"]) <= 8
    capture.feed("stderr", '" safe-tail\n')
    result = capture.finish(source_name="main.py")
    assert "synthetic_secret" not in result.stderr
    if slashes % 2:
        assert "safe-tail" not in result.stderr
        assert result.stderr_truncated
    else:
        assert "safe-tail" in result.stderr
        assert not result.stderr_truncated
