"""Break the code on purpose and check that the tests notice (planning.md 3-4).

    python -I -X utf8 <dev-workflow install root>/assets/mutation/run_mutations.py <list.json> --copy <copy>

<copy> is a verification copy made as progress-record.md describes. Anything
that cannot be recognized as one is refused, and only files tracked inside it
are ever written. The list:
    {"command": ["uv", "run", "pytest", "tests/test_x.py", "-q"], "timeout": 600,
     "mutations": [{"name": "limit check removed", "file": "src/x.py",
                    "old": "n > 10", "new": "n > 100", "expect": "test_limit"}]}
"old" must occur exactly once. "command" (a list, no shell, run in the copy)
and "timeout" (seconds) may also be set per mutation. "expect" is text that
must appear in the output for the failure to count, usually the name of the
test; without it a person has to check the reason. The report on stdout is the
evidence for the reviewer.

Exit codes: 0 every mutation was noticed, the baseline is still green and the
copy is as it was (ignored files are not compared); 1 otherwise; 2 refused, or
the baseline is not green; 130 interrupted. Files are restored after a timeout
and after Ctrl+C. When the process itself is killed, restoring is impossible:
the next run refuses the changed copy; delete the copy and make a new one.
Python 3.12+, standard library only.
"""

from __future__ import annotations

import argparse
import json
import locale
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

TMP_PARTS = (".toukadev", "tmp")
DEFAULT_TIMEOUT = 600
KILL_WAIT = 30
POLL = 0.5  # Windows delivers Ctrl+C only between waits
MAX_FAILURE_LINES = 3
MAX_LINE = 300
# In this order: which test failed (pytest, Vitest, Jest), which could not run
# (pytest; error logs look alike, so they come later), and why (pytest).
FAILURE_LINES = (
    re.compile(r"^\s*(?:FAILED|SUBFAILED|FAIL|×|✗|✕)"),
    re.compile(r"^ERROR \S"),
    re.compile(r"^E  "),
)
STOP_SIGNALS = [
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP")
    if hasattr(signal, name)
]
# Repository-selecting variables would point git at another checkout.
GIT_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
)
FIELDS = {"name", "file", "old", "new", "command", "expect", "timeout"}


class Refused(Exception):
    """The next step would not be safe or would prove nothing."""


class NotRestored(Exception):
    """A broken file could not be put back."""


class Mutation(NamedTuple):
    name: str
    file: str
    path: Path
    original: bytes
    broken: bytes
    command: tuple[str, ...]
    timeout: float
    expect: str | None


class Outcome(NamedTuple):
    code: int | None  # None: timed out
    output: str
    seconds: float

    @property
    def last_line(self) -> str:
        lines = [line.strip() for line in self.output.splitlines() if line.strip()]
        return lines[-1][:MAX_LINE] if lines else "（沒有輸出）"

    def failure_lines(self) -> list[str]:
        found: list[str] = []
        for pattern in FAILURE_LINES:
            lines = [x.strip() for x in self.output.splitlines() if pattern.match(x)]
            found += [line[:MAX_LINE] for line in lines[:MAX_FAILURE_LINES]]
            if len(lines) > MAX_FAILURE_LINES:
                found.append(f"（另有 {len(lines) - MAX_FAILURE_LINES} 行）")
        return found or [self.last_line]


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in GIT_VARIABLES}
    # A .pyc written while the code is broken could outlive the restored file.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def git(folder: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(folder), *args],
        env=clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def git_text(folder: Path, *args: str) -> str:
    done = git(folder, *args)
    if done.returncode:
        raise Refused(f"git {' '.join(args)} 失敗：{done.stderr.strip()}")
    return done.stdout.strip()


def real(path: Path | str) -> Path:
    """The path with links, junctions and substituted drives resolved."""
    return Path(os.path.realpath(path, strict=True))


def decode(raw: bytes) -> str:
    """UTF-8, or the system encoding for lines that are not (Windows programs)."""
    lines = []
    for line in raw.split(b"\n"):
        try:
            lines.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            lines.append(line.decode(locale.getencoding(), errors="replace"))
    return "\n".join(lines)


def check_copy(argument: str) -> Path:
    """Return the real path of a verification copy; refuse everything else."""
    try:
        copy = real(argument)
    except OSError as exc:
        raise Refused(f"找不到複本 {argument}：{exc}") from exc
    parts = tuple(os.path.normcase(part) for part in copy.parts)
    pairs = zip(parts, parts[1:-1], strict=False)
    if TMP_PARTS not in pairs:
        raise Refused(f"{copy} 不在 .toukadev/tmp 底下，不當成驗證用複本")
    dot_git = copy / ".git"
    if not dot_git.is_dir() or dot_git.is_symlink() or dot_git.is_junction():
        raise Refused(f"{copy} 的 .git 不是自己的資料夾（linked worktree 或子資料夾）")
    check_origin(copy)
    if changes := find_changes(copy):
        raise Refused(f"複本有沒存的改動，先換一份乾淨的：{'、'.join(changes)}")
    return copy


def check_origin(copy: Path) -> None:
    origin = git(copy, "config", "--get", "remote.origin.url").stdout.strip()
    if not origin or not Path(origin).is_absolute() or not Path(origin).is_dir():
        raise Refused(f"複本的 origin 不是本機資料夾：{origin or '（沒有 origin）'}")
    listed = git_text(Path(origin), "worktree", "list", "--porcelain", "-z")
    for entry in listed.split("\0"):
        folder = Path(entry.removeprefix("worktree "))
        if entry.startswith("worktree ") and folder.exists():
            if os.path.samefile(folder, copy):
                raise Refused(f"{copy} 是 origin 的工作資料夾，不是複本")


def find_changes(copy: Path) -> list[str]:
    """Files that differ from the index, and untracked files.

    The index itself may differ from HEAD: a copy made from a tree number does.
    """
    changed = git_text(copy, "diff", "--name-only", "--no-ext-diff", "-z")
    untracked = git_text(copy, "ls-files", "--others", "--exclude-standard", "-z")
    return [name for name in (changed + "\0" + untracked).split("\0") if name]


def check_target(copy: Path, argument: str) -> Path:
    """Return the file to break: tracked, regular and really inside the copy."""
    try:
        path = real(copy / argument)
    except OSError as exc:
        raise Refused(f"找不到檔案 {argument}：{exc}") from exc
    if not path.is_relative_to(copy):
        raise Refused(f"{argument} 解析後是 {path}，不在複本裡")
    relative = path.relative_to(copy).as_posix()
    if git(copy, "ls-files", "--error-unmatch", "--", f":(literal){relative}").returncode:
        raise Refused(f"{argument} 沒有被版控追蹤")
    if not path.is_file() or path.stat().st_nlink != 1:
        raise Refused(f"{argument} 不是一般檔案，或有硬連結連到別處")
    return path


def as_command(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise Refused(f"{where}：command 要是不空的字串清單，不經過 shell")
    if not all(isinstance(part, str) for part in value):
        raise Refused(f"{where}：command 裡只能是字串")
    program = shutil.which(value[0])  # the current folder is the copy by now
    if program is None:
        raise Refused(f"{where}：找不到程式 {value[0]}")
    return (os.path.abspath(program), *value[1:])


def as_timeout(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise Refused(f"{where}：timeout 要是大於 0 的秒數")
    return value


def read_mutation(copy: Path, entry: Any, shared: dict[str, Any]) -> Mutation:
    if not isinstance(entry, dict):
        raise Refused("清單：mutations 的每一項要是物件")
    where = f"「{entry.get('name')}」"
    if unknown := sorted(entry.keys() - FIELDS):
        raise Refused(f"{where}：不認得的欄位 {'、'.join(unknown)}")
    for field in ("name", "file", "old"):
        if not isinstance(entry.get(field), str) or not entry[field]:
            raise Refused(f"{where}：{field} 要是不空的字串")
    new, expect = entry.get("new"), entry.get("expect")
    if not isinstance(new, str) or not (expect is None or (expect and isinstance(expect, str))):
        raise Refused(f"{where}：new 要是字串，expect 要是不空的字串或不寫")
    path = check_target(copy, entry["file"])
    original = path.read_bytes()
    old_bytes, new_bytes = entry["old"].encode(), new.encode()
    if b"\r\n" in original:  # the list is written with \n
        old_bytes, new_bytes = (
            re.sub(rb"\r?\n", b"\r\n", text) for text in (old_bytes, new_bytes)
        )
    if (count := original.count(old_bytes)) != 1:
        raise Refused(f"{where}：old 在 {entry['file']} 出現 {count} 次，要剛好 1 次")
    if old_bytes == new_bytes:
        raise Refused(f"{where}：改前改後一樣")
    return Mutation(
        entry["name"],
        entry["file"],
        path,
        original,
        original.replace(old_bytes, new_bytes),
        as_command(entry.get("command", shared.get("command")), where),
        as_timeout(entry.get("timeout", shared.get("timeout", DEFAULT_TIMEOUT)), where),
        expect,
    )


def read_list(copy: Path, source: Path) -> tuple[list[Mutation], float]:
    """The mutations, and the time limit for the baseline."""
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"讀不了清單 {source}：{exc}") from exc
    entries = data.get("mutations") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise Refused("清單：mutations 要是不空的清單")
    mutations = [read_mutation(copy, entry, data) for entry in entries]
    names = [mutation.name for mutation in mutations]
    if repeated := sorted({name for name in names if names.count(name) > 1}):
        raise Refused(f"清單：名稱重複 {'、'.join(repeated)}")
    shared = as_timeout(data.get("timeout", DEFAULT_TIMEOUT), "清單")
    return mutations, max(shared, *(mutation.timeout for mutation in mutations))


@contextmanager
def uninterrupted() -> Iterator[None]:
    """Stopping a command and putting a file back must finish."""
    before = {number: signal.signal(number, signal.SIG_IGN) for number in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def stop_tree(process: subprocess.Popen[bytes]) -> None:
    """Stop the command and everything it started."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(process.pid)],
            capture_output=True,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,  # Ctrl+C must not stop it
        )
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=KILL_WAIT)


def run_command(command: tuple[str, ...], copy: Path, timeout: float) -> Outcome:
    started = time.monotonic()
    # A file, not a pipe: a child that outlives the command cannot block us.
    with tempfile.TemporaryFile() as sink:
        process = subprocess.Popen(
            command,
            cwd=copy,
            env=clean_env(),
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            start_new_session=sys.platform != "win32",
        )
        try:
            while process.poll() is None and time.monotonic() - started < timeout:
                try:
                    process.wait(timeout=POLL)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            code = process.poll()
            if code is None:
                with uninterrupted():
                    stop_tree(process)
        sink.seek(0)
        output = decode(sink.read())
    return Outcome(code, output, time.monotonic() - started)


def holds(mutation: Mutation, copy: Path, content: bytes) -> bool:
    """Whether the checked file is still the same file with this content.

    The commands run in between can replace a folder with a link, so this is
    asked again right before every write.
    """
    try:
        path = check_target(copy, mutation.file)
        return path == mutation.path and path.read_bytes() == content
    except (Refused, OSError):
        return False


def restore(mutation: Mutation) -> None:
    path = mutation.path
    try:
        linked = path.is_symlink() or (path.exists() and path.stat().st_nlink != 1)
        if linked or real(path.parent) != path.parent:
            raise OSError("路徑現在通到別的地方")
        path.write_bytes(mutation.original)
        if path.read_bytes() != mutation.original:
            raise OSError("寫回去的內容不對")
    except OSError as exc:
        raise NotRestored(f"{mutation.file} 沒有改回：{exc}") from exc


def run_broken(mutation: Mutation, copy: Path) -> tuple[Outcome, bool]:
    """The outcome, and whether the command left the broken file alone."""
    if not holds(mutation, copy, mutation.original):
        raise Refused(f"{mutation.file} 在開跑後變了，「{mutation.name}」之後都沒有做")
    try:
        mutation.path.write_bytes(mutation.broken)
        outcome = run_command(mutation.command, copy, mutation.timeout)
        return outcome, holds(mutation, copy, mutation.broken)
    finally:
        with uninterrupted():
            restore(mutation)


def judge(mutation: Mutation, outcome: Outcome, untouched: bool) -> tuple[bool, str]:
    if not untouched:
        return False, "命令改了被改壞的檔，結果不算"
    if outcome.code is None:
        return False, f"逾時（{mutation.timeout:g} 秒），不算抓到"
    if outcome.code == 0:
        return False, "沒抓到：測試還是綠的"
    if mutation.expect is None:
        return True, f"變紅 exit {outcome.code}（沒寫 expect，要人核對對不對得上）"
    if mutation.expect not in outcome.output:
        return False, f"變紅 exit {outcome.code}，但對不上：輸出沒有「{mutation.expect}」"
    return True, f"變紅 exit {outcome.code}，有「{mutation.expect}」"


def say(line: str = "") -> None:
    print(line, flush=True)


def run_baselines(mutations: list[Mutation], copy: Path, limit: float) -> bool:
    for command in dict.fromkeys(mutation.command for mutation in mutations):
        outcome = run_command(command, copy, limit)
        shown = "逾時" if outcome.code is None else f"exit {outcome.code}"
        say(f"- 基準：{shown}，{outcome.last_line}（{subprocess.list2cmdline(command)}）")
        if outcome.code != 0:
            for line in outcome.failure_lines():
                say(f"  - {line}")
            say("\n基準不是綠的，沒有做任何改壞。")
            return False
        for mutation in mutations:
            if mutation.command != command or mutation.expect is None:
                continue
            if mutation.expect in outcome.output:
                raise Refused(
                    f"「{mutation.name}」的 expect「{mutation.expect}」在基準的輸出裡本來就有，"
                    "分不出是不是因為改壞才出現"
                )
    return True


def still_green(mutations: list[Mutation], copy: Path, limit: float) -> bool:
    """State a mutation left in ignored files can turn later ones red."""
    for command in dict.fromkeys(mutation.command for mutation in mutations):
        outcome = run_command(command, copy, limit)
        if outcome.code != 0:
            say(f"跑完後基準不是綠的，上面的結果不可靠：{outcome.last_line}")
            return False
    say("跑完後再跑一次基準：還是綠的")
    return True


def run_all(mutations: list[Mutation], copy: Path) -> bool:
    caught = 0
    for number, mutation in enumerate(mutations, 1):
        outcome, untouched = run_broken(mutation, copy)
        good, verdict = judge(mutation, outcome, untouched)
        caught += good
        mark = "✅" if good else "❌"
        where = f"{mutation.file}，{outcome.seconds:.1f} 秒"
        say(f"{number}. {mark} {mutation.name}（{where}）：{verdict}")
        if outcome.code != 0:
            for line in outcome.failure_lines():
                say(f"   - {line}")
    unsaid = sum(mutation.expect is None for mutation in mutations)
    note = f"，其中 {unsaid} 項沒寫 expect，要人核對" if unsaid else ""
    say(f"\n抓到 {caught}／{len(mutations)}{note}")
    return caught == len(mutations)


def work(list_path: str, copy_path: str) -> int:
    source = Path(list_path).absolute()
    copy = check_copy(copy_path)
    os.chdir(copy)  # commands and relative programs are the copy's own
    mutations, limit = read_list(copy, source)
    tree = git_text(copy, "write-tree")
    say(f"# 改壞驗證\n\n- 複本：{copy}\n- commit：{git_text(copy, 'rev-parse', 'HEAD')}")
    say(f"- 受測內容（tree）：{tree}")
    if not run_baselines(mutations, copy, limit):
        return 2
    say()
    good = run_all(mutations, copy)
    good = still_green(mutations, copy, limit) and good
    changes = find_changes(copy)
    if git_text(copy, "write-tree") != tree:
        changes.append("暫存區")
    if changes:
        say(f"結束時複本和開跑前不同：{'、'.join(changes)}")
        return 1
    say("結束時複本和開跑前相同")
    return 0 if good else 1


def interrupt(*_: object) -> NoReturn:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="改壞驗證：只在驗證用複本裡跑")
    parser.add_argument("list", help="改壞清單（JSON）")
    parser.add_argument("--copy", required=True, help="驗證用複本的位置")
    args = parser.parse_args(argv)
    for number in STOP_SIGNALS:
        if signal.getsignal(number) != signal.SIG_IGN:  # nohup ignores SIGHUP
            signal.signal(number, interrupt)
    try:
        return work(args.list, args.copy)
    except Refused as exc:
        say(f"拒絕：{exc}")
        return 2
    except NotRestored as exc:
        say(f"❌ {exc}。這份複本不要再用，刪掉重建。")
        return 1
    except KeyboardInterrupt:
        for number in STOP_SIGNALS:  # pressing again must not change the exit code
            signal.signal(number, signal.SIG_IGN)
        say("\n中斷：檔案已改回並核對過，結果不完整。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
