"""What one request, or one user, may cost a public bot."""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from uniborg import request_limits as limits
from uniborg import util


def _message(message_id, *, size=None, name="a.ogg"):
    return SimpleNamespace(id=message_id, file=SimpleNamespace(name=name, size=size))


def test_the_sizes_of_a_request_add_up():
    messages = [_message(1, size=400), _message(2, size=200), _message(3)]
    messages += [SimpleNamespace(id=4, file=None), SimpleNamespace(id=5)]
    assert limits.media_size(messages) == 600
    limits.check_media_size(messages, 600)
    limits.check_media_size(messages, None)
    with pytest.raises(limits.MediaTooLarge) as error:
        limits.check_media_size(messages, 599)
    assert (error.value.size, error.value.limit) == (600, 599)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("voice note (1).ogg", "voice note (1).ogg"),
        ("سلام دنیا.mp3", "سلام دنیا.mp3"),
        ("a\x1c\u009c\n';b.epub", "a___';b.epub"),
        ("", ""),
    ],
)
def test_names_keep_what_can_be_printed(name, expected):
    assert limits.safe_file_name(name) == expected


@pytest.mark.parametrize("letter", ["a", "ل", "語", "🎙"])
def test_a_long_name_fits_and_keeps_its_extension(letter):
    name = limits.safe_file_name(letter * 300 + ".flac")
    assert name.endswith(letter + ".flac")
    assert 190 < len(name.encode()) <= limits.FILE_NAME_MAX_BYTES


def test_slots_are_counted_per_user():
    slots = limits.UserSlots(2)
    assert [slots.enter(1), slots.enter(1), slots.enter(1)] == [True, True, False]
    assert slots.enter(2)
    slots.leave(1)
    assert slots.running(1) == 1 and slots.enter(1)


def test_a_budget_counts_each_file_once():
    budget = limits.MediaBudget(100)
    first, second, third = (_message(n, size=60) for n in range(3))
    third.file.size = 40
    assert budget.take(first) and budget.take(first)
    assert not budget.take(second)
    assert budget.take(third) and budget.used == 100


def test_waiting_users_take_turns_and_leave_nothing_behind():
    async def main():
        slots, active, peak, done = limits.UserSlots(2), 0, 0, []

        async def work(name):
            nonlocal active, peak
            async with slots.wait(1):
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)
                active -= 1
                done.append(name)

        tasks = [asyncio.create_task(work(n)) for n in range(6)]
        await asyncio.sleep(0)
        tasks[5].cancel()  # while it waits
        await asyncio.gather(*tasks, return_exceptions=True)
        assert (peak, done) == (2, [0, 1, 2, 3, 4])
        assert not slots._running and not slots._waiting

    asyncio.run(main())


class _Borg:
    def __init__(self):
        self.files = []

    async def download_media(self, *, message, file):
        self.files.append(file)
        Path(file).write_text("x")
        return file


def test_nothing_of_too_large_a_request_is_downloaded(tmp_path):
    borg, ran = _Borg(), AsyncMock()
    messages = [_message(1, size=60), _message(2, size=60)]
    with patch.object(util, "borg", borg):
        with pytest.raises(limits.MediaTooLarge):
            asyncio.run(
                util.run_and_get(
                    None, ran, f"{tmp_path}/", messages=messages, max_bytes=100
                )
            )
        assert borg.files == [] and ran.await_count == 0
        asyncio.run(util.run_and_get(None, ran, f"{tmp_path}/", messages=messages))
    assert len(borg.files) == 2 and ran.await_count == 1


def test_a_name_of_the_longest_kind_can_be_saved(tmp_path):
    borg = _Borg()
    with patch.object(util, "borg", borg):
        asyncio.run(
            util.run_and_get(
                None,
                AsyncMock(),
                f"{tmp_path}/",
                messages=[_message(2**31, name="語" * 200 + ".mp3")],
            )
        )
    assert borg.files[0].endswith("語.mp3")


@pytest.mark.parametrize("fails", [False, True])
def test_a_text_sent_as_a_file_leaves_no_file(fails):
    sent = []

    async def send_file(chat, path, **kwargs):
        sent.append((path, Path(path).read_text()))
        if fails:
            raise RuntimeError("no network")

    class Action:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    borg = SimpleNamespace(send_file=send_file, action=lambda *args: Action())
    with patch.object(util, "borg", borg):
        try:
            asyncio.run(util.send_text_as_file("long answer", chat=1))
        except RuntimeError:
            assert fails
    ((path, text),) = sent
    assert text == "long answer" and not os.path.exists(path)


def test_downloads_leave_the_disk_its_reserve(tmp_path):
    usage = SimpleNamespace(free=1000 * limits.MB)
    disk = limits.DiskBudget(
        reserve=300 * limits.MB, small=20 * limits.MB, disk_usage=lambda folder: usage
    )
    with disk.held(400 * limits.MB, folder=tmp_path):
        with pytest.raises(limits.NoDiskSpace, match="400 MB"):
            with disk.held(400 * limits.MB, folder=tmp_path):
                pass
        with disk.held(300 * limits.MB, folder=tmp_path):
            pass
    with disk.held(700 * limits.MB, folder=tmp_path):
        usage.free = 0
        with disk.held(limits.MB, folder=tmp_path):
            pass
