# -*- coding: utf-8 -*-
"""
小程序 Spine 资源一键解包工具
==============================
完整流程：找到小程序资源（本机微信存储→按名字/appid 定位→复制到配置路径）
         -> 自动识别 CDN -> 下载 spine 导出文件 -> 根据 atlas 切图 -> 生成 .spine 工程
特性：
  - GUI 三个必填输入（小程序名 / 原始资源保存路径 / spine 资源输出路径），其余全部自动
  - 阶段0自动定位微信存储中的小程序资源（名字匹配失败时弹图标候选窗手动确认）
  - CDN 地址由程序从资源缓存（cacheList.json / bundle 配置）中自动识别，并探测下载自检
  - Spine CLI 路径由程序自动探测（常见安装路径 + 注册表），并用壳工程实际运行自检
  - 可视化进度条（阶段 + 单项进度）
  - 完整日志文件（输出目录 logs\\spine_tool_<时间戳>.log）+ 界面日志窗
  - 切图、生成 .spine 两阶段自检机制：所有文件必须连续 5 轮自检全部通过才算流程通过
依赖（打包时内嵌）：SpineSkeletonDataConverter.exe、_shell.spine、Pillow
外部依赖（自动探测）：Spine CLI (C:\\Program Files\\Spine\\Spine.com)
自测：spine_tool_gui.exe --selftest  （无 GUI 冒烟测试）
"""
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import urllib.error
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

APP_TITLE = "小程序 Spine 资源一键解包工具"
SPINE_VERSION = "4.1.24"
# 兜底 CDN（仅当自动识别失败时启用；大王请上阵/巨神军师同属一家公司，已验证共用此 CDN）
FALLBACK_CDN = "https://dawang-dev.szsyls.cn/gyzzbeta/wxonline/remote"
SELF_CHECK_ROUNDS = 5          # 备注3.1：全部文件需连续 5 次自检通过
SPINE_WORKERS = 3              # 生成 .spine 并发数（沿用批量脚本验证值）
HTTP_TIMEOUT = 15
HTTP_ATTEMPTS = 3

# imagesPath 二进制补丁（壳路线核心，09-16 全量验证）
OLD = b"\x1b\x50\x01\x01\x00\x00\x03\x18"
NEW = b"\x1b\x50\x01\x01\x00\x00\x03\x01\x2e\x2f\x73\x70\x6c\x69\x74\xaf"

CREATE_NO_WINDOW = 0x08000000


# ============================================================
# 打包资源定位（PyInstaller onefile 解压目录 / 开发目录 双兼容）
# ============================================================
def resource_path(name: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


# ============================================================
# UUID 解码（cocos 22 位压缩 UUID -> 36 位标准 UUID）
# ============================================================
BASE64_KEYS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
HexChars = "0123456789abcdef"
BASE64_VALUES = [64] * 123
for _i, _c in enumerate(BASE64_KEYS):
    BASE64_VALUES[ord(_c)] = _i
UuidTemplate = ["-" for _ in range(36)]
Indices = [i for i in range(36) if i not in (8, 13, 18, 23)]


def decode_uuid(base64: str) -> str:
    strs = base64.split("@")
    uuid = strs[0]
    if len(uuid) != 22:
        return base64
    result = UuidTemplate.copy()
    result[0] = base64[0]
    result[1] = base64[1]
    index = 2
    for i in range(2, 22):
        c = uuid[i]
        val = BASE64_VALUES[ord(c)]
        if val == 64:
            continue
        if i % 2 == 0:
            lhs = val
        else:
            rhs = val
            result[Indices[index]] = HexChars[(lhs >> 2) & 0xF]
            index += 1
            result[Indices[index]] = HexChars[(((lhs & 3) << 2) | (rhs >> 4)) & 0xF]
            index += 1
            result[Indices[index]] = HexChars[rhs & 0xF]
            index += 1
    return "".join(result)


# ============================================================
# 网络下载（3 次重试，防 CDN 挂连接卡死）
# ============================================================
def http_download(url: str, log, timeout: int = HTTP_TIMEOUT, attempts: int = HTTP_ATTEMPTS):
    for i in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if data:
                    return data
                log(f"    ✗ 空响应 (attempt {i}/{attempts})")
        except Exception as e:
            log(f"    ✗ 下载失败 (attempt {i}/{attempts}): {e}")
    return None


def native_url(cdn: str, bundle: str, uuid: str, native_hash: str, ext: str) -> str:
    return f"{cdn.rstrip('/')}/{bundle}/native/{uuid[:2]}/{uuid}.{native_hash}{ext}"


# ============================================================
# 阶段一：扫描 bundle config，发现 spine 资源
# ============================================================
def detect_gamecache_root(src: Path, log=lambda m: None) -> Path:
    """定位 gamecaches 根：优先精确子路径（usr/gamecaches 等），
    仅当 src 自身直接含 cacheList.json / bundle 配置时才接受 src 本身"""
    for cand in (src / "usr" / "gamecaches", src / "gamecaches"):
        if cand.exists() and any(cand.iterdir()):
            log(f"  识别到资源根目录: {cand}")
            return cand
    for d in sorted(src.glob("local_*")):
        cand = d / "usr" / "gamecaches"
        if cand.exists() and any(cand.iterdir()):
            log(f"  识别到资源根目录: {cand}")
            return cand
    if src.exists() and any(src.iterdir()):
        # src 自身直接就是 gamecaches（含 cacheList.json 或 bundle 配置目录）
        if (src / "cacheList.json").exists() or find_bundle_configs(src):
            log(f"  识别到资源根目录: {src}")
    return src


# ============================================================
# 阶段0：找到小程序资源（微信本地存储 -> 按名字/appid 定位 -> 复制到配置路径）
# WeChat 4.x: %APPDATA%\Tencent\xwechat\radium\users\<hash>\applet\
#   local\<appid>\usr\gamecaches\   ← cocos 远程 bundle 缓存（明文 JSON，spine 流程唯一需要）
#   packages\<appid>\<ver>\*.wxapkg ← 加密代码包（spine 流程不需要）
#   icon\<appid>_<hash>.png         ← 小程序图标（用于候选确认）
# ============================================================
def find_wechat_applet_bases(log) -> list:
    """定位微信小游戏存储根（applet 目录），支持多账号/多版本"""
    bases = []
    patterns = [
        os.path.expandvars(r"%APPDATA%\Tencent\xwechat\radium\users\*\applet"),
        os.path.expandvars(r"%APPDATA%\Tencent\WeChat\radium\users\*\applet"),
    ]
    import glob as _glob
    for pat in patterns:
        for p in _glob.glob(pat):
            pp = Path(p)
            if pp.exists() and pp.is_dir() and pp not in bases:
                bases.append(pp)
    for b in bases:
        log(f"  发现微信存储: {b}")
    return bases


def list_game_apps(applet_bases: list) -> list:
    """列出本机含资源缓存（usr/gamecaches）的小程序，供定位/候选"""
    apps = []
    for base in applet_bases:
        local = base / "local"
        if not local.exists():
            continue
        for appdir in sorted(local.iterdir()):
            if not (appdir.is_dir() and appdir.name.startswith("wx")):
                continue
            gc = appdir / "usr" / "gamecaches"
            if not (gc.exists() and any(gc.iterdir())):
                continue
            icon = None
            icon_dir = base / "icon"
            if icon_dir.exists():
                icons = sorted(icon_dir.glob(appdir.name + "_*.png"))
                if icons:
                    icon = str(icons[0])
            bundles = [d.name for d in gc.iterdir() if d.is_dir()][:8]
            apps.append({"appid": appdir.name, "local_dir": str(appdir),
                         "icon": icon, "bundles": bundles, "base": str(base)})
    return apps


def match_app_by_name(apps: list, name: str, log):
    """按小程序名字定位 appid：直接填 appid 秒配；否则在本地缓存 json 中搜名字串"""
    name = name.strip()
    for a in apps:
        if a["appid"] == name:
            return a["appid"]
    needle_u8 = name.encode("utf-8")
    needle_u16 = name.encode("utf-16-le")
    for a in apps:
        appdir = Path(a["local_dir"])
        cnt = 0
        for p in appdir.rglob("*.json"):
            cnt += 1
            if cnt > 300:
                break
            try:
                if p.stat().st_size > 30 * 1024 * 1024:
                    continue
                data = p.read_bytes()
            except Exception:
                continue
            if needle_u8 in data or needle_u16 in data:
                log(f"  按名字命中: {a['appid']}（{p.name}）")
                return a["appid"]
    return None


def copy_app_resources(app_local_dir: Path, save_root: Path, log, cancel) -> Path:
    """把 local/<appid> 复制到 save_root/local_<appid>（已存在则复用，增量补齐）"""
    dst = save_root / f"local_{app_local_dir.name}"
    if dst.exists() and (dst / "usr" / "gamecaches").exists():
        log(f"  原始资源已存在，复用: {dst}")
        return dst
    log(f"  复制原始资源 → {dst}")
    n = 0
    for p in app_local_dir.rglob("*"):
        if cancel.is_set():
            raise InterruptedError("用户取消")
        rel = p.relative_to(app_local_dir)
        target = dst / rel
        if p.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
            n += 1
            if n % 500 == 0:
                log(f"    已复制 {n} 个文件 …")
    log(f"  ✓ 复制完成，共 {n} 个文件")
    return dst


# ============================================================
# Spine CLI 自动探测（常见安装路径 + 注册表），并用壳工程实际运行自检
# ============================================================
SPINE_CLI_CANDIDATES = [
    r"C:\Program Files\Spine\Spine.com",
    r"C:\Program Files (x86)\Spine\Spine.com",
    os.path.expandvars(r"%LOCALAPPDATA%\Spine\Spine.com"),
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Spine\Spine.com"),
    r"D:\Program Files\Spine\Spine.com",
]


def _spine_cli_from_registry():
    """从注册表 Uninstall 键里找 Spine 安装位置"""
    try:
        import winreg
    except ImportError:
        return None
    roots = [(winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
             (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
             (winreg.HKEY_CURRENT_USER, 0)]
    for root, flag in roots:
        try:
            key = winreg.OpenKey(
                root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                0, winreg.KEY_READ | flag)
        except OSError:
            continue
        try:
            i = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(key, i)
                    i += 1
                except OSError:
                    break
                try:
                    sub = winreg.OpenKey(key, sub_name)
                    display = winreg.QueryValueEx(sub, "DisplayName")[0]
                    if "spine" not in str(display).lower():
                        continue
                    loc = ""
                    for field in ("InstallLocation", "DisplayIcon"):
                        try:
                            loc = winreg.QueryValueEx(sub, field)[0]
                        except OSError:
                            continue
                        if loc:
                            break
                    if not loc:
                        continue
                    loc = loc.strip('"')
                    cands = [loc] if loc.lower().endswith("spine.com") else [
                        os.path.join(loc, "Spine.com")]
                    for c in cands:
                        if os.path.exists(c):
                            return c
                except OSError:
                    continue
        finally:
            try:
                winreg.CloseKey(key)
            except OSError:
                pass
    return None


def validate_spine_cli(cli: str, shell_path: str, log) -> bool:
    """自检：用内嵌壳工程跑 CLI Info，exit 0 才算该 CLI 真正可用（锁 4.1.24）"""
    try:
        r = subprocess.run([cli, "-u", SPINE_VERSION, "-i", shell_path],
                           capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=120)
        if r.returncode == 0:
            return True
        log(f"    CLI 自检 exit={r.returncode}: "
            f"{r.stdout.decode('utf-8', 'replace')[-200:].strip()}")
    except Exception as e:
        log(f"    CLI 自检异常: {e}")
    return False


def find_spine_cli(shell_path: str, log):
    """自动探测并自检 Spine CLI，返回可用路径或 None"""
    cands = list(SPINE_CLI_CANDIDATES)
    reg = _spine_cli_from_registry()
    if reg and reg not in cands:
        cands.insert(0, reg)
    for c in cands:
        if not c or not os.path.exists(c):
            continue
        log(f"  候选 Spine CLI: {c}，自检中…")
        if validate_spine_cli(c, shell_path, log):
            return c
    return None


# ============================================================
# CDN 自动识别（从解密资源 cacheList.json / bundle 配置里的完整 URL 反推）
# URL 模式: {CDN_BASE}/{bundle}/native/{xx}/{uuid}.{hash}{ext}
# ============================================================
_NATIVE_URL_RE = re.compile(
    r"(https?://[^\s\"']+?)/([A-Za-z0-9_\-]+)/native/[0-9a-fA-F]{2}/"
    r"[0-9a-fA-F\-]+\.[0-9a-fA-F]+\.[A-Za-z0-9]+")


def _count_native_prefixes(urls):
    counts = {}
    for u in urls:
        m = _NATIVE_URL_RE.match(u)
        if m:
            counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    return counts


def _candidates_from_cachelist(cache_list: Path, log):
    try:
        data = json.loads(cache_list.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return {}
    urls = list((data.get("files") or {}).keys())
    if not urls and isinstance(data, dict):
        urls = [k for k in data.keys() if isinstance(k, str)]
    counts = _count_native_prefixes(urls)
    if counts:
        top = max(counts, key=counts.get)
        log(f"  cacheList.json 中识别到 CDN（{counts[top]} 条 native URL）: {top}"
            + (f" 等 {len(counts)} 个候选" if len(counts) > 1 else ""))
    return counts


def derive_cdn_candidates(src_root: Path, log):
    """自动识别 CDN 候选列表（按 native URL 数量降序）：
    优先 cacheList.json，兜底全量扫描 json/bin，最后追加已知兜底地址"""
    counts = {}
    candidates = []
    for cl in [src_root / "cacheList.json"] + sorted(src_root.rglob("cacheList.json")):
        if cl.exists() and cl not in candidates:
            candidates.append(cl)
    for cl in candidates:
            for k, v in _candidates_from_cachelist(cl, log).items():
                counts[k] = counts.get(k, 0) + v
    if not counts:
        log("  cacheList.json 未识别到 CDN，改为扫描资源文件中的 URL …")
        scanned = 0
        for p in src_root.rglob("*"):
            if scanned >= 300:
                break
            if not p.is_file() or p.suffix.lower() not in (".json", ".bin", ".txt"):
                continue
            try:
                if p.stat().st_size > 50 * 1024 * 1024:
                    continue
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            scanned += 1
            for m in _NATIVE_URL_RE.finditer(text):
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
        if counts:
            log(f"  扫描 {scanned} 个文件后识别到 {len(counts)} 个 CDN 候选")
    ranked = sorted(counts, key=lambda k: -counts[k])
    if FALLBACK_CDN not in ranked:
        ranked.append(FALLBACK_CDN)  # 已知同公司兜底地址放最后
    return ranked


def probe_cdn(candidates: list, entries, log, max_probes: int = 10):
    """CDN 自检：对每个候选地址，用扫描到的资源真实探测下载（最多 max_probes 个），
    任一候选任一资源下载成功即通过。返回 (通过的cdn, None) 或 (None, 错误摘要)。"""
    probes = []
    for e in entries:
        skel = e.get("skel")
        if skel and skel.get("native_hash"):
            probes.append(e)
        if len(probes) >= max_probes:
            break
    if not probes:
        return None, "没有可用于探测的资源（均缺 native_hash）"
    errs = []
    for cdn in candidates:
        log(f"  探测 CDN 候选: {cdn}（{len(probes)} 个资源）")
        for e in probes:
            skel = e["skel"]
            url = native_url(cdn, e["bundle"], skel["uuid"], skel["native_hash"], ".bin")
            data = http_download(url, log)
            if data and len(data) > 100:
                log(f"  ✓ CDN 探测通过: {cdn}（{len(data)} bytes, {e['base_path']}）")
                return cdn, None
            errs.append(f"{cdn} [{e['bundle']}/{e['base_path']}]")
        log(f"  ✗ 该候选 {len(probes)} 个资源全部下载失败")
    return None, f"共尝试 {len(candidates)} 个候选 × {len(probes)} 个资源均失败"


def find_bundle_configs(src_root: Path):
    configs = []
    for p in src_root.rglob("*.json"):
        if p.name in ("cacheList.json", "initial-rendering-cache-config.json", "launch.config"):
            continue
        try:
            with open(p, "rb") as f:
                j = json.load(f)
            if isinstance(j, dict) and "uuids" in j and "paths" in j and "types" in j:
                configs.append(p)
        except Exception:
            continue
    return configs


def find_spine_entries(config_path: Path):
    """按类型名过滤 spine 相关 entry，按 base path 分组（须有 sp.SkeletonData）"""
    with open(config_path, "rb") as f:
        cfg = json.load(f)
    uuids, paths, types = cfg["uuids"], cfg["paths"], cfg["types"]
    versions = cfg.get("versions", {})

    native_versions = {}
    for i in range(0, len(versions.get("native", [])), 2):
        if i + 1 < len(versions["native"]):
            native_versions[versions["native"][i]] = versions["native"][i + 1]
    import_versions = {}
    for i in range(0, len(versions.get("import", [])), 2):
        if i + 1 < len(versions["import"]):
            import_versions[versions["import"][i]] = versions["import"][i + 1]

    spine_related_types = {"sp.SkeletonData", "cc.ImageAsset", "cc.Asset", "cc.Texture2D"}
    by_base = {}
    for k, v in paths.items():
        p, type_idx = v[0], v[1]
        if type_idx >= len(types):
            continue
        type_name = types[type_idx]
        if type_name not in spine_related_types:
            continue
        uidx = int(k)
        comp_uuid = uuids[uidx]
        std_uuid = decode_uuid(comp_uuid)
        base = p[:-len("/texture")] if p.endswith("/texture") else p
        rec = by_base.setdefault(base, {
            "bundle": config_path.parent.name, "base_path": base,
            "config_path": str(config_path),
            "skel": None, "atlas": None, "png": None, "texture": None})
        info = {"uuid": std_uuid, "comp_uuid": comp_uuid, "type": type_name, "uidx": uidx,
                "native_hash": native_versions.get(uidx),
                "import_hash": import_versions.get(uidx), "path": p}
        if type_name == "sp.SkeletonData":
            rec["skel"] = info
        elif type_name == "cc.Asset":
            rec["atlas"] = info
        elif type_name == "cc.ImageAsset":
            rec["png"] = info
        elif type_name == "cc.Texture2D":
            rec["texture"] = info
    return [r for r in by_base.values() if r["skel"]]


# ============================================================
# atlas 文本提取（从 import pack JSON）
# ============================================================
def find_atlas_source_configs(src_root: Path, bundle: str):
    bundle_dir = src_root / bundle
    if not bundle_dir.exists():
        return []
    configs = []
    for p in bundle_dir.glob("*.json"):
        try:
            data = p.read_bytes()
            if len(data) > 50000 and b'".bin"' in data:
                configs.append(p)
        except Exception:
            continue
    return configs


def extract_atlas_text(config_path: Path, spine_name: str):
    data = config_path.read_bytes()
    pat = re.compile(rb"\[+\d+,\"" + spine_name.encode() + rb"\",\".bin\",\"")
    m = pat.search(data)
    if not m:
        return None
    start = m.end()
    end_pat = re.compile(rb"\\(?:r\\n|n)\",\[")
    em = end_pat.search(data, start)
    if not em:
        return None
    text = data[start:em.start()].decode("utf-8", errors="replace")
    return text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")


def parse_atlas_png_filename(atlas_text: str):
    for line in atlas_text.splitlines():
        line = line.strip()
        if line.endswith(".png"):
            return [line[:-4]]
    return []


def find_png_entry_by_name(src_root: Path, bundle: str, png_filename: str):
    bundle_dir = src_root / bundle
    if not bundle_dir.exists():
        return None
    for cfg_path in bundle_dir.glob("*.json"):
        try:
            cfg = json.loads(cfg_path.read_bytes())
        except Exception:
            continue
        if not (isinstance(cfg, dict) and "paths" in cfg and "uuids" in cfg and "types" in cfg):
            continue
        paths, types, uuids = cfg["paths"], cfg["types"], cfg["uuids"]
        versions = cfg.get("versions", {})
        nv = {}
        for i in range(0, len(versions.get("native", [])), 2):
            if i + 1 < len(versions["native"]):
                nv[versions["native"][i]] = versions["native"][i + 1]
        for k, v in paths.items():
            p, type_idx = v[0], v[1]
            if type_idx >= len(types):
                continue
            if p.split("/")[-1] == png_filename and types[type_idx] in ("cc.ImageAsset", "cc.Texture2D"):
                uidx = int(k)
                nh = nv.get(uidx)
                if not nh:
                    continue
                return {"uuid": decode_uuid(uuids[uidx]), "native_hash": nh, "type": types[type_idx]}
    return None


# ============================================================
# atlas 3.x -> 4.x 转换（内嵌移植自 atlas_3to4.py，打包后无脚本依赖）
# ============================================================
def parse_3x_atlas(text: str):
    lines = [l.rstrip() for l in text.splitlines()]
    header, sprites = {}, []
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines):
        header["filename"] = lines[i].strip()
        i += 1
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if not line.startswith((" ", "\t")) and ":" in line:
            key, _, val = line.partition(":")
            header[key.strip()] = val.strip()
            i += 1
        else:
            break
    current_name, current_props = None, {}
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if not s:
            i += 1
            continue
        if not line.startswith((" ", "\t")):
            if current_name is not None:
                sprites.append((current_name, current_props))
            current_name, current_props = s, {}
        else:
            key, _, val = s.partition(":")
            key, val = key.strip(), val.strip()
            if key == "rotate":
                current_props["rotate"] = (val.lower() == "true")
            elif key == "xy":
                x, y = val.split(",")
                current_props["xy"] = (int(x), int(y))
            elif key == "size":
                w, h = val.split(",")
                current_props["size"] = (int(w), int(h))
            elif key == "orig":
                w, h = val.split(",")
                current_props["orig"] = (int(w), int(h))
            elif key == "offset":
                x, y = val.split(",")
                current_props["offset"] = (int(x), int(y))
            elif key == "index":
                current_props["index"] = int(val)
            else:
                current_props[key] = val
        i += 1
    if current_name is not None:
        sprites.append((current_name, current_props))
    return header, sprites


def write_4x_atlas(header, sprites, output_path: Path):
    out = [header.get("filename", "")]
    if "size" in header:
        out.append(f"size:{header['size'].replace(' ', '')}")
    if "filter" in header:
        out.append(f"filter:{header['filter'].replace(' ', '')}")
    for name, props in sprites:
        out.append(name)
        xy = props.get("xy", (0, 0))
        size = props.get("size", (0, 0))
        out.append(f"bounds:{xy[0]},{xy[1]},{size[0]},{size[1]}")
        if props.get("rotate", False):
            out.append("rotate:90")
        orig = props.get("orig", size)
        offset = props.get("offset", (0, 0))
        if orig != size or offset != (0, 0):
            out.append(f"offsets:{offset[0]},{offset[1]},{orig[0]},{orig[1]}")
    output_path.write_text("\n".join(out) + "\n", encoding="utf-8")


def convert_atlas_3to4(src_atlas: Path, dst_atlas: Path, log) -> bool:
    try:
        header, sprites = parse_3x_atlas(src_atlas.read_text(encoding="utf-8"))
        write_4x_atlas(header, sprites, dst_atlas)
        return dst_atlas.exists()
    except Exception as e:
        log(f"    ✗ atlas 3→4 转换失败: {e}")
        return False


# ============================================================
# .skel (3.8 binary) -> .json (4.1.24)
# ============================================================
def convert_skel_to_json(converter_exe: str, skel_path: Path, json_path: Path, log) -> bool:
    try:
        subprocess.run([converter_exe, str(skel_path), str(json_path), "-v", SPINE_VERSION],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       creationflags=CREATE_NO_WINDOW, timeout=300)
    except Exception as e:
        log(f"    ✗ skel→json 转换异常: {e}")
        return False
    return json_path.exists()


# ============================================================
# atlas 4.x 解析 + 切图
# ============================================================
def parse_4x_atlas(text: str):
    lines = [l.rstrip() for l in text.splitlines()]
    sprites, i = [], 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        if ":" not in line and not line.endswith(".png"):
            sp = {"name": line, "x": 0, "y": 0, "w": 0, "h": 0, "rotate": False,
                  "offset_x": 0, "offset_y": 0, "orig_w": 0, "orig_h": 0}
            i += 1
            while i < len(lines):
                s = lines[i].strip()
                if not s:
                    i += 1
                    continue
                if ":" not in s:
                    break
                key, _, val = s.partition(":")
                key, val = key.strip(), val.strip()
                if key == "bounds":
                    parts = val.split(",")
                    sp["x"], sp["y"], sp["w"], sp["h"] = (int(parts[0]), int(parts[1]),
                                                          int(parts[2]), int(parts[3]))
                elif key == "rotate":
                    sp["rotate"] = (val == "90")
                elif key == "offsets":
                    parts = val.split(",")
                    sp["offset_x"], sp["offset_y"] = int(parts[0]), int(parts[1])
                    sp["orig_w"], sp["orig_h"] = int(parts[2]), int(parts[3])
                i += 1
            if sp["orig_w"] == 0:
                sp["orig_w"] = sp["w"]
            if sp["orig_h"] == 0:
                sp["orig_h"] = sp["h"]
            sprites.append(sp)
        else:
            i += 1
    return sprites


def split_atlas_4x(atlas_path: Path, png_path: Path, out_dir: Path, log) -> int:
    if not HAS_PIL:
        log("    ✗ 缺少 Pillow，无法切图")
        return 0
    if not atlas_path.exists() or not png_path.exists():
        return 0
    out_dir.mkdir(parents=True, exist_ok=True)
    sprites = parse_4x_atlas(atlas_path.read_text(encoding="utf-8"))
    if not sprites:
        return 0
    atlas_img = Image.open(png_path).convert("RGBA")
    count = 0
    for sp in sprites:
        try:
            x, y, w, h = sp["x"], sp["y"], sp["w"], sp["h"]
            cropped = atlas_img.crop((x, y, x + w, y + h))
            if sp["rotate"]:
                cropped = cropped.rotate(-90, expand=True)
            if (sp["orig_w"] != cropped.size[0] or sp["orig_h"] != cropped.size[1]
                    or sp["offset_x"] != 0 or sp["offset_y"] != 0):
                canvas = Image.new("RGBA", (sp["orig_w"], sp["orig_h"]), (0, 0, 0, 0))
                paste_x = sp["offset_x"]
                paste_y = sp["orig_h"] - sp["offset_y"] - cropped.size[1]
                canvas.paste(cropped, (paste_x, paste_y), cropped)
                cropped = canvas
            out_path = out_dir / f"{sp['name']}.png"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            cropped.save(out_path, "PNG")
            count += 1
        except Exception as e:
            log(f"    ! 拆分失败 {sp['name']}: {e}")
    return count


# ============================================================
# 单个资源处理（下载 + 转换 + 切图）
# ============================================================
def process_one(entry, out_root: Path, src_root: Path, cdn: str, converter_exe: str, log) -> bool:
    bundle, base = entry["bundle"], entry["base_path"]
    name = base.split("/")[-1]
    out_dir = out_root / f"{name}_v4"
    out_dir.mkdir(parents=True, exist_ok=True)

    skel_info, atlas_info = entry["skel"], entry["atlas"]
    png_info, texture_info = entry.get("png"), entry.get("texture")

    # 1. .skel（本地复用）
    skel_path = out_dir / f"{name}.skel"
    if skel_path.exists() and skel_path.stat().st_size > 100:
        pass
    else:
        if not (skel_info and skel_info.get("native_hash")):
            log("    ✗ 缺少 .skel native_hash")
            return False
        url = native_url(cdn, bundle, skel_info["uuid"], skel_info["native_hash"], ".bin")
        data = http_download(url, log)
        if not data:
            log("    ✗ .skel 下载失败")
            return False
        skel_path.write_bytes(data)

    # 2. atlas 文本提取
    atlas_3x_path = out_dir / f"{name}_3.atlas"
    if not atlas_info:
        log("    ✗ 缺少 atlas info")
        return False
    atlas_text = None
    candidates = [Path(entry["config_path"])] + find_atlas_source_configs(src_root, bundle)
    for cfg in candidates:
        atlas_text = extract_atlas_text(cfg, atlas_info["path"].split("/")[-1])
        if atlas_text:
            break
    if not atlas_text:
        log(f"    ✗ atlas 文本提取失败 (扫了 {len(candidates)} 个文件)")
        return False
    atlas_3x_path.write_text(atlas_text, encoding="utf-8")

    # 3. .png（本地复用 + ImageAsset/Texture2D/atlas 反查 三路兜底）
    png_path = out_dir / f"{name}.png"
    if png_path.exists() and png_path.stat().st_size > 100:
        pass
    else:
        png_entry = png_info or texture_info
        if not png_entry and atlas_text:
            png_filenames = parse_atlas_png_filename(atlas_text)
            if png_filenames:
                png_entry = find_png_entry_by_name(src_root, bundle, png_filenames[0])
        if not png_entry:
            log("    ✗ 缺 PNG：ImageAsset/Texture2D 都不存在，atlas 也无法反查")
            return False
        url = native_url(cdn, bundle, png_entry["uuid"], png_entry["native_hash"], ".png")
        data = http_download(url, log)
        if not data:
            log("    ✗ .png 下载失败")
            return False
        png_path.write_bytes(data)

    # 4. atlas 3.x -> 4.x
    atlas_4x_path = out_dir / f"{name}.atlas"
    if not convert_atlas_3to4(atlas_3x_path, atlas_4x_path, log):
        log("    ✗ atlas 4.x 转换失败")
        return False

    # 5. .skel -> .json（失败删 .skel 防半写损坏）
    json_4x_path = out_dir / f"{name}.json"
    if not convert_skel_to_json(converter_exe, skel_path, json_4x_path, log):
        log("    ✗ .skel→.json 转换失败（删除可疑 .skel 待重下）")
        try:
            skel_path.unlink()
        except OSError:
            pass
        return False

    # 6. 切图
    n = split_atlas_4x(atlas_4x_path, png_path, out_dir / "split", log)
    if n <= 0:
        log("    ✗ 切图 0 个 sprite")
        return False
    return True


def is_folder_complete(out_dir: Path, name: str) -> bool:
    if not out_dir.exists():
        return False
    for ext in (".skel", ".atlas", ".json", ".png"):
        p = out_dir / f"{name}{ext}"
        if not p.exists() or p.stat().st_size < 100:
            return False
    split = out_dir / "split"
    return split.exists() and any(split.iterdir())


# ============================================================
# 生成 .spine 工程（壳路线 + imagesPath 补丁 + 特殊 json 内联处理）
# ============================================================
def make_spine_one(name: str, json_path: Path, spine_out: Path, shell_bytes: bytes,
                   spine_cli: str) -> tuple:
    d = spine_out.parent
    tmpj = d / "_imp_tmp.json"
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
        sk = data.get("skeleton")
        has_images = isinstance(sk, dict) and "images" in sk
        if has_images:
            data["skeleton"]["images"] = "./split/"
            tmpj.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            src = tmpj
        else:
            src = json_path

        spine_out.write_bytes(shell_bytes)
        r = subprocess.run([spine_cli, "-u", SPINE_VERSION, "-i", str(src),
                            "-o", str(spine_out), "-r", name],
                           capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=300)
        if tmpj.exists():
            tmpj.unlink()
        if r.returncode != 0:
            tail = r.stdout.decode("utf-8", "replace")[-300:].replace("\n", " | ")
            return name, "IMPORT_FAIL", tail

        dec = zlib.decompress(spine_out.read_bytes(), -15)
        if has_images:
            if dec.count(b"./split") != 2 or NEW not in dec:
                return name, "VERIFY_FAIL", f"split x{dec.count(b'./split')}"
        else:
            cnt = dec.count(OLD)
            if cnt != 1:
                return name, f"PATCH_TARGET_{cnt}", ""
            patched = dec[:dec.find(OLD)] + NEW + dec[dec.find(OLD) + len(OLD):]
            co = zlib.compressobj(9, zlib.DEFLATED, -15)
            spine_out.write_bytes(co.compress(patched) + co.flush())
            back = zlib.decompress(spine_out.read_bytes(), -15)
            if back.count(b"./split") != 2:
                return name, "VERIFY_FAIL", f"split x{back.count(b'./split')}"
        return name, "OK", f"{spine_out.stat().st_size}B"
    except Exception as e:
        if tmpj.exists():
            tmpj.unlink()
        return name, "ERROR", repr(e)[:200]


# ============================================================
# 自检：切图 / .spine（单文件单次检查，供 5 轮调用）
# ============================================================
def check_split_once(v4_dir: Path, name: str) -> tuple:
    """切图自检单轮：4 文件齐全 + split 非空 + 切图数量与 atlas sprite 数一致"""
    try:
        for ext in (".skel", ".atlas", ".json", ".png"):
            p = v4_dir / f"{name}{ext}"
            if not p.exists() or p.stat().st_size < 100:
                return False, f"{name}{ext} 缺失或过小"
        sprites = parse_4x_atlas((v4_dir / f"{name}.atlas").read_text(encoding="utf-8"))
        split_dir = v4_dir / "split"
        if not split_dir.exists():
            return False, "split 目录不存在"
        n_files = len(list(split_dir.rglob("*.png")))
        if n_files == 0:
            return False, "split 目录为空"
        if n_files < len(sprites):
            return False, f"切图数 {n_files} < atlas sprite 数 {len(sprites)}"
        return True, ""
    except Exception as e:
        return False, repr(e)[:120]


def check_spine_once(spine_path: Path, name: str, spine_cli: str) -> tuple:
    """.spine 自检单轮：可解压 + ./split 计数==2 + CLI Info exit 0 且有动画"""
    try:
        dec = zlib.decompress(spine_path.read_bytes(), -15)
        if dec.count(b"./split") != 2:
            return False, f"./split 计数 {dec.count(b'./split')} != 2"
    except Exception as e:
        return False, f"解压失败: {repr(e)[:80]}"
    try:
        r = subprocess.run([spine_cli, "-u", SPINE_VERSION, "-i", str(spine_path)],
                           capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=300)
        if r.returncode != 0:
            return False, f"CLI Info exit={r.returncode}"
        out = r.stdout.decode("utf-8", "replace")
        if "Animations" not in out:
            return False, "CLI Info 无 Animations 输出"
    except Exception as e:
        return False, f"CLI Info 异常: {repr(e)[:80]}"
    return True, ""


# ============================================================
# 主流程（后台线程执行，通过 queue 与 GUI 通信）
# ============================================================
class PipelineRunner:
    def __init__(self, game_name, src_path, out_path, q, cancel_event):
        self.game_name = game_name
        self.src_path = Path(src_path)
        self.out_path = Path(out_path)
        self.cdn = None        # 阶段1 自动识别
        self.spine_cli = None  # 前置校验自动探测
        self.q = q
        self.cancel = cancel_event
        self.log_path = None
        self._log_lock = threading.Lock()

    # ---------- 通信 ----------
    def log(self, msg: str):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        with self._log_lock:
            if self.log_path:
                try:
                    with open(self.log_path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except OSError:
                    pass
        self.q.put(("log", line))

    def phase(self, text: str):
        self.q.put(("phase", text))
        self.log(f"===== {text} =====")

    def progress(self, done: int, total: int, cur: str = ""):
        self.q.put(("progress", done, total, cur))

    def cancelled(self) -> bool:
        return self.cancel.is_set()

    # ---------- 主流程 ----------
    def run(self):
        try:
            self._run_inner()
        except Exception:
            self.log("✗ 流程异常终止:\n" + traceback.format_exc())
            self.q.put(("done", False, "流程异常终止，详见日志文件"))

    def _run_inner(self):
        converter_exe = resource_path("SpineSkeletonDataConverter.exe")
        shell_path = resource_path("_shell.spine")

        # ---------- 前置校验 ----------
        self.phase("前置校验")
        if not HAS_PIL:
            self.q.put(("done", False, "缺少 Pillow 组件，程序打包不完整"))
            return
        if not Path(converter_exe).exists():
            self.q.put(("done", False, f"缺少内嵌工具 SpineSkeletonDataConverter.exe"))
            return
        if not Path(shell_path).exists():
            self.q.put(("done", False, "缺少内嵌壳文件 _shell.spine"))
            return
        if not self.src_path.exists():
            self.q.put(("done", False, f"原始资源路径不存在：{self.src_path}"))
            return
        # Spine CLI 自动探测 + 自检（列入自检流程，不需用户填写）
        self.log("自动探测 Spine CLI …")
        self.spine_cli = find_spine_cli(shell_path, self.log)
        if not self.spine_cli:
            self.q.put(("done", False,
                        "未找到可用的 Spine CLI。\n请先安装 Spine 4.1.24（或包含该版本的 Spine）后重试。"))
            return
        self.log(f"✓ Spine CLI 自检通过: {self.spine_cli}")
        self.out_path.mkdir(parents=True, exist_ok=True)
        log_dir = self.out_path / "logs"
        log_dir.mkdir(exist_ok=True)
        self.log_path = log_dir / f"spine_tool_{self.game_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        self.log(f"日志文件: {self.log_path}")
        self.log(f"小程序: {self.game_name} | 资源: {self.src_path} | 输出: {self.out_path}")
        shell_bytes = Path(shell_path).read_bytes()

        # ---------- 阶段0：找到小程序资源并放入配置路径 ----------
        self.phase("阶段0/5 找到小程序资源")
        src_root = detect_gamecache_root(self.src_path, self.log)
        if find_bundle_configs(src_root):
            self.log(f"✓ 配置路径已含小程序资源，直接使用: {src_root}")
        else:
            self.log("配置路径下暂无资源，开始从本机微信存储定位小程序 …")
            bases = find_wechat_applet_bases(self.log)
            if not bases:
                self.q.put(("done", False,
                            "未找到本机微信小游戏存储目录（xwechat radium）。\n"
                            "请确认：已用 PC 微信 4.x 打开过该小程序游戏。"))
                return
            apps = list_game_apps(bases)
            if not apps:
                self.q.put(("done", False,
                            "本机微信存储中没有任何带资源缓存的小程序。\n"
                            "请先在微信中完整打开一次该游戏（让资源缓存落地）。"))
                return
            self.log(f"  本机共 {len(apps)} 个含资源缓存的小程序")
            appid = match_app_by_name(apps, self.game_name, self.log)
            if not appid:
                self.log(f"  未能按名字「{self.game_name}」自动匹配，请在弹出窗口中手动选择")
                resp_q = queue.Queue()
                self.q.put(("pick_app", apps, resp_q))
                appid = resp_q.get()  # 阻塞等待用户在 GUI 中选择
                if not appid:
                    self.q.put(("done", False, "未选择目标小程序，流程中止"))
                    return
            target = next(a for a in apps if a["appid"] == appid)
            self.log(f"✓ 定位到小程序: {appid}（bundles: {', '.join(target['bundles'])}）")
            try:
                saved = copy_app_resources(Path(target["local_dir"]), self.src_path,
                                           self.log, self.cancel)
            except InterruptedError:
                self.q.put(("done", False, "用户取消"))
                return
            src_root = detect_gamecache_root(saved, self.log)
            if not find_bundle_configs(src_root):
                self.q.put(("done", False,
                            f"已复制 {appid} 的资源到配置路径，但其中没有可解析的 bundle config。\n"
                            "该小程序可能不是 cocos 引擎或资源未缓存完整，请在微信中重新打开游戏后重试。"))
                return
            self.log(f"✓ 原始资源已就位: {src_root}")

        # ---------- 阶段1：扫描 spine 资源 ----------
        self.phase("阶段1/5 扫描 spine 资源")
        configs = find_bundle_configs(src_root)
        if not configs:
            self.q.put(("done", False,
                        f"在 {src_root} 下未找到任何 bundle config，请检查原始资源路径"))
            return
        self.log(f"找到 {len(configs)} 个 bundle config")
        entries_map = {}
        for cfg in configs:
            for e in find_spine_entries(cfg):
                key = e["base_path"]
                # 去重：不同 bundle 同名资源优先保留 atlas+png 更完整的记录
                old = entries_map.get(key)
                score = sum(1 for k in ("atlas", "png", "texture") if e.get(k))
                old_score = sum(1 for k in ("atlas", "png", "texture") if old and old.get(k))
                if old is None or score > old_score:
                    entries_map[key] = e
        entries = list(entries_map.values())
        if not entries:
            self.q.put(("done", False, "未发现任何 spine 资源"))
            return
        self.log(f"发现 {len(entries)} 个去重后的 spine 资源")

        # CDN 自动识别 + 多候选探测自检（列入自检流程，不需用户填写）
        self.log("自动识别 CDN …")
        candidates = derive_cdn_candidates(src_root, self.log)
        self.cdn, err = probe_cdn(candidates, entries, self.log)
        if not self.cdn:
            self.q.put(("done", False,
                        f"CDN 自检未通过（{err}）。\n候选：{'、'.join(candidates)}\n"
                        "可能原因：资源包与这些 CDN 均不匹配、网络不通或服务器已下线。"))
            return
        self.log(f"✓ CDN 自检通过: {self.cdn}")
        self.progress(0, len(entries), "扫描完成")

        # ---------- 阶段2：下载 spine 导出文件 + 切图 ----------
        self.phase("阶段2/5 下载 spine 资源并切图")
        ok2, fail2 = 0, []
        skipped = 0
        for i, e in enumerate(entries, 1):
            if self.cancelled():
                self.q.put(("done", False, "用户取消"))
                return
            name = e["base_path"].split("/")[-1]
            out_dir = self.out_path / f"{name}_v4"
            if is_folder_complete(out_dir, name):
                skipped += 1
                ok2 += 1
                self.progress(i, len(entries), f"{name}（已完整，跳过）")
                continue
            self.progress(i - 1, len(entries), name)
            if process_one(e, self.out_path, src_root, self.cdn, converter_exe, self.log):
                ok2 += 1
            else:
                fail2.append(name)
                self.log(f"  ✗ [{i}/{len(entries)}] {e['bundle']}/{e['base_path']}")
            self.progress(i, len(entries), name)
        self.log(f"阶段2完成: 成功 {ok2}（含跳过 {skipped}），失败 {len(fail2)}")
        if fail2:
            self._write_fail_list("_失败清单_下载切图.txt", fail2)

        # ---------- 阶段3：生成 .spine 工程 ----------
        self.phase("阶段3/5 生成 .spine 工程文件")
        tasks = []
        for d in sorted(self.out_path.iterdir()):
            if not (d.is_dir() and d.name.endswith("_v4")):
                continue
            name = d.name[:-3]
            j, o = d / f"{name}.json", d / f"{name}.spine"
            if not j.exists():
                continue
            if o.exists():
                continue
            tasks.append((name, j, o))
        self.log(f"待生成 .spine: {len(tasks)} 个（并发 {SPINE_WORKERS}）")
        ok3, fail3 = 0, []
        if tasks:
            with ThreadPoolExecutor(max_workers=SPINE_WORKERS) as ex:
                futs = {ex.submit(make_spine_one, t[0], t[1], t[2], shell_bytes,
                                  self.spine_cli): t for t in tasks}
                done = 0
                for fu in as_completed(futs):
                    if self.cancelled():
                        self.q.put(("done", False, "用户取消"))
                        return
                    name, status, detail = fu.result()
                    done += 1
                    if status == "OK":
                        ok3 += 1
                    else:
                        fail3.append((name, status, detail))
                        self.log(f"  ✗ {name} {status} {detail}")
                        o = self.out_path / f"{name}_v4" / f"{name}.spine"
                        if o.exists():
                            o.unlink()
                    self.progress(done, len(tasks), name)
        self.log(f"阶段3完成: 成功 {ok3}，失败 {len(fail3)}")
        if fail3:
            self._write_fail_list("_失败清单_生成spine.txt",
                                  [f"{n}\t{s}\t{d}" for n, s, d in fail3])

        # ---------- 阶段4：双阶段自检（各 5 轮，全过才算通过）----------
        self.phase(f"阶段4/5 自检（每个文件连续 {SELF_CHECK_ROUNDS} 轮全部通过才算通过）")

        # 4a 切图自检
        v4_dirs = [d for d in sorted(self.out_path.iterdir())
                   if d.is_dir() and d.name.endswith("_v4")]
        split_fail = {}
        total4a = len(v4_dirs) * SELF_CHECK_ROUNDS
        count = 0
        for rnd in range(1, SELF_CHECK_ROUNDS + 1):
            for d in v4_dirs:
                if self.cancelled():
                    self.q.put(("done", False, "用户取消"))
                    return
                name = d.name[:-3]
                ok, reason = check_split_once(d, name)
                count += 1
                self.progress(count, total4a, f"切图自检 第{rnd}轮 {name}")
                if not ok:
                    split_fail.setdefault(name, []).append(f"R{rnd}:{reason}")
            time.sleep(0.05)
        # 4b .spine 自检
        spine_files = []
        for d in v4_dirs:
            name = d.name[:-3]
            sp = d / f"{name}.spine"
            if sp.exists():
                spine_files.append((name, sp))
        spine_fail = {}
        total4b = len(spine_files) * SELF_CHECK_ROUNDS
        count = 0
        for rnd in range(1, SELF_CHECK_ROUNDS + 1):
            for name, sp in spine_files:
                if self.cancelled():
                    self.q.put(("done", False, "用户取消"))
                    return
                ok, reason = check_spine_once(sp, name, self.spine_cli)
                count += 1
                self.progress(count, total4b, f".spine自检 第{rnd}轮 {name}")
                if not ok:
                    spine_fail.setdefault(name, []).append(f"R{rnd}:{reason}")

        # ---------- 汇总 ----------
        self.phase("流程汇总")
        if split_fail:
            self._write_fail_list("_自检失败_切图.txt",
                                  [f"{n}\t{'; '.join(rs)}" for n, rs in split_fail.items()])
            self.log(f"✗ 切图自检未通过 {len(split_fail)} 个（详见 _自检失败_切图.txt）")
        else:
            self.log(f"✓ 切图自检全部通过（{len(v4_dirs)} 个 × {SELF_CHECK_ROUNDS} 轮）")
        if spine_fail:
            self._write_fail_list("_自检失败_spine.txt",
                                  [f"{n}\t{'; '.join(rs)}" for n, rs in spine_fail.items()])
            self.log(f"✗ .spine 自检未通过 {len(spine_fail)} 个（详见 _自检失败_spine.txt）")
        else:
            self.log(f"✓ .spine 自检全部通过（{len(spine_files)} 个 × {SELF_CHECK_ROUNDS} 轮）")

        all_pass = not split_fail and not spine_fail
        summary = (f"资源 {len(entries)} | 下载切图 成功{ok2}/失败{len(fail2)} | "
                   f".spine 成功{ok3}/失败{len(fail3)} | "
                   f"自检{'全部通过' if all_pass else '存在未通过项，见失败清单'}")
        self.log(summary)
        self.q.put(("done", all_pass and not fail2 and not fail3, summary))

    def _write_fail_list(self, fname: str, lines):
        try:
            (self.out_path / fname).write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.log(f"  已写出: {fname}")
        except OSError as e:
            self.log(f"  ✗ 写失败清单出错: {e}")


# ============================================================
# GUI
# ============================================================
def build_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    root = tk.Tk()
    root.title(APP_TITLE)
    root.geometry("860x620")
    root.minsize(760, 560)

    q = queue.Queue()
    cancel_event = threading.Event()
    worker = {"thread": None}
    phase_ranges = {"阶段0": (0, 5), "阶段1": (5, 10), "阶段2": (10, 65),
                    "阶段3": (65, 87), "阶段4": (87, 100),
                    "前置": (0, 0), "流程汇总": (100, 100)}
    state = {"phase_lo": 0, "phase_hi": 100}

    # ---------- 输入区 ----------
    frm_in = ttk.LabelFrame(root, text="解包配置")
    frm_in.pack(fill="x", padx=10, pady=8)

    ttk.Label(frm_in, text="小程序名字 *").grid(row=0, column=0, sticky="w", padx=8, pady=6)
    ent_name = ttk.Entry(frm_in, width=30)
    ent_name.grid(row=0, column=1, sticky="w", padx=4, pady=6)
    ttk.Label(frm_in, text="（需在本机微信打开过该游戏；也可直接填 appid，如 wx…）", foreground="gray").grid(
        row=0, column=2, sticky="w")

    ttk.Label(frm_in, text="小程序原始资源保存路径 *").grid(row=1, column=0, sticky="w", padx=8, pady=6)
    ent_src = ttk.Entry(frm_in, width=62)
    ent_src.grid(row=1, column=1, columnspan=2, sticky="we", padx=4, pady=6)
    ttk.Button(frm_in, text="浏览…", width=8,
               command=lambda: _pick_dir(ent_src)).grid(row=1, column=3, padx=6)
    ttk.Label(frm_in, text="（程序会自动从本机微信存储中找到该小程序的资源并放到这里）",
              foreground="gray").grid(row=2, column=1, columnspan=2, sticky="w", padx=4)

    ttk.Label(frm_in, text="spine 资源保存路径 *").grid(row=3, column=0, sticky="w", padx=8, pady=6)
    ent_out = ttk.Entry(frm_in, width=62)
    ent_out.grid(row=3, column=1, columnspan=2, sticky="we", padx=4, pady=6)
    ttk.Button(frm_in, text="浏览…", width=8,
               command=lambda: _pick_dir(ent_out)).grid(row=3, column=3, padx=6)
    ttk.Label(frm_in, text="（下载的 spine 导出文件与生成的 .spine 工程都保存在这里）",
              foreground="gray").grid(row=4, column=1, columnspan=2, sticky="w", padx=4)

    ttk.Label(frm_in, text="（CDN 地址与 Spine CLI 路径由程序在解包过程中自动识别并自检，无需填写）",
              foreground="gray").grid(row=5, column=1, columnspan=2, sticky="w", padx=4)

    def _pick_dir(entry):
        p = filedialog.askdirectory()
        if p:
            entry.delete(0, "end")
            entry.insert(0, p)

    # ---------- 进度区 ----------
    frm_prog = ttk.LabelFrame(root, text="执行进度")
    frm_prog.pack(fill="x", padx=10, pady=4)
    lbl_phase = ttk.Label(frm_prog, text="待命", font=("Microsoft YaHei UI", 10, "bold"))
    lbl_phase.pack(anchor="w", padx=8, pady=(6, 0))
    pbar = ttk.Progressbar(frm_prog, length=100, mode="determinate")
    pbar.pack(fill="x", padx=8, pady=6)
    lbl_item = ttk.Label(frm_prog, text="", foreground="gray")
    lbl_item.pack(anchor="w", padx=8, pady=(0, 6))

    # ---------- 按钮区 ----------
    frm_btn = ttk.Frame(root)
    frm_btn.pack(fill="x", padx=10, pady=4)
    btn_run = ttk.Button(frm_btn, text="解包执行", width=16)
    btn_run.pack(side="left", padx=4)
    btn_cancel = ttk.Button(frm_btn, text="取消", width=10, state="disabled",
                            command=cancel_event.set)
    btn_cancel.pack(side="left", padx=4)
    btn_log = ttk.Button(frm_btn, text="打开日志目录", width=14,
                         command=lambda: _open_log_dir())
    btn_log.pack(side="left", padx=4)

    def _open_log_dir():
        out = ent_out.get().strip()
        d = Path(out) / "logs" if out else None
        if d and d.exists():
            os.startfile(str(d))
        else:
            messagebox.showinfo("提示", "日志目录尚未生成（执行解包后自动创建）")

    # ---------- 日志区 ----------
    frm_log = ttk.LabelFrame(root, text="运行日志（同时写入日志文件）")
    frm_log.pack(fill="both", expand=True, padx=10, pady=4)
    txt_log = tk.Text(frm_log, wrap="none", state="disabled",
                      font=("Consolas", 9))
    sb = ttk.Scrollbar(frm_log, orient="vertical", command=txt_log.yview)
    txt_log.configure(yscrollcommand=sb.set)
    txt_log.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")

    def append_log(line: str):
        txt_log.configure(state="normal")
        txt_log.insert("end", line + "\n")
        txt_log.see("end")
        txt_log.configure(state="disabled")

    # ---------- 执行 ----------
    def start_run():
        name = ent_name.get().strip()
        src = ent_src.get().strip()
        out = ent_out.get().strip()
        if not name or not src or not out:
            messagebox.showwarning("缺少输入", "请填写：小程序名字、原始资源路径、spine 资源保存路径")
            return
        cancel_event.clear()
        btn_run.configure(state="disabled")
        btn_cancel.configure(state="normal")
        runner = PipelineRunner(name, src, out, q, cancel_event)
        t = threading.Thread(target=runner.run, daemon=True)
        worker["thread"] = t
        t.start()

    btn_run.configure(command=start_run)

    # ---------- 小程序候选选择对话框（按名字匹配失败时弹出）----------
    def show_app_picker(apps, resp_q):
        dlg = tk.Toplevel(root)
        dlg.title("选择目标小程序")
        dlg.geometry("640x420")
        dlg.transient(root)
        dlg.grab_set()
        ttk.Label(dlg, text=f"未能按名字自动匹配，请在下面选择「{ent_name.get().strip()}」对应的小程序：",
                  wraplength=600).pack(anchor="w", padx=10, pady=8)
        sel = tk.StringVar(value="")
        imgs = []  # 防 GC
        frm_list = ttk.Frame(dlg)
        frm_list.pack(fill="both", expand=True, padx=10)
        canvas = tk.Canvas(frm_list, highlightthickness=0)
        sb = ttk.Scrollbar(frm_list, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for a in apps:
            row = ttk.Frame(inner)
            row.pack(fill="x", pady=4, anchor="w")
            rb = ttk.Radiobutton(row, variable=sel, value=a["appid"])
            rb.pack(side="left", padx=(2, 6))
            if a.get("icon"):
                try:
                    img = tk.PhotoImage(file=a["icon"])
                    factor = max(1, max(img.width(), img.height()) // 48)
                    if factor > 1:
                        img = img.subsample(factor, factor)
                    imgs.append(img)
                    ttk.Label(row, image=img).pack(side="left", padx=(0, 8))
                except Exception:
                    pass
            txt = f"{a['appid']}\n缓存目录: {', '.join(a['bundles'])}"
            ttk.Label(row, text=txt, justify="left").pack(side="left")

        def on_ok():
            if not sel.get():
                messagebox.showwarning("未选择", "请选择一个小程序", parent=dlg)
                return
            resp_q.put(sel.get())
            dlg.destroy()

        def on_close():
            resp_q.put(None)
            dlg.destroy()

        frm_btns = ttk.Frame(dlg)
        frm_btns.pack(fill="x", pady=10)
        ttk.Button(frm_btns, text="确定", command=on_ok).pack(side="left", padx=10)
        ttk.Button(frm_btns, text="取消", command=on_close).pack(side="left", padx=4)
        dlg.protocol("WM_DELETE_WINDOW", on_close)
        root.wait_window(dlg)

    # ---------- 队列轮询 ----------
    def poll():
        try:
            while True:
                item = q.get_nowait()
                kind = item[0]
                if kind == "log":
                    append_log(item[1])
                elif kind == "phase":
                    lbl_phase.configure(text=item[1])
                    for key, (lo, hi) in phase_ranges.items():
                        if item[1].startswith(key):
                            state["phase_lo"], state["phase_hi"] = lo, hi
                            break
                elif kind == "progress":
                    _, done, total, cur = item
                    frac = (done / total) if total else 0
                    lo, hi = state["phase_lo"], state["phase_hi"]
                    pbar["value"] = lo + (hi - lo) * frac
                    lbl_item.configure(text=f"{done}/{total}  {cur}")
                elif kind == "pick_app":
                    _, apps, resp_q = item
                    show_app_picker(apps, resp_q)
                elif kind == "done":
                    _, ok, summary = item
                    btn_run.configure(state="normal")
                    btn_cancel.configure(state="disabled")
                    pbar["value"] = 100 if ok else pbar["value"]
                    lbl_phase.configure(text="完成" if ok else "未完全通过")
                    if ok:
                        messagebox.showinfo("完成", f"解包流程全部通过！\n\n{summary}")
                    else:
                        messagebox.showwarning("流程结束（存在问题）",
                                               f"{summary}\n\n详情请查看输出目录 logs 下的日志文件")
        except queue.Empty:
            pass
        root.after(100, poll)

    root.after(100, poll)
    return root


# ============================================================
# 无 GUI 自测（打包验证用）
# ============================================================
def _selftest_report_path() -> Path:
    """决定自测报告落盘位置：--out 指定路径 > exe/脚本所在目录。"""
    for i, a in enumerate(sys.argv):
        if a == "--out" and i + 1 < len(sys.argv):
            return Path(sys.argv[i + 1])
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
    else:
        base = Path(__file__).parent
    return base / "_selftest_report.txt"


def selftest() -> int:
    """无 GUI 冒烟自测。--noconsole 打包后 stdout 为 None，
    因此结果除 print 外还会落盘到 _selftest_report.txt，避免"空输出"误判。"""
    lines: list[str] = []

    def emit(msg: str = "") -> None:
        lines.append(msg)
        try:
            print(msg)
        except Exception:
            pass

    def child(msg: str) -> None:
        emit("  " + str(msg))

    rc = 1
    try:
        emit("[selftest] frozen = %s" % getattr(sys, "frozen", False))
        emit("[selftest] exe = %s" % (sys.executable if getattr(sys, "frozen", False)
                                     else __file__))
        emit("[selftest] Pillow: %s" % ("OK" if HAS_PIL else "MISSING"))
        conv = resource_path("SpineSkeletonDataConverter.exe")
        shell = resource_path("_shell.spine")
        emit("[selftest] converter: %s exists = %s" % (conv, Path(conv).exists()))
        emit("[selftest] shell: %s exists = %s" % (shell, Path(shell).exists()))
        # atlas 3->4 逻辑自测
        sample = ("a.png\nsize: 64, 64\nformat: RGBA8888\nfilter: Linear,Linear\nrepeat: none\n"
                  "spr1\n  rotate: false\n  xy: 0, 0\n  size: 32, 32\n  orig: 32, 32\n"
                  "  offset: 0, 0\n  index: -1\n")
        header, sprites = parse_3x_atlas(sample)
        ok_atlas = len(sprites) == 1 and sprites[0][0] == "spr1"
        emit("[selftest] atlas parse: %s" % ("OK" if ok_atlas else "FAIL"))
        # uuid 解码自测
        u = decode_uuid("1234567890abcdefghijkl")
        emit("[selftest] uuid decode len: %s" % len(u))
        # CDN 正则自测
        m = _NATIVE_URL_RE.match(
            "https://dawang-dev.szsyls.cn/gyzzbeta/wxonline/remote/exresdir/native/00/00160560-2541-4be9-8044-aaf8bac85480.18f9a.bin")
        ok_cdn_re = bool(m) and m.group(1) == FALLBACK_CDN and m.group(2) == "exresdir"
        emit("[selftest] cdn regex: %s" % ("OK" if ok_cdn_re else "FAIL"))
        # Spine CLI 自动探测 + 自检
        cli = find_spine_cli(shell, child)
        emit("[selftest] Spine CLI auto-detect: %s" % (cli or "NOT FOUND"))
        # 阶段0：微信存储定位自测
        bases = find_wechat_applet_bases(child)
        apps = list_game_apps(bases) if bases else []
        emit("[selftest] wechat apps with gamecaches: %s %s"
             % (len(apps), [a["appid"] for a in apps][:6]))
        ok_name = True
        if apps:
            hit = match_app_by_name(apps, "大王请上阵", child)
            ok_name = (hit == "wx10fdc3aa2ebc5279")
            emit("[selftest] name->appid (大王请上阵): %s %s"
                 % (hit, "OK" if ok_name else "FAIL"))
        all_ok = (HAS_PIL and Path(conv).exists() and Path(shell).exists()
                  and ok_atlas and ok_cdn_re and bool(cli) and bool(apps) and ok_name)
        emit("[selftest] RESULT: %s" % ("PASS" if all_ok else "FAIL"))
        rc = 0 if all_ok else 1
    except Exception:
        emit("[selftest] EXCEPTION:\n" + traceback.format_exc())
        rc = 2
    # 落盘
    try:
        rp = _selftest_report_path()
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass
    return rc


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    app = build_gui()
    app.mainloop()
