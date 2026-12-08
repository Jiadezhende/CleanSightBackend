"""导入纪律门禁，见 `DEVELOPMENT.md` 的「导入」小节。

三条：

1. **导入预算**：目标模块在干净子进程里 import 后，`sys.modules` 不得含预算外的重依赖，
   且耗时不超上限。守住「重依赖懒加载」这条从未被检查过的既有意图——它此前失守两次
   （`app.main` 拽 torch、`persistence.*`（现 `alarm.*`）拽 cv2），都是模块级构造/re-export 悄悄引入的。
   独立进程入口另可登记不许拉起的本仓链路（`FORBIDDEN_APP_IMPORTS`）。
2. **单例引用面**：服务单例只许被 `run_control`（编排中枢）/ `routers/*`（装配层）/
   本包 `lifespan()` import。同时守住 `docs/kb/ARCHITECTURE_PACKAGE_LAYERS.md` 中的
   「不建 service 对 service 的直接依赖」；另有两条方向门禁（services ↛ routers、
   alarm ↛ inference）按源码 AST 查。
3. **相对 / 绝对的分工**：包内一律相对、跨包一律绝对。这条不只是
   风格——第 2 条与分层门禁都靠模块名判定，**跨包写成相对就能绕过它们**，所以由 `_abs_module()`
   把相对导入还原成绝对再判，并由本条锁死写法。

规范全文：`docs/update/20260903_PACKAGE_LAYOUT_SPEC.md`。
"""

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"

# 被盯防的重依赖。numpy/sqlalchemy 不在此列——它们按模块各自入白名单放行。
HEAVY = ("torch", "ultralytics", "cv2")

# (模块, 允许出现的重依赖集合, 耗时上限秒)。上限取实测 ~3-5× 余量，只兜「量级失守」，
# 不做性能回归——机器负载下 import 抖动大，卡太紧会变成噪声源。
BUDGET = {
    "app.types":                (set(), 0.20),
    # storage 的每个模块**逐个登记**，不能只登记包名：包根是标记型 __init__、零 re-export，
    # `import app.storage` 根本不加载任何域文件（实测 1ms / 41 模块），登记包名挡不住有人
    # 往域文件里塞 ffmpeg/cv2/批缓冲。新增域文件必须同时在这里加一行 ——
    # 由 test_layer_package_modules_are_all_budgeted 强制。
    #
    # 重域用子包（`hls/`）时，它的 `__init__` 是 **facade 不是标记型**：re-export 会连带
    # 加载 `_encode` 之类的实现模块，所以那些模块的模块级必须保持 stdlib-only（cv2 走函数
    # 体内 import），`app.storage.hls` 这条才能维持「重依赖集合为空」。
    #
    # ⚠ **子包成员条目实际量的是整个 facade，不是它自己**：import 任何
    # `app.storage.hls.X` 都会先跑包 `__init__`，于是 `_layout` / `_m3u8` / `_read` /
    # `types` 这几条的实测值与 `app.storage.hls` 一模一样（~0.10s，且 numpy 已加载）。
    # 后面标着「stdlib only」的注释说的是**源码事实**，不是本门禁的结论 ——
    # 往 `types.py` 里塞一行 `import numpy` 不会让任何一条红（numpy 不在 HEAVY，
    # 且 facade 早已把它拉起来了）。真正被这些条目守住的只有 HEAVY 三项：实测往
    # `types.py` 塞 `import cv2`，`types` 与 `_read` 两条会一起红。
    # 要让「某个成员模块自己是不是 stdlib-only」可执行，得另起一条按源码 AST 查
    # import 的检查，不是调这里的秒数。
    "app.storage":              (set(), 0.20),
    "app.storage.utils":        (set(), 0.20),   # 标记型 __init__，纯 docstring
    "app.storage.utils.root":   (set(), 0.20),   # stdlib only
    "app.storage.utils.fs":     (set(), 0.20),   # stdlib only
    "app.storage.tasks":        (set(), 0.20),   # stdlib only
    # 可见判据要问 hls / inference 两域的产物位置，连带加载两个 facade，预算照它们给
    "app.storage.runs":         (set(), 0.40),
    # inference 是子包，facade 同 hls：re-export 连带加载两个产物模块，故这条盯的是整个域。
    # `_detection` 出 FrameDetection → 吃 app.types.detection（纯 stdlib dataclass），
    # 这是 D1 允许的 L1 依赖；`_temporal` 的货币 `LabelProbs` 同样带 numpy（npz 落盘）。
    "app.storage.inference":            (set(), 0.40),
    "app.storage.inference._detection": (set(), 0.40),
    "app.storage.inference._jsonl":     (set(), 0.40),   # stdlib only
    "app.storage.inference._layout":    (set(), 0.40),   # stdlib only
    "app.storage.inference._temporal":  (set(), 0.40),   # numpy（LabelProbs / npz）
    "app.storage.inference._cache":     (set(), 0.40),   # numpy（npz）
    "app.storage.inference._alarm":     (set(), 0.40),   # stdlib + app.types.alarm
    # hls 是子包，facade `__init__` 会连带加载下面每个实现模块 —— 所以 `app.storage.hls`
    # 这条盯的是**整个域**的模块级依赖。写侧编码走 ffmpeg 子进程（`_fmp4.encode`），不用 cv2；
    # 谁把 cv2 塞回模块级，这条会连同 `app.storage.hls._encode` 一起红。
    "app.storage.hls":          (set(), 0.40),   # 域货币 Frame → app.types（numpy）
    "app.storage.hls._encode":  (set(), 0.40),   # 同上
    # 解码侧：货币是 Frame + sidecar 的 float64 数组，故吃 app.types + numpy。ffmpeg 是
    # **运行时**依赖（D5），import 时不该出现任何重依赖 —— 尤其不该有 cv2：解码走 ffmpeg
    # 管道，一旦有人图省事换成 cv2.VideoCapture，这条会连同 `app.storage.hls` 一起红。
    "app.storage.hls._decode":  (set(), 0.40),
    # 下面标着「stdlib only」的三条（`_fmp4` / `_layout` / `_m3u8`）秒数上限
    # 照 `app.storage.hls` 给 0.40 —— 它们量的是同一份活（见上方 ⚠ 段），给 0.20 只会让
    # 负载高的机器上这几条先于 facade 那条抖。`_read` / `types` 同理。
    "app.storage.hls._fmp4":    (set(), 0.40),   # stdlib only（ffmpeg 是运行时依赖，D5）
    "app.storage.hls._idx":     (set(), 0.40),   # numpy 是它的货币（float64 数组）
    "app.storage.hls._write":   (set(), 0.40),   # 域货币 Frame
    "app.storage.hls._layout":  (set(), 0.40),   # stdlib only
    "app.storage.hls._m3u8":    (set(), 0.40),   # stdlib only
    # 读侧组合动作（可播段过滤 / 段级区间定位）与资源容器。两者的源码都是 stdlib-only
    # （`_read` 只组合 `_layout` + `_m3u8`；`types` 是子包的底、不 import 同包任何模块），
    # 但**本门禁验不到这一点** —— 见上方 BUDGET 开头的 ⚠ 段。
    "app.storage.hls._read":    (set(), 0.40),
    "app.storage.hls.types":    (set(), 0.40),
    # 媒体轴（MediaTimeline / PlacedSegment / 断流判定）：源码 stdlib + `.types`，不碰盘；同上量的是 facade
    "app.storage.hls._timeline": (set(), 0.40),
    # 导出执行（整轨转封装 / 区间裁剪）：`subprocess` / `tempfile` / `shutil` 都是 stdlib，
    # `app.settings` 只在 `_ffmpeg_bin()` 函数体内读——挪到模块级会让 facade 导入即实例化配置。
    "app.storage.hls._export":  (set(), 0.40),   # stdlib + `.types`（ffmpeg 是运行时依赖，D5）
    # VOD 清单文本：stdlib only（math / datetime / typing）
    "app.storage.hls._vod":     (set(), 0.40),
    # 服务层工具包。标记型 __init__（零 re-export），故这条盯的只是它自己；每个成员模块
    # 另行登记，由 test_layer_package_modules_are_all_budgeted 强制。
    # 平台 DB 只读层。包根标记型；其余三条都经 `database` 拉起 sqlalchemy + psycopg2 + settings
    # （实测 ~0.35s，sqlalchemy.orm 占 ~0.29s）。sqlalchemy 不在 HEAVY，这几条守的是 HEAVY 三项
    # 与量级：查询函数只该组合 ORM，任何 numpy / cv2 / 单例进来都是走错了层。
    "app.db":                   (set(), 0.20),
    "app.db.database":          (set(), 1.0),
    "app.db.tasks":             (set(), 1.0),
    "app.db.alarms":            (set(), 1.0),
    "app.services.utils":              (set(), 0.20),
    "app.services.utils.vod_playlist": (set(), 0.20),   # stdlib only（math / typing）
    # 断流判定（阈值 + first_gap / total_gap_ms）。它 import `app.storage.hls`（媒体轴在那），
    # 故预算照 hls 那条给 0.40 —— 量的是同一份活；它本身是 stdlib（typing）。
    "app.services.utils.media_timeline": (set(), 0.40),
    "app.services.utils.task_queue":   (set(), 0.20),   # stdlib only
    "app.services.utils.worker_guard": (set(), 0.20),   # stdlib only
    # 收尸只调传进来的 Process / Queue 方法，自己不 import multiprocessing
    "app.services.utils.process_group": (set(), 0.20),  # stdlib only
    "app.services.utils.pressure":     (set(), 0.20),   # stdlib only
    "app.services.utils.memory_budget": (set(), 0.20),  # stdlib only
    "app.services.utils.startup_latency": (set(), 0.20),  # stdlib only
    "app.services.utils.frame_ring":    (set(), 0.40),  # numpy + multiprocessing.shared_memory
    "app.services.utils.metrics":      (set(), 0.40),   # prometheus_client（实测 ~0.09s）
    # 算法服务。cv2 在 grader.py 里一律函数体内 import（规范 §2 通路 2）——它经 `service`
    # 被 `routers/algorithm.py` 模块级 import，挪回顶层会让这条连同 `app.main` 一起红。
    # numpy 不在 HEAVY 里，grader 顶层的 `import numpy` 不受这条约束。
    "app.services.algorithm":                   (set(), 0.20),   # 标记型 __init__，纯 docstring
    "app.services.algorithm.service":           (set(), 0.60),   # 经 grader 拽 numpy
    "app.services.algorithm.colorstrip":        (set(), 0.20),   # 标记型 __init__
    "app.services.algorithm.colorstrip.types":  (set(), 0.20),   # stdlib only（dataclass）
    "app.services.algorithm.colorstrip.config": (set(), 0.40),   # yaml
    "app.services.algorithm.colorstrip.grader": (set(), 0.60),   # numpy
    "app.services.algorithm.colorstrip.cli":    (set(), 0.60),   # 同上；argparse 不加码
    "app.services.lab.service":  (set(), 0.60),   # routers/lab 模块级 import 它；经 clip_builder 拽 hls（numpy），实测 ~0.17s
    # session（LAYER_PACKAGES 白名单包，逐模块登记）：channels 经 utils.metrics 拉起 prometheus_client，
    # config 吃 yaml，别的只有 stdlib + app.types
    "app.services.session":               (set(), 0.20),   # 标记型 __init__
    "app.services.session.core":          (set(), 0.40),
    "app.services.session.core.channels": (set(), 0.40),
    "app.services.session.core.session":  (set(), 0.40),
    "app.services.session.service":       (set(), 0.40),
    "app.services.session.instance":      (set(), 0.40),
    "app.services.session.topics":        (set(), 0.40),
    "app.services.session.config":        (set(), 0.40),
    "app.services.inference":   (set(), 1.0),
    # online / offline 两个子包的 `__init__` 都是标记型：import 子包不该拉起任何一段链路。
    "app.services.inference.online":  (set(), 1.0),
    # 渲染子进程的 import 链：只许 cv2（+ PIL），拉起 torch 就是每个渲染子进程几百 MB 常驻
    "app.services.inference.online.visualization.render_child": (set(), 0.40),
    "app.services.inference.online.visualization.visualizer":   ({"cv2"}, 1.5),
    "app.services.inference.offline": (set(), 1.0),
    "app.services.inference.offline.segmentation": (set(), 1.0),
    # 离线 CLI 是独立进程入口：运行环境隔离在 analysis_child.execute()（其模块级必须 torch-free），
    # 故 cli 模块级同样不许有重依赖（torch 只能在 `run` 子命令里、隔离之后由 worker/策略拉起）。实测 ~0.03s。
    "app.services.inference.offline.cli": (set(), 0.20),
    # 离线作业子进程入口：spawn 会在 target 执行前先 import 本模块，故模块级不许有任何重依赖
    # （torch 只能在 analysis_child.execute() 里、隔离之后由 worker/策略拉起）。父侧的 spawn /
    # 进程句柄已并入 offline/service.py，其 torch-free 由 app.main 的预算（无 HEAVY）覆盖。
    "app.services.inference.offline.analysis_child": (set(), 0.40),
    # 规则判定（LAYER_PACKAGES 白名单包，逐模块登记）：numpy + storage，不许 torch
    "app.services.inference.offline.compliance":          (set(), 0.50),
    "app.services.inference.offline.compliance.config":   (set(), 0.50),
    "app.services.inference.offline.compliance.evidence": (set(), 0.50),
    "app.services.inference.offline.compliance.rules":    (set(), 0.50),
    "app.services.inference.offline.compliance.checker":  (set(), 0.50),
    "app.services.alarm":       (set(), 1.0),
    # daemons：包根标记型；cleanup 只依赖 storage（stdlib）+ yaml
    "app.daemons":              (set(), 0.20),
    "app.daemons.mediamtx": (set(), 0.20),
    "app.daemons.mediamtx.instance": (set(), 0.50),
    "app.daemons.cleanup":      (set(), 0.20),
    # health_monitor 的协作者单例全在函数体内取：import 包 / 单例不拉起任何 app.services（实测 ~0.02s / ~0.05s）
    "app.daemons.health_monitor":          (set(), 0.20),
    "app.daemons.health_monitor.instance": (set(), 0.20),
    # recording 登记两条：包名那条是门面型（浅，基本只有 docstring），真正的守门人是
    # `service` —— 它 import `app.storage.hls`，cv2 一旦从 `_encode` 的函数体挪到模块级，
    # 这条会先红。
    "app.services.recording":         (set(), 1.0),
    "app.services.recording.service": (set(), 1.0),
    "app.main":                 (set(), 2.0),
}

# BUDGET 模块 → import 后不许出现在 `sys.modules` 的本仓模块前缀。BUDGET 只盯三方重依赖，
# 这里盯「不该被连带拉起的本仓链路」，与 BUDGET 共用同一次子进程 import。
FORBIDDEN_APP_IMPORTS = {
    # 离线 CLI 与在线后端零代码耦合（见其 docstring）：import 期不得拉起后端装配或在线链路
    "app.services.inference.offline.cli": (
        "app.main", "app.routers", "app.services.inference.online", "app.services.stream",
    ),
    # 离线作业子进程入口：模块级拉起 worker 就等于把 torch 装在钉卡之前（子进程先 import 本模块）
    "app.services.inference.offline.analysis_child": (
        "app.services.inference.offline.worker",
    ),
}

# 分层包 → 它允许 import 的 `app.*` 前缀白名单（包内互相 import 由 self 前缀覆盖）。
#
# **白名单而非黑名单**：`app/storage` 是 services 下面一层的数据层，它能被写侧
# （alarm）与读侧（lab / inference.offline / routers）同时依赖的前提，
# 是它谁都不依赖。旧规则只黑名单了 `app.services.*`，挡不住 `app.db`
# ——它一进来，数据层就绑死了 ORM，而这不会造环、不会红，只会在某天想换存储时才发现。
LAYER_PACKAGES = {
    # app.types：内存数据契约（Frame / FrameDetection），本层的入参出参就是它们
    # app.settings：落盘根的唯一来源，按 `utils/root.py` 的规矩只在函数体内 import
    "app/storage": ("app.storage", "app.types", "app.settings"),
    # 平台 DB 只读层：routers（及后续 services）向下查它，它只认 ORM + 连接配置
    # （app.settings 出 database_url）+ 异常契约（app.types.exceptions）。一旦 import
    # services / storage / routers，查询就和运行态或盘上产物绑在一起，DB 与 storage
    # 也不再是可以各自单独降级的两个下游（lab 存储模式、task 历史清单都靠这一点）。
    "app/db": ("app.db", "app.types", "app.settings"),
    # 算法服务：无状态纯计算。白名单只有它自己 —— **零 `app.*` 依赖**，连 `app.settings`
    # 都不许碰：阈值、入参上限、默认档一律写进算法子包自己的配置文件（见
    # `app/services/algorithm/colorstrip/params.yaml`），这样一个算法包能整个拷走、单独跑。
    # 服务只抛自己的具名异常（ValueError / KeyError 子类），翻成 HTTP 是 `routers/` 的活。
    "app/services/algorithm": ("app.services.algorithm",),
    # 服务层工具：多个 service / router 都要、但不属于任何一个的通用能力。它可以向下
    # 依赖数据层与基建，但**不得 import 任何兄弟 service 包** —— 破了它，本包就成了
    # service → service 依赖的后门：lab 想调 recording 的东西，在这里加个转发函数就绕过去
    # 了，而 test_singleton_reference_surface 只盯单例、看不见这种转发。
    #
    # 注意 "app.services.utils" 作为白名单前缀**不会**放行 "app.services.lab"：检查是
    # `name == ok or name.startswith(ok + ".")`，兄弟包差的正是那个点。
    "app/services/utils": (
        "app.services.utils", "app.storage", "app.types", "app.settings",
    ),
    # 离线规则判定：只读盘上的离线产物做判定，与同级的 offline/segmentation 互不 import（分割侧见
    # test_offline_segmentation_does_not_import_compliance），只由 offline/worker.py 串联；
    # 规则表由 worker 从 stage 配置取出、以 dict 传入，故连 inference.config 都不许碰。
    "app/services/inference/offline/compliance": (
        "app.services.inference.offline.compliance", "app.storage", "app.types",
    ),
    # session：run 注册表 + 进程内 mq，所有 service 的共同下游。只许向下依赖工具与契约——
    # import 任何 service 就成了 service → service 依赖的后门，也背上了业务名词。
    "app/services/session": (
        "app.services.session", "app.services.utils", "app.types", "app.settings",
    ),
    # session 基建（Session / Topic / 三种语义）再严一档：不认识 topic 声明与配置，连 settings 都不碰。
    "app/services/session/core": (
        "app.services.session.core", "app.services.utils", "app.types",
    ),
}

# 服务单例 → 定义它的模块。session_service **不在此列**：它是零跨服务依赖的中台 leaf
# （由 LAYER_PACKAGES 白名单守），谁都可以向下依赖它，限制它的引用面没有意义。
SINGLETONS = {
    "stream_service": "app.services.stream.instance",
    "inference_service": "app.services.inference.online.instance",
    "offline_job_service": "app.services.inference.offline.instance",
    "alarm_service": "app.services.alarm.instance",
    "cleanup_worker": "app.daemons.cleanup.instance",
    "mediamtx_worker": "app.daemons.mediamtx.instance",
    "recording_service": "app.services.recording.instance",
    "health_monitor_worker": "app.daemons.health_monitor.instance",
    "run_control_service": "app.services.run_control.instance",
}

# 允许 import 单例的文件（相对 REPO_ROOT）。前三类由规则表达（见 _is_allowed_importer），
# 这里只列**具名例外**——每条都得有理由，加新的先想清楚为什么不能走 run_control。
SINGLETON_EXCEPTIONS = {
    # 健康监控是与 run_control 并列的自动化协调者：它按秒轮询各服务状态做决策，
    # 天然要持五个协作者（session / stream / inference / recording，recording 那个只用来在断流
    # 时 flush 残帧；外加 run_control，生命周期写一律经它执行），import 均写在
    # `HealthMonitorWorker._resolve_deps()` 函数体内，不在模块级。
    "app/daemons/health_monitor/worker.py",
    # 告警落库 sink：inference 产告警 → alarm 服务上报。跨服务但方向正确（下游依赖），
    # 且 sink 就是为这条方向存在的唯一窄接口。
    "app/services/inference/online/temporal/alarm_sink.py",
}


def _import_in_subprocess(module: str):
    """在干净子进程里 import，返回 {elapsed: 耗时秒, heavy: 已加载的重依赖, app: 已加载的 app.* 模块}。

    必须起子进程：pytest 进程早已把 torch/cv2 装进 `sys.modules`（别的用例导过），
    在本进程里测等于测了个寂寞。
    """
    code = (
        "import json, sys, time\n"
        "t = time.perf_counter()\n"
        f"__import__({module!r})\n"
        "elapsed = time.perf_counter() - t\n"
        f"heavy = [m for m in {HEAVY!r} if m in sys.modules]\n"
        "app = sorted(m for m in sys.modules if m == 'app' or m.startswith('app.'))\n"
        "print(json.dumps({'elapsed': elapsed, 'heavy': heavy, 'app': app}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"import {module} 失败：\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("module", sorted(BUDGET))
def test_import_budget(module):
    allowed, max_seconds = BUDGET[module]
    result = _import_in_subprocess(module)

    leaked = set(result["heavy"]) - allowed
    assert not leaked, (
        f"`import {module}` 拽入了预算外的重依赖 {sorted(leaked)}。"
        f"排查：模块级构造（单例、re-export）或顶层 import 把 L2 依赖提前拉起了。"
        f"三条合法通路见规范 §2：impl/ 经 importlib 加载、函数体内 import、workers/ 子进程。"
    )
    assert result["elapsed"] < max_seconds, (
        f"`import {module}` 耗时 {result['elapsed']:.2f}s，超上限 {max_seconds}s。"
        f"通常意味着有重活跑在了 import 期（应推迟到 start()）。"
    )
    forbidden = FORBIDDEN_APP_IMPORTS.get(module, ())
    pulled = [m for m in result["app"] if any(_under(m, f) for f in forbidden)]
    assert not pulled, f"`import {module}` 连带拉起了不许依赖的本仓模块：{pulled}"


def _under(name: str, prefix: str) -> bool:
    """`name` 是 `prefix` 本身或其子模块（按点分段，`app.services.inference_x` 不算）。"""
    return name == prefix or name.startswith(prefix + ".")


@pytest.mark.parametrize("package", sorted(LAYER_PACKAGES))
def test_layer_package_modules_are_all_budgeted(package):
    """分层包里每个模块都得有自己的 BUDGET 条目 —— 否则新域文件天生不在门禁视野里。

    补的是 20260909 记录里点名的那个洞：BUDGET 登记包名，而标记型 `__init__` 不加载任何
    域文件，于是「往包里塞 cv2 会先红」并不成立。逐模块登记 + 本条覆盖检查才成立。

    模块名按目录层级拼，重域用子包（`hls/_m3u8.py` → `app.storage.hls._m3u8`）时同样成立；
    各级 `__init__` 折叠成所在包本身。
    """
    package_module = package.replace("/", ".")
    expected = set()
    for path in sorted((REPO_ROOT / package).rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT / package).with_suffix("")
        parts = [part for part in rel.parts if part != "__init__"]
        expected.add(".".join([package_module, *parts]))

    missing = sorted(expected - set(BUDGET))
    assert not missing, (
        f"分层包 {package} 里这些模块没有导入预算：{missing}\n"
        "在 BUDGET 里加一行并写明允许哪些重依赖——新增域文件时这是一次显式决策。"
    )


def _iter_app_py_files():
    # app/data 是推理物料目录（权重、模型骨干自带的第三方代码），不是本仓源码
    for path in sorted(APP_DIR.rglob("*.py")):
        if "__pycache__" in path.parts or path.is_relative_to(APP_DIR / "data"):
            continue
        yield path


def _own_package(path: Path) -> str:
    """文件所属包的点分名（`app/services/x/service.py` 与 `app/services/x/__init__.py` 同为 `app.services.x`）。"""
    parts = path.relative_to(REPO_ROOT).with_suffix("").parts
    return ".".join(parts[:-1])


def _abs_module(path: Path, node: ast.ImportFrom) -> str:
    """ImportFrom 的绝对模块名；相对导入按文件位置还原，好让下面几条门禁只认一种形态。"""
    if not node.level:
        return node.module or ""
    parts = path.relative_to(REPO_ROOT).with_suffix("").parts
    base = parts[: len(parts) - node.level]      # __init__ 的末段就是 "__init__"，同一式子成立
    return ".".join([*base, *([node.module] if node.module else [])])


def _is_allowed_importer(rel: str) -> bool:
    """规范 §6 的引用面三类 + 具名例外。"""
    if rel in SINGLETON_EXCEPTIONS:
        return True
    if rel == "app/services/run_control/service.py":    # 编排中枢（instance.py 只构造自身，不 import 别的单例）
        return True
    if rel.startswith("app/routers/"):              # 装配层
        return True
    if rel.endswith("/__init__.py"):                # 本包 lifespan()（在函数体内 import）
        return True
    return False


def test_singleton_reference_surface():
    """服务单例只许被编排中枢 / 装配层 / 本包 lifespan() import。"""
    violations = []

    for path in _iter_app_py_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if _is_allowed_importer(rel):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            module = _abs_module(path, node)     # 相对导入先还原，否则 `from .instance import x` 隐身
            for alias in node.names:
                owner = SINGLETONS.get(alias.name)
                if owner is not None and module == owner:
                    violations.append(f"{rel}:{node.lineno} → {alias.name}")

    assert not violations, (
        "以下文件直接 import 了服务单例，违反规范 §6 的引用面：\n  "
        + "\n  ".join(violations)
        + "\n服务间协作应经 run_control 编排；确有正当理由的加进 SINGLETON_EXCEPTIONS 并写明。"
    )


@pytest.mark.parametrize("package", sorted(LAYER_PACKAGES))
def test_layer_package_imports_only_whitelisted_app_modules(package):
    """分层包只许 import 白名单里的 `app.*`（stdlib 与三方不受限）。

    `app/storage` 是 services 下面一层的数据层。它一旦向上或向旁伸手，那一头就不能再
    依赖它——而写侧与读侧同时依赖它正是抽这个包的全部意义。白名单比黑名单严一档：
    `app.db` 进来不会造环、不会红，只会把数据层绑死在 ORM 上。
    """
    allowed = LAYER_PACKAGES[package]
    violations = []

    for path in sorted((REPO_ROOT / package).rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                # 相对 import 还原成绝对再判：白名单本就含本包（"app.storage" 等），包内
                # 寻址照样放行，同时不给「写成相对就绕过白名单」留口子。
                names = [_abs_module(path, node)]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                if not name.startswith("app."):
                    continue
                if any(name == ok or name.startswith(ok + ".") for ok in allowed):
                    continue
                violations.append(f"{rel}:{node.lineno} → {name}")

    assert not violations, (
        f"分层包 {package} import 了白名单外的 app 模块，它就不再是所有人的共同下游：\n  "
        + "\n  ".join(violations)
        + f"\n白名单：{list(allowed)}。确有正当理由的，改 LAYER_PACKAGES 并在包 docstring 的"
        "边界声明里写明为什么它属于这一层。"
    )


# 离线策略实现：每个策略一个包（或单文件模块），只许依赖框架契约；兄弟策略之间零 import。
OFFLINE_DIR = APP_DIR / "services" / "inference" / "offline"
OFFLINE_IMPL_DIR = OFFLINE_DIR / "segmentation" / "impl"
OFFLINE_IMPL_ALLOWED = (
    "app.services.inference.offline.segmentation.segmenter",
    "app.services.inference.offline.segmentation.utils",
    "app.services.inference.resample",
    "app.types",
)


def _offline_impl_units():
    for path in sorted(OFFLINE_IMPL_DIR.iterdir()):
        if path.name.startswith("__"):
            continue
        if path.is_dir():
            yield f"app.services.inference.offline.segmentation.impl.{path.name}", sorted(path.rglob("*.py"))
        elif path.suffix == ".py":
            yield f"app.services.inference.offline.segmentation.impl.{path.stem}", [path]


@pytest.mark.parametrize("unit,files", list(_offline_impl_units()), ids=lambda v: v if isinstance(v, str) else "")
def test_offline_impl_imports_only_framework_contract(unit, files):
    """一个离线策略只许 import 自己与框架契约（`OFFLINE_IMPL_ALLOWED`）。

    历史策略要长期保留做对照：特征 / 后处理随权重冻结，策略间共享一份代码，改一处就会让别的历史模型静默漂移。
    宁可复制，不许跨包 import；存储、client、其他 service 一律经离线 worker 注入的 `OfflineContext`。
    """
    def ok(name):
        return any(name == a or name.startswith(a + ".") for a in (unit, *OFFLINE_IMPL_ALLOWED))

    violations = []
    for path in files:
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = _abs_module(path, node)
                if not module.startswith("app.") or ok(module):
                    continue
                bad = [f"{module}.{a.name}" for a in node.names if not ok(f"{module}.{a.name}")]
            elif isinstance(node, ast.Import):
                bad = [a.name for a in node.names if a.name.startswith("app.") and not ok(a.name)]
            else:
                continue
            violations += [f"{rel}:{node.lineno} → {name}" for name in bad]
    assert not violations, (
        f"离线策略 {unit} import 了框架契约以外的 app 模块：\n  " + "\n  ".join(violations)
        + f"\n允许：自身 + {list(OFFLINE_IMPL_ALLOWED)}。要用别的策略的代码就复制一份进本包。"
    )


def _imports_under(src_dir: Path, forbidden: str) -> list:
    """`src_dir` 下所有 import 了 `forbidden`（含子模块）的位置，相对导入先还原成绝对。"""
    violations = []
    for path in sorted(src_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = _abs_module(path, node)
                # `from app.services import inference` 的目标在 alias 上，拼回去一起判
                names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            hit = next((n for n in names if _under(n, forbidden)), None)
            if hit is not None:
                violations.append(f"{rel}:{node.lineno} → {hit}")
    return violations


def test_services_do_not_import_routers():
    """services 不得反向依赖 routers（分层里唯一出现过的真环，已在期 1 消掉）。"""
    violations = _imports_under(APP_DIR / "services", "app.routers")
    assert not violations, (
        "services 反向依赖了 routers（协议层）：\n  " + "\n  ".join(violations)
    )


def test_daemons_do_not_import_routers():
    """daemons 不得反向依赖 routers：routers 只读 daemon 状态，方向只许 routers → daemons。"""
    violations = _imports_under(APP_DIR / "daemons", "app.routers")
    assert not violations, (
        "daemons 反向依赖了 routers（协议层）：\n  " + "\n  ".join(violations)
    )


def test_services_do_not_import_daemons():
    """services 不得依赖 daemons：daemons 按时钟自驱、可依赖 services，反过来就成环。"""
    violations = _imports_under(APP_DIR / "services", "app.daemons")
    assert not violations, (
        "services 依赖了 daemons：\n  " + "\n  ".join(violations)
    )


def test_offline_impl_units_found():
    """策略包门禁按目录参数化：目录挪了而这里没跟上，门禁会因零用例静默变绿。"""
    assert list(_offline_impl_units()), f"{OFFLINE_IMPL_DIR} 下没有找到任何策略包"


def test_offline_segmentation_does_not_import_compliance():
    """离线包里 `segmentation/` 与 `compliance/` 两个功能模块互不 import，只在 `offline/cli.py` 汇合；
    本条守分割侧，判定侧由 LAYER_PACKAGES 白名单守。"""
    violations = _imports_under(OFFLINE_DIR / "segmentation", "app.services.inference.offline.compliance")
    assert not violations, (
        "离线分割 import 了规则判定：\n  " + "\n  ".join(violations)
        + "\n两者由 offline/worker.py 串联；需要的结果请经盘上产物交接。"
    )


def test_alarm_does_not_import_inference():
    """alarm 不得反向依赖 inference：告警过闸编排在 inference 侧的 alarm_sink，
    方向只许 inference → alarm（见 SINGLETON_EXCEPTIONS 里 alarm_sink 那条）。"""
    violations = _imports_under(APP_DIR / "services" / "alarm", "app.services.inference")
    assert not violations, (
        "alarm 反向依赖了 inference：\n  " + "\n  ".join(violations)
        + "\n跨这两个服务的编排放在 inference 侧的 sink，alarm 只暴露上报接口。"
    )


def test_intra_package_relative_cross_package_absolute():
    """包内一律相对、跨包一律绝对、相对不上翻（见 `DEVELOPMENT.md` 的「导入」小节）。

    风格只是表层收益；真正的理由是上面两条门禁与分层白名单都按模块名判定，写法不统一
    就有第二种表达同一依赖的方式，改门禁时容易只覆盖一种。三类违规分开报，各自给出改法。
    """
    up_level, should_be_relative, should_be_absolute = [], [], []

    for path in _iter_app_py_files():
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        own = _own_package(path)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if not isinstance(node, ast.ImportFrom):
                continue
            target = _abs_module(path, node)
            if node.level > 1:
                up_level.append(f"{rel}:{node.lineno} → {'.' * node.level}{node.module or ''}（= {target}）")
            elif node.level == 0 and (target == own or target.startswith(own + ".")):
                should_be_relative.append(f"{rel}:{node.lineno} → {target}")
            elif node.level == 1 and not (target == own or target.startswith(own + ".")):
                should_be_absolute.append(f"{rel}:{node.lineno} → {target}")

    assert not up_level, (
        "相对导入上翻了不止一级，读者无法就地判断指向哪个包：\n  "
        + "\n  ".join(up_level)
        + "\n跨包写绝对路径。"
    )
    assert not should_be_relative, (
        "包内引用写成了绝对路径：\n  " + "\n  ".join(should_be_relative)
        + "\n改成 `from .x import ...`——跨包依赖才用 `from app.` 开头，这样一眼能分清哪些是外部依赖。"
    )
    assert not should_be_absolute, (
        "跨包引用写成了相对路径：\n  " + "\n  ".join(should_be_absolute)
        + "\n改成绝对路径，否则单例引用面 / 分层白名单这两条门禁按模块名判定时会被绕过。"
    )
