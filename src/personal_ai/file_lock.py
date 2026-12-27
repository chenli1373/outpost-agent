"""进程间专用锁文件。调用方持有独立的同步文件句柄，关闭时释放锁。"""
import os


def acquire_lock(stream, *, shared=False, blocking=True):
    if os.name == 'nt':
        return _windows_lock(stream.fileno(), shared, blocking)
    import fcntl
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    fcntl.flock(stream, mode | (0 if blocking else fcntl.LOCK_NB))


def _windows_lock(fd, shared, blocking):
    import ctypes
    from ctypes.wintypes import BOOL, DWORD, HANDLE
    import msvcrt

    class Overlapped(ctypes.Structure):
        _fields_ = [('Internal', ctypes.c_size_t), ('InternalHigh', ctypes.c_size_t),
                    ('Offset', DWORD), ('OffsetHigh', DWORD), ('hEvent', HANDLE)]

    lock = ctypes.WinDLL('kernel32', use_last_error=True).LockFileEx
    lock.argtypes = [HANDLE, DWORD, DWORD, DWORD, DWORD, ctypes.POINTER(Overlapped)]
    lock.restype = BOOL
    exclusive, fail_immediately = 2, 1
    flags = (0 if shared else exclusive) | (0 if blocking else fail_immediately)
    if not lock(msvcrt.get_osfhandle(fd), flags, 0, 1, 0, ctypes.byref(Overlapped())):
        error = ctypes.get_last_error()
        if error == 33:
            raise BlockingIOError('文件锁已被占用')
        raise ctypes.WinError(error)
