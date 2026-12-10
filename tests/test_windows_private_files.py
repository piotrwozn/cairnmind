"""Private files, atomic replace and durable writes on native Windows (#518, #520, #522)."""
from __future__ import annotations

import ctypes
import errno
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes

import pytest

from cairnmind.pal import private_files

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="NTFS access lists and sharing modes")
_LATENCY_SCALE = float(os.environ.get("CAIRNMIND_LATENCY_SCALE") or "1")


def _apply_sddl(path, sddl):
    sd = ctypes.c_void_p()
    assert private_files._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(sd), None), ctypes.WinError(ctypes.get_last_error())
    present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
    assert private_files._advapi32.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl),
                                                             ctypes.byref(defaulted))
    status = private_files._advapi32.SetNamedSecurityInfoW(
        str(path), private_files._SE_FILE_OBJECT,
        private_files._DACL_SECURITY_INFORMATION | private_files._PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, dacl, None)
    assert status == 0, ctypes.WinError(status)


@windows_only
def test_a_replace_waits_for_a_plain_reader_instead_of_losing_the_write(tmp_path):
    target = tmp_path / "state.json"
    private_files.write_durable_private(target, '{"version": 1}\n')
    code = ("import sys, time\n"
            "with open(sys.argv[1], 'rb') as handle:\n"
            "    print('OPENED', flush=True)\n"
            "    time.sleep(1.2)\n")
    reader = subprocess.Popen([sys.executable, "-c", code, str(target)], stdout=subprocess.PIPE, text=True)
    try:
        assert reader.stdout.readline().strip() == "OPENED"
        private_files.write_durable_private(target, '{"version": 2}\n')
        assert target.read_text(encoding="utf-8") == '{"version": 2}\n'
    finally:
        reader.wait(timeout=15)


@windows_only
def test_the_product_reader_never_makes_a_replace_wait_or_fail(tmp_path):
    target = tmp_path / "config.json"
    private_files.write_durable_private(target, '{"n": 0}\n')
    failures, stop = [], threading.Event()

    def read():
        while not stop.is_set():
            try:
                assert private_files.read_text_shared(target).startswith('{"n": ')
            except Exception as error:  # noqa: BLE001
                failures.append(error)
                return

    reader = threading.Thread(target=read)
    reader.start()
    try:
        started = time.monotonic()
        for number in range(150):
            private_files.write_durable_private(target, f'{{"n": {number}}}\n')
        assert time.monotonic() - started < 20 * _LATENCY_SCALE
    finally:
        stop.set()
        reader.join(timeout=10)
    assert failures == []


@windows_only
def test_a_file_whose_list_grants_through_a_callback_entry_is_not_private(tmp_path):
    me = private_files.current_user_sid()
    plain, callback = tmp_path / "plain", tmp_path / "callback"
    for path in (plain, callback):
        path.write_text("x", encoding="utf-8")
    _apply_sddl(plain, f"D:P(A;;FA;;;{me})")
    _apply_sddl(callback, f"D:P(A;;FA;;;{me})(XA;;FR;;;WD;(Member_of {{SID(WD)}}))")
    assert private_files.is_private_stat(os.stat(plain), plain)
    assert not private_files.is_private_stat(os.stat(callback), callback)
    _apply_sddl(callback, f"D:P(A;;FA;;;{me})(A;;FR;;;WD)")
    assert not private_files.is_private_stat(os.stat(callback), callback)
    _apply_sddl(callback, f"D:P(A;;FA;;;{me})(D;;FR;;;WD)")
    assert private_files.is_private_stat(os.stat(callback), callback)  # a refusal grants nothing


@windows_only
def test_a_name_swapped_after_the_open_is_judged_as_another_file_and_refused(tmp_path):
    me = private_files.current_user_sid()
    opened, other = tmp_path / "opened", tmp_path / "other"
    for path in (opened, other):
        path.write_text("x", encoding="utf-8")
        _apply_sddl(path, f"D:P(A;;FA;;;{me})")
    info = os.stat(opened)
    assert private_files.is_private_stat(info, opened)
    os.replace(other, opened)  # the name now holds a different (also private) file
    assert not private_files.is_private_stat(info, opened)


@windows_only
def test_making_private_by_descriptor_changes_only_the_file_the_descriptor_holds(tmp_path):
    me = private_files.current_user_sid()
    opened, other = tmp_path / "opened", tmp_path / "other"
    for path in (opened, other):
        path.write_text("x", encoding="utf-8")
        _apply_sddl(path, f"D:P(A;;FA;;;{me})(A;;FR;;;WD)")
    fd = private_files.open_no_follow(opened, os.O_RDONLY, private_on_create=False)
    try:
        private_files.atomic_replace(other, opened)
        with pytest.raises(OSError) as raised:
            private_files.make_private_fd(fd, opened)
        assert raised.value.errno == errno.ESTALE
        assert not private_files.is_private_stat(os.stat(opened), opened)  # the swapped-in file was not touched
    finally:
        os.close(fd)


@windows_only
def test_fsync_directory_flushes_a_directory_and_the_fallback_replace_asks_for_write_through(tmp_path, monkeypatch):
    assert private_files.fsync_directory(tmp_path) is None
    seen = []
    real = private_files._kernel32

    class _Spy:
        def __getattr__(self, name):
            return getattr(real, name)

        class MoveFileExW:  # noqa: N801
            argtypes = restype = None

            def __new__(cls, source, destination, flags):
                seen.append(flags)
                return real.MoveFileExW(source, destination, flags)

    monkeypatch.setattr(private_files, "_win_posix_replace", lambda src, dst: False)
    monkeypatch.setattr(private_files, "_kernel32", _Spy())
    (tmp_path / "a").write_text("1", encoding="utf-8")
    (tmp_path / "b").write_text("2", encoding="utf-8")
    private_files.atomic_replace(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "b").read_text(encoding="utf-8") == "1"
    assert seen and all(flags & private_files._MOVEFILE_WRITE_THROUGH for flags in seen)


@windows_only
def test_own_mark_waits_out_a_plain_reader_and_shared_reads_never_stall_unlink(tmp_path):
    from cairnmind.cli_cmds import upgrade_mark

    mark = tmp_path / "index-build-in-progress"
    code = ("import sys, time\n"
            "with open(sys.argv[1], 'rb'):\n"
            "    print('OPENED', flush=True)\n"
            "    time.sleep(0.3)\n")
    reader = None
    try:
        with upgrade_mark.own_mark(mark):
            reader = subprocess.Popen(
                [sys.executable, "-c", code, str(mark)], stdout=subprocess.PIPE, text=True,
            )
            assert reader.stdout is not None and reader.stdout.readline().strip() == "OPENED"
        assert not mark.exists()
    finally:
        if reader is not None:
            if reader.stdout is not None:
                reader.stdout.close()
            reader.wait(timeout=15)

    failures, stop = [], threading.Event()

    def read():
        while not stop.is_set():
            try:
                private_files.read_bytes_shared(mark, 64)
            except FileNotFoundError:
                pass
            except Exception as error:  # noqa: BLE001
                failures.append(error)
                return

    reader = threading.Thread(target=read)
    reader.start()
    try:
        for _ in range(60):
            with upgrade_mark.own_mark(mark):
                assert mark.exists()
            assert not mark.exists()
    finally:
        stop.set()
        reader.join(timeout=10)
    assert failures == []
