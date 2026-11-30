> 更新时间：2026-11-29
> 依据来源：代码分析、维护方向由项目方确认
> 可信级别：运行行为以当前代码、配置与测试为准

# 项目扩展点

按需求产出的结果选择入口。逐帧目标检测、整段动作分割和离线规则核对可以分别扩展，由 [stage 配置](../../config/inference_config.yaml) 装配。

| 需求 | 扩展入口 | 配置位置 |
| --- | --- | --- |
| 从单帧识别目标或状态 | Detector | `stages.<step>.detectors[]` |
| 从整段 run 识别动作区间和逐帧类别概率 | OfflineSegmenter | `stages.<step>.offline` |
| 用已有动作与检测证据判断流程是否合规 | 合规规则 | `stages.<step>.compliance` |

独立的图像算法按[算法服务扩展约定](SERVICE_ALGORITHM.md#新增一个算法)接入。已有在线实时和结算规则见下文的 Operator 维护说明。

## 检测器

1. 在 `app/services/inference/online/detection/impl/` 添加实现。YOLO 模型复用 `YOLODetector` 的批量推理并实现 `prepare_visualization_data`。其他模型按 `Detector` 契约实现批量推理与绘制数据适配。
2. 在目标 stage 的 `detectors[]` 配置实现类全限定名与参数。Detector 的 `name` 是产出流名，也是 `FrameDetection.by_source` 的键。新建在线 stage 至少需要一个 detector，单独新增检测器可以沿用已有 stage。
3. 复用 `DetBox`、`DetectorOutput`、`FrameDetection` 三层数据契约。单框派生量放 `DetBox.extra`，检测器级元数据放 `DetectorOutput.metadata`。两者均不写入帧级检测文件。需要离线读取的新证据时，先核对落盘字段。
4. 按批输入顺序返回结果，并把 `timestamps[i]` 原样回写到对应 `DetectorOutput.timestamp`。YOLO 输出的 `class_name` 取自训练类别表，下游匹配须逐字一致。时间戳或类别名错位可能静默影响分割与规则判断。

验证批量输出、时间戳、训练类别名与 stage 装配。Detector 类的导入或构造失败会阻止后端就绪，需通过配置加载测试覆盖。见 [Detector 契约](../../app/services/inference/online/detection/detector.py)、[检测类型](../../app/types/detection.py)和 [stage 路由测试](../../tests/test_inference_stage_routing.py)。

## 离线分割器

1. 在 `app/services/inference/offline/segmentation/impl/<业务>_<模型>/` 单独建立策略包。随权重固定的类序、特征维度与列序、网络及 checkpoint 口径写在本包契约里。兄弟策略包保持导入隔离。
2. 声明 `FrameInputContract`，实现 `_build_model_input`、`_predict`、`_postprocess`。公共 `infer` 处理帧准备与输出校验。分割依据原始逐帧概率生成动作段，规则核对仍使用原始概率。
3. 需要像素或缓存时，经 `OfflineContext` 取同 run 的 raw 录像或存取中间结果。用捕获时间戳精确匹配，策略按输入与物料版本核对缓存。
4. 每个模型一个物料目录，`materials()` 返回必需路径，缺少必需权重时在加载模型前报错。切换策略时一起更新 `offline.class` 与 `offline.params`，并核对 `compliance.groups` 引用的动作类。

给策略类附块式 YAML 示例，在物料目录测试中登记。验证帧契约、特征和权重的匹配、分段和概率形状、缺物料路径以及 YAML 装配。见 [分割器契约](../../app/services/inference/offline/segmentation/segmenter.py)、[策略目录测试](../../tests/test_offline_impl_catalog.py)和[推理服务](SERVICE_INFERENCE.md)。

## 离线合规规则

已有五类规则覆盖是否做过、时长、次数、顺序和等待时长，对应 `presence`、`duration`、`count`、`order`、`wait`。新增同类检查直接在该 stage 的 `compliance` 配置证据参数、动作组与规则项。每条规则有唯一 `id`，动作组的成员与分割器概率输出的类别保持一致。

需要全新判据时，在 `offline/compliance/rules.py` 实现 `Rule` 并登记到 `RULE_TYPES`。通过 `groups()` 声明输入组，`evaluate(Evidence)` 返回通过（`compliant`）、疑似违规（`suspected`）或不确定（`undetermined`）。文案占位须由规则的 `VALUES` 或公共的 `at` 提供。核对器会把疑似结果转为告警，因此新增类型需要在 `checker.py` 登记对应的 `AlarmMetric`，并明确是否有可回看的违规时刻。

验证配置解析、可见性不足、阈值边界、三态判定，以及疑似结果的告警映射。可以用 CLI 的 `check --dry-run` 读取已有 run 的检测和概率产物，检查判定结果。见 [规则实现](../../app/services/inference/offline/compliance/rules.py)、[核对与告警映射](../../app/services/inference/offline/compliance/checker.py)、[合规测试](../../tests/test_compliance.py)和[当前检测标准](BUSINESS_DETECTION_STANDARDS.md)。

## 已有在线 Operator 的维护

`stages.<step>.rules[]` 仍由 Operator 执行，现有 LEAK 与 CLEAN stage 仍使用它。Operator 已进入逐步退役准备，维护现有调用和行为即可。新需求先按前述入口评估。遇到必须在直播中判断的需求，先明确延迟与状态要求，再决定实现位置。

维护已有算子时，核对 `subscribes` 对应 Detector 的流名。重叠帧窗中的计数和跟踪须按 ts 游标处理新帧。时序模型的输入帧率须与训练一致，并低于或等于在线检测帧率。修改已有实时或结算告警时，验证触发、复位、结算、去重和指标映射。现有运行机制见 [检测链路](DESIGN_DETECTION_WORKFLOW.md)与[推理服务](SERVICE_INFERENCE.md)。
