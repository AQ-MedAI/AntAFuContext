"""OS primitives used by the packaged hooks and detached compression workers."""

from __future__ import annotations

import contextlib
import errno
import importlib
import os
import stat
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict


def _posix_user_id() -> int:
    if sys.platform == "win32":
        raise OSError("POSIX user IDs are unavailable on Windows")
    return os.getuid()


def is_windows() -> bool:
    return sys.platform == "win32"


def atomic_replace(source: Path, destination: Path) -> None:
    """Replace atomically, tolerating brief Windows non-delete-sharing handles."""
    for attempt in range(101):
        try:
            source.replace(destination)
            return
        except PermissionError as error:
            # never change ACLs or fall back to a partial destination write.
            # Scanners may hold a new summary beyond 1.5 seconds. Persistent
            # denial remains visible after a bounded 5-second wait.
            if not is_windows() or error.winerror not in (5, 32) or attempt == 100:
                raise
            time.sleep(0.05)


def runtime_target() -> str:
    import platform
    import sysconfig

    system = "windows" if is_windows() else platform.system().lower()
    machine = (
        sysconfig.get_platform().removeprefix("win-") if is_windows() else platform.machine()
    ).lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    target = f"{system}-{machine}"
    if target not in {"darwin-arm64", "linux-x86_64", "windows-x86_64", "windows-arm64"}:
        raise RuntimeError("unsupported_runtime_target")
    return target


def validate_owned(path: Path, *, private: bool = False) -> None:
    if redirected(path):
        raise ValueError("redirected_runtime")
    if is_windows():
        from afu_context.windows_runtime import validate_acl

        validate_acl(path, private=private)
    else:
        info = path.stat()
        if info.st_uid != _posix_user_id() or info.st_mode & (0o077 if private else 0o022):
            raise ValueError("unsafe_runtime_permissions")


def redirected(path: Path) -> bool:
    """Include Windows junctions/reparse points, not only symbolic links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _private_windows_directory(path: Path) -> None:
    # protect only our runtime directory with an inheritable DACL for the
    # current process user and SYSTEM. Do not change the user's profile ACLs.
    # Fail closed if the filesystem cannot enforce a DACL (e.g. FAT).
    if sys.platform != "win32":
        raise OSError("Windows process APIs require Windows")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    security.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    security.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    security.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.DWORD),
    ]
    security.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
    token = wintypes.HANDLE()
    sid_text = wintypes.LPWSTR()
    descriptor = wintypes.LPVOID()
    try:
        if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
        length = wintypes.DWORD()
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(length))
        if not length.value:
            raise ctypes.WinError(ctypes.get_last_error())
        info = ctypes.create_string_buffer(length.value)
        if not security.GetTokenInformation(token, 1, info, length, ctypes.byref(length)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.cast(info, ctypes.POINTER(wintypes.LPVOID))[0]
        if not security.ConvertSidToStringSidW(sid, ctypes.byref(sid_text)):
            raise ctypes.WinError(ctypes.get_last_error())
        sddl = f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid_text.value})"
        if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not security.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if descriptor:
            kernel.LocalFree(descriptor)
        if sid_text:
            kernel.LocalFree(ctypes.cast(sid_text, wintypes.LPVOID))
        if token:
            kernel.CloseHandle(token)


def private_directory(path: Path) -> None:
    # reject redirection inside the user's profile; system /tmp aliases
    # outside that profile remain usable by isolated acceptance environments.
    for part in (path, *path.parents):
        if part.is_relative_to(Path.home()) and redirected(part):
            raise ValueError("redirected_runtime")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if is_windows():
        _private_windows_directory(path)
    else:
        if path.stat().st_uid != _posix_user_id():
            raise ValueError("invalid_runtime_owner")
        path.chmod(0o700)


@contextlib.contextmanager
def file_lock(path: Path, timeout: float | None = None) -> Iterator[None]:
    """Lock one stable inode/byte; closing the handle releases it after a crash."""
    if redirected(path):
        raise ValueError("redirected_lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    # never unlink a live lock or follow a link. On Windows, the private
    # parent DACL also prevents other users from replacing the lock path.
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if redirected(path) or not os.path.samestat(os.fstat(fd), path.stat()):
            raise ValueError("replaced_lock")
        if is_windows():
            msvcrt = importlib.import_module("msvcrt")

            def acquire() -> None:
                # Windows permits byte-range locks beyond EOF. Initializing
                # byte zero before acquisition races with an existing holder.
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

        else:
            fcntl = importlib.import_module("fcntl")

            def acquire() -> None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                acquire()
                break
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("busy") from None
                # Short-lived logging locks need more than three opportunities
                # within their 150 ms budget. Keep long waits economical and
                # never sleep beyond the remaining bounded wait.
                pause = 0.05 if timeout is None else min(0.05, timeout / 20)
                if deadline is not None:
                    pause = min(pause, max(0, deadline - time.monotonic()))
                time.sleep(pause)
        yield
    finally:
        os.close(fd)


class ProcessOptions(TypedDict, total=False):
    creationflags: int
    close_fds: bool
    start_new_session: bool


def hidden_options() -> ProcessOptions:
    """Suppress console creation for non-interactive child commands."""
    return {"creationflags": 0x08000000} if is_windows() else {}


def detached_options() -> ProcessOptions:
    if is_windows():
        # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW, with redirected stdio.
        # DETACHED_PROCESS leaves one-file bootloader children free to allocate
        # a visible console; it also makes Windows ignore CREATE_NO_WINDOW.
        return {"creationflags": 0x08000200, "close_fds": True}
    return {"start_new_session": True}


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if not is_windows():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    # os.kill(pid, 0) is NOT a harmless probe on Windows. Query only;
    # never request PROCESS_TERMINATE or send a signal while checking a worker.
    if sys.platform != "win32":
        raise OSError("Windows process APIs require Windows")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error in {87, 1168}:
            return False
        if error == 5:
            return True
        raise ctypes.WinError(error)
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value == 259
    finally:
        kernel.CloseHandle(handle)
