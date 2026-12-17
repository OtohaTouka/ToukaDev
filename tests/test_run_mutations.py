"""改壞驗證程式：dev-workflow/assets/mutation/run_mutations.py（ADR-057）。

每條測試都在拋棄式 git repo 裡跑真的程式：只改得到驗證用複本裡、被版控追蹤的檔；
認不出是複本就拒絕，而且一個命令都不跑。主資料夾的內容在每條拒絕測試後都要一樣。
"""

import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "dev-workflow" / "assets" / "mutation" / "run_mutations.py"
PLANNING = ROOT / "dev-workflow" / "references" / "planning.md"
IS_WINDOWS = sys.platform == "win32"
GIT_CONFIG = (
    *("-c", "user.name=ToukaDev Test", "-c", "user.email=test@example.invalid"),
    *("-c", "core.autocrlf=false", "-c", "init.defaultBranch=dev"),
    *("-c", "commit.gpgsign=false"),
)
CALC = "def add(a, b):\n    return a + b\n\n\ndef is_big(n):\n    return n > 10\n"
# 命令每跑一次就在複本外面記一行，才看得出「拒絕時一個命令都沒跑」。
CHECK = """import os
import sys
from pathlib import Path

import calc

with open(os.environ["RUN_LOG"], "a", encoding="utf-8") as log:
    log.write("run\\n")
bad = []
if calc.add(2, 3) != 5:
    bad.append("FAILED test_add")
if not calc.is_big(11):
    bad.append("FAILED test_is_big")
print("\\n".join(bad) or "all passed")
sys.exit(1 if bad else 0)
"""
ADD = {"name": "加法變減法", "file": "calc.py", "old": "a + b", "new": "a - b"}
BIG = {"name": "門檻提高", "file": "calc.py", "old": "n > 10", "new": "n > 100"}


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(
        ["git", *GIT_CONFIG, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return done.stdout.strip()


class Place:
    """主資料夾、它的驗證用複本，以及執行程式的方法。"""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.main = base / "proj"
        self.main.mkdir(parents=True)
        git(self.main, "init", "-q")
        (self.main / "calc.py").write_text(CALC, encoding="utf-8", newline="\n")
        (self.main / "check.py").write_text(CHECK, encoding="utf-8", newline="\n")
        (self.main / ".gitignore").write_text(
            "__pycache__/\n.toukadev/\nlocal.txt\n", encoding="utf-8", newline="\n"
        )
        git(self.main, "add", "--", "calc.py", "check.py", ".gitignore")
        git(self.main, "commit", "-q", "-m", "base")
        self.log = base / "runs.log"
        self.copy = self.clone(self.main / ".toukadev" / "tmp" / "demo" / "mut")

    def clone(self, target: Path, source: Path | None = None) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        git(
            self.base,
            *("clone", "-q", "--no-hardlinks", "--no-checkout"),
            *(str(source or self.main), str(target)),
        )
        git(target, "checkout", "-q", "--detach", "HEAD")
        return target

    def plan(self, *mutations: dict[str, Any], **extra: Any) -> Path:
        path = self.base / "list.json"
        data = {"command": [sys.executable, "check.py"], "mutations": mutations, **extra}
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def env(self, **extra: str) -> dict[str, str]:
        kept = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return {**kept, "RUN_LOG": str(self.log), **extra}

    def argv(self, plan: Path, copy: Path | None = None) -> list[str]:
        return [
            *(sys.executable, "-I", "-X", "utf8", str(SCRIPT)),
            *(str(plan), "--copy", str(copy or self.copy)),
        ]

    def run(
        self, plan: Path, copy: Path | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.argv(plan, copy),
            cwd=self.base,
            env=self.env(**env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )

    @property
    def runs(self) -> int:
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0


@pytest.fixture
def place(tmp_path: Path) -> Iterator[Place]:
    made = Place(tmp_path)
    yield made
    assert (made.main / "calc.py").read_text(encoding="utf-8") == CALC


def assert_refused(place: Place, done: subprocess.CompletedProcess[str], why: str) -> None:
    assert done.returncode == 2, done.stdout + done.stderr
    assert why in done.stdout
    assert place.runs == 0


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("toukadev_run_mutations", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── 正常執行 ─────────────────────────────────────────────────────


def test_every_mutation_red_passes_and_leaves_the_copy_as_it_was(place: Place) -> None:
    done = place.run(place.plan(ADD, BIG))
    assert done.returncode == 0, done.stdout + done.stderr
    assert str(place.copy.resolve()) in done.stdout
    assert git(place.copy, "rev-parse", "HEAD") in done.stdout
    assert "基準：exit 0" in done.stdout and "all passed" in done.stdout
    assert "FAILED test_add" in done.stdout and "FAILED test_is_big" in done.stdout
    assert "2／2" in done.stdout
    assert (place.copy / "calc.py").read_text(encoding="utf-8") == CALC
    assert git(place.copy, "status", "--porcelain") == ""
    assert place.runs == 3
    # 改壞時編出來的 .pyc 可能比改回的檔活得更久，所以一個都不能留。
    assert not (place.copy / "__pycache__").exists()


def test_copy_made_from_a_tree_number_works(place: Place) -> None:
    (place.main / "extra.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
    git(place.main, "add", "--", "extra.py")
    tree = git(place.main, "write-tree")
    git(place.main, "reset", "-q")
    (place.main / "extra.py").unlink()
    # 本機 clone 會連沒有 commit 指到的物件一起複製，所以先算 tree 再建複本。
    copy = place.clone(place.main / ".toukadev" / "tmp" / "demo" / "by-tree")
    git(copy, "read-tree", "-u", "--reset", tree)
    assert git(copy, "status", "--porcelain") != ""
    done = place.run(place.plan(ADD), copy)
    assert done.returncode == 0, done.stdout + done.stderr
    assert tree in done.stdout
    assert git(copy, "write-tree") == tree


def test_mutation_nobody_notices_fails(place: Place) -> None:
    harmless = {"name": "沒人檢查", "file": "calc.py", "old": "n > 10", "new": "n >= 11"}
    done = place.run(place.plan(ADD, harmless))
    assert done.returncode == 1
    assert "沒抓到" in done.stdout and "1／2" in done.stdout


def test_red_for_another_reason_fails_when_expected_text_is_given(place: Place) -> None:
    right = {**ADD, "expect": "FAILED test_add"}
    wrong = {**ADD, "name": "別的理由", "expect": "FAILED test_is_big"}
    assert place.run(place.plan(right)).returncode == 0
    done = place.run(place.plan(wrong))
    assert done.returncode == 1
    assert "對不上" in done.stdout


def test_red_without_expected_text_asks_for_a_human_check(place: Place) -> None:
    assert "要人核對" in place.run(place.plan(ADD)).stdout
    assert "要人核對" not in place.run(place.plan({**ADD, "expect": "test_add"})).stdout


def test_each_mutation_can_have_its_own_command_and_baseline(place: Place) -> None:
    own = {**BIG, "command": [sys.executable, "check.py", "again"]}
    done = place.run(place.plan(ADD, own))
    assert done.returncode == 0, done.stdout
    assert done.stdout.count("基準：exit 0") == 2
    assert place.runs == 4


def test_crlf_file_is_matched_and_restored_byte_for_byte(place: Place) -> None:
    raw = b"def add(a, b):\r\n    return a + b\r\n\r\n\r\ndef is_big(n):\r\n    return n > 10\r\n"
    (place.copy / "calc.py").write_bytes(raw)
    git(place.copy, "add", "--", "calc.py")
    two_lines = {**ADD, "old": "b):\n    return a + b", "new": "b):\n    return a - b"}
    done = place.run(place.plan(two_lines))
    assert done.returncode == 0, done.stdout + done.stderr
    assert (place.copy / "calc.py").read_bytes() == raw


def test_output_that_is_not_utf8_does_not_break_the_report(place: Place) -> None:
    code = "import sys, calc; sys.stdout.buffer.write(b'\\xff\\xfe\\n'); sys.exit(calc.add(1, 1) != 2)"
    done = place.run(place.plan(ADD, command=[sys.executable, "-c", code]))
    assert done.returncode == 0, done.stdout + done.stderr


# ── 認不出是驗證用複本就拒絕 ─────────────────────────────────────


def test_main_folder_is_refused(place: Place) -> None:
    assert_refused(place, place.run(place.plan(ADD), place.main), ".toukadev/tmp")


def test_main_folder_with_a_local_origin_is_refused(place: Place) -> None:
    bare = place.base / "upstream.git"
    git(place.base, "clone", "-q", "--bare", str(place.main), str(bare))
    git(place.main, "remote", "add", "origin", str(bare))
    assert_refused(place, place.run(place.plan(ADD), place.main), ".toukadev/tmp")


@pytest.mark.parametrize("folder", ["worktrees/unit", "tmp/demo/unit"])
def test_linked_worktree_is_refused_wherever_it_is(place: Place, folder: str) -> None:
    linked = place.main / ".toukadev" / folder
    git(place.main, "worktree", "add", "-q", "--detach", str(linked))
    assert_refused(place, place.run(place.plan(ADD), linked), "拒絕")
    assert (linked / "calc.py").read_text(encoding="utf-8") == CALC


def test_clone_outside_the_tmp_folder_is_refused(place: Place) -> None:
    other = place.clone(place.base / "elsewhere" / "mut")
    assert_refused(place, place.run(place.plan(ADD), other), ".toukadev/tmp")


@pytest.mark.parametrize(
    "url", ["https://example.invalid/x/y.git", "git@example.invalid:x/y.git", "../proj"]
)
def test_clone_whose_origin_is_not_a_local_folder_is_refused(
    place: Place, url: str
) -> None:
    git(place.copy, "remote", "set-url", "origin", url)
    assert_refused(place, place.run(place.plan(ADD)), "origin")


def test_repository_without_origin_is_refused(place: Place) -> None:
    git(place.copy, "remote", "remove", "origin")
    assert_refused(place, place.run(place.plan(ADD)), "origin")


def test_folder_listed_as_a_worktree_of_its_origin_is_refused(place: Place) -> None:
    git(place.copy, "remote", "set-url", "origin", str(place.copy))
    assert_refused(place, place.run(place.plan(ADD)), "origin")


def test_folder_inside_a_copy_is_refused(place: Place) -> None:
    inner = place.copy / "sub"
    inner.mkdir()
    assert_refused(place, place.run(place.plan(ADD), inner), "拒絕")


def test_copy_borrowing_the_git_folder_of_the_main_one_is_refused(place: Place) -> None:
    (place.copy / ".git").rename(place.base / "own-git")
    make_folder_link(place.copy / ".git", place.main / ".git")
    assert_refused(place, place.run(place.plan(ADD)), "不是自己的資料夾")


def test_path_that_links_to_the_main_folder_is_refused(place: Place) -> None:
    link = place.main / ".toukadev" / "tmp" / "demo" / "link"
    make_folder_link(link, place.main)
    assert_refused(place, place.run(place.plan(ADD), link), ".toukadev/tmp")


def make_folder_link(link: Path, target: Path) -> None:
    if IS_WINDOWS:  # junction 不需要管理員權限
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def test_changed_tracked_file_is_refused(place: Place) -> None:
    text = CALC.replace("a + b", "b + a")
    (place.copy / "calc.py").write_text(text, encoding="utf-8", newline="\n")
    assert_refused(place, place.run(place.plan(BIG)), "沒存的改動")
    assert (place.copy / "calc.py").read_text(encoding="utf-8") == text


def test_untracked_file_is_refused(place: Place) -> None:
    (place.copy / "left.txt").write_text("x", encoding="utf-8")
    assert_refused(place, place.run(place.plan(ADD)), "left.txt")


def test_git_variables_pointing_elsewhere_are_ignored(place: Place) -> None:
    inside = {
        "GIT_DIR": str(place.main / ".git"),
        "GIT_WORK_TREE": str(place.main),
        "GIT_INDEX_FILE": str(place.main / ".git" / "index"),
    }
    code = "import os, sys, calc; sys.exit(calc.add(1, 1) != 2 or 'GIT_DIR' in os.environ)"
    plan = place.plan(ADD, command=[sys.executable, "-c", code])
    done = place.run(plan, **inside)
    assert done.returncode == 0, done.stdout + done.stderr


# ── 只寫得到複本裡、被追蹤的檔 ───────────────────────────────────


def test_file_outside_the_copy_is_refused(place: Place) -> None:
    for path in (
        str(place.main / "calc.py"),
        "../../../../calc.py",
        ".toukadev/../../../../../calc.py",
    ):
        done = place.run(place.plan({**ADD, "file": path}))
        assert_refused(place, done, "拒絕")


def test_absolute_path_inside_the_copy_is_accepted(place: Place) -> None:
    inside = {**ADD, "file": str(place.copy / "calc.py")}
    assert place.run(place.plan(inside)).returncode == 0


def test_file_reached_through_a_linked_folder_is_refused(place: Place) -> None:
    make_folder_link(place.copy / "__pycache__", place.main)
    done = place.run(place.plan({**ADD, "file": "__pycache__/calc.py"}))
    assert_refused(place, done, "不在複本裡")


def test_untracked_or_git_internal_file_is_refused(place: Place) -> None:
    (place.copy / "local.txt").write_text("a + b", encoding="utf-8")
    ignored = place.run(place.plan({**ADD, "file": "local.txt"}))
    assert_refused(place, ignored, "沒有被版控追蹤")
    internal = {**ADD, "file": ".git/config", "old": "[core]", "new": "[cor]"}
    assert_refused(place, place.run(place.plan(internal)), "沒有被版控追蹤")


def test_hard_linked_file_is_refused(place: Place) -> None:
    target = place.copy / "calc.py"
    target.unlink()
    os.link(place.main / "calc.py", target)
    assert_refused(place, place.run(place.plan(ADD)), "硬連結")


# ── 清單與基準 ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"old": "a * b"}, "出現 0 次"),
        ({"old": "return"}, "出現 2 次"),
        ({"new": "a + b"}, "改前改後一樣"),
        ({"old": ""}, "old"),
        ({"file": "missing.py"}, "missing.py"),
        ({"file": 3}, "file"),
        ({"command": "pytest -q"}, "command"),
        ({"command": []}, "command"),
        ({"expct": "x"}, "expct"),
    ],
)
def test_bad_entry_is_refused_before_anything_runs(
    place: Place, change: dict[str, Any], why: str
) -> None:
    assert_refused(place, place.run(place.plan(BIG, {**ADD, **change})), why)


def test_bad_list_is_refused(place: Place) -> None:
    assert_refused(place, place.run(place.plan()), "mutations")
    assert_refused(place, place.run(place.plan(ADD, ADD)), "名稱重複")
    assert_refused(place, place.run(place.plan(ADD, timeout=0)), "timeout")
    broken = place.base / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert_refused(place, place.run(broken), "清單")
    assert_refused(place, place.run(place.base / "none.json"), "清單")


def test_red_baseline_stops_before_any_mutation(place: Place) -> None:
    command = [sys.executable, "-c", "print('FAILED already'); raise SystemExit(1)"]
    done = place.run(place.plan(ADD, command=command))
    assert done.returncode == 2
    assert "基準" in done.stdout and "FAILED already" in done.stdout
    assert "加法變減法" not in done.stdout


def test_command_that_does_not_exist_is_reported(place: Place) -> None:
    done = place.run(place.plan(ADD, command=["no-such-program-xyz"]))
    assert_refused(place, done, "no-such-program-xyz")


# ── 一定改回 ─────────────────────────────────────────────────────

SLOW = """import os, subprocess, sys, time
import calc
if calc.add(1, 1) == 2:
    sys.exit(0)
beat = "import os, time\\nwhile True:\\n    open(os.environ['BEAT'], 'a').write('x'); time.sleep(0.05)"
subprocess.Popen([sys.executable, "-c", beat])
time.sleep(60)
"""


def wait_for(path: Path, seconds: float = 30) -> None:
    limit = time.monotonic() + seconds
    while not (path.exists() and path.stat().st_size):
        assert time.monotonic() < limit, f"{path} 沒有出現"
        time.sleep(0.05)


def assert_stopped(beat: Path) -> None:
    """子程序的子程序也要停：等到大小不再變（上限寬，不靠剛好的時間）。"""
    limit = time.monotonic() + 30
    last = -1
    while time.monotonic() < limit:
        size = beat.stat().st_size
        if size == last:
            return
        last = size
        time.sleep(0.5)
    pytest.fail("逾時或中斷後，命令開出來的程式還在跑")


def test_timeout_restores_the_file_and_stops_the_whole_command(place: Place) -> None:
    beat = place.base / "beat"
    plan = place.plan(ADD, command=[sys.executable, "-c", SLOW], timeout=5)
    done = place.run(plan, BEAT=str(beat))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "逾時" in done.stdout
    assert (place.copy / "calc.py").read_text(encoding="utf-8") == CALC
    assert_stopped(beat)


def test_interrupt_restores_the_file(place: Place) -> None:
    beat = place.base / "beat"
    plan = place.plan(ADD, command=[sys.executable, "-c", SLOW], timeout=60)
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with subprocess.Popen(
        place.argv(plan),
        cwd=place.base,
        env=place.env(BEAT=str(beat)),
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=flags,
    ) as running:
        wait_for(beat)
        assert "a - b" in (place.copy / "calc.py").read_text(encoding="utf-8")
        stop = getattr(signal, "CTRL_BREAK_EVENT", signal.SIGINT)
        running.send_signal(stop)
        out, _ = running.communicate(timeout=60)
    assert running.returncode == 130, out
    assert "中斷" in out
    assert (place.copy / "calc.py").read_text(encoding="utf-8") == CALC
    assert_stopped(beat)


def test_files_left_by_the_command_fail_the_run(place: Place) -> None:
    code = "import sys, calc; open('made.txt', 'w').close(); sys.exit(calc.add(1, 1) != 2)"
    done = place.run(place.plan(ADD, command=[sys.executable, "-c", code]))
    assert done.returncode == 1
    assert "made.txt" in done.stdout


def test_command_that_edits_the_mutated_file_is_noticed(place: Place) -> None:
    code = "import sys, calc; open('check.py', 'a').write('#'); sys.exit(calc.add(1, 1) != 2)"
    done = place.run(place.plan(ADD, command=[sys.executable, "-c", code]))
    assert done.returncode == 1
    assert "check.py" in done.stdout


def test_command_that_changes_the_index_is_noticed(place: Place) -> None:
    code = (
        "import subprocess, sys, calc;"
        "subprocess.run(['git', 'rm', '-q', '--cached', '.gitignore'], check=False);"
        "open('.git/info/exclude', 'a').write('.gitignore\\n');"
        "sys.exit(calc.add(1, 1) != 2)"
    )
    done = place.run(place.plan(ADD, command=[sys.executable, "-c", code]))
    assert done.returncode == 1, done.stdout
    assert "暫存區" in done.stdout


def test_file_name_with_glob_characters_is_taken_literally(place: Place) -> None:
    (place.main / "[id].py").write_text("PAGE = 1\n", encoding="utf-8", newline="\n")
    git(place.main, "add", "--", ":(literal)[id].py")
    git(place.main, "commit", "-q", "-m", "page")
    copy = place.clone(place.main / ".toukadev" / "tmp" / "demo" / "page")
    (copy / ".git" / "info" / "exclude").write_text("i.py\n", encoding="utf-8")
    (copy / "i.py").write_text("PAGE = 1\n", encoding="utf-8")
    code = "import sys; sys.exit('PAGE = 1' not in open('[id].py').read())"
    page = {"name": "頁碼", "file": "[id].py", "old": "PAGE = 1", "new": "PAGE = 2"}
    plan = place.plan(page, command=[sys.executable, "-c", code])
    assert place.run(plan, copy).returncode == 0


# ── 說明與程式對得上 ─────────────────────────────────────────────


def test_planning_names_the_script_and_the_list_fields() -> None:
    text = PLANNING.read_text(encoding="utf-8")
    assert "assets/mutation/run_mutations.py <清單> --copy <複本>" in text
    doc = load_script().__doc__ or ""
    for field in ("name", "file", "old", "new", "command", "expect", "timeout"):
        assert f'"{field}"' in doc
