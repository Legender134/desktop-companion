# 紫灵 V4 高精度身份候选 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 依据已确认的紫灵 V4 重制规格，生成不超过 3 张高精度全身身份候选，并交付可复核的官方对照、260 px 实际尺寸及棋盘格/浅底/深底审查证据。

**Architecture:** 生成模型只产出带纯绿背景的身份候选；一个独立、可测试的 Pillow 工具负责抠图、固定高度、三背景合成、官方并排和审计 JSON。候选保持 `identity-candidate`，本计划不生成动作、不修改运行时宠物包、不选择正式母版。

**Tech Stack:** OpenAI image generation、Python 3.12、Pillow、pytest、SHA-256、DesktopCompanion 仓库现有紫灵研究资产。

**Spec:** `docs/superpowers/specs/2026-08-22-ziling-v4-high-detail-rebuild-design.md`

## Global Constraints

- 主形态固定为第 79 话紫纱蒙面造型；第 146 话只补充兼容的成熟脸部结构。
- 成年修长、约 7–7.5 头身；禁止 Q 版矮胖、大头、尖锥脸、厚重礼服、盔甲、蓬裙和胸前三角围兜面纱。
- 精度样例只约束高精度 3D 渲染，不约束身份、脸型、服装和装饰。
- 候选最多 3 张；只允许对最优候选进行 1 轮定向修复。
- 全身、双手、双脚必须完整；无道具、无特效、无文字、无边框、无其他人物、无地面阴影。
- 身份未由用户选为 `selected` 前，不生成动作、图集、清单或运行时变更。
- 不覆盖当前 V3，不修改旧 V4 分支，不安装、不提交、不推送、不发布。

---

### Task 1: 冻结生成提示与输入证据

**Files:**
- Create: `tools/assets/ziling-v4-rebuild/IDENTITY_PROMPT.md`
- Modify: `tools/assets/ziling-v4-rebuild/RESEARCH_BRIEF.md`

**Interfaces:**
- Consumes: 已确认设计、研究契约、三张只读参考图及其 SHA-256。
- Produces: 唯一生成提示、参考图角色说明、候选/修复上限和生成记录表。

- [ ] **Step 1: 写入唯一生成提示**

提示必须逐字保存以下角色分工和限制，生成时不得临时添加首饰、场景或法术：

```text
Use case: stylized-concept
Asset type: DesktopCompanion high-resolution identity master candidate, full-body neutral front view
Reference image 1 role: official episode 79 evidence for early purple veiled costume, hair arrangement, restrained ornaments, veil shape, sleeves and adult silhouette
Reference image 2 role: official episode 146 evidence only for Ziling's compatible mature facial identity, soft oval cheeks, calm eyes and non-pointed jaw; do not copy the later costume or environment
Reference image 3 role: rendering-quality reference only for premium high-detail 3D skin, hair strands, translucent fabric and material clarity; do not copy its face, proportions, crown or costume
Subject: Ziling from the official A Record of a Mortal's Journey to Immortality animation, adult woman, calm and reserved, recognizable as Ziling rather than a generic purple fantasy woman
Pose: true full-body neutral standing front view, head level, shoulders relaxed, both arms naturally relaxed near the sides, both hands visible and anatomically correct, both feet and shoes fully visible, stable foot anchor, no action pose
Proportions: elegant slender adult anatomy, approximately 7 to 7.5 heads tall, narrow natural shoulders, long limbs, normal small adult head; not chibi, not short, not plump, not oversized head
Face: soft mature oval face with gently full cheeks, smooth jaw taper and a small but clearly rounded chin; calm horizontally restrained purple eyes, natural eye spacing, fine straight-to-soft brows, delicate nose and mouth; no sharp V jaw, no pointed chin, no childlike doll face, no generic influencer face
Hair and ornaments: long black hair with the episode 79 half-up arrangement and restrained official-scale purple/gold pins; minimal ornament density, no crown, no oversized gemstones, no metal floral branches
Costume: episode 79 early purple veiled outfit, lightweight close-fitting inner layer, thin translucent outer gauze, restrained gold piping, narrow shoulder details, long flowing sheer sleeves and layered skirt panels; the inner layer and long leg structure may be subtly readable through the outer gauze, tasteful and non-revealing; clothing must feel light and mobile, never thick or armored
Veil: thin translucent purple face veil fitted close to nose bridge, cheeks and jaw, covering the mouth area; narrow and soft, not a large triangle, bib or chest panel
Composition: centered complete figure, generous but limited margin, body occupies most of a vertical 2:3 canvas, symmetrical camera, no perspective distortion
Background: exact flat saturated chroma green RGB 0,255,0 from edge to edge, no gradient, no texture, no floor, no cast shadow, no green light spill on subject
Lighting and rendering: premium high-detail 3D animation render, physically coherent soft studio light, clean skin and hair detail, fine translucent fabric, restrained contrast, sharp face and garment edges
Avoid: text, labels, watermark, border, scenery, particles, glow, fog, aura, flowers, lanterns, water, props, weapons, other people, floating cloth detached from body, clipped hair, clipped sleeves, clipped hands, clipped feet, extra fingers, fused fingers, broken wrists, asymmetrical eyes, heavy jewelry, bulky dress, hoop skirt, armor, deep cleavage, opaque heavy veil, green contamination
```

- [ ] **Step 2: 记录输入哈希与候选表**

在 `IDENTITY_PROMPT.md` 中记录：

```markdown
| Input | Role | SHA-256 |
|---|---|---|
| `tools/assets/ziling-research/official/ep079/contact-sheet-0795-0865.png` | costume/veil/hair/body | `5C87DE26C6CF72B466F34AF42841F19CC3B1BAE1969FA0DAF59C632DEBC1A5A3` |
| `tools/assets/ziling-research/local/ep146-confession/contact-sheet-selected-4k.png` | compatible face identity only | `FC8B314F6CF1A677A9B6B350D7945967EF9340DD9C505C32A310FABB27B08449` |
| `C:/Users/23644/.codex/generated_images/019ff5a6-b20f-7d71-bdc7-7d5f95ddfc30/exec-6aa0b51d-08f7-4dbc-a247-11c9366a33e3.png` | render quality only | `33FB7A3513DCF46426A273B8F16A9F09CAC27C0B4475A2E4956721F129344B20` |

| Candidate | Returned path | SHA-256 | Gate result | Blocker |
|---|---|---|---|---|
| 01 | pending | pending | pending | pending |
| 02 | pending | pending | pending | pending |
| 03 | pending | pending | pending | pending |
```

- [ ] **Step 3: 验证没有产生未经确认的目标变化**

Run:

```powershell
rg -n "chibi|Q版|厚重|盔甲|大三角|王冠|法术|场景" tools/assets/ziling-v4-rebuild/IDENTITY_PROMPT.md
```

Expected: 这些词只出现在禁止项或否定约束中；没有新增服装、法术或人物。

### Task 2: 建立确定性身份审查工具

**Files:**
- Create: `tests/test_ziling_v4_identity_review.py`
- Create: `tools/review_ziling_v4_identity_candidates.py`

**Interfaces:**
- Consumes: `list[Path]` 候选绿底 PNG、官方第 79/146 话参考图、南宫婉质量板。
- Produces: `remove_green(image: Image.Image) -> Image.Image`、`fit_height(image: Image.Image, height: int) -> Image.Image`、`build_candidate_board(...) -> Image.Image`、`audit_candidate(...) -> dict[str, object]` 和命令行输出目录。

- [ ] **Step 1: 写绿色背景提取和固定高度的失败测试**

```python
from PIL import Image

from tools.review_ziling_v4_identity_candidates import fit_height, remove_green


def test_remove_green_makes_key_transparent_and_preserves_subject():
    source = Image.new("RGBA", (4, 4), (0, 255, 0, 255))
    source.putpixel((2, 2), (90, 40, 120, 255))

    result = remove_green(source)

    assert result.getpixel((0, 0))[3] == 0
    assert result.getpixel((2, 2)) == (90, 40, 120, 255)


def test_fit_height_preserves_aspect_and_returns_exact_visible_height():
    source = Image.new("RGBA", (100, 200), (0, 0, 0, 0))
    for y in range(20, 180):
        for x in range(25, 75):
            source.putpixel((x, y), (80, 30, 110, 255))

    result = fit_height(source, 260)
    bbox = result.getchannel("A").getbbox()

    assert result.mode == "RGBA"
    assert bbox is not None
    assert bbox[3] - bbox[1] == 260
```

- [ ] **Step 2: 运行失败测试**

Run:

```powershell
& .\.venv\Scripts\python.exe -m pytest -q tests/test_ziling_v4_identity_review.py
```

Expected: FAIL with `ModuleNotFoundError` because the review module does not exist.

- [ ] **Step 3: 实现抠图、固定高度、合成和审计**

`remove_green` 使用逐像素绿色优势分数：`green_score = g - max(r, b)`；`green_score >= 64 and g >= 120` 时 alpha 为 0，`12 < green_score < 64 and g >= 90` 时线性过渡，并对半透明像素做 0.9 倍去绿溢色。`fit_height` 从非空 alpha bbox 裁切主体，用 LANCZOS 缩放到指定可见高度并保留 RGBA。

`build_candidate_board` 生成以下确定性输出：

```text
candidate-XX-alpha.png
candidate-XX-actual-260.png
candidate-XX-background-review.png     # checker/light/dark，三列
candidate-XX-official-identity-review.png  # ep79 costume + ep146 face + candidate face/full body
candidate-XX-audit.json
ziling-v4-identity-candidates-overview.png
```

审计 JSON 至少包含：原始路径/哈希、源尺寸、alpha bbox、260 px 可见尺寸、四角 alpha、部分透明像素数、可见绿优势像素数、是否裁切、候选成熟度 `identity-candidate`、选择 `candidate`、动作生成 `false`、运行时修改 `false`。

- [ ] **Step 4: 增加审查板和 JSON 的失败测试**

```python
import json
from pathlib import Path

from PIL import Image

from tools.review_ziling_v4_identity_candidates import review_candidates


def test_review_candidates_writes_required_artifacts(tmp_path: Path):
    candidate = tmp_path / "candidate.png"
    image = Image.new("RGBA", (120, 240), (0, 255, 0, 255))
    for y in range(10, 230):
        for x in range(35, 85):
            image.putpixel((x, y), (80, 40, 120, 255))
    image.save(candidate)

    review_candidates([candidate], tmp_path / "review", official_ep79=None, official_ep146=None)

    assert (tmp_path / "review/candidate-01-alpha.png").exists()
    assert (tmp_path / "review/candidate-01-actual-260.png").exists()
    assert (tmp_path / "review/candidate-01-background-review.png").exists()
    audit = json.loads((tmp_path / "review/candidate-01-audit.json").read_text(encoding="utf-8"))
    assert audit["maturity"] == "identity-candidate"
    assert audit["selection"] == "candidate"
    assert audit["actionsGenerated"] is False
    assert audit["runtimeModified"] is False
```

- [ ] **Step 5: 运行测试并验证通过**

Run:

```powershell
& .\.venv\Scripts\python.exe -m pytest -q tests/test_ziling_v4_identity_review.py
```

Expected: all tests PASS.

### Task 3: 生成并逐张筛选身份候选

**Files:**
- Modify: `tools/assets/ziling-v4-rebuild/IDENTITY_PROMPT.md`
- Generate outside repository: image tool returned PNG files under the user's generated-image store.

**Interfaces:**
- Consumes: Task 1 的唯一提示和三张只读参考图。
- Produces: 最多 3 张候选原图路径与 SHA-256；任何一个阻断条件出现时记录因果缺陷。

- [ ] **Step 1: 生成候选 01**

调用图像生成工具，引用三张输入图并使用 `IDENTITY_PROMPT.md` 的完整提示。生成后立即用图像查看工具检查：人物是否全身、头身、脸型、面纱、服装厚度、双手、双脚、背景和裁切。

- [ ] **Step 2: 按同一提示生成候选 02**

不得因候选 01 的随机结果修改身份要求；只把它视为同一合同的独立候选。生成后执行相同逐项检查。

- [ ] **Step 3: 仅在前两张仍有比较价值时生成候选 03**

若前两张均触发同一强制停止原因，停止生成并返回身份提示层修复；否则生成第三张以比较身份一致性和服装轻薄度。

- [ ] **Step 4: 记录路径、哈希与初筛结果**

Run for every returned file:

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath '<returned-path>'
```

把完整路径、完整 SHA-256、`retain|reject` 和明确阻断原因写入候选表，不使用“感觉不好”作为结论。

### Task 4: 生成确定性审查证据并执行身份门禁

**Files:**
- Generate: `tools/assets/ziling-v4-rebuild/identity-candidates/*`
- Create: `tools/assets/ziling-v4-rebuild/identity-candidates/REVIEW.md`

**Interfaces:**
- Consumes: Task 3 保留的候选路径。
- Produces: 每张候选的 alpha/260 px/三背景/官方并排/audit 及总览，和一份 `PASS|BLOCKED` 原因报告。

- [ ] **Step 1: 对保留候选运行审查工具**

Run:

```powershell
& .\.venv\Scripts\python.exe tools\review_ziling_v4_identity_candidates.py `
  --candidate '<candidate-01-path>' `
  --candidate '<candidate-02-path>' `
  --candidate '<candidate-03-path-if-retained>' `
  --official-ep79 tools\assets\ziling-research\official\ep079\contact-sheet-0795-0865.png `
  --official-ep146 tools\assets\ziling-research\local\ep146-confession\contact-sheet-selected-4k.png `
  --output tools\assets\ziling-v4-rebuild\identity-candidates
```

Expected: exit 0; all required files exist; no runtime pet file changes.

- [ ] **Step 2: 检查审计异常**

Run:

```powershell
rg -n '"cornerAlpha": \[[^0]|"visibleGreenDominantPixels": [1-9]|"clipped": true' tools/assets/ziling-v4-rebuild/identity-candidates/*-audit.json
```

Expected: no matches. Any match blocks alpha acceptance and permits only one deterministic extraction repair, not identity redrawing.

- [ ] **Step 3: 逐张查看全部审查板**

检查：官方身份、成年比例、头部大小、柔和下颌、眉眼、发饰密度、贴脸面纱、轻薄衣层、腿部结构、手脚、裁切、浅深背景边缘和 260 px 可读性。

- [ ] **Step 4: 写身份门禁报告**

`REVIEW.md` 必须使用：

```markdown
Verdict: PASS | BLOCKED

| Candidate | Identity | Proportion | Face | Veil | Costume | Hands/feet | 260 px | Alpha | Result |
|---|---|---|---|---|---|---|---|---|---|

Selected identity master: none
Maturity: identity-candidate
Minimum causal rework: <exact layer or none>
Unverified: actions, runtime, scheduler, in-app, soak
```

即使有推荐候选，`Selected identity master` 仍必须保持 `none`，直到用户明确选择。

### Task 5: 用户身份选择门禁

**Files:**
- Modify after explicit choice only: `tools/assets/ziling-v4-rebuild/RESEARCH_BRIEF.md`

**Interfaces:**
- Consumes: 审查总览、官方对照板、260 px 三背景板和 REVIEW 结论。
- Produces: 用户选择或一次定向修复指令；不会自动开始动作。

- [ ] **Step 1: 向用户展示总览和推荐**

说明推荐的因果依据，并同时指出仍存在的缺点。不得用测试通过替代视觉判断。

- [ ] **Step 2: 等待用户选择**

只有用户明确选择某个候选后，才把研究契约中该候选更新为 `APPROVED / selected`。如果用户要求修改，只允许对最佳候选做一次定向修复，然后重新执行 Task 4 全部门禁。

- [ ] **Step 3: 停在动作生产前**

身份选择完成后，另写六类风险 pilot 的实现计划。不得在本计划中生成 idle、move、interaction、transformation、effect 或 atlas。

## Plan Self-Review

- Spec coverage: 本计划覆盖规格中的身份候选、三张上限、一次修复、官方证据角色、260 px、三背景、alpha、哈希、成熟度和用户选择门禁；动作、运行时和驻留被有意留给后续独立计划。
- Placeholder scan: 命令中的 `<candidate-path>` 是执行时由图像工具返回的外部不可预知路径，不是未设计需求；其来源和记录步骤已明确。其余无 TBD/TODO/“适当处理”。
- Type consistency: `remove_green`、`fit_height`、`review_candidates` 的名称在测试和实现任务中一致；审计字段 `maturity`、`selection`、`actionsGenerated`、`runtimeModified` 在任务间一致。
- Commit policy: 已确认规格明确禁止本阶段提交；所有任务仅保留本地可审查文件，不执行 `git commit`。
