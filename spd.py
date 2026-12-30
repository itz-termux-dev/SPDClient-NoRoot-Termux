import os
import shlex
import signal
import subprocess
import sys
import time


def _format_ts() -> str:
    return time.strftime("%H:%M:%S")


def _print_status(level: str, color: str, msg: str) -> None:
    reset = "\033[0m"
    sys.stdout.write(f"\r\033[K[{_format_ts()}] {color}[{level}]{reset} {msg}\n")
    sys.stdout.flush()


def _build_callback_script(script_path: str, forward_args: list[str]) -> str:
    quoted_script = shlex.quote(script_path)
    quoted_args = " ".join(shlex.quote(arg) for arg in forward_args)
    if quoted_args:
        return (
            'export TERMUX_USB_FD="$1"; '
            f'exec python3 {quoted_script} {quoted_args}'
        )
    return f'export TERMUX_USB_FD="$1"; exec python3 {quoted_script}'


def start_unisoc_bridge() -> None:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    cli_path = os.path.join(base_dir, "spd_cli.py")
    forward_args = sys.argv[1:]

    print("--- Unisoc Universal No-Root Bridge ---")
    start_time = time.monotonic()
    polls = 0

    while True:
        try:
            polls += 1
            elapsed = time.monotonic() - start_time
            rate = polls / elapsed if elapsed > 0 else 0.0
            sys.stdout.write(
                f"\r\033[K[{_format_ts()}] \033[36m[SCAN]\033[0m "
                f"Scanning Unisoc BootROM/Loader... "
                f"({polls} polls | {rate:.1f}/s | ETA --:--)"
            )
            sys.stdout.flush()

            proc = subprocess.run(
                ["termux-usb", "-l"],
                capture_output=True,
                text=True,
                check=False,
            )
            output = (proc.stdout or "").strip()

            if "/dev/bus/usb/" in output:
                candidates = [
                    line.strip().strip('",[] ')
                    for line in output.splitlines()
                    if "/dev/bus/usb/" in line
                ]
                address = candidates[0] if candidates else ""

                if address:
                    _print_status("+", "\033[32m", f"Caught interface target at: {address}")
                    callback_cmd = _build_callback_script(cli_path, forward_args)

                    child = subprocess.Popen(
                        ["termux-usb", "-r", "-e", callback_cmd, address],
                        preexec_fn=os.setsid,
                    )
                    try:
                        rc = child.wait()
                    except KeyboardInterrupt:
                        try:
                            os.killpg(os.getpgid(child.pid), signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        child.wait()
                        _print_status("!", "\033[33m", "Interrupted by user (Ctrl+C).")
                        sys.exit(130)

                    if rc != 0:
                        _print_status(
                            "-",
                            "\033[31m",
                            f"spd_cli.py exited with status {rc}.",
                        )
                        sys.exit(rc)

                    print(
                        "The Given Command Has Finished Successfully, "
                        "You can Safely Disconnect the Target Phone"
                    )
                    return

        except KeyboardInterrupt:
            _print_status("!", "\033[33m", "Scan stopped by user (Ctrl+C).")
            sys.exit(130)
        except FileNotFoundError:
            _print_status(
                "-",
                "\033[31m",
                "termux-usb not found. Install termux-api and Termux:API app.",
            )
            sys.exit(1)
        except Exception as exc:
            _print_status("!", "\033[33m", f"Transient scan error: {exc}")

        time.sleep(0.1)


if __name__ == "__main__":
    start_unisoc_bridge()
