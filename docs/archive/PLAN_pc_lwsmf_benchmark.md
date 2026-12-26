> **归档说明**：本文为已执行完毕的历史 LWSMF 阶段性测试方案记录（内含当时的 `v2.1` 计分快照），仅作历史留档，不代表当前计分规则。当前计分规则以 `docs/BENCHMARK_SPEC.md` 第 7 节 `scoring_version = "1.0"` 为唯一准绳。

# LWSMF / Steam 原版 PC 基准测试计划

## 当前状态（2026-12-22）

**本轮 PC 60 FPS 正式交错采集与 90 / 120 FPS 候选内部对照均已完成。**
S4 按用户指示跳过；Android 端全程保持硬暂停。

### 60 FPS 正式交错（0.1.2+0468391 vs Steam 15322445）

- 正式数据：`raw_data/batches/2026-12-22_pc_lwsmf_steam_v21_interleaved_0468391`
- 完成运行：32 个，其中 S1 10、S2 10、S3a 6、S3b 6；双引擎按
  `execution_order = interleaved_abba` 交替执行。
- 统一 Schema 校验：32/32 通过，无缺失 `run_meta.json` 或
  `summary_metrics.json`。
- 计分版本：`scoring_version = 2.1`；候选版综合分 **114.44**，基准按定义
  为 **100**：
  - 加载响应分 109.95；
  - 帧稳流畅分 106.77；
  - 资源效率分 130.64；
  - 无计分指标抖动门禁触发，无单项触及 `[25, 400]` 边界。
- 聚合产物：
  `reports/2026-12-22_pc_lwsmf_steam_v21_interleaved_0468391/p4_lwsmf_0468391_pc_60fps_v21_scores.json`
- 正式报告：
  `reports/2026-12-22_pc_lwsmf_steam_v21_interleaved_0468391/report/ImoutoBench_v1_report.md`
  ，含 2 张已目视检查的 PNG 图表。
- 非计分观测抖动已写入报告；其中 Steam S1 r1 的 1% Low 26.20 FPS、
  最大帧 117.63 ms、RAM 中位 710.2 MB 为已保留的 round 1 异常值，未通过
  重测覆盖原始数据。

### 90 / 120 FPS 候选内部对照

本组为 `0.1.2+0468391` 候选内部三档对照，不纳入 Steam 交错，也不计算
v2.1 相对分：Steam 原版没有 90 / 120 FPS 档位，无法构成同档位基线。

| 档位 | 正式数据目录 | 轮次 | Schema | 关键配置 |
| ---: | --- | --- | --- | --- |
| 60 FPS | 上方 60 FPS 交错批次中的 `lwsmf` 子集 | S1 5 / S2 5 / S3a 3 / S3b 3 | 16/16 | 默认，无 `display_settings.cfg` |
| 90 FPS | `raw_data/batches/2026-12-22_pc_lwsmf_0468391_90fps` | S1 5 / S2 5 / S3a 3 / S3b 3 | 16/16 | `[display] target_fps=90` |
| 120 FPS | `raw_data/batches/2026-12-22_pc_lwsmf_0468391_120fps` | S1 5 / S2 5 / S3a 3 / S3b 3 | 16/16 | `[display] target_fps=120` |

- 90 / 120 FPS 通过临时
  `games/lwsmf/appdata/lwsmf_remake/display_settings.cfg` 设置，测试完成后
  已清除，当前该文件不存在，默认 60 FPS 环境干净。
- 三批合计 Schema **64/64** 通过；两档高刷均以 S1 实测平均帧率验证配置
  生效：90.00 FPS 与 120.00 FPS。
- 详细对照报告：
  `reports/2026-12-22_pc_lwsmf_0468391_fps_modes/ImoutoBench_0468391_60_90_120fps_report.md`
- 对照数据：
  `reports/2026-12-22_pc_lwsmf_0468391_fps_modes/comparison.json`
- 图表：
  `reports/2026-12-22_pc_lwsmf_0468391_fps_modes/charts/`
  （帧率缩放、帧时间稳定性、每 60 FPS 等效 CPU 效率共 3 张，已目视检查）。

关键结论：

- 三档的 S1–S3b 平均帧率均达到目标：60.00 / 90.00 / 120.00 FPS，
  90 与 120 FPS 目标达成率均为 100%。
- 1% Low 保持率（1% Low ÷ Avg FPS）：60 FPS 为 95.8%–97.1%，
  90 FPS 为 94.5%–95.5%，120 FPS 为 91.8%–94.8%。
- P99 帧时间相对目标帧预算：60 FPS 为 1.023×–1.029×，90 FPS 为
  1.040×–1.044×，120 FPS 为 1.044×–1.060×。
- 总 CPU 占用随帧率上升，但折算到每 60 FPS 等效帧后，90 FPS 降低
  17.1%–26.8%，120 FPS 降低 22.2%–38.7%；RAM 峰值变化均在 ±1% 内。
- 关键 D2 延迟跨档位基本不变：TTI 12,671–12,797 ms，S2 读档
  1,140–1,156 ms，S3b 夜间 UI 609–610 ms。
- 异常披露：
  - 120 FPS S2 r5 单轮最大帧 41.22 ms（>33.33 ms 比例 0.014%），
    1% Low 107.26 FPS，略低于同档其余 S2 轮次；中位数不受影响。
  - 120 FPS 首次 S2 r5 在 PresentMon 结束后出现 `python.exe`
    `0xC0000005`（`python310.dll`）崩溃，部分目录隔离于
    `reports/_task_state_20261220/crashed_pc_lwsmf_120_S2_r5_20261222_0258/`，
    随后重跑成功且未复现。
  - 60 FPS S3b 有一轮最大帧 29.74 ms，已在 60 FPS 报告中披露。
- S4 已跳过，因此高刷对照不提供功耗/温控效率；效率仅指 CPU、内存与
  帧交付效率。

## 历史状态（2026-12-21，0.1.2+45ed61a）

2026-12-21 的正式交错数据仍保留在
`raw_data/batches/2026-12-21_pc_lwsmf_steam_v21_interleaved`，属于旧候选
`0.1.2+45ed61a`，不得与 2026-12-22 的 `0468391` 数据混合：

- 32 个 Schema 有效运行；
- 旧候选 v2.1 综合分 93.50（load 111.11 / smoothness 63.20 /
  efficiency 132.65）；
- 旧报告：
  `reports/2026-12-21_pc_lwsmf_steam_v21_interleaved/report/ImoutoBench_v1_report.md`。

旧构建保留在 `games/lwsmf/0.1.2+45ed61a`；当前正式候选目录
`games/lwsmf/0.1.2` 为 HEAD `0468391` 构建。

## 对比对象

| 角色 | `engine_id` | 版本标识 | 隔离安装 |
| --- | --- | --- | --- |
| 基准 | `lwsmf_steam_original` | Steam AppID `2429860`, BuildID `15322445` | `games/lwsmf_steam_original` |
| 候选（当前） | `lwsmf` | `0.1.2+0468391` | `games/lwsmf/0.1.2` |
| 候选（历史） | `lwsmf` | `0.1.2+45ed61a` | `games/lwsmf/0.1.2+45ed61a` |

原始 Steam 安装只作为只读来源，不修改其可执行文件、资源或存档。候选端使用
独立 `APPDATA`，不使用会按进程号创建目录的 `LWsmf_SAVE_DIR` 测试隔离变量。
90 / 120 FPS 档位仅改变候选 APPDATA 中的临时 `display_settings.cfg`，不改
被测游戏目录、资源包或正式存档。

## 存档映射与已知口径

游戏可见页第一槽是自动存档。运行会改写第一槽，即使日期时间不变也可能改变
房间姿态，因此它不适合作为重复三轮的基准入口。语义 Slot 1/2 映射到非自动槽：

| 语义入口 | 内容 | 候选端 native 文件 | Steam 隔离副本 |
| --- | --- | --- | --- |
| 逻辑 Slot 1 | Day 1，20:30，正常卧室 | `save_03.json`（可见第 3 槽） | `SaveData06.sav`（可见第 2 槽） |
| 逻辑 Slot 2 | Day 125，23:40，深夜 | `save_04.json`（可见第 4 槽） | `SaveData07.sav`（可见第 3 槽） |

最终报告必须披露上述“语义槽位 → 非自动可见槽位”映射。原始 Steam 安装中的
Day 1 与深夜源存档哈希保持未修改。

## 已验证输入链

`fixtures/macros/pc_profiles.json` 中的两套 profile 均已在实际窗口中逐帧校准：

- S2/S3a：启动流程 → 打开继续菜单 → 选择稳定 Day 1 槽位 → 进入正常卧室。
- S3a 循环：打开存档菜单 → 右翻页 → `X` 关闭 → 返回卧室；周期 2 秒。
- S3b：选择稳定深夜槽位 → 点击熟睡的妹妹 → 选择“恶作剧” → 推进至夜间互动
  UI。
- S3b 循环：打开 `触摸` 分类 → 打开 `屁股` 子项 → 右键返回分类 → 右键返回
  基础夜间 UI；周期 2 秒。
- D2 标记：S2/S3a 只在真正触发读档的输入前记录 `save_load`；S3b 只在触发夜间
  UI 的输入前记录 `night_ui_open`。

受版权保护的参考帧位于 gitignored `raw_data/_references/pc/`。采集前必须确认
以下文件仍存在并由人工检查过：

- `lwsmf_title.png`
- `lwsmf_bedroom.png`
- `lwsmf_night_ui.png`
- `lwsmf_steam_title.png`
- `lwsmf_steam_bedroom.png`
- `lwsmf_steam_night_ui.png`

## 合法运行时前置条件

在提升后的管理员 PowerShell 中确认：

```powershell
([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator
)
```

输出必须为 `True`。不得绕过 `run_pc_bench.py` 的管理员或 PresentMon 校验。

- PresentMon 缺失、权限不足、ETW 会话残留、目标窗口丢失或捕获失败时必须
  非零退出，禁止 mock 或静默降级。
- 宏执行前不得有 Windows 快速设置（`ControlCenterWindow`）等系统浮层占用
  前台；窗口无法激活时脚本必须失败关闭，不得向其他窗口发送输入。
- 若 WOLF 原版出现 “previous boot failure detected” 恢复对话框，只允许通过
  正常界面交互恢复，禁止直接修改 `Game.ini` 或游戏目录文件。

## 正式采集

### 60 FPS 双引擎交错

```powershell
$out = "raw_data/batches/2026-12-22_pc_lwsmf_steam_v21_interleaved_0468391"

foreach ($phase in @(
    @{ Workload = "S1";  Rounds = 5 },
    @{ Workload = "S2";  Rounds = 5 },
    @{ Workload = "S3a"; Rounds = 3 },
    @{ Workload = "S3b"; Rounds = 3 }
  )) {
  python scripts/pc/run_pc_bench.py `
    --config configs/pc_targets.json `
    --engines "lwsmf_steam_original,lwsmf" `
    --interleave `
    --cooldown-sec 5 `
    --workload $phase.Workload `
    --rounds $phase.Rounds `
    --output-root $out
}
```

每轮按 A/B/B/A 交替顺序执行。若已有完整的第 1 轮并需要续跑，使用
`--round-start 2 --rounds 4`；不得把孤立半轮混入正式批次。

### 90 / 120 FPS 候选内部对照

仅在显示刷新率支持相应档位时执行；本机为 240 Hz。90 / 120 FPS 不包含 Steam，
使用单引擎（`--engine lwsmf`）独立批次。临时写入候选隔离 APPDATA 的配置，
结束后必须恢复原状（本机原状为文件不存在）：

```powershell
$displaySettings = "games/lwsmf/appdata/lwsmf_remake/display_settings.cfg"

try {
  foreach ($fps in @(90, 120)) {
    New-Item -ItemType Directory -Force -Path (Split-Path $displaySettings) | Out-Null
    Set-Content -LiteralPath $displaySettings -Encoding ASCII -Value @(
      "[display]",
      "target_fps=$fps"
    )
    $out = "raw_data/batches/2026-12-22_pc_lwsmf_0468391_${fps}fps"
    foreach ($phase in @(
        @{ Workload = "S1";  Rounds = 5 },
        @{ Workload = "S2";  Rounds = 5 },
        @{ Workload = "S3a"; Rounds = 3 },
        @{ Workload = "S3b"; Rounds = 3 }
      )) {
      python scripts/pc/run_pc_bench.py `
        --config configs/pc_targets.json `
        --engine lwsmf `
        --cooldown-sec 5 `
        --workload $phase.Workload `
        --round-start 1 `
        --rounds $phase.Rounds `
        --output-root $out
      if ($LASTEXITCODE -ne 0) {
        throw "capture failed: fps=$fps workload=$($phase.Workload)"
      }
    }
  }
}
finally {
  Remove-Item -LiteralPath $displaySettings -Force -ErrorAction SilentlyContinue
}
```

实际执行时应使用 `try/finally` 确保失败时也清理/恢复临时配置。每档完成后先
确认 S1 实测平均帧率接近目标档位，再接受该档数据。

### 门禁规则

- v2.1 正式口径：S1/S2 各 5 轮、S3a/S3b 各 3 轮；S4 本次明确跳过。
- 任一计分指标极差超过中位数 15% 时，按规范为该组追加 2 轮：

```powershell
python scripts/pc/run_pc_bench.py `
  --config configs/pc_targets.json `
  --engines "lwsmf_steam_original,lwsmf" `
  --interleave `
  --cooldown-sec 5 `
  --workload <S1|S2|S3a|S3b> `
  --round-start <existing_rounds + 1> `
  --rounds 2 `
  --output-root $out
```

- 每轮均须通过统一 Schema 校验；现场必须记录 GPU 驱动、电源计划和屏幕刷新率。
- 90 / 120 FPS 为描述性内部对照，不套用 Steam 基线分；其异常或单轮尾帧波动
  必须披露，不得重测覆盖以美化结果。

## 聚合与报告

专用权重文件为 `configs/scoring_weights_lwsmf.json`；PC baseline =
`lwsmf_steam_original`，candidate = `lwsmf`，不包含 Android 分组。

```powershell
python scripts/report/aggregate.py `
  --input raw_data/batches/2026-12-22_pc_lwsmf_steam_v21_interleaved_0468391 `
  --weights configs/scoring_weights_lwsmf.json `
  --output reports/2026-12-22_pc_lwsmf_steam_v21_interleaved_0468391/p4_lwsmf_0468391_pc_60fps_v21_scores.json

python scripts/report/render_report.py `
  --input raw_data/batches/2026-12-22_pc_lwsmf_steam_v21_interleaved_0468391 `
  --weights configs/scoring_weights_lwsmf.json `
  --out reports/2026-12-22_pc_lwsmf_steam_v21_interleaved_0468391/report `
  --title "LWSMF 0.1.2+0468391 vs Steam 原版 15322445 PC v2.1 60 FPS 基准报告"
```

90 / 120 FPS 不运行 v2.1 相对聚合，因为缺少同档位基线；以候选 60 FPS 数据为
参照生成描述性三档对照报告：

`reports/2026-12-22_pc_lwsmf_0468391_fps_modes/ImoutoBench_0468391_60_90_120fps_report.md`

## 正式结果摘要

### 60 FPS（0468391 vs Steam 原版）

| 子项 | 权重 | 候选版得分 | 主要依据 |
| --- | ---: | ---: | --- |
| 加载响应 | 30% | 109.95 | S3b 夜间 UI 610 ms vs 1,000 ms；冷启动 12,797 vs 12,438 ms |
| 帧稳流畅 | 40% | 106.77 | S3a 1% Low 58.11 vs 52.17 FPS；S3b 1% Low 57.47 vs 58.21 FPS |
| 资源效率 | 30% | 130.64 | S2 RAM 541.7 vs 738.7 MB；S3b 峰值 597.1 vs 1,337.2 MB |
| **综合** | 100% | **114.44** | v2.1 阻尼幂律、`[25, 400]` 封顶、加权几何平均 |

关键中位数：

- S1 冷启动 TTI：候选 12,797 ms，Steam 12,438 ms。
- S2 读档：候选 1,156 ms，Steam 1,063 ms；S3a 读档：候选 1,141 ms，
  Steam 1,078 ms。
- S3b 夜间 UI：候选 610 ms，Steam 1,000 ms。
- S3a 1% Low：候选 58.11 FPS，Steam 52.17 FPS；S3b 1% Low：候选
  57.47 FPS，Steam 58.21 FPS。
- S3b 峰值内存：候选 597.1 MB，Steam 1,337.2 MB；S2 中位内存：候选
  541.7 MB，Steam 738.7 MB。

完整环境、波动范围、观测抖动、存档映射和图表见 60 FPS 正式报告。原始
PresentMon CSV 与参考截图保留在 gitignored 数据目录，不提交 Git。

### 90 / 120 FPS 候选内部对照

| 档位 | 目标达成率 | 1% Low 保持率 | P99 / 帧预算 | CPU/60 等效变化 | RAM 峰值变化 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 90 FPS | 100% | 94.5%–95.5% | 1.040×–1.044× | -17.1% ~ -26.8% | -0.3% ~ +0.5% |
| 120 FPS | 100% | 91.8%–94.8% | 1.044×–1.060× | -22.2% ~ -38.7% | -0.6% ~ +0.2% |

高刷档位没有改变加载响应：S1 TTI 12,672 / 12,671 ms，S2 读档 1,140 ms
（90 / 120 档中位数），S3b 夜间 UI 610 / 609 ms。高刷以更高总 CPU 占用换取
2× 帧交付，但每 60 FPS 等效帧 CPU 成本更低，内存峰值基本不变；未采集 S4
功耗，故不对能效作结论。

## 已知异常与噪声披露

- 60 FPS 批次没有计分指标抖动门禁触发，但报告披露了非计分观测波动；其中
  Steam S1 r1 为明显的保留异常值（1% Low 26.20 FPS、最大帧 117.63 ms、
  RAM 中位 710.2 MB）。该轮仍保留在 32 轮正式数据与聚合中；其 TTI 为
  12,546 ms，未改变 S1 计分中位数，受影响的尾帧/内存仅属于非计分观测。
- 120 FPS S2 r5 单轮最大帧 41.22 ms（>33.33 ms 比例 0.014%），1% Low
  107.26 FPS；其余 120 FPS S2 轮次 1% Low 为 111.36–113.04 FPS。
- 120 FPS 首次 S2 r5 在 PresentMon 停止后发生一次 `python.exe`
  `0xC0000005` 崩溃，已在独立目录隔离并非重测覆盖；重跑成功且未复现。
  该异常作为操作披露保留，不混入正式批次。
- 以上异常均未影响 90 / 120 FPS 目标档位生效；临时
  `display_settings.cfg` 已清除，环境回到默认 60 FPS。
