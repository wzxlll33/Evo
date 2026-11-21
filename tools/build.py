"""打包成 Windows 程序：python tools/build.py  →  dist/Evo/Evo.exe

1. 生成程序图标 build/icon/evo.ico（用 assets/icon/ 里的图标，裁掉四周透明空白；没有就用 icons.py 里画的盾牌）
2. 准备微软的 WebView2 安装程序（webview2.py 用它，电脑上没有 WebView2 时问用户要不要装）：
   build/webview2 里没有就从微软下载，每次都核对是微软签名的
3. 用 PyInstaller 按 evo.spec 打包（文件夹模式：一个很小的 Evo.exe + _internal 文件夹）
4. 放入许可证：Evo 自己的 AGPL-3.0 许可证；pystray 的 LGPL 许可证（以及它引用的 GPL 全文）
5. 测试版（版本号带 b，如 0.7.0b）放进录像用的精简版 ffmpeg（WITH_FFMPEG；先 python tools/build_ffmpeg.py 编好，
   在 dist/ffmpeg）：Evo\\ffmpeg\\ 里是 ffmpeg.exe、它的许可证、BUILD.txt（源码地址、怎么编的）。正式版不带：
   设置页找不到 ffmpeg 就不显示"录像"一栏（2026-11-20 用户定的：录像先作为实验功能只发测试版，见 docs/录像.md）
6. 打印打包结果的大小

需要先安装 PyInstaller（只在开发时用，不会装进程序里）：python -m pip install pyinstaller
"""

import importlib.metadata
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import code_path  # noqa: F401  先把 code/ 加进搜索路径，下面才能 import 程序代码（见 code_path.py）
import update_check
from storage import APP_VERSION
from webview2 import SETUP as WEBVIEW2_SETUP  # 用源码运行时在 build/webview2 里，evo.spec 从这里打包

ROOT = Path(__file__).resolve().parent.parent  # 项目文件夹（本文件在 tools/ 里）
ICON = ROOT / "build" / "icon" / "evo.ico"
DIST = ROOT / "dist" / "Evo"
ICON_SIZES = [(s, s) for s in (16, 24, 32, 48, 64, 128, 256)]
# 录像用的 ffmpeg 放进哪些版本："test" 只有测试版（版本号带 b）；"all" 每个版本都放（录像正式发布时改）；"none" 都不放
WITH_FFMPEG = "test"
FFMPEG_BUILD = ROOT / "dist" / "ffmpeg"  # tools/build_ffmpeg.py 编好的
FFMPEG_NOTE = """
- ffmpeg\\ffmpeg.exe（录像用，只在测试版里）：FFmpeg（https://ffmpeg.org），GNU LGPL 2.1 或更新版本，
  按 LGPL 的要求单独一个程序、没有改过源码；是 Evo 的 tools/build_ffmpeg.py 编的精简版，源码地址和编译参数见
  ffmpeg\\BUILD.txt，它和静态链进去的库（libvpl 等）的许可证见 ffmpeg\\licenses
"""
# 微软的 WebView2 常青版引导程序（Evergreen Bootstrapper），微软允许随软件分发
WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"

LICENSE_NOTE = """Evo 自己的代码和提示音使用 GNU AGPL-3.0 许可证，见上一层的 LICENSE.txt。
Evo 的源代码：https://github.com/Evo-Apex/Evo

Evo 使用了以下第三方库，它们各自的许可证随库一起放在 _internal 文件夹里（*.dist-info）：

- pystray（托盘图标）：GNU LGPL v3，许可证见本文件夹的 pystray-COPYING.LGPL 和 pystray-COPYING。
  按 LGPL 的要求，pystray 以 Python 源文件的形式放在 _internal/pystray 文件夹里，
  你可以把它换成自己修改过的版本；pystray 的源代码：https://github.com/moses-palmer/pystray
- 其他主要依赖：RapidOCR（Apache 2.0）、ONNX Runtime（MIT）、OpenCV（Apache 2.0）、NumPy（BSD）、
  Flask（BSD）、Pillow（MIT-CMU）、dxcam（MIT）、mss（MIT，dxcam 用不了时截屏）、PP-OCR 模型（Apache 2.0）
- 面板字体 Chakra Petch：SIL Open Font License 1.1，见 _internal/panel/static/fonts/OFL.txt
- 面板里传奇名字前的小头像：来自 Apex Legends Wiki（https://apexlegends.wiki.gg/），不适用 AGPL-3.0，
  每个文件的许可不一样，见 _internal/panel/static/legends/LICENSE.txt
- _internal/webview2/MicrosoftEdgeWebview2Setup.exe：微软的 Microsoft Edge WebView2 安装程序，按微软的许可随 Evo 分发。
  只在电脑上没有 WebView2、你同意安装时才运行
"""


def make_icon():
    from icons import base_icon  # 和托盘图标同一个来源：assets/icon/ 里的图标（裁掉四周空白），没有就用盾牌

    img, source = base_icon(256)
    print(f"图标：{source}")
    ICON.parent.mkdir(parents=True, exist_ok=True)
    img.save(ICON, sizes=ICON_SIZES)


def get_webview2_setup():
    if not WEBVIEW2_SETUP.exists():
        print(f"下载 WebView2 安装程序：{WEBVIEW2_URL}")
        WEBVIEW2_SETUP.parent.mkdir(parents=True, exist_ok=True)
        part = WEBVIEW2_SETUP.with_suffix(".part")
        urllib.request.urlretrieve(WEBVIEW2_URL, part)
        part.replace(WEBVIEW2_SETUP)
    # 核对数字签名：必须有效、签名的是微软
    check = ("$s = Get-AuthenticodeSignature -LiteralPath $env:EVO_SIGNED_FILE; "
             "Write-Output $s.Status; Write-Output $s.SignerCertificate.Subject")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", check], capture_output=True, text=True,
                         env={**os.environ, "EVO_SIGNED_FILE": str(WEBVIEW2_SETUP)}, check=True).stdout.splitlines()
    status, subject = (out + ["", ""])[:2]
    if status.strip() != "Valid" or "O=Microsoft Corporation" not in subject:
        raise SystemExit(f"WebView2 安装程序的签名不对（{status.strip()}，{subject.strip()}），删掉 {WEBVIEW2_SETUP} 重新下载")
    print(f"WebView2 安装程序：{WEBVIEW2_SETUP.stat().st_size / 1024 ** 2:.1f} MB，微软签名有效")


def add_licenses():
    shutil.copy2(ROOT / "LICENSE", DIST / "LICENSE.txt")
    folder = DIST / "licenses"
    folder.mkdir(exist_ok=True)
    for f in importlib.metadata.distribution("pystray").files:
        if f.name.upper().startswith("COPYING"):
            shutil.copy2(f.locate(), folder / f"pystray-{f.name}")
    (folder / "README.txt").write_text(LICENSE_NOTE, encoding="utf-8")


def with_ffmpeg():
    return WITH_FFMPEG == "all" or (WITH_FFMPEG == "test" and update_check.is_test_version(APP_VERSION))


def add_ffmpeg():
    """测试版：放进录像用的精简版 ffmpeg（和它的许可证、BUILD.txt）。"""
    if not (FFMPEG_BUILD / "ffmpeg.exe").exists():
        raise SystemExit(f"{APP_VERSION} 要带录像用的 ffmpeg，但 {FFMPEG_BUILD} 里没有：先 python tools/build_ffmpeg.py")
    shutil.copytree(FFMPEG_BUILD, DIST / "ffmpeg")
    with open(DIST / "licenses" / "README.txt", "a", encoding="utf-8") as f:
        f.write(FFMPEG_NOTE)
    size = (DIST / "ffmpeg" / "ffmpeg.exe").stat().st_size
    print(f"录像用的 ffmpeg：{size / 1024 ** 2:.1f} MB（WITH_FFMPEG = {WITH_FFMPEG!r}，版本 {APP_VERSION}）")

# 窗口用的是 pythonnet + WinForms（pywebview 的后端）。pythonnet 在 .NET Framework 下用
# Assembly.LoadFrom 加载 pythonnet/runtime/Python.Runtime.dll，而 .NET Framework 认为这类加载
# "来自网络位置"，默认拒绝（NotSupportedException 0x80131515），于是窗口后端起不来、
# Evo 只能退回浏览器打开面板。这个开关让它照常加载。
# 必须放在 Evo.exe 旁边（进程的 .config），程序内部改不了。
RUNTIME_CONFIG = """<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <runtime>
    <!-- 允许 pythonnet 从本地文件夹加载 Python.Runtime.dll（否则窗口后端初始化失败） -->
    <loadFromRemoteSources enabled="true" />
  </runtime>
</configuration>
"""


def add_runtime_config():
    path = DIST / "Evo.exe.config"
    path.write_text(RUNTIME_CONFIG, encoding="utf-8")
    print(f"运行时配置：{path}")


def main():
    make_icon()
    get_webview2_setup()
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "tools/evo.spec"], cwd=ROOT, check=True)
    add_licenses()
    if with_ffmpeg():
        add_ffmpeg()

    add_runtime_config()
    files = [p for p in DIST.rglob("*") if p.is_file()]
    size = sum(p.stat().st_size for p in files)
    exe = DIST / "Evo.exe"
    print(f"\n打包完成：{exe}（启动器 {exe.stat().st_size / 1024 ** 2:.1f} MB）")
    print(f"整个文件夹 {len(files)} 个文件，{size / 1024 ** 2:.0f} MB")


if __name__ == "__main__":
    main()
