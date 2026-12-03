from __future__ import annotations

import functools
import http.server
import shlex
import shutil
import socketserver
import subprocess
import threading
from pathlib import Path

import pytest

from musicbot.cogs.music._ffmpeg import detect_ffmpeg_version, parse_ffmpeg_version, select_before_options
from musicbot.cogs.music.constants import (
    FFMPEG_BEFORE_OPTIONS,
    FFMPEG_BEFORE_OPTIONS_UNPACED,
    FFMPEG_OPTIONS,
)


@pytest.mark.parametrize(
    ("banner", "expected"),
    [
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023", (6, 1, 1)),
        ("ffmpeg version n8.0.1 Copyright (c) 2000-2025", (8, 0, 1)),
        ("ffmpeg version 8.0.1-3ubuntu2 Copyright", (8, 0, 1)),
        ("ffmpeg version 9.1 Copyright (c) 2000-2026", (9, 1, 0)),
        ("ffmpeg version N-117000-gabcdef Copyright", None),  # git snapshot: no release number
        ("not ffmpeg at all", None),
        ("", None),
    ],
)
def test_parse_ffmpeg_version(banner: str, expected: tuple[int, int, int] | None) -> None:
    assert parse_ffmpeg_version(banner) == expected


@pytest.mark.parametrize(
    ("version", "unpaced"),
    [
        ((8, 0, 0), True),
        ((8, 0, 1), True),  # Ubuntu 26.04's version: measured ~1.9 s stall at stream start
        ((6, 1, 1), False),  # Ubuntu 24.04
        ((7, 1, 1), False),
        ((8, 1, 2), False),  # fixed upstream
        ((9, 0, 2), False),
        ((9, 1, 0), False),
        (None, False),  # unknown: keep the default behaviour
    ],
)
def test_select_before_options(version: tuple[int, int, int] | None, unpaced: bool) -> None:
    expected = FFMPEG_BEFORE_OPTIONS_UNPACED if unpaced else FFMPEG_BEFORE_OPTIONS
    assert select_before_options(version) == expected


def test_unpaced_options_only_differ_by_the_pacing_flags() -> None:
    assert (
        FFMPEG_BEFORE_OPTIONS.replace("-re -readrate_initial_burst 2 ", "") == FFMPEG_BEFORE_OPTIONS_UNPACED
    )


@pytest.mark.parametrize("options", [FFMPEG_BEFORE_OPTIONS, FFMPEG_BEFORE_OPTIONS_UNPACED, FFMPEG_OPTIONS])
def test_no_option_that_ffmpeg_9_1_rejects(options: str) -> None:
    # ffmpeg 9.1: "Option thread_queue_size ... cannot be applied to input url" -> never starts.
    assert "-thread_queue_size" not in shlex.split(options)


@pytest.mark.parametrize("options", [FFMPEG_BEFORE_OPTIONS, FFMPEG_BEFORE_OPTIONS_UNPACED])
def test_network_stalls_time_out_instead_of_hanging_forever(options: str) -> None:
    tokens = shlex.split(options)
    assert tokens[tokens.index("-rw_timeout") + 1] == "10000000"  # 10 s, in microseconds


def test_detect_ffmpeg_version_handles_a_missing_binary() -> None:
    assert detect_ffmpeg_version("definitely-not-an-ffmpeg-binary") is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_real_ffmpeg_accepts_the_bots_input_flags(tmp_path: Path) -> None:
    """Runs the exact flags used for playback against whatever ffmpeg is installed.

    This is the test that would have caught ffmpeg 9.1 refusing `-thread_queue_size`.
    """
    sample = tmp_path / "tone.ogg"
    made = subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=2",
            "-c:a",
            "libopus",
            str(sample),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if made.returncode != 0:
        pytest.skip(f"this ffmpeg can't generate a libopus test file: {made.stderr.strip()[:120]}")

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

    server = socketserver.ThreadingTCPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(tmp_path))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        before = select_before_options(detect_ffmpeg_version())
        url = f"http://127.0.0.1:{server.server_address[1]}/tone.ogg"
        result = subprocess.run(
            [
                "ffmpeg",
                *shlex.split(before),
                "-i",
                url,
                *shlex.split(FFMPEG_OPTIONS),
                "-t",
                "1",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 0, result.stderr
    assert "Unrecognized option" not in result.stderr
    assert "Error parsing option" not in result.stderr


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_real_ffmpeg_recovers_from_a_connection_that_goes_silent(tmp_path: Path) -> None:
    """The first connection delivers half the clip and then goes silent (no RST) - the failure
    that used to hang ffmpeg, and with it the guild's queue, forever. With -rw_timeout ffmpeg
    must give up on it, reconnect with a Range request, and finish the clip."""
    import re
    import socket
    import time

    sample = tmp_path / "tone.ogg"
    made = subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=3",
            "-c:a",
            "libopus",
            str(sample),
        ],
        capture_output=True,
        check=False,
    )
    if made.returncode != 0:
        pytest.skip("this ffmpeg can't generate a libopus test file")
    data = sample.read_bytes()
    total = len(data)

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    connections: list[int] = []
    stop = threading.Event()

    def handle(conn: socket.socket, index: int) -> None:
        try:
            request = conn.recv(8192).decode(errors="replace")
            found = re.search(r"Range: bytes=(\d+)-", request)
            start = int(found.group(1)) if found else 0
            if start:
                head = (
                    f"HTTP/1.1 206 Partial Content\r\nAccept-Ranges: bytes\r\nContent-Range: bytes {start}-{total - 1}/{total}\r\n"
                    f"Content-Length: {total - start}\r\n\r\n"
                )
            else:
                head = f"HTTP/1.1 200 OK\r\nAccept-Ranges: bytes\r\nContent-Length: {total}\r\n\r\n"
            conn.sendall(head.encode())
            body = data[start:]
            if index == 1:
                conn.sendall(body[: len(body) // 2])
                stop.wait(60)  # silent, socket still open: a half-dead connection
            else:
                conn.sendall(body)
        except OSError:
            pass
        finally:
            conn.close()

    def accept_loop() -> None:
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            connections.append(1)
            threading.Thread(target=handle, args=(conn, len(connections)), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()
    try:
        before = select_before_options(detect_ffmpeg_version()).replace(
            "-rw_timeout 10000000", "-rw_timeout 2000000"
        )
        assert "-rw_timeout 2000000" in before
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/tone.ogg"
        started = time.monotonic()
        result = subprocess.run(
            ["ffmpeg", "-loglevel", "warning", *shlex.split(before), "-i", url, "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=40,  # without -rw_timeout this never returns
            check=False,
        )
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        listener.close()
    assert result.returncode == 0, result.stderr
    assert len(connections) >= 2, "ffmpeg should have reconnected after the stall"
    assert elapsed < 30


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_real_ffmpeg_delivers_audio_in_realtime(tmp_path: Path) -> None:
    """Acceptance isn't enough: ffmpeg 8.0.x accepted these flags but delivered the first seconds
    ~1.9 s late (568 of 603 packets >40 ms late in the original measurement). A consumer that
    reads one packet per 20 ms, like discord.py's player thread, must never be kept waiting."""
    import time

    import discord

    sample = tmp_path / "tone.ogg"
    made = subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=4",
            "-c:a",
            "libopus",
            str(sample),
        ],
        capture_output=True,
        check=False,
    )
    if made.returncode != 0:
        pytest.skip("this ffmpeg can't generate a libopus test file")

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

    server = socketserver.ThreadingTCPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(tmp_path))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/tone.ogg"
        source = discord.FFmpegOpusAudio(
            url,
            bitrate=64,
            before_options=select_before_options(detect_ffmpeg_version()),
            options=FFMPEG_OPTIONS,
        )
        packets = 0
        worst = 0.0
        scheduled = 0.0
        try:
            while True:
                packet = source.read()
                now = time.perf_counter()
                if not packet:
                    break
                if packets == 0:
                    scheduled = now
                worst = max(worst, now - scheduled)
                packets += 1
                scheduled += 0.020
                pause = scheduled - time.perf_counter()
                if pause > 0:
                    time.sleep(pause)
        finally:
            source.cleanup()
    finally:
        server.shutdown()
        server.server_close()
    assert packets > 150, f"only {packets} packets (~{packets * 0.02:.1f}s of a 4s clip)"
    assert worst < 0.5, f"audio was delivered up to {worst * 1000:.0f} ms late"
