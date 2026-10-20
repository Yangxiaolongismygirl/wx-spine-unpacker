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

## 已跑通的量

| 小游戏 | 结果 |
|---|---|
| 巨神军师 | 978 / 978，全量 5 轮自检通过 |
| 大王请上阵 | 1207 / 1207，全量 5 轮自检通过 |
| 火线战姬 | 7 bundles / 1132 条 spine 资源，CDN 自动识别通过 |

---

## 常见问题

**Q：名字填了，提示找不到？**
大概率是游戏名只以缩写存在缓存里（比如 `hxzj`）。等图标候选窗弹出来手动选；或者直接填 `appid`。

**Q：CDN 探测全失败？**
先确认本机能访问该游戏的 CDN（有些 CDN 限地域/限运营商）。日志里会列出所有候选地址和每个的探测结果。

**Q：`Spine CLI NOT FOUND`？**
装 Spine 4.1.24，或确认它装在常见路径下。程序会读注册表，但绿色版/便携版可能读不到。

**Q：换台电脑能直接用吗？**
exe 自带 Python、Pillow、转换器、空壳工程，**不需要装 Python**。但**必须装 Spine 4.1.24**、微信登录并打开过目标小程序、能联网。

**Q：为什么切图要自己切，不能直接让 Spine 用整张图集？**
`.spine` 的 `imagesPath` 指向 `./split/`，散图切好之后打开工程即可直接看到完整动画，不用再手动「导入图集 → 指定区域」走一遍。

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
