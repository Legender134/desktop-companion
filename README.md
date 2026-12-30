# 桌面灵伴（DesktopCompanion）v3.9.8

> 面向 **Windows 10 / 11 x64** 的轻量高帧透明桌面宠物。安装包大小为 **`26.23 MiB`**，内置默认灵伴 **十一** 与完整运行库。其余角色均以模块化方式托管于杭州云端，提供 **轻享 / 原画 24 FPS / 母带 60 FPS（4K 超分）** 三档按需画质、官方动漫原声配音与头顶精准锚定字幕。
>
> 现已完整支持 **多宠同屏召唤**、**本地 AI 角色对话（系统代理直连 + DPAPI 加密密钥 + 角色人设）**、**Zero-Copy GPU 硬件视频图集引擎（旧机自动回退 WebP）**、**60 FPS 宽幅电影级大招无跳动渲染**、**4K 形态联动壁纸**、**实时资源悬浮窗（CPU / 内存 / 显存）**、**42 首官方原声音乐包**。**`v3.9.8` 优化了待机与点击互动的播放，修复 Windows 11 壁纸切换和 JPG 原图备份问题，支持恢复 Wallpaper Engine 播放**；更新链路全程采用 **Ed25519 离线验签 + 不可变 CAS 增量对象直拉** 与零垃圾自动清理。

<p align="center">
  <img src="docs/images/hub-gallery-store.png" alt="桌面灵伴 v3.9.4 灵伴馆与云端灵伴商店" width="900" />
</p>

---

## 核心亮点一览

- **超轻安装包 · 模块化按需扩展**：安装包仅内置 **十一**；南宫婉（正片 3D / Q 版）、宋玉、紫灵三档画质包、宽幅大招扩展包、11 张 4K 形态壁纸与 42 首正片 OST 均可在软件内高速按需下载、热切换或随时卸载。
- **v3.9.4 全新 UI 与交互体系**：重构「松烟深 / 月白浅」双主题状态视觉与浅色琥珀对比度，升级七页主控台（含 740px 窄屏自动 64px 图标侧栏、`Ctrl+1`–`7` / `Ctrl+W` / `Esc` 快捷键、跨重建二次确认防误触），可拖拽玻璃拟态浮窗支持单行无级缩放（50%–300%），系统托盘支持 Windows 左键单击直接唤醒。
- **Zero-Copy GPU 硬解引擎 × 满帧无跳动**：自研 `Media Foundation + D3D11 + DirectComposition` 零拷贝视频图集管线与 HLSL 堆叠 Alpha 合成（无硬解设备无缝回退 WebP），搭配高精度 `WaitableTimer` 共享帧调度器，多宠同屏与 `2560×1440` 60fps 宽幅大招丝滑无跳动；实时监控 CPU / 内存 / 独显显存与帧缓存。
- **多宠同屏 × 本地 AI 角色对话**：桌面同时召唤多只灵伴独立互动，共享渲染预算与语音/动作音零重叠仲裁；内置 OpenAI 兼容 / Gemini / DeepSeek / 本地 Ollama 对话，自动支持 Windows 系统代理，API 密钥经 Windows DPAPI 按站点加密保存。
- **端到端安全更新**：强制 RFC 8032 Ed25519 离线验签 + 4 线程直拉不可变 CAS 增量对象（仅下载变化文件），更新完毕自动清理旧程序文件并完好保留用户配置与资源包。

---

## 快速下载与开始使用

**杭州高速直链、Gitee 与 GitHub 三个平台均仅保留最新正式版（`v3.9.8`）**，普通用户可从以下任一渠道下载 `DesktopCompanion-3.9.8-setup.exe`（`26.23 MiB`）。

| 渠道 | 下载入口 | 说明 |
|---|---|---|
| **杭州国内高速直链（推荐）** | [DesktopCompanion-3.9.8-setup.exe](http://47.98.123.93:47635/downloads/DesktopCompanion-3.9.8-setup.exe) | 国内直连，支持断点续传 |
| **Gitee Release（国内镜像）** | [Gitee v3.9.8 发布页](https://gitee.com/legender134/desktop-companion/releases/tag/v3.9.8) | 含安装包与 `SHA256SUMS.txt` |
| **GitHub Release** | [GitHub v3.9.8 发布页](https://github.com/Legender134/desktop-companion/releases/tag/v3.9.8) | 国际线路下载与 `SHA256SUMS.txt` |

> **提示**：请勿下载代码托管页自动生成的 `Source code`（源代码）压缩包，那不是安装程序。  
> **老用户升级**：`v3.8.0+` 用户直接在软件内打开「**更新与反馈 → 立即检查更新**」即可通过 Ed25519 验签 + CAS 增量更新一键升级，原有设置及所有已下载角色/母带/曲库完好保留。

### 三步上手

1. 下载并双击 `DesktopCompanion-3.9.8-setup.exe` 完成安装（无需管理员权限，无需安装 Python 或 Qt）。
2. 双击桌面「**桌面灵伴**」快捷方式启动，默认由 **十一** 陪伴在屏幕右下方。
3. 右键灵伴打开**玻璃拟态快捷浮窗**，或进入**灵伴主控台 → 灵伴馆**，点击云端角色卡片一键下载 **轻享 / 原画 / 母带** 任意档位（支持直接单独下载原画或母带，无需先下轻享）。

更多指南：[新手使用指南](docs/新手使用指南.md) · [完整更新日志](CHANGELOG.md) · [添加新宠物指南](docs/添加新宠物指南.md) · [统一宠物包格式](docs/pet-pack-format.md)

---

## 灵伴与云端资源一览

| <img src="docs/images/pet-shiyi.png" alt="十一" height="168" /> | <img src="docs/images/pet-nangongwan3d.png" alt="南宫婉" height="168" /> | <img src="docs/images/pet-songyu.png" alt="宋玉" height="168" /> | <img src="docs/images/pet-ziling.png" alt="紫灵" height="168" /> | <img src="docs/images/pet-nangongwan.png" alt="南宫婉Q版" height="168" /> |
| :---: | :---: | :---: | :---: | :---: |
| **十一**（默认内置） | **南宫婉**（云端按需） | **宋玉**（云端按需） | **紫灵**（云端按需） | **南宫婉 Q 版**（云端按需） |
| 银黑经典虎斑猫<br>16 向平滑注视<br>离线常驻保底 | 蓝银常服 / 朱雀环 / 落云宗<br>3 形态 48 动作 + 6 宽幅神通 · 51 条原片配音<br>轻享 `79.7` / 原画 `175.7`<br>60fps 母带 `1,338.6 MiB` | 白凤常服 / 宝莲铃 / 抚古筝<br>3 形态 43 动作 · 40 条原片配音<br>抚琴原声 / 曲库伴奏双模式<br>轻享 `47.2` / 原画 `159.3`<br>60fps 母带 `867.6 MiB` | 紫纱 / 白衣 / 辞别 / 天南 / 霓裳<br>5 形态 79 动作 · 60 条原片配音<br>紫金莲涡直切 · 纯光球疾行<br>轻享 `92.1` / 原画 `208.1`<br>60fps 母带 `1,156.6 MiB` | Q 版仙子 · 64 向细腻注视<br>屋顶赏月双形态 · 纯粉光疾行<br>轻享 `22.9 MiB` |

> **附加模块化资源（均在软件内按需下载）**：
> - **南宫婉 · 宽幅神通扩展包**（`nangongwan3d/wide-spells`，三形态 6 组 `2560×1440` 60 FPS 电影级神通与官方 CV 混音，内置 10-bit AV1 硬件视频图集，`2.63 GiB`）；
> - **全角色形态联动 4K 壁纸库**（覆盖南宫婉 3 形态 / 宋玉 3 形态 / 紫灵 5 形态，共 11 张 `3840×2160` 角色主题壁纸，支持随形态自动联动与退出恢复）；
> - **《凡人修仙传》官方原声曲库**（`rmji-ost`，42 首 48 kHz 主题曲与配乐，仅 **`95.8 MiB`**），下载后可在主控台与快捷浮窗随时点播，也可导入本地音频曲目。

<p align="center">
  <img src="docs/images/desktop-speech-showcase.png" alt="4K 60fps 母带角色与头顶精准锚定语音字幕展示" width="900" />
  <br />
  <sub>4K 60fps 母带实景画质 × 官方动漫原声配音 × 形态自适应头顶精准锚定字幕</sub>
</p>

---

## 界面与核心功能展示

### 1. 灵伴馆与三档按需画质热切换

- **三档画质自由组合**：**轻享**（轻量省空间）、**原画**（24 FPS 动漫原片高精）、**母带**（60 FPS 4K 超分逐行分片，放大至 300% 依然清晰锐利）。
- **多宠同屏管理**：任意角色可一键「召唤到桌面 / 召唤到前台 / 收回桌面」，在桌面同时召唤多只灵伴独立互动；云端资源包更新后通过 `.pack-receipt.json` 自动提示一键热重载。

<p align="center">
  <img src="docs/images/hub-cloud-ziling.png" alt="灵伴馆三档画质热切换与多角色管理" width="900" />
</p>

### 2. 全新七页主控台 × 可拖拽玻璃拟态浮窗 × 官方原声曲库

- **可拖拽右键快捷浮窗（`PetQuickPopover`）**：按住空白区自由拖动，跨屏自动避让并预留滚动条槽位；集成随机动作、动作展示、说句话、快捷 AI 聊天、角色语音/字幕开关、多形态切换、互动动作逐项 `♫` 独立静音、50%–300% 实时平滑缩放、底部实时 CPU/内存/显存监控条及「灵犀低语」详情栏与两步防误触退出。
- **七页灵伴主控台（`CompanionHubWindow`）**：内置「**灵伴馆**」「**动作与罗盘**」「**行为与声音**」「**AI 对话**」「**显示与系统**」「**高级调校**」「**更新与反馈**」，支持「跟随系统 / 松烟深 / 月白浅」三套主题与随当前角色自适应点缀色；窗口缩至 `≤ 740px` 时侧栏自动收折为 64px 图标模式，保留充足内容视野。

<table>
  <tr>
    <td width="33%" align="center" valign="top">
      <img src="docs/images/quick-popover-ziling.png" alt="玻璃拟态右键快捷浮窗" width="290" /><br/>
      <sub>右键玻璃拟态快捷浮窗（可拖拽、单行缩放与实时资源条）</sub>
    </td>
    <td width="67%" align="center" valign="top">
      <img src="docs/images/hub-actions-ziling.png" alt="主控台动作与罗盘及 42 首官方原声曲库" width="590" /><br/>
      <sub>动作与罗盘 · 多形态切换、42 首官方原声曲库与自适应动作目录</sub>
    </td>
  </tr>
</table>

### 3. Zero-Copy GPU 硬解引擎 × 实时资源监控 × 桌面壁纸与浅色主题

- **GPU 零拷贝视频图集 + 共享高精度帧调度**：自动探测本机硬件解码能力（支持 AV1 / HEVC / H.264 10-bit 硬件解码），借助 `Media Foundation + D3D11 + DirectComposition` 实现零拷贝合成，旧机无缝回退 WebP 流式管线；Windows 高精度 `WaitableTimer` 共享单调帧调度器配合原子提交序，确保多宠同屏与宽幅神通切换零跳动。
- **桌面壁纸**。在动作页选择“设为桌面壁纸”，或在显示页开启随形态联动。Wallpaper Engine 正在显示动态壁纸时，软件会让它停止播放。点击“立即恢复原壁纸”可恢复原图与动态播放。
- **实时资源监控 & 桌面悬浮窗**：全局共享单 `ProcessResourceSampler`，在显示页、右键浮窗及可拖拽置顶悬浮监控窗（HUD）实时查看 CPU、内存、独显显存与帧缓存占用，可在折叠详情中随时切换「自动推荐 / 兼容模式（仅 WebP）」。
- **浅色「月白浅」视觉精修**：独立语义点缀填充色与清晰的状态层次，让浅色主题下的开关、分段选中块、禁用提示与 10 键数字快捷键面板同样通透易读。

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="docs/images/hub-display-system.png" alt="显示与系统：壁纸联动、实时资源占用与存储迁移" width="440" /><br/>
      <sub>显示与系统 · 4K 壁纸联动、实时资源监控与自定义存储路径</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="docs/images/hub-light-theme.png" alt="月白浅主题：行为与声音设置" width="440" /><br/>
      <sub>月白浅浅色主题 · 角色行为、语音与悬停数字快捷键</sub>
    </td>
  </tr>
</table>

### 4. 本地 AI 角色对话 × Ed25519 验签更新与紧凑资源包管理

- **AI 角色对话**：内置 OpenAI / Gemini / DeepSeek / 自定义兼容端点与本地 Ollama 预设，自动适配 Windows 系统代理；支持自定义角色称呼、语气、背景及动作/情绪标签联动，回复可同步呈现在主控台与灵伴头顶 30Hz 节流流式气泡；API 密钥经 Windows DPAPI 加密绑定存储且支持切换/清除时自动清史防串号。
- **更新与反馈**：集中管理软件增量更新（Ed25519 离线验签 + 不可变 CAS 对象）、紧凑单行全角色资源包切换/删除（带 3 秒二次确认防误触）、扩展包/音乐包、在线问题与许愿反馈（明示是否附带脱敏日志）以及关于信息。

<p align="center">
  <img src="docs/images/hub-updates-feedback.png" alt="更新与反馈及紧凑角色资源包管理" width="900" />
</p>

---

## 鼠标、托盘与快捷键速查

| 场景 | 操作 | 效果 |
|---|---|---|
| **桌面灵伴** | 左键单击 | 按角色权重触发互动动作与对应语音（与动作音效零重叠） |
| **桌面灵伴** | 左键拖动 | 自由移动灵伴位置（透明像素自动鼠标穿透） |
| **桌面灵伴** | 左键双击 / 中键单击 | 触发跳跃或特色动作 / 随机非位移动作 |
| **桌面灵伴** | 右键单击 | 在灵伴旁弹出玻璃拟态快捷浮窗 |
| **悬停数字键** | 悬停灵伴实体时按 `0`–`9` | `0` 随机、`1` 待机、`2/3` 移动、`4`–`9` 角色动作槽位；其余时刻完全透传给前台应用 |
| **系统托盘** | 左键单击（或双击） | 直接唤醒并置前当前灵伴（无桌面实例时打开灵伴馆） |
| **系统托盘** | 右键单击 | 打开精简托盘菜单（「桌面实例」多宠管理、居中、说句话与常用开关） |
| **灵伴主控台** | `Ctrl+1` ~ `Ctrl+7` | 快速切换 7 个主控台页面 |
| **灵伴主控台** | `Ctrl+W` / `Esc` | `Ctrl+W` 关闭主控台；`Esc` 逐级取消待确认态 → 退出输入框焦点 → 关闭主控台 |

---

## 数据目录与安装卸载

| 路径 | 用途 |
|---|---|
| `%LOCALAPPDATA%\Programs\DesktopCompanion` | 应用程序安装目录（当前用户安装，无需管理员权限） |
| `%APPDATA%\DesktopCompanion\settings.ini` | 用户设置、窗口位置、角色权重、画质与声音配置 |
| `%APPDATA%\DesktopCompanion\pets\<pet_id>` | 云端下载的轻享角色包与用户自制 v4 灵伴包 |
| `%APPDATA%\DesktopCompanion\hd-packs\<pet_id>` | 云端下载的 24 FPS 原画分片资源包 |
| `%APPDATA%\DesktopCompanion\uhd-packs\<pet_id>` | 云端下载的 60 FPS 4K 母带分片资源包 |
| `%APPDATA%\DesktopCompanion\music-packs\<pack_id>` | 云端下载的官方原声音乐包（如 42 首 `rmji-ost`） |
| `%APPDATA%\DesktopCompanion\addon-packs\<pet_id>\<addon_id>` | 16:9 宽幅特技扩展包 |
| `%LOCALAPPDATA%\DesktopCompanion\logs\DesktopCompanion.log` | UTF-8 轮转运行日志（单文件上限 1 MiB，保留 3 份） |
| `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\DesktopCompanion` | 开机启动项（仅写当前用户注册表，随时可开关） |

- **自定义资源存储路径**：在主控台「显示与系统 → 灵伴资源存储」可将所有云端角色包、母带、音乐包与壁纸缓存一键迁移至其他磁盘分区（支持失败自动回滚）。
- **自制灵伴扩展**：点击灵伴馆右上角「**打开灵伴目录**」，将符合 [统一 v4 宠物包格式](docs/pet-pack-format.md) 的目录（`<pet_id>/pet.json` + 透明 WebP 图集 + 可选 WAV 音效 / `voice.json` 配音）放入 `%APPDATA%\DesktopCompanion\pets\`，点击「刷新」即可加载。详见 [添加新宠物指南](docs/添加新宠物指南.md) 与 [`examples/pet-pack-template`](examples/pet-pack-template)。
- **干净卸载**：在 Windows「设置 → 应用 → 已安装的应用」中卸载「桌面灵伴」，会自动通知运行中实例安全退出并清理安装目录、启动项、缓存与日志（如需保留自制灵伴包，卸载前请先备份 `%APPDATA%\DesktopCompanion\pets`）。

---

## 隐私与安全说明

- **联网透明且完全可控**：默认联网仅用于连接项目自建的公开下载服务，服务于可选自动更新检测、云端灵伴/曲库按需下载及用户主动提交的问题反馈；AI 对话功能默认关闭，开启后仅将当前对话与人设发送至用户自行填写的服务接口。无广告、无第三方追踪统计、无需账号登录。
- **密码学验签与凭据加密**：软件更新强制执行 **Ed25519 离线签名验证**；全部安装包、资源包、音乐包与壁纸均强制 SHA-256 校验，并内置 Zip-Slip 路径穿越、ADS 备用数据流、保留名与符号链接拦截；AI 接口密钥使用 Windows DPAPI 本机加密保存，诊断日志自动脱敏用户名与凭据。
- **键盘监听零记录**：低级键盘钩子仅在鼠标命中可见灵伴像素时响应已分配的 `0`–`9` 数字键，不记录任何按键内容或历史。

---

## 从源码构建与验证（开发者）

环境要求：Windows 10/11 x64、CPython 3.12、PowerShell 7 及 Inno Setup 6.7.3+（打包安装程序）。仓库根目录执行：

```powershell
py -3.12 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements\dev.txt
& .\.venv\Scripts\python.exe -m pip install -e .
& .\.venv\Scripts\python.exe tools\make_icon.py

# 可选。为 Windows x64 构建原生 WebP 解码和 D3D11 视频组件
uv run --no-project --python 3.12 --with ziglang==0.14.1 python tools\build_native_media.py

# 运行全量单元测试（3,170+ 项离线回归测试）
$env:QT_QPA_PLATFORM = "offscreen"
& .\.venv\Scripts\python.exe -m pytest -q --ignore=tests/integration/test_frozen_smoke.py

# 构建仅内置「十一」的冻结程序、执行烟雾测试并生成安装包
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
& .\scripts\build_installer.ps1
& .\.venv\Scripts\python.exe -m pytest tests\integration\test_frozen_smoke.py -q
```

构建脚本会下载并校验 [libwebp 1.6.0 源码](https://developers.google.com/speed/webp/download)。离线构建可用 `--archive` 指定本地 `libwebp-1.6.0.tar.gz`，用 `--zig` 指定 Zig 0.14.1 的可执行文件。源码运行和 Windows 冻结程序都会自动使用已构建的组件。普通 Python wheel 保持跨平台。

缺少 WebP 解码组件时，Qt 负责读取图集。D3D11 组件用 C 批量执行取帧、纹理检查、绘制、图格复制、点击掩码提取和动画轨道构建。Python 和 Qt 负责动作选择、计时、输入与回退。旧版 DLL 缺少某个入口时，对应步骤会使用兼容路径。

`--self-test` 的 `native_webp_decoder` 表示解码器已通过小图像素比对，`native_d3d11_sample` 和 `native_d3d11_draw` 分别表示取帧和批量绘制入口已加载。`native_d3d11_idle` 同时检查待机循环轨道和透明度掩码入口。其他原生入口独立检测。显卡、驱动和当前角色能否使用这些功能，还取决于运行时检查。

连续解码 WebP 图条时，预加载线程最多保留一块备用内存，大小不超过共享解码预算的八分之一。只有尺寸与资源版本相同、旧图像及其切片都已释放时才会复用。队列排空时会归还这块内存。

播放高帧率长待机视频时，实时解码器按显存预算向前预读最多 10 格。超清包的视频读取迟到时，后台会在缓存预算内准备对应的 WebP 图条和下一行。

在支持 DirectComposition 的设备上，后台还会为适用的待机循环准备完整图集。所有图格就绪后，Windows 合成器按每帧的原始时长切换画面，点击检测跟随同一条时间线。移动时需要镜像的画面按各自方向绘制。长互动可以从已连续准备好的开头播放，后续图格按进度接上。显存预算不足或准备失败时，程序继续使用逐帧播放。这个缓存会额外占用显存，以减少主线程繁忙时的停顿。

面向用户的命令行参数（互斥）：
- `--self-test`：校验内置图集、帧契约与 Qt WebP 插件并输出 JSON（冻结发布版内置 `pets: ["shiyi"]`）。
- `--quit-existing`：通知当前正在运行的实例安全退出。
- `--startup`：开机自启动静默模式，不主动抢占前台焦点。

---

## 排错与声明

- **灵伴跑出屏幕或外接显示器断开**：右键右下角托盘图标 → 点击「回到屏幕中央」即可拉回当前光标所在显示器中央。
- **断网环境使用**：内置「十一」及所有已下载至本地 `%APPDATA%\DesktopCompanion\` 的灵伴、原画/母带包与音乐包均可 100% 离线正常运行；云端商店卡片在断网时优雅降级并提供「重试连接」按钮。
- **校验安装包完整性**：在 PowerShell 运行 `Get-FileHash -Algorithm SHA256 DesktopCompanion-3.9.8-setup.exe` 并与发布页 `SHA256SUMS.txt` 比对。
- **同人内容声明**：南宫婉、宋玉与紫灵为基于《凡人修仙传》角色制作的非官方同人桌面宠物，仅用于学习与交流，相关角色与原作权利归其各自权利人所有，请勿用于商业用途。
- **原创代码与文档** 允许按[非商业使用许可](LICENSE)使用、修改和再分发。商用须事先取得相关权利人的书面授权。该许可不涵盖角色、美术、音频等素材。
- **其他贡献与第三方许可** 见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

### 灵伴制作工作流（开发者）

灵伴制作遵循根目录 [AGENTS.md](AGENTS.md) 与 `video-to-desktop-pet` 技能；业务简报位于 [docs/agent-briefs](docs/agent-briefs)，工具链指南见 [docs/development-pet-toolchain.md](docs/development-pet-toolchain.md)。
