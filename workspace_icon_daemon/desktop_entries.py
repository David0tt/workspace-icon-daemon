"""Resolve compositor windows to installed XDG desktop entries."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from collections import defaultdict
from functools import lru_cache
from pathlib import Path


def _read_desktop_entry(path: Path) -> dict[str, str]:
    values = {}
    in_entry = False
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("["):
                if in_entry:
                    break
                in_entry = line == "[Desktop Entry]"
            elif in_entry and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values.setdefault(key, value.strip())
    except (OSError, UnicodeError):
        return {}
    return values


def _desktop_executable(command: str) -> str:
    try:
        arguments = shlex.split(command)
    except ValueError:
        return ""
    if arguments and Path(arguments[0]).name == "env":
        arguments = arguments[1:]
        while arguments and "=" in arguments[0] and not arguments[0].startswith("-"):
            arguments.pop(0)
        if arguments and arguments[0] == "--":
            arguments.pop(0)
    if arguments and not arguments[0].startswith(("-", "%")):
        return arguments[0]
    return ""


def _process_files(pid: int) -> tuple[Path | None, tuple[Path, ...]]:
    proc = Path("/proc") / str(pid)
    try:
        executable = (proc / "exe").readlink()
    except OSError:
        executable = None
    try:
        with (proc / "cmdline").open("rb") as command:
            arguments = os.fsdecode(command.read(64 * 1024).rstrip(b"\0")).split("\0")
    except OSError:
        arguments = []
    if executable and len(arguments) == 1:
        # Some programs replace their original argv with a single process title.
        # Recover the arguments when the title starts with the actual executable.
        prefix = f"{executable} "
        if arguments[0].startswith(prefix):
            try:
                arguments = [str(executable), *shlex.split(arguments[0][len(prefix):])]
            except ValueError:
                pass
    # Include argv[0] because some runtimes replace their process name with the
    # launcher's path. Script interpreters and Electron also name their payload.
    paths = tuple(dict.fromkeys(Path(arg) for arg in arguments if arg.startswith("/")))
    return executable, paths


class DesktopEntryIndex:
    def __init__(self, directories: list[Path]) -> None:
        self.icons: dict[str, str | None] = {}
        self._classes: dict[str, set[str]] = defaultdict(set)
        self._identifiers: dict[str, set[str]] = defaultdict(set)
        self._commands: dict[str, set[str]] = defaultdict(set)
        self._paths: dict[Path, str] = {}
        self._pacman = shutil.which("pacman")
        self._package_files = lru_cache(maxsize=256)(self._query_package_files)
        seen = set()
        for directory in directories:
            for path in sorted(directory.rglob("*.desktop")):
                relative_path = path.relative_to(directory)
                desktop_id = "-".join(relative_path.parts).removesuffix(".desktop")
                self._paths[path] = desktop_id
                if desktop_id in seen:
                    continue
                values = _read_desktop_entry(path)
                if not values:
                    continue
                seen.add(desktop_id)
                if (
                    values.get("Hidden") == "true"
                    or values.get("Type", "Application") != "Application"
                ):
                    continue
                self.icons[desktop_id] = values.get("Icon") or None
                self._identifiers[desktop_id.casefold()].add(desktop_id)
                if startup_class := values.get("StartupWMClass"):
                    self._classes[startup_class].add(desktop_id)
                    self._identifiers[startup_class.casefold()].add(desktop_id)
                if executable := _desktop_executable(values.get("Exec", "")):
                    executable_path = Path(executable)
                    self._commands[executable_path.name].add(desktop_id)
                    if executable_path.is_absolute():
                        self._commands[str(executable_path)].add(desktop_id)

    def resolve(
        self, identifiers: tuple[str, ...], pid: int | None = None
    ) -> str | None:
        for identifier in identifiers:
            if identifier in self.icons:
                return identifier

        for index, keys in (
            (self._classes, identifiers),
            (self._identifiers, tuple(name.casefold() for name in identifiers)),
            (self._commands, identifiers),
        ):
            matches = set().union(*(index.get(key, ()) for key in keys))
            if len(matches) == 1:
                return next(iter(matches))

        if not isinstance(pid, int) or pid <= 0:
            return None

        executable, arguments = _process_files(pid)
        payloads = [path for path in arguments if path != executable]
        matches = set().union(
            *(self._commands.get(str(path), ()) for path in payloads)
        )
        if not matches:
            scripts = (
                path for path in payloads
                if path.parent in (Path("/usr/bin"), Path("/usr/local/bin"))
                and os.access(path, os.X_OK)
            )
            matches = set().union(*(self._commands.get(path.name, ()) for path in scripts))
        if not matches and self._pacman:
            matches = self._entries_for_payloads(payloads)
        if not matches and executable:
            matches = self._commands.get(str(executable)) or self._commands.get(
                executable.name, set()
            )
        if matches:
            return next(iter(matches)) if len(matches) == 1 else None
        return None

    def _entries_for_payloads(self, payloads: list[Path]) -> set[str]:
        # Restrict package inference to installed libraries and application data.
        matches = set()
        for path in payloads:
            if not path.is_relative_to("/usr/lib") or ".." in path.parts:
                continue
            for desktop_path in self._package_files(path):
                desktop_id = self._paths.get(desktop_path)
                if desktop_id is not None and desktop_id in self.icons:
                    matches.add(desktop_id)
        return matches

    def _query_package_files(self, path: Path) -> tuple[Path, ...]:
        pacman = self._pacman
        if not pacman:
            return ()
        try:
            owner = subprocess.run(
                [pacman, "-Qoq", "--", str(path)],
                capture_output=True,
                text=True,
                check=True,
                timeout=1,
            ).stdout.splitlines()
            if len(owner) == 1:
                paths = subprocess.run(
                    [pacman, "-Qlq", "--", owner[0]],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=1,
                ).stdout.splitlines()
                return tuple(Path(name) for name in paths if name.endswith(".desktop"))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return ()
