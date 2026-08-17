from pathlib import Path
import re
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


def _skill_text() -> str:
    return (
        ROOT / ".agents" / "skills" / "building-desktop-companion-pets" / "SKILL.md"
    ).read_text(encoding="utf-8")


def _normalized_whitespace(text: str) -> str:
    return " ".join(text.split())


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


def test_researcher_requires_the_complete_authoritative_research_brief_contract():
    instructions = _load(CODEX_ROOT / "agents" / "pet-researcher.toml")[
        "developer_instructions"
    ]
    normalized = _normalized_whitespace(instructions)

    for field in (
        "STATUS",
        "CONFIDENCE",
        "SOURCES",
        "IDENTITY",
        "WEAPON_AND_ACTION",
        "ALLOW",
        "DENY",
        "NEXT_GATE",
    ):
        assert field in instructions
    assert "STATUS: READY or BLOCKED" in normalized
    assert "CONFIDENCE: high, medium, or low" in normalized
    assert "one-sentence reason" in normalized
    for requirement in (
        "official URL or local user reference",
        "episode/PV, timestamp, and observed fact",
        "face, hair, costume layers, asymmetry, palette, and proportions",
        "ownership, hand, geometry, start/end state, rhythm, and occlusion",
        "evidence-backed builder details",
        "misattributed, fan-created, uncertain, or non-redistributable details",
        "exact artifact that may be produced next",
    ):
        assert requirement in normalized
    assert "Mark STATUS: BLOCKED when required evidence is missing" in normalized
    assert "Do not write or edit files" in normalized


def test_builder_never_performs_parent_controlled_install_publish_push_or_global_config():
    instructions = _load(CODEX_ROOT / "agents" / "pet-builder.toml")[
        "developer_instructions"
    ]
    normalized = _normalized_whitespace(instructions)

    assert "Global Codex configuration is always prohibited." in normalized
    assert "Install, publish, and push are parent-controlled stages that you never perform" in normalized
    assert "even with explicit authorization" in normalized
    assert "prepare and validate scoped repository assets" in normalized
    for gate in (
        "backup",
        "SHA256 equality",
        "focused tests",
        "source --self-test",
        "installed --self-test",
        "process-state verification",
    ):
        assert gate in normalized


def test_reviewer_blocker_routing_returns_to_the_affected_gate_owner():
    match = re.search(r"(?ms)^8\..*?(?=^9\.)", _skill_text())
    assert match, "Skill workflow must contain steps 8 and 9"
    step_eight = _normalized_whitespace(match.group())

    assert "evidence, source, identity, or ownership" in step_eight
    assert "`pet_researcher`" in step_eight
    assert "asset, configuration, test, or runtime" in step_eight
    assert "`pet_builder`" in step_eight
    assert "approval, installation, publication, global configuration, or external action" in step_eight
    assert "parent/user" in step_eight
    assert "only the next approved stage" in step_eight
