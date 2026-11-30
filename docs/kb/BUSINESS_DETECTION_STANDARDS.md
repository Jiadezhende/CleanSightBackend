> 更新时间：2026-11-29
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准

# 检测标准

本文件记录各阶段的判定对象、证据要求与阈值单位。随仓阈值以 [推理配置](../../config/inference_config.yaml) 为准，模型和规则接入见 [推理服务](SERVICE_INFERENCE.md)。

## 只有已配置的 step 能运行相应检测

`step_id` 对应同名的 stage。随仓配置为 step 1 `LEAK` 和 step 2 `CLEAN`。离线分析需要该 stage 独立配置 `offline`，当前仅 `CLEAN` 启用。[推理配置](../../config/inference_config.yaml) · [在线路由](../../app/services/inference/online/service.py) · [离线校验](../../app/services/inference/config.py)

## LEAK 的气泡实时告警与弯折结算告警

- **漏气**根据跟踪到的新气泡判断。出生率等于窗口内新增气泡总数除以帧数，单位是每帧。随仓窗口为 3 s，首次高于 0.5 时触发实时 `BUBBLE` 告警，回到阈值或以下后可再次触发。[漏气规则](../../app/services/inference/online/temporal/impl/bubble.py)
- **弯折**累计从伸直变成弯曲的动作。连续 5 帧满足条件才切换状态，进度实时展示。run 结束时累计少于 4 次会触发 `BENDING` 结算告警。[弯折规则](../../app/services/inference/online/temporal/impl/bending.py) · [结束编排](../../app/services/run_control/service.py)
- 气泡出生率按检测帧归一化，弯折去抖也按检测帧数计算。调整 `raw_fps` 或 `inference_decimation` 后应重新评估两条规则对应的物理速率和持续时间。[帧率来源](../../app/settings.py) · [配置说明](SERVICE_CONFIG.md)

## CLEAN 在线给动作提示，离线给合规判断

### 在线动作识别只提供叠字

两个检测流分别覆盖手和镜体等大目标、注射器和镜头端等小目标。`clean_monitor` 订阅两流并输出动作叠字，当前没有在线 CLEAN 合规告警。词表和入模帧率须与训练一致。改变部署检测帧率时也要确认模型需要的采样密度还能满足。[推理配置](../../config/inference_config.yaml) · [在线动作规则](../../app/services/inference/online/temporal/impl/clean.py)

### 离线分割为合规规则提供原始概率

操作员结束 run 后可提交离线分析。默认分割器输出 idle、灌注、长刷插入、长刷拔出和短刷清洁的逐帧概率。动作段用于回看，规则证据保留原始逐帧概率。换模型时同时改 `stages."2".offline` 的 `class` 和 `params`，核对 `compliance.groups` 引用的动作类别依然可用。[推理配置](../../config/inference_config.yaml) · [离线分析](SERVICE_INFERENCE.md)

### 只有疑似违规生成离线告警

证据来自同一次 run 的 `label_probs.npz` 和 `detections.jsonl`。按动作组平滑逐帧概率，结合镜体检出可见性、概率下限和帧间时长积分。帧间时长有上限，避免把断档计成长动作。长刷完整插入加拔出算一次。规则输出通过、疑似或不确定。证据不足或落在判定边界时应保留不确定结果。[证据构建](../../app/services/inference/offline/compliance/evidence.py) · [规则实现](../../app/services/inference/offline/compliance/rules.py)

下面是 `stages."2".compliance` 的随仓配置，数值是待在已标注 run 上校准的初值。可见率指相关区间的可见时长占比。

| 规则 | 当前随仓口径 |
| --- | --- |
| 短刷时长 | 严格口径达到 10 s 即通过。宽松口径仍不足 10 s 且覆盖可见率至少 0.6 时判疑似。 |
| 长刷次数 | 严格口径达到 4 次往返即通过。宽松口径仍不足 4 次且覆盖可见率至少 0.6 时判疑似。 |
| 刷洗顺序 | 比较短刷累计证据 90% 和长刷 10% 的时刻。两组均须达到 2 s 证据，短刷时刻比长刷时刻晚超过 3 s 时判疑似。 |
| 灌注缺失 | 灌注证据达到 5 s 即通过。证据不超过 1 s 且覆盖可见率至少 0.6 时判疑似。 |
| 灌注后等待 | 从灌注结束到随后首个刷洗开始，目标至少 15 s。疑似需偏长口径仍不足 15 s 且等待区间可见率至少 0.8。 |

疑似结果按 run 写入 `alarms.jsonl` 供工作台回看。业务平台接收的是在线告警。校准时可用[离线 CLI](../../app/services/inference/offline/cli.py) 的 `check --dry-run` 对已有 run 重跑判定并保留产物。[合规配置](../../config/inference_config.yaml) · [核对与写入](../../app/services/inference/offline/compliance/checker.py) · [在线告警](SERVICE_ALARM.md)

## 试纸比色独立判定

试纸和完整参考色卡同图时，试纸 L\* 小于 2000 刻度块的 L\* 判为合格。色卡或试纸不满足识别条件时结果为「无法判定」，应反馈补拍提示。适用范围、调档与验收见 [算法服务](SERVICE_ALGORITHM.md)。[判定实现](../../app/services/algorithm/colorstrip/grader.py) · [比色参数](../../app/services/algorithm/colorstrip/params.yaml)
