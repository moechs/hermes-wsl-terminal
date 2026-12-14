"""Registration and classification for the ``wsl`` terminal backend.

The provider is what makes ``terminal.backend: wsl`` a first-class selection: the setup
picker, the dashboard probe, ``hermes status``, the system-prompt environment hints and the
approval layer all read these attributes instead of a hardcoded name list. Declaring them
here is what keeps commands that run in a Linux distro from being described to the model as
a Windows shell.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, Optional

from agent.terminal_env_provider import TerminalEnvironmentProvider

from . import wsl
from .config import ENV_DISTRO, ENV_USER, match_distro, resolve_distro

logger = logging.getLogger(__name__)


class WslProvider(TerminalEnvironmentProvider):
    """Run Hermes terminal tools inside an existing WSL distro."""

    name = "wsl"
    display_name = "WSL distro"
    # Commands run in Linux, inside the distro's own filesystem: host OS, home and cwd hints
    # must not reach the prompt.
    is_remote = True
    # But it is not a container: the distro shares this machine's drives at /mnt/<drive>, the
    # project files are the same files, and there is no disposable sandbox to reason about.
    # Keeping this False is what lets the host cwd pass through and be translated, instead of
    # the core substituting a container-side default.
    is_container = False

    @property
    def skip_container_guards(self) -> bool:
        # A distro is the user's real machine, not a throwaway sandbox: destructive-command
        # approval stays on. Explicit rather than inherited, so a future default cannot flip it.
        return False

    @property
    def description(self) -> str:
        return ("Run commands inside an existing WSL distro (bash on Linux), over the same "
                "files Windows sees at /mnt/<drive>.")

    @property
    def env_description(self) -> str:
        return "a Linux shell inside a WSL distro on this Windows host (Windows drives are at /mnt/<drive>)"

    @property
    def default_cwd(self) -> Optional[str]:
        """Start commands in the distro user's own home, never the generic ``/root``.

        Hermes' fallback for a backend that declares nothing is ``/root``, which is a
        root-owned 0700 directory: a normal distro user cannot enter it, so the wrapper's
        ``cd`` fails and every command runs in ``/`` with a cwd-fallback warning. ``~``
        is expanded inside the distro by the shell, which is exactly the home we want.
        """
        return "~"

    # --- availability --------------------------------------------------------

    def _resolve(self) -> Optional[str]:
        if sys.platform != "win32":
            return None
        try:
            return wsl.resolve_wsl()
        except wsl.WslError:
            return None

    def is_available(self) -> bool:
        """Cheap enough for UI paints: platform and file checks only, no subprocess."""
        return self._resolve() is not None

    def check_requirements(self, config: dict[str, Any]) -> bool:
        if sys.platform != "win32":
            logger.error("The wsl backend runs a WSL distro, which is Windows-only; this host "
                         "reports platform %r.", sys.platform)
            return False
        try:
            exe = wsl.resolve_wsl()
        except wsl.WslError as exc:
            logger.error("wsl backend selected but the CLI was not found: %s", exc)
            return False
        try:
            distros = wsl.list_distros(exe)
        except Exception as exc:
            logger.error("wsl backend selected, but `%s -l -q` failed (%s). Run "
                         "`wsl --install` or `wsl --update`, then retry.", exe, exc)
            return False
        if not distros:
            logger.error("wsl backend selected, but no distro is installed. Install one with "
                         "`wsl --install -d Ubuntu`, then retry.")
            return False
        wanted = (os.environ.get(ENV_DISTRO) or "").strip()
        chosen = None
        if wanted:
            chosen = match_distro(wanted, distros)
            if chosen is None:
                logger.error("wsl backend selected with distro %r, but this host has: %s",
                             wanted, ", ".join(distros))
                return False
        user = (os.environ.get(ENV_USER) or "").strip()
        if user:
            picked = chosen or resolve_distro("", distros, wsl.default_distro(exe))
            try:
                ok = wsl.user_exists(exe, picked, user)
            except Exception as exc:
                logger.error("wsl backend selected with HERMES_WSL_USER=%r, but the check failed: %s",
                             user, exc)
                return False
            if not ok:
                logger.error("wsl backend selected with HERMES_WSL_USER=%r, but distro %r has no such user",
                             user, picked)
                return False
        logger.info("wsl backend ready: %s (distros: %s)", exe, ", ".join(distros))
        return True

    def probe(self) -> tuple[str, str]:
        if sys.platform != "win32":
            return ("unavailable", "A WSL distro is a Windows-only backend.")
        try:
            exe = wsl.resolve_wsl()
        except wsl.WslError as exc:
            return ("needs_setup", str(exc))
        try:
            distros = wsl.list_distros(exe, timeout=5)
        except Exception:
            return ("unavailable", f"{exe} did not answer `-l -q`.")
        if not distros:
            return ("needs_setup", "No distro is installed — `wsl --install -d Ubuntu`.")
        requested = (os.environ.get(ENV_DISTRO) or "").strip()
        if requested:
            chosen = match_distro(requested, distros)
            if chosen is None:
                return ("needs_setup",
                        f"distro {requested!r} is not installed — this host has: {', '.join(distros)}.")
        else:
            try:
                chosen = resolve_distro("", distros, wsl.default_distro(exe, timeout=5))
            except Exception:
                chosen = distros[0]
        user = (os.environ.get(ENV_USER) or "").strip()
        if user:
            try:
                exists = wsl.user_exists(exe, chosen, user, timeout=5)
            except Exception:
                return ("needs_setup", f"could not check user {user!r} in distro {chosen!r}.")
            if not exists:
                return ("needs_setup", f"user {user!r} does not exist in distro {chosen!r}.")
        return ("ready", f"running in {chosen}")

    def setup_instructions(self) -> list[str]:
        lines = [
            "The wsl backend runs commands in a distro you already have; it does not install one.",
            "Pick the distro with the HERMES_WSL_DISTRO environment variable (default: the "
            "distro `wsl` itself starts with, usually your default one).",
            "Set HERMES_WSL_USER to run as a different user than the distro's default.",
            "Windows drives are visible inside the distro at /mnt/<drive>, so a host path such "
            "as C:\\Users\\me\\proj is translated automatically.",
        ]
        return lines

    def doctor_checks(self) -> list[tuple[bool, str, str]]:
        rows: list[tuple[bool, str, str]] = []
        exe = self._resolve()
        if exe is None:
            detail = ("only available on Windows" if sys.platform != "win32"
                      else "wsl.exe not found — run `wsl --install`")
            return [(False, "WSL backend", detail)]
        rows.append((True, "wsl.exe", exe))
        try:
            reported = wsl.version(exe)
        except Exception:
            reported = ""
        if reported:
            rows.append((True, "WSL version", reported))
        try:
            distros = wsl.list_distros(exe)
        except Exception as exc:
            return rows + [(False, "WSL distros", f"`-l -q` failed: {exc}")]
        if not distros:
            return rows + [(False, "WSL distros", "none installed — `wsl --install -d Ubuntu`")]
        rows.append((True, "WSL distros", ", ".join(distros)))
        requested = (os.environ.get(ENV_DISTRO) or "").strip()
        try:
            chosen = resolve_distro(requested, distros,
                                    None if requested else wsl.default_distro(exe))
        except Exception:
            chosen = distros[0] if not requested else match_distro(requested, distros)
        if chosen is None:
            rows.append((False, "WSL backend distro",
                         f"{requested} is not installed — this host has: {', '.join(distros)}"))
            return rows
        rows.append((True, "WSL backend distro", f"{chosen} ({ENV_DISTRO} overrides)"))
        user = (os.environ.get(ENV_USER) or "").strip()
        if user:
            try:
                ok = wsl.user_exists(exe, chosen, user)
            except Exception as exc:
                ok, detail = False, f"could not check user {user!r}: {exc}"
            else:
                detail = f"{user} exists in {chosen}" if ok else f"{user} does not exist in {chosen}"
            rows.append((ok, "WSL backend user", detail))
        return rows

    # --- environment construction -------------------------------------------

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default",
                           image: Optional[str] = None, container_config: Optional[dict] = None,
                           **kwargs: Any):
        exe = wsl.resolve_wsl()
        distros = wsl.list_distros(exe)
        if not distros:
            raise wsl.WslError("no WSL distro is installed; run `wsl --install -d Ubuntu` first")
        requested = (os.environ.get(ENV_DISTRO) or "").strip()
        distro = resolve_distro(requested, distros,
                                None if requested else wsl.default_distro(exe))
        if distro is None:
            raise wsl.WslError(
                f"WSL distro {requested!r} is not installed; this host has: {', '.join(distros)}")
        user = (os.environ.get(ENV_USER) or "").strip() or None
        if user and not wsl.user_exists(exe, distro, user):
            raise wsl.WslError(f"WSL user {user!r} does not exist in distro {distro!r}")
        from .environment import WslEnvironment
        return WslEnvironment(exe=exe, distro=distro, cwd=cwd or "~",
                              timeout=timeout, user=user)
