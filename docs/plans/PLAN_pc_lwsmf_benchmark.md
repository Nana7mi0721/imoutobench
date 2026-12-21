# LWSMF / Steam 原版 PC 基准测试计划

## 当前状态

**已完成。** 2026-12-21 使用提升后的 PresentMon 2.6.1 采集了独立 v2.1
交错数据集，手机侧全程保持暂停：

- 正式数据：`raw_data/batches/2026-12-21_pc_lwsmf_steam_v21_interleaved`
- 完成运行：32 个，其中 S1 10、S2 10、S3a 6、S3b 6；每个引擎与剧本组合
  都来自同一批次，运行元数据记录 `execution_order = interleaved_abba`。
- 统一 Schema 校验：32/32 通过，无缺失 `run_meta.json` 或
  `summary_metrics.json`。
- 聚合结果：`reports/2026-12-21_pc_lwsmf_steam_v21_interleaved/p4_lwsmf_steam_pc_v21_scores.json`
- 正式报告：`reports/2026-12-21_pc_lwsmf_steam_v21_interleaved/report/ImoutoBench_v1_report.md`
- 计分版本：`scoring_version = 2.1`；候选版综合分 **93.50**，基准按定义
  为 **100**，无单项触界。

本计划不再包含待执行的 PC 正式采集；后续手机工作仍须由用户单独恢复。

## 对比对象

| 角色 | `engine_id` | 版本标识 | 隔离安装 |
| --- | --- | --- | --- |
| 基准 | `lwsmf_steam_original` | Steam AppID `2429860`, BuildID `15322445` | `games/lwsmf_steam_original` |
| 候选 | `lwsmf` | `0.1.2+45ed61a` | `games/lwsmf/0.1.2` |

原始 Steam 安装只作为只读来源，不修改其可执行文件、资源或存档。候选端使用
独立 `APPDATA`，不使用会按进程号创建目录的 `LWsmf_SAVE_DIR` 测试隔离变量。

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

## 正式采集

所有正式数据写入独立目录，避免和旧口径或已冻结的 Imouto Life PC 数据混合。
本轮实际使用双引擎交错调度：

```powershell
$out = "raw_data/batches/2026-12-21_pc_lwsmf_steam_v21_interleaved"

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

每轮按 A/B/B/A 交替顺序执行，避免某引擎固定占据前位或后位。S3b 曾因候选版
确认框显示“存档槽 4”而失败；已增加专用参考帧
`raw_data/_references/pc/lwsmf_save_load_confirm_slot4.png`，并通过逐步校准确认
`night_ui_open` 的触发输入是选择“恶作剧”的 `ENTER`。失败尝试全部隔离到
`reports/_task_state_20261220/`，没有混入最终 32 个运行。

门禁规则：

- v2.1 正式口径使用 S1/S2 各 5 轮、S3a/S3b 各 3 轮。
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

- 每轮均须通过统一 schema 校验；现场必须记录 GPU 驱动、电源计划和屏幕刷新率。
- PresentMon 缺失、权限不足、目标窗口丢失或任一捕获失败时必须非零退出，禁止
  重试成 mock 数据。

本轮 8 个引擎/剧本聚合组均未触发计分指标抖动门禁，因此没有追加轮次。报告仍
透明披露了 6 条非计分观测波动：候选 S1 的 Avg FPS、>33.33 ms 比例和
1% Low；候选 S3b 的 Max frame；基准 S1 的 sample_frames；基准 S3a 的 Max
frame。候选 S1 的多次长停顿是实际 PresentMon 非丢弃帧数据，不是占位值或
解析错误；该指标不进入 v2.1 综合分，但已作为已知风险写入报告。

## 聚合与报告

专用权重文件为 `configs/scoring_weights_lwsmf.json`：

- `scoring_version = 2.1`
- PC baseline = `lwsmf_steam_original`
- candidate = `lwsmf`
- 不包含 Android 分组，避免把暂停中的手机工作混入结果

本轮实际执行：

```powershell
python scripts/report/aggregate.py `
  --input raw_data/batches/2026-12-21_pc_lwsmf_steam_v21_interleaved `
  --weights configs/scoring_weights_lwsmf.json `
  --output reports/2026-12-21_pc_lwsmf_steam_v21_interleaved/p4_lwsmf_steam_pc_v21_scores.json

python scripts/report/render_report.py `
  --input raw_data/batches/2026-12-21_pc_lwsmf_steam_v21_interleaved `
  --weights configs/scoring_weights_lwsmf.json `
  --out reports/2026-12-21_pc_lwsmf_steam_v21_interleaved/report `
  --title "LWSMF 0.1.2+45ed61a vs Steam 原版 15322445 PC v2.1 基准报告"
```

## 正式结果摘要

| 子项 | 权重 | 候选版得分 | 主要依据 |
| --- | ---: | ---: | --- |
| 加载响应 | 30% | 111.11 | 冷启动与读档略慢；S3b 夜间 UI 明显更快 |
| 帧稳流畅 | 40% | 63.20 | S3a/S3b 的 1% Low 与 P99 均落后于 Steam 原版 |
| 资源效率 | 30% | 132.65 | S2 内存、S3b 峰值内存和 S3b CPU 占用明显更低 |
| **综合** | 100% | **93.50** | v2.1 阻尼幂律、单项 `[25, 400]` 与加权几何平均 |

关键中位数对照：

- 冷启动 TTI：候选 12,688 ms，基准 12,281 ms。
- S2 读档：候选 1,094 ms，基准 1,031 ms；S3a 读档候选 1,079 ms，
  基准 1,047 ms。
- S3b 夜间 UI：候选 578 ms，基准 969 ms。
- S3a 1% Low：候选 40.70 FPS，基准 51.71 FPS；S3b 1% Low：候选 54.30，
  基准 58.03 FPS。
- S3b 峰值内存：候选 601.5 MB，基准 1,338.2 MB；S2 中位内存：候选
  540.8 MB，基准 738.3 MB。

完整环境、原始波动范围、非计分观测抖动、存档映射和图表见正式报告。原始
PresentMon CSV 与参考截图保留在 gitignored 数据目录，不提交 Git。
