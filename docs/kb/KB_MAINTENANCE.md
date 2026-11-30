> 更新时间：2026-11-30
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准；旧 docs 仅作待核验参考

# 知识库维护规范

本文是**验收标准**：什么样的内容才够格写进知识库。
知识库不随日常开发更新——增量先落 `docs/update/`，由人主动发起批量融合；融合**怎么执行**（划范围、成链、复核代码、判归属、收尾自检）见 `/kb-merge` skill。

## 可信来源顺序

1. 当前代码：`app/`、`.claude/skills/`、`scripts/`。
2. 当前配置：`config/*.yaml`（含 `settings.example.yaml` 与 `mediamtx.yml`）、启动脚本。
3. 当前测试：`tests/`、`integration_tests/`。
4. 旧 `docs/`：只能作为待核验线索，必须在代码或测试中找到依据后才能写入本知识库。

## 纯文档改动不落 `docs/update/` 记录

「一批原子提交一份 update 记录」这条只约束**代码 / 配置 / 行为**改动。**只动文档的任务
（写进 KB、重组文档、改文档规范、改 docstring 措辞）不再另写一份 update 记录**——写了就是
用一份文档记录另一份文档的诞生，递归且无人会读。

- 判据：**这次改动之后，跑起来的东西有没有变？** 没变 → 不落记录。
- 文档改动本身要留的东西就写在被改的文档里：搬迁后在原处留一行指向新位置；删掉过时内容
  时，若结论仍有效就写进接收方，只是过时了就直接删。
- 边界情形：文档改动**顺带**改了代码行为（改了默认值、删了函数），按代码改动处理，落记录。
- 已经是 KB 条目的内容不进「待沉淀」清单：它已经沉淀完了。

## 文件规范

- 所有文件必须平铺在 `docs/kb/` 下。
- 所有文件顶部必须包含统一三行元信息：更新时间、依据来源、可信级别。
- `INDEX.md` 是唯一入口；新增文件后必须更新 `INDEX.md`。
- 业务结论必须配代码来源路径，不能只写口头理解。
- 对尚未由代码验证的推测，用“待核验”标注，不写成事实。
- 引用优先落到同层专题、API 契约或源码、配置、测试。KB 不反向引用根目录的 `README.md`、`DEVELOPMENT.md`、`CLAUDE.md`，也不引用 `docs/update/` 中的具体文件。核实仍然适用的历史结论，写进专题并链接直接证据。

## 文件分类（按前缀）

| 前缀 | 写什么 |
| --- | --- |
| `BUSINESS_` | 业务概念、检测标准、生命周期 |
| `ARCHITECTURE_` | 组件关系、数据流、API 接线、存储分层、包依赖 |
| `SERVICE_` | 某个服务的内部实现与现状 |
| `DESIGN_` | 开发中总结出的**设计原则 / 最佳实践**，再遇到同类问题时拿来参考 |

`DESIGN_` 的准入：

- 内容必须**可迁移**：脱离当初触发它的那个问题仍然成立。只在某一处成立的实现细节归 `SERVICE_`。
- 写原则、判据、反例与适用边界；本仓库的具体代码只作例证或落地清单出现。
- 现状描述（某服务现在怎么实现、盘上现在长什么样）不进 `DESIGN_`，归 `SERVICE_` / `ARCHITECTURE_`。

## 更新时间规则

- 修改任意知识库文件时，更新该文件顶部的 `更新时间`。
- 批量更新时，所有被修改文件使用同一天日期。
- 首版统一使用 `2026-05-24`。

## 内容粒度

- 优先写稳定知识：职责边界、数据流、状态归属、关键约束。
- 避免复制大段代码或旧文档。
- API、配置、检测阈值等易变信息要标注来源文件。
- 与业务强相关的检测标准应同时写明“当前代码实现”和“可调整位置”。

## 静态检查建议

```bash
find docs/kb -maxdepth 1 -name '*.md' -print | sort
# 列出每个文件的更新时间头，人工核对是否为最近批次日期
grep -h '^> 更新时间：' docs/kb/*.md | sort | uniq -c
```

## 主要代码来源

- 应用入口：`app/main.py`
- 统一 API：`app/routers/api.py`
- 运行编排：`app/services/run_control/`
- 共享契约：`app/types/`
- 推理服务：`app/services/inference/`（`online/` + `offline/` + 共享层）
- 流服务：`app/services/stream/`
- run 状态：`app/services/session/`
- 录制：`app/services/recording/`
- 告警上报：`app/services/alarm/`
- 后台 daemons：`app/daemons/health_monitor/`、`app/daemons/cleanup/`
- 数据层 / 平台 DB：`app/storage/`、`app/db/`
- 追溯与媒体：`app/routers/traceback.py`、`app/routers/media.py`、`app/routers/utils/`
- Lab：`app/routers/lab.py`、`app/services/lab/`
- 算法：`app/routers/algorithm.py`、`app/services/algorithm/`
- Gateway：`app/gateway.py`、`app/daemons/mediamtx/`
