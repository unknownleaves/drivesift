"""Make test files that *look* huge but take no disk space.

On Linux and macOS, extending a file leaves a hole automatically. On Windows (NTFS) the file must
first be marked sparse, otherwise Windows really reserves the space. If that fails, this refuses
to make the file rather than filling the disk.
"""
import os

MAX_REAL = 64 * 1024 * 1024  # never really write more than this per file


def make(path, size, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        if size > MAX_REAL and os.name == "nt":
            # Windows' truncate() grows a file by writing zeros, so instead: mark it sparse, then write
            # one byte at the very end. Everything before that byte is a hole that uses no space.
            _set_sparse(f)
            f.seek(size - 1)
            f.write(b"\0")
        else:
            f.truncate(size)
    if os.name != "nt" and size > MAX_REAL:
        st = os.stat(path)
        if getattr(st, "st_blocks", 0) * 512 > MAX_REAL:
            os.remove(path)
            raise RuntimeError("this file system can't make sparse files; refusing to fill the disk")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _set_sparse(f):
    import ctypes
    import msvcrt
    from ctypes import wintypes
    handle = msvcrt.get_osfhandle(f.fileno())
    returned = wintypes.DWORD()
    FSCTL_SET_SPARSE = 0x000900C4
    ok = ctypes.windll.kernel32.DeviceIoControl(wintypes.HANDLE(handle), FSCTL_SET_SPARSE, None, 0, None, 0,
                                                ctypes.byref(returned), None)
    if not ok:
        raise RuntimeError("couldn't mark the test file as sparse; refusing to fill the disk")
