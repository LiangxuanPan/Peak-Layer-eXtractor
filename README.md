# Peak Layer eXtractor

**Peak Layer eXtractor（PLX）** 是面向 HPLC / LC-MS 色谱数据的桌面分析工具，用于峰识别、峰面积积分、内标校正、标准曲线定量和批量结果汇总。

PLX 使用指数修正高斯（EMG/BEMG）分层模型拟合对称峰、重叠峰、拖尾峰和前伸峰。它支持单条色谱快速检查，也支持多样本、多组分的 Results Table 定量流程。所有数据处理在本机完成，原始数据不会上传。

完整的界面操作、参数解释、算法规则、故障排查和代码索引见：[使用说明书.md](使用说明书.md)。

## 主要功能

- 读取 mzML、HPLC 文本导出，以及 Thermo `.raw`、AB SCIEX `.wiff`、Waters `.raw`、Agilent/Bruker `.d` 原始数据。
- 在本机使用 ProteoWizard 将原始文件转换为 mzML，并按源文件路径、大小和修改时间复用缓存。
- 自动进行基线扣除、可选平滑、峰识别、分窗和多峰 EMG 拟合。
- 对拟合分量进行秒轴数值积分，峰面积单位为**强度 × 秒**（counts 检测器即 `Counts·s`）。
- 单条色谱分析：调整分析窗口、检测阈值和拟合参数，查看交互式图表与拟合峰表。
- Results Table：支持 Standard / QC / Unknown、浓度级别、内标、标准曲线、批量积分和统计。
- 每个 component 可单独设置保留时间窗口、检测参数、拟合参数、内标和回归模型。
- 提供 Results Table、Peak Review、Calibration Curve、Statistics 四个结果视图。
- 导出 UTF-8 BOM CSV、PNG 图表和交互式 HTML 图表；定量方法保存为 JSON。

## 安装与启动

### 系统要求

- Python **3.10–3.12**（推荐 3.12）
- Windows 10/11、macOS 或 Linux
- 转换 Thermo、AB SCIEX、Waters、Agilent 或 Bruker 原始数据需要 ProteoWizard
- 读取 mzML 需要 `pyteomics`；使用 Numpress 压缩的 mzML 还需要 `pynumpress`
- Windows 内嵌图表需要 WebView2 Runtime；不可用时图表会自动在默认浏览器打开，分析和导出功能不受影响

### 安装依赖

在项目目录打开终端：

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

`requirements.txt` 适用于所有平台，Windows 专用依赖会根据 `sys_platform == "win32"` 自动安装。macOS / Linux 也可运行：

```bash
bash setup.sh
```

如果使用项目自带的 conda 环境：

```bash
conda activate mzml-env
```

### 启动

```bash
python main.py
# 或
python -m plx
```

首次启动时没有数据，参数面板和分析按钮变灰是正常状态。先使用 **File → Open data…** 打开数据。

### Windows 免安装版

安装 PyInstaller 后，在项目目录运行：

```bash
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --clean PeakLayerExtractor.spec
```

生成 `dist\PeakLayerExtractor.exe`。单文件版首次启动需要解包，约 15–20 秒。若需要更快启动，可构建文件夹版：

```bash
python -m PyInstaller --noconfirm --clean PeakLayerExtractor_onedir.spec
```

生成 `dist\PeakLayerExtractor\`，分发时必须复制整个文件夹，不能只复制 exe。

## 快速开始

### 单条色谱分析

1. 选择 **File → Open data…**（Ctrl+O），打开文件、文件夹或已转换数据。
2. 在 **1 · Analysis window** 设置 **Start / End**（分钟），点击 **Update**（F5）。
3. 检查自动填入的 **Prominence (%)** 和 **Height (%)**，按需调整后点击 **Identify peaks**。
4. 检查自动生成的 Center variation、Sigma 和 Gamma；必要时调整，前伸峰勾选 **Fronted peaks**。
5. 点击 **Fit peaks**，在图表和 Fitted peaks 表中检查峰顶、面积、S/N 和拟合质量。
6. 用 **Quick switch** 切换同一数据集中的样本或离子对；需要图片时使用图表工具栏的相机按钮。

```text
打开数据 → 设置窗口 → Update → Identify peaks → 调整/复核 → Fit peaks
```

三个参数分组按顺序启用：未加载数据时不能设置窗口；未 Update 时不能识别峰；未 Identify 时不能拟合峰。

### 多样本、多组分定量

批量定量必须先让原始数据通过 PLX 的转换流程并进入缓存，然后：

1. **File → New Results Table…**（Ctrl+N）打开五页向导。
2. **Select Samples**：选择数据集和样品，标记 Standard / QC / Unknown，并设置浓度级别。
3. **Create / Choose Method**：新建方法，或通过 **Load method…** 载入 JSON 方法。
4. **Select Representative Sample**：选择用于调参的代表样品。
5. **Define Components**：添加色谱/离子对作为 component，设置名称、内标和保留时间窗口。
6. **Define Integration**：逐个 component 调整窗口、检测和拟合参数，点击 **Use chart settings** 保存。
7. 在 **Regression** 中设置 Fit 和 Weighting，点击 **Finish** 运行整批。

运行过程中可点击 **Stop run**；已生成的结果行会保留。详细向导说明见《使用说明书》第 6 章。

## 数据格式与原始文件转换

| 数据类型 | 形式 | 说明 |
| --- | --- | --- |
| HPLC 文本 | `.txt` / `.csv` | 默认跳过 42 行，第 2 列为时间，第 4 列为信号 |
| mzML | `.mzML` / `.mzml` | 可包含多条色谱或离子对 |
| Thermo | `.raw` 文件 | 自动转换为 mzML |
| AB SCIEX | `.wiff`（同目录 `.wiff.scan` 自动带上） | 可能包含多个样本 |
| Waters | `.raw` 文件夹 | 使用 **Open folder…**，可一次转换整个采集文件夹 |
| Agilent / Bruker | `.d` 文件夹 | 使用 **Open folder…** |

样本名取文件名或文件夹名。转换在本机完成，不修改原始文件：

- Windows 缓存目录：`%LOCALAPPDATA%\PeakLayerExtractor\mzML`
- macOS 缓存目录：`~/Library/Caches/PeakLayerExtractor/mzML`
- Linux 缓存目录：`~/.cache/peaklayerextractor/mzML`
- **File → Conversion settings…** 可修改 `msconvert` 路径和输出目录。
- 环境变量 `PLX_MSCONVERT` 和 `PLX_MZML_DIR` 可覆盖转换程序和缓存目录。

**注意：** New Results Table 第 1 页只显示 PLX 转换缓存中的数据集。直接打开单个 mzML、TXT 或 CSV 可以做单条分析，但不会出现在批量定量的样品列表中。

Waters / Thermo 的 mzML 如果只有 Q1/Q3 标签，可上传包含以下列的化合物对应表：

```text
Compound, Precursor (m/z), Product (m/z)
```

可选列为 `Polarity`、`Retention Time (min)` 和 `RT Window (min)`。入口是 Open data 窗口中的 **Upload compound table…** 或 **File → Upload compound table…**。

## 参数自动化与调参要点

PLX 的自动化负责提供初值和搜索范围，最终结果仍需人工复核：

| 时机 | 自动设置 | 基准 |
| --- | --- | --- |
| 打开文件 | Start / End | 整条 trace 的时间范围 |
| Update | Smoothing、Prominence、Height | 显著峰宽和窗口内去噪信号 |
| Identify peaks | Sigma/Gamma 初值与范围、Center variation | 峰半高宽、局部采样间隔和峰间距 |
| Fit peaks | 分窗、边距、失败回退 | 当前拟合参数和峰形设置 |

常用默认值：

- Prominence = `1%`，Height = `30%`，基准是窗口内去噪信号最高值。
- Smoothing = `auto`；自动窗口约为最窄显著峰宽的 `0.2` 倍，范围为 1–20 个采样点，并强制为奇数。
- Baseline λ = `1e10`；基线明显弯曲时可适当调小。
- Sigma/Gamma 默认范围为 `0.2 / 1 / 5 × σ`（Min / Start / Max）。
- `Report Largest Peak` 只保留每个窗口中峰顶最高的候选峰。
- `Fronted peaks` 对整个分析窗口生效，同一窗口不能同时混合前伸峰和拖尾峰。

参数修改后的顺序：修改窗口、Smoothing 或 Baseline λ 后重新 **Update**；修改 Prominence / Height 后重新 **Identify peaks**；手动调好拟合参数后直接 **Fit peaks**，不要再次 Identify，否则自动值会覆盖手动值。

## 结果、导出与计算规则

Results Table 每行对应一个样品和一个 component，包含样品角色、级别、保留时间、Area、S/N、内标、Area Ratio、Calculated Concentration、Used 和 Flags。

- 无内标时 `Area Ratio = Area`；有内标时为 `component area / internal standard area`。
- 内标未检出时状态为 `no IS`，面积比为空。
- 每个 component 每个样品只取其窗口内拟合面积最大的峰；多峰目标应拆分窗口或 component。
- S/N 为拟合峰顶高度除以 `1.4826 × MAD(去噪信号)`。
- `%CV = SD / Mean × 100`；`%RE = (Calculated − Nominal) / Nominal × 100%`。
- 标准曲线支持 Linear、Linear Through Zero、Mean Response Factor、Quadratic、Power、Wagner、Hill，以及 None、1/x、1/x²、ln(x)、1/y、1/y²、ln(y) 加权。

导出入口：

- **File → Export Results Table…**（Ctrl+E）或结果区的 **Export Results…**：导出 UTF-8 BOM CSV。
- 图表工具栏相机按钮：导出 PNG。
- **Chart → Open chart in browser**：打开交互式 HTML 图表。
- **Edit → Save Quantitation Method…**：保存方法 JSON；方法不包含结果和图片，且样品路径为绝对路径。

结果表仅保存在内存中。关闭软件或新建结果表前，请先导出 CSV 并保存方法。

## 项目结构

```text
main.py                        启动桌面窗口
plx/app/main_window.py         主窗口、图表、结果表和交互
plx/app/method_wizard.py       五页定量向导与批处理
plx/app/chart_panel.py         Plotly / WebView2 图表面板
plx/app/table_view.py          可筛选、排序的表格控件
plx/core/peak_analysis.py      读取、去噪、峰检测和 EMG 拟合
plx/core/quantitation.py       组分、内标、标曲、浓度和统计
plx/core/batch.py              样品 × 组分的批量积分任务
plx/core/raw_conversion.py     原始文件转换与缓存
plx/core/compound_names.py     Waters/Thermo 化合物名称映射
Methods/                        示例方法 JSON
ProteoWizard/                  Windows 原始文件转换组件
```

## 文档与帮助

- [使用说明书.md](使用说明书.md)：完整的操作流程、界面说明、参数自动估算、调参建议、计算规则、故障排查、已知限制和代码索引。
- `File → Help → About Peak Layer eXtractor`：查看版本信息。

## 许可证

MIT License。项目基于 Joshua Derrick / PeakClimber 的工作继续开发。
