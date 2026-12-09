# 桌面灵伴宠物包格式

宠物包由 UTF-8 清单 `pet.json`、透明 WebP 图集、可选的动作音频和角色语音组成。普通宠物可以只用一张图集，每个动作一层，每只宠物一个形态。需要更复杂的表现时，在同一清单中增加图层、形态、转换或动作序列。

从[添加新宠物指南](添加新宠物指南.md)开始，或复制[宠物包模板](../examples/pet-pack-template)。支持 JSON Schema 的编辑器可加载 [宠物包 JSON Schema](../schemas/pet-pack.schema.json)。

兼容性以运行时校验为准。Schema 能检查字段形状和数值范围，但不能读取文件、解码图像，也不能完成全部跨字段检查。

## 目录、文件和总量限制

目录名必须与 `pet.json` 的 `id` **逐字符、区分大小写地相同**：

```text
myPet\
├─ pet.json
├─ character.webp
└─ effects.webp
```

- `pet.json` 必须是 UTF-8，最大 1 MiB。
- 允许 1–512 个静态 WebP 图集。编码文件合计最多 2560 MiB。
- 每个物理 WebP 文件（整张图集或单个行分片）的每边最多 16,383 像素，面积最多 256,000,000 像素。将所有物理 WebP 文件的 `width × height` 相加，全包最多 48,000,000,000 像素。
- 图集必须是 Qt 可解码、带 alpha 通道的 WebP。宽和高必须分别是该图集 `cellWidth`、`cellHeight` 的正整数倍。
- 60 fps 动作可让 `frameDurations` 循环使用 `[17, 17, 16]` 毫秒，每三帧合计 50 毫秒。
- 宠物目录、`pet.json` 和图集文件不能是符号链接；宠物目录也不能是目录联接。
- 图集文件名必须是当前目录中的裸文件名，匹配 `[A-Za-z0-9][A-Za-z0-9._-]*\.webp`；后缀必须写成小写 `.webp`。不接受绝对路径、子目录或 `..`。
- 不同 atlas ID 必须指向不同文件。

图集路径在 `atlases` 中声明，常驻行为由 `transformations` 定义。运行时只加载清单声明的数据文件，拒绝未知字段和旧清单结构。

## 命名、大小写和公共文本

宠物包的 `id`，以及 atlas、form、transformation、sequence、bucket 和 cooldown group 的键，都匹配以下规则。

```text
^[a-z][A-Za-z0-9]{0,63}$
```

技术键包含 1–64 个 ASCII 字符，首字符是小写英文字母，其余是英文字母或数字。建议使用 lower camelCase，例如 `snowCat`、`defaultHuman`、`wideSpell`。键区分大小写。动作 ID 额外允许连字符，匹配 `^[a-z][A-Za-z0-9-]{0,63}$`。引用动作时使用与其键完全一致的字符和大小写。

根对象的公共字段如下：

| 字段 | 必需 | 规则 |
|---|---:|---|
| `id` | 是 | 上述技术键；必须与目录名完全相同 |
| `displayName` | 是 | 去除首尾空白后 1–80 个可打印字符；不能含 C0、DEL 或 C1 控制字符 |
| `description` | 否 | 最多 500 字符；不能含 C0 或 DEL 控制字符；默认空字符串 |
| `spriteVersionNumber` | 是 | 必须是数字 `4`，布尔值无效 |
| `pixelRatio` | 否 | 1–4 的数值，默认 1。物理图像尺寸除以该值即为 100% 缩放下的逻辑尺寸。 |
| `defaultForm` | 是 | 已声明的 form ID |
| `burstFootprintWidth` | 否 | 遁光的逻辑角色宽度，100% 显示比例下的像素数，取整数 1–16384。省略时沿用身体格宽。 |
| `gazeAnchorRatio` | 否 | 恰好包含 `x` 和 `y` 的对象，两项均为 0–1 的数值；默认 `{ "x": 0.5, "y": 0.5 }` |
| `digitShortcuts` | 否 | 用字符串键 `1`–`9` 指定已声明的非注视动作，数字 `0` 始终触发随机互动 |
| `iconFrame` | 否 | `atlas`、`row`、`column`；省略时使用第一项 atlas 的第 0 行第 0 列 |
| `atlases` | 是 | 1–512 项 |
| `cooldownGroups` | 否 | 0–32 项 |
| `actions` | 是 | 1–128 项 |
| `forms` | 是 | 1–16 项 |
| `formTransitionEffect` | 否 | `{"action":"formShiftOverlay","swapFrame":7}`，`swapFrame` 的范围为 0–2399 |
| `formRotation` | 否 | `{"mode":"peerUniform"}` 开启等概率轮换，省略时使用 `hubDefault` |
| `transformations` | 否 | 0–32 项 |
| `sequences` | 否 | 0–16 项 |

`label` 用于 action、form、transformation 和 sequence 的用户可见名称：去除首尾空白后 1–80 个字符，不能含 C0、DEL 或 C1 控制字符。

JSON 字段名固定使用表中所示的 camelCase，且区分大小写。例如必须写 `frameCount`，不能写 `frame_count`、`FrameCount` 或 `framecount`。所有对象都拒绝未知字段。

## 图集与托盘代表帧

普通图集的声明示例：

```json
"character": {
  "path": "character.webp",
  "cellWidth": 192,
  "cellHeight": 208
}
```

| 字段 | 规则 |
|---|---|
| `path` | 当前目录中唯一的裸 `.webp` 文件名 |
| `cellWidth` | 1–2,147,483,647 的整数 |
| `cellHeight` | 1–2,147,483,647 的整数 |
| `rowStrips`（可选） | 按行排列的 1–256 个互不重复的 WebP 裸文件名。每个分片宽度相同，高度等于 `cellHeight`。生成器将 `path` 指向首行。 |

分片以独立文件解码，逻辑行号贯穿整个列表。例如每格 592 × 764、每行 16 格、共 24 行的动作包含 384 帧，每次解码一张 9472 × 764 的 WebP。全部分片的编码字节和解码像素均计入全包预算。

不同图集可以采用不同单格尺寸，例如身体格 `192 × 208`，宽特效格 `384 × 208`。图集按固定格网切分；行、列从 0 开始。

`tools.pet_pipeline build` 在达到行数、单图尺寸或 Qt 解码预算前按动作边界换图。`atlas.max_rows_per_atlas` 默认 30。首张图集为 `main` → `spritesheet.webp`，后续为 `main2` → `spritesheet_2.webp` 等。每个 `layers[].row` 从它引用的图集重新计数，复用和镜像动作沿用源图集的坐标。QA 报告列出每张图集的尺寸、字节数、Pillow RGBA 与 Qt 解码结果，以及全包解码像素总量。

发现宠物时先读取各图集的头部并检查格网、动作引用与全包预算。生成预览时解码图标所在图集。播放时按需解码，最近使用的图集由限额缓存管理。`--self-test` 会逐张实际解码并验证身体格的可见像素。

`iconFrame` 恰好包含 `atlas`、`row` 和 `column`。行列必须是非负整数且位于该 atlas 的格网内；所选格必须至少有一个非透明像素。程序从这一整格生成宠物托盘图标。

## Action 对象

每个 action 至少包含 `label`、`role`、`frameCount`、`layers`，并且必须在 `frameMs` 与 `frameDurations` 中恰好选择一个。

### 通用字段

| 字段 | 必需 | 范围或默认值 |
|---|---:|---|
| `label` | 是 | 1–80 个可打印字符 |
| `role` | 是 | `idle`、`move`、`interaction`、`burstMove` 或 `gaze` |
| `direction` | 移动类是 | `left` 或 `right`；只能用于 `move`、`burstMove` |
| `frameCount` | 是 | 1–2400 |
| `frameMs` | 二选一 | 16–2000 毫秒，所有帧相同 |
| `frameDurations` | 二选一 | 长度必须等于 `frameCount`，每项 16–2000 毫秒 |
| `loop` | 否 | `idle` 默认 `true`，其余默认 `false` |
| `repeatCount` | 否 | 1–20，默认 1；只用于非循环动作，不能与 `loop: true` 同时出现 |
| `holdMs` | 否 | 0–10000，默认 0；动作轮次结束后保持末帧 |
| `showInMenu` | 否 | `gaze` 默认 `false`，其余默认 `true` |
| `includeInShowcase` | 否 | 默认 `true` |
| `speakingOnly` | 否 | 布尔值，默认 `false`。标记仅供角色语音使用的动作 |
| `autoplayWeight` | 否 | 0–100；`move` 默认 10，其余默认 0 |
| `cooldownMs` | 否 | 0–1,200,000，默认 0；普通 action 自主播放冷却 |
| `autoplayGroup` | 否 | 空字符串或技术键，默认空；非空值只能用于 `interaction` |
| `mirrorOf` | 否 | 直接绘制的同 role、反方向 action ID |
| `takeoffAction`、`landAction` | 否 | `move` 专用，分别引用已声明的有限 `interaction` 动作 |
| `layers` | 是 | 1–8 层，按数组顺序从后景绘制到前景 |
| `audio` | 否 | 同目录裸文件名，后缀为小写 `.wav`、`.ogg` 或 `.mp3`，文件大小 1 字节–8 MiB |
| `audioVolume` | 否 | 0–1，默认 0.75；仅与 `audio` 一起使用 |
| `audioLoop` | 否 | 布尔值，默认 `false`；仅与 `audio` 一起使用 |

角色约束：

- `idle` 必须循环，且 `autoplayWeight` 必须为 0。
- `interaction` 和 `burstMove` 不能永久循环。
- `gaze` 必须有 16、32 或 64 帧，`autoplayWeight` 必须为 0。
- `move`、`burstMove` 必须声明方向；其他 role 禁止声明方向。
- `burstMove` 至少 3 帧、`repeatCount` 必须为 1。

role 限制按有效值判断：非 `interaction` action 可以显式写 `autoplayGroup: ""`，效果与省略相同；只有非空组名才要求 role 为 `interaction`。同理，非 `burstMove` action 可以显式写 `minDistance: 0`，只有非零距离才要求 role 为 `burstMove`。换句话说，显式 `autoplayGroup: ""` 和显式 `minDistance: 0` 都是运行时接受的中性值。

`includeInShowcase` 和 `showInMenu` 分别控制动作展示和右键菜单。`autoplayWeight`、`cooldownMs` 和 `autoplayGroup` 控制普通自主动作。变身通过自己的 `autoplay` 对象参加 bucket 调度。

动作展示从 `defaultForm` 开始，按声明顺序展示其余形态。每个形态依次播放可展示的互动和驻留互动，再演示该形态支持的短程移动与较长的遁光，最后回到默认形态。转场、起落和说话片段有各自的用途，隐藏且零权重的普通互动也不会加入展示。

漫游时，`takeoffAction` 和 `landAction` 分别指定进入移动前和离开移动后播放的片段。对漫游权重大于零的移动动作，加载器会为省略的字段查找同方向的有限互动动作。例如 `moveRight` 对应 `takeoffRight` 和 `landRight`，`bellMoveLeft` 对应 `bellTakeoffLeft` 和 `bellLandLeft`。显式引用优先，找不到约定片段时直接开始或结束移动。

### 快速移动字段

这些字段用于 `role: "burstMove"`。`travelStartFrame`、`travelEndFrame`、`travelDistanceRatio`、`maxVerticalRatio` 只要出现就要求该 role；`minDistance` 的非零值要求该 role，显式 0 是所有 role 都可接受的中性值：

| 字段 | 范围或默认值 |
|---|---|
| `minDistance` | 0–10000，默认 0 |
| `travelStartFrame` | 0–2399，默认约为前三分之一处 |
| `travelEndFrame` | 1–2399，默认约为后三分之一处 |
| `travelDistanceRatio` | 可选，0.05–1 |
| `maxVerticalRatio` | 可选，0–1 |

帧边界必须满足 `0 <= travelStartFrame < travelEndFrame < frameCount`。窗口在开始帧之前保持在起点，移动阶段平滑过渡，结束帧起保持在终点。设置 `travelDistanceRatio` 时，横向距离为工作区宽度减去逻辑角色宽度，再乘以该比例。逻辑宽度跟随显示缩放，上限是实际身体格宽。手动遁光在前方空间小于 `min(期望距离, max(2 × 逻辑宽度, 期望距离 / 4))` 且反向空间更充足时反向。实际位移始终受整个身体格的屏幕边界约束。设置 `maxVerticalRatio` 可限制自动遁光的纵向移动。

## Layer 对象、取帧和镜像

每个 layer 必须包含：

```json
{
  "atlas": "character",
  "row": 0,
  "startColumn": 0,
  "anchorX": 96,
  "anchorY": 208,
  "hitTest": true
}
```

| 字段 | 必需 | 范围或默认值 |
|---|---:|---|
| `atlas` | 是 | 已声明的 atlas ID |
| `row` | 是 | 非负整数 |
| `startColumn` | 是 | 非负整数 |
| `anchorX` | 是 | 非负整数，位于源格坐标系中，不要求落在格内 |
| `anchorY` | 是 | 非负整数，位于源格坐标系中，不要求落在格内 |
| `offsetX` | 否 | -100000–100000，默认 0 |
| `offsetY` | 否 | -100000–100000，默认 0 |
| `scalePercent` | 否 | 1–1000，默认 100 |
| `opacityPercent` | 否 | 0–100，默认 100 |
| `hitTest` | 否 | 默认 `false`；一个 action 必须恰好有一层为 `true` |
| `optionalInSimplified` | 否 | 默认 `false` |
| `frameMap` | 否 | 整体为 `null`，或由 `frameCount` 个整数/`null` 组成的数组 |

`frameMap` 字段整体显式写为 `null` 与省略该字段完全相同：第 N 个 action 帧读取该 layer 的第 N 个本地帧。从 `row`、`startColumn` 开始按从左到右读取，超过本行列数后继续下一行。

`frameMap` 为数组时，数组长度必须恰好等于 action 的 `frameCount`。整数是本地图层帧索引，必须在 `0..2399` 内；可以映射到 action 帧数之外的本地格，也可以重复以复用一格。只有 `frameMap` 数组中的某一项为 `null` 时，对应的 action 帧才不绘制此 layer。被引用格最终还必须位于对应 atlas 内，否则图像目录加载阶段失败。

`mirrorOf` 动作必须完整声明自己的 `frameCount`、时长和 `layers`，可以在两侧图层中引用同一组图格。源 action 必须存在、不能自身也是镜像，并且两者 role 相同、方向相反。运行时先正常合成镜像 action 自己的全部层，再把整张合成图、身体图和身体几何一起水平翻转。

## 锚点等式和跨帧定位

所有层共享一个世界锚点 `(0, 0)`。缩放后的层尺寸为：

```text
scaledWidth  = round(cellWidth  × scalePercent / 100)
scaledHeight = round(cellHeight × scalePercent / 100)
```

未镜像 layer 左上角相对世界锚点的位置是：

```text
layerLeft = offsetX - round(anchorX × scalePercent / 100)
layerTop  = offsetY - round(anchorY × scalePercent / 100)
```

运行时求当前帧所有实际绘制层的并集 `union`，然后得到窗口内公开锚点：

```text
renderedAnchor = (-union.left, -union.top)
renderedLayerTopLeft = (layerLeft - union.left, layerTop - union.top)
```

因此任一层相对锚点的位置始终满足：

```text
renderedLayerTopLeft - renderedAnchor == (layerLeft, layerTop)
```

切帧、切换 full/simplified 或窗口尺寸变化时，程序保持公开锚点的全局位置不动。宽特效可以让窗口向身体两侧扩展，但不会推动身体在桌面上跳动。

镜像后的合成宽度为 `W` 时：

```text
mirroredAnchorX = W - renderedAnchorX
mirroredBodyX   = W - bodyRect.x - bodyRect.width
```

注意这里是 `W - x`，不是 `W - 1 - x`；公开锚点可位于像素边界。整张图与 `bodyImage` 同时翻转。

## 身体层：命中、拖动、尺寸和位置

每个 action 恰好一个 `hitTest: true` layer，这一层就是身体层。运行时从它单独生成 `bodyImage` 和 `bodyRect`：

- 鼠标左/中/右键、双击和拖动起点只检查身体层 alpha；伸到身体外的光环、尾迹和宽特效不能接收点击或开始拖动。
- 宠物的保存位置、移动目标、屏幕夹取和对外尺寸都使用身体矩形，而不是所有层的并集窗口。
- 拖动偏移相对身体左上角计算，特效出现或消失不会改变抓取位置。
- hover alpha、穿透判断同样读取 `bodyImage`，不会把特效算作身体。
- `opacityPercent` 会作用于身体 alpha；身体 layer 的 `frameMap` 数组中对应 action 帧的一项为 `null` 时，该帧会产生透明身体。通常不要把身体层设为完全透明或 `optionalInSimplified: true`。

## Full 与 Simplified 特效质量

`full` 绘制该帧所有未被 `frameMap` 数组当前项 `null` 跳过的 layer。`simplified` 在此基础上再跳过 `optionalInSimplified: true` 的层；它不会改变动作进度、当前 form、身体 layer、身体世界坐标或窗口保存位置。

由于并集只包含实际绘制的层，simplified 的窗口尺寸和 `renderedAnchor` 数值可以比 full 小；上述锚点等式保证身体相对世界锚点仍相同。切换质量会在当前动作、当前帧上重新合成。

每一种特效质量下的每一个 action 帧都必须至少有一层实际绘制。若某个 action 帧在所有 layer 的 `frameMap` 数组中对应项都是 `null`，full 也没有内容；若 simplified 下该帧所有未被数组项 `null` 跳过的 layer 都是 `optionalInSimplified: true`，简化质量同样没有内容。运行时不会生成一个无层帧，而会拒绝渲染并报告：

```text
action <id> frame has no rendered layers
```

身体 layer 的 `frameMap` 数组当前项为 `null` 不一定立即触发该错误：只要仍有其他实际绘制层，帧可以合成，但 `bodyImage` 会变成同尺寸的全透明图，身体命中消失。身体 layer 若标为 `optionalInSimplified: true`，simplified 合成图不会画它，运行时却仍从源格生成 `bodyImage`，可能形成“身体不可见但仍可点击”的区域；当其余层也被省略时还会触发无层错误。制作者应让身体在每帧都有本地帧、不要把身体标为 optional，并逐 action、逐 frame 验证 full 与 simplified 两种质量；失败消息可用于定位并隔离有问题的宠物包，而不应靠全空帧表达“暂时隐藏”。

## Form 对象和注视限制

每个 form 声明下列字段。默认形态须包含左右移动。

| 字段 | 规则 |
|---|---|
| `label` | 1–80 个可打印字符 |
| `idleAction` | 已存在、role 为 `idle`；静止非默认形态也可使用通往该形态的转换中明确列为驻留候选的有限 `interaction` |
| `moveRightAction` | 已存在、role 为 `move`、方向为 `right`；必须与 `moveLeftAction` 配对 |
| `moveLeftAction` | 已存在、role 为 `move`、方向为 `left`；必须与 `moveRightAction` 配对 |
| `extraMoveRightActions`、`extraMoveLeftActions` | 分别可选，字符串数组（去重、不可与主 `moveRightAction`/`moveLeftAction` 重复），引用同方向、role 为 `move` 的额外飞行/移动变体。闲逛选向时按各动作 `autoplayWeight` 与 `cooldownMs` 与主移动动作联合加权抽样，各自独立沿用自身的 `takeoffAction`/`landAction`。 |
| `burstRightAction`、`burstLeftAction` | 分别可选，引用方向相符的 `burstMove`。全包只要有一处显式绑定，各形态就只使用自己声明的方向。全包均省略时沿用原有全局遁光规则。 |
| `minDurationMs`、`maxDurationMs` | 可选，两项共同声明为 0–1,200,000 的整数，最小值不能大于最大值。默认形态也可声明。 |
| `allowWander` | 可选布尔值；设为 `true` 时必须有左右移动。省略时，有一个主移动动作的自主权重大于 0 即允许闲逛 |
| `gazeAction` | 可选；已存在、role 为 `gaze` |
| `representativeAction` | 已存在的 action；用于表示当前 form |
| `interactionActions` | 1–128 个互不重复、role 为 `interaction` 的 action ID |
| `speakingAction` | 可选，引用默认说话动画，role 为 `interaction` 且轮次有限 |

静止的非默认形态可以同时省略左右移动，仍需声明待机、代表动作和互动。只有 `defaultForm` 可以声明 `gazeAction`，非默认形态暂停普通鼠标注视。默认 form 可以省略 `gazeAction`。注视帧从正上方 0° 开始按顺时针等角度排列。自动注视使用全部 16、32 或 64 个方向，右键“观察方向”仍提供 16 个测试角度。`gazeAnchorRatio` 按身体矩形的宽、高指定归一化注视原点，`x` 从左向右，`y` 从上向下。

完整过渡优先播放从当前形态到目标形态的 `enterAction`，其次播放相反方向定义的 `exitAction`。如两者都不存在，`formTransitionEffect.action` 在源形态待机第 0 帧之上播放，达到 `swapFrame` 后改在目标形态待机第 0 帧之上播放。两层按各自锚点对齐，身体命中跟随待机图。特效动作的音轨在开场同步启动。`swapFrame` 必须小于特效动作的帧数。省略共享特效时，各非默认形态须有连回默认形态的正向或反向专属转换，可经默认形态中转。

`peerUniform` 在进入形态时抽取驻留时长，期限届满后从其余形态等概率抽取下一站。五形态包中每个候选的概率为 1/4。锁定会暂停计时，当前形态的普通互动、闲逛和遁光仍可用。形态自身的时长区间优先，其次使用与默认形态连接的转换时长。两者均省略时，按声明的互动数为每项分配 15–30 秒，空列表按一项计算，两个界限各自封顶为 20 分钟。

## 角色语音与说话动画

在 `pet.json` 同目录放置可选的 UTF-8 `voice.json`，按照 [语音包 JSON Schema](../schemas/voice-pack.schema.json) 声明 `schemaVersion: 1` 和 `clips`。清单最大 1 MiB，包含 1–256 条语音。原有 v4 包可以继续直接使用，角色语音拥有独立于动作音效的开关、音量、字幕和自动播放设置。

| `clips[]` 字段 | 规则 |
| --- | --- |
| `id`、`category` | 必填，以小写字母开头，后续可含大小写字母、数字、`_` 或 `-`，最多 64 个字符。clip ID 忽略大小写后也必须唯一 |
| `file` | 必填，与 clip ID 精确对应的 `voice_<clip_id>.wav` 裸文件名。文件大小 1 字节–8 MiB，必须有有效 RIFF/WAVE 文件头 |
| `text` | 必填，1–500 个可打印字符，显示在语音字幕气泡内 |
| `durationMs` | 必填，1–1,200,000 毫秒，音频不可用时用于字幕计时 |
| `speechStartMs`、`speechEndMs` | 可选，记录音频内台词的起止毫秒数，满足 `0 <= start < end <= durationMs`，默认覆盖整段 |
| `volume` | 可选，0–1，默认 1。播放增益为用户设置、包默认音量与本项的乘积 |
| `weight` | 可选，0–100 的整数，默认 1。设为 0 时只接受按 ID 点播 |
| `forms` | 可选，已声明的形态 ID 列表。省略或为空时适用于各形态 |
| `actions` | 可选，已声明的动作 ID 列表。自动播放按当前动作匹配，手动播放优先匹配当前动作 |
| `triggers` | 可选，自动播放的事件 ID 列表，例如 `interaction`、`greeting`。省略或为空时仍能手动播放 |
| `speakingAction` | 可选，引用该台词专用的有限 `interaction` 动作 |

`voice.json` 和已声明 WAV 均须为非链接的普通文件。标准版与高清版打包工具会收集并校验这些语音资源。`defaults.cooldownMs` 控制自动语音冷却，默认 25,000 毫秒，范围 0–1,200,000。`defaults.volume` 为 0–1，默认 1。

仓库内的 `tools/import_voice_library.py` 可从本地语音库生成清单与 WAV。它只导入已通过试听的 `passed_round1` 和 `passed_round2` 条目，并核验每条 clean WAV 的 SHA-256。

说话动作沿用 `pet.json` 的动作和图集格式。为形态制作轻量的有限 `interaction` 片段，可设 `speakingOnly: true` 并在 `forms.<formId>.speakingAction` 绑定默认动作。语音系统依次查找以下配置，以当前台词和形态解析说话动作。

1. `clips[].speakingAction`
2. `speakingActions.formCategories.<formId>.<category>`
3. `speakingActions.categories.<category>`
4. `speakingActions.forms.<formId>`
5. `pet.json` 的 `forms.<formId>.speakingAction`

运行时重复播放选中的片段，直到当前台词结束，再恢复原有画面。未配置说话动作的包会在播放语音和显示字幕时继续原有动画。标记为 `speakingOnly` 或被任一说话动作绑定引用的动作会从互动随机、动作展示、动作菜单和数字快捷键候选中排除，即使填了普通互动权重或显式快捷键。

## Transformation

transformation 为两种形态提供专属进入和退出动作。在原有的默认形态调度下，它还可以定义一段驻留演出。

```json
"becomeAnimal": {
  "label": "变成小动物",
  "fromForm": "defaultHuman",
  "toForm": "smallAnimal",
  "enterAction": "transformEnter",
  "residentActions": [{"action": "animalRest", "weight": 100}],
  "exitAction": "transformExit",
  "minDurationMs": 25000,
  "rampDurationMs": 20000,
  "maxDurationMs": 60000,
  "exitChanceAfterMin": 8,
  "exitChanceAfterRamp": 22,
  "avoidResidentRepeat": true,
  "showInMenu": true
}
```

| 字段 | 规则 |
|---|---|
| `label` | 1–80 个可打印字符 |
| `fromForm` | 已声明的起始形态 |
| `toForm` | 已声明的 form |
| `enterAction` | 已声明的 action |
| `residentActions` | 1–128 个互不重复的 `{action, weight}`；`weight` 为 1–100 |
| `exitAction` | 已声明的 action |
| `minDurationMs` | 0–1,200,000 |
| `maxDurationMs` | 0–1,200,000，且不小于最短值 |
| `rampDurationMs` | 可选整数，0 到最长与最短驻留时间之差；从最短驻留时间开始计算渐变 |
| `exitChanceAfterMin` | 可选，达到最短驻留时间时的退出概率，0–100 的整数 |
| `exitChanceAfterRamp` | 可选，渐变完成后的退出概率，0–100 的整数，至少等于 `exitChanceAfterMin` |
| `avoidResidentRepeat` | 可选布尔值，默认 `false`；有多个候选时避免连续抽取同一动作 |
| `showInMenu` | 布尔值 |
| `autoplay` | 可选，见“Bucket 自主调度” |

进入片段完成后，运行时把当前 form 设为 `toForm`。固定定时从进入片段开始时计时，deadline 在最短和最长时间的闭区间内随机抽取。渐进驻留从进入片段完成后计时，要求三个渐进字段一起出现。达到最短时间后，每次驻留动作完整结束时按概率检查退出。概率从 `exitChanceAfterMin` 线性升到 `exitChanceAfterRamp`，渐变结束后维持后者，达到最长驻留时间即退出。`rampDurationMs: 0` 时直接采用渐变后的概率。

`avoidResidentRepeat` 开启且有多个候选时，先排除刚播放的动作，再按权重抽一项。渐进驻留中，若抽中的下一动作按当前速度、帧时长、重复和末帧停留计算的总播放时间会超过最长驻留时间，就直接播放 `exitAction`，不重新抽取。退出动作完成后回到 `defaultForm`。南宫婉的月下屋檐使用 25 秒最短驻留、20 秒渐变和 60 秒最长驻留。

驻留动作宜首末帧共享同一姿势。让进入动作的末帧和退出动作的首帧也对齐该姿势，可减少随机切换时的跳变。

进入、驻留和退出的动作应能完整结束。专用于转换的互动动作可以省略在 `forms.*.interactionActions` 中，并使用 `showInMenu: false`、`autoplayWeight: 0`、`includeInShowcase: false`，让它们只在转换流程中出现。

南宫婉、紫灵处于渐进驻留时，从动作菜单或形态菜单再次选择当前形态，会在当前片段播完后自然退出。宋玉持有宝莲铃或古筝时，再次手动选择当前形态可播放 `representativeAction`。循环代表动作只播放一轮。手动切换到另一非默认形态时，先播放当前形态的退出动作，再开始最后请求的转换。

## Sequence、repeat、hold、formAfter 与 safeStop

`pet.json` 和 `addon.json` 仍接受可选的 `sequences` 字段。以下字段供旧包校验使用，桌面菜单、调节界面和自主调度均已移除序列入口。

sequence 可声明 1–128 个显式 step，也可通过 `currentFormAction` 调用当前形态的移动能力。两种写法互斥。

| `currentFormAction` | 旧版行为 |
|---|---|
| `burstRight`、`burstLeft` | 各形态须绑定对应方向的遁光。手动点选直接调用该形态的遁光按钮，共用方向判定、音效、取消位置和结束行为。 |
| `moveRight`、`moveLeft` | 使用当前形态绑定的移动动作，并播放该动作声明的起飞和落地。空间不足时按现有巡游规则镜像整段。可选的序列级 `repeatCount` 仅重复巡航，默认 1，上限 20。遁光固定为 1。 |

例如 `{"label":"御风起落巡游","showInMenu":true,"currentFormAction":"moveRight","repeatCount":2}` 会在起飞和落地之间播放两轮巡航。排队的巡游在开始播放时读取当时的形态。

```json
"shapeBurst": {
  "label": "形态连段",
  "showInMenu": true,
  "steps": [
    {
      "action": "wideSpell",
      "repeatCount": 2,
      "holdMs": 125,
      "formAfter": "smallAnimal",
      "safeStopAfter": false
    },
    {
      "action": "animalRest",
      "repeatCount": 1,
      "holdMs": 0,
      "formAfter": "defaultHuman",
      "safeStopAfter": true
    }
  ]
}
```

显式序列包含 `label`、`showInMenu`、`steps`，以及可选的 `autoplay`。其 step 字段如下。

| 字段 | 规则 |
|---|---|
| `action` | 已声明的 action；不能引用另一个 sequence |
| `repeatCount` | 1–20；该 step 重启并完整播放 action 的次数 |
| `holdMs` | 0–10000；step 的所有完整播放结束后再保持末帧 |
| `formAfter` | 可选；step 完整结束后把当前 form 设为该 form |
| `safeStopAfter` | 布尔值；该 step 结束后是否允许已提出的停止/恢复请求执行硬清理 |

一次“完整播放”仍遵守 action 自己的 `repeatCount` 和 `holdMs`；step 的 `repeatCount` 是外层完整播放次数，step 的 `holdMs` 是所有外层播放之后追加的一次末帧停留。为避免意外相乘，sequence 专用 action 通常把 action 自身写成 `repeatCount: 1`、`holdMs: 0`。

`formAfter` 在动作轮次和 step hold 全部完成后才生效。若它改变了 form，下一条播放命令同时发布新 form，锚点仍保持。sequence 可为常驻循环动作定义复用同一组图格的有限动作。直接引用循环动作时，每次完整播放按一轮处理，仍按 step 设置重复和停留。

`safeStopAfter` 不会自行停止 sequence。它只是安全边界：只有已经有停止或恢复请求时，运行时才在该 step 完成后清空剩余 step、回到默认 form 并执行 cleanup。没有安全边界时，sequence 会继续到后续 step；序列自然完成后保留最后一个 `formAfter` 指定的 form，除非恢复请求要求再经 transformation exit 返回默认 form。

## Started、pending、restore 与 cleanup

运行时一次只执行一个 transformation 或 sequence：

- 空闲时接受请求，第一条 action 命令带上 `started kind/key/manual`，此时才记为真正 started。
- 忙碌时自动请求不排队。手动请求只保留一个 pending；后来的手动 transformation/sequence 会覆盖先前 pending。
- pending 不提前记 cooldown。当前过程到达可启动边界、pending 真正开始时才记账。
- transformation 的普通停止会在 enter 或 resident 动作完整结束时转入 exit，不从半帧切断。
- “恢复默认形态”会清除 pending。空闲非默认形态先播放对应 transformation 的 exit；忙碌时设置停止/恢复请求，sequence 只在 `safeStopAfter` 执行硬清理，没有安全边界时自然播完后再恢复。
- `hard cleanup` 可从任意边界调用且幂等：清除 transformation、sequence、pending、repeat、hold 和 form 状态，回到 `defaultForm`。显示上改用默认 idle 第一帧的**身体图像本身**，因此所有特效层都会被剥离，即使特效没有标记 `optionalInSimplified`。

开始拖动、切换宠物、退出程序、开始其他普通动作或动作展示时，控制器会立即清理当前流程。关闭「自动切换形态」后，南宫婉和紫灵会继续按原权重播放驻留动作，并暂停概率退出和最长时限。重新开启后，控制器在当前片段播完时按已驻留时间继续判断。宋玉的固定定时形态关闭开关后会停留在该形态的待机，重新开启后恢复原来的自动调度。两种模式都可用「恢复默认形态」播放对应的退出片段。

## Bucket 自主调度和共享冷却

只有 transformation 的可选 `autoplay` 会成为长事件候选：

```json
"autoplay": {
  "bucket": "shapeEvents",
  "weight": 3,
  "minDelayMs": 30000,
  "maxDelayMs": 60000,
  "cooldownGroups": ["sharedShape"]
}
```

`cooldownGroups` 在根对象声明：

```json
"cooldownGroups": {
  "sharedShape": {"cooldownMs": 120000}
}
```

字段边界：

- `bucket`：技术键。
- `weight`：1–100 的整数。
- `minDelayMs`、`maxDelayMs`：0–1,200,000，且最短不大于最长。
- `cooldownGroups`：0–32 个互不重复、已声明的 group ID。
- group 的 `cooldownMs`：0–1,200,000。

调度语义：

1. 一个 bucket 只有一个 deadline，不是每个候选一个。reset 时从该 bucket 的闭区间 `[minDelayMs, maxDelayMs]` 抽一次延迟。
2. 同 bucket 所有候选的最短/最长延迟和 `cooldownGroups` 顺序必须完全相同；`weight` 可以不同。
3. 到期时只在该 bucket 当前可用候选中按 `weight` 加权选择一个。不同 bucket 的权重不互相比较；多个 bucket 同时到期时先处理 deadline 更早的 bucket。
4. 候选以各自的 `fromForm` 为起始形态，自动选择受漫游、注视、形态切换和当前播放状态限制。暂停不会消费 deadline。
5. 候选真正 started 时才更新它列出的共享 cooldown，deadline 使用 `max(旧值, startedTime + cooldownMs)`，较早记录不能缩短已有冷却。
6. 手动 started 同样写共享 cooldown，但不消费、不重抽 bucket deadline；自动 started 才从开始时刻为该 bucket 抽取下一 deadline。
7. deadline 已到但因共享 cooldown或当时状态没有可用候选时，应用会 `defer`：把所有已经到期的 bucket 移到 `now + 1000ms`，避免热轮询。这不是抽取一个新的完整延迟窗口。

## 最小分层片段

下面展示宽特效与身体的关键写法；完整可运行的测试包见 [`tests/fixtures/pets/multiformV4`](../tests/fixtures/pets/multiformV4)。

```json
"wideSpell": {
  "label": "宽幅几何波",
  "role": "interaction",
  "frameCount": 3,
  "frameMs": 80,
  "layers": [
    {
      "atlas": "effects",
      "row": 0,
      "startColumn": 0,
      "anchorX": 192,
      "anchorY": 208,
      "optionalInSimplified": true,
      "frameMap": [0, null, 2]
    },
    {
      "atlas": "character",
      "row": 6,
      "startColumn": 0,
      "anchorX": 96,
      "anchorY": 208,
      "hitTest": true,
      "frameMap": [0, 1, 2]
    }
  ]
}
```

## 校验、隔离与错误消息

建议在仓库根目录运行：

```powershell
& .\.venv\Scripts\python.exe -m pytest tests\test_pet_pack_fixture.py tests\test_pet_registry.py tests\test_animation_catalog.py -q
```

测试包还会用 Draft 2020-12 validator 直接校验 `pet.json`。制作者自己的包最终仍应经过 `PetRegistry(..., validator=AnimationCatalog.load_definition)`，因为运行时还会检查文件、图像和跨引用。

某个包失败时只忽略该包，并把目录和错误写入 `%LOCALAPPDATA%\DesktopCompanion\logs\DesktopCompanion.log`；其他宠物包继续加载。常见原始错误消息示例：

| 错误消息 | 含义 |
|---|---|
| `invalid pet id` | ID 不符合 camelCase 技术键 |
| `pet id must match its directory name` | ID 与目录名的字符或大小写不同 |
| `manifest contains unknown fields: spritesheetPath` | 根对象包含旧字段或拼写有误 |
| `atlases.effects atlas file is missing` | atlas 文件不存在 |
| `pet.json is too large (maximum 1024 KiB)` | 清单文件大小超限 |
| `encoded atlas files may total at most 2560 MiB` | 所有 WebP 编码大小超限 |
| `atlases may contain at most 48,000,000,000 decoded pixels` | 解码像素总量超限 |
| `actions.wideSpell must contain exactly one of frameMs or frameDurations` | 时长字段缺失或同时出现 |
| `actions.wideSpell must contain exactly one hitTest layer` | 没有身体层或有多个身体层 |
| `actions.wideSpell.layers[0].frameMap length must match frameCount` | 映射长度错误 |
| `actions.wideSpell.layers[0].frameMap entries must be null or integers from 0 through 2399` | 映射值不是 `null` 或超出本地索引范围 |
| `action layer references an unavailable effects atlas cell` | 取帧越过 atlas 格网 |
| `action wideSpell frame has no rendered layers` | 当前质量下该帧所有 layer 都被 `frameMap` 数组项 `null` 或 optional 规则跳过 |
| `forms.smallAnimal references an unknown action` | form action 引用不存在 |
| `only the default form may define gazeAction` | 非默认 form 声明了 gaze |
| `autoplay bucket shapeEvents references an unknown cooldown group` | bucket 使用未声明共享冷却 |
| `autoplay bucket definitions must match` | 同 bucket 的延迟或 group 列表不同 |
