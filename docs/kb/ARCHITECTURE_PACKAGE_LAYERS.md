> 更新时间：2026-12-12
> 依据来源：`app/`、`tests/test_import_hygiene.py`
> 可信级别：以当前仓库代码、配置、测试为准

# 包分层与导入纪律

本文说明依赖方向、资源归属和自动门禁。存储职责见[存储层设计](DESIGN_STORAGE_LAYER.md)。

## 1. 层间依赖只向下

```text
routers/                 HTTP 与 WebSocket 装配，可读 daemon 状态
daemons/                 自驱的后台任务，可调用 services
services/<业务包>/       由请求或 run 驱动，资源由各服务持有
services/utils/          服务层共享能力，不调用兄弟服务
storage/    db/          文件产物与平台只读数据，彼此独立
types/                   跨层传递的数据与异常契约
```

图表示允许的方向。调用方可以直接依赖所需的下层，例如 router 可查询 storage 或平台 DB。当前平台 DB 由 router 经查询函数读取，连接、ORM 和会话归 DB 层。DB 与文件存储保持独立，平台库不可用时，依赖落盘产物的路径仍可工作。具体接线见 [API 路由接线图](ARCHITECTURE_API_SURFACE.md)。

只由一个包使用的能力留在该包。同层多个包共享且能力无单一所有者时，才考虑放入该层的工具包。跨层数据契约和异常归 `app/types/`。将兄弟服务的调用包装为工具函数会绕开依赖边界。`app/` 根的组装入口负责串联生命周期，静态控制台的挂载与依赖见[控制台架构](ARCHITECTURE_CONSOLE.md)。

推理在线与离线链路通过落盘产物衔接，运行期保持独立，共用能力归 inference 的共享层。离线策略彼此隔离，依赖分割框架契约，规则由离线 Worker 在分割之后调用。算法服务独立于其余 `app.*`，由 router 负责翻译算法结果和异常。参见[推理服务](SERVICE_INFERENCE.md)、[扩展点](DESIGN_EXTENSION_POINTS.md)与[算法服务](SERVICE_ALGORITHM.md)。

## 2. 重依赖在使用边界加载

- 策略由框架按配置加载。包根保持轻量，重新导出策略会让重依赖提前加载。
- 只有实际执行才需要的依赖放在使用入口内，例如试纸色阶计算所需的 OpenCV。
- 在线和离线推理子进程先设置 `CUDA_VISIBLE_DEVICES`，再加载 torch 或依赖它的实现。Windows `spawn` 会先导入子进程入口模块，故导入顺序影响设备选择。渲染链路只允许它所需的重依赖，避免每个渲染子进程都带上 torch。

`BUDGET` 在独立子进程检查导入耗时和重依赖，`HEAVY` 当前只覆盖 torch、ultralytics、cv2。`FORBIDDEN_APP_IMPORTS` 另管不该间接加载的应用模块，例如离线 CLI 不应拉起在线后端。依赖预算也适用于文件存储，但测试通过只能证明预算列出的范围，不能推导出模块只依赖标准库。

## 3. 服务包结构跟随资源所有权

| 入口 | 职责 |
| --- | --- |
| `service.py` 或 daemon 的 `worker.py` | 实现服务或任务，测试可独立构造所需实例 |
| `instance.py` | 定义生产单例，活体起停由生命周期入口负责 |
| `config.py`、`types.py` | 管理该包的配置与私有数据形状 |
| 策略实现、线程和进程入口 | 放在各自所有者的包内，由调用边界加载 |

有活体的包根提供生命周期入口，按需取单例。无活体的服务走具体模块入口，如 Lab 与试纸算法。存储域是另一种形态，域包统一导出公开接口，导入域成员可能连带加载同域其他模块。

采用 facade 的领域包由包根 `__all__` 声明公开面；内部实现使用 `_xxx.py`。兄弟模块协作成员不加前导下划线，仅模块私有成员加 `_`；类中供包内协作的方法遵循同一约定。内部协作成员不因此成为域外契约。HLS 的布局、段索引编解码、清单渲染与编码器均留在域内；调用方通过轨道快照、时间轴、媒体交付和导出入口取得结果，不依赖文件名或自行拼路径。见 [HLS facade](../../app/storage/hls/__init__.py)、[领域类型](../../app/storage/hls/types.py) 与 [存储层设计](DESIGN_STORAGE_LAYER.md)。

只有一个调用方的薄适配优先留在该调用方：Lab 在 [service](../../app/services/lab/service.py) 直接把 HLS 结果和异常转成业务结果，媒体执行仍由 HLS 负责。领域专属的算法也留在所属域，例如段键取整在 [HLS 写入侧](../../app/storage/hls/_write.py)，不作为共享类型层的通用时间工具。

线程、进程和一次性队列随启动创建，停止时回收。若把一次性队列放到模块导入或单例构造阶段，重复启动会复用上次运行已关闭的资源。启动阶段与设置的关系见[服务配置](SERVICE_CONFIG.md)。

## 4. 单例引用面与依赖注入

生产单例供编排层、router 与生命周期入口使用。普通服务通过参数接收协作者，遵循下层依赖方向。Session 注册表是共用下层，适用单独的包依赖白名单。健康监控为处理断流需要协调多个服务，生命周期写仍委托 run control。在线推理经窄告警接口调用告警服务，依赖方向为推理到告警。具体受管单例和例外以门禁代码为准。

## 改动时核对哪些门禁

| 改动 | 对照 [导入门禁源码](../../tests/test_import_hygiene.py) |
| --- | --- |
| 新增受分层约束的模块或引入新依赖 | `LAYER_PACKAGES`、`BUDGET`，逐模块核对允许的依赖和导入耗时 |
| 改策略、推理进程或 CLI 的导入 | `OFFLINE_IMPL_ALLOWED`、`FORBIDDEN_APP_IMPORTS`，核对策略边界与子进程加载顺序 |
| 调整活体资源的跨包调用 | `SINGLETONS`、`SINGLETON_EXCEPTIONS`，核对引用面和起停所有者 |

代码入口见[后端组装](../../app/main.py)、[服务层工具约定](../../app/services/utils/__init__.py)、[在线推理进程](../../app/services/inference/online/detection/stage_worker.py)与[离线分析进程](../../app/services/inference/offline/analysis_child.py)。
