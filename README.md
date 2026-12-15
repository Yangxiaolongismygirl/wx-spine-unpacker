# 小程序 Spine 资源一键解包工具

**填三个路径，剩下全自动：从微信缓存里找到小程序 → 下载 spine 资源 → 按 atlas 切图 → 生成能直接用 Spine 打开的 `.spine` 工程。**

不用解 `.wxapkg`，不用手找 CDN，不用猜 Spine CLI 装在哪——这三件事程序自己做，而且每一步都带自检。

![小程序 Spine 资源一键解包工具 · 主界面](docs/images/gui-main.png)

![version](https://img.shields.io/badge/version-0.1-blue)
![platform](https://img.shields.io/badge/platform-Windows%2010%20%2F%2011-lightgrey)
![python](https://img.shields.io/badge/python-3.12-yellow)
![spine](https://img.shields.io/badge/Spine-4.1.24-ff6a00)

> **30 秒上手**：目标机装好 **Spine 4.1.24** → 用微信打开一次要解包的小程序（产生本地缓存）→ 双击 exe → 填「小程序名字」和两个保存路径 → 点「解包执行」。
> 进度条走到 100%、日志出现「全部自检通过」，输出目录里就是可以直接打开的 `.spine` 工程。

---

## 它替你省掉的四个坑

| 原来的坑 | 现在 |
|---|---|
| 先解 `.wxapkg`，还得处理 V1MMWX 加密格式 | **根本不碰代码包**。spine 资源躺在 `local/<appid>/usr/gamecaches` 的明文缓存里，直接从微信存储复制 |
| 不知道 CDN 地址，换个小游戏就失效 | 从 `cacheList.json` / bundle 配置里**反推候选地址**，再用真实资源探测，通不过自动换下一个 |
| 不知道 Spine CLI 装在哪、版本对不对 | 常见路径 + 注册表自动找，再用内置空壳工程实跑 `-u 4.1.24 -i`，**exit 0 才算可用** |
| 切图和生成 `.spine` 偶发失败，整批跑完才发现 | 每个文件**连续 5 轮自检全过**才算通过；失败自动删半成品并列清单 |

---

## 五阶段流程

```mermaid
flowchart LR
  A(["微信本地缓存"]) --> B["阶段0<br/>定位并按名字匹配<br/>复制原始资源"]
  B --> C["阶段1<br/>扫描 sp.SkeletonData<br/>探测 CDN"]
  C --> D["阶段2<br/>下载 skel / atlas / png<br/>atlas 3→4 · skel→json · 切图"]
  D --> E["阶段3<br/>壳工程导入<br/>生成 .spine"]
  E --> F["阶段4<br/>切图 ×5 轮<br/>.spine ×5 轮"]
  F --> G(["可直接打开的<br/>Spine 工程"])
```

### 阶段0 · 找资源：从微信存储里捞，不解包

微信 4.x 把小程序缓存放在：

```text
%APPDATA%\Tencent\xwechat\radium\users\<userhash>\applet\
└── local\<appid>\usr\gamecaches\      ← 远程 bundle 明文缓存，spine 资源全在这
```

`packages\<appid>\<ver>\*.wxapkg` 是加密代码包，**这条流程完全不需要它**。

程序会自动扫所有微信账号目录，找出带 `gamecaches` 的小程序，然后：

1. 先按 **appid** 精确匹配（你直接把 `wx...` 填进名字框也行）；
2. 再在缓存里的 json 中以 UTF-8 / UTF-16 扫**游戏名字符串**；
3. 都对不上时，弹出**图标候选窗**——图标直接从 `applet\icon\` 取，肉眼认一眼点确认即可（缩写型游戏名，比如只有 `hxzj` 的那种，走这条）。

确认后把资源增量复制到你填的「原始资源保存路径」，下次跑直接复用，不重复拷。

### 阶段1 · 认 CDN：从缓存里反推，再用真实资源验证

cocos 的 bundle 配置里藏着完整下载地址（`.../<bundle>/native/<uuid前2位>/<uuid>.<hash>.<ext>`）。程序：

- 去重收集所有能匹配这个模式的 URL，按出现次数排序生成**候选列表**；
- 每个候选地址各拿最多 10 个资源**真实探测下载**，任意一个成功即采用；
- 全都不通才退回内置兜底地址。

> 💡 单个资源 404 不代表 CDN 错了——线上资源本来就有一定比例被清理或未上传。所以探测是「多候选 × 多资源」，不是一次定生死。

### 阶段2 · 下载与切图：

- `.skel` 优先用缓存里的本地文件，没有再下载；
- atlas 文本可能不在磁盘上（被并进 `sp.SkeletonData` 的 json 里），做**三路兜底**：本地文件 → `sp.SkeletonData` 字段 → `ImageAsset` / `Texture2D` 反查；
- atlas **3.x 缩进格式 → 4.x 紧凑格式**自动转换；
- `.skel` 二进制 → `.json`（内置命令行转换器，不依赖 .NET）；
- 按 4.x atlas 逐 sprite 裁图，`rotate: 90` 自动回转，`offsets` 用原图画布回填，输出到 `split/`。

### 阶段3 · 生成 `.spine`：壳路线（这块是核心）

`.spine` 是**整文件 raw deflate** 的 Kryo 序列化结构，settings 块里的字符串走引用表——手工拼一个工程头，八成会在打开时崩。

所以走「壳路线」：

```mermaid
flowchart LR
  S["空壳 _shell.spine<br/>204 B · imagesDir=./split/"] --> C["copy 成 <名字>.spine"]
  C --> I["Spine CLI 导入<br/>-o <名字>.spine -r <名字>"]
  I --> P["二进制补丁<br/>修正 imagesPath → ./split/"]
  P --> V["CLI Info 验证<br/>exit 0 + 有 Animations"]
```

关键点：**导入时 `-o` 指向一个已存在的工程**，Spine 会把骨骼并进去、同时保留壳里的 settings——settings 由 Spine 自己写，永远不会写坏。

### 阶段4 · 自检：5 轮全过才算数

| 阶段 | 每轮检查什么 |
|---|---|
| 切图 | 4 个产物文件齐全且 >100 B；`split/` 非空；**切出的图数量 ≥ atlas 里声明的 sprite 数** |
| `.spine` | 整文件能解压；`./split` 路径引用计数 == 2；CLI Info `exit 0`；输出里含 `Animations` 列表 |

连续 **5 轮**全部通过才标记为通过。任何一轮失败就记入 `_自检失败_*.txt`，并把半成品删掉，不留“看起来存在但打不开”的坑。

---

## 只需要填三样

| 字段 | 填什么 | 说明 |
|---|---|---|
| **小程序名字** | 游戏名，或直接填 `appid` | 名字匹配不上会弹图标候选窗 |
| **小程序原始资源保存路径** | 一个空目录 | 程序从微信存储复制到这里的 `local_<appid>/` |
| **spine 资源保存路径** | 一个空目录 | 下载、切图、`.spine` 都输出到这里 |

> CDN 地址、Spine CLI 路径**都不用填**——它们跟游戏强相关，属于程序自己该搞清楚的事。

界面下方是执行进度（阶段 + 单项）和实时日志，同时全量写入 `logs\spine_tool_<名字>_<时间戳>.log`。

---

## 产物长什么样

```text
<spine 资源保存路径>/
├── 1001_v4/
│   ├── 1001.spine        ← 双击就能用 Spine 4.1.24 打开
│   ├── 1001.json         ← 骨骼数据（JSON）
│   ├── 1001.atlas        ← 4.x 格式
│   ├── 1001.png          ← 原始图集
│   ├── 1001.skel         ← 原始二进制
│   └── split/            ← 切好的散图，Spine 打开时直接加载
│       ├── body.png
│       └── ...
├── logs/
│   └── spine_tool_巨神军师_20260928_143902.log
└── _失败清单_生成spine.txt   ← 只有出错时才出现
```

---

## 环境要求

| 依赖 | 要求 | 说明 |
|---|---|---|
| 系统 | Windows 10 / 11 x64 | — |
| **Spine** | **4.1.24** | 必须装。程序自动探测路径，但软件本体不能内嵌 |
| 微信 PC 端 | 4.x | 需要**打开过一次**目标小程序，否则本地没有缓存 |
| 网络 | 可访问游戏 CDN | 阶段2 要下载 skel / atlas / png |
| Python | 无需安装 | 已打包进 exe |

---

## 版本兼容性

本工具依赖微信 PC 端本地缓存目录结构、Cocos 小游戏 bundle 资源格式以及本机安装的 Spine 命令行导入能力。这些外部依赖均会随软件升级而变化，因此不保证跨版本通用。

| 组件 / 软件版本 | 状态 | 说明 |
|---|---|---|
| Windows 10 / 11（64 位） | 已验证 | GUI、注册表探测、打包产物均面向 Windows x64 |
| Spine 4.1.24 | 已验证 | 内置空壳 `_shell.spine` 与 CLI 参数（`-u 4.1.24`）针对此版本验证通过 |
| 其他 Spine 版本（如 3.8 / 4.0 / 4.2+） | 未验证 | 空壳工程格式与 `-u` 版本号强绑定，高/低版本可能导入失败或二进制补丁失效 |
| 微信 PC 端 4.x | 已验证 | 读取 `%APPDATA%\Tencent\xwechat\radium\users\<userhash>\applet\local\<appid>\usr\gamecaches\` |
| 微信 PC 端 3.x | 不适用 | 旧版微信目录结构与 4.x 不同，无法自动定位缓存 |
| Cocos Creator 构建的小程序 | 已验证 | 依赖 `sp.SkeletonData` 与 `native/<uuid前2位>/...` 路径模式 |
| 非 Cocos 引擎或自定义加密资源 | 未验证 | 缓存中若无明文 `gamecaches` 或采用专有加密格式，工具无法自动解析 |

在目标机器上排查环境是否就绪时，可先运行 `小程序Spine解包工具.exe --selftest`，查看 exe 同目录生成的 `_selftest_report.txt` 与 `logs\spine_tool_*.log`。

---

## 已跑通的量

| 小游戏 | 结果 |
|---|---|
| 巨神军师 | 978 / 978，全量 5 轮自检通过 |
| 大王请上阵 | 1207 / 1207，全量 5 轮自检通过 |
| 火线战姬 | 7 bundles / 1132 条 spine 资源，CDN 自动识别通过 |

---

## 从源码构建

```bash
pip install pillow pyinstaller
pyinstaller spine_tool_gui.spec --noconfirm
```

产物在 `dist\`。spec 已内嵌 `SpineSkeletonDataConverter.exe` 和 `_shell.spine`；若目标机可能缺 VC++ 运行时，把 `msvcp140*.dll` 放进 `vcrun\` 目录即可一并打包。

无 GUI 冒烟自测：

```bash
小程序Spine解包工具.exe --selftest
```

结果会写进 exe 同目录的 `_selftest_report.txt`（windowed 程序没有 stdout，所以落盘）。

---

## 版本

### 0.1

首个可用版本。

- 五阶段全自动：找资源 → 认 CDN → 下载切图 → 生成 `.spine` → 双阶段 5 轮自检
- 微信 4.x 存储自动定位，名字 / appid / 图标候选窗三重匹配
- CDN 候选列表 + 真实资源探测
- Spine CLI 自动探测 + 壳工程实跑验证
- 三并发生成 `.spine`，失败自动清理并出清单

---

## 故障排查

| 现象 | 处理 |
|---|---|
| 输入小程序名字提示找不到 | ① 游戏名可能只以缩写形式存在缓存里（如 `hxzj`），等待弹出「图标候选窗」后手动勾选；② 直接在输入框填入 `wx...` 格式的 `appid`；③ 确认已在微信 PC 端 4.x 中打开过该小程序并产生本地缓存 |
| CDN 探测全部失败 | ① 确认本机网络可正常访问该小游戏 CDN（部分 CDN 存在地域或运营商限制）；② 打开 `logs\spine_tool_*.log` 查看所有反推的候选地址及逐条探测状态码 |
| 提示 `Spine CLI NOT FOUND` | ① 安装 **Spine 4.1.24** 并确认安装路径正常；② 绿色版/便携版可能未写入注册表，导致自动探测失败，请使用标准安装路径 |
| 换台电脑双击无法运行或报缺 DLL | ① 目标机无需安装 Python，但**必须安装 Spine 4.1.24**、登录微信 4.x 并能联网；② 若报缺少 `msvcp140*.dll`，安装 Microsoft Visual C++ Redistributable，或构建时将对应 DLL 放入 `vcrun\` 重新打包 |
| 部分资源未生成 `.spine` | 查看输出目录下的 `_失败清单_生成spine.txt` 与 `_自检失败_*.txt`；5 轮自检任一轮不通过都会自动清理半成品，避免留下损坏工程 |
| 为什么切图要自己切，而不是直接让 Spine 用整张图集 | `.spine` 中的 `imagesPath` 指向 `./split/`，提前切好散图后双击工程即可直接预览完整动画，免去在 Spine 内手动导入图集并指定区域的步骤 |
| 安全软件报毒或 SmartScreen 拦截 | 未做数字签名的 PyInstaller 打包可执行文件属于常见误报，核对来源后加入安全软件信任列表，或在 SmartScreen 弹窗中点击「更多信息 → 仍要运行」 |

---

## 已知限制

1. **强依赖微信 PC 端 4.x 的本地明文缓存目录。** 必须先用微信打开过目标小程序产生 `gamecaches` 缓存；若微信后续调整存储结构或加密方式，阶段 0 将无法定位资源。
2. **强绑定 Spine 4.1.24。** 内置空壳工程 `_shell.spine`、CLI `-u 4.1.24` 参数及二进制补丁均针对 4.1.24 验证，其他版本不保证可用。
3. **仅适配 Cocos 类明文/标准 bundle 结构的 Spine 资源。** 针对线上已清理（404）、自定义私有加密或非标准打包路径的资源，工具无法还原。
4. **未做数字签名。** PyInstaller 打包产物首次运行时可能被 Windows SmartScreen 或第三方杀毒软件拦截。
5. **需要本机联网访问目标小游戏 CDN。** 本地缓存通常不包含全部纹理与骨骼文件，离线环境下只能处理已缓存在本地的部分资源。

---

## 隐私与数据

- 除向目标小游戏自身公开的资源 CDN 下载 `skel` / `atlas` / `png` 文件外，本工具不发起任何其他网络请求。
- 不读取微信聊天记录、联系人、登录凭据或账号密码，仅只读扫描 `%APPDATA%\Tencent\xwechat\radium\users\*\applet\` 下的小程序缓存与图标目录。
- 不收集、不上传任何使用数据，不含遥测，也不做自动更新检查。
- 输出的原始资源副本、解包产物、自检报告（`_selftest_report.txt`）与运行日志（`logs\spine_tool_*.log`）全部保存在你指定的本地目录中。

---

## 免责声明

本软件按 **「现状」（AS IS）** 提供，不附带任何明示或暗示的担保，包括适销性、特定用途适用性和不侵权担保。对于使用本软件造成的任何直接或间接损失，作者均不承担责任。

**合规与版权提示**：本工具仅用于技术研究、格式分析及在合法授权范围内的资源校验与学习。请勿将本工具用于未经授权的商业提取、侵权传播或违反第三方软件服务条款的行为。**因下载、解包或使用第三方资源所产生的一切法律与合规责任由使用者自行承担。**

本软件是独立的第三方工具，**与腾讯 / 微信、Esoteric Software（Spine）及任何小游戏开发商不存在隶属、赞助、认可或商业关系**。使用本软件产生的问题，请勿向上述官方寻求支持。

---

## 商标与第三方权利

- **Spine** 为 Esoteric Software LLC 的注册商标。本项目**不包含、不修改、不分发** Spine 软件本体，仅调用本机已合法安装的 Spine 命令行工具；提及名称仅用于说明兼容性（商标合理指明使用）。
- **微信（WeChat）** 为腾讯公司商标。本项目不修改、不注入、不逆向微信客户端，仅只读访问其写出的本地缓存目录。
- **Cocos / Cocos Creator**、**Python**、**Pillow**、**PyInstaller** 及仓库内配套调用的转换工具（`SpineSkeletonDataConverter.exe`）等相关名称与组件权利归各自权利人所有，遵循其原始许可条款。
- 被解包小程序中的美术、骨骼与动画资源版权均归原著作权人所有。
- 本仓库的源码与文档版权归仓库作者所有，按下列许可证发布。

---

## 许可证

[MIT](LICENSE)。允许使用、修改与再分发，需保留版权声明与许可声明。
