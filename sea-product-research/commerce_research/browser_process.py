"""Own a dedicated ordinary Chrome process and connect through standard CDP."""
import subprocess
import time
import socket
import http.client
import json
from pathlib import Path
from urllib.parse import urlsplit

from .recovery import CaptureFailure


def ensure_profile_owner(profile):
    """Chrome's encrypted state belongs to the Windows user who prepared it."""
    profile = Path(profile)
    if __import__("os").name != "nt" or not profile.exists():
        return
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    pointer = ctypes.c_void_p
    advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                                            ctypes.POINTER(pointer), pointer, pointer, pointer, ctypes.POINTER(pointer)]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, pointer,
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.EqualSid.argtypes = [pointer, pointer]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [pointer]
    token, descriptor, owner = wintypes.HANDLE(), pointer(), pointer()
    try:
        result = advapi.GetNamedSecurityInfoW(str(profile.resolve()), 1, 1, ctypes.byref(owner),
                                              None, None, None, ctypes.byref(descriptor))
        if result or not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
            raise OSError("Cannot inspect profile ownership")
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            raise OSError("Cannot inspect process identity")
        user_sid = ctypes.cast(buffer, ctypes.POINTER(pointer))[0]
        if not advapi.EqualSid(owner, user_sid):
            raise CaptureFailure("profile_owner_mismatch", "startup", pause_session=True,
                                 detail="Run the browser as the Windows user who prepared this dedicated profile")
    except OSError as exc:
        raise CaptureFailure("profile_owner_check_failed", "startup", pause_session=True) from exc
    finally:
        if token:
            kernel.CloseHandle(token)
        if descriptor:
            kernel.LocalFree(descriptor)


class NativeChrome:
    def __init__(self, executable, profile, headless=False, port=0):
        self.executable, self.profile, self.headless = executable, Path(profile), headless
        self.port = port
        self.process = None

    def start(self):
        if not self.executable or not Path(self.executable).is_file():
            raise ValueError("native-cdp needs source.executable_path")
        ensure_profile_owner(self.profile)
        self.profile.mkdir(parents=True, exist_ok=True)
        port_file = self.profile / "DevToolsActivePort"
        previous = port_file.stat().st_mtime_ns if port_file.exists() else None
        port = self.port
        if port == "ephemeral":
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
        args = [str(self.executable), "--user-data-dir=" + str(self.profile),
                "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=" + str(port),
                "--no-first-run", "--no-default-browser-check", "--disable-background-mode"]
        if self.headless:
            args.append("--headless=new")
        args.append("about:blank")
        self.process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise CaptureFailure("native_browser_exited", "startup", pause_session=True,
                                     detail="exit_code=" + str(self.process.returncode))
            try:
                if port == 0 and port_file.exists() and port_file.stat().st_mtime_ns != previous:
                    lines = port_file.read_text(encoding="utf-8").splitlines()
                    if len(lines) >= 2 and lines[0].isdigit() and 1 <= int(lines[0]) <= 65535 and lines[1].startswith("/devtools/browser/"):
                        return "http://127.0.0.1:" + lines[0]
                elif port:
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
                    try:
                        connection.request("GET", "/json/version")
                        response = connection.getresponse()
                        version = json.loads(response.read(65536)) if response.status == 200 else {}
                        ws = urlsplit(version.get("webSocketDebuggerUrl", ""))
                        if ws.hostname == "127.0.0.1" and ws.port == port and ws.path.startswith("/devtools/browser/"):
                            return "http://127.0.0.1:" + str(port)
                    finally:
                        connection.close()
            except (OSError, ValueError, http.client.HTTPException):
                pass  # Chrome may still be creating its local debugging endpoint.
            time.sleep(0.1)
        raise CaptureFailure("native_browser_endpoint_timeout", "startup", pause_session=True)

    def close(self):
        # This object owns the Popen handle; it never searches for or stops personal Chrome.
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
