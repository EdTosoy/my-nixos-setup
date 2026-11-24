"""Toggle a single on-demand recording in the Sway user session."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from threading import Event

UNIT = "sway-recording.service"
STORAGE = Path("/mnt/storage")
DEVICE = "@storageDevice@"
FILESYSTEM = "@storageType@"
DIRECTORY = "Recordings"
GIB = 1024**3
START_SPACE = 20 * GIB
STOP_SPACE = 2 * GIB
CRF = 24


def command(*args, timeout=5, **kwargs):
    return subprocess.run(
        args, check=True, text=True, capture_output=True, timeout=timeout, **kwargs
    ).stdout.strip()


def notify(title, message):
    print(f"{title}: {message}", flush=True)
    try:
        command("notify-send", "--app-name=Screen recording", "--", title, message)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Dunst notification unavailable: {error}", file=sys.stderr, flush=True)


def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return line.split()[1]
    raise RuntimeError("Could not identify the storage mount.")


def available(fd):
    filesystem = os.fstatvfs(fd)
    if filesystem.f_flag & os.ST_RDONLY:
        raise RuntimeError("The secondary drive is read-only.")
    return filesystem.f_bavail * filesystem.f_frsize


def recording_directory(stack):
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    try:
        root = os.open(STORAGE, flags)
        stack.callback(os.close, root)
        mount = mount_id(root)
        device = os.stat(DEVICE).st_rdev
    except OSError as error:
        raise RuntimeError(f"Cannot access the configured secondary drive: {error}") from error

    # Opening the directory triggers automount and pins the filesystem. Validate
    # the pinned mount, then perform all writes relative to its descriptors.
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        if fields[0] == mount:
            break
    else:
        fields = []
    info = os.fstat(root)
    if (
        not fields
        or fields[3:5] != ["/", str(STORAGE)]
        or fields[fields.index("-") + 1] != FILESYSTEM
        or info.st_dev != device
        or info.st_dev == os.stat("/").st_dev
    ):
        raise RuntimeError(f"The configured secondary filesystem is not mounted at {STORAGE}.")
    if available(root) < START_SPACE:
        raise RuntimeError("Less than 20 GiB is available on the secondary drive.")

    try:
        os.mkdir(DIRECTORY, mode=0o700, dir_fd=root)
    except FileExistsError:
        pass
    directory = os.open(DIRECTORY, flags, dir_fd=root)
    stack.callback(os.close, directory)
    if mount_id(directory) != mount:
        raise RuntimeError("Recordings is on a different mount.")
    return directory


def pulse_list(kind):
    return json.loads(command("pactl", "--format=json", "list", kind))


def desktop_monitor():
    try:
        default = command("pactl", "get-default-sink")
        monitor = next(
            (sink["monitor_source"] for sink in pulse_list("sinks") if sink["name"] == default),
            None,
        )
        for source in pulse_list("sources"):
            if monitor and source["name"] == monitor:
                return monitor, source["index"]
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"Could not query desktop audio with pactl: {error}") from error
    raise RuntimeError("The default playback device has no desktop audio monitor.")


def monitor_connected(pid, source_index):
    streams = [
        stream for stream in pulse_list("source-outputs")
        if str(stream["properties"].get("application.process.id")) == str(pid)
    ]
    if any(stream["source"] != source_index for stream in streams):
        raise RuntimeError("Recorder audio was routed away from the playback monitor.")
    return bool(streams)


def finalize(fd):
    os.fsync(fd)
    media = json.loads(command(
        "ffprobe", "-v", "error", "-read_intervals", "%+#120",
        "-show_entries", "packet=stream_index:stream=index,codec_name:format=duration",
        "-of", "json", f"/proc/self/fd/{fd}", pass_fds=(fd,), timeout=10,
    ))
    indices = {packet["stream_index"] for packet in media.get("packets", [])}
    codecs = {stream["codec_name"] for stream in media["streams"] if stream["index"] in indices}
    if not {"h264", "aac"} <= codecs or float(media["format"].get("duration", 0)) <= 0:
        raise RuntimeError("The saved file has no finalized H.264 video and AAC audio.")


def capture(directory, fd, pending, stop):
    outputs = json.loads(command("swaymsg", "-t", "get_outputs", "-r"))
    output = next((item["name"] for item in outputs if item["focused"] and item["active"]), None)
    if not output:
        raise RuntimeError("Sway has no focused, active display.")
    monitor, source_index = desktop_monitor()
    if stop.is_set():
        raise RuntimeError("Recording was stopped before startup.")
    args = [
        "wf-recorder", "--output", output, "--framerate", "30", "--no-damage",
        "--codec", "libx264", "-p", f"crf={CRF}", "--pixel-format", "yuv420p",
        "--audio-backend=pulse", f"--audio={monitor}", "--audio-codec", "aac",
        "--muxer", "matroska", "--overwrite", "--file", f"/proc/self/fd/{fd}",
    ]
    env = dict(os.environ, PULSE_PROP="node.dont-fallback=true node.dont-reconnect=true")
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, pass_fds=(fd,), env=env) as recorder:
        started = False
        low_space = False
        deadline = time.monotonic() + 12
        try:
            while not stop.is_set():
                if recorder.poll() is not None:
                    raise RuntimeError(f"wf-recorder exited unexpectedly ({recorder.returncode}).")
                if available(directory) < STOP_SPACE:
                    low_space = True
                    break
                connected = monitor_connected(recorder.pid, source_index)
                if started and not connected:
                    raise RuntimeError("Desktop audio monitor disconnected.")
                if not started and connected and os.fstat(fd).st_size > 0 and recorder.poll() is None:
                    started = True
                    notify("Recording started", f"{output} · {pending.removesuffix('.partial')}")
                if not started and time.monotonic() >= deadline:
                    raise RuntimeError("wf-recorder did not start writing with desktop audio.")
                stop.wait(0.5 if not started else 2)
        finally:
            # Only this worker owns and reaps the child. No external PID is used.
            if recorder.poll() is None:
                recorder.send_signal(signal.SIGINT)
            try:
                status = recorder.wait(timeout=30)
            except subprocess.TimeoutExpired as error:
                recorder.kill()
                raise RuntimeError("wf-recorder timed out while finalizing.") from error
    if status != 0:
        raise RuntimeError(f"wf-recorder failed while stopping ({status}).")
    if not started:
        raise RuntimeError("Recording stopped before startup was verified.")
    return low_space


def record():
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    with ExitStack() as stack:
        directory = recording_directory(stack)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        fd, path = tempfile.mkstemp(
            prefix=f"recording-{stamp}-", suffix=".mkv.partial", dir=f"/proc/self/fd/{directory}"
        )
        stack.callback(os.close, fd)
        pending = Path(path).name
        name = pending.removesuffix(".partial")
        try:
            low_space = capture(directory, fd, pending, stop)
            finalize(fd)
            # Publish the finalized file atomically without replacing another recording.
            os.link(pending, name, src_dir_fd=directory, dst_dir_fd=directory)
            os.unlink(pending, dir_fd=directory)
            os.fsync(directory)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            raise RuntimeError(
                f"{error} Check the recording directory for {name} or its partial file."
            ) from error
    suffix = " (less than 2 GiB free)" if low_space else ""
    notify("Recording stopped", f"{STORAGE / DIRECTORY / name}{suffix}")


def toggle():
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    with (runtime / "record-toggle.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("A recording toggle is already in progress.")
            return
        state = command("systemctl", "--user", "show", "-p", "ActiveState", "--value", UNIT)
        if state in {"active", "activating", "reloading"}:
            command("systemctl", "--user", "stop", UNIT, timeout=55)
        elif state in {"inactive", "failed"}:
            if not all(os.environ.get(key) for key in ("WAYLAND_DISPLAY", "SWAYSOCK")):
                raise RuntimeError("Run record-toggle inside the Sway session.")
            command(
                "systemd-run", "--user", "--quiet", "--collect", f"--unit={UNIT}",
                "--property=Type=exec", "--property=KillMode=mixed",
                "--property=TimeoutStopSec=45s",
                "--setenv=PATH", "--setenv=WAYLAND_DISPLAY", "--setenv=SWAYSOCK",
                sys.executable, __file__, "--record", timeout=15,
            )
        else:
            print(f"Recording service is {state}; wait for it to finish.")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--record"] and os.environ.get("INVOCATION_ID"):
            record()
        elif len(sys.argv) == 1:
            toggle()
        else:
            sys.exit("Usage: record-toggle")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", None)
        notify("Recording failed", detail.strip() if detail and detail.strip() else str(error))
        sys.exit(1)
