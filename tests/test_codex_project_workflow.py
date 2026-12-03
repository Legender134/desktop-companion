from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]
BRIEF_ROOT = ROOT / "docs" / "agent-briefs"


def _load(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _normalized_whitespace(text: str) -> str:
    return " ".join(text.split())


def test_researcher_returns_the_package_design_contract():
    instructions = _load(BRIEF_ROOT / "pet-researcher.toml")[
        "developer_instructions"
    ]
    normalized = _normalized_whitespace(instructions)

    for field in (
        "STATUS",
        "TARGET",
        "EVIDENCE",
        "SOURCE_CAPABILITY_INVENTORY",
        "PACKAGE_DESIGN",
        "DESIGN_CONFIRMATION",
        "IDENTITY",
        "ACTION_FORM_CONTRACT",
        "NEXT_GATE",
    ):
        assert field in instructions
    assert "STATUS: READY or BLOCKED" in normalized
    for requirement in (
        "simplest atlas, layer, and form layout",
        "forms, transformations, locomotion, interactions, gaze, props, effects",
        "quality variants, sequences, restoration, and autoplay relationships",
        "fidelity preserved or omitted",
        "DESIGN_CONFIRMATION: PENDING",
        "a repair that preserves the current design",
        "REQUIRED, DERIVED, PROPOSED, or APPROVED",
        "selection: candidate or selected",
    ):
        assert requirement in normalized
    assert "crafting-desktop-companion-pets" in instructions
    assert "Do not write or edit files" in normalized


def test_builder_uses_the_confirmed_design_and_unified_package_contract():
    instructions = _load(BRIEF_ROOT / "pet-builder.toml")[
        "developer_instructions"
    ]
    normalized = _normalized_whitespace(instructions)

    assert "crafting-desktop-companion-pets" in instructions
    assert "confirmed package design" in normalized
    assert "docs/pet-pack-format.md" in instructions
    assert "schemas/pet-pack.schema.json" in instructions
    assert "selected atlas layout, layers, forms, transformations, sequences" in normalized
    assert "autoplay behavior to the approved scope" in normalized
    assert "PROPOSED with selection: selected" in normalized
    for field in (
        "STATUS",
        "SELECTED_INPUTS",
        "SCOPE",
        "OUTPUTS",
        "VALIDATION",
        "UNVERIFIED",
        "NEXT_GATE",
    ):
        assert field in instructions


def test_reviewer_validates_the_selected_design_and_unified_package_contract():
    instructions = _load(BRIEF_ROOT / "pet-reviewer.toml")[
        "developer_instructions"
    ]
    normalized = _normalized_whitespace(instructions)

    assert "crafting-desktop-companion-pets" in instructions
    assert "selected package design" in normalized
    assert "docs/pet-pack-format.md" in instructions
    assert "schemas/pet-pack.schema.json" in instructions
    assert (
        "layer, form, transformation, sequence, quality, restoration, and "
        "autoplay invariants" in normalized
    )
    assert "Registry-to-Catalog/runtime" in instructions
    for field in (
        "VERDICT",
        "VALIDATED",
        "BLOCKERS",
        "FINDINGS",
        "MINIMUM_REWORK",
        "LIMITATIONS",
    ):
        assert field in instructions


def test_builder_never_performs_parent_controlled_install_publish_push_or_global_config():
    instructions = _load(BRIEF_ROOT / "pet-builder.toml")[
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
