from __future__ import annotations

import asyncio
import atexit
import ctypes
import os
import re
import shlex
import shutil
import signal
import site
import sys
import tempfile
import termios
import threading
import traceback
import typing as T
from glob import glob
from shutil import which
from string import ascii_letters
from subprocess import PIPE
from subprocess import Popen
from types import ModuleType

import gdb

directory, file = os.path.split(__file__)
directory = os.path.expanduser(directory)
directory = os.path.abspath(directory)
venv_path = os.path.join(directory, ".venv")
if os.path.exists(venv_path):
    sys.path.append(directory)
    site_pkgs_path = glob(os.path.join(venv_path, "lib/*/site-packages"))[0]
    site.addsitedir(site_pkgs_path)
else:
    try:
        import prompt_toolkit

        del prompt_toolkit
    except ImportError:
        print("Failed to find prompt_toolkit and venv is not found")
        sys.exit(1)


ORIGINAL_TERMINAL_STATE: list[T.Any] | None = None
try:
    ORIGINAL_TERMINAL_STATE = termios.tcgetattr(sys.stdin.fileno())
except Exception:
    pass

from prompt_toolkit import PromptSession
from prompt_toolkit import print_formatted_text
from prompt_toolkit.application import Application
from prompt_toolkit.application import get_app_or_none
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.completion import Completer
from prompt_toolkit.completion import Completion
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.formatted_text import fragment_list_width
from prompt_toolkit.formatted_text import to_formatted_text
from prompt_toolkit.history import History
from prompt_toolkit.key_binding import KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import Output
from prompt_toolkit.output import create_output
from prompt_toolkit.shortcuts import CompleteStyle
from prompt_toolkit.utils import get_cwidth

# global variables
HAS_FZF = which("fzf") is not None
# The fzf process running now, if any
FZF_PROCESS: Popen | None = None
MULTI_LINE_COMMANDS = {"commands", "if", "while", "py", "python", "define", "document"}
# This sucks, but there's not a GDB API for checking dont-repeat now.
# I just collect some common used commands which should not be repeated.
# If you have some user-define function, add your command into the list manually.
# If you found a command should/shouldn't in this list, please let me know on the issue page, thanks!
DONT_REPEAT: set[str] = {
    # original GDB
    "attach",
    "run",
    "r",
    "detach",
    "help",
    "complete",
    "quit",
    "q",
    # for GEF
    "theme",
    "canary",
    "functions",
    "gef",
    "tmux-setup",
} | MULTI_LINE_COMMANDS

FZF_BASE_OPTS = (
    "--style=full",
    "--bind=tab:down",
    "--bind=btab:up",
    "--cycle",
    "--exit-0",
    "--tiebreak=index",
    "--no-multi",
    "--height=40%",
    "--layout=reverse",
)

FZF_RUN_OPTS = FZF_BASE_OPTS + ("--select-1",)

# Circle symbols for breakpoint status
CIRCLE_ENABLED = "\u25cf"  # ● Filled circle
CIRCLE_DISABLED = "\u25cb"  # ○ Empty circle


# ANSI color helper functions
def ansi_reset(text: str) -> str:
    """Wrap text with ANSI reset code."""
    return f"\033[0m{text}\033[0m"


def ansi_bold(text: str) -> str:
    """Wrap text with ANSI bold code."""
    return f"\033[1m{text}\033[0m"


def ansi_gray(text: str) -> str:
    """Wrap text with ANSI gray/dark color code."""
    return f"\033[90m{text}\033[0m"


def ansi_red(text: str) -> str:
    """Wrap text with ANSI red color code."""
    return f"\033[91m{text}\033[0m"


def ansi_green(text: str) -> str:
    """Wrap text with ANSI green color code."""
    return f"\033[92m{text}\033[0m"


def ansi_yellow(text: str) -> str:
    """Wrap text with ANSI yellow color code."""
    return f"\033[93m{text}\033[0m"


def ansi_blue(text: str) -> str:
    """Wrap text with ANSI blue color code."""
    return f"\033[94m{text}\033[0m"


FZF_PRVIEW_WINDOW_OPTS = (
    "--preview-window",
    "right:55%:wrap",
)

REAL_GDB_MODULE = gdb

try:
    from geprc import BINDINGS  # ty: ignore[unresolved-import]
    from geprc import DONT_REPEAT as USER_DONT_REPEAT  # ty: ignore[unresolved-import]

    DONT_REPEAT = DONT_REPEAT.union(USER_DONT_REPEAT)
except ImportError:
    from prompt_toolkit.key_binding import KeyBindings

    BINDINGS = KeyBindings()


def handle_sigterm(signum: int, frame: T.Any) -> None:
    """
    When reading input with Python API, GDB somehow handle SIGTERM weirdly.
    This is a workaround to make sure `pkill gdb` can terminate GDB properly.
    """
    if ORIGINAL_TERMINAL_STATE is not None:
        # Restore the original terminal state to avoid terminal messed up
        try:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSAFLUSH, ORIGINAL_TERMINAL_STATE)
        except Exception:
            pass
    gdb.execute("quit", to_string=True)


# function for logging
def print_colored(s: str, color: str, ansi_color: int) -> None:
    app = get_app_or_none()
    if app is None or (BRIDGE is not None and BRIDGE.tui_active()):
        # Through GDB, so that in TUI mode it goes to the command window, after the
        # prompt being edited if any
        gdb.write(f"{'' if app is None else chr(10)}\033[38;5;{ansi_color}m{s}\033[0m\n")
        gdb.flush()
    else:
        # Above the prompt being edited
        print_formatted_text(FormattedText([(color, s)]), file=sys.__stdout__)


def print_info(s: str) -> None:
    print_colored(s, "#00FFFF", 51)


def print_warning(s: str) -> None:
    print_colored(s, "#FFCC00", 220)


def common_prefix(m: list[str]) -> str:
    """
    Given a list of strings, returns the longest common leading component
    """
    if not m:
        return ""
    s1 = min(m)
    s2 = max(m)
    for i, c in enumerate(s1):
        if c != s2[i]:
            return s1[:i]
    return s1


if hasattr(gdb, "execute_mi"):  # This feature is only available in GDB 14.1 or later

    def get_gdb_completes(query: str) -> list[str]:
        return gdb.execute_mi("-complete", query)["matches"]  # ty: ignore[invalid-return-type]
else:

    def get_gdb_completes(query: str) -> list[str]:
        completions_limit = T.cast(int, gdb.parameter("max-completions"))
        if completions_limit == -1:
            completions_limit = 0xFFFFFFFF
        if completions_limit == 0:
            return []
        if query.strip() and query[-1].isspace():
            # fuzzing all possible commands if the text before cursor endswith space
            all_completions = []
            for c in ascii_letters + "_-":
                if completions_limit <= 0:
                    break
                completions = gdb.execute(f"complete {query + c}", to_string=True).splitlines()[
                    :completions_limit
                ]
                all_completions.extend(completions)
                completions_limit -= len(completions)
        else:
            all_completions = gdb.execute(f"complete {query}", to_string=True).splitlines()[
                :completions_limit
            ]

        return all_completions


def safe_get_help_docs(command: str) -> str | None:
    """
    A wrapper for gdb.execute('help <command>', to_string=True), but return None if gdb raise an exception.
    """
    try:
        return gdb.execute(f"help {command}", to_string=True).strip()
    except gdb.error:
        return None


def should_get_help_docs(completion: str) -> bool:
    """
    Check if we need to get help docs for another completion that generated by same command.
    """
    if " " not in completion.strip():
        return True
    parent_command, _ = completion.rsplit(maxsplit=1)
    return safe_get_help_docs(parent_command) != safe_get_help_docs(completion)


def get_gdb_completion_and_status(query: str) -> tuple[list[str], bool]:
    """
    Return all possible completions and whether we need to get help docs for all completions.
    """
    all_completions = get_gdb_completes(query)
    # peek the first completion
    should_get_all_help_docs = False
    if all_completions:
        should_get_all_help_docs = should_get_help_docs(all_completions[0])
    return all_completions, should_get_all_help_docs


def create_fzf_process(
    query: str,
    preview: str | None = "",
    *,
    use_select_1: bool = False,
    extra_opts: tuple[str, ...] = (),
) -> Popen:
    """
    Create a fzf process with given query and preview command.

    Args:
        query: The initial query string for fzf.
        preview: The preview command. If None or empty, no preview is shown.
        use_select_1: If True, use --select-1 to auto-select when only one match.
        extra_opts: Additional fzf options to append to the command.
    """
    global FZF_PROCESS
    if not HAS_FZF:
        raise ValueError("fzf is not installed")
    if query.startswith("!"):
        # ! in the beginning of query means we want to run the command directly for fzf
        query = "^" + query
    custom_run_opts: str = gdb.parameter("fzf-run-opts")  # ty: ignore[invalid-assignment]
    if custom_run_opts:
        run_opts = tuple(shlex.split(custom_run_opts))
    elif use_select_1:
        run_opts = FZF_RUN_OPTS
    else:
        run_opts = FZF_BASE_OPTS
    cmd = ("fzf",) + run_opts + extra_opts + ("--query", query)
    if preview:
        custom_preview_opts: str = gdb.parameter("fzf-preview-opts")  # ty: ignore[invalid-assignment]
        preview_opts = (
            tuple(shlex.split(custom_preview_opts))
            if custom_preview_opts
            else FZF_PRVIEW_WINDOW_OPTS
        )
        cmd += preview_opts
        cmd += ("--preview", preview)
    FZF_PROCESS = Popen(cmd, stdin=PIPE, stdout=PIPE, text=True, encoding="utf-8")
    return FZF_PROCESS


def create_preview_fifos() -> tuple[str, str]:
    """
    Create a temporary directory and two FIFOs in it, return the paths of these FIFOs.

    This is modified from:
    https://github.com/infokiller/config-public/blob/652b4638a0a0ffed9743fa9e0ad2a8d4e4e90572/.config/ipython/profile_default/startup/ext/fzf_history.py#L128
    """
    fifo_dir = tempfile.mkdtemp(prefix="gep_tab_fzf_")
    fifo_input_path = os.path.join(fifo_dir, "input")
    fifo_output_path = os.path.join(fifo_dir, "output")
    os.mkfifo(fifo_input_path)
    os.mkfifo(fifo_output_path)
    atexit.register(shutil.rmtree, fifo_dir)
    return fifo_input_path, fifo_output_path


def run_in_terminal_synced(event: KeyPressEvent, func: T.Callable[[], None]) -> None:
    """
    Run `func` with `run_in_terminal`. In TUI mode, what it draws goes behind the
    back of curses, so then hand the line back to GDB to repaint the screen.
    """

    async def run() -> None:
        await run_in_terminal(func)
        if BRIDGE is not None and BRIDGE.tui_active() and not event.app.is_done:
            event.app.exit(result=LineAction.of(event.app.current_buffer, refresh=True))

    event.app.create_background_task(run())


def fzf_reverse_search(event: KeyPressEvent) -> None:
    """Reverse search history with fzf."""

    def _fzf_reverse_search() -> None:
        # run_in_terminal will hide the prompt, we show the prompt while running fzf
        # so user can see the original prompt while selecting completions, which is more user-friendly
        event.app.renderer.render(event.app, event.app.layout, is_done=True)

        p = create_fzf_process(event.app.current_buffer.document.text_before_cursor)
        visited = set()
        for cmd in reversed(event.app.current_buffer.history.get_strings()):
            if cmd and cmd not in visited:
                visited.add(cmd)
                p.stdin.write(cmd + "\n")  # ty: ignore[unresolved-attribute]
        stdout, _ = p.communicate()
        if stdout:
            event.app.current_buffer.document = Document()  # clear buffer
            event.app.current_buffer.insert_text(stdout.strip())

        # remove the prompt we showed after running fzf
        event.app.output.cursor_up(T.cast(str, gdb.parameter("prompt")).count("\n") + 1)
        event.app.renderer.erase()

    run_in_terminal_synced(event, _fzf_reverse_search)


def fzf_tab_autocomplete(event: KeyPressEvent) -> None:
    """
    Tab autocomplete with fzf.
    """

    def _fzf_tab_autocomplete() -> None:
        target_text = (
            event.app.current_buffer.document.text_before_cursor.lstrip()
        )  # Ignore leading whitespaces
        all_completions, should_get_all_help_docs = get_gdb_completion_and_status(target_text)
        if not all_completions:
            return

        # run_in_terminal will hide the prompt, we show the prompt while running fzf
        # so user can see the original prompt while selecting completions, which is more user-friendly
        event.app.renderer.render(event.app, event.app.layout, is_done=True)

        prefix = common_prefix([common_prefix(all_completions), target_text])
        # TODO/FIXME: qeury might not be the expected one, e.g.
        # (gdb) complete b fun
        # b foo::B::func()
        # b funlockfile
        # The query should be "fun", but using the longest common prefix and split by non-word characters
        # We get "f" as the query
        # TODO/FIXME: For debugging C++/Rust code, we need more complex regex to get the more accurate query
        # Note: The behaviour might be different from different gdb versions
        query = re.split(r"\W+", prefix)[-1]
        if prefix:
            completion_idx = len(prefix) - len(query)
        else:
            completion_idx = 0
        p = create_fzf_process(
            query, FZF_PRVIEW_CMD if should_get_all_help_docs else None, use_select_1=True
        )
        completion_help_docs = {}
        for i, completion in enumerate(all_completions):
            if prefix.endswith("'" + query) and not completion.endswith("'"):
                # This is a heuristic to fix the weird behavior of gdb's `complete` command:
                # (gdb) complete p 'm
                # ...
                # p 'main
                p.stdin.write(  # ty: ignore[unresolved-attribute]
                    completion[completion_idx:] + "'" + "\n"
                )
            else:
                p.stdin.write(  # ty: ignore[unresolved-attribute]
                    completion[completion_idx:] + "\n"
                )
            if should_get_all_help_docs:
                completion_help_docs[i] = safe_get_help_docs(completion)
        t = FzfTabCompletePreviewThread(FIFO_INPUT_PATH, FIFO_OUTPUT_PATH, completion_help_docs)
        t.start()
        stdout, _ = p.communicate()
        t.stop()
        if stdout:
            # We might need to delete some characters before cursor if prefix + query != target_text
            event.app.current_buffer.delete_before_cursor(len(target_text) - len(prefix))
            stdout = stdout.rstrip()
            if (
                target_text.startswith(prefix + "'")
                and not stdout.startswith("'")
                and stdout.endswith("'")
            ):
                # This is a heuristic to fix the weird behavior of gdb's `complete` command:
                # (gdb) complete b 'm
                # ...
                # b main'
                # Note: The behaviour might be different from different gdb versions
                stdout = "'" + stdout
            event.app.current_buffer.insert_text(stdout[len(query) :].rstrip())

        # remove the prompt we showed after running fzf
        event.app.output.cursor_up(T.cast(str, gdb.parameter("prompt")).count("\n") + 1)
        event.app.renderer.erase()

    run_in_terminal_synced(event, _fzf_tab_autocomplete)


class FzfTabCompletePreviewThread(threading.Thread):
    """
    A thread for previewing help docs of selected completion with fzf.

    This is modified from:
    https://github.com/infokiller/config-public/blob/master/.config/ipython/profile_default/startup/ext/fzf_history.py#L72
    """

    def __init__(
        self, fifo_input_path: str, fifo_output_path: str, completion_help_docs: dict, **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.fifo_input_path = fifo_input_path
        self.fifo_output_path = fifo_output_path
        self.completion_help_docs = completion_help_docs
        self.is_done = threading.Event()

    def run(self) -> None:
        while not self.is_done.is_set():
            with open(self.fifo_input_path, encoding="utf-8") as fifo_input:
                while not self.is_done.is_set():
                    data = fifo_input.read()
                    if len(data) == 0:
                        break
                    with open(self.fifo_output_path, "w", encoding="utf-8") as fifo_output:
                        try:
                            idx = int(data)
                        except ValueError:
                            continue
                        help_doc = self.completion_help_docs.get(idx)
                        if help_doc is not None:
                            fifo_output.write(help_doc)

    def stop(self) -> None:
        self.is_done.set()
        with open(self.fifo_input_path, "w", encoding="utf-8") as f:
            f.close()
        self.join()


class BreakpointInfo:
    """Structured information about a GDB breakpoint."""

    __slots__ = (
        "number",
        "enabled",
        "location",
        "bp_type",
        "temporary",
        "hit_count",
        "condition",
        "expression",
        "pending",
        "what",
    )

    def __init__(self, bp: gdb.Breakpoint) -> None:
        self.number: int = bp.number
        self.enabled: bool = bp.enabled
        self.location: str | None = bp.location
        self.bp_type: int = bp.type
        self.temporary: bool = bp.temporary
        self.hit_count: int = bp.hit_count
        self.condition: str | None = bp.condition
        self.expression: str | None = bp.expression
        self.pending: bool = bp.pending
        self.what: str | None = self._fetch_catchpoint_what() if self.location is None else None

    def _fetch_catchpoint_what(self) -> str | None:
        """Fetch the 'what' field for catchpoints from 'info breakpoint'."""
        try:
            output = gdb.execute(f"info breakpoint {self.number}", to_string=True)
            for line in output.splitlines():
                if not line or not line[0].isdigit():
                    continue
                fields = line.split()
                if len(fields) >= 5 and fields[1] == "catchpoint":
                    # Extract what: take content before the first comma (handling quoted strings)
                    what_part = " ".join(fields[4:])
                    # Find first comma not inside quotes
                    in_quotes = False
                    for i, c in enumerate(what_part):
                        if c == '"':
                            in_quotes = not in_quotes
                        elif c == "," and not in_quotes:
                            return what_part[:i].strip()
                    return what_part.strip()
        except gdb.error:
            pass
        return None

    @property
    def display_location(self) -> str:
        """Get the display location (location, expression, or what)."""
        return self.location or self.expression or self.what or "<unknown>"

    @property
    def bp_type_name(self) -> str:
        """Get the human-readable name for the breakpoint type."""
        type_names = {
            gdb.BP_BREAKPOINT: "breakpoint",
            gdb.BP_WATCHPOINT: "watchpoint",
            gdb.BP_HARDWARE_WATCHPOINT: "hardware watchpoint",
            gdb.BP_READ_WATCHPOINT: "read watchpoint",
            gdb.BP_ACCESS_WATCHPOINT: "access watchpoint",
            gdb.BP_CATCHPOINT: "catchpoint",
        }
        return type_names.get(self.bp_type, "unknown")


def format_breakpoint_for_fzf(bp: gdb.Breakpoint) -> str:
    """
    Format a breakpoint for fzf display.

    Format: CIRCLE [NUM] DISPLAY_LOCATION
    """
    circle = ansi_red(CIRCLE_ENABLED) if bp.enabled else ansi_gray(CIRCLE_DISABLED)
    info = BreakpointInfo(bp)
    return f"{circle} [{bp.number}] {info.display_location}"


def get_breakpoint_preview(bp_num: int) -> str:
    """
    Get a colorized preview string for a breakpoint.

    Args:
        bp_num: The breakpoint number.

    Returns:
        A colorized string with detailed breakpoint information.
    """
    breakpoints = gdb.breakpoints() or []
    for bp in breakpoints:
        if bp.number == bp_num:
            info = BreakpointInfo(bp)
            lines = []
            status = ansi_green("Enabled") if info.enabled else ansi_red("Disabled")
            header = ansi_bold(f"Breakpoint {info.number}")
            lines.append(f"{header}: {status}")
            lines.append("")
            if info.location:
                lines.append(f"{ansi_blue('Location:')} {info.location}")
            if info.expression:
                lines.append(f"{ansi_blue('Expression:')} {info.expression}")
            if info.what:
                lines.append(f"{ansi_blue('What:')} {info.what}")
            if info.condition:
                lines.append(f"{ansi_blue('Condition:')} {info.condition}")
            lines.append(f"{ansi_blue('Hit count:')} {info.hit_count}")
            if info.temporary:
                lines.append(f"{ansi_yellow('Temporary:')} Yes")
            if info.pending:
                lines.append(f"{ansi_yellow('Pending:')} Yes")
            lines.append(f"{ansi_blue('Type:')} {info.bp_type_name}")
            return "\n".join(lines)
    return "Breakpoint not found"


class FzfBreakpointPreviewThread(threading.Thread):
    """
    A thread for previewing breakpoint details with fzf.
    """

    def __init__(self, fifo_input_path: str, fifo_output_path: str, **kwargs: T.Any) -> None:
        super().__init__(**kwargs)
        self.fifo_input_path = fifo_input_path
        self.fifo_output_path = fifo_output_path
        self.is_done = threading.Event()

    def run(self) -> None:
        while not self.is_done.is_set():
            with open(self.fifo_input_path, encoding="utf-8") as fifo_input:
                while not self.is_done.is_set():
                    data = fifo_input.read()
                    if len(data) == 0:
                        break
                    with open(self.fifo_output_path, "w", encoding="utf-8") as fifo_output:
                        bp_num = parse_bp_number_from_fzf_output(data)
                        if bp_num is not None:
                            preview = get_breakpoint_preview(bp_num)
                            fifo_output.write(preview)

    def stop(self) -> None:
        self.is_done.set()
        with open(self.fifo_input_path, "w", encoding="utf-8") as f:
            f.close()
        self.join()


def parse_bp_number_from_fzf_output(output: str) -> int | None:
    """
    Parse breakpoint number from fzf output.

    Expected format: "CIRCLE [NUM] DISPLAY_LOCATION"
    """
    start = output.find("[")
    if start == -1:
        return None
    end = output.find("]", start + 1)
    if end == -1:
        return None
    num_part = output[start + 1 : end]
    if num_part.isdigit():
        return int(num_part)
    return None


def fzf_toggle_breakpoint(event: KeyPressEvent) -> None:
    """Toggle the enabled/disabled status of a breakpoint using fzf."""

    def _fzf_toggle_breakpoint() -> None:
        breakpoints = gdb.breakpoints() or []
        if not breakpoints:
            print_warning("No breakpoints set.")
            return

        # Show prompt while running fzf
        event.app.renderer.render(event.app, event.app.layout, is_done=True)

        # Create FIFOs for preview
        fifo_input, fifo_output = create_preview_fifos()
        preview_cmd = f"echo {{}} > {fifo_input}\ncat {fifo_output}"

        # Use --nth to restrict search to NUM and LOCATION fields (skip circle)
        p = create_fzf_process(
            "",
            preview_cmd,
            use_select_1=False,
            extra_opts=("--ansi", "--nth=2.."),
        )

        for bp in breakpoints:
            if bp.number < 0:
                continue
            line = format_breakpoint_for_fzf(bp)
            p.stdin.write(line + "\n")  # ty: ignore[unresolved-attribute]

        t = FzfBreakpointPreviewThread(fifo_input, fifo_output)
        t.start()
        stdout, _ = p.communicate()
        t.stop()

        if stdout:
            bp_num = parse_bp_number_from_fzf_output(stdout.strip())
            if bp_num is not None:
                for bp in gdb.breakpoints() or []:
                    if bp.number == bp_num:
                        new_state = not bp.enabled
                        bp.enabled = new_state
                        state_str = "enabled" if new_state else "disabled"
                        print_info(f"Breakpoint {bp_num} {state_str}.")
                        break

        # Remove the prompt we showed after running fzf
        event.app.output.cursor_up(T.cast(str, gdb.parameter("prompt")).count("\n") + 1)
        event.app.renderer.erase()

    run_in_terminal_synced(event, _fzf_toggle_breakpoint)


def fzf_delete_breakpoint(event: KeyPressEvent) -> None:
    """Delete a breakpoint using fzf."""

    def _fzf_delete_breakpoint() -> None:
        breakpoints = gdb.breakpoints() or []
        if not breakpoints:
            print_warning("No breakpoints set.")
            return

        # Show prompt while running fzf
        event.app.renderer.render(event.app, event.app.layout, is_done=True)

        # Create FIFOs for preview
        fifo_input, fifo_output = create_preview_fifos()
        preview_cmd = f"echo {{}} > {fifo_input}\ncat {fifo_output}"

        # Use --nth to restrict search to NUM and LOCATION fields (skip circle)
        p = create_fzf_process(
            "",
            preview_cmd,
            use_select_1=False,
            extra_opts=("--ansi", "--nth=2.."),
        )

        for bp in breakpoints:
            if bp.number < 0:
                continue
            line = format_breakpoint_for_fzf(bp)
            p.stdin.write(line + "\n")  # ty: ignore[unresolved-attribute]

        t = FzfBreakpointPreviewThread(fifo_input, fifo_output)
        t.start()
        stdout, _ = p.communicate()
        t.stop()

        if stdout:
            bp_num = parse_bp_number_from_fzf_output(stdout.strip())
            if bp_num is not None:
                gdb.execute(f"delete {bp_num}")
                print_info(f"Breakpoint {bp_num} deleted.")

        # Remove the prompt we showed after running fzf
        event.app.output.cursor_up(T.cast(str, gdb.parameter("prompt")).count("\n") + 1)
        event.app.renderer.erase()

    run_in_terminal_synced(event, _fzf_delete_breakpoint)


class UserParameter(gdb.Parameter):
    gep_loaded = False

    def __init__(
        self,
        name: str,
        default_value: T.Any,
        set_show_doc: str,
        parameter_class: int,
        help_doc: str = "",
        enum_sequence: T.Sequence | None = None,
    ) -> None:
        self.set_show_doc = set_show_doc
        self.set_doc = f"Set {self.set_show_doc}."
        self.show_doc = f"Show {self.set_show_doc}."
        self.__doc__ = help_doc.strip() or None
        if enum_sequence:
            super().__init__(name, gdb.COMMAND_NONE, parameter_class, enum_sequence)
        else:
            super().__init__(name, gdb.COMMAND_NONE, parameter_class)
        self.value = default_value

    def get_set_string(self) -> str:
        if not self.gep_loaded:
            return ""
        svalue = self.value
        # TODO: Support other type when needed
        if isinstance(svalue, bool):
            svalue = "on" if svalue else "off"
        return f"Set {self.set_show_doc} to {svalue!r}."

    def get_show_string(self, svalue: T.Any) -> str:
        if not self.gep_loaded:
            return ""
        return f"{self.set_show_doc.capitalize()} is {svalue!r}."


single_column_tab_complete = UserParameter(
    "single-column-tab-complete",
    True,
    "whether to use single column for tab completion",
    gdb.PARAM_BOOLEAN,
)

UserParameter(
    "fzf-run-opts",
    "",
    "additional options for fzf (used in tab completion or history search)",
    gdb.PARAM_STRING_NOESCAPE,
)

UserParameter(
    "fzf-preview-opts",
    "",
    "additional options for fzf preview window (used in tab completion)",
    gdb.PARAM_STRING_NOESCAPE,
)

if HAS_FZF:
    # key binding for fzf history search
    BINDINGS.add("c-r")(fzf_reverse_search)
    # key binding for fzf tab completion
    FIFO_INPUT_PATH, FIFO_OUTPUT_PATH = create_preview_fifos()
    FZF_PRVIEW_CMD = f"echo {{n}} > {FIFO_INPUT_PATH}\ncat {FIFO_OUTPUT_PATH}"
    BINDINGS.add("c-i")(fzf_tab_autocomplete)
    # key binding for fzf breakpoint toggle (Alt-t / Option-t)
    # Also bind \u2020 (†) for macOS terminals where Option sends special characters
    BINDINGS.add("escape", "t")(fzf_toggle_breakpoint)
    BINDINGS.add("\u2020")(fzf_toggle_breakpoint)
    # key binding for fzf breakpoint delete (Alt-x / Option-x)
    # Also bind \u2248 (≈) for macOS terminals where Option sends special characters
    BINDINGS.add("escape", "x")(fzf_delete_breakpoint)
    BINDINGS.add("\u2248")(fzf_delete_breakpoint)
else:
    print_warning("Install fzf for better experience with GEP")


class GDBCommandsHistory(History):
    """
    Manage your GDB History
    """

    def __init__(self) -> None:
        super().__init__()
        self._base_num = 1
        self._commands: list[str] = self.load_history_file()
        self._trim_to_max_size()
        atexit.register(self.dump_history_file)
        # Make prompt_toolkit happy
        self._loaded = True
        self._loaded_strings = self._commands[::-1]

    @property
    def base_num(self) -> int:
        return self._base_num

    @property
    def filename(self) -> str:
        return T.cast(str, gdb.parameter("history filename"))

    @property
    def should_save(self) -> bool:
        return T.cast(bool, gdb.parameter("history save"))

    @property
    def max_size(self) -> int:
        return T.cast(int, gdb.parameter("history size"))

    @property
    def remove_duplicates(self) -> int:
        return T.cast(int, gdb.parameter("history remove-duplicates"))

    @property
    def commands(self) -> list[str]:
        return self._commands.copy()

    def _trim_to_max_size(self) -> None:
        max_size = self.max_size
        if max_size == 0:
            self._base_num += len(self._commands)
            self._commands.clear()
            return
        elif max_size < 0:
            # This means unlimited history size
            return
        elif len(self._commands) > max_size:
            self._base_num += len(self._commands) - max_size
            self._commands = self._commands[-max_size:]

    def load_history_file(self) -> list[str]:
        filename = self.filename
        if not filename:
            return []
        saved_commands = []
        try:
            if os.path.exists(filename):
                with open(filename) as f:
                    for command in f.read().splitlines():
                        if command:
                            saved_commands.append(command)
        except Exception as e:
            print_warning(f"Failed to read history file: {e}")
        return saved_commands

    def dump_history_file(self) -> None:
        should_save = self.should_save
        if not should_save:
            return
        filename = self.filename
        if not filename:
            return
        dirpath = os.path.dirname(filename)
        try:
            if dirpath:
                os.makedirs(dirpath, exist_ok=True)
            with open(filename, "w") as f:
                for cmd in self._commands:
                    f.write(cmd + "\n")
        except Exception as e:
            print_warning(f"Failed to write history file: {e}")
            pass

    def load_history_strings(self) -> T.Iterable[str]:
        yield from reversed(self._commands)

    def append_string(self, string: str) -> None:
        # We will handle the append logic by ourselves
        pass

    def store_string(self, string: str) -> None:
        removal = self.remove_duplicates
        if removal != 0:
            stop_idx = max(0, len(self._commands) - removal) if removal > 0 else 0
            for idx in range(len(self._commands) - 1, stop_idx - 1, -1):
                if self._commands[idx] == string:
                    del self._commands[idx]
                    break

        self._commands.append(string)
        self._trim_to_max_size()
        # Make prompt_toolkit happy
        self._loaded_strings = self._commands[::-1]


class ShowCommands(gdb.Command):
    """Show the history of commands you typed.
    You can supply a command number to start with, or a '+' to start after
    the previous command number shown.
    """

    HIST_PRINT = 10

    def __init__(self, history: GDBCommandsHistory) -> None:
        super().__init__("show commands", gdb.COMMAND_NONE)
        self._history = history
        self._next_offset = 0

    def invoke(self, argument: str, from_tty: bool) -> None:
        commands = self._history.commands
        base_num = self._history.base_num
        argument = argument.strip()

        if not argument:
            start = len(commands) - self.HIST_PRINT
        elif argument == "+":
            start = self._next_offset
        else:
            try:
                start = int(argument) - base_num - self.HIST_PRINT // 2
            except ValueError:
                raise gdb.GdbError(f"Invalid argument: {argument!r}")

        if len(commands) - start < self.HIST_PRINT:
            start = len(commands) - self.HIST_PRINT
        start = max(0, start)
        end = min(start + self.HIST_PRINT, len(commands))

        for i in range(start, end):
            print(f"{i + base_num:5d}  {commands[i]}")

        self._next_offset = end


class GDBCompleter(Completer):
    """
    Completer of GDB
    """

    def __init__(self) -> None:
        super().__init__()

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> T.Iterator[Completion]:
        target_text = document.text_before_cursor.lstrip()  # Ignore leading whitespaces

        cursor_idx_in_completion = len(target_text)
        all_completions, should_get_all_help_docs = get_gdb_completion_and_status(target_text)
        if not all_completions:
            return

        for completion in all_completions:
            if not completion.startswith(target_text):
                # TODO/FIXME: This might cause some missing of completion for something like:
                # (gdb) complete b fun
                # b foo::B::func()
                # b funlockfile
                # b foo::B::func() will be ignored
                continue
            display_meta = (
                None if not should_get_all_help_docs else safe_get_help_docs(completion) or None
            )
            # remove some prefix of raw completion
            completion = completion[cursor_idx_in_completion:]
            # display readable completion based on the text before cursor
            display = re.split(r"\W+", target_text)[-1] + completion
            yield Completion(completion, display=display, display_meta=display_meta)


def emulate_prompt_hook(current_prompt: str) -> str:
    """
    Emulate the gdb.prompt_hook behavior
    """
    if callable(gdb.prompt_hook):
        try:
            # emulate the original prompt
            hook_result = gdb.prompt_hook(current_prompt)
            if hook_result is not None:
                gdb.set_parameter("prompt", hook_result)
                return hook_result
        except Exception as e:
            print(f"Python Exception {type(e)}: {e}")

    return T.cast(str, gdb.parameter("prompt"))


def get_repeat_command(gdb_history: History) -> str:
    """
    Get the command to repeat
    """
    cmd_list = gdb_history.get_strings()
    if cmd_list:
        full_cmd = cmd_list[-1].strip()
        main_cmd = re.split(r"\W+", full_cmd)[0]
        if main_cmd.partition("/")[0] == "x":
            # Handle special case for `x/FMT` command
            # https://sourceware.org/gdb/current/onlinedocs/gdb.html/Memory.html
            # > If you use RET to repeat the x command, the repeat count n is used again; the other arguments default as for successive uses of x.
            return main_cmd
        elif main_cmd in ("list", "l") and not full_cmd.endswith("-"):
            # Handle special case for `list` command
            # https://sourceware.org/gdb/current/onlinedocs/gdb.html/List.html
            # > Repeating a list command with RET discards the argument, so it is equivalent to typing just list.
            # > An exception is made for an argument of ‘-’; that argument is preserved in repetition so that each repetition moves up in the source file.
            return main_cmd
        elif main_cmd not in DONT_REPEAT:
            return full_cmd
    return ""


def emulate_prompt(session: PromptSession, current_prompt: str, gdb_history: History) -> None:
    """
    Emulate the prompt after executing gdb.prompt_hook
    """
    # remove SOH (\001) and STX (\002) for prompt_toolkit
    full_cmd = session.prompt(ANSI(current_prompt.replace("\001", "").replace("\002", "")))
    main_cmd = re.split(r"\W+", full_cmd.strip())[0]
    quit_input_in_multiline_mode = False
    is_repeat = False

    if not full_cmd.strip():
        full_cmd = get_repeat_command(gdb_history)
        is_repeat = True
    elif main_cmd in MULTI_LINE_COMMANDS:

        def single_line_py(main_cmd: str, full_cmd: str) -> bool:
            # If full_cmd is something like: `py print(1)`, we don't need to handle multi-line input
            return main_cmd in ("py", "python") and full_cmd.strip() not in ("py", "python")

        first_cmd_is_py = main_cmd in ("py", "python")

        if not single_line_py(main_cmd, full_cmd):
            # TODO: Should we show more info when using `commands` or `define`?
            # e.g. In native GDB:
            # (gdb) commands
            # Type commands for breakpoint(s) 1, one per line.
            # End with a line saying just "end"
            # > (input goes here)
            stack_size = 1
            while stack_size > 0:
                full_cmd += "\n"
                try:
                    new_line = session.prompt(">".rjust(stack_size))
                except EOFError:
                    full_cmd += "end"
                    stack_size -= 1
                    continue
                except KeyboardInterrupt:
                    quit_input_in_multiline_mode = True
                    break
                main_cmd = re.split(r"\W+", new_line.strip())[0]
                if (
                    not first_cmd_is_py
                    and main_cmd in MULTI_LINE_COMMANDS
                    and not single_line_py(main_cmd, new_line)
                ):
                    stack_size += 1
                elif main_cmd == "end":
                    stack_size -= 1
                full_cmd += new_line

    if not quit_input_in_multiline_mode:
        if not is_repeat:
            # Update command history
            gdb_history.store_string(full_cmd)
        # This is a hack to fix the issue when debugging the kernel with qemu-system-*
        # Without this hack, somehow pressing ctrl-c in GDB will not interrupt the kernel
        # See #23 for more details
        # TODO: Is there a better way to fix this issue?
        gdb.execute(
            f"""python
try: gdb.execute({full_cmd!r}, from_tty=True)
except gdb.error as e: print(e)
"""
        )


def create_prompt_session(
    history: History, enable_cpr: bool = True, **kwargs: T.Any
) -> PromptSession:
    output = create_output(stdout=sys.__stdout__)
    output.enable_cpr = enable_cpr  # ty: ignore[unresolved-attribute]
    return PromptSession(
        history=history,
        enable_history_search=True,
        auto_suggest=AutoSuggestFromHistory(),
        completer=GDBCompleter() if not HAS_FZF else None,
        complete_style=CompleteStyle.COLUMN
        if single_column_tab_complete.value
        else CompleteStyle.MULTI_COLUMN,
        complete_while_typing=False,
        key_bindings=BINDINGS,
        output=output,
        **kwargs,
    )


def gep_prompt(current_prompt: str) -> None:
    print_info("GEP is running now!")
    UserParameter.gep_loaded = True
    gdb_history = GDBCommandsHistory()
    ShowCommands(gdb_history)
    session = create_prompt_session(gdb_history)
    while True:
        current_prompt = emulate_prompt_hook(current_prompt)
        try:
            emulate_prompt(session, current_prompt, gdb_history)
        except KeyboardInterrupt:
            pass
        except EOFError:
            gdb.execute("quit")
        except Exception as e:
            print(e)
            traceback.print_tb(e.__traceback__)


def hijack_prompt(original_prompt: T.Callable | None) -> None:
    """
    Hijack the original prompt and use GEP prompt
    """

    def hijacked_prompt(current_prompt: str) -> None:
        global REAL_GDB_MODULE
        global gdb
        # we don't need to re-hijack the prompt anymore
        REAL_GDB_MODULE.prompt_hook = original_prompt  # ty: ignore[invalid-assignment]
        sys.modules["gdb"] = gdb = REAL_GDB_MODULE
        gep_prompt(current_prompt)  # pass the current_prompt to gep_prompt

    REAL_GDB_MODULE.prompt_hook = hijacked_prompt


def hijack_gdb() -> None:
    """
    Hijack the original gdb module and replace it with our own to hijack the prompt
    """
    global REAL_GDB_MODULE
    global gdb

    hijack_prompt(REAL_GDB_MODULE.prompt_hook)

    class GdbModuleWrapper(ModuleType):
        """
        A wrapper for `gdb` module to make sure we can import GEP at any time
        """

        def __getattr__(self, name: str) -> T.Any:
            return getattr(REAL_GDB_MODULE, name)

        def __setattr__(self, name: str, value: T.Any) -> None:
            if name == "prompt_hook" and gdb != REAL_GDB_MODULE:
                # Before first prompt_hook, re-hijack the prompt
                hijack_prompt(value)
                return
            setattr(REAL_GDB_MODULE, name, value)

    sys.modules["gdb"] = gdb = GdbModuleWrapper("gdb", getattr(gdb, "__doc__", ""))  # ty: ignore[invalid-assignment]


GETC_FUNC = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)
VOID_FUNC = ctypes.CFUNCTYPE(None)
# A Python signal handler that sets the interrupt again, without running Python
# code, which would handle it again at once. (It ignores the arguments.)
SET_INTERRUPT = ctypes.PYFUNCTYPE(None, ctypes.c_int, ctypes.py_object)(
    ("PyErr_SetInterrupt", ctypes.pythonapi)
)
# Readline's line buffer can only grow between lines, so make it big enough then
LINE_BUFFER_SIZE = 1 << 16
# The prompt for the lines of `commands`, `define`, `python`, etc.
SECONDARY_PROMPT = re.compile(rb" *>")
# Keys GDB binds after C-x for the TUI
TUI_CTLX_KEYS = ("a", "A", "c-a", "1", "2", "o", "s")
# The keys GDB uses to scroll the TUI window with the focus, and its matching commands
TUI_SCROLL_KEYS = {
    "up": "- 1",
    "s-up": "- 1",
    "down": "+ 1",
    "s-down": "+ 1",
    "pageup": "- 0",
    "pagedown": "+ 0",
    "left": "> 1",
    "right": "< 1",
}

BRIDGE: ReadlineBridge | None = None


class HistEntry(ctypes.Structure):
    _fields_ = [("line", ctypes.c_char_p)]


class MouseEvent(ctypes.Structure):
    """
    The MEVENT of ncurses (of its ABI 6)
    """

    _fields_ = [
        ("id", ctypes.c_short),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("z", ctypes.c_int),
        ("bstate", ctypes.c_uint32),
    ]

    @classmethod
    def parse(cls, data: str) -> MouseEvent | None:
        """
        Parse an SGR or X10 mouse event as curses would, for the events GDB acts on: a click
        (on the press) or a turn of the wheel.
        """
        m = re.fullmatch(r"\033\[<(\d+);(\d+);(\d+)([Mm])", data)
        if m:
            button, x, y, released = int(m[1]), int(m[2]), int(m[3]), m[4] == "m"
        elif data.startswith("\033[M") and len(data) == 6:
            button, x, y = (ord(c) - 32 for c in data[3:])
            released = button & 3 == 3
        else:
            return None
        # Ignore the shift, meta and control bits
        button &= ~(4 | 8 | 16)
        if released or button not in (0, 1, 2, 64, 65):
            return None
        # BUTTONn_CLICKED for the buttons, BUTTON4_PRESSED and BUTTON5_PRESSED for the wheel
        bstate = 0o4 << button * 5 if button < 3 else 0o2 << (button - 61) * 5
        return cls(0, x - 1, y - 1, 0, bstate)


class LineAction(T.NamedTuple):
    """
    How to hand the line being edited back to readline.
    """

    text: str
    cursor: int
    keys: bytes = b""  # keys for readline to handle, as if they were typed
    command: str = ""  # a GDB command to run first, e.g. to scroll a TUI window
    signum: int = 0  # a signal to raise, as the terminal would for ^C
    refresh: bool = False  # whether to repaint the TUI
    mouse: MouseEvent | None = None  # a mouse event for the TUI to handle

    @classmethod
    def of(cls, buffer: Buffer, **kwargs: T.Any) -> LineAction:
        return cls(buffer.text, buffer.cursor_position, **kwargs)


class ReadlineHistory(History):
    """
    GDB's command history, which readline keeps
    """

    def __init__(self, history_get: T.Any, base: ctypes.c_int, length: ctypes.c_int) -> None:
        super().__init__()
        self._history_get = history_get
        self._base = base
        self._length = length

    def load_history_strings(self) -> T.Iterable[str]:
        for i in reversed(range(self._length.value)):
            entry = self._history_get(self._base.value + i)
            if entry and entry.contents.line is not None:
                yield entry.contents.line.decode("utf-8", "replace")

    def store_string(self, string: str) -> None:
        # GDB adds the lines to its history itself
        pass


def tui_windows() -> list[tuple[str, int | None, bool]] | None:
    """
    Return the name, width (if GDB tells it) and focus of each window of the TUI, None if
    the TUI is not active.
    """
    try:
        output = gdb.execute("info win", to_string=True)
    except gdb.error:
        return None
    windows = []
    for line in output.splitlines():
        # "src 19 100 (has focus)", or "SRC (19 lines) <has focus>" before GDB 10
        m = re.fullmatch(r"\s*(\S+)\s+\(?(\d+)( lines\))?(\s+\d+)?\s*([(<]has focus[)>])?\s*", line)
        if m:
            windows.append((m[1].lower(), int(m[4]) if m[4] else None, m[5] is not None))
    return windows or None


class ReadlineBridge:
    """
    Edit GDB's command lines with prompt_toolkit, from inside readline

    When readline wants a key of a command line, its getc hook edits the line with
    prompt_toolkit, puts it in readline's line buffer and returns the key that accepts it.
    GDB then handles the line itself, as if it had been typed.
    """

    def __init__(self) -> None:
        lib = ctypes.CDLL(None)
        missing = [
            name
            for name in (
                "rl_getc_function",
                "rl_redisplay_function",
                "rl_line_buffer",
                "rl_line_buffer_len",
                "rl_end",
                "rl_point",
                "rl_prompt",
                "rl_pending_input",
                "_rl_keymap",
                "emacs_standard_keymap",
                "vi_insertion_keymap",
                "vi_movement_keymap",
                "history_get",
                "history_base",
                "history_length",
            )
            if not hasattr(lib, name)
        ]
        if missing:
            raise AttributeError(f"this GDB doesn't export {', '.join(missing)}")

        def var(ctype: T.Any, name: str) -> T.Any:
            return ctype.in_dll(lib, name)

        self.getc_function = var(ctypes.c_void_p, "rl_getc_function")
        self.redisplay_function = var(ctypes.c_void_p, "rl_redisplay_function")
        self.line_buffer = var(ctypes.c_void_p, "rl_line_buffer")
        self.line_buffer_len = var(ctypes.c_int, "rl_line_buffer_len")
        self.end = var(ctypes.c_int, "rl_end")
        self.point = var(ctypes.c_int, "rl_point")
        self.prompt = var(ctypes.c_char_p, "rl_prompt")
        self.pending_input = var(ctypes.c_int, "rl_pending_input")
        self.keymap = var(ctypes.c_void_p, "_rl_keymap")
        self.standard_keymaps = {
            ctypes.addressof(var(ctypes.c_char, name))
            for name in ("emacs_standard_keymap", "vi_insertion_keymap", "vi_movement_keymap")
        }
        history_get = lib.history_get
        history_get.restype = ctypes.POINTER(HistEntry)
        history_get.argtypes = (ctypes.c_int,)
        self.history = ReadlineHistory(
            history_get, var(ctypes.c_int, "history_base"), var(ctypes.c_int, "history_length")
        )
        self.realloc = lib.realloc
        self.realloc.restype = ctypes.c_void_p
        self.realloc.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
        self.sigaction = lib.sigaction
        # The TUI reads the mouse events with curses
        self.ungetmouse = getattr(lib, "ungetmouse", None)
        if self.ungetmouse is None:
            print_warning(
                "GEP can't hand the mouse events to GDB's TUI mode (this GDB doesn't export "
                "ungetmouse), so clicking and scrolling with the mouse won't work in it"
            )

        self.session: PromptSession | None = None
        # The getc GDB uses, for the redisplay function of the TUI and of the CLI
        self._native_getc: dict[int, T.Callable[[T.Any], int]] = {}
        self._tui: dict[int, bool] = {}
        self._windows: list[tuple[str, int | None, bool]] = []
        # The width of the TUI's cmd window, None outside the TUI
        self._cmd_width: int | None = None
        # The column of the cursor, as prompt_toolkit moves it
        self._column = 0
        self._overdrawn = False
        self._prompt_height = 1
        self._busy = False
        self._sigint_handler: T.Any = None
        self._hook = GETC_FUNC(self._getc)
        self._hook_address = ctypes.cast(self._hook, ctypes.c_void_p).value
        self._add_bindings()

    def tui_active(self) -> bool:
        return self._tui.get(self.redisplay_function.value, False)

    def before_prompt(self) -> None:
        if self.session is None:
            print_info("GEP is running now!")
            UserParameter.gep_loaded = True
            # Without cursor position requests, as their answers would come after
            # the keys typed ahead, which are left to GDB
            self.session = create_prompt_session(
                self.history, enable_cpr=False, erase_when_done=True
            )
            app = self.session.app
            reader = self.session.input.stdin_reader  # ty: ignore[unresolved-attribute]
            read = reader.read
            # Read the keys one at a time, and none once the line is done, to leave the
            # keys typed after it to GDB, which may not even read them with readline
            reader.read = lambda count=1024: "" if app.is_done else read(1)

            def check_overdrawn(app: Application) -> None:
                # Whether prompt_toolkit drew past the lines of the prompt, e.g. a
                # completion menu, over the TUI behind the back of curses
                screen = app.renderer.last_rendered_screen
                if screen is not None:
                    self._overdrawn |= screen.height > self._prompt_height

            app.after_render += check_overdrawn
            self._bound_output(self.session.output)

        redisplay = self.redisplay_function.value
        getc = self.getc_function.value
        if getc != self._hook_address:
            # GDB set its own, the TUI does so when it gets enabled
            self._native_getc[redisplay] = GETC_FUNC(getc)
            self.getc_function.value = self._hook_address
        if redisplay not in self._tui:
            self._tui[redisplay] = tui_windows() is not None
        if self.line_buffer_len.value < LINE_BUFFER_SIZE:
            buffer = self.realloc(self.line_buffer.value, LINE_BUFFER_SIZE)
            if buffer:
                self.line_buffer.value = buffer
                self.line_buffer_len.value = LINE_BUFFER_SIZE

    def _bound_output(self, output: Output) -> None:
        """
        In the TUI, keep what prompt_toolkit draws and erases inside the cmd window, as
        other windows may be beside or below it.
        """
        assert self.session is not None
        app = self.session.app
        get_size, write = output.get_size, output.write
        cursor_forward, cursor_backward = output.cursor_forward, output.cursor_backward
        erase_end_of_line, erase_down = output.erase_end_of_line, output.erase_down

        def bounded_get_size() -> Size:
            size = get_size()
            if self._cmd_width is None:
                return size
            return Size(rows=size.rows, columns=min(size.columns, self._cmd_width))

        # Follow the column of the cursor, to know how much of the line to erase
        def tracked_write(data: str) -> None:
            write(data)
            _, cr, after = data.rpartition("\r")
            self._column = (0 if cr else self._column) + get_cwidth(after.replace("\n", ""))

        def tracked_cursor_forward(amount: int) -> None:
            cursor_forward(amount)
            self._column += amount

        def tracked_cursor_backward(amount: int) -> None:
            cursor_backward(amount)
            self._column -= amount

        def bounded_erase_end_of_line() -> None:
            if self._cmd_width is None:
                erase_end_of_line()
            elif self._column < self._cmd_width:
                output.write_raw(f"\033[{self._cmd_width - self._column}X")

        def bounded_erase_down() -> None:
            if self._cmd_width is None:
                erase_down()
                return
            # Only the lines prompt_toolkit drew on
            screen = app.renderer.last_rendered_screen
            output.write_raw("\0337")
            bounded_erase_end_of_line()
            for _ in range(1, screen.height if screen is not None else 1):
                output.write_raw(f"\033[B\r\033[{self._cmd_width}X")
            output.write_raw("\0338")

        for name, method in (
            ("get_size", bounded_get_size),
            ("write", tracked_write),
            ("cursor_forward", tracked_cursor_forward),
            ("cursor_backward", tracked_cursor_backward),
            ("erase_end_of_line", bounded_erase_end_of_line),
            ("erase_down", bounded_erase_down),
        ):
            setattr(output, name, method)

    def _getc(self, stream: int | None) -> int:
        native = self._native_getc[self.redisplay_function.value]
        if self._sigint_handler is not None:
            # GDB has seen the ^C we raised
            self._set_python_sigint_handler(self._sigint_handler)
            self._sigint_handler = None
        if self._busy or not self._wants_line():
            return native(stream)
        self._busy = True
        try:
            action = self._edit_line()
            key = self._apply(action)
            if action.mouse is not None and self.ungetmouse is not None:
                # Give it to curses, for the TUI to read and handle it as usual
                self.ungetmouse(ctypes.byref(action.mouse))
                return native(stream)
            return key
        except Exception:
            traceback.print_exc()
            return native(stream)
        finally:
            self._busy = False

    def _wants_line(self) -> bool:
        if self.session is None or self.keymap.value not in self.standard_keymaps:
            # Not even a prompt yet, or a mode such as the TUI's SingleKey mode
            return False
        prompt = self.prompt.value or b""
        return (
            prompt == T.cast(str, gdb.parameter("prompt")).encode()
            or SECONDARY_PROMPT.fullmatch(prompt) is not None
        )

    def _edit_line(self) -> LineAction:
        assert self.session is not None
        raw_prompt = (self.prompt.value or b"").decode("utf-8", "replace")
        prompt = raw_prompt.replace("\001", "").replace("\002", "")
        text = ctypes.string_at(self.line_buffer.value, self.end.value).decode("utf-8", "replace")
        cursor = len(
            ctypes.string_at(self.line_buffer.value, self.point.value).decode("utf-8", "replace")
        )
        tui = self.tui_active()
        if tui and not SECONDARY_PROMPT.fullmatch(raw_prompt.encode()):
            # gdb.execute would reset how deep GDB is in the command list being typed
            # at a secondary prompt, keep what we got at the top level for those
            self._windows = tui_windows() or []
        size = os.get_terminal_size()
        self._cmd_width = None
        if tui:
            self._cmd_width = next(
                (width for name, width, _ in self._windows if name == "cmd" and width),
                size.columns,
            )

        # Go back to where readline started to draw the prompt, to draw it again from there
        out = T.cast(T.TextIO, sys.__stdout__)
        columns = self._cmd_width or size.columns
        width = fragment_list_width(to_formatted_text(ANSI(prompt.rsplit("\n", 1)[-1])))
        rows = prompt.count("\n") + (width + get_cwidth(text[:cursor])) // columns
        out.write("\r" + (f"\033[{rows}A" if rows else ""))
        out.flush()
        self._column = 0

        app = self.session.app
        if tui:
            # Let GDB resize the TUI
            app._on_resize = lambda: app.exit(result=LineAction.of(app.current_buffer))  # ty: ignore[invalid-assignment]
        else:
            app.__dict__.pop("_on_resize", None)
        self.history._loaded = False
        # prompt_toolkit (with asyncio) changes the handlers of these, keep GDB's
        handlers = {
            signum: ctypes.create_string_buffer(256)
            for signum in (signal.SIGINT, signal.SIGWINCH, signal.SIGTERM, signal.SIGHUP)
        }
        for signum, action in handlers.items():
            self.sigaction(signum, None, action)

        def pre_run() -> None:
            app.current_buffer.cursor_position = cursor
            # GDB only acts on these once back in its event loop, so hand the line back
            loop = asyncio.get_running_loop()
            for signum in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(signum, lambda signum, _: hand_back_signal(loop, signum))

        def hand_back_signal(loop: asyncio.AbstractEventLoop, signum: int) -> None:
            # This runs even while fzf blocks the event loop, end it first
            if FZF_PROCESS is not None:
                FZF_PROCESS.terminate()

            def exit_app() -> None:
                if not app.is_done:
                    app.exit(result=LineAction.of(app.current_buffer, signum=signum))

            loop.call_soon_threadsafe(exit_app)

        # A line longer than the cmd window would also be drawn past it when restored below
        self._overdrawn = width + get_cwidth(text) >= columns
        self._prompt_height = prompt.count("\n") + 1
        try:
            result = self.session.prompt(
                ANSI(prompt),
                default=text,
                pre_run=pre_run,
                handle_sigint=False,
            )
        except EOFError:
            # ^D on an empty line, which readline handles as end of input
            result = LineAction("", 0, keys=b"\x04")
        except KeyboardInterrupt:
            result = LineAction.of(app.current_buffer, signum=signal.SIGINT)
        finally:
            for signum in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(signum, signal.SIG_DFL)
            for signum, action in handlers.items():
                self.sigaction(signum, action, None)
        if os.get_terminal_size() != size:
            # Let GDB know about it, as it missed the signal
            os.kill(os.getpid(), signal.SIGWINCH)

        # prompt_toolkit erased what it drew, draw what readline thinks is there
        # (with \r, as the TUI turns off the terminal's own)
        drawn = prompt + text[:cursor] + "\0337" + text[cursor:] + "\0338"
        out.write(drawn.replace("\n", "\r\n"))
        out.flush()
        if isinstance(result, str):
            result = LineAction(result, len(result), keys=b"\n")
        if tui and self._overdrawn:
            result = result._replace(refresh=True)
        return result

    def _apply(self, action: LineAction) -> int:
        data = action.text.encode()
        if len(data) >= self.line_buffer_len.value:
            print_warning("The line is too long for readline, cut it")
            data = data[: self.line_buffer_len.value - 1]
        ctypes.memmove(self.line_buffer.value, data + b"\0", len(data) + 1)
        self.end.value = len(data)
        self.point.value = min(len(action.text[: action.cursor].encode()), len(data))
        # Show the line, as readline does after each key
        VOID_FUNC(self.redisplay_function.value)()
        for command in (action.command, "refresh" if action.refresh else ""):
            if not command:
                continue
            try:
                if hasattr(gdb, "execute_mi"):
                    # Unlike gdb.execute, this doesn't reset how deep GDB is in a command list
                    gdb.execute_mi("-interpreter-exec", "console", command)
                else:
                    gdb.execute(command, to_string=True)
            except gdb.error:
                pass
        if action.signum in (signal.SIGINT, signal.SIGTERM):
            # While Python runs, GDB passes these on to Python, which would raise
            # KeyboardInterrupt here at once. Keep it pending for GDB to see
            # once we return, as if it came while GDB waited for a key.
            self._sigint_handler = self._set_python_sigint_handler(SET_INTERRUPT)
        if action.signum:
            os.kill(os.getpid(), action.signum)
        if len(action.keys) > 1:
            self.pending_input.value = action.keys[1]
        return action.keys[0] if action.keys else 0

    def _set_python_sigint_handler(self, handler: T.Any) -> T.Any:
        # Keep GDB's handler for the signal itself
        action = ctypes.create_string_buffer(256)
        self.sigaction(signal.SIGINT, None, action)
        old = signal.signal(signal.SIGINT, handler)
        self.sigaction(signal.SIGINT, action, None)
        return old

    def _add_bindings(self) -> None:
        def hand_back(**kwargs: T.Any) -> T.Callable[[KeyPressEvent], None]:
            def handler(event: KeyPressEvent) -> None:
                event.app.exit(result=LineAction.of(event.app.current_buffer, **kwargs))

            return handler

        # prompt_toolkit reads these keys raw, raise the signal the terminal would
        BINDINGS.add("c-c")(hand_back(signum=signal.SIGINT))
        BINDINGS.add("c-\\")(hand_back(signum=signal.SIGQUIT))
        BINDINGS.add("c-z")(hand_back(signum=signal.SIGTSTP))
        for key in TUI_CTLX_KEYS:
            second = chr(ord(key[-1].upper()) - 64) if key.startswith("c-") else key
            BINDINGS.add("c-x", key)(hand_back(keys=b"\x18" + second.encode()))

        tui = Condition(self.tui_active)
        BINDINGS.add("c-l", filter=tui)(hand_back(keys=b"\x0c", refresh=True))
        focus_scrolls = Condition(
            lambda: any(focus and name != "cmd" for name, _, focus in self._windows)
        )
        for key, command in TUI_SCROLL_KEYS.items():
            BINDINGS.add(key, filter=tui & focus_scrolls)(hand_back(command=command))

        @BINDINGS.add(Keys.Vt100MouseEvent, filter=tui)
        def _(event: KeyPressEvent) -> None:
            # For the window under the pointer, e.g. to scroll it
            mouse = MouseEvent.parse(event.data)
            if mouse is not None:
                event.app.exit(result=LineAction.of(event.app.current_buffer, mouse=mouse))


def main() -> None:
    # Force utf-8 encoding for stdin/stdout/stderr if possible
    if hasattr(sys.__stdin__, "reconfigure"):
        sys.__stdin__.reconfigure(encoding="utf-8")
    if hasattr(sys.__stdout__, "reconfigure"):
        sys.__stdout__.reconfigure(encoding="utf-8")
    if hasattr(sys.__stderr__, "reconfigure"):
        sys.__stderr__.reconfigure(encoding="utf-8")
    # source the gdbinit-gep config in the same directory
    gep_path = os.path.dirname(os.path.realpath(__file__))
    gdb.execute(f"source {os.path.join(gep_path, 'gdbinit-gep')}")

    global BRIDGE
    try:
        BRIDGE = ReadlineBridge()
    except (AttributeError, ValueError, OSError) as e:
        # GEP can't hook into GDB's readline: hijack the gdb module to use our own prompt
        print_warning(
            f"GEP can't hook into GDB's readline ({e}), so it falls back to reading the commands "
            "itself, which breaks GDB's TUI mode among other limitations (see GEP's README)"
        )
        signal.signal(signal.SIGTERM, handle_sigterm)
        hijack_gdb()
    else:
        gdb.events.before_prompt.connect(BRIDGE.before_prompt)  # ty: ignore[invalid-argument-type]


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        traceback.print_tb(e.__traceback__)
        print_warning(
            "Something went wrong when running GEP, please report an issue on https://github.com/lebr0nli/GEP/issues with the traceback above, thanks!"
        )
