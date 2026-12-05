"""project-init 守衛範本（guard_all.py、guard_security.py）印出掃描數量的測試（ADR-056）。

範本複製到 pytest 暫存資料夾裡的假專案再執行；不載入、不改 ToukaDev 自己的檔案。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

TEMPLATES = (
    Path(__file__).resolve().parents[1]
    / "project-init"
    / "assets"
    / "templates"
    / "scripts"
)
EMPTY_WARNING = "沒有掃到檔案｜"


def run_guard(project: Path, name: str) -> subprocess.CompletedProcess[str]:
    scripts = project / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TEMPLATES / name, scripts / name)
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(scripts / name)],
        cwd=project,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def make_project(root: Path, *, src_files: int | None) -> Path:
    """有 .gitignore 的假專案；src_files 是 None 時不建 src/，0 時建空的 src/。"""
    (root / ".gitignore").write_text(".env\n", encoding="utf-8")
    if src_files is not None:
        src = root / "src"
        src.mkdir()
        for index in range(src_files):
            (src / f"module_{index}.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


def scan_lines(output: str) -> list[str]:
    """「📂 掃描數量」底下的每一行（去掉縮排），到空行為止。"""
    lines = output.splitlines()
    start = next(
        index for index, line in enumerate(lines) if line.startswith("📂 掃描數量")
    )
    collected: list[str] = []
    for line in lines[start + 1 :]:
        if not line.strip():
            break
        collected.append(line.strip())
    return collected


def warnings_about_empty_scans(output: str) -> list[str]:
    return [line.strip() for line in output.splitlines() if EMPTY_WARNING in line]


# ── guard_all.py ─────────────────────────────────────────────────


def test_guard_all_prints_how_many_files_each_check_scanned(tmp_path: Path) -> None:
    project = make_project(tmp_path, src_files=2)
    completed = run_guard(project, "guard_all.py")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert scan_lines(completed.stdout) == [
        "硬編碼路徑：src 底下 2 個檔",
        "局部匯入：src 底下 2 個檔",
        "直接存取環境變數：src 底下 2 個檔",
    ]
    assert warnings_about_empty_scans(completed.stdout) == []


def test_guard_all_warns_without_failing_when_src_is_missing(tmp_path: Path) -> None:
    project = make_project(tmp_path, src_files=None)
    completed = run_guard(project, "guard_all.py")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "✅ 無 ERROR" in completed.stdout
    assert scan_lines(completed.stdout)[0] == "硬編碼路徑：src 底下 0 個檔"
    (warning,) = warnings_about_empty_scans(completed.stdout)
    assert "src 不存在" in warning
    for check in ("硬編碼路徑", "局部匯入", "直接存取環境變數"):
        assert check in warning


def test_guard_all_warns_when_src_has_no_python_files(tmp_path: Path) -> None:
    project = make_project(tmp_path, src_files=0)
    (project / "src" / "notes.txt").write_text("不是程式\n", encoding="utf-8")
    completed = run_guard(project, "guard_all.py")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    (warning,) = warnings_about_empty_scans(completed.stdout)
    assert "src 沒有符合的檔" in warning


def test_guard_all_counts_the_frontend_folder_once_openapi_exists(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path, src_files=1)
    (project / "openapi.json").write_text(json.dumps({"paths": {}}), encoding="utf-8")
    completed = run_guard(project, "guard_all.py")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "OpenAPI 前端同步：frontend/src 底下 0 個檔" in scan_lines(completed.stdout)
    (warning,) = warnings_about_empty_scans(completed.stdout)
    assert "frontend/src 不存在" in warning
    frontend = project / "frontend" / "src"
    frontend.mkdir(parents=True)
    (frontend / "api.ts").write_text("export const x = 1;\n", encoding="utf-8")
    again = run_guard(project, "guard_all.py")
    assert "OpenAPI 前端同步：frontend/src 底下 1 個檔" in scan_lines(again.stdout)
    assert warnings_about_empty_scans(again.stdout) == []


def test_guard_all_baseline_mode_still_prints_scan_counts(tmp_path: Path) -> None:
    project = make_project(tmp_path, src_files=None)
    scripts = project / "scripts"
    scripts.mkdir()
    shutil.copy2(TEMPLATES / "guard_all.py", scripts / "guard_all.py")
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            str(scripts / "guard_all.py"),
            "--write-baseline",
        ],
        cwd=project,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert scan_lines(completed.stdout)[0] == "硬編碼路徑：src 底下 0 個檔"
    assert "src 不存在" in completed.stdout


# ── guard_security.py ────────────────────────────────────────────

SECURITY_CHECKS = (
    "S1 secret",
    "S2 envsync",
    "S3 sql",
    "S5 endpoint",
    "S6 errleak",
    "S7 hash",
    "S8 rng",
    "S9 rawbody",
)


def test_guard_security_prints_how_many_files_each_check_scanned(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path, src_files=3)
    completed = run_guard(project, "guard_security.py")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert scan_lines(completed.stdout) == [
        f"{check}：src 底下 3 個檔" for check in SECURITY_CHECKS
    ]
    assert warnings_about_empty_scans(completed.stdout) == []


def test_guard_security_warns_without_failing_when_src_is_missing(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path, src_files=None)
    completed = run_guard(project, "guard_security.py")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "✅ 無安全性 ERROR" in completed.stdout
    (warning,) = warnings_about_empty_scans(completed.stdout)
    assert "src 不存在" in warning
    for check in SECURITY_CHECKS:
        assert check in warning


def test_guard_security_without_frontend_does_not_count_s4(tmp_path: Path) -> None:
    project = make_project(tmp_path, src_files=1)
    completed = run_guard(project, "guard_security.py")
    assert not any(line.startswith("S4 ") for line in scan_lines(completed.stdout))
