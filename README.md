# ImoutoBench

`ImoutoBench` 是《妹！生活 ～単色～》原版与重构版的跨引擎、黑盒性能基准测试套件。指标定义、采集协议与 JSON Schema 以 [`docs/BENCHMARK_SPEC.md`](docs/BENCHMARK_SPEC.md)（v1.1）为唯一事实来源。

[![ci](https://github.com/Nana7mi0721/imoutobench/actions/workflows/ci.yml/badge.svg)](https://github.com/Nana7mi0721/imoutobench/actions/workflows/ci.yml)

> 原始采样 `raw_data/`、生成的测试报告 `reports/`、内部工单/交接文档 `docs/local/`、本地目标配置
> `configs/pc_targets.json` / `configs/android_targets.json`、存档、参考帧、录屏与游戏本体
> 均被 `.gitignore` 排除，不会随仓库发布。

## 当前范围

已完成里程碑 M1、M2、M3，以及 M4 的交互宏、D6 与报告披露实现；需要管理员权限、人工推进或设备权限的正式采集按实际运行环境执行：

- `run_meta.json` / `summary_metrics.json` 严格校验；
- 按平台组、引擎和剧本聚合多轮中位数、最小值、最大值与极差；
- `scoring_version = "1.0"` 四种归一化模式（`ratio_deficit`、`excess_over_floor`、
  `damped_lower`、`deficit_from_one`）、PC 16 项 / Android 15 项计分指标（S4 续航温控仅作观测披露；Android S1 用 `cold_start_engine_ready` 语义锚点+片头交叉校验，`cold_start_tti` 仅作端到端观测）、子项等权几何
  平均与加权几何平均综合分、`[25, 400]` 对称双边截断、PC `ram_metric_source` 混批
  fail-closed 门禁、按计分指标门控的绝对死区，以及不计分的运行时内存净增量披露；
- Markdown 报告和 PC / Android 分组 PNG 图表。
- PC 黑盒采集：PresentMon CSV 解析、进程树 1 Hz 资源采样、可选 VRAM、
  存储体积探测与基于视频参考帧的 TTI/读档/夜间 UI 延迟检测。
- Android 环境与电池探测：设备/SoC/RAM/Android/WebView/Chrome、亮度与刷新率，
  SurfaceFlinger 图层自动发现及 `--latency` 实测验证，电池 µA/mA 与符号校准；
- Android 黑盒采集：环缓冲拼接去重、3 秒首尾裁切、主进程与 activity 绑定的隔离
  UID WebView 沙盒进程 PSS/CPU 求和、S4 无线 ADB 放电功耗与温控、D2 录屏参考帧检测，以及
  S3b 前置推进隔离；
- 固定交互回放：PC 前台/窗口尺寸校验的纯键盘宏、Android 归一化坐标 ADB 宏、
  两端 S3b 半自动前置推进与正式窗口隔离；
- D6 Rust 内部微基准解析、独立 JSON 产物及不计分报告附表。

任何采集失败都会明确报错并以非零状态退出，不会回退到 mock、随机值或
`gfxinfo framestats`。

## 安装与验收

需要 Python 3.10+。

```powershell
python -m pip install -r requirements.txt
pytest -q
python scripts/report/render_report.py --input tests/fixtures/sample_raw_data --out reports/_retired/smoke_report
```

也可以单独校验原始数据目录：

```powershell
python scripts/report/schema.py tests/fixtures/sample_raw_data
```

或生成聚合结果：

```powershell
python scripts/report/aggregate.py --input tests/fixtures/sample_raw_data --output reports/_retired/aggregated.json
```

## PC 采集

先复制 `configs/pc_targets.example.json` 为 `configs/pc_targets.json`，填写本机目标路径、版本、安装目录与 PresentMon 路径。`package_path` 不可用时显式设为 `null`，不会伪造体积数据。默认窗口配置为 `1024x576`。

```powershell
python scripts/pc/storage_probe.py --package <PACKAGE> --install-dir <INSTALL_DIR>
python scripts/pc/presentmon_parser.py --input <PRESENTMON_CSV> --diagnostics
python scripts/pc/detect_tti.py --video <VIDEO> --reference <PNG> --kind save_load --roi <X,Y,W,H>
```

完整采集器必须在提升权限的 Windows 终端运行；当前终端的默认缓存状态为 `warm`，只有外部清缓存或重启后才可传入 `--cache-state cold`：

```powershell
python scripts/pc/run_pc_bench.py --config configs/pc_targets.json --engine imouto_life_monochrome --workload S1 --rounds 1 --cache-state cold
```

正式跑长批次前先执行只读预检（只检查管理员权限、PresentMon CLI 与版本 pin、残留 PresentMon ETW 会话、残留目标游戏进程及同批 `target_fps` 冲突，打印 `PREFLIGHT_OK` 后以退出码 `0` 退出，不启动游戏或采集）：

```powershell
python scripts/pc/run_pc_bench.py --config configs/pc_targets.json --engine lwsmf --workload S3b --profile fast --target-fps 60 --preflight-only
```

开发迭代按 `--profile` 分层跑测，不必每次拉满正式全套（60 / 90 / 120 FPS 必须使用各自独立的 `--output-root`）：

```powershell
python scripts/pc/run_pc_bench.py --config configs/pc_targets.json --engine lwsmf --workload S3b --profile fast --target-fps 60 --output-root raw_data/batches/<batch_id_60fps>
```

PC 采集关键参数：

- `--profile {probe,fast,release}`：预设单场景轮数（`probe`：`S1/S2/S3a/S3b=1/1/1/1`；`fast`：`3/3/2/2`；`release`：`5/5/3/3`）。仅 `release` 满足正式发布与榜单口径，`probe` / `fast` 仅用于探活与开发回归，并写入 `run_meta.json` 的 `collection.run_profile`。
- 轮次优先级：`--scenario-rounds <S1=...,S2=...>` > 显式 `--rounds` > `--profile` 预设 > 默认 `3`。未传 `--profile` 时 `--rounds` 行为与旧版完全一致。
- `--preflight-only`：只跑预检与版本探测，打印 `PREFLIGHT_OK profile=... rounds=... target_fps=... presentmon_version=... output_root=...` 后退出。
- `--target-fps`：目标帧率档位（默认取配置或 60）。同一 `--output-root` 严禁混入不同 `target_fps` 的 run；聚合器也会校验单 run 声明值、同组 `target_fps` 一致性、批次根 `mode_metadata.json` 一致性，并对稳态 `S2/S3a/S3b` 拦截实测中位 `avg_fps > 1.25 * target_fps` 的矛盾数据。
- `--focus-loss-min-fps-ratio <0.0~1.0>`：稳态场景（`S2/S3a/S3b`）失焦熔断阈值，默认 `0.80`。实测 `avg_fps` 低于该比值乘 `target_fps` 时，将本轮标记为 `capture_rejected`、不写出 `run_meta.json` / `summary_metrics.json`，移入 `<output_root>/_quarantine/<run_id>/`；设为 `0` 关闭熔断。`S1` 不触发稳态失焦熔断。
- `--max-focus-loss-retries`：同一 `round_index` 触发失焦熔断后的最大自动重试次数，默认 `1`（须 `>= 0`）。
- `--max-consecutive-failures`：同一批次允许的最大连续失败轮数，默认 `2`（须 `>= 1`）；达到阈值立即早停并返回 `1`，批次结束时只要存在失败轮次也返回 `1`。

需要抵消跨时段宿主机漂移时，可用 `--engines` 与 `--interleave` 按
`A-B-B-A` 的轮次顺序运行多引擎组合；`--scenario-rounds` 可按剧本覆盖轮数，
默认引擎切换冷却为 5 秒。旧版 `--engine ... --rounds ...` 调用保持兼容：

```powershell
python scripts/pc/run_pc_bench.py `
  --config configs/pc_targets.json `
  --engines wolf_original,imouto_life_monochrome `
  --interleave `
  --workload S2 `
  --scenario-rounds S2=5
```

正式采集使用 `--output-root raw_data/batches/<batch_id>`，采集器会写入
`raw_data/batches/<batch_id>/<run_id>/presentmon.csv`、`process_samples.csv`、
`run_meta.json` 和 `summary_metrics.json`。配置 `vram_counter_path` 后额外通过
`typeperf` 采集 GPU Dedicated Usage；未配置时 VRAM 明确写为 `null`。

`S2/S3a/S3b` 必须提供读档准备脚本，`S3a/S3b` 还必须提供贯穿正式窗口的回放脚本。`fixtures/macros/pc_prepare.py`、`pc_s3a_loop.py` 与 `pc_s3b_loop.py` 会在每次按键前验证目标 PID、`1024x576` 客户区和前台窗口。仓库内候选序列默认标记 `verified: false` 并拒绝盲跑；先在有画面监督的环境完成校准，再通过 `IMB_PC_MACRO_PROFILE` 指向本地校准 JSON，或仅在监督校准时设置 `IMB_PC_ALLOW_UNVERIFIED=1`。准备阶段结束后先等待 3 秒，再启动 PresentMon 的正式 66 秒采集窗口（裁掉首尾各 3 秒）。

## Android 采集

先复制 `configs/android_targets.example.json` 为 `configs/android_targets.json`，填写两套目标、无线 ADB 地址与发布版本。D2 参考帧可在 target 的 `d2_reference_overrides` 中按 `S1/S2/S3b` 分别覆盖，卧室与恢复弹窗参考帧分别配置在 `bedroom_reference` 和 `recovery_dialog_reference`。参考帧可使用 `roi` 裁剪，未填写时对应延迟字段明确保留为 `null`；但 `S2/S3a/S4` 使用准备宏时若缺少卧室参考帧会直接报错。

`capture_backend` 默认是 `adb`，D2 录屏远端目录默认 `/data/local/tmp/imoutobench`，可通过 `remote_capture_dir` 覆盖。ColorOS 仍拒绝设备端 `screenrecord` 时，安装 scrcpy 后使用 `--capture-backend scrcpy`；命令不可用、进程提前退出或录屏为空都会非零退出，不会静默跳过 D2。

正式采集前，`env_probe` 返回的刷新率若偏离 `60 ± 2 Hz`，采集器默认阻断并提示在系统设置中锁定 60 Hz；只有显式传入 `--allow-non-60hz` 才会继续，并把偏差写入 `run_meta.json`。自动亮度默认告警，`--strict-env` 时阻断。

先用真机探测环境、WebView 版本与可验证的 SurfaceFlinger 主图层：

```powershell
python scripts/android/env_probe.py --config configs/android_targets.json --serial <DEVICE_IP>:5555 --engine hbox_mv
python scripts/android/env_probe.py --config configs/android_targets.json --serial <DEVICE_IP>:5555 --engine imouto_life_monochrome
```

将每个引擎的 `suggested_config_value` 填入 `surfaceflinger_layer`。探测输出还会在 `android.target_processes` 中列出主进程及 activity 关联的 WebView 沙盒 PID。探测失败（ADB 未就绪、WebView 版本缺失、候选图层无有效帧时间戳等）会返回非零退出码。

独立探测电池通道并测量桌面静置功耗：

```powershell
python scripts/android/battery_probe.py --config configs/android_targets.json --serial <DEVICE_IP>:5555
```

sysfs 优先，默认测 10 秒；若 sysfs 因权限不足不可读，则自动切换到 `dumpsys battery` 的 `Charge counter` 通道，默认测 120 秒以跨过电量计步进量化并在诊断中记录 `power_source: "dumpsys_charge_counter"`。S4 正式窗口为 300 秒（5 分钟），短于 120 秒的该通道桌面基线会延长到 120 秒并写入真实时长。显式 `--duration` 会按用户给定值执行；计数为 0、采样期间无净变化或充电状态都会明确失败。通道、基线长度、5 分钟短窗的量化限制与长时热降频覆盖边界会自动进入报告第 7 节。

离线复算已落盘的 SurfaceFlinger 环形缓冲区快照：

```powershell
python scripts/android/sf_latency_parser.py --input raw_data/batches/<batch_id>/<run_id>/sf_latency/snapshot_*.txt --diagnostics
```

无线 ADB 下执行 S1 单轮冒烟：

```powershell
python scripts/android/run_android_bench.py --config configs/android_targets.json --engine imouto_life_monochrome --workload S1 --serial <DEVICE_IP>:5555 --rounds 1 --cache-state cold
```

`S2/S3a/S4` 必须通过配置或 `--prepare-script` 提供读档/场景准备钩子；`S3a/S3b` 必须提供持续整个采样窗口的 `--workload-script`。`S3b` 还必须提供 `--pre-advance-script` 或 `--interactive-pause`。示例宏位于 `fixtures/macros/`：

- `android_prepare.py`：先等待标题或恢复弹窗参考帧，再按当前引擎的归一化坐标读取 Slot 1；ILM 仅在恢复弹窗命中时点击关闭，并在 `S2/S3a/S4` 读档后校验卧室参考帧；
- `android_s3a_loop.py` / `android_s3b_loop.py`：双端统一为每 2 秒一次数据面板开合；ILM 用返回键关闭，HBOX 在 PJZ110 上用面板右缘外侧 800 ms 长按关闭（`KEYCODE_ESCAPE` 实测无效），宏偏差说明会写入 `run_meta.json` 并自动进入报告；
- `android_s3b_pre_advance.py`：读入 Slot 1 后提示人工推进到 Day 1 深夜，回车后由采集器再等待 3 秒稳定期。

宏会从 `IMB_ADB_PATH`、`IMB_ANDROID_SERIAL` 与当前活跃 viewport 计算真实像素坐标，并拒绝横竖屏或分辨率不匹配的执行；每个准备动作与参考帧比对结果写入非空的 `prepare_script.log`，卧室校验失败时保留 `prepare_failure_*.png` 且不写正式指标。半自动脚本直接读取控制台，不经 stdout 日志。交互采集示例：

```powershell
python scripts/android/run_android_bench.py --config configs/android_targets.json `
  --engine hbox_mv --workload S3a --serial <DEVICE_IP>:5555 `
  --prepare-script fixtures/macros/android_prepare.py `
  --workload-script fixtures/macros/android_s3a_loop.py
```

`S3b` 前置推进脚本结束后，正式窗口才启动，并固定写入 `save_entry: "day1_slot1_advance_to_midnight"`。若首次 3 轮触发抖动，可用 `--round-start 4 --rounds 2` 追加且不改写已有轮次。

D2 的 `save_load` 与 `night_ui_open` 以宏在实际输入动作前写出的主机单调时钟事件为起点，不再使用整个准备/回放脚本的进程启动时间；自定义宏若未写出对应事件，采集器会明确报错而不是给出膨胀的延迟值。

采集输出包含 `run_meta.json`、`summary_metrics.json`、`resource_samples.csv`、`sf_latency/`，S4 额外包含 `battery_samples.csv`。D1 的 App/Data 大小优先通过设备端 `du -sk` 实测；权限不足时改用 Android `cmd package get-package-storage-stats` 的 `code + data` 字节量，最后才使用系统缓存 `dumpsys diskstats` 并明确标注可能陈旧，不会冒充实时 `du` 结果。

## D6 内部微基准

在重构版主仓库、release 模式运行并保存完整日志：

```powershell
$env:WOLF_DATA_ROOT = '<path-to-work/Data>'
cargo test --release -p wolf-game --test m3_perf_baseline -- --nocapture *> raw_data\_retired\rust_m3_perf_baseline.log
python scripts/report/parse_rust_baseline.py --input raw_data\_retired\rust_m3_perf_baseline.log --output raw_data\_retired\rust_m3_perf_baseline.json
python scripts/report/render_report.py --input raw_data\batches `
  --out reports\_retired\d6_report `
  --rust-baseline-log raw_data\_retired\rust_m3_perf_baseline.log
```

D6 仅作为重构版内部附表，不进入跨引擎综合分。若追加轮次后离散计数或环境残差仍触发抖动门限，使用 `--jitter-note` 在报告第 5 节原样记录原因。

## 数据布局

每个单轮采样目录必须同时包含：

```text
raw_data/batches/<batch_id>/<run_id>/
├── run_meta.json
└── summary_metrics.json
```

`raw_data/`、`reports/`、`fixtures/saves/`、录屏、原始 PresentMon CSV 与本机目标配置均被 `.gitignore` 排除。示例配置不含真实机器路径或设备标识；运行时复制为 `configs/pc_targets.json` 或 `configs/android_targets.json` 后再填写。

`raw_data/_references/` 保存 D2 视觉校准参考图，`raw_data/_retired/` 隔离失效、
回归或未纳入正式聚合的历史样本；`reports/<batch_id>/` 与
`raw_data/batches/<batch_id>/` 使用同一批次名。

## 目录

```text
configs/             配置模板、评分权重与本地私有配置
docs/                权威规范、阶段性计划与本地私有文档
fixtures/macros/     PC / Android 固定交互回放宏与校准配置
fixtures/saves/      本地跨版本存档母本（不入库）
games/               被测游戏与隔离运行目录（不入库）
tools/               本机采集工具（不入库）
raw_data/batches/    正式原始采样批次（不入库）
raw_data/_references D2 视觉校准参考图（不入库）
raw_data/_retired/   失效、回归与旧口径样本（不入库）
reports/<batch_id>/  按批次归档的聚合、报告与图表（不入库）
scripts/             采集、校验、聚合和报告实现
tests/               离线单元与端到端测试
```
