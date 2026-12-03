# 宠物包模板

复制本目录并将副本和其中 `pet.json` 的 `id` 改为同一个 ID，例如 `snowCat`。按模板的四行绘制待机、向右移动、互动和向右快速移动，保存为透明 `spritesheet.webp`，与清单放在同一个目录。

模板使用一个形态和一张 8 列 × 4 行的图集，每格 `192 × 208`，整张图集 `1536 × 832`。两个向左动作通过各自的层引用同一行素材，并使用 `mirrorOf` 水平翻转。删掉可选的 `dashRight`、`dashLeft` 和最后一行，即可仅保留普通移动。增加互动时，把动作 ID 加入形态的 `interactionActions`。

制作和安装步骤见[添加新宠物指南](../../docs/添加新宠物指南.md)，字段限制见[宠物包格式](../../docs/pet-pack-format.md)和 [JSON Schema](../../schemas/pet-pack.schema.json)。
