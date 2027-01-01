# AGENTS.md — ImoutoBench

本仓库是《妹！生活 ～単色～》跨引擎性能基准测试套件 `ImoutoBench` 的独立工作区。所有设计口径、指标定义与 JSON Schema 以 `docs/BENCHMARK_SPEC.md`（v1.1）为唯一事实来源。

## 工作区边界与硬性红线

1. **黑盒零侵入**：严禁修改任何被测游戏目录、可执行文件、资源包或 `fixtures/saves/` 中的存档文件。
2. **禁止静默降级或伪造数据**：
   - PresentMon CLI 缺失或无管理员权限、ADB 未连接/断连、找不到 SurfaceFlinger 目标图层、或电池 sysfs 节点不可读时，必须明确打印诊断错误并以非零退出码终止。
   - 严禁在真实采集脚本中回退到随机值、固定占位值或 mock 数据。
3. **禁止错误帧率口径**：Android 端跨引擎帧率采集严禁单独依赖 `dumpsys gfxinfo <pkg> framestats`（会漏抓 RPG Maker MV WebView 合成层掉帧），必须走 Perfetto 或 `dumpsys SurfaceFlinger --latency "<layer>"`。
4. **Schema 强约束**：所有正式采集脚本写入 `raw_data/batches/<batch_id>/<run_id>/` 的 `run_meta.json` 与 `summary_metrics.json` 必须通过统一校验器，字段名与 `docs/BENCHMARK_SPEC.md` §6 完全一致。
5. **版权与大文件隔离**：`.gitignore` 必须排除受版权保护的游戏本体、`fixtures/saves/`、`raw_data/` 下的录屏与原始 PresentMon CSV，严禁将任何私密路径或受版权保护资产提交到 Git。

## 分层测试与执行纪律

1. **分层跑测，禁止开发期每次改动直接拉满全套**：
   - **L0**：先运行 `pytest -q` 和被测项目离线编译/单测，不启动游戏。
   - **L1 `probe`**：打包或环境变更后，先执行 `--preflight-only` 和 `--profile probe` 单轮探活。
   - **L1.5 `fast`**：常规性能迭代使用 `--profile fast`（`S1=3, S2=3, S3a=2, S3b=2`），只比较目标档位的关键回归项。
   - **L2 `release`**：仅在发版候选或最终验收时使用 `--profile release`（`S1=5, S2=5, S3a=3, S3b=3`）。90/120 FPS 使用独立批次和独立披露，非高刷专项不得默认连跑三档。
2. **长批次先预检**：多轮正式采集前必须先通过 `--preflight-only` 或等价的采集器内置预检，确认无残留 PresentMon ETW 会话、无残留目标进程、无同批跨模式冲突。
3. **用户中断最高优先级**：收到停止、暂停或中止指令后立即停止后续轮次和重试，清理辅助进程并记录断点，严禁再跑完最后一轮。
4. **禁止擅自放宽门禁**：ETW 丢失超限、分析崩溃或失焦异常必须 fail-closed 停机并报告根因；严禁调高 `presentmon_lost_etw_events_limit`、禁用 CPython GC 或把非标实验数据冒充正式验收数据。
5. **严禁跨模式混目录**：60/90/120 FPS 必须使用独立批次目录；向既有批次追加补测轮次时，`presentmon_target_fps` 必须与已有 run 完全一致。

## 核心架构约定

- **配置驱动**：所有被测路径、进程名、Android 包名、SurfaceFlinger 图层名与算分权重必须从 `configs/` 读取，禁止在脚本内硬编码本机绝对路径。
- **Day 1 存档与 S3b 隔离**：
  - PC 组共用 Day 1 `.sav`（Slot 1 正常卧室 / Slot 2 深夜）。
  - Android 组《妹生活》HBOX MV 版无法在深夜直接存档，S3b 必须由 Slot 1 推进至 Day 1 深夜、画面稳定 3 秒后再开启 60s 采样窗口，推进阶段严禁计入帧率或延迟统计。
  - 该限制仅属于《妹生活》HBOX MV 版；《妹相随》LWSMF 的 Android 三引擎统一读取 2 号槽晚上卧室存档（`slot2_evening_bedroom`）作为 S2/S3a/S3b/S4 入口（S3a 开/关背包、S3b 开/关数值/状态面板，均在晚上卧室），不做 Slot 1 推进。
- **代码风格**：Python 3.10+，清晰类型注解，优先标准库 + `psutil` / `numpy` / `opencv-python` / `matplotlib` / `pytest`，注释只写非显而易见的约束与单位换算理由。

## 验收门禁（每次提交前必跑）

```bash
pytest -q
```

- 涉及 `scripts/report/` 改动：必须通过合成 fixture 端到端测试（`scoring_version = "1.0"` 计分、四种归一化模式（含 `deficit_from_one`）、PC 16 项 / Android 15 项指标集、`[25, 400]` 双边对称截断、PC `ram_metric_source` 混批 fail-closed 门禁、几何平均、按死区与计分指标门控的抖动告警、Markdown + PNG 渲染）。
- 涉及 `scripts/pc/` 或 `scripts/android/` 改动：必须至少通过参数解析、CSV/输出解析器的离线单元测试；真机/实测项若当前环境不可运行，须在交付说明中显式标注 `needs-runtime`。
