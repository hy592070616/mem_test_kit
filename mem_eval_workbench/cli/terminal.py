"""Human-readable help and diagnostics for the public command line entrypoints."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import NoReturn, Protocol

from mem_eval.common.errors import ExitCode, MemEvalError
from mem_eval.common.logging_utils import redact_secrets


class _Writer(Protocol):
    def write(self, text: str, /) -> object: ...


def _style(text: str, code: str, stream: _Writer) -> str:
    if os.getenv("NO_COLOR") or os.getenv("TERM") == "dumb":
        return text
    if not getattr(stream, "isatty", lambda: False)():
        return text
    return f"\033[{code}m{text}\033[0m"


def _clean(text: str) -> str:
    return "".join(c for c in redact_secrets(text) if c.isprintable())


def _section(title: str, rows: list[tuple[str, str]], stream: _Writer) -> list[str]:
    if not rows:
        return []
    lines = ["", "  " + _style(title, "1", stream)]
    width = max(len(label) for label, _ in rows)
    stacked = shutil.get_terminal_size().columns < width + 42
    for label, description in rows:
        gap = "\n      " if stacked else " " * (width - len(label) + 3)
        lines.append(f"    {_style(label, '36', stream)}{gap}{description}")
    return lines


def _option(action: argparse.Action) -> tuple[str, str]:
    label = ", ".join(action.option_strings)
    if "--help" in action.option_strings:
        return label, "显示帮助"
    if action.nargs != 0:
        label += " PATH" if action.type is Path else " INT" if action.type is int else " VALUE"
    return label, action.help or ""


class CliParser(argparse.ArgumentParser):
    """Build the menu from the same actions that parse arguments."""

    commands: Mapping[str, str] = {}

    def _menu(self, stream: _Writer) -> str:
        commands = list(self.commands.items())
        required: list[tuple[str, str]] = []
        optional: list[tuple[str, str]] = []
        for action in self._actions:
            if action.nargs == argparse.PARSER and isinstance(action.choices, Mapping):
                commands.extend((key, sub.description or "") for key, sub in action.choices.items())
            elif action.option_strings and action.help != argparse.SUPPRESS:
                group = required if action.required else optional
                group.append(_option(action))

        heading = _style(self.prog, "1;36", stream)
        lines = ["", f"  {heading}   {self.description or ''}"]
        if commands:
            lines.append(f"  {self.prog} <命令> [参数]")
            lines.extend(_section("命令", commands, stream))
            lines.extend(["", f"  查看参数   {self.prog} {commands[0][0]} --help"])
        else:
            lines.extend(_section("必填参数", required, stream))
            lines.extend(_section("可选参数", optional, stream))
        return "\n".join(lines) + "\n\n"

    def format_help(self) -> str:
        return self._menu(sys.stdout)

    def print_help(self, file: _Writer | None = None) -> None:
        stream = file if file is not None else sys.stdout
        stream.write(self._menu(stream))

    def error(self, message: str) -> NoReturn:
        if not sys.stderr.isatty():
            super().error(message)
        missing = "the following arguments are required: "
        if message.startswith(missing):
            fields = message.removeprefix(missing)
            message = "请选择命令" if fields in {"action", "command"} else f"缺少必填参数 {fields}"
        elif message.startswith("unrecognized arguments: "):
            message = "无法识别的参数 " + message.removeprefix("unrecognized arguments: ")
        _diagnostic(self.prog, message, ExitCode.CONFIG_ERROR)
        self.exit(ExitCode.CONFIG_ERROR)


def _diagnostic(command: str, message: str, code: int) -> None:
    if not sys.stderr.isatty():
        sys.stderr.write(f"error: {redact_secrets(message)}\n")
        return
    titles: dict[int, str] = {
        ExitCode.CONFIG_ERROR: "参数或配置错误",
        ExitCode.LOCK_CONFLICT: "锁冲突",
    }
    title = titles.get(code, "执行失败")
    sys.stderr.write(f"\n  {_style(title, '1;31', sys.stderr)}   {_clean(message)}\n")
    if code == ExitCode.CONFIG_ERROR:
        sys.stderr.write(f"  查看参数   {command} --help\n")
    sys.stderr.write("\n")


def failure(command: str, exc: Exception) -> int:
    """Print a diagnostic without changing the exit code contract."""
    if isinstance(exc, MemEvalError):
        code = exc.exit_code
    elif isinstance(exc, ValueError):
        code = int(ExitCode.CONFIG_ERROR)
    else:
        code = int(ExitCode.RUNTIME_ERROR)
    _diagnostic(command, str(exc), code)
    return int(code)


def notice(title: str, detail: str, *, code: int = 0) -> None:
    """Keep optional progress and report links off machine-readable streams."""
    if not sys.stderr.isatty():
        return
    color = {0: "1;32", 3: "1;33"}.get(code, "1;31")
    sys.stderr.write(f"  {_style(title, color, sys.stderr)}   {_clean(detail)}\n")
