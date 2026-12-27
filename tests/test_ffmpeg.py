"""The limits on ffmpeg (`uniborg/ffmpeg.py`)."""

import asyncio
import os
from pathlib import Path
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
def test_live_audio_goes_both_ways():
    async def main():
        #: Importing it starts a task.
        from uniborg import gemini_live_util

        processor = gemini_live_util.AudioProcessor
        ogg = await processor.convert_pcm_to_ogg(b"\0\0" * 24000)
        source = Path(os.environ.get("TMPDIR", "/tmp")) / f"live_{os.getpid()}.ogg"
        source.write_bytes(ogg)
        try:
            return (
                ogg,
                await processor.convert_ogg_to_pcm(str(source)),
                await processor.convert_ogg_to_pcm(str(source), max_seconds=0.5),
            )
        finally:
            source.unlink()

    ogg, pcm, cut = asyncio.run(main())
    assert ogg.startswith(b"OggS")
    assert abs(len(pcm) - 2 * 16000) < 4000
    assert abs(len(cut) - 16000) < 2000
