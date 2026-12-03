# 宠物制作脚本归档

紫灵和南宫婉的一次性制作脚本按角色保存在 [ziling/](ziling/) 和 [nangongwan/](nangongwan/)。复用的制作和验证入口见 [宠物媒体工具链运维说明](../../docs/development-pet-toolchain.md)。

从项目根目录运行脚本可使用文件路径或 Python 模块名。下面以南宫婉屋檐制作回顾的命令帮助为例。

~~~powershell
& .\.venv\Scripts\python.exe .\tools\archives\nangongwan\render_nangongwan_rooftop_making_of.py --help
& .\.venv\Scripts\python.exe -m tools.archives.nangongwan.render_nangongwan_rooftop_making_of --help
~~~

历史清单按原制作时期保留，与原始图集和校验记录配套。当前制作和安装使用[宠物包格式](../../docs/pet-pack-format.md)。旧格式的历史出包和入库验证须使用与该档案匹配的运行时和隔离副本。各归档内 `scripts/` 是原始脚本快照。

南宫婉的屋檐制作回顾从 [2.4.6 归档清单](nangongwan-complete-showcase-v2.4.6/pet.json)读取 V9 动作名称和逐帧时长。重建旧版完整动作时，先将 2.4.6 归档的 `pet.json` 和 `spritesheet.webp` 复制到隔离目录，再用 `build_nangongwan_complete_showcase_action.py --pet-dir <隔离宠物目录>`；归档前状态和审阅结果写入该目录的同级目录。旧屋檐图集生成输出位于 `work/moonlit-rooftop-state/`，历史参考板输出位于 `work/moonlit-chestnut-redesign/`。

紫灵旧版 promotion 在 `work/ziling-v3-promotion-replay/` 重演。该目录需预先放入历史 `ziling/` 初始包，原版候选和报告仍从制作记录读取。

南宫婉的完整展示校验需要原图 SHA-256 匹配的背景，以及 `work/nangongwan-moonlit-rooftop-history/` 中保留的图集、清单和时间线。pytest 默认从 `work/nangongwan-action-showcase-450px/background.png` 取背景，也可通过环境变量 `NANGONGWAN_SHOWCASE_BACKGROUND` 指定原文件。将冷备份还原到隔离目录时，可用 `NANGONGWAN_HISTORY_ROOT` 指向含这些 `work/` 路径的目录。需要历史素材的测试标为 `historical_assets`，其余逻辑校验使用临时生成的素材。

三种旧月景的逐像素重建用 Pillow 12.3.0 已复核。若测试环境使用其他版本，可将 `NANGONGWAN_HISTORY_PILLOW` 设为包含 Pillow 12.3.0 的 `PIL/` 包目录的父目录。仅此项历史校验会在子进程中加载指定版本。
