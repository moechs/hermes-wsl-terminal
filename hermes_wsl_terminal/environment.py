"""A Hermes terminal environment that runs commands inside an existing WSL distro.

There is no object to create and none to tear down: ``wsl.exe -d <distro>`` starts the
distro on demand and it keeps running afterwards, which is what makes this backend cheap.
One ``bash -c`` spawn per command, and Hermes' own plumbing — command wrapping, cwd tracking,
stdin, timeouts — comes from :class:`BaseEnvironment`. ``wsl.exe`` runs that bash with the
distro's default user, in the distro's own filesystem, over the same files the Windows side
sees at ``/mnt/<drive>``.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from typing import Any, Optional

from tools.environments.base import BaseEnvironment

from . import wsl
from .config import DEFAULT_MOUNT_ROOT, to_posix_path

logger = logging.getLogger(__name__)

# The connection-error class lives beside the published BaseEnvironment; read it off the
# same module object so this stays one public import, with a plain-RuntimeError fallback.
EnvironmentConnectionError = getattr(
    sys.modules.get(BaseEnvironment.__module__), "EnvironmentConnectionError", RuntimeError)

# Keep a console window from flashing for every command when Hermes is launched from a GUI.
_CREATE_NO_WINDOW = 0x08000000


def _bash_argv(cmd_string: str, login: bool) -> list[str]:
    """``bash [-l] -c <script>`` argv tail handed to ``wsl.exe -e``."""
    return ["bash", "-l", "-c", cmd_string] if login else ["bash", "-c", cmd_string]


def _pipe_stdin(proc: subprocess.Popen, data: str) -> None:
    """Write *data* to proc.stdin on a daemon thread so a large payload cannot deadlock.

    Writes through ``proc.stdin.buffer`` as UTF-8 bytes encoded with ``surrogateescape``
    (exact inverse of the read-side decode, and no Windows text-mode ``\r\n`` rewriting).
    The error, if any, is recorded on ``proc._hermes_stdin_errors`` — the attribute
    ``BaseEnvironment._wait_for_process`` reads — and stdin is closed in ``finally``.
    """
    errors: list[BaseException] = []
    proc._hermes_stdin_errors = errors

    def _write():
        if proc.stdin is None:
            errors.append(RuntimeError("process stdin unavailable"))
            return
        target = getattr(proc.stdin, "buffer", proc.stdin)
        try:
            raw = data.encode("utf-8", "surrogateescape") if isinstance(data, str) else data
            written = target.write(raw)
            if written != len(raw):
                raise RuntimeError(f"short stdin write: {written} of {len(raw)} bytes")
        except (BrokenPipeError, OSError):
            pass  # child closed stdin early — normal
        except Exception as exc:
            errors.append(exc)
        finally:
            try:
                target.close()
            except Exception:
                pass

    thread = threading.Thread(target=_write, daemon=True)
    proc._hermes_stdin_thread = thread
    thread.start()


def _popen_bash(cmd: list[str], stdin_data: Optional[str] = None) -> subprocess.Popen:
    """Spawn *cmd* with UTF-8 pipes and a hidden console window on Windows."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        creationflags=_CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    if stdin_data is not None:
        _pipe_stdin(proc, stdin_data)
    return proc


#: ``wslpath`` is one CLI call per distro, and the answer cannot change while a session runs.
#: Keyed by (exe, distro) so two Hermes profiles pointing at different distros stay apart.
_mount_root_cache: dict[tuple[str, str], str] = {}
_mount_root_lock = threading.Lock()


def _cached_mount_root(exe: str, distro: str) -> str:
    key = (exe, distro)
    with _mount_root_lock:
        cached = _mount_root_cache.get(key)
    if cached is not None:
        return cached
    try:
        root = wsl.mount_root(exe, distro)
    except Exception:
        logger.debug("WSL: wslpath probe failed for %s; assuming %s", distro, DEFAULT_MOUNT_ROOT,
                     exc_info=True)
        root = DEFAULT_MOUNT_ROOT
    with _mount_root_lock:
        _mount_root_cache[key] = root
    return root


class WslEnvironment(BaseEnvironment):
    """Run commands inside an existing WSL distro on this Windows host."""

    # A stopped distro boots on the first call; the snapshot bootstrap rides that same call.
    _snapshot_timeout = 60
    _stdin_mode = "pipe"
    # The core can pre-empt its password-prompt path for backends whose user is root inside a
    # sandbox (``BaseEnvironment._sudo_nopasswd_works``). A distro has a normal user and a
    # normal sudo, so the switch is deliberately left alone.

    def __init__(self, *, exe: str, distro: str, cwd: str = "~", timeout: int = 60,
                 user: Optional[str] = None, mount_root: Optional[str] = None):
        # Assigned before super() so a failing constructor still has a safe cleanup()/__del__.
        self._closed = True
        self._lock = threading.RLock()
        self._exe = exe
        self._distro = distro
        self._user = (user or "").strip() or None
        self._mount_root = mount_root if mount_root is not None else _cached_mount_root(exe, distro)
        super().__init__(cwd=to_posix_path(cwd, mount_root=self._mount_root), timeout=timeout)
        self._closed = False
        try:
            self.init_session()
        except Exception:
            self.cleanup()
            raise

    # --- identity ------------------------------------------------------------

    @property
    def distro(self) -> str:
        return self._distro

    @property
    def executable(self) -> str:
        return self._exe

    def translate(self, host_path: str) -> str:
        """Host path -> the path this distro sees (public so tests can pin the rule)."""
        return to_posix_path(host_path, mount_root=self._mount_root)

    # --- execution -----------------------------------------------------------

    def execute(self, command: str, cwd: str = "", **kwargs: Any) -> dict:
        """Translate a per-call cwd before handing the command to the base class.

        The base class only sees Linux paths after the first command (its cwd tracking reads
        them out of the shell), but the terminal tool can pass a fresh host path at any time.
        """
        if isinstance(cwd, str) and cwd:
            cwd = self.translate(cwd)
        result = super().execute(command, cwd=cwd, **kwargs)
        # The provider guide documents exit_code; the core reads returncode. Publish both.
        if "returncode" in result:
            result.setdefault("exit_code", result["returncode"])
        return result

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120,
                  stdin_data: Optional[str] = None):
        if self._closed:
            raise EnvironmentConnectionError(f"WSL environment for {self._distro!r} is closed")
        argv = [self._exe, "-d", self._distro]
        if self._user:
            argv.extend(["-u", self._user])
        # ``-e`` (exec) passes argv through verbatim. Do NOT use ``--``: that form runs the
        # command through a shell, which expands $VARS and re-parses quoting before bash sees
        # it, so the wrapper Hermes builds around every command arrives mangled (a quoted
        # assignment becomes empty, nested quotes raise "unexpected EOF").
        argv.append("-e")
        if login:
            # A login shell sources ~/.bash_logout on exit. Ubuntu's calls clear_console -q,
            # which exits 1 with no console attached; under set -e that becomes the shell's
            # status, so a write that succeeded reports a failure with an empty message.
            # SHLVL != 1 makes bash_logout skip that branch. It must be set INSIDE the script:
            # an env= on the Popen does not cross wsl.exe.
            cmd_string = "SHLVL=2\n" + cmd_string
        argv.extend(_bash_argv(cmd_string, login))
        return _popen_bash(argv, stdin_data)

    # --- teardown ------------------------------------------------------------

    def cleanup(self) -> None:
        """Nothing to release: the distro belongs to the user, not to this environment.

        Deliberately does not stop the distro — the user's other shells, services and containers
        share it, and Hermes stopping it on teardown would be a surprise in the middle of their
        work.
        """
        if not hasattr(self, "_lock"):
            return
        with self._lock:
            self._closed = True
