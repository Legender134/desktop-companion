# 桌面灵伴（DesktopCompanion）v3.9.1

> 面向 **Windows 10 / 11 x64** 的轻量高帧透明桌面宠物。安装包仅 **`25.42 MiB`**（内置默认灵伴 **十一** 与完整运行库），其余角色均提供 **轻享 / 原画 24 FPS / 母带 60 FPS（4K 超分）** 三档按需画质、官方动漫原声配音与头顶精准锚定字幕、**多宠同屏召唤**、**本地 AI 角色对话（自带角色人设与加密密钥保存）**、**灵伴壁纸同步**、**角色部位点击交互**、**60 FPS 宽幅电影级大招极速无闪影渲染**，以及独立 **42 首《凡人修仙传》官方原声音乐包**，全部模块化托管于杭州云端，在软件内「**灵伴馆**」与「**更新与反馈**」按需高速下载或随时切换卸载；更新链路全程采用 **Ed25519 离线验签 + 4 线程直拉不可变 CAS 增量对象** 与 **零垃圾自动清理**。

<p align="center">
  <img src="docs/images/hub-gallery-store.png" alt="桌面灵伴 v3.9.1 灵伴馆与云端灵伴商店" width="900" />
</p>

---

## 灵伴一览

安装包仅内置 **十一**（离线开箱即用，不占多余空间），**南宫婉（正片 3D / Q 版）、宋玉、紫灵** 以及后续新增角色全部通过主控台「灵伴馆 → 云端灵伴商店」按需从杭州服务器高速下载，三档画质可自由下载、切换或单独删除：

| <img src="docs/images/pet-shiyi.png" alt="十一" height="168" /> | <img src="docs/images/pet-nangongwan3d.png" alt="南宫婉" height="168" /> | <img src="docs/images/pet-songyu.png" alt="宋玉" height="168" /> | <img src="docs/images/pet-ziling.png" alt="紫灵" height="168" /> | <img src="docs/images/pet-nangongwan.png" alt="南宫婉Q版" height="168" /> |
| :---: | :---: | :---: | :---: | :---: |
| **十一**（默认内置） | **南宫婉**（云端按需） | **宋玉**（云端按需） | **紫灵**（云端按需） | **南宫婉 Q 版**（云端按需） |
| 银黑经典虎斑猫<br>16 向平滑注视<br>离线常驻保底 | 蓝银常服 / 朱雀环 / 落云宗<br>3 形态 48 动作 + 6 宽幅神通 · 51 条原片配音<br>轻享 `69.3` / 原画 `167.3`<br>60fps 母带 `926.3 MiB` | 白凤常服 / 宝莲铃 / 抚古筝<br>3 形态 43 动作 · 40 条原片配音<br>抚琴原声/曲库伴奏双模式<br>轻享 `47.2` / 原画 `159.3`<br>60fps 母带 `867.6 MiB` | 紫纱 / 白衣 / 辞别 / 天南 / 霓裳<br>5 形态 79 动作 · 60 条原片配音<br>紫金莲涡直切 · 纯光球遁光<br>轻享 `92.1` / 原画 `208.1`<br>60fps 母带 `1,156.6 MiB` | Q 版仙子 · 64 向细腻注视<br>屋顶赏月双形态 · 纯粉光遁光<br>轻享 `22.9 MiB` |

> **附加模块化资源（云端按需）**：
> - **南宫婉 · 宽幅神通扩展包**（`nangongwan3d/wide-spells`，三形态 6 组 `2560×1440` 60 FPS 电影级神通动作与官方 CV 混音，母带版 `2.26 GiB`）；
> - **全角色形态联动 4K 壁纸库**（覆盖南宫婉 3 形态 / 宋玉 3 形态 / 紫灵 5 形态，共 11 张 `3840×2160` 角色主题 4K 壁纸，随切换形态自动联动桌面壁纸）；
> - **《凡人修仙传》官方原声曲库**（`rmji-ost`，42 首 48 kHz 正片主题曲与配乐，仅 **`95.8 MiB`**），下载后可在快捷浮窗与主控台随时点播、切歌，或与宋玉抚古筝形态联动。

<p align="center">
  <img src="docs/images/desktop-speech-showcase.png" alt="4K 60fps 母带角色与头顶精准锚定语音字幕展示" width="900" />
  <br />
  <sub>4K 60fps 母带实景画质 × 官方动漫原声配音 × 形态自适应头顶精准锚定字幕（含宋玉抚琴坐姿自动贴合）</sub>
</p>

---

## 快速下载与开始使用

**杭州高速直链、Gitee 与 GitHub 三个平台均仅保留最新版本（`v3.9.1`）**，普通用户任选一个渠道下载 `DesktopCompanion-3.9.1-setup.exe`（`25.42 MiB`）即可：

| 渠道 | 下载入口 | 说明 |
|---|---|---|
| **杭州国内高速直链（推荐）** | [DesktopCompanion-3.9.1-setup.exe](http://47.98.123.93:47635/downloads/DesktopCompanion-3.9.1-setup.exe) | 国内直连满速、支持断点续传 |
| **Gitee Release（国内镜像）** | [Gitee v3.9.1 发布页](https://gitee.com/legender134/desktop-companion/releases/tag/v3.9.1) | 直传 25 MB 安装包与 `SHA256SUMS.txt` |
| **GitHub Release** | [GitHub v3.9.1 发布页](https://github.com/Legender134/desktop-companion/releases/tag/v3.9.1) | 国际线路下载与 `SHA256SUMS.txt` |

> **提示**：不要下载代码托管页自动生成的 `Source code`（源代码）压缩包，那不是安装程序。
> **老用户升级**：`v3.7.0` 及更早版本更新至最新版会自动下载完整安装包（`25.42 MiB`）完成平滑迁移；从 **`v3.8.0` 起**，后续版本均采用 **Ed25519 离线验签 + 4 线程直拉不可变 CAS 增量对象更新**，典型升级仅需下载变化文件（`v3.8.1 → v3.8.2` 仅 2 个变化对象），原有设置与 `%APPDATA%\DesktopCompanion\` 下的所有角色与资源包完好保留。

### 三步上手

1. 下载并双击 `DesktopCompanion-3.9.1-setup.exe` 完成安装（无需管理员权限，无需安装 Python / Qt）。
2. 双击桌面「**桌面灵伴**」快捷方式启动，默认由 **十一** 陪伴。
3. 右键桌宠打开**玻璃拟态快捷浮窗**，或进入**灵伴主控台 → 灵伴馆**，点击云端角色卡片一键下载 **轻享 / 原画 24fps / 母带 60fps** 任意档位（支持直接单独下载原画或母带，无需先下轻享）。

其他文档入口：[新手使用指南](docs/新手使用指南.md) · [完整更新日志](CHANGELOG.md) · [添加新宠物指南](docs/添加新宠物指南.md) · [统一宠物包格式](docs/pet-pack-format.md)

---

## 界面与核心特性展示

### 1. 三档按需画质与灵伴馆云端商店（轻享 / 原画 24 FPS / 母带 60 FPS）
- **三档独立可选、随时热切换**：
  - **轻享（Standard）**：低帧轻量分辨率，最省磁盘与内存；
  - **原画（HD · 24 FPS）**：动漫原片满帧 + 1.5×/2× HiDPI 逐行分片，日常主力画质；
  - **母带（UHD · 60 FPS）**：4K 超分 + 60 FPS 光流插帧逐行分片，**支持 300% 缩放发丝纤毫毕现**。
- **全流程事务安全与一键热更新**：下载带实时进度条、随时取消、SHA-256 校验、断网优雅降级，以及 `.pack-receipt.json` 自动更新检测——云端资源包迭代升级后（如动作稳像、纯光球遁光优化、原声恢复），灵伴馆自动提示一键热重载，无需重新安装软件。

<p align="center">
  <img src="docs/images/hub-cloud-ziling.png" alt="灵伴馆三档画质热切换与多角色管理" width="900" />
</p>

### 2. 玻璃拟态快捷浮窗 × 角色语音字幕 × 42 首正片曲库
- **玻璃拟态右键浮窗（`PetQuickPopover`）**：
  - 顶栏一键触发「**随机动作**」「**动作展示**」「**说句话**」，以及独立开关「**角色语音**」「**语音字幕**」；
  - 字幕气泡按当前形态 `idle` 基准帧**精准锁死在人物头顶正上方**，不受衣袖摆动、法术特效、飞行与遁光干扰，切至坐姿形态（如宋玉抚琴）自动贴合坐姿头顶；
  - 支持多形态切换（自动/锁定、完整过渡/直接切换）、宋玉抚琴「**动作原声 / 曲库伴奏**」双模式（选择曲库伴奏时完整播完一首歌再自然收琴）、互动动作逐项独立 `♫` 静音开关、`100%–300%` 实时无卡顿缩放滑块、底部「灵犀低语」悬停说明及两步防误触退出。
- **六页灵伴主控台（`CompanionHubWindow`）**：支持「跟随系统 / 松烟深 / 月白浅」三套主题，内置「灵伴馆」「动作与罗盘」「行为与声音」「显示与系统」「完全设置」「更新与反馈」，在「动作与罗盘」页即可直接浏览并点播 **42 首《凡人修仙传》官方原声曲库**（支持导入本地曲目）。

<table>
  <tr>
    <td width="34%" align="center" valign="top">
      <img src="docs/images/quick-popover-ziling.png" alt="玻璃拟态右键快捷浮窗" width="290" /><br/>
      <sub>右键玻璃拟态快捷浮窗（含语音、曲库与 300% 缩放）</sub>
    </td>
    <td width="66%" align="center" valign="top">
      <img src="docs/images/hub-actions-ziling.png" alt="主控台动作与罗盘及凡人音乐页面" width="590" /><br/>
      <sub>六页主控台 · 多形态、42 首官方原声曲库与 60fps 动作目录</sub>
    </td>
  </tr>
</table>

### 3. 60 FPS 母带渲染引擎 × Ed25519 离线验签与不可变 CAS 更新
- **60 FPS 4K 母带极速渲染管线**：
  - Windows 原生 8-bit 透明分层窗口单 HWND 原子 `QPainter` 合成，彻底消除半透明薄纱、飘带与光效硬裁切及多窗重影；
  - `896 MiB` `ARGB32_Premultiplied` 表面缓存（常驻当前形态待机开篇与遁光）+ 有限动作结束前 `500 ms` 提前预热回待机首帧，彻底消除动作收尾回切待机的掉帧卡顿；
  - 自适应多核条带解码（至多 3 线程、队列 16）+ 真实帧源时间戳节拍驱动，4K 60fps 母带宽幅动作全程丝滑满帧。
- **Ed25519 离线清单签名 + 4 线程直拉不可变 CAS 对象**：
  - 客户端内置零外部依赖纯标准库 RFC 8032 Ed25519 公钥，强制验签发布清单（绑定版本号、安装包 SHA-256 及文件清单哈希），从根源阻断中间人伪造更新；
  - 仅按 SHA-256 并行直拉变化对象（支持 `Cache-Control: immutable` 与断点续传），升级完成自动依据 `.installed-manifest.json` 精准清理旧程序文件，绝不误删用户数据。
- **内置资源包管理与在线反馈许愿**：主控台「更新与反馈」页集中展示软件版本检测、全角色三档资源包开关/清理，以及内置 Bug 反馈 / 功能建议 / 宠物许愿表单（可选附带脱敏运行日志一键同步）。

<p align="center">
  <img src="docs/images/hub-updates-feedback.png" alt="主控台更新与反馈及三档资源包管理页面" width="900" />
</p>

---

## 鼠标、托盘与快捷键

- **左键单击**：按当前宠物权重随机触发原地互动动作，并可同步触发角色语音（不与动作音效互相掐断）。
- **左键拖动**：自由拖动桌宠位置（仅非透明像素响应，透明边缘点击完全穿透到后方窗口）。
- **左键双击**：跳跃 / 特色触发；**中键单击**：随机非位移动作。
- **右键单击宠物**：在宠物旁弹出玻璃拟态快捷浮窗。
- **右下角托盘图标**：右键打开精简托盘菜单，双击唤起并置前宠物；托盘图标与名称随当前切换的宠物实时更新。
- **悬停数字快捷键（`0–9`）**：开启后，仅当鼠标悬停在宠物非透明实体上时按数字键触发对应动作（`0` 随机动作、`1` 回到待机、`2/3` 向右/向左移动、`4–9` 对应角色动作槽位）；其余时刻数字键完全透传给前台应用，不记录任何输入。

---

## 数据目录与安装卸载

| 路径 | 用途 |
|---|---|
| `%LOCALAPPDATA%\Programs\DesktopCompanion` | 应用程序安装目录（当前用户安装，无需管理员权限） |
| `%APPDATA%\DesktopCompanion\settings.ini` | 用户设置、窗口相对位置、角色权重、画质与声音配置 |
| `%APPDATA%\DesktopCompanion\pets\<pet_id>` | 云端下载的轻享版角色包与用户自制 v4 宠物包 |
| `%APPDATA%\DesktopCompanion\hd-packs\<pet_id>` | 云端下载的 24 FPS 原画分片资源包 |
| `%APPDATA%\DesktopCompanion\uhd-packs\<pet_id>` | 云端下载的 60 FPS 4K 母带分片资源包 |
| `%APPDATA%\DesktopCompanion\music-packs\<pack_id>` | 云端下载的官方原声音乐包（如 42 首 `rmji-ost`） |
| `%APPDATA%\DesktopCompanion\addon-packs\<pet_id>\<addon_id>` | 模块化特技扩展包 |
| `%LOCALAPPDATA%\DesktopCompanion\logs\DesktopCompanion.log` | UTF-8 轮转运行日志（单文件上限 1 MiB，保留 3 份） |
| `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\DesktopCompanion` | 开机启动项（仅写当前用户注册表，随时可开关） |

- **自定义资源存储路径**：可在主控台「显示与系统」将所有云端角色包、母带与音乐包一键迁移至其他磁盘分区（支持失败自动回滚）。
- **自制宠物扩展**：点击灵伴馆右上角「打开宠物目录」，将符合 [统一 v4 宠物包格式](docs/pet-pack-format.md) 的目录（`<pet_id>/pet.json` + 透明 WebP 图集 + 可选 WAV 音效 / `voice.json` 配音）放入 `%APPDATA%\DesktopCompanion\pets\`，点击「刷新」即可加载。详见 [添加新宠物指南](docs/添加新宠物指南.md) 与 [`examples/pet-pack-template`](examples/pet-pack-template)。
- **卸载**：在 Windows「设置 → 应用 → 已安装的应用」中卸载「桌面灵伴」，会自动通知运行中实例安全退出并清理安装目录、启动项、缓存与日志（如需保留自制宠物包，卸载前请先备份 `%APPDATA%\DesktopCompanion\pets`）。

---

## 隐私与安全说明

- **联网透明且完全可控**：联网仅用于连接项目自建的杭州服务节点（`47.98.123.93:47635`），用于可选自动更新检测（可在主控台随时关闭）、灵伴馆按需下载云端角色/母带/音乐包，以及用户主动提交的问题与许愿反馈。无广告、无第三方追踪统计、无需账号登录。
- **密码学验签与解压防线**：软件更新强制执行 **Ed25519 离线签名验证**；所有安装包、云端角色包、音乐包与壁纸均强制校验 SHA-256，并内置 Zip-Slip 路径穿越、ADS 备用数据流、Windows 保留名与符号链接拦截，校验通过后再两阶段原子切换落盘。
- **键盘监听零记录**：低级键盘钩子仅在鼠标命中可见宠物像素时响应 `0–9` 数字键，不记录任何按键内容或历史。

---

## 从源码准备、构建与验证

需要 Windows 10/11 x64、CPython 3.12、PowerShell 7 及 Inno Setup 7（或 6，打包安装程序）。仓库根目录执行：

```powershell
py -3.12 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements\dev.txt
& .\.venv\Scripts\python.exe -m pip install -e .
& .\.venv\Scripts\python.exe tools\make_icon.py

# 运行全量单元测试（1,799+ 项离线回归测试）
$env:QT_QPA_PLATFORM = "offscreen"
& .\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_frozen_smoke.py

# 构建仅内置「十一」的冻结程序、执行烟雾测试并生成 24.83 MiB 安装包
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
& .\scripts\build_installer.ps1
& .\.venv\Scripts\python.exe -m pytest tests\integration\test_frozen_smoke.py -q

# 单动作模块化图集原地修补（支持无损裁白、曝光/锐化微调或替换帧序列，不触碰其余动作）
& .\.venv\Scripts\python.exe tools\patch_action_atlas.py --help
```

面向用户的命令行参数彼此互斥：
- `--self-test`：校验内置图集、帧契约与 Qt WebP 插件并输出 JSON（冻结发布版内置 `pets: ["shiyi"]`）。
- `--quit-existing`：通知当前正在运行的实例安全退出。
- `--startup`：开机自启动静默模式，不主动抢占前台焦点。

---

## 排错与声明

- **宠物跑出屏幕或外接显示器断开**：右键托盘图标 → 点击「回到屏幕中央」即可拉回当前光标所在显示器中央。
- **断网环境使用**：内置「十一」及所有已下载至本地 `%APPDATA%\DesktopCompanion\` 的角色、原画/母带包与音乐包均可 100% 离线正常运行；云端商店卡片在断网时优雅降级并提供「重试连接」按钮。
- **校验安装包完整性**：在 PowerShell 运行 `Get-FileHash -Algorithm SHA256 DesktopCompanion-3.9.0-setup.exe` 并与发布页 `SHA256SUMS.txt` 比对。
- **同人内容声明**：南宫婉、宋玉与紫灵为基于《凡人修仙传》角色制作的非官方同人桌面宠物，仅用于学习与交流，相关角色与原作权利归其各自权利人所有，请勿用于商业用途。
- **第三方开源许可**：见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

### 宠物制作工作流（开发者）

宠物制作遵循根目录 [AGENTS.md](AGENTS.md) 与 `video-to-desktop-pet` 技能；业务简报位于 [docs/agent-briefs](docs/agent-briefs)，工具链指南见 [docs/development-pet-toolchain.md](docs/development-pet-toolchain.md)。
