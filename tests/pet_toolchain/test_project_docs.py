from __future__ import annotations

from pathlib import PureWindowsPath
import re
import tomllib

from .support import REPO_ROOT, WINDOWS_ABSOLUTE, iter_values

PROJECT_CONFIG = REPO_ROOT / ".codex" / "config.toml"


def test_project_codex_config_inherits_global_routing() -> None:
    assert not PROJECT_CONFIG.exists()
    assert not list((REPO_ROOT / ".codex" / "agents").glob("*.toml"))


def test_project_briefs_contain_no_model_or_machine_override() -> None:
    forbidden_keys = {
        "model",
        "model_reasoning_effort",
        "model_provider",
        "agents",
        "approval_policy",
        "projects",
        "mcp_servers",
        "plugins",
        "notify",
        "shell_environment_policy",
    }

    briefs = sorted((REPO_ROOT / "docs" / "agent-briefs").glob("*.toml"))
    assert len(briefs) == 3
    for path in briefs:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
        assert forbidden_keys.isdisjoint(config)
        assert config["sandbox_mode"] in {"read-only", "workspace-write"}
        for value in iter_values(config):
            if isinstance(value, str):
                assert not WINDOWS_ABSOLUTE.match(value)
                assert not PureWindowsPath(value).is_absolute()


TOOLCHAIN_DOC = REPO_ROOT / "docs" / "development-pet-toolchain.md"


def test_pet_toolchain_documentation_has_exact_operator_sections_and_commands() -> None:
    text = TOOLCHAIN_DOC.read_text(encoding="utf-8")
    for heading in (
        "## 1. Purpose and non-goals",
        "## 2. Tracked versus machine-local files",
        "## 3. Required Python 3.12 and PySide6 verifier interpreter",
        "## 4. First install",
        "## 5. Read-only verify",
        "## 6. Lock contents and supply-chain updates",
        "## 7. Pet production hand-off",
        "## 8. Exact Codex trust and Git safe.directory policy",
        "## 9. Failure messages and rollback procedure / 回滚",
        "## 10. Proof of non-modification boundaries",
    ):
        assert heading in text

    first_install = """~~~powershell
& .\\scripts\\setup_pet_toolchain.ps1 `
  -QtPython 'C:\\path\\to\\PySide6\\python.exe'
~~~"""
    verify = """~~~powershell
& .\\scripts\\verify_pet_toolchain.ps1 `
  -QtPython 'C:\\path\\to\\PySide6\\python.exe'
~~~"""
    assert first_install in text
    assert verify in text
    assert "下面命令中的绝对路径只是本机 local example，不是项目配置值；不能照抄到项目文件。" in text
    assert "-QtPython 路径只是 local example，不是项目配置值" in text
    for required in (
        "%LOCALAPPDATA%\\DesktopCompanionDev\\pet-toolchain",
        "直接短子目录 `n`",
        "最多允许 259 个 UTF-16 字符",
        "Tool root exceeds the locked Numba path budget",
        "每个祖先、媒体目录、媒体文件和 Numba 缓存对象",
        "同一 Windows 用户主动移入的普通同形对象",
        "不修改 PATH",
        "isnet-anime",
        "u2net_human_seg",
        "RIFE",
        "rife-anime",
        "PET TOOLCHAIN VERIFIED",
    ):
        assert required in text


def test_pet_toolchain_documentation_locks_exact_trust_scope_and_idempotent_git_policy() -> None:
    text = TOOLCHAIN_DOC.read_text(encoding="utf-8")
    codex_trust = """[projects.'c:\\path\\to\\desktop-companion']
trust_level = "trusted"

[projects.'c:\\path\\to\\desktop-companion-worktrees\\yinyue-v4-runtime']
trust_level = "trusted"""
    assert codex_trust in text
    private_user_prefixes = (
        "c:" + chr(92) + "users" + chr(92),
        "c:/" + "users/",
    )
    assert all(prefix not in text.casefold() for prefix in private_user_prefixes)
    assert "不得信任 parent directory、Documents、整个 desktop-companion-worktrees" in text
    assert "不得使用 safe.directory=*" in text
    assert "不得以等价通配配置替代它" in text

    git_policy = text.split(
        "## 8. Exact Codex trust and Git safe.directory policy", 1
    )[1].split("## 9. Failure messages and rollback procedure / 回滚", 1)[0]
    allowed_match = re.search(
        r"\$allowedSafeDirectories = @\(\r?\n(?P<body>.*?)\r?\n\)",
        git_policy,
        re.DOTALL,
    )
    assert allowed_match is not None
    allowed_entries = [
        line.strip().strip("'")
        for line in allowed_match.group("body").splitlines()
        if line.strip()
    ]
    assert allowed_entries == [
        "C:/path/to/desktop-companion",
        "C:/path/to/desktop-companion-worktrees/yinyue-v4-runtime",
    ]
    assert "git config --global --get-all safe.directory 2>$null" in git_policy
    assert "$existingSafeDirectories = @(git config --global --get-all safe.directory 2>$null)" in git_policy
    assert 'Write-Output "Existing safe.directory values:"' in git_policy
    assert "$unexpectedSafeDirectories = @(" in git_policy
    assert "Where-Object { $_ -notin $allowedSafeDirectories }" in git_policy
    assert "if ($unexpectedSafeDirectories.Count -gt 0)" in git_policy
    assert 'throw "Unexpected safe.directory value(s):' in git_policy
    assert "Audit and remove each unexpected value before retrying" in git_policy
    assert "this block will not remove unknown trust" in git_policy
    assert "foreach ($safeDirectory in $allowedSafeDirectories)" in git_policy
    assert "Where-Object { $_ -ieq $safeDirectory }" in git_policy
    assert "git config --global --add safe.directory $safeDirectory" in git_policy
    assert "git config --global --add safe.directory *" not in git_policy
    assert "$finalSafeDirectories = @(git config --global --get-all safe.directory 2>$null)" in git_policy
    assert 'Write-Output "Final safe.directory values:"' in git_policy
    assert "$finalUnexpected = @(" in git_policy
    assert "$finalDuplicates = @(" in git_policy
    assert "Group-Object" in git_policy
    assert "$missingSafeDirectories = @(" in git_policy
    assert "$finalSafeDirectories.Count -ne $allowedSafeDirectories.Count" in git_policy
    assert 'throw "Final safe.directory values must exactly match the two allowed paths' in git_policy
    assert "case-insensitive, no duplicates" in git_policy
    assert "它不会自动撤销任何 safe.directory 值" in git_policy
    assert "重新读取全部 safe.directory 值" in git_policy
    assert "与本次运行前打印的 values 对照" in git_policy
    assert "只删除这些 exact value" in git_policy
    assert "未知值绝不会由该块自动删除" in git_policy
    assert "失败时只撤销本次新增的 exact value" not in git_policy
    unexpected_index = git_policy.index("$unexpectedSafeDirectories = @(")
    throw_index = git_policy.index('throw "Unexpected safe.directory value(s):')
    foreach_index = git_policy.index("foreach ($safeDirectory in $allowedSafeDirectories)")
    add_index = git_policy.index("git config --global --add safe.directory $safeDirectory")
    assert unexpected_index < throw_index < foreach_index < add_index
    for forbidden_mutator in (
        "git config --global --unset",
        "git config --global --unset-all",
        "git config --global --replace-all",
    ):
        assert forbidden_mutator.casefold() not in git_policy.casefold()


def test_pet_toolchain_documentation_uses_a_self_contained_old_repo_rollback() -> None:
    text = TOOLCHAIN_DOC.read_text(encoding="utf-8")
    rollback = text.split(
        "## 9. Failure messages and rollback procedure / 回滚", 1
    )[1].split("## 10. Proof of non-modification boundaries", 1)[0]
    expected_command = """~~~powershell
$oldRepo = 'C:\\path\\to\\clean-prior-source'
& (Join-Path $oldRepo 'scripts\\setup_pet_toolchain.ps1') `
  -QtPython 'C:\\path\\to\\PySide6\\python.exe'
~~~"""
    assert expected_command in rollback
    assert "旧 checkout 必须是 trusted、clean 且包含对应版本" in rollback
    assert "setup 会验证后原子切换 current" in rollback
    assert "& .\\scripts\\setup_pet_toolchain.ps1" not in rollback
    assert "-LockPath (Join-Path $oldRepo" not in rollback
    assert "-RequirementsPath (Join-Path $oldRepo" not in rollback
