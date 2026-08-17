from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]
CODEX_ROOT = ROOT / ".codex"
EXPECTED_AGENTS = {
    "pet-researcher.toml": {
        "name": "pet_researcher",
        "model": "gpt-5.6-luna",
        "model_reasoning_effort": "medium",
        "sandbox_mode": "read-only",
    },
    "pet-builder.toml": {
        "name": "pet_builder",
        "model": "gpt-5.6-terra",
        "model_reasoning_effort": "high",
        "sandbox_mode": "workspace-write",
    },
    "pet-reviewer.toml": {
        "name": "pet_reviewer",
        "model": "gpt-5.6-sol",
        "model_reasoning_effort": "high",
        "sandbox_mode": "read-only",
    },
}


def _load(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_project_config_enables_the_approved_subagent_defaults():
    config = _load(CODEX_ROOT / "config.toml")
    assert set(config) == {"agents"}
    assert config["agents"] == {
        "enabled": True,
        "max_concurrent_threads_per_session": 3,
        "default_subagent_model": "gpt-5.6-terra",
        "default_subagent_reasoning_effort": "medium",
    }


def test_custom_agents_match_the_approved_model_and_permission_matrix():
    agent_root = CODEX_ROOT / "agents"
    assert {path.name for path in agent_root.glob("*.toml")} == set(EXPECTED_AGENTS)
    for filename, expected in EXPECTED_AGENTS.items():
        config = _load(agent_root / filename)
        assert {key: config[key] for key in expected} == expected
        assert isinstance(config["description"], str) and config["description"].strip()
        assert isinstance(config["developer_instructions"], str)
        assert len(config["developer_instructions"].split()) >= 40
        assert "mcp_servers" not in config
        assert "skills" not in config
