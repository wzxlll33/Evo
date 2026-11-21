"""运行全部测试：python tests/run_all.py（约 15 分钟）；改了模型时只跑用到模型的几组：python tests/run_all.py --model

什么时候跑全部、什么时候跑 --model、什么时候只跑相关的一组（python tests/test_xxx.py）、什么时候不用跑：见 docs/测试SOP.md。
全部 ✅ 才说明没改坏。结果表里每一组后面写着用了几秒。
--model（2026-11-21 用户要的："只是改了录像，为什么还要测直播"）：代码地图（tools/code_map.py 的 SECTIONS）里"模型""引擎""录像"
几节的程序算模型。跑两种组：① 用 fake_game 喂截图、整局重放的组（FAKE_GAME_MODEL 里那几个；它们把整个模型从头跑一遍），
② 测试文件里直接 import 了这次改到的模型文件的组（git 里还没提交的改动，含新文件；改了 config/ 当作模型文件全改了；
读不到 git 也当作全改了）。新加的测试不用登记，自动按 import 判断。

测试用的截图不提交到仓库（太大，而且有其他玩家的名字和 ID），只在开发者电脑上项目文件夹的 captures/ 里；
找不到截图的测试会显示"跳过"。测试文件只 import 项目代码，项目代码不 import 测试，所以测试不会被打进安装包。
"""

import ast
import subprocess
import sys
import time
from pathlib import Path

import fake_game  # noqa: F401  要在项目代码之前导入（设置临时数据文件夹）
import test_accounts
import test_autostart
import test_capture
import test_code_map
import test_aspect
import test_bili_login
import test_hls_relay
import test_danmaku
import test_follow_alerts
import test_douyin_chat
import test_data_move
import test_tester
import test_eliminated
import test_esports
import test_esports_page
import test_esports_watch
import test_follow
import test_english
import test_game_lang
import test_global_stats
import test_in_match
import test_legend_icons
import test_legends
import test_light
import test_map_rotation
import test_mirrorchyan
import test_net_route
import test_notice
import test_player_name
import test_radar
import test_ranks
import test_replay
import test_routes
import test_route_planner
import test_screenshots
import test_season31
import test_season_import
import test_season_ranges
import test_season_stats
import test_seasons_page
import test_share
import test_side
import test_simplified_pubs
import test_sounds
import test_source_run
import test_stats_page
import test_summary_page
import test_teammates
import test_team_publish
import test_telemetry
import test_testers_1104
import test_traditional
import test_recorder
import test_recordings_page
import test_updater
import test_watch_play
import test_usage
import test_weapons
import test_webview2
import test_settings_webview2

TESTS = {"总结页停留": test_summary_page, "轻量（按需加载模型）": test_light, "整晚重放": test_replay,
         "传奇识别": test_legends, "玩家名（区分账号）": test_player_name, "多账号（对照表和弹窗）": test_accounts,
         "队友（读卡片、队友表、战绩页）": test_teammates, "截图留不留": test_screenshots, "段位": test_ranks,
         "源码运行（战绩记进安装版）": test_source_run, "淘汰画面（名次入库、和总结页/经验值页核对）": test_eliminated,
         "0.3.0 新流程（对局中、冠军、大厅校准、各来源优先级）": test_in_match,
         "一键更新（下载、核对、安装、恢复、面板）": test_updater,
         "录像的录制核心（录成 MP4、断了重开、空档保留、声音对齐、拼回没拼完的、ffmpeg 跟着退；没有 ffmpeg 就只跑一部分）": test_recorder,
         "录像页（导航什么时候有、列表、播放页的时间轴和事件、拖动、删除、战绩页的看录像按钮）": test_recordings_page,
         "国内渠道 Mirror酱（问版本、检查更新、一键更新、增量包、设置页、发版的文件清单）": test_mirrorchyan,
         "WebView2 检查（没有时问要不要装、不装用浏览器、不用 IE 内核、去掉 DLL 的下载标记）": test_webview2,
         "设置页真实点击（WebView2 DOM：外链走 open_external、派圈助手弹窗、支持我；没有 WebView2 就跳过）":
             test_settings_webview2,
         "游戏画面比例（16:10、4:3：换算、自动检测、设置页、整局重放）": test_aspect,
         "第 31 赛季的新界面（简体、16:10：大厅、经验值页改写成'RP'，一局排位整段重放）": test_season31,
         "游戏语言（规则按语言分开、认出游戏语言、设置页选游戏语言、匹配局不补段位）": test_game_lang,
         "英文游戏画面（排位、匹配两局整段重放）": test_english,
         "繁体中文游戏画面（匹配两局、排位一局整段重放）": test_traditional,
         "简体中文的匹配局（'三人赛'横幅、'未上榜'大厅，一局整段重放）": test_simplified_pubs,
         "数据文件夹（放在哪里、搬家、指路文件、老玩家自动搬）": test_data_move,
         "传奇头像（图标、许可文件、战绩页和总览页）": test_legend_icons,
         "开机自动启动（启动项、任务管理器里关掉、换了位置、被拦住、面板）": test_autostart,
         "提示音（声音文件、开关、什么时候响、记录程序、设置页）": test_sounds,
         "分享战绩（三种卡片、不写队友名字、对话框、保存图片）": test_share,
         "数据页（常一起玩的队友、传奇表现）": test_stats_page,
         "数据页\"全体玩家\"（开了匿名统计才能看、下载汇总、和自己比、筛选、连不上）": test_global_stats,
         "六维图（和同分段的玩家比、没开匿名统计时锁住、后台下载）": test_radar,
         "行进路线（地图配准、压缩、状态时间点、数据库和交互页）": test_routes,
         "路线赛后避障（掩码、A*、不确定断段）": test_route_planner,
         "总览页\"关注我\"（B 站、小黑盒、Evo 官网）、右上角派圈助手、设置页支持我和鸣谢卡片": test_follow,
         "总览页的地图轮换（下载、中文名、倒计时、过了点、连不上、设置页的开关）": test_map_rotation,
         "开发者公告（和检查新版本共用开关、读公告、显示规则、托盘提醒、提示条）": test_notice,
         "赛事数据（赛事文件的格式和下载、查开播状态、抖音签名、发赛事数据的脚本）": test_esports,
         "协作网页生成的赛事文件和 tools/esports.py 的一模一样（要 Node.js，没有就跳过）": test_team_publish,
         "赛事页（导航、三块、没读到、几位选手在播）": test_esports_page,
         "看直播页（页面、名单、给脚本的数据、开播状态接口、Apex 接口）": test_esports_watch,
         "在 Evo 窗口里播斗鱼（FLV 拆标签和接续、斗鱼取地址、面板的两个接口）": test_watch_play,
         "B站扫码登录和 B站原画（加密保存、二维码、登录、取地址、面板的登录接口）": test_bili_login,
         "HLS 中转（看直播页播 B站：播放列表和 TS 接成一条流）": test_hls_relay,
         "弹幕（斗鱼、B站：要连哪里、面板的接口、页面上的开关）": test_danmaku,
         "抖音的弹幕（签名、protobuf、WebSocket、转给页面）": test_douyin_chat,
         "电竞页的关注和开播通知（谁刚开播、名单、接口、页面、托盘里的线程）": test_follow_alerts,
         "最常用武器（认武器、计时、记进数据库、数据页）": test_weapons,
         "匿名统计（同意了才发、只发说好的几项、日活、重发改过的局、Evo 的占用、连不上、面板）": test_telemetry,
         "Evo 占用（读进程、现在的、对局中最近 10 局、侧边栏）": test_usage,
         "侧边栏（导航、展开 / 收起、主题、切换账号、内容区按自己的宽度排）": test_side,
         "测试工具（截屏、找 Evo、诊断信息、打包、看压缩包）": test_tester,
         "截屏（dxcam 建不起来时：双显卡的笔记本设成节能、改用 mss）": test_capture,
         "按赛季看（本赛季 / 上赛季：总览页、数据页、战绩页）": test_season_ranges,
         "游戏里的数据页（认出、读两栏、核对，录入历史赛季数据用）": test_season_stats,
         "录入历史赛季数据（新表、录入模式、记录程序读数据页）": test_season_import,
         "\"赛季\"页面（录入按钮、待核对、保存、历史赛季表、设置页那一行）": test_seasons_page,
         "代码地图（docs/代码地图.md 是最新的、每个文件都分了组）": test_code_map,
         "联网出错的原因、国内备用线路的入口（GitHub 上没有备用线路时照旧；测试地址不走）": test_net_route,
         "测试员 11-04 的截图（第 31 赛季 16:9、4:3：新地图、大厅分数、队友名字、经验值页段位）": test_testers_1104}

try:  # 云同步（微信小程序）的测试只在开发者电脑上，不上传 GitHub（2026-10-24 用户决定）：有就一起跑
    import test_cloud_sync

    TESTS["云同步（二维码、绑定、上传、重传、删除、连不上、手机上解绑、设置页）"] = test_cloud_sync
except ImportError:
    pass
try:  # 国内备用线路（2026-11-19）：和云同步一样只在开发者电脑上
    import test_cloud_relay

    TESTS["国内备用线路（经派圈助手的云环境取公开文件、记住连不上、两边都不行时说两边的原因）"] = test_cloud_relay
except ImportError:
    pass


ROOT = Path(__file__).resolve().parent.parent
MODEL_SECTIONS = ("模型", "引擎", "录像")  # 代码地图里这几节的程序算"模型"
FAKE_GAME_MODEL = {"run_collect", "FakeCamera", "FakeClock", "shot", "load", "SHOTS", "screen_ready", "MissingShots",
                   "BLACK"}  # fake_game 里喂截图、整局重放用的（ROOT、CODE、_TEMP、report 这些只是路径和打分，不算）


def model_modules():
    """代码地图（tools/code_map.py 的 SECTIONS，只读文件、不导入）里"模型""引擎""录像"几节的程序 → 模块名。"""
    tree = ast.parse((ROOT / "tools" / "code_map.py").read_text(encoding="utf-8"))
    sections = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                    and any(getattr(t, "id", None) == "SECTIONS" for t in node.targets))
    names = set()
    for group, _, items in sections:
        if group in MODEL_SECTIONS:
            for item in items:
                path = item[0] if isinstance(item, tuple) else item
                if path.startswith("code/") and path.endswith(".py"):
                    names.add(Path(path).stem)
    return names


def changed_modules(model):
    """git 里还没提交的改动（含新文件）改到的模型文件 → 模块名。改了 config/、或者读不到 git：当作 model 全改了。"""
    try:
        out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all", "--", "code", "config"],
                             cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return set(model)
    if out.returncode != 0:
        return set(model)
    paths = [line[3:].strip().strip('"').split(" -> ")[-1] for line in out.stdout.splitlines() if line.strip()]
    if any(path.startswith("config/") for path in paths):
        return set(model)
    return {Path(path).stem for path in paths if path.startswith("code/") and path.endswith(".py")} & set(model)


def uses_model(test, modules):
    """这一组要跑吗：用了 fake_game 喂截图、整局重放的那几个（FAKE_GAME_MODEL），或者直接 import 了 modules 里的模块。"""
    tree = ast.parse(Path(test.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] in modules for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.module:
            base = node.module.split(".")[0]
            if base in modules or (base == "fake_game" and any(a.name in FAKE_GAME_MODEL for a in node.names)):
                return True
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "fake_game" \
                and node.attr in FAKE_GAME_MODEL:
            return True
    return False


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    tests = TESTS
    if "--model" in argv:
        changed = changed_modules(model_modules())
        tests = {name: test for name, test in TESTS.items() if uses_model(test, changed)}
        print(f"只跑用到模型的 {len(tests)} 组（共 {len(TESTS)} 组；这次改到的模型文件：{'、'.join(sorted(changed)) or '没有'}；"
              f"跑全部去掉 --model）\n")
    start = time.perf_counter()
    results, took = {}, {}
    for name, test in tests.items():
        began = time.perf_counter()
        results[name] = test.main()
        took[name] = time.perf_counter() - began
        print()
    print(f"===== 结果（用时 {time.perf_counter() - start:.0f} 秒）=====")
    for name, ok in results.items():
        print(f"  {'⏭ 跳过' if ok is None else ('✅ 通过' if ok else '❌ 没通过')}  {name}（{took[name]:.0f} 秒）")
    return all(ok is not False for ok in results.values())


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
