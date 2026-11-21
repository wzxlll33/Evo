"""程序文件和用户数据放在哪里。所有脚本都从这里取路径，不依赖"当前在哪个文件夹里运行"。

- 程序文件（配置 config/、面板网页 panel/）：跟着程序走
  - 用源码运行：项目文件夹
  - 打包后（Evo.exe）：程序文件夹里的 _internal
- 用户数据（数据库 data/、截图 captures/、日志 logs/、设置 settings.json），按顺序（resolve_data_dir）：
  - 设置了环境变量 EVO_DATA_DIR：用它（测试时用，免得碰到真实数据）
  - 用源码运行：项目文件夹（开发时和以前一样）
    例外：用源码运行 evo_app.py、这台电脑上装过 Evo 时，用安装版的数据文件夹（见 source_run.py，靠 EVO_DATA_DIR）
  - 打包后：
    1. Evo.exe 旁边的 data_location.txt 里写的文件夹（install.py 安装时、设置页"更改位置"时写）
    2. "指路文件" %LOCALAPPDATA%\\Evo\\data_location.txt 里写的文件夹（要存在）：数据不在 C 盘默认位置时都写一份。
       玩家照使用说明"删掉旧程序文件夹、解压新的"换版本时，第 1 个会被一起删掉，靠它还能找到数据
    3. %LOCALAPPDATA%\\Evo 里有数据库：0.3.4 及以前的默认位置，先接着用，Evo 会自动搬到程序旁边（见 data_move.py）
    4. 程序旁边的 Evo Tracker Data（2026-10-20 用户决定的默认位置，如程序在 D:\\Evo，数据在 D:\\Evo Tracker Data）。
       程序在临时文件夹里（在压缩包里直接双击打开）或这里建不了文件夹（如 C:\\Program Files）、又确实是第一次运行：
       用 %LOCALAPPDATA%\\Evo
  - 上面这些位置只要"本来就有数据"（或玩家明确指定过）却写不进去，就抛 DataDirError：入口（evo_app.main）在打开数据库之前
    给出可见的提示并退出（见 require_data_dir）。绝不在别的地方退回新建一个空 evo.db——那会把玩家的战绩当成新玩家
- 截图 captures/ 一般在数据文件夹里；设置了环境变量 EVO_CAPTURES_DIR 时用它
  （用源码运行 evo_app.py 时设成项目的 captures/，见 source_run.py）
数据库里记的截图路径是相对于 DATA_DIR 的，整个数据文件夹搬家后照样能找到（不在数据文件夹里的截图记完整路径）。
"""

import os
import sys
import tempfile
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)  # 是不是打包后的 Evo.exe
STARTUP_WARNINGS = []  # 启动早期（日志还没准备好）遇到的非致命问题，setup_logging 时补写进日志
APP_DIR = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parent.parent  # 源码：本文件在 code/ 里，上一层是项目文件夹
EXE_DIR = Path(sys.executable).resolve().parent if FROZEN else APP_DIR  # Evo.exe 所在的文件夹
DATA_NAME = "Evo Tracker Data"  # 程序旁边的默认位置、设置页里自己选的位置，都叫这个名字（2026-10-20 用户决定）
POINTER_NAME = "data_location.txt"
LOCAL_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Evo"  # 0.3.4 及以前的默认位置；现在放"指路文件"


def read_pointer(path):
    """读一个 data_location.txt，返回里面写的文件夹；没有这个文件（或是空的）返回 None。"""
    try:
        text = Path(path).read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None
    return Path(text) if text else None


def has_data(folder):
    """这个文件夹里有没有 Evo 的数据库。"""
    return (Path(folder) / "data" / "evo.db").is_file()


def _warn(message):
    """启动早期没有日志可写：记住，setup_logging 时补写；同时打到 stderr（源码运行能看见）。"""
    STARTUP_WARNINGS.append(message)
    try:
        print(message, file=sys.stderr)
    except Exception:  # noqa: BLE001 没有 stderr 的打包环境
        pass


def _tempdir():
    """系统的临时文件夹；TEMP/TMP 被指到不存在或没权限的地方时返回 None，绝不让启动崩掉。"""
    try:
        return Path(tempfile.gettempdir())
    except OSError as e:
        _warn(f"拿不到临时目录（TEMP/TMP 可能指到了不存在或不能写的位置）：{e}")
        return None


def _in_temp(path):
    temp = _tempdir()
    if temp is None:
        return False
    try:
        Path(path).resolve().relative_to(temp.resolve())
        return True
    except (ValueError, OSError):
        return False


def writable(folder):
    """这个文件夹能不能真的写进去（建目录 + 写一个测试文件）。
    只看 is_dir 不够：受限用户、被改过权限的 AppData、只读介质里建目录能成功但写不了文件。"""
    folder = Path(folder)
    probe = folder / f".evo-write-test-{os.getpid()}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def default_data_dir(exe_dir=EXE_DIR):
    """程序旁边的 Evo Tracker Data（如 D:\\Evo → D:\\Evo Tracker Data）。
    程序在临时文件夹里（在压缩包里直接双击）、在磁盘根目录、或者那里写不进去：返回 None。"""
    exe_dir = Path(exe_dir)
    if exe_dir.parent == exe_dir or _in_temp(exe_dir):
        return None
    folder = exe_dir.parent / DATA_NAME
    if folder.is_dir():
        return folder
    try:
        folder.mkdir()
        return folder
    except OSError:
        return None


class DataDirError(RuntimeError):
    """数据文件夹用不了（写不进去）。Evo 不启动、不打开数据库，也不在别的地方偷偷新建一个空库。

    消息里带文件夹路径和怎么办，不带任何密钥、账号。打包版由 evo_app.main 弹窗显示，源码版打到终端。"""

    def __init__(self, folder, reason):
        self.folder = Path(folder)
        self.reason = reason
        super().__init__(
            f"Evo 的数据文件夹用不了：{self.folder}\n"
            f"原因：{reason}\n\n"
            "Evo 没有启动，也没有打开数据库。数据文件夹要能读写：数据库、截图、日志都放在里面；"
            "换到别的文件夹新建一个空数据库，会把你的战绩当成新玩家。\n\n"
            "怎么办：\n"
            "  1. 确认这个文件夹存在、当前用户能写（必要时用管理员身份运行一次，或者把 Evo 解压到自己的文件夹，如 D:\\Evo）；\n"
            "  2. 想换位置：在设置页的\"数据文件夹\"里改，或者把程序文件夹（或 %LOCALAPPDATA%\\Evo）里的"
            " data_location.txt 改成能写的文件夹；\n"
            "  3. 如果是环境变量 EVO_DATA_DIR 指定的，把它改成能写的位置，或者去掉这个变量。")


def resolve_data_dir(environ=None, frozen=FROZEN, exe_dir=EXE_DIR, local_dir=LOCAL_DIR, app_dir=APP_DIR,
                     probe=None):
    """数据文件夹在哪里，返回 (文件夹, 来源)。来源："env" 环境变量 / "project" 用源码运行 / "program" 程序旁边的
    data_location.txt / "pointer" 指路文件 / "legacy" C 盘旧的默认位置（有数据，等着搬）/ "default" 程序旁边的
    Evo Tracker Data / "local" 程序旁边用不了（第一次运行），用 %LOCALAPPDATA%\\Evo。

    写不进去的时候抛 DataDirError，而不是悄悄换到别的位置：只要这个位置本来就有数据、或者是玩家明确指定的
    （环境变量、data_location.txt），写不进去就必须让玩家看见（入口在打开数据库之前拦截）。
    只有"确实没有数据、也没有指定过"的第一次运行，才会挑一个能写的默认位置。probe 是测试时替换 writable() 用的。"""
    probe = writable if probe is None else probe
    environ = os.environ if environ is None else environ
    explicit = environ.get("EVO_DATA_DIR")
    if explicit:
        folder = Path(explicit).resolve()
        if not probe(folder):
            raise DataDirError(folder, "环境变量 EVO_DATA_DIR 指定的文件夹写不进去")
        return folder, "env"
    if not frozen:
        folder = Path(app_dir)
        if not probe(folder):
            raise DataDirError(folder, "用源码运行，项目文件夹写不进去")
        return folder, "project"
    found = read_pointer(Path(exe_dir) / POINTER_NAME)
    if found is not None:
        if not probe(found):
            raise DataDirError(found, "程序文件夹里的 data_location.txt 记的数据文件夹写不进去")
        return found, "program"
    found = read_pointer(Path(local_dir) / POINTER_NAME)
    if found is not None and found.is_dir():  # 指的文件夹不在了：当作没有（下面接着找有数据的旧位置）
        if not probe(found):
            raise DataDirError(found, "%LOCALAPPDATA%\\Evo 里指路文件记的数据文件夹写不进去")
        return found, "pointer"
    if has_data(local_dir):
        if not probe(local_dir):
            raise DataDirError(local_dir, "0.3.4 及以前的数据文件夹里有数据库，但现在写不进去")
        return Path(local_dir), "legacy"
    folder = default_data_dir(exe_dir)
    if folder is not None:
        if probe(folder):
            return folder, "default"
        if has_data(folder):
            raise DataDirError(folder, "程序旁边的 Evo Tracker Data 里有数据库，但现在写不进去")
    # 上面都不行：多半是 TEMP 环境变量被指到了程序文件夹（于是 default_data_dir 以为"在压缩包里运行"）。
    # 第一次运行：只要程序旁边的 Evo Tracker Data 还写得进去，就还是用它，别把数据放进临时文件夹。
    sibling = Path(exe_dir).parent / DATA_NAME
    if Path(exe_dir).is_dir() and not _in_temp(sibling) and probe(sibling):
        return sibling, "default"
    if probe(local_dir):
        return Path(local_dir), "local"
    # 哪儿都写不进去：明确失败（不拿临时文件夹或用户主文件夹兜底，那等于把数据换个地方偷偷新建）
    raise DataDirError(local_dir, "程序旁边和 %LOCALAPPDATA%\\Evo 都写不进去")


DATA_ERROR = None  # 数据文件夹用不了的原因（DataDirError）；没问题是 None
try:
    DATA_DIR, DATA_SOURCE = resolve_data_dir()
except DataDirError as e:
    # import paths 不能抛（很多模块在导入时就取 SETTINGS_PATH、CROPS_DIR 等）；由入口调 require_data_dir() 拦住
    DATA_DIR, DATA_SOURCE, DATA_ERROR = e.folder, "error", e
    _warn(str(e))

CONFIG_DIR = APP_DIR / "config"
PANEL_DIR = APP_DIR / "panel"
ASSETS_DIR = APP_DIR / "assets"  # 图标等
DB_DIR = DATA_DIR / "data"
DB_PATH = DB_DIR / "evo.db"
CAPTURES_DIR = (Path(os.environ["EVO_CAPTURES_DIR"]).resolve() if os.environ.get("EVO_CAPTURES_DIR")
                else DATA_DIR / "captures")
LOG_DIR = DATA_DIR / "logs"  # 托盘程序的运行记录（没有终端窗口，出了问题看这里）


def require_data_dir():
    """入口在打开数据库之前调这个：数据文件夹不能用就抛 DataDirError，让玩家看见提示后退出。"""
    if DATA_ERROR is not None:
        raise DATA_ERROR
    return DATA_DIR


def data_relative(path):
    """截图路径存进数据库前：在数据文件夹里的，改成相对路径（如 captures\\live\\...\\01.png）。"""
    path = Path(path)
    try:
        return str(path.resolve().relative_to(DATA_DIR))
    except ValueError:
        return str(path)


def data_absolute(path):
    """从数据库读出的截图路径：相对路径按数据文件夹找。"""
    path = Path(path)
    return path if path.is_absolute() else DATA_DIR / path
