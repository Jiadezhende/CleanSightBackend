> 更新时间：2026-11-29
> 依据来源：代码分析
> 可信级别：以当前仓库代码、配置、测试为准

# Algorithm Service（试纸比色）

算法服务提供无状态图像计算。当前算法将瓶身参考色卡与过氧乙酸试纸放在同一张图片里做相对比色。调用独立于视频巡检的 task、step 和 run，计算不产生持久化记录或告警。[服务入口](../../app/services/algorithm/service.py) · [接口与拍摄要求](../api/algorithm.md)

## 同图相对比色与判定结果

- 完整的 800 和 2000 色卡块与显色后的试纸需要同框，在相同光照和白平衡下比较。当试纸 L\* 低于 2000 色块的 L\* 时判定合格。[判据实现](../../app/services/algorithm/colorstrip/grader.py)
- 色卡识别唯一且待测试纸数量符合档位要求时才给出合格或不合格。随仓档位要求一条试纸。色卡无法识别、存在多组候选或试纸数量不符时，返回「无法判定」与补拍提示。客户端先分支 `ok`，有结论时才使用 `passed`。[响应契约](../api/algorithm.md) · [服务结果](../../app/services/algorithm/service.py)
- 临界样本与不同色温仍需标定。色相判据用于识别色块，能力边界是辅助现场判定，无法验证图像是否被伪造。[判据实现](../../app/services/algorithm/colorstrip/grader.py) · [参数及档位](../../app/services/algorithm/colorstrip/params.yaml)

## 档位随算法包加载

- [params.yaml](../../app/services/algorithm/colorstrip/params.yaml) 定义基础参数、默认档位和各档覆盖参数。配置进程内缓存，改文件后重启生效。[档位加载](../../app/services/algorithm/colorstrip/config.py)
- `default` 是验收基线。新增光源或成像条件时用真实样本验证新档位，`warm_light` 和 `low_res` 是示例档。可用 [调参 CLI](../../app/services/algorithm/colorstrip/cli.py) 查看色块识别和判定诊断。

## HTTP 接线与验收

- 路由负责图片载荷校验与 HTTP 错误映射。只捕获服务明确声明的输入异常，让实现异常以服务错误暴露。图像处理是 CPU 阻塞计算，端点用同步函数交给线程池执行。[路由入口](../../app/routers/algorithm.py) · [HTTP 契约](../api/algorithm.md)
- [路由测试](../../tests/test_algorithm_router.py) 使用合成图验证合格、不合格、拒判及请求校验。真实照片的判据回归要用本地 `ref/colorstrip/acceptance.py` 工装与 `golden.json`，需另行准备样本与工装。校准后更新默认档时复核样本结果，再按工装的 `--freeze` 更新基线。

## 新增一个算法

1. 在 `app/services/algorithm/` 下建独立子包，带自己的参数和实现。算法包可单独运行，内部依赖限于包内和外部基础库。`cv2` 等重依赖延迟导入，避免模块导入时加载 OpenCV。[包依赖与导入边界](ARCHITECTURE_PACKAGE_LAYERS.md)
2. 在 [service.py](../../app/services/algorithm/service.py) 提供清晰的计算接口与具名输入异常。HTTP 层的状态码、输入校验与 CPU 执行方式在[路由](../../app/routers/algorithm.py)处理，并更新对应 [API 文档](../api/algorithm.md)。
3. 在[导入门禁](../../tests/test_import_hygiene.py)登记新模块，分别验证算法判据与 HTTP 接线。
