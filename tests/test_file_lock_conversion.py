"""A handle that locks again, or changes the mode of its lock, behaves as flock does, with real second processes (#519)."""
from __future__ import annotations

import subprocess
import sys
import time

import pytest

from cairnmind.pal import file_locks

_TRY = (
    "import sys; from pathlib import Path; from cairnmind.pal import file_locks\n"
    "mode = sys.argv[2]\n"
    "with Path(sys.argv[1]).open('a', encoding='utf-8') as f:\n"
    "    try:\n"
    "        (file_locks.lock_shared if mode == 'shared' else file_locks.lock_exclusive)(f, blocking=False)\n"
    "        print('GOT')\n"
    "    except BlockingIOError:\n"
    "        print('BUSY')\n"
)


def _try(path, mode):
    done = subprocess.run([sys.executable, "-c", _TRY, str(path), mode], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_locking_again_on_the_same_handle_never_lets_a_waiter_in(tmp_path):
    target = tmp_path / "relock.lock"
    waiter_code = (
        "import sys; from pathlib import Path; from cairnmind.pal import file_locks\n"
        "with Path(sys.argv[1]).open('a', encoding='utf-8') as f:\n"
        "    print('WAITING', flush=True)\n"
        "    file_locks.lock_exclusive(f)\n"
        "    print('WAITER-GOT', flush=True)\n"
    )
    with target.open("a", encoding="utf-8") as holder:
        file_locks.lock_exclusive(holder, blocking=False)
        waiter = subprocess.Popen([sys.executable, "-c", waiter_code, str(target)], stdout=subprocess.PIPE, text=True)
        try:
            assert waiter.stdout.readline().strip() == "WAITING"
            time.sleep(0.5)  # the waiter is queued on the lock
            for _ in range(20):
                file_locks.lock_exclusive(holder, blocking=False)
            assert waiter.poll() is None, "the waiter took the lock while its holder re-took it"
            assert _try(target, "exclusive") == "BUSY"
            file_locks.unlock(holder)
            assert waiter.stdout.readline().strip() == "WAITER-GOT"
        finally:
            waiter.kill()
            waiter.wait()


def test_a_change_of_mode_keeps_exactly_the_lock_it_names(tmp_path):
    target = tmp_path / "convert.lock"
    with target.open("a", encoding="utf-8") as handle:
        file_locks.lock_exclusive(handle, blocking=False)
        assert _try(target, "shared") == "BUSY"
        file_locks.lock_shared(handle, blocking=False)  # a downgrade lets readers in, and no writer
        assert _try(target, "shared") == "GOT"
        assert _try(target, "exclusive") == "BUSY"
        file_locks.lock_shared(handle, blocking=False)  # the same lock again changes nothing
        assert _try(target, "exclusive") == "BUSY"
        file_locks.lock_exclusive(handle, blocking=False)  # an upgrade shuts readers out again
        assert _try(target, "shared") == "BUSY"
        file_locks.unlock(handle)
        assert _try(target, "exclusive") == "GOT"


def test_a_lock_that_cannot_be_made_after_a_change_of_mode_leaves_no_record_behind(tmp_path):
    target = tmp_path / "lost.lock"
    with target.open("a", encoding="utf-8") as handle, target.open("a", encoding="utf-8") as other:
        file_locks.lock_shared(handle, blocking=False)
        file_locks.lock_shared(other, blocking=False)
        with pytest.raises(BlockingIOError):
            file_locks.lock_exclusive(handle, blocking=False)  # `other` still reads
        file_locks.unlock(other)
        file_locks.lock_exclusive(handle, blocking=False)  # the refusal left nothing that blocks the next try
        assert _try(target, "shared") == "BUSY"
