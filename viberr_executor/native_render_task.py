"""Render a committed native X11 screen offline under separate process identities."""

from contextlib import contextmanager
import ctypes as c
import os
from pathlib import Path
import resource
import select
import stat
from struct import pack
import subprocess
import sys
import tempfile
import time
from typing import Iterator
from zlib import compress, crc32

from .artifacts import extract, snapshot
from .automatic_evidence import EvidenceError, NATIVE_PNG_HEADER
from .build_plan import (
    MAX_NATIVE_BYTES,
    NATIVE_HEIGHT,
    NATIVE_WIDTH,
    Check,
    native_entrypoint,
)
from .build_task import command_environment
from .dynamic_build import BuildWaiting
from .native_isolation import available as isolation_available
from .slot_ipc_cleanup import cleanup as cleanup_task_ipc
from .worker import NATIVE_APP_UID, NATIVE_RENDER_UID, terminate_children


PYTHON = "/usr/local/bin/python"
XVFB = "/usr/bin/Xvfb"
START_SECONDS = 5
CAPTURE_SECONDS = 6
STABILITY_SECONDS = 0.25
RENDER_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}

Pointer = c.c_void_p
Window = c.c_ulong
Integer = c.c_int


class WindowAttributes(c.Structure):
    _fields_ = [
        ("x", Integer),
        ("y", Integer),
        ("width", Integer),
        ("height", Integer),
        ("border_width", Integer),
        ("depth", Integer),
        ("visual", Pointer),
        ("root", Window),
        ("window_class", Integer),
        ("bit_gravity", Integer),
        ("win_gravity", Integer),
        ("backing_store", Integer),
        ("backing_planes", Window),
        ("backing_pixel", Window),
        ("save_under", Integer),
        ("colormap", Window),
        ("map_installed", Integer),
        ("map_state", Integer),
        ("all_event_masks", c.c_long),
        ("your_event_mask", c.c_long),
        ("do_not_propagate_mask", c.c_long),
        ("override_redirect", Integer),
        ("screen", Pointer),
    ]


class Image(c.Structure):
    _fields_ = [
        ("width", Integer),
        ("height", Integer),
        ("offset", Integer),
        ("format", Integer),
        ("data", Pointer),
        ("byte_order", Integer),
        ("bitmap_unit", Integer),
        ("bitmap_bit_order", Integer),
        ("bitmap_pad", Integer),
        ("depth", Integer),
        ("stride", Integer),
        ("bits_per_pixel", Integer),
        ("red", Window),
        ("green", Window),
        ("blue", Window),
    ]


def _x_function(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def _visible_window(x11, display, root) -> bool:
    root_return, parent = Window(), Window()
    windows = c.POINTER(Window)()
    count = c.c_uint()
    query = _x_function(
        x11,
        "XQueryTree",
        Integer,
        Pointer,
        Window,
        c.POINTER(Window),
        c.POINTER(Window),
        c.POINTER(c.POINTER(Window)),
        c.POINTER(c.c_uint),
    )
    if not query(
        display,
        root,
        c.byref(root_return),
        c.byref(parent),
        c.byref(windows),
        c.byref(count),
    ):
        return False
    try:
        attributes = _x_function(
            x11,
            "XGetWindowAttributes",
            Integer,
            Pointer,
            Window,
            c.POINTER(WindowAttributes),
        )
        for index in range(min(count.value, 64)):
            info = WindowAttributes()
            if (
                attributes(display, windows[index], c.byref(info))
                and info.map_state == 2
                and info.window_class == 1
                and info.width >= 64
                and info.height >= 64
            ):
                return True
        return False
    finally:
        if windows:
            _x_function(x11, "XFree", Integer, Pointer)(windows)


def _frame(x11, display, root) -> bytes:
    if not _visible_window(x11, display, root):
        return b""
    get_image = _x_function(
        x11,
        "XGetImage",
        c.POINTER(Image),
        Pointer,
        Window,
        Integer,
        Integer,
        c.c_uint,
        c.c_uint,
        Window,
        Integer,
    )
    image = get_image(display, root, 0, 0, NATIVE_WIDTH, NATIVE_HEIGHT, 0xFFFFFF, 2)
    if not image:
        return b""
    try:
        value = image.contents
        if (
            (value.width, value.height) != (NATIVE_WIDTH, NATIVE_HEIGHT)
            or (value.depth, value.bits_per_pixel, value.byte_order) != (24, 32, 0)
            or value.stride != NATIVE_WIDTH * 4
            or (value.red, value.green, value.blue) != (0xFF0000, 0xFF00, 0xFF)
        ):
            return b""
        pixels = c.string_at(value.data, value.stride * NATIVE_HEIGHT)
        return (
            pixels
            if any(
                channel != channel[:1] * len(channel)
                for channel in (pixels[0::4], pixels[1::4], pixels[2::4])
            )
            else b""
        )
    finally:
        _x_function(x11, "XDestroyImage", Integer, c.POINTER(Image))(image)


def _png(pixels: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return pack(">I", len(data)) + kind + data + pack(">I", crc32(kind + data))

    scanlines = bytearray()
    stride = NATIVE_WIDTH * 4
    for offset in range(0, len(pixels), stride):
        row = pixels[offset : offset + stride]
        rgb = bytearray(NATIVE_WIDTH * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = row[2::4], row[1::4], row[0::4]
        scanlines.extend(b"\0")
        scanlines.extend(rgb)
    header = pack(">2I5B", NATIVE_WIDTH, NATIVE_HEIGHT, 8, 2, 0, 0, 0)
    return (
        NATIVE_PNG_HEADER[:8]
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", compress(scanlines))
        + chunk(b"IEND", b"")
    )


def _capture() -> bytes:
    # The candidate can speak X11. Keep the X client and its parser unprivileged.
    if os.getuid() != NATIVE_RENDER_UID or os.getgroups():
        return b""
    x11 = c.CDLL("libX11.so.6")
    display = _x_function(x11, "XOpenDisplay", Pointer, c.c_char_p)(None)
    if not display:
        return b""
    try:
        root = _x_function(x11, "XDefaultRootWindow", Window, Pointer)(display)
        prior = b""
        deadline = time.monotonic() + CAPTURE_SECONDS
        while time.monotonic() < deadline:
            current = _frame(x11, display, root)
            if current and current == prior:
                return _png(current)
            prior = current
            time.sleep(STABILITY_SECONDS)
        return b""
    finally:
        _x_function(x11, "XCloseDisplay", Integer, Pointer)(display)


def _authority(directory: Path) -> Path:
    path = directory / "authority"
    fields = (b"", b"", b"MIT-MAGIC-COOKIE-1", os.urandom(16))
    path.write_bytes(
        pack(">H", 65535) + b"".join(pack(">H", len(field)) + field for field in fields)
    )
    os.chown(path, NATIVE_RENDER_UID, NATIVE_APP_UID)
    path.chmod(0o440)
    return path


@contextmanager
def _display(directory: Path) -> Iterator[dict[str, str]]:
    authority = _authority(directory)
    socket_directory = Path("/tmp/.X11-unix")
    socket_directory.mkdir(mode=0o1777, exist_ok=True)
    info = socket_directory.lstat()
    if info.st_uid != 0 or not stat.S_ISDIR(info.st_mode):
        raise EvidenceError("The native X11 socket directory is unsafe.")
    socket_directory.chmod(0o1777)
    read_end, write_end = os.pipe()
    environment = {**RENDER_ENV, "HOME": "/tmp", "XAUTHORITY": str(authority)}
    try:
        try:
            server = subprocess.Popen(
                [
                    XVFB,
                    "-displayfd",
                    str(write_end),
                    "-screen",
                    "0",
                    f"{NATIVE_WIDTH}x{NATIVE_HEIGHT}x24",
                    "-nolisten",
                    "tcp",
                    "-extension",
                    "MIT-SHM",
                    "-auth",
                    str(authority),
                ],
                cwd="/",
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(write_end,),
                user=NATIVE_RENDER_UID,
                group=NATIVE_RENDER_UID,
                extra_groups=[],
            )
        except FileNotFoundError:
            raise BuildWaiting(
                "The worker image lacks the headless X11 renderer."
            ) from None
        finally:
            os.close(write_end)
        try:
            if not select.select([read_end], [], [], START_SECONDS)[0]:
                raise BuildWaiting("The isolated X11 renderer did not become ready.")
            display = os.read(read_end, 16).strip()
            if not display.isdigit() or len(display) > 5 or server.poll() is not None:
                raise BuildWaiting("The isolated X11 renderer could not start.")
            yield {**environment, "DISPLAY": ":" + display.decode("ascii")}
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=2)
    finally:
        os.close(read_end)


def render(
    check: Check,
    source: bytes,
    validation: Path,
    protected: Path,
    file_limit: int,
) -> bytes:
    if not isolation_available():
        raise BuildWaiting("Native X11 capture requires Linux Landlock ABI 3 or newer.")
    cleanup_task_ipc(NATIVE_APP_UID)
    with tempfile.TemporaryDirectory(prefix="native-", dir=validation) as temporary:
        directory = Path(temporary)
        directory.chmod(0o711)
        tree = directory / "source"
        extract(source, tree)
        for parent, _, _ in os.walk(tree):
            Path(parent).chmod(0o555)
        entrypoint = tree / native_entrypoint(check.argv)
        if not entrypoint.is_file() or not (tree / check.cwd).is_dir():
            raise EvidenceError(
                "The original native X11 entrypoint or working directory is missing."
            )
        scratch = directory / "scratch"
        for path in (scratch, scratch / "home", scratch / "tmp"):
            path.mkdir(mode=0o700)
            os.chown(path, NATIVE_APP_UID, NATIVE_APP_UID)
        candidate = None
        try:
            with (
                _display(directory) as display,
                tempfile.TemporaryFile(dir=protected) as frame,
            ):
                environment = command_environment(tree, validation / "tools", scratch)
                environment.update(
                    DISPLAY=display["DISPLAY"],
                    XAUTHORITY=display["XAUTHORITY"],
                    PYTHONDONTWRITEBYTECODE="1",
                )
                read_end, write_end = os.pipe()
                with os.fdopen(read_end, "rb") as launch_errors:
                    # The task cannot inherit the capture descriptor or the worker receipt path.
                    try:
                        candidate = subprocess.Popen(
                            [
                                PYTHON,
                                "-I",
                                "-m",
                                "viberr_executor.slot_child",
                                "--native-render",
                                str(write_end),
                                str(file_limit),
                                str(tree / check.cwd),
                                PYTHON,
                                "-I",
                                "-B",
                                str(entrypoint),
                            ],
                            env=environment,
                            pass_fds=(write_end,),
                            stdin=subprocess.DEVNULL,
                        )
                    finally:
                        os.close(write_end)
                    try:
                        capture = subprocess.run(
                            [PYTHON, "-I", "-m", "viberr_executor.native_render_task"],
                            cwd="/",
                            env=display,
                            stdout=frame,
                            stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL,
                            user=NATIVE_RENDER_UID,
                            group=NATIVE_RENDER_UID,
                            extra_groups=[],
                            check=False,
                            timeout=CAPTURE_SECONDS + 2,
                        )
                    except subprocess.TimeoutExpired:
                        raise EvidenceError(
                            "The native X11 screen did not stabilize before capture."
                        ) from None
                    if candidate.poll() is not None:
                        if launch_errors.read(16):
                            raise BuildWaiting(
                                "The native X11 app could not enter its isolated filesystem."
                            )
                        raise EvidenceError(
                            "The native X11 entrypoint exited before capture."
                        )
                    if capture.returncode == 2:
                        raise BuildWaiting(
                            "The worker image lacks the X11 capture tools."
                        )
                    frame.seek(0)
                    content = frame.read(MAX_NATIVE_BYTES + 1)
                    if (
                        capture.returncode != 0
                        or len(content) > MAX_NATIVE_BYTES
                        or not content.startswith(NATIVE_PNG_HEADER)
                    ):
                        raise EvidenceError(
                            "The native X11 screen produced no stable, visible window."
                        )
                    return content
        finally:
            if candidate is not None and candidate.poll() is None:
                candidate.kill()
                candidate.wait(timeout=2)
            terminate_children()
            cleanup_task_ipc(NATIVE_APP_UID)
            if snapshot(tree, exclude_git=False) != source:
                raise EvidenceError(
                    "The exact source changed during native X11 rendering."
                )


def main() -> int:
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_NATIVE_BYTES, MAX_NATIVE_BYTES))
    try:
        content = _capture()
    except OSError:
        return 2
    if not content:
        return 1
    sys.stdout.buffer.write(content)
    return 0


if __name__ == "__main__":
    sys.exit(main())
