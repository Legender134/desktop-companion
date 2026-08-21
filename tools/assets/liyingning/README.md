# 李缨宁宠物源素材

本目录保存李缨宁 v3 宠物包的可复现美术源文件。发布目录仍只能包含
`pet.json` 和 `spritesheet.webp`。

- `rebuild-ep187-v1/`：以第 187 话正片为最高依据的新一代规范、母版与动作源；
  这是后续 canonical builder 的唯一正式输入目录。
- 根目录原有的 `chroma/` 与 `transparent/`：旧第 11 集预告阶段的历史源文件，
  保留用于审计和局部候选复核，不再代表正片默认状态。

- `chroma/`：旧预告阶段以纯洋红背景生成的角色母版、待机、左右轻步和持刀拜见关键姿势；
  其中持刀拜见已被第 187 话正片证据淘汰，仅作历史审计。
- `transparent/`：使用项目图像生成技能的 `remove_chroma_key.py` 去底后的构建输入。
- `private-reference/liyingning/official-preview/`：本地研究用官方预告定格，不纳入版本控制，
  也不会进入安装包。

角色名以官方正片与站内标题的“李缨宁”为准。第 187 话重建动作刻意保持精简：
待机眨眼、分别绘制的左右自然步行、正片中的空手抱拳拜见，以及通过独立复核后才可
采用的出鞘长刀展示；没有补画未经原片确认的术法。

从第 187 话透明源文件重建宠物包与 QA 预览：

```powershell
python tools\build_liyingning_pet.py
```

构建结果写入 `src/shiyi_desktop_pet/resources/pets/liyingning/`，深浅背景、动作图集和
75% / 100% / 125% 缩放检查写入被忽略的 `work/liyingning-ep187-preview/`。
