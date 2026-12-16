"""Local tray entry point. Let Uvicorn finish its lifespan on toggle-off."""
import ctypes
from ctypes import wintypes

import uvicorn

from app import app


class LocalServer(uvicorn.Server):
    async def on_tick(self, counter):
        if kernel.WaitForSingleObject(stop, 0) == 0:
            return True
        return await super().on_tick(counter)


if __name__ == "__main__":
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    stop = kernel.CreateEventW(None, False, False, r"Local\DEV.FlightFinder.Stop")
    if not stop:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        LocalServer(uvicorn.Config(app, host="127.0.0.1", port=8010, timeout_graceful_shutdown=10)).run()
    finally:
        kernel.CloseHandle(stop)
