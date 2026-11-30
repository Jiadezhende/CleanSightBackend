# CleanSight 后端

CleanSightBackend 对内镜人工清洗的视频做实时检测和离线复核，保存录像与检测结果，供追溯和送标。

## 核心能力

- 接收 RTSP 视频流，按清洗阶段执行在线检测、时序判定和告警。
- 录制原始与处理后的 HLS 视频，通过 WebSocket 提供实时渲染画面。
- 按单次任务运行回放录像和检测结果，提交离线动作分割、合规核对和复核送标。
- 在控制台查看任务、实时画面、回放和系统状态。

## 快速开始

1. 用 [安装技能](.claude/skills/install/SKILL.md) 准备依赖，再用 [运行技能](.claude/skills/run/SKILL.md) 配置环境、核对权重并验证启动。手动操作见 [启动与验收](.claude/skills/run/references/startup.md)。
2. 启动后可在默认地址 [打开控制台](http://localhost:8000/ui-f3m8/console/)。在开发环境验证推流与任务起停时，按 [集成测试指南](integration_tests/README.md) 操作。
3. 对接任务起停、实时画面和结果查询时，查 [HTTP 与 WebSocket 接口契约](docs/api/README.md)。运行配置字段和加载顺序见 [配置参考](docs/kb/SERVICE_SETTINGS.md)。

## 项目结构

| 路径 | 用途 |
| --- | --- |
| [app/](app/) | 后端实现。由 [app/main.py](app/main.py) 装配路由、服务和后台进程。 |
| [config/](config/) | 运行与服务配置，部署配置从 [配置模板](config/settings.example.yaml) 开始。 |
| [tests/](tests/) 与 [integration_tests/](integration_tests/) | 单元与组件测试、集成验证。 |
| [scripts/](scripts/) | 按需运行的维护工具。 |
| [docs/kb/](docs/kb/INDEX.md) | 业务规则、架构、服务行为和设计约束。 |
| [docs/api/](docs/api/README.md) | 调用方使用的端点契约。 |

想了解组件如何协作，从 [架构总览](docs/kb/ARCHITECTURE_OVERVIEW.md) 和 [数据流](docs/kb/ARCHITECTURE_DATA_FLOW.md) 开始。

## 贡献

开发、测试和 PR 交付见 [开发规范](DEVELOPMENT.md)。AI 协作的开工约束和文档入口见 [CLAUDE.md](CLAUDE.md)。

## 许可证

本项目采用 MIT 许可证。
