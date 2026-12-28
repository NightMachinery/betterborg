"""The limits on ffmpeg (`uniborg/ffmpeg.py`)."""

import asyncio
import os
import resource
import shutil
import stat
import time
import wave

import pytest

from uniborg import ffmpeg

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


@pytest.fixture
def fake_ffmpeg(tmp_path, monkeypatch):
    """Installs a shell script as ffmpeg."""

    def install(script):
        folder = tmp_path / "bin"
        folder.mkdir()
        program = folder / "ffmpeg"
        program.write_text(f"#!/bin/sh\n{script}\n")
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")

    return install


def _wav(path, *, seconds):
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(8000)
        f.writeframes(b"\0\0" * int(8000 * seconds))


def test_a_slow_conversion_is_killed(fake_ffmpeg, tmp_path, monkeypatch):
    fake_ffmpeg(f"trap '' TERM; echo $$ > {tmp_path}/pid; exec 2>&-; sleep 30")
    monkeypatch.setattr(ffmpeg, "KILL_GRACE", 0.2)
    start = time.monotonic()
    with pytest.raises(ffmpeg.FfmpegError, match="too long"):
        asyncio.run(ffmpeg.convert("a", "b", timeout=1))
    assert time.monotonic() - start < 10
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


@pytest.mark.skipif(not hasattr(resource, "prlimit"), reason="needs Linux")
def test_one_process_cannot_take_all_the_memory(fake_ffmpeg):
    fake_ffmpeg("sleep 0.3; ulimit -d >&2")
    result = asyncio.run(ffmpeg.convert("a", "b"))
    assert int(result.stderr) == ffmpeg.MEMORY_MAX_BYTES // 1024


def test_two_run_at_a_time(fake_ffmpeg, tmp_path):
    fake_ffmpeg(
        f"touch {tmp_path}/run.$$; sleep 0.3; ls {tmp_path} | grep -c run >&2; rm {tmp_path}/run.$$"
    )

    async def main():
        ffmpeg._SLOTS = asyncio.Semaphore(2)
        return await asyncio.gather(*(ffmpeg.convert("a", "b") for _ in range(5)))

    counts = [int(result.stderr) for result in asyncio.run(main())]
    assert max(counts) <= 2


@needs_ffmpeg
def test_long_sound_is_cut(tmp_path):
    source, target = tmp_path / "a.wav", tmp_path / "b.wav"
    _wav(source, seconds=3)
    result = asyncio.run(ffmpeg.convert(source, target, max_seconds=1))
    assert result.returncode == 0
    with wave.open(str(target)) as f:
        assert f.getnframes() == 8000


@needs_ffmpeg
def test_a_playlist_opens_no_connection(tmp_path):
    playlist = tmp_path / "a.m3u8"
    playlist.write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:9/a.ts\n"
        "#EXT-X-ENDLIST\n"
    )
    result = asyncio.run(ffmpeg.convert(playlist, tmp_path / "b.wav"))
    assert result.returncode != 0
    assert "Connection refused" not in result.stderr


@needs_ffmpeg
def test_the_duration_of_a_file(tmp_path):
    source = tmp_path / "a.wav"
    _wav(source, seconds=3)
    assert asyncio.run(ffmpeg.duration(source)) == pytest.approx(3, abs=0.1)
    source.write_bytes(b"no media")
    assert asyncio.run(ffmpeg.duration(source)) is None


def test_no_duration_without_ffprobe(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert asyncio.run(ffmpeg.duration("a.mp4")) is None
