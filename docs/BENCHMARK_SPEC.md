# ImoutoBench — 《妹！生活 ～単色～》跨引擎性能基准测试规范

- **套件名称**：`ImoutoBench`
- **规范版本**：v1.1
- **制定日期**：2026-12-19
- **适用范围**：重构版 `Imouto-Life-Monochrome`（Rust + Godot 4.7.2 GDExtension）与原版 PC（WOLF RPG Editor）及安卓官方移植版（HBOX RPG Maker MV）的跨引擎量化跑分对比
- **核心原则**：同平台分组、黑盒零侵入采集、场景严格可复现、原始数据全量披露
- **S1 冷启动双口径修订（2026-12-28，计分版本仍为 `1.0`）**：Android 组 Load 分改用 `latency_ms.cold_start_engine_ready`（语义参考帧锚点 + 固定片头时长交叉校验），消除原版复刻片头与无片头移植版之间的内容差异；`cold_start_tti` 保留为含片头端到端观测指标。S4 续航温控不再纳入计分，仅作观测披露。

## 1. 测试目标与对比矩阵

`ImoutoBench` 定义了一套可独立部署在专用跑分工作区的自动化测试标准，用于将重构版运行时与现有商业/原版发行物在**包体体积、启动与读档延迟、帧时间稳定性、内存与算力占用、移动端续航温控**五大维度上进行量化对比，并输出标准化的相对跑分。

### 1.1 分组对比矩阵

所有横向跑分必须严格在**同一硬件平台与操作系统内**进行，禁止将 PC 端与移动端指标混算：

| 测试组 | 基准对照组（Baseline = 100 分） | 待测重构版（Candidate） | 可选扩展对照组 |
| --- | --- | --- | --- |
| **PC 组（Windows x64）** | 原版 **WOLF RPG Editor v2.x**（`Game.exe`，32 位 C++/DxLib/D3D9） | **Imouto-Life-Monochrome**（64 位原生 Rust + Godot 4.7.2 `gl_compatibility`） | C#/.NET 重构分支（LWSMF） |
| **Android 组（arm64）** | HBOX 官方移植版 **RPG Maker MV**（Android WebView/Chromium + JS + PixiJS） | **Imouto-Life-Monochrome**（`arm64-v8a` 原生 Rust + Godot 4.7.2 `gl_compatibility`） | JoiPlay 运行 MV（如测需单独标注） |

### 1.2 公平性硬约束

1. **统一帧率上限**：三方引擎均锁定 **60 FPS**（对应 `godot/project.godot` 的 `run/max_fps=60` 与原版/MV 默认 60 FPS），关闭任何插帧、超频或第三方强解帧率插件。
2. **统一画质与窗口口径**：
   - PC 组默认在 **1024×576 原生窗口模式**下测核心基线；若额外测试全屏/高分屏无级缩放（如 1920×1080 或 2560×1440），须单独列为扩展组，不与原版定分辨率窗口混算。
   - Android 组统一全屏横屏运行，记录设备原生分辨率与系统 DPI。
3. **统一 Day 1 初始存档口径**：
   - 四端均采用 **Day 1 初始进度**，确保复现门槛最低且画面图层与事件负载一致。
   - **PC 原版、PC 重构版、Android 重构版**三端原生兼容，共用同一套 Day 1 `.sav` 存档：**Slot 1（Day 1 正常卧室）**与 **Slot 2（Day 1 深夜）**。
   - **Android HBOX 版（RPG Maker MV）**使用等价进度的 **Day 1 正常卧室 `.rpgsave`（Slot 1）**；由于 HBOX 版机制限制**无法在深夜直接存档**，Android 组在执行深夜压测（S3b）时，统一由 Slot 1 读档后经不计时的前置步骤推进至 Day 1 深夜、待画面稳定后再开启采样窗口（重构版 Android 端同样可走前置推进或直接读 Slot 2，只要采样窗口起始状态与内存预热口径一致并在 `run_meta.json` 中注明即可；推荐 Android 组双端均从 Slot 1 推进至深夜以保持内存状态完全对称）。该“无法在深夜直接存档”的限制仅属于《妹生活》HBOX MV 版；《妹相随》LWSMF 的 Android 三引擎（`lwsmf` / `lwsmf_unity` / `lwsmf_hbox`）统一读取 **2 号槽晚上卧室存档**（`slot2_evening_bedroom`）作为 S2/S3a/S3b/S4 的存档入口：S3a 在晚上卧室开/关【背包】，S3b 在晚上卧室开/关【数值/状态面板】（`night_ui_open`），不做 Slot 1 推进。
4. **黑盒零侵入**：严禁修改原版 WOLF 或 HBOX MV 的可执行文件、脚本或资源包；所有跨引擎对比指标均通过操作系统/图形层外部探针采集。

## 2. 独立工作区目录规范

建议新建独立工作区目录 `ImoutoBench/`，将测试脚本、配置、原始采样日志与生成报告解耦存放：

```text
ImoutoBench/
├── README.md                  # ImoutoBench 工作区快速上手说明
├── AGENTS.md                  # 本地编码 Agent 执行红线与验收约束
├── configs/
│   ├── pc_targets.json        # PC 组被测可执行文件路径、进程名与窗口参数
│   ├── android_targets.json   # Android 组包名、主 Activity、SurfaceFlinger 图层名
│   ├── scoring_weights.json   # 跑分归一化与权重配置
│   └── local/                 # 本机校准配置与迁移备份（不入库）
├── docs/
│   ├── BENCHMARK_SPEC.md      # 本测试规范文档
│   ├── plans/                 # 已冻结的阶段测试计划
│   └── local/                 # 工单、交接与私有草稿（不入库）
├── fixtures/
│   ├── macros/                # 固定节奏输入回放脚本（AHK / adb input 序列）
│   └── saves/                 # 按游戏线归档的存档母本（不入库）
│       ├── imouto_life/
│       └── lwsmf/
├── games/                     # 被测游戏与隔离运行目录（不入库）
├── tools/                     # PresentMon、scrcpy 等本机采集工具（不入库）
├── scripts/
│   ├── pc/
│   │   ├── run_pc_bench.py    # PC 端主控：拉起进程、调用 PresentMon + psutil 采样
│   │   └── detect_tti.py      # 基于录屏/首帧像素差分的冷启动与读档耗时提取
│   ├── android/
│   │   ├── run_android_bench.py # Android 端主控：无线 ADB 采集帧、内存、功耗、温控
│   │   └── battery_probe.py   # 电池电流/电压/温度节点自适应探测与单位校准
│   └── report/
│       ├── aggregate.py       # 原始 CSV/JSON 清洗、中位数/IQR 统计与跑分计算
│       └── render_report.py   # 输出 Markdown 报告与对比图表
├── raw_data/                  # 本机原始数据（不入库）
│   ├── batches/<batch_id>/    # 正式批次；每个单轮目录含 run_meta 与 summary_metrics
│   ├── _references/           # D2 视觉校准参考图
│   └── _retired/              # 失效、回归、校准与旧口径样本
└── reports/<batch_id>/        # 与正式 raw_data 批次同名的聚合、Markdown 与图表
```

> **版本控制边界**：`.gitignore` 必须排除受版权保护的游戏本体、`fixtures/saves/`、
> `raw_data/`、`reports/`、录屏与完整 PresentMon CSV，仅将规范、脚本、配置模板与
> 可公开的阶段性计划纳入 Git 管理。

## 3. 测试环境与噪声控制

### 3.1 PC 组环境清场与记录项

- **必录元数据**：CPU 型号、GPU 型号与驱动版本、物理内存容量与频率、Windows 版本号、显示器刷新率与缩放比例、存储介质类型（NVMe/SATA SSD）、PresentMon CLI 版本号。
- **前测清场**：
  1. 关闭高负载后台程序（尤其是 GPU 训练任务、录屏软件硬件编码冲突项、浏览器多标签页、杀毒软件实时扫描）。
  2. 电源计划锁定为「高性能」或「平衡（插电）」，全程保持一致。
  3. 明确区分**冷启动（Cold Start）**与**热启动（Warm Start）**：冷启动前需重启或使用 Sysinternals `RAMMap` 清空 Standby List；若无法清缓存，须在元数据中标注 `cache_state: "warm"`，确保所有引擎处于同一缓存状态。
  4. **管理员权限**：运行 PresentMon CLI 必须使用管理员权限终端（或将当前账户加入 `Performance Log Users` 组），避免 ETW 权限拒绝或进程名显示 `<unknown>`。

### 3.2 Android 组环境清场与记录项

- **必录元数据**：手机型号、SoC 型号、RAM 容量、Android 版本、系统 Android System WebView / Chrome 版本号（直接决定 HBOX MV 性能）、屏幕刷新率（建议锁定 60 Hz 消除动态刷新率干扰）。
- **前测清场**：
  1. 屏幕刷新率默认强制锁定 **60 Hz**，亮度手动固定为 **50%**，关闭自动亮度、自适应刷新率与厂商“游戏加速/插帧”开关。采集器在刷新率偏离 `60 ± 2 Hz` 时默认阻断；仅在命令行显式传入 `--allow-non-60hz` 时允许继续，并须在 `run_meta.json` 记录偏差。自动亮度默认告警，`--strict-env` 时阻断。
  2. 开启飞行模式（仅在无线 ADB 采样期间开启 Wi-Fi），清理全部后台应用。
  3. **功耗测试必须拔除 USB 充电线**，提前通过 `adb tcpip 5555` 切换为无线 ADB 连接，避免充电电流污染电量计读数。
  4. 每轮 S4 续航/温控测试前，静置设备使电池温度回落至 **≤ 32°C**（或记录起始温度差 ≤ 1°C）。

## 4. 六大可量化维度与采集协议

### 4.1 维度总览

| 维度编号 | 维度名称 | 核心量化指标 | 优劣方向 | 是否计入横向总分 |
| --- | --- | --- | --- | --- |
| **D1** | 静态体积与资产效率 | 安装包体积 (MB)、落盘总占用 (MB) | 越小越好 | 可选（参考项 / 独立分项） |
| **D2** | 启动与场景响应延迟 | 冷启动 TTI (ms)、读档耗时 (ms)、夜间 UI 展开耗时 (ms) | 越小越好 | 是（加载响应分） |
| **D3** | 帧率稳定性与微卡顿 | 1% Low FPS、P99 Frame Time (ms)、Max Frame Time (ms)、目标帧预算 jank 率 (%) | FPS 越大越好 / 帧时越小越好 | 是（帧稳流畅分） |
| **D4** | 系统资源占用 | 稳态/峰值 RAM 或 PSS (MB)、平均 CPU 占用 (%)、VRAM (MB) | 越小越好 | 是（资源效率分） |
| **D5** | 移动端续航与温控 | 5 分钟平均功耗 (mW)、电池温升 ΔT (°C)、后段 1% Low 保持率 (%) | 功耗温升越小越好 | 是（仅 Android 组） |
| **D6** | 引擎内部逻辑吞吐 | Headless 纯逻辑 ms/帧、等效逻辑 FPS、quad 构建耗时 (ms) | 越小越好 | 否（重构版附表） |

### 4.2 各维度详细采集规范

#### D1：静态体积与资产效率

- **PC 组**：分别统计发行安装包/压缩包字节数与解压后运行目录总字节数（含游戏数据与运行时依赖，不含用户存档）。重构版需注明使用的媒体包规格（如 `standard-lossless` / `WOLFDLT1` v2），原版注明 `Data.wolf`（约 176 MB）与散装资源状态。
- **Android 组**：统计安装包 APK 体积，以及安装并完成首次数据释放（staging）后 `adb shell dumpsys package <pkg>` 或 `du -sk` 统计的 App + Data 总磁盘占用。

#### D2：启动与场景响应延迟

由于不同引擎的“进程就绪”与“首帧可交互画面”存在明显时间差（例如 WebView 容器已启动但 JS/资源仍在白屏加载），严禁仅凭进程启动时间戳判停，统一采用**视觉首帧判定**：

- **冷启动双口径**：
  - **`cold_start_tti`（含片头端到端到达标题，观测披露项）**：
    - **起点**：PC 为 `CreateProcess` 调用时间戳；Android 为 `adb shell am start -W` 发起时间戳（同步记录系统回报的 `TotalTime` 作为辅助参考）。
    - **终点**：通过 60fps/120fps 录屏（PC 用独立低开销采集或外部高帧率拍摄，Android 用 `scrcpy` / `screenrecord`）逐帧比对预设的**标题画面稳定参考帧（ROI 区域均方误差低于阈值且连续 3 帧不变）**，计算首帧出现时间。
  - **`cold_start_engine_ready`（等效引擎冷启动耗时，Android 组 Load 评分项）**：采用**语义参考帧锚点 + 固定片头时长交叉校验**，严格黑箱：
    - 各引擎配置业务首帧锚点 `engine_ready_reference`（如 LWSMF 的 KAGURA GAMES Logo 稳定帧；HBOX / Unity 无内容片头时直接复用标题稳定参考帧）与固定片头时长 `intro_duration_ms`（LWSMF 实测 `9715 ms`，HBOX / Unity 为 `0`）。
    - 锚点耗时 $t_{\text{anchor}}$ 与端到端标题耗时 $t_{\text{title}}$ 由同一次 `d2_cold_start.mp4` 视觉匹配得出，最终取：
      $$t_{\text{engine\_cold}}=\max\big(t_{\text{anchor}},\;t_{\text{title}}-T_{\text{intro}}\big)$$
    - 交叉校验可捕获片头播放期间的后台加载/卡顿，避免“先画 Logo 后台继续加载”占便宜；同时消除 LWSMF 复刻 Windows Steam 原版片头（约 9.7 s）与 HBOX / Unity 无此片头之间的内容差异。`run_meta.json.collection.d2` 必须披露锚点帧号、时间戳、参考图、`intro_duration_ms` 与命中分支（`anchor` / `title_minus_intro`）。
- **读档耗时（Save Load Latency）**：
  - **起点**：在窗口前置与光标定位/悬停稳定等待全部完成之后、紧邻投递“确认读取 Slot 1（Day 1 正常卧室）”按键按下或鼠标按下事件前一刻记录的主机单调时钟时间戳；不得使用整个准备脚本的启动时间或光标预移动/悬停等待前的时间戳。
  - **终点**：Day 1 卧室场景稳定参考帧首次出现的时间戳。
- **重 UI 展开耗时（Night UI Latency）**：
  - **起点**：进入 Day 1 深夜后，完成窗口前置与光标定位/悬停稳定等待之后、紧邻投递首次触发夜间互动 UI 的按键按下或鼠标按下事件前一刻记录的主机单调时钟时间戳。
  - **终点**：夜间 UI 面板完整绘制完毕的首帧时间戳。
  - Android `scrcpy` 冷启动视频可能先包含竖屏桌面再旋转为目标横屏；与参考帧尺寸不一致的旋转前帧必须跳过并记录为未进入目标场景，不得拿来计算 SSIM 或终止整段分析。
  - PC D2 前置场景基线与失败留证：运行前必须确认 Day 1 槽位存档未被先前阶段写档覆盖（例如槽位 2 仍是对应深夜基线），否则前置宏会进入错误场景导致参考帧超时。若 PC D2 在超时时间内未匹配到参考帧，采集器在抛出原超时异常前必须把最后一帧完整客户区画面写入运行目录 `d2_failure_frame.png`（供区分“宏/存档导致场景错位”与“ROI/像素漂移”），不得改动参考阈值或 3 帧稳定判定来掩盖场景错误。

#### D3：帧率稳定性与微卡顿（Frame Pacing）

- **PC 组采集**：使用 **Intel PresentMon CLI**（官方 GitHub Releases 独立单文件 `PresentMon-*-x64.exe`）按进程名抓取底层 SwapChain Present 事件（兼容原版 WOLF 的 D3D9 与 Godot 的 GLES3/DXGI），导出原始逐帧 CSV。
  - 核心字段：统一以 **`msBetweenPresents`** 与 **`msBetweenDisplayChange`** 为主口径（OpenGL 应用在 PresentMon 中不完整支持 `CPUFramePacingStall` 等细分子项，不纳入对比）。
  - 计算口径：剔除采样窗口首尾各 3 秒后，基于有效帧序列计算 `Avg FPS`、`1% Low FPS`（取最慢 1% 帧耗时的均值倒数）、`P95/P99 Frame Time (ms)` 与 `Max Frame Time (ms)`。
  - Jank 口径：`jank_gt_16_67ms_pct` 与 `jank_gt_33_33ms_pct` 为 v1.1 历史兼容的 legacy 固定阈值指标（分别按 `> 16.67 ms`、`> 33.33 ms` 统计），必须保留；其中 `jank_gt_16_67ms_pct` 不可跨 60/90/120 FPS 档位直接比较。跨档位比较统一使用 `jank_gt_1_5x_budget_pct`：以目标帧预算 `frame_budget_ms = 1000 / target_fps` 为基准，严格统计 `frame_time > 1.5 × frame_budget_ms` 的帧占比，并记录 `target_fps`、`frame_budget_ms` 与 `jank_gt_1_5x_budget_threshold_ms`。`run_pc_bench.py` 的 `target_fps` 解析优先级为 `--target-fps` CLI 参数 > 配置文件顶层可选 `target_fps` > 默认 `60.0`，与显示器 `refresh_rate_hz` 完全解耦；配置中若出现该键则必须为有限正数，非法值须 fail-closed 报错。
- **Android 组采集**：
  - **首选**：**Perfetto** 抓取 `gfx`、`view`、`sched`、`freq`、`webview` trace，直接从 SurfaceFlinger `ActualTimeline` 提取每帧真实呈递间隔。
  - **轻量替代**：先通过 `adb shell dumpsys SurfaceFlinger --list` 定位游戏渲染主图层（注意 HBOX MV 需确认其 WebView/SurfaceView 实际渲染图层名称），再用 `adb shell dumpsys SurfaceFlinger --latency "<layer>"` 周期性拉取 128 帧环形缓冲区的 `desiredPresentTime` / `actualPresentTime`（纳秒时间戳）拼接去重。
  - **规避陷阱**：禁止单独使用 `dumpsys gfxinfo <pkg> framestats` 作为跨引擎帧率依据，因为 RPG Maker MV 运行在 WebView 独立合成层，UI 线程 `gfxinfo` 会漏掉 WebGL/Canvas 渲染掉帧。

#### D4：系统资源占用

- **PC 组**：使用 Python `psutil`（及 Windows PDH / `typeperf`）以 **1 Hz** 频率采集目标进程树（若存在多进程如启动器 + 子进程，须求和统计）：
  - **内存**：`Private Working Set (MB)`（核心主指标，Windows 上取进程树各进程常驻页中 `Shared == 0` 的专用工作集物理页之和，经 `NtQueryVirtualMemory(MemoryWorkingSetInformation)` 统计，与任务管理器「专用工作集 / `Working Set - Private`」及 PDH `Working Set - Private` 一致；读取失败或异常必须 fail-closed，不得回退到虚拟提交。注意 psutil 6.1.1 的 `memory_full_info().uss` 按 `!Shared || ShareCount <= 1` 计数，会把 `ShareCount == 1` 的可共享页算入，实测会高出真实专用工作集约 12.75 MB，不得替代本口径）、`Commit Size (MB)`。历史 `PrivateUsage`（私有虚拟提交，取自 `memory_full_info().private`）同时记入 `process_samples.csv` 独立列 `private_bytes_mb` 供对照；该 CSV 读取必须向后兼容缺少 `private_bytes_mb` 列的旧文件（解析为 `None`）。新采集批次 `run_meta.json.collection.ram_metric_source` 记为 `win32_working_set_shared0_pages`（历史回放不含 `private_bytes_mb` 的旧 CSV 时记为 `psutil_privateusage_legacy`），并在 `collection` 附带 `ram_private_bytes_med_mb` / `ram_private_bytes_peak_mb` 观测值（不参与核心计分公式）。缺少 `ram_metric_source` 或标记为 legacy 的历史批次，`ram_or_pss_*` 实为 `PrivateUsage` 口径，与新专用工作集口径不得无提示直接混比。
  - **CPU**：进程 CPU 占用率（按全系统 0–100% 归一化，注明逻辑核心数）。
  - **显存**：通过 Windows GPU Process Memory 计数器采集 `Dedicated Usage (MB)` 与 `Shared Usage (MB)`。
- **Android 组**：以 **0.5 Hz（每 2 秒一次）** 执行资源采样；每次先用 `dumpsys activity processes` 找出由目标包 activity/service 绑定的 `sandboxed_process` / `privileged_process` WebView 渲染 PID，再对主进程与这些关联 PID 分别执行 `dumpsys meminfo <pid>` 并求和：
  - 记录 **TOTAL PSS (MB)** 及关键分项：`Native Heap`、`Graphics`、`EGL mtrack`、`GL mtrack`、`Dalvik/ART`、`Unknown / Ashmem / WebView`（若有独立 WebView 渲染进程，须一并采集求和）。
  - 同步用 `adb shell top -b -n 2 -d 1 -o PID,%CPU,ARGS` 的最终快照记录主进程与关联 WebView PID 的归一化 CPU 占用。隔离 UID 的 Chromium 沙盒进程不能仅靠包名或 `package_uid` 筛选，也不得误汇总其他 App 的 WebView 进程。

#### D5：移动端续航与温控（Android 专属）

- **采样方式**：拔除 USB 线，通过无线 ADB 每 **2 秒** 读取电池通道。优先读取 sysfs 节点：
  - 电流：`/sys/class/power_supply/battery/current_now`
  - 电压：`/sys/class/power_supply/battery/voltage_now`
  - 温度：`/sys/class/power_supply/battery/temp`（通常为 0.1°C 整数）
- **非 root 电量计通道**：仅当 sysfs 节点全部因权限不足不可读时，允许使用 `dumpsys battery` 的 `Charge counter`（µAh）、`voltage`（mV）、`temperature`（0.1°C）与 `status`，登记为 `power_source: "dumpsys_charge_counter"`。禁止在 `Charge counter` 为 0、采样期间无净变化或靠电量百分比粗估时产出功耗数据。
- **单位与符号校准**：运行前必须通过 `battery_probe.py` 验证当前机型 `current_now` 的量纲（µA 或 mA）与放电正负号约定，统一换算为瞬时功耗：
  $$P(t) = |I(t)| \times V(t) \quad (\text{单位：mW})$$
- **`dumpsys_charge_counter` 换算**：在完整采样窗口内使用首尾 `Charge counter` 净消耗与各次读数平均电压：
  $$P_{\mathrm{avg}} = \frac{(Q_{\mathrm{start}} - Q_{\mathrm{end}}) \times \bar{V} \times 3.6}{t_{\mathrm{seconds}}}$$
  其中 `Q` 为 µAh、`V` 为 V、`t` 为秒，结果单位为 mW。该通道存在电量计步进量化（本机实测约 8 mAh）及系统更新延迟；桌面静置基线至少采集 120 秒并在 `power_diagnostics.idle_power_duration_seconds` 如实记录。正式 S4 窗口为 300 秒（5 分钟），报告须同时披露短窗带来的步进量化不确定度以及不覆盖超过 5 分钟的长时热降频。不得将该通道与 sysfs 瞬时功耗样本混用。
- **核心输出**：
  - 5 分钟平均整机功耗 $\bar{P}$ (mW)（扣除同亮度同飞行模式下的桌面静置底噪功耗 $P_{\text{idle}}$，同时保留“整机绝对功耗”与“净增量功耗”两列）。
  - 电池温升 $\Delta T = T_{\text{end}} - T_{\text{start}}$ (°C) 与峰值温度 $T_{\max}$ (°C)。
  - 温控衰减比：将 300 秒正式窗口对半分为前 150 秒与后 150 秒，计算后 150 秒 1% Low FPS / 前 150 秒 1% Low FPS。

#### D6：重构版内部微基准（附表）

直接复用主仓库现有 headless 性能基线入口，作为重构版底层引擎算力天花板的补充证明：

```bash
WOLF_DATA_ROOT=<path/to/Data> cargo test --release -p wolf-game --test m3_perf_baseline -- --nocapture
```

记录场景 A（boot→标题）、B（读档卧室）、C（CE251 就寝）、D（CE245 菜单）、E（夜间互动 UI）、F（引擎空转地板）的中位 `ms/帧`、等效 FPS 及 `picture_quads` / `tile_quads` / `text_quads` 耗时。注意注明本次运行为 `--release`（区别于 `docs/milestones/M4_PERF.md` 中的 debug/test 基线）。

## 5. 标准化测试剧本（Workloads）

每个引擎版本必须完整执行以下固定场景。**S1、S2（Load 场景）默认/推荐执行 5 轮，S3a、S3b 默认执行 3 轮**（每轮彻底重启进程），取各轮**中位数（Median）**作为最终成绩；**S4 执行 2 轮**取均值（需间隔充分降温）。

PC `run_pc_bench.py` 支持以下测试档位。只有 `release` 档满足正式发布、发版验收与跨引擎榜单口径；`probe` 和 `fast` 仅用于探活与开发迭代，不得作为正式榜单结果发布。

| 档位 | S1 | S2 | S3a | S3b | 用途 |
| --- | ---: | ---: | ---: | ---: | --- |
| `probe` | 1 | 1 | 1 | 1 | 打包/环境变更后的链路探活 |
| `fast` | 3 | 3 | 2 | 2 | 常规性能优化迭代回归 |
| `release` | 5 | 5 | 3 | 3 | 发版候选和最终正式验收 |

抖动加测门控只检查当前 `(platform_group, workload_id)` 实际参与计分的指标（含 `ratio_deficit` / `excess_over_floor` 使用的 `pace_metric`）：仅当指标同时满足**极差 `max - min` 大于 `jitter_abs_deadbands` 对应绝对死区**且**极差/中位数超过 15%**（或中位数为 0 且存在非零极差）时，才追加 2 轮并标记环境抖动告警。`max - min <= deadband` 时不判抖动。非计分观测指标超过相对阈值时仅记入 `observational_jitter_metrics` 并在报告附注中披露，不触发强制加测。

| 剧本 ID | 场景名称 | 适用平台 | 前置存档入口 | 有效采样时长 | 操作序列与观测重点 |
| --- | --- | --- | --- | --- | --- |
| **S1** | 冷启动 + 标题空载 | PC / Android | 无 | 启动阶段 + 30s | 杀进程 → 计时启动至标题首帧稳定（测 TTI）→ 静置 30s（测内存地板、空载 CPU、空载帧稳） |
| **S2** | Day 1 卧室读档 + 稳态 | PC / Android | **Slot 1**（Day 1 正常卧室） | 读档阶段 + 60s | 标题进读档 → 读取 Slot 1 并计时至卧室首帧稳定 → 静置 60s（测读档延迟、稳态 RAM/PSS、VRAM） |
| **S3a** | 白天卧室高频交互压测 | PC / Android | **Slot 1**（Day 1 正常卧室） | 60s | 读档进卧室稳定后，按固定脚本每 2 秒循环：打开主菜单 → 切换页签 → 触发日常对话/翻页 → 返回卧室（测常规交互 1% Low FPS、P99 帧时间与峰值内存） |
| **S3b** | 深夜互动 UI 压测 | PC / Android | PC 组：**Slot 2**（Day 1 深夜）；Android 组《妹生活》HBOX：**Slot 1 推进至深夜**（推进阶段不计时）；LWSMF Android 三引擎：直接读 **2 号槽**（`slot2_evening_bedroom`）晚上卧室存档并在晚上卧室开/关【数值/状态面板】 | 60s | 进入 Day 1 深夜画面稳定 3 秒后开启采样，反复触发/操作/关闭夜间互动 UI（测全作最重 UI 合成负载下的展开耗时、1% Low FPS、P99/Max 帧耗时与 GC/解码毛刺） |
| **S4** | 连续巡航续航与温控 | Android | **Slot 1**（Day 1 正常卧室） | 300s（5 分钟） | 无线 ADB 拔线状态，从 Slot 1 进入卧室后持续运行 5 分钟（静置或固定节奏交互），采样电池功耗、温升与后段帧率衰减 |

PC S1 必须在**同一个游戏进程实例**内完成冷启动、TTI 检测、稳定确认和随后 30 秒稳态采样，不得先启动一个进程测 TTI、再启动第二个进程采指标。采集器在启动目标前开启 PresentMon，并以 `--qpc_time` 保留 QPC 时基；首个连续稳定标题帧用于计算 TTI，连续匹配帧完成确认的时刻作为稳态窗口起点。正式帧指标只纳入确认时刻之后的 PresentMon 帧，资源指标只纳入同一时刻之后的进程树样本；两者均持续到确认后满 30 秒。启动阶段帧和内存样本仍保留在原始 CSV 中供诊断，但不得进入 S1 的 `frame_pacing` 或 `resources`。

PC S1 的 `run_meta.json.collection` 必须记录 `tti_timestamp`、`sample_start_timestamp`、`sample_end_timestamp`（各含 `monotonic_ns`、`qpc_ticks`、`qpc_frequency_hz`）以及实测 `steady_state_seconds`。新批次以 `presentmon_window_mode = "qpc"` 和 `presentmon_trim_seconds = 0` 标识事件驱动窗口；历史批次的固定 3 秒裁剪字段仍保持可读与可校验，不得改写或补造时间戳。

### 5.1 S3c 长时切图回落 / 快进高压观测（非计分草案）

S3c 是预留给后续版本的**非计分观测场景**，不进入 `configs/scoring_weights.json`，不影响现有 PC/Android 正式批次与 `spec_version = "1.1"` 原始采集目录的兼容性。

- **目标**：观察长时高频交互下的内存增长趋势、1% Low FPS 衰减以及退出高压后内存是否回落。
- **执行方式**：连续 180 秒执行高频切图 + 对话快进，或完成 10 次 `S2 ↔ S3b` 场景循环（二选一，须在元数据中注明）。
- **采样**：每 10 秒采样一次 `ram_mb` 与 `1% Low FPS`。
- **输出**：
  - `ram_slope_mb_per_min`：对采样时间与 `ram_mb` 做线性回归得到的每分钟内存斜率（MB/min）。
  - `post_reclaim_ram_mb`：高压阶段结束后切回标题或低负载场景并稳定 10 秒后的内存读数（MB）。
- **约束**：仅观测、不计分、不触发抖动加测门控。本轮只在本规范定义草案，不修改 `schema.py` 现有必填字段；未来若正式纳入，应以可选观测扩展字段或新 schema 版本落地，继续兼容既有 `raw_data/`。

## 6. 原始数据与汇总 Schema 规范

所有采集脚本在 `raw_data/batches/<batch_id>/<run_id>/` 下必须输出统一格式的
元数据与汇总 JSON，确保 `aggregate.py` 与 `render_report.py` 可以跨引擎自动对齐。

### 6.1 `run_meta.json`（单次运行元数据）

```json
{
  "suite": "ImoutoBench",
  "spec_version": "1.1",
  "run_id": "20261219_170000_android_ilm_s3b_r1",
  "timestamp_utc": "2026-12-19T08:00:00Z",
  "platform_group": "android",
  "engine_id": "imouto_life_monochrome",
  "engine_version": "v0.1.4-6e342038",
  "workload_id": "S3b",
  "save_entry": "day1_slot1_advance_to_midnight",
  "round_index": 1,
  "cache_state": "cold",
  "device": {
    "model": "[Device Model]",
    "soc_or_cpu": "[CPU / SoC]",
    "gpu": "[GPU]",
    "ram_gb": 16,
    "os_version": "[OS Version]",
    "webview_version": "[WebView Version or null]",
    "display_resolution": "2400x1080",
    "refresh_rate_hz": 60,
    "brightness_pct": 50
  }
}
```

PC 组正式采集若 PresentMon 报告 ETW 丢事件，必须在 `run_meta.json` 顶层记录可选的 `presentmon_lost_etw_events`（非负整数，为 `presentmon.log` 中所有 `warning: N ETW events were lost.` 的累计值）。历史批次和 Android 批次可缺省该字段，不得导致 Schema 校验失败。PC 配置以 `presentmon_lost_etw_events_limit`（默认 `0`，严格失败）控制门禁；超过阈值时正式采集必须非零退出并保留现场，不得生成可计分汇总。

PC 组在 PresentMon、目标进程及辅助采样器全部结束后，必须先原子落盘 `capture_state.json` 并登记原始 CSV 的大小与 SHA-256，再进入解析和汇总。解析、资源统计与 VRAM 对齐必须在独立 Python 子进程中执行，请求和结果分别保存为 `analysis_request.json`、`analysis_result.json`，子进程标准输出与原生崩溃诊断保存在 `analysis_worker.log`。状态至少区分 `capture_complete`、`capture_rejected`、`analysis_pending`、`analysis_failed`、`analysis_complete` 与 `run_complete`。

PC 组 `collection` 段可记录可选的 `run_profile`（`"probe"`、`"fast"` 或 `"release"`）。历史批次缺少该字段时仍须正常校验；未传 `--profile` 的兼容调用也可缺省该字段。PC 组 `collection` 的 `ram_metric_source`（`"win32_working_set_shared0_pages"` 或历史回放的 `"psutil_privateusage_legacy"`）标识 `private_working_set_mb` / `ram_or_pss_*` 的内存口径版本，`ram_private_bytes_med_mb` 与 `ram_private_bytes_peak_mb` 为可选 `PrivateUsage` 对照观测字段。

同一批次目录（即同一 `output_root`）内严禁混入不同 `target_fps`（60/90/120）的 run。采集器必须在启动目标前校验既有 `run_meta.json` 的 `collection.presentmon_target_fps`（缺失时回退读取 `summary_metrics.json.frame_pacing.target_fps`），发现冲突即 fail-closed；聚合器读取时也必须校验。向既有批次追加轮次时，`--round-start` 只能用于 `presentmon_target_fps` 完全一致的批次。

若分析子进程异常退出（包括 Windows `0xC0000005`），运行器必须记录退出码与非零失败、保留原始采集/检查点/请求/日志，并且不得写出可计分 `summary_metrics.json`，也不得覆盖该 run 目录后重试。历史批次缺少上述可选审计文件时仍应正常读取和校验。

稳态场景（`S2`、`S3a`、`S3b`）若窗口失焦等原因导致 `avg_fps < 0.80 * target_fps`，采集器必须将该轮标记为 `capture_rejected`，禁止写出 `run_meta.json` 与 `summary_metrics.json`，并在清理全部子进程和文件句柄后把 run 移入 `<output_root>/_quarantine/<run_id>/`。聚合器必须忽略 `_quarantine/` 与 `_task_state*` 子树，不得把隔离数据纳入结果。

Android `collection` 段必须保留采集环境与实际通道证据，至少包括：

```json
{
  "collection": {
    "android_environment": {
      "refresh_rate_hz": 60,
      "brightness_mode": "manual"
    },
    "environment_deviations": {
      "non_60hz_allowed": false,
      "automatic_brightness_allowed": false
    },
    "d2_capture_backend": "scrcpy",
    "power_source": "dumpsys_charge_counter",
    "power_diagnostics": {
      "idle_power_duration_seconds": 120,
      "charge_counter": {
        "consumed_uah": 240000,
        "avg_voltage_v": 3.91,
        "avg_power_mw": 1040.0
      }
    }
  }
}
```

若使用 `dumpsys_charge_counter`，精度披露必须写明 µAh/mV/0.1°C 原始单位、电量计步进量化、基线长度及温度来源；若使用 `--allow-non-60hz` 或非手动亮度，必须在 `environment_deviations` 中保留偏差标记，不得用 60 Hz/手动亮度默认值覆盖实际采集环境。

### 6.2 `summary_metrics.json`（清洗后的单轮指标）

```json
{
  "suite": "ImoutoBench",
  "run_id": "20261219_170000_android_ilm_s3b_r1",
  "storage": {
    "package_mb": null,
    "installed_total_mb": null
  },
  "latency_ms": {
    "cold_start_tti": null,
    "cold_start_engine_ready": null,
    "save_load": null,
    "night_ui_open": null
  },
  "frame_pacing": {
    "sample_frames": 3590,
    "avg_fps": 59.94,
    "low_1pct_fps": 57.8,
    "p95_frame_ms": 16.9,
    "p99_frame_ms": 17.4,
    "max_frame_ms": 21.3,
    "jank_gt_16_67ms_pct": 0.8,
    "jank_gt_33_33ms_pct": 0.0,
    "jank_gt_1_5x_budget_pct": 0.0,
    "target_fps": 60.0,
    "frame_budget_ms": 16.666666666666668,
    "jank_gt_1_5x_budget_threshold_ms": 25.0
  },
  "resources": {
    "ram_or_pss_median_mb": 142.5,
    "ram_or_pss_peak_mb": 168.0,
    "vram_median_mb": null,
    "cpu_avg_pct": 6.4
  },
  "power_thermal": {
    "duration_sec": 300,
    "avg_power_mw": 1450.0,
    "net_power_mw": 980.0,
    "temp_start_c": 30.2,
    "temp_end_c": 34.1,
    "temp_delta_c": 3.9,
    "temp_peak_c": 34.4,
    "late_1pct_fps_ratio": 0.99
  }
}
```

`frame_pacing` 中的 `jank_gt_1_5x_budget_pct`、`target_fps`、`frame_budget_ms` 与 `jank_gt_1_5x_budget_threshold_ms` 为 v1.1 可选扩展字段，统一校验器对历史批次与 Android 批次允许缺省；存在时必须满足数值范围校验。`jank_gt_16_67ms_pct` 与 `jank_gt_33_33ms_pct` 为 legacy 固定阈值指标，其中 `jank_gt_16_67ms_pct` 不可跨 60/90/120 FPS 档位直接比较。

## 7. 跑分归一化与综合评分算法

`ImoutoBench` 计分模型定版为 **`scoring_version = "1.0"`**，采用**四种归一化模式 + 对称区间截断 + 几何平均**。采集协议版本与计分算法版本相互独立：`spec_version` 保持 `1.1`，`scoring_version` 标识计分模型。代码与配置只定义 `1.0` 规则，不保留其他计分版本分支。唯一配置来源为 `configs/scoring_weights.json`（LWSMF 专用对照配置 `configs/scoring_weights_lwsmf.json`）。

### 7.1 单项得分换算（四种归一化模式）

在每个平台分组内，将基准引擎的中位数记为 $B$，候选引擎的中位数记为 $C$（例如 PC 组基准 `wolf_original`、候选 `imouto_life_monochrome`，以各配置 `baseline_engines` / `candidate_engine_id` 为准）。所有 `mode`、`delta`、`gamma`、`direction`、`pace_metric` 与 `target_fps` 均由计分配置提供：

1. **`ratio_deficit`（1% Low 稳定比缺口，`direction: "lower"`）**
   同步读取同组同场景的 `frame_pacing.avg_fps` 为 $A_B$、$A_C$，目标帧率为 $F_0$（默认 `target_fps = 60.0`，有批次显式目标帧率时按批次值计）：

   $$R(x,A)=\operatorname{clamp}\!\left(\frac{x}{\max(A,F_0)},0,1\right),\quad D(x,A)=1-R$$
   $$S_{\text{raw}}=100\left(\frac{D(B,A_B)+\delta}{D(C,A_C)+\delta}\right)^\gamma$$

   `max(avg_fps, target_fps)` 消除平均帧率高于目标帧率的红利，也禁止通过故意降速提高稳定比。

2. **`excess_over_floor`（P99 / Max 帧时超调，`direction: "lower"`）**
   读取平均帧率并扣除由帧率和目标帧率共同决定的名义帧时地板，只比较超调量：

   $$t_{\text{nom}}(A)=\min\!\left(\frac{1000}{\max(A,1)},\frac{1000}{F_0}\right)$$
   $$E(x,A)=\max(0,x-t_{\text{nom}}(A))$$
   $$S_{\text{raw}}=100\left(\frac{E(B,A_B)+\delta}{E(C,A_C)+\delta}\right)^\gamma$$

3. **`damped_lower`（越低越优指标的阻尼幂律，`direction: "lower"`）**
   用于加载延迟、内存、VRAM、CPU 占用、功耗与温升等指标，带平滑底噪 $\delta$ 与阻尼指数 $\gamma$：

   $$S_{\text{raw}}=100\left(\frac{\max(B,0)+\delta}{\max(C,0)+\delta}\right)^\gamma$$

4. **`deficit_from_one`（满值 1.0 缺口比，`direction: "higher"`）**
   专用于越高越优、满值为 $1.0$ 的比率指标（当前默认配置无指标使用该模式）。先将输入截断到 $[0,1]$ 区间，再按缺口 $D=1-R$ 计分：

   $$R'_B=\operatorname{clamp}(B,0,1),\quad R'_C=\operatorname{clamp}(C,0,1)$$
   $$S_{\text{raw}}=100\left(\frac{1-R'_B+\delta}{1-R'_C+\delta}\right)^\gamma$$

   比率越接近 $1.0$（缺口越小）得分越高；报告中归一化基数以缺口形式展示为 `D_B` 与 `D_C`。配置校验要求 `deficit_from_one` 项的 `direction` 必须为 `"higher"`。

四种模式统一钳制到对称区间：

$$S=\operatorname{clamp}(S_{\text{raw}},S_{\min},S_{\max}),\quad [S_{\min},S_{\max}]=[25,400]$$

其中 $25\times400=100^2$，保证未触界与触界后的乘除互易对称性；报告必须分别披露“触上限”与“触下限”单项。

### 7.2 默认计分指标与参数（PC 16 项 / Android 15 项）

- **PC 组**：共 **16 项**计分指标（`load` 3 + `smoothness` 8 + `efficiency` 5）。
- **Android 组**：共 **15 项**计分指标（`load` 3 + `smoothness` 8 + `efficiency` 4）。S4 续航/温控采集仅作观测披露，不纳入计分。

| 平台 | 子项 | 指标 ID（场景） | 模式 | `delta` | `gamma` | 方向 |
| --- | --- | --- | --- | ---: | ---: | --- |
| PC | load | `s1_cold_start_tti`（S1，`latency_ms.cold_start_tti`） | `damped_lower` | 50.0 | 0.8 | lower |
| Android | load | `s1_cold_start_tti`（S1，`latency_ms.cold_start_engine_ready`） | `damped_lower` | 50.0 | 0.8 | lower |
| PC / Android | load | `s2_save_load`（S2） | `damped_lower` | 50.0 | 0.8 | lower |
| PC / Android | load | `s3b_night_ui_open`（S3b） | `damped_lower` | 30.0 | 0.8 | lower |
| PC / Android | smoothness | `s3a_low_1pct_fps`（S3a） | `ratio_deficit` | 0.02 | 0.55 | lower |
| PC / Android | smoothness | `s3b_low_1pct_fps`（S3b） | `ratio_deficit` | 0.02 | 0.55 | lower |
| PC / Android | smoothness | `s2_p99_frame_ms`（S2） | `excess_over_floor` | 0.5 | 0.55 | lower |
| PC / Android | smoothness | `s3a_p99_frame_ms`（S3a） | `excess_over_floor` | 0.5 | 0.55 | lower |
| PC / Android | smoothness | `s3b_p99_frame_ms`（S3b） | `excess_over_floor` | 0.5 | 0.55 | lower |
| PC / Android | smoothness | `s3a_jank_1_5x_pct`（S3a，`jank_gt_1_5x_budget_pct`） | `damped_lower` | 1.0 | 0.55 | lower |
| PC / Android | smoothness | `s3b_jank_1_5x_pct`（S3b，`jank_gt_1_5x_budget_pct`） | `damped_lower` | 1.0 | 0.55 | lower |
| PC / Android | smoothness | `s3b_max_frame_ms`（S3b） | `excess_over_floor` | 4.0 | 0.45 | lower |
| PC | efficiency | `s2_ram_median_mb`（S2） | `damped_lower` | 16.0 | 0.7 | lower |
| PC | efficiency | `s3b_ram_peak_mb`（S3b） | `damped_lower` | 16.0 | 0.7 | lower |
| PC | efficiency | `s3b_vram_median_mb`（S3b，`vram_median_mb`） | `damped_lower` | 64.0 | 0.6 | lower |
| PC | efficiency | `s3a_cpu_avg_pct`（S3a）、`s3b_cpu_avg_pct`（S3b） | `damped_lower` | 0.5 | 0.7 | lower |
| Android | efficiency | `s2_ram_median_mb`（S2）、`s3b_ram_peak_mb`（S3b，TOTAL PSS） | `damped_lower` | 16.0 | 0.7 | lower |
| Android | efficiency | `s3a_cpu_avg_pct`（S3a）、`s3b_cpu_avg_pct`（S3b） | `damped_lower` | 1.0 | 0.7 | lower |

`ratio_deficit` 与 `excess_over_floor` 的 `pace_metric` 均为 `frame_pacing.avg_fps`、`target_fps` 配置值为 `60.0`（算分代入批次有效目标帧率）。内存指标路径保持 `resources.ram_or_pss_median_mb` 与 `resources.ram_or_pss_peak_mb`；在 PC 上它们承载 `Shared == 0` 真专用工作集口径（见 7.4 混批门禁），在 Android 上承载 TOTAL PSS。具体数值以配置文件和聚合产物中的配置 SHA-256 为准。

### 7.3 子项分与综合总分

每个子项的得分为其包含指标计分的等权几何平均；综合总分为各子项得分的加权几何平均：

$$\text{ImoutoBench Score} = \exp\left(\frac{\sum_k w_k \ln(\text{SubScore}_k)}{\sum_k w_k}\right)$$

| 子项类别 | 包含指标范围 | PC 组权重 | Android 组权重 |
| --- | --- | ---: | ---: |
| **加载响应分（Load）** | `s1_cold_start_tti`（PC 用 `cold_start_tti`、Android 用 `cold_start_engine_ready`）、`s2_save_load`、`s3b_night_ui_open` | 30%（0.30） | 1/3（0.333333） |
| **帧稳流畅分（Smoothness）** | S3a/S3b 1% Low、S2/S3a/S3b P99、S3a/S3b 1.5×预算 Jank、S3b Max 帧耗时（共 8 项） | 40%（0.40） | 40%（0.40） |
| **资源效率分（Efficiency）** | PC：S2/S3b RAM、S3b VRAM、S3a/S3b CPU（5 项）；Android：S2/S3b PSS、S3a/S3b CPU（4 项） | 30%（0.30） | 4/15（0.266667） |

> 说明：静态体积（D1）、内部微基准（D6）、S4 续航温控指标与运行时内存净增量（`S2 RAM/PSS 中位数 - S1 RAM/PSS 中位数`、`S3b RAM/PSS 峰值 - S1 RAM/PSS 中位数`）仅作独立对比或观测披露，不混入性能总分。

### 7.4 抖动门控、绝对死区与内存口径混批门禁

- **计分指标集合**：由计分配置中各平台组、子项、场景的 `metric` 与 `pace_metric` 自动汇总。仅该集合内的指标可触发 `jitter_warning = true` 与强制加测门控。
- **绝对死区 `jitter_abs_deadbands`**：按扁平指标路径配置最小绝对极差；当 `max - min <= deadband` 时，即使相对极差超过 `jitter_threshold`（默认 `0.15`）也不判抖动。默认死区列表：

| 指标路径 | 绝对死区 |
| --- | ---: |
| `frame_pacing.avg_fps` | 0.5 |
| `frame_pacing.low_1pct_fps` | 0.8 |
| `frame_pacing.p99_frame_ms` | 0.3 |
| `frame_pacing.max_frame_ms` | 4.0 |
| `frame_pacing.jank_gt_1_5x_budget_pct` | 0.5 |
| `latency_ms.cold_start_tti` | 15.0 |
| `latency_ms.cold_start_engine_ready` | 15.0 |
| `latency_ms.save_load` | 10.0 |
| `latency_ms.night_ui_open` | 8.0 |
| `resources.ram_or_pss_median_mb` | 8.0 |
| `resources.ram_or_pss_peak_mb` | 10.0 |
| `resources.vram_median_mb` | 24.0 |
| `resources.cpu_avg_pct` | 0.15 |

- **观测指标披露**：不在计分集合内的指标超过相对阈值时记入 `observational_jitter_metrics`，在报告“抖动告警”章节折叠附注展示，不触发强制加测。
- **PC 内存口径混批 fail-closed 门禁**：PC 内存口径由 `run_meta.json.collection.ram_metric_source` 标识。`aggregate.py` 在聚合 PC 组轮次前检查该字段：同一聚合集合内（含基线与候选两端之间）所有 PC 记录的 `ram_metric_source` 必须统一；若同时出现 `win32_working_set_shared0_pages` 与其他口径（如 `psutil_privateusage_legacy`）或缺失该字段的记录，必须抛出 `ScoringError` 拒绝混算（CLI 退出码非 0 且不写出聚合 JSON）。整组统一为 `win32_working_set_shared0_pages`（如测试合成样本明确统一声明该口径）或统一为单一旧口径标记时方可聚合，但旧口径批次不得与新口径批次混在同一计分聚合集合内。
- **运行时内存净增量**：报告展示 `S2 ram_median_mb - S1 ram_median_mb` 与 `S3b ram_peak_mb - S1 ram_median_mb`，用于剥离引擎冷启动进程基线，仅作观测披露，不计入总分。

## 8. 常见避坑清单与发布披露要求

### 8.1 测量失真避坑清单

1. **Windows 缓存污染**：连续测同一程序两次，第二次加载因 OS 文件缓存命中会快数倍；冷启动对比必须统一缓存状态。
2. **PresentMon 权限与 OpenGL 口径**：PresentMon CLI 需在管理员权限下运行，否则可能无法解析 `--process_name`；OpenGL 应用仅采信 `msBetweenPresents` / `msBetweenDisplayChange`。采集器必须按 UTF-16LE（BOM）/UTF-8 正确读取 `presentmon.log`，累计 `warning: N ETW events were lost.` 并在进入计分前执行上述 fail-closed 门禁。
3. **DPI 与分辨率错配**：Windows 125%/150% 缩放下，原版 WOLF 可能被系统位图拉伸，而 Godot 启用 `allow_hidpi=true` 原生高分渲染；测核心基线时须统一记录实际渲染分辨率。
4. **Android `gfxinfo` 漏帧**：绝对不要拿 `gfxinfo` 的结果直接对比 Godot 与 HBOX MV，必须使用 SurfaceFlinger 合成层时间戳或 Perfetto。
5. **USB 供电干扰功耗**：插着数据线读 `current_now` 得到的是充放电净电流而非真实耗电，S4 场景必须纯电池 + 无线 ADB。
6. **系统 WebView 版本漂移**：Android 端测试跨天进行时，若系统自动更新了 WebView，可能导致 HBOX MV 成绩变化，须锁定并在 `run_meta.json` 记录 WebView 版本号。
7. **S3b 前置推进隔离**：Android 组《妹生活》HBOX 由 Slot 1 推进至 Day 1 深夜的过程严禁混入帧率与耗时统计，必须等深夜画面稳定 3 秒后再启动 60s 采样窗口；LWSMF Android 三引擎直接读 2 号槽晚上卧室存档并在晚上卧室开/关【数值/状态面板】，无前置推进阶段。
8. **跨帧率混批**：60/90/120 FPS 必须使用独立批次目录。采集器与聚合器发现同一组内存在多个显式 `target_fps`、历史缺省 60 FPS 与非 60 FPS 混用，或候选/基线帧率不一致时，必须拒绝采集或算分。
9. **失焦低帧污染**：稳态场景低于目标帧率 80% 时，该轮必须拒绝并隔离到 `_quarantine/`，不得写入可计分汇总；开发期发现失焦或重试耗尽后必须停止后续无效长跑。

### 8.2 报告发布必备披露项

任何对外发布（GitHub README、Release Notes 或社区测评）的 `ImoutoBench` 跑分结果，必须同时附带以下四项，缺一不可：

1. **完整软硬件环境表**（含 OS、驱动/WebView 版本、屏幕亮度与刷新率）。
2. **原始实测中位数与波动范围**（3 轮的中位数 + 最小/最大值，禁止只放归一化总分）。
3. **测试脚本与配置版本号**（对应的 Git commit hash 或 `scoring_weights.json` 摘要）。
4. **已知偏差声明**（含 S3b 存档入口差异说明、任何音画或温控降频异常记录，以及 jank 口径声明：`jank_gt_16_67ms_pct` 为 legacy 固定阈值指标，不可跨 60/90/120 FPS 档位直接比较；跨档位须同时披露 `jank_gt_1_5x_budget_pct` 与 `target_fps`）。
