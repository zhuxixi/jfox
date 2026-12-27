"""scripts/release.py 单元测试（#734 确定性发版编排与纯发版 PR 判定）"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RELEASE_SCRIPT = PROJECT_ROOT / "scripts" / "release.py"

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
}


def _load_release_module():
    spec = importlib.util.spec_from_file_location("jfox_release_script", RELEASE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_mini_repo(tmp_path: Path, version: str = "1.2.3") -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True, env=_GIT_ENV)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "config", "user.email", "tester@example.com"], cwd=str(tmp_path), check=True
    )
    (tmp_path / "jfox").mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "jfox-cli"\nversion = "{version}"\n', encoding="utf-8"
    )
    (tmp_path / "jfox" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{version}] - 2026-12-01\n\n### Features\n\n- init (#1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "chore: init (#1)"],
        cwd=str(tmp_path),
        check=True,
        env=_GIT_ENV,
    )
    subprocess.run(["git", "tag", f"v{version}"], cwd=str(tmp_path), check=True)


def _commit_file(tmp_path: Path, filename: str, content: str, message: str) -> str:
    path = tmp_path / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=str(tmp_path),
        check=True,
        env=_GIT_ENV,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return sha.stdout.strip()


class TestVersionCalculation:
    """版本号计算（auto/patch/minor/major/显式 X.Y.Z）"""

    def test_auto_maps_to_patch(self):
        mod = _load_release_module()
        assert mod.parse_bump("auto", "1.24.0") == "1.24.1"

    def test_patch_minor_major(self):
        mod = _load_release_module()
        assert mod.parse_bump("patch", "1.24.0") == "1.24.1"
        assert mod.parse_bump("minor", "1.24.3") == "1.25.0"
        assert mod.parse_bump("major", "1.24.3") == "2.0.0"

    def test_explicit_semver_accepted_and_ordered(self):
        mod = _load_release_module()
        assert mod.parse_bump("1.25.0", "1.24.0") == "1.25.0"
        with pytest.raises(ValueError, match="不大于当前版本"):
            mod.parse_bump("1.24.0", "1.24.0")
        with pytest.raises(ValueError, match="不大于当前版本"):
            mod.parse_bump("1.23.9", "1.24.0")
        with pytest.raises(ValueError, match="无效的版本号"):
            mod.parse_bump("invalid", "1.24.0")


class TestEmptyReleaseGuard:
    """防空发版守卫（feat/fix/perf vs docs/chore/test）"""

    def test_auto_skips_docs_chore_test_only(self):
        mod = _load_release_module()
        subjects = [
            "docs(readme): refresh examples (#701)",
            "chore: tidy workflow (#702)",
            "test(unit): add edge case (#703)",
            "docs(changelog): backfill notes (#704)",
            "chore: bump version to 1.24.0 (#705)",
        ]
        entries, releasable = mod.classify_commit_subjects(subjects)
        assert releasable == []
        # docs(changelog) 和 bump version 均被剔除
        assert len(entries) == 3
        should_release, reason = mod.decide_release("auto", entries, releasable)
        assert should_release is False
        assert reason == "no_releasable_commits"

    @pytest.mark.parametrize(
        "subject,expected_type",
        [
            ("feat(core): add pipeline (#710)", "feat"),
            ("feat!: breaking change (#711)", "feat"),
            ("fix(cli): handle missing file (#712)", "fix"),
            ("perf(moc): speed up graph step (#713)", "perf"),
        ],
    )
    def test_auto_triggers_on_feat_fix_perf(self, subject: str, expected_type: str):
        mod = _load_release_module()
        entries, releasable = mod.classify_commit_subjects([subject])
        assert len(releasable) == 1
        assert releasable[0]["type"] == expected_type
        should_release, reason = mod.decide_release("auto", entries, releasable)
        assert should_release is True
        assert reason == "has_releasable_commits"

    def test_explicit_bump_allows_non_feat_commits_and_skips_empty(self):
        mod = _load_release_module()
        entries, releasable = mod.classify_commit_subjects(["docs: update guide (#720)"])
        assert mod.decide_release("minor", entries, releasable) == (
            True,
            "explicit_bump_with_commits",
        )
        assert mod.decide_release("patch", [], []) == (False, "no_commits_since_last_tag")
        assert mod.decide_release("auto", [], [], force=True) == (True, "forced")


class TestChangelogUnreleasedAndNotes:
    """CHANGELOG Unreleased 残留清理与 Release Notes 提取"""

    def test_strip_unreleased_in_top_and_middle(self):
        mod = _load_release_module()
        old = (
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            "### Features\n\n"
            "- stale draft (#500)\n\n"
            "## [1.24.0] - 2026-12-27\n\n"
            "### Fixes\n\n"
            "- fix a (#727)\n\n"
            "[Unreleased]: https://github.com/zhuxixi/jfox/compare/v1.24.0...HEAD\n"
            "[1.24.0]: https://github.com/zhuxixi/jfox/compare/v1.23.0...v1.24.0\n"
        )
        new_sec = mod.generate_changelog(
            "1.25.0",
            "1.24.0",
            [{"type": "feat", "scope": "release", "message": "auto flow", "pr": 734}],
            last_tag="v1.24.0",
            release_date="2026-12-27",
        )
        updated, removed = mod.insert_changelog_section(old, new_sec)
        assert removed is True
        assert "Unreleased" not in updated
        assert "## [1.25.0] - 2026-12-27" in updated
        assert "\n\n\n" not in updated
        assert updated.index("## [1.25.0]") < updated.index("## [1.24.0]")

    def test_extract_release_section_skips_unreleased_and_drops_compare_link(self):
        mod = _load_release_module()
        text = (
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            "- draft (#999)\n\n"
            "## [1.25.0] - 2026-12-27\n\n"
            "### Features\n\n"
            "- **release**: auto flow (#734)\n\n"
            "[1.25.0]: https://github.com/zhuxixi/jfox/compare/v1.24.0...v1.25.0\n\n"
            "## [1.24.0] - 2026-12-26\n\n"
            "- old (#700)\n"
        )
        notes = mod.extract_release_section(text)
        assert notes is not None
        assert "## [1.25.0] - 2026-12-27" in notes
        assert "- **release**: auto flow (#734)" in notes
        assert "Unreleased" not in notes
        assert "compare/v1.24.0...v1.25.0" not in notes
        assert mod.extract_top_section_prs(text) == {734}


class TestReleaseOnlyPrDetection:
    """纯发版四文件 PR 检测（防绕过安全边界）"""

    def _valid_files(self) -> list[dict]:
        return [
            {
                "filename": "pyproject.toml",
                "status": "modified",
                "patch": '@@ -5,3 +5,3 @@\n name = "jfox-cli"\n-version = "1.24.0"\n+version = "1.25.0"\n',
            },
            {
                "filename": "jfox/__init__.py",
                "status": "modified",
                "patch": '@@ -1,4 +1,4 @@\n-__version__ = "1.24.0"\n+__version__ = "1.25.0"\n',
            },
            {"filename": "uv.lock", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b\n"},
            {
                "filename": "CHANGELOG.md",
                "status": "modified",
                "patch": "@@ -1 +1 @@\n+## [1.25.0]\n",
            },
        ]

    def test_valid_four_file_release_pr_passes(self):
        mod = _load_release_module()
        ok, reason = mod.is_release_only_pr_files(self._valid_files())
        assert ok is True
        assert reason == "release_only_verified"

    def test_rejects_empty_or_extra_code_file(self):
        mod = _load_release_module()
        assert mod.is_release_only_pr_files([])[0] is False
        files = self._valid_files() + [{"filename": "jfox/cli.py", "status": "modified"}]
        ok, reason = mod.is_release_only_pr_files(files)
        assert ok is False
        assert "disallowed_file" in reason

    def test_rejects_sneaked_code_in_init_or_pyproject(self):
        mod = _load_release_module()
        files = self._valid_files()
        files[1][
            "patch"
        ] = '@@ -1,5 +1,6 @@\n-__version__ = "1.24.0"\n+__version__ = "1.25.0"\n+import os\n'
        ok, reason = mod.is_release_only_pr_files(files)
        assert ok is False
        assert "unexpected_version_diff_count" in reason

        files2 = self._valid_files()
        files2[0]["patch"] = '@@ -26,2 +26,2 @@\n-    "typer>=0.12.0",\n+    "typer>=0.15.0",\n'
        ok2, reason2 = mod.is_release_only_pr_files(files2)
        assert ok2 is False
        assert "non_version_change" in reason2

    def test_rejects_missing_patch_or_rename_fail_closed(self):
        mod = _load_release_module()
        files = self._valid_files()
        del files[1]["patch"]
        assert mod.is_release_only_pr_files(files)[0] is False

        files2 = self._valid_files()
        files2[3]["status"] = "renamed"
        files2[3]["previous_filename"] = "OLD.md"
        assert mod.is_release_only_pr_files(files2)[0] is False


class TestPrChecksEvaluation:
    """PR checks 轮询状态判定"""

    def test_pending_passed_and_failed_states(self):
        mod = _load_release_module()
        assert mod.evaluate_pr_checks([])[0] == "pending"

        # lint 绿、test-fast 跳过、quality-gate 绿 -> passed
        rollup = [
            {"name": "detect-release-only", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "test-fast", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "quality-gate", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]
        assert mod.evaluate_pr_checks(rollup)[0] == "passed"

        # quality-gate 被跳过 -> fail-closed
        bad = [
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "quality-gate", "status": "COMPLETED", "conclusion": "SKIPPED"},
        ]
        assert mod.evaluate_pr_checks(bad)[0] == "failed"

        # 任意 check 失败 -> failed
        failed = [
            {"name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "quality-gate", "status": "IN_PROGRESS", "conclusion": ""},
        ]
        assert mod.evaluate_pr_checks(failed)[0] == "failed"


class TestGitVerifyAndCheckFlow:
    """基于临时 git 仓的 check / verify --ref / dry-run 验证"""

    def test_verify_at_specific_ref_catches_concurrent_pr_drift(self, tmp_path: Path):
        mod = _load_release_module()
        _init_mini_repo(tmp_path, version="1.2.3")
        _commit_file(tmp_path, "a.py", "x = 1\n", "feat(core): first feature (#10)")
        # 模拟发版 PR 合并时只收录了 #10
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "jfox-cli"\nversion = "1.3.0"\n', encoding="utf-8"
        )
        (tmp_path / "jfox" / "__init__.py").write_text('__version__ = "1.3.0"\n', encoding="utf-8")
        (tmp_path / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [1.3.0] - 2026-12-27\n\n### Features\n\n- first (#10)\n\n"
            "## [1.2.3] - 2026-12-01\n\n- init (#1)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "chore: bump version to 1.3.0 (#11)"],
            cwd=str(tmp_path),
            check=True,
            env=_GIT_ENV,
        )
        clean_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()

        res_ok = mod.verify(tmp_path, ref=clean_sha, expected_version="1.3.0")
        assert res_ok["ok"] is True
        assert res_ok["missing"] == []

        # 模拟并发 PR #12 抢先合入但未进 CHANGELOG
        drift_sha = _commit_file(tmp_path, "b.py", "y = 2\n", "fix(core): race pr (#12)")
        res_drift = mod.verify(tmp_path, ref=drift_sha, expected_version="1.3.0")
        assert res_drift["ok"] is False
        assert res_drift["missing"] == [12]

    def test_check_cli_auto_skip_and_ready(self, tmp_path: Path):
        _init_mini_repo(tmp_path, version="1.2.3")
        _commit_file(tmp_path, "README.md", "hello\n", "docs: minor doc edit (#20)")
        cli_env = {**os.environ, "PYTHONUTF8": "1"}

        out1 = subprocess.run(
            [
                sys.executable,
                str(RELEASE_SCRIPT),
                "check",
                "--bump",
                "auto",
                "--root",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=cli_env,
            check=True,
        )
        data1 = json.loads(out1.stdout)
        assert data1["ok"] is True
        assert data1["status"] == "skipped"
        assert data1["should_release"] is False

        _commit_file(tmp_path, "feat.py", "z = 3\n", "feat(mod): new feature (#21)")
        out2 = subprocess.run(
            [
                sys.executable,
                str(RELEASE_SCRIPT),
                "check",
                "--bump",
                "auto",
                "--root",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=cli_env,
            check=True,
        )
        data2 = json.loads(out2.stdout)
        assert data2["ok"] is True
        assert data2["status"] == "ready"
        assert data2["should_release"] is True
        assert data2["new_version"] == "1.2.4"
        assert data2["releasable_count"] == 1

    def test_update_release_files_rolls_back_on_uv_lock_failure(self, tmp_path: Path):
        """uv lock 失败时 pyproject.toml 与 jfox/__init__.py 必须原子回滚。"""
        mod = _load_release_module()
        (tmp_path / "jfox").mkdir(parents=True, exist_ok=True)
        orig_toml = '[project]\nname = "jfox-cli"\nversion = "1.2.3"\n'
        orig_init = '__version__ = "1.2.3"\n'
        (tmp_path / "pyproject.toml").write_text(orig_toml, encoding="utf-8")
        (tmp_path / "jfox" / "__init__.py").write_text(orig_init, encoding="utf-8")
        (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

        fake_fail = MagicMock(returncode=1, stderr="lock failed", stdout="")
        with patch.object(mod, "_run_cmd", return_value=fake_fail):
            with pytest.raises(RuntimeError, match="uv lock 失败"):
                mod.update_release_files(tmp_path, "1.2.4", "## [1.2.4] - 2026-12-27\n")

        assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == orig_toml
        assert (tmp_path / "jfox" / "__init__.py").read_text(encoding="utf-8") == orig_init

    def test_workflow_release_fast_track_contract(self):
        """校验 integration-test.yml 包含 detect-release-only 与防跳过 quality-gate 契约。"""
        wf_path = PROJECT_ROOT / ".github" / "workflows" / "integration-test.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        jobs = wf["jobs"]

        assert "detect-release-only" in jobs
        assert "detect-release-only" in jobs["test-fast"]["needs"]
        assert "release_only != 'true'" in str(jobs["test-fast"]["if"])

        qg = jobs["quality-gate"]
        assert qg["if"] == "always()"
        assert set(qg["needs"]) == {"detect-release-only", "lint", "test-fast"}
        qg_step = qg["steps"][0]
        qg_env = qg_step.get("env", {})
        assert "needs.detect-release-only.result" in str(qg_env.get("DETECT_RESULT", ""))
        assert "needs.detect-release-only.outputs.release_only" in str(
            qg_env.get("RELEASE_ONLY", "")
        )
        # 防表达式注入：quality-gate 的 run 脚本不得直接内插 ${{ ... }}
        assert "${{" not in qg_step.get("run", "")
