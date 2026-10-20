# -*- mode: python ; coding: utf-8 -*-
import glob
import os

# 内嵌 VC++ 运行时：SpineSkeletonDataConverter.exe 依赖 msvcp140 系列，
# 目标机若未安装 VC++ 可再发行组件会导致转换失败。
_vcrun = [
    (p, '.') for p in sorted(glob.glob(os.path.join(SPECPATH, 'vcrun', '*.dll')))
]
# vcruntime140*.dll 由 PyInstaller 自动从 Python 目录收集，避免重复打包冲突
_vcrun = [(p, d) for (p, d) in _vcrun
          if not os.path.basename(p).lower().startswith('vcruntime140')]

a = Analysis(
    ['spine_tool_gui.py'],
    pathex=[],
    binaries=[('SpineSkeletonDataConverter.exe', '.')] + _vcrun,
    datas=[('_shell.spine', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='小程序Spine解包工具',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
