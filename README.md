# 桌面灵伴（DesktopCompanion）v3.8.1

> 面向 **Windows 10 / 11 x64** 的轻量高帧透明桌面宠物。安装包仅 **`24.81 MiB`**（内置默认灵伴 **十一** 与完整运行库），其余角色均提供 **轻享 / 原画 24 FPS / 母带 60 FPS** 三档按需画质，以及 **独立 42 首正片原声音乐包** 与 **南宫婉 4K 宽幅大招扩展包**，全部模块化托管于杭州云端，在软件内「**灵伴馆**」与「**更新与反馈**」按需高速下载或随时卸载；支持 **Ed25519 离线验签 + 直拉不可变 CAS 增量更新** 与 **零垃圾自动清理**。

<p align="center">
  <img src="docs/images/hub-gallery-store.png" alt="桌面灵伴 v3.8.1 灵伴馆与云端灵伴商店" width="880" />
</p>

---

## 灵伴一览

安装包仅内置 **十一**（离线开箱即用），**南宫婉、宋玉、紫灵** 以及后续新增角色全部通过主控台「灵伴馆 → 云端灵伴商店」按需从杭州服务器高速下载，不喜欢的角色完全不占硬盘空间：

| <img src="docs/images/pet-shiyi.png" alt="十一" height="160" /> | <img src="docs/images/pet-nangongwan.png" alt="南宫婉" height="160" /> | <img src="docs/images/pet-songyu.png" alt="宋玉" height="160" /> | <img src="docs/images/pet-ziling.png" alt="紫灵" height="160" /> |
| :---: | :---: | :---: | :---: |
| **十一**（默认内置） | **南宫婉**（云端按需） | **宋玉**（云端按需） | **紫灵**（云端按需） |
| 银黑经典虎斑猫<br>16 向平滑注视<br>离线常驻保底 | Q 版：64 向注视 · 轻享 `22.9 MiB`<br>正片 3 形态 48 动作 + 49 条配音<br>轻享 `64.1` / 原画 `162.1` / 60fps 母带 `852.5 MiB`（+ 4K 宽幅扩展包 `644.5 MiB`） | 白凤常服 / 宝莲铃 / 抚古筝<br>3 形态 43 动作 · 40 条原片语音<br>轻享 `67.4` / 原画 `177.8` / 60fps 母带 `796.6 MiB` | 5 形态等权轮换 · 紫金莲涡直切<br>79 动作 · 60 条原片语音<br>轻享 `130.0` / 原画 `245.9` / 60fps 母带 `1124.1 MiB` |

---

## 快速下载与开始使用

**杭州高速直链、Gitee 与 GitHub 三个平台均仅保留最新版本（`v3.8.1`）**，普通用户任选一个渠道下载 `DesktopCompanion-3.8.1-setup.exe`（`24.81 MiB`）即可：

| 渠道 | 下载入口 | 说明 |
|---|---|---|
| **杭州国内高速直链（推荐）** | [DesktopCompanion-3.8.1-setup.exe](http://47.98.123.93:47635/downloads/DesktopCompanion-3.8.1-setup.exe) | 国内直连满速、支持断点续传 |
| **Gitee Release（国内镜像）** | [Gitee v3.8.1 发布页](https://gitee.com/legender134/desktop-companion/releases/tag/v3.8.1) | 直传 25MB 安装包与 `SHA256SUMS.txt` |
| **GitHub Release** | [GitHub v3.8.1 发布页](https://github.com/Legender134/desktop-companion/releases/tag/v3.8.1) | 国际线路下载与 `SHA256SUMS.txt` |

> **提示**：不要下载代码托管页自动生成的 `Source code`（源代码）压缩包，那不是安装程序。
> **老用户升级**：v3.7.0 及更早版本更新至 v3.8.0 会自动一键下载完整安装包（`24.74 MiB`）完成迁移；从 **v3.8.0 起**，后续版本均采用 **Ed25519 离线验签 + 4 线程直拉不可变 CAS 对象增量更新**，仅下载变化文件并精准清理受管程序文件，原有设置与 `%APPDATA%\DesktopCompanion\` 下的所有资源包完好保留。

### 三步上手

1. 下载并双击 `DesktopCompanion-3.8.1-setup.exe` 完成安装（无需管理员权限，无需安装 Python/Qt）。
2. 双击桌面「**桌面灵伴**」快捷方式启动，默认由 **十一** 陪伴。
3. 右键桌宠打开**玻璃拟态快捷浮窗**，或进入**灵伴主控台 → 灵伴馆**，点击云端角色卡片一键下载 **标准轻享版** 或 **24fps 高清极速版**。

其他文档入口：[新手使用指南](docs/新手使用指南.md) · [完整更新日志](CHANGELOG.md) · [添加新宠物指南](docs/添加新宠物指南.md) · [统一宠物包格式](docs/pet-pack-format.md)

---

## 界面与核心特性展示

### 1. 灵伴馆内置云端商店（按需下载 / 画质切换 / 一键卸载）
- 安装包彻底解耦角色与音乐资源：仅内置「十一」（`24.74 MiB`），云端角色包、24fps 高清包与独立音乐包均按需在软件内下载，后续新增角色在服务端上架即可在客户端实时出现，无需软件发版。
- 点击云端角色卡片可查看透明全身立绘、简介与能力标签，支持**直接单独下载 24fps 高清版**（无需先下载标准版），带实时进度条、取消、SHA-256 校验、断网优雅降级、画质实时切换及非内置角色一键卸载释放硬盘空间。

<p align="center">
  <img src="docs/images/hub-cloud-ziling.png" alt="灵伴馆云端角色详情与一键下载" width="880" />
</p>

### 2. 玻璃拟态快捷浮窗 × 多形态展示与罗盘控制
- **玻璃拟态右键浮窗（`PetQuickPopover`）**：贴身展示形态切换（自动/锁定、完整过渡/直接切换）、逐形态动作展示、互动动作网格（每个动作右侧带独立 `♫` 单独静音开关）、双向位移与 `遁光音 ♫`、底部「灵犀低语」悬停说明及两步防误触退出按钮。
- **六页灵伴主控台（`CompanionHubWindow`）**：支持「跟随系统 / 松烟深 / 月白浅」三套主题，涵盖「灵伴馆」「动作与罗盘」「行为与声音」「显示与系统」「完全设置」「更新与反馈」。

<table>
  <tr>
    <td width="34%" align="center" valign="top">
      <img src="docs/images/quick-popover-ziling.png" alt="玻璃拟态右键快捷浮窗" width="280" /><br/>
      <sub>右键玻璃拟态快捷浮窗</sub>
    </td>
    <td width="66%" align="center" valign="top">
      <img src="docs/images/hub-actions-ziling.png" alt="主控台动作与罗盘页面" width="580" /><br/>
      <sub>六页主控台 · 多形态与动作目录</sub>
    </td>
  </tr>
</table>

### 3. 增量差分更新、零垃圾清理与 24 FPS 逐行分片引擎
- **文件级 CAS 增量更新**：客户端按 SHA-256 与杭州服务端比对，仅下载真正变化的文件（典型升级仅 `2–9 MiB`，秒级完成），带事务备份与失败自动回滚。
- **零垃圾自动清理**：更新完成或覆盖安装后自动删除废弃文件、临时补丁缓存、安装包 `.exe` 与自删除更新脚本，绝不残留垃圾（完整保护 `%APPDATA%\DesktopCompanion` 下的设置、自制宠物与高清包）。
- **高性能原生分层渲染 + 逐行分片解码（`rowStrips`）**：
  - Windows 原生 8-bit 透明分层窗口合成，彻底消除半透明紫纱/丝带/莲涡硬裁切；
  - `ARGB32_Premultiplied` 预缩放表面缓存（175% DPI 下单帧 `< 0.65 ms`）+ 精确 24 FPS 截止时间节拍调度；
  - 高清图集按行分片按需解码 + 后台向前预读，冷切动作首帧解码 `< 40 ms`、单页峰值内存降低 12×。
- **在线反馈与许愿**：主控台内置 Bug 反馈 / 功能建议 / 宠物许愿表单，可选附带脱敏运行日志一键同步至杭州服务端。

<p align="center">
  <img src="docs/images/hub-updates-feedback.png" alt="主控台更新与反馈页面" width="880" />
</p>

---

## 鼠标、托盘与快捷键

- **左键单击**：按当前宠物权重随机触发一个原地互动动作。
- **左键拖动**：自由拖动桌宠位置（仅非透明像素响应，透明边缘点击穿透到后方窗口）。
- **左键双击**：跳跃 / 特色触发；**中键单击**：随机非位移动作。
- **右键单击宠物**：在宠物旁弹出玻璃拟态快捷浮窗。
- **右下角托盘图标**：右键打开精简托盘菜单，双击唤起并置前宠物；托盘图标与名称随当前切换的宠物实时更新。
- **悬停数字快捷键（`0–9`）**：开启后，仅当鼠标悬停在宠物非透明实体上时按数字键触发对应动作（`0` 为随机动作，`1` 回到待机，`2/3` 向右/向左移动，`4–9` 对应角色动作槽位）；其余时刻数字键完全透传给前台应用，不记录任何输入。

---

## 数据目录与安装卸载

| 路径 | 用途 |
|---|---|
| `%LOCALAPPDATA%\Programs\DesktopCompanion` | 应用程序安装目录（当前用户安装，无需管理员权限） |
| `%APPDATA%\DesktopCompanion\settings.ini` | 用户设置、窗口相对位置、角色权重与音效静音配置 |
| `%APPDATA%\DesktopCompanion\pets\<pet_id>` | 云端下载的标准版角色包与用户自制 v4 宠物包 |
| `%APPDATA%\DesktopCompanion\hd-packs\<pet_id>` | 云端下载的 24 FPS 原画分片资源包 |
| `%APPDATA%\DesktopCompanion\uhd-packs\<pet_id>` | 云端下载的 60 FPS 3×/4× 母带分片资源包 |
| `%APPDATA%\DesktopCompanion\addon-packs\<pet_id>\<addon_id>` | 云端下载的模块化特技扩展包（如南宫婉 4K 宽幅仙术） |
| `%LOCALAPPDATA%\DesktopCompanion\logs\DesktopCompanion.log` | UTF-8 轮转运行日志（单文件上限 1 MiB，保留 3 份） |
| `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\DesktopCompanion` | 开机启动项（仅写当前用户注册表，随时可开关） |

- **自制宠物扩展**：点击灵伴馆右上角「打开宠物目录」，将符合 [统一 v4 宠物包格式](docs/pet-pack-format.md) 的目录（`<pet_id>/pet.json` + 透明 WebP 图集 + 可选 WAV 音效）放入 `%APPDATA%\DesktopCompanion\pets\`，点击「刷新」即可加载。详见 [添加新宠物指南](docs/添加新宠物指南.md) 与 [`examples/pet-pack-template`](examples/pet-pack-template)。
- **卸载**：在 Windows「设置 → 应用 → 已安装的应用」中卸载「桌面灵伴」，会自动请求运行中实例安全退出并清理安装目录、启动项、缓存与日志（如需保留自制宠物包，卸载前请先备份 `%APPDATA%\DesktopCompanion\pets`）。

---

## 隐私与安全说明

- **联网透明且完全可控**：联网仅用于连接项目自建的杭州服务节点（`47.98.123.93:47635`），用于可选自动更新检测（可在主控台随时关闭）、灵伴馆按需下载云端角色/高清包，以及用户主动提交的问题与许愿反馈。无广告、无第三方追踪统计、无需账号登录。
- **下载校验与防越界保护**：所有软件更新、云端角色包与高清资源包均强制执行 SHA-256 完整性校验、Zip-Slip 路径穿越与符号链接拦截，校验通过后再原子切换落盘。
- **键盘监听零记录**：低级键盘钩子仅在鼠标命中可见宠物像素时响应 `0–9` 数字键，不记录按键内容或历史。

---

## 从源码准备、构建与验证

需要 Windows 10/11 x64、CPython 3.12、PowerShell 7 及 Inno Setup 6/7（打包安装程序）。仓库根目录执行：

```powershell
py -3.12 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements\dev.txt
& .\.venv\Scripts\python.exe -m pip install -e .
& .\.venv\Scripts\python.exe tools\make_icon.py

# 运行全量单元测试（源码树保留全部 4 套宠物源包用于完整回归测试）
$env:QT_QPA_PLATFORM = "offscreen"
& .\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_frozen_smoke.py

# 构建仅内置「十一」的冻结程序与 24MB 安装包
& .\scripts\build_installer.ps1
& .\.venv\Scripts\python.exe -m pytest tests\integration\test_frozen_smoke.py -q

# 构建云端标准角色包与透明立绘预览（可选加 --upload 推送至服务端）
& .\.venv\Scripts\python.exe tools\build_pet_store_packs.py
```

面向用户的命令行参数彼此互斥：
- `--self-test`：校验内置图集、帧契约与 Qt WebP 插件并输出 JSON（冻结发布版内置 `pets: ["shiyi"]`）。
- `--quit-existing`：通知当前正在运行的实例安全退出。
- `--startup`：开机自启动静默模式，不主动抢占前台焦点。

---

## 排错与声明

- **宠物跑出屏幕或外接显示器断开**：右键托盘图标 → 点击「回到屏幕中央」即可拉回当前光标所在显示器中央。
- **断网环境使用**：内置「十一」及所有已下载至本地 `%APPDATA%\DesktopCompanion\` 的角色与高清包均可 100% 离线正常运行；云端商店卡片在断网时优雅降级并提供「重试连接」按钮。
- **校验安装包完整性**：在 PowerShell 运行 `Get-FileHash -Algorithm SHA256 DesktopCompanion-3.6.2-setup.exe` 并与发布页 `SHA256SUMS.txt` 比对。
- **同人内容声明**：南宫婉、宋玉与紫灵为基于《凡人修仙传》角色制作的非官方同人桌面宠物，仅用于学习与交流，相关角色与原作权利归其各自权利人所有，请勿用于商业用途。
- **第三方开源许可**：见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

### 宠物制作工作流（开发者）

宠物制作遵循根目录 [AGENTS.md](AGENTS.md) 与 `crafting-desktop-companion-pets` 技能；业务简报位于 [docs/agent-briefs](docs/agent-briefs)，工具链指南见 [docs/development-pet-toolchain.md](docs/development-pet-toolchain.md)。
