"""共享 fixture：包装 factories 的 factory-as-fixture + 真正跨文件共享的 setup。

Hybrid 约定：
- 主用法是直接 `from factories import make_session`（可 @parametrize、可被 integration_tests 复用）；
- 需要注入式书写的用例，用下方 factory-fixture：`def test_x(make_session): s = make_session(task_id=2)`。
两者同源（都指向 factories 里的纯函数），不产生第二份构造逻辑。
"""

import os

# 单测不连任何真实库：在导入 app.* 之前，把六个无默认值的必填配置项钉成不可达占位值。
# 取值用 RFC 2606 的 .invalid（DNS 永不解析），忘写替身的查询会立刻失败在解析上，
# 而不是静默读写 config/settings.yaml 指向的开发/生产库。
# 必须是覆盖（update）而非 setdefault——单测读到真实 DSN 没有意义，只会掩盖遗漏的替身。
# 位置必须在任何 app.* import 之前：settings 是懒加载单例，首次取属性即定型，
# 之后再改 os.environ 不会生效（见 app/settings.py get_settings）。
# 只钉这六项：storage_dir / ffmpeg_path / gateway_* 等仍按部署配置读取，由用例按需 monkeypatch。
os.environ.update({
    "CLEANSIGHT_DB_HOST": "db.invalid",
    "CLEANSIGHT_DB_PORT": "5432",
    "CLEANSIGHT_DB_NAME": "test",
    "CLEANSIGHT_DB_USER": "test",
    "CLEANSIGHT_DB_PASSWORD": "test",
    "CLEANSIGHT_ALARM_REPORT_URL": "http://alarm.invalid/report",
})

import pytest  # noqa: E402  —— 必须先钉环境变量，再导入 app.*

import factories  # noqa: E402
from app.settings import settings  # noqa: E402
from app.services.utils import task_queue  # noqa: E402


# ---- factory-as-fixture：返回可调用的构造器（支持 override 参数）----

@pytest.fixture
def make_session():
    return factories.make_session


@pytest.fixture
def make_det_box():
    return factories.make_det_box


@pytest.fixture
def make_frame_detection():
    return factories.make_frame_detection


# ---- 真正跨文件共享的 setup ----

@pytest.fixture(autouse=True)
def _isolate_storage_root(tmp_path_factory, monkeypatch):
    """所有用例默认把存储根指到一个独立临时目录：`start_run` 会 `runs.allocate` 建 run 目录，
    没显式要 `tmp_storage` 的用例也不能写进真实 `database/`。"""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path_factory.mktemp("storage")))


@pytest.fixture(autouse=True)
def _isolate_session_registry(monkeypatch):
    """session 注册表每个用例从空表开始：`open` 遇同 task 已注册即抛，残留会串到后续用例。"""
    from app.services.session.instance import session_service

    monkeypatch.setattr(session_service, "_runs", {})


@pytest.fixture
def tmp_storage(tmp_path, monkeypatch):
    """把 settings.storage_dir 指到隔离临时目录，读写两侧同源、用例间不串。"""
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def offline_context():
    """纯检测策略的测试上下文，访问 run 资源视为失败。"""
    from app.services.inference.offline.segmentation.segmenter import OfflineContext

    def unexpected(*args, **kwargs):
        pytest.fail("纯检测策略不应访问 raw 或中间缓存")

    return OfflineContext(unexpected, unexpected, unexpected)


@pytest.fixture
def fast_task_queue(monkeypatch):
    """SerialTaskQueue 消费线程轮询 0.5s → 0.01s：`stop()` 不再每条队列白等半秒。"""
    monkeypatch.setattr(task_queue, "_POLL_INTERVAL", 0.01)


@pytest.fixture
def topic_sizes(monkeypatch):
    """改 session topic 的容量口径（READY / RAW 等按 client 配置建）：`topic_sizes(ca_maxlen=10)`。

    只影响之后**新建**的 channel；已建好的 channel 容量不变。
    """
    from app.services.session.config import ClientConfig

    def set_sizes(**sizes):
        for name, value in sizes.items():
            assert name in ("ca_maxlen", "ca_ready_maxlen", "ca_segment_len"), name
            monkeypatch.setattr(ClientConfig, name, property(lambda self, v=value: v))

    return set_sizes
