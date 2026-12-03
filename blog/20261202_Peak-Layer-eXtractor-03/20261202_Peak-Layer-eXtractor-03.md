# Peak Layer eXtractor 03：**基于 Thermo 数据的定量分析全流程**

> 分类：使用教程 · 2026-12-02

本文以 Thermo 数据中的 **A4** 为例，演示从上传化合物名称表、设置方法和内标，到积分、标准曲线和导出的完整流程。示例使用 A4 (1)（Q1 287.167 > Q3 96.883）和内标 A4-IS（Q1 290.23 > Q3 100.1）。

## 0. 准备：上传化合物名称表

Thermo 转出的 mzML 通道名通常是 `- SRM SIC 287.167,96.883` 这类原始文本，没有化合物名。先点 **File → Upload compound table…**，或在 Open data 窗口点同名按钮，选择 `化合物名称对应表.csv`。PLX 按 **Q1/Q3 的 m/z** 匹配，之后通道列表、图表标题、Quick switch 和方法面板都会显示 **A4**、**A4-IS**。

![上传化合物名称表](images/usage/00-compound-table.png)

*图 1：在 Open data 窗口上传化合物名称对应表。*

表格至少要有 `Compound`、`Precursor (m/z)`、`Product (m/z)` 三列，还可选 `Polarity`、`Retention Time` 和 `RT Window`。同一个化合物有几个离子对就写几行，化合物名可以重复；PLX 用 Q1/Q3 而不是名称来区分通道。对应表不会自动扫描数据文件夹，只在上传后生效；上传后旧的标签缓存会被清除，建议先上传表格，再进入方法向导。需要恢复仪器原名时，用 **File → Clear compound table**。如果上传后仍显示 `SRM SIC`，先检查 CSV 中的 Q1/Q3 是否与 mzML 完全一致，小数位不同会导致匹配失败。

## 第 1 步：选择样本

点 **Open data…** 打开数据，再进入 **Quantitation…**。第 1 页选择 `Thermo · 20240423-ACC-3` 数据集，勾选样本，用 **Std…** 标记标准品并在 **Levels…** 中填写浓度。图中 W1–W9 分别对应 L1–L9，共 9 个标准品；HQC/LQC 可另选，只用于检查准确度。没有标为 Standard 的样本只报告面积和比值，不参与回归；只有标准品会进入标曲拟合。

![选择 Thermo 样本](images/usage/01-samples.png)

*图 2：选择 Thermo 数据集和 W1–W9 九个标准品。*

## 第 2 步：新建或上传方法

第 2 页可以 **Create new method** 从头设置，也可以点 **Load method…** 直接载入之前保存的 JSON 方法。这个 JSON 是 PLX 自己的方法文件，不是仪器方法；里面保存组分、内标、保留时间窗口、样本角色、浓度级别和回归设置。载入后这些内容会恢复，这里确认方法名和浓度单位即可。标曲默认是 **Linear + 1/x**，可在第 5 页的 Regression 或 Calibration Curve 中修改。

**Linear + 1/x：** 用 `面积比 = a × 标称浓度 + b` 拟合直线，并按 `1/浓度` 加权，让低浓度标准品在回归中获得更高权重。

![设置或载入方法](images/usage/02-method.png)

*图 3：新建方法或通过 Load method… 上传已有方法。*

## 第 3–4 步：代表性样本与组分

第 3 页选 W1 作为代表性样本。第 4 页勾选 A4 通道，点 **Add selected as analytes**。右侧 **Internal standard** 一列显示 A4 已绑定 A4-IS。A4 有两个常用离子对（Q3 96.883 和 108.883），通常选响应更好的一个定量，另一个可留作定性；A4-IS 只作为内标，不要再加入组分列表，否则会被当成另一个分析物。

![定义 A4 组分](images/usage/03-components.png)

*图 4：把 A4 (1) 加入待定量组分，内标列显示 A4-IS。*

> **同名化合物怎么命名：** 如果对应表里同一个 Compound 对应多个离子对（例如 A4 同时有 Q3 96.883 和 Q3 108.883），加入多个同名组分时，PLX 会把它们统一编号为 `A4 (1)`、`A4 (2)`…（第一个也编号）。编号只用于区分，具体离子对仍以 **Channel** 列的 Q1/Q3 为准。

### 如何设置内标

选中 A4，点 **Edit selected…**。在 **Internal standard** 下拉框选择 A4-IS；示例中 A4 的保留时间窗口设为 4.8–5.6 min，内标窗口设为 4.6–6.0 min。内标应与目标物同时进样、峰形稳定；用面积比可以抵消进样量和基质波动。内标窗口留空表示整条色谱，通常设得比目标峰稍宽，确保包住内标峰。保存后，每次测量 A4 都会同时在 IS 窗口内积分内标，并用 **A4 面积 / 内标面积** 计算面积比，后续标曲和浓度都基于这个比值。

![设置 A4 的内标](images/usage/04-internal-standard.png)

*图 5：在组分编辑框中绑定 A4-IS 并设置内标窗口。*

## 第 5 步：调整积分

进入第 5 页，当前组分会自动载入图表。先设分析窗口，再调 **Prominence** 和 **Height** 识别峰（按窗口最高信号的百分比）；然后用 Center variation、Sigma、Gamma 控制 BEMG 拟合。Smoothing 可留 `auto` (如果不进行平滑处理，设置为 1），Baseline λ 越大基线越平；只有目标峰附近有杂质时才需要勾选 **Report Largest Peak** 只保留最高峰，前伸峰则勾选 **Fronted peaks**。图中 A4 的窗口为 4.8–5.6 min，峰顶约 5.24 min。调好后点 **Use chart settings** 保存到该组分并应用到所有样本，再按 **Next** 处理下一个组分；可用 **Prev/Next/Reload** 切换。

![A4 积分与拟合](images/usage/05-integration.png)

*图 6：A4 的分析窗口、峰检测和 EMG 拟合。*

## 结果：积分、内标、标曲与统计

点 **Finish** 后生成结果表。Results Table 按样本×组分列出 RT、Area、S/N、**IS RT**、**IS Area**、**Area Ratio** 和计算浓度；Area 是强度对时间的数值积分（counts·s），S/N 用拟合峰顶高和噪声估计，IS RT/IS Area 来自内标窗口。示例中 9 个标准品建立标曲，HQC/LQC 用于检查准确度。表内可筛选、排序，也可用 **Use Peak** 手动替换某个峰，或用 **Exclude from Curve / Include in Curve** 调整标准品。

![A4 结果表](images/usage/06-results.png)

*图 7：含内标面积、面积比和计算浓度的 A4 结果表。*

Calibration Curve 显示方程、r² 和 %RE；%RE =（计算浓度 − 标称浓度）/ 标称浓度 × 100%。每个组分可以单独设置 Fit/Weighting，点 **Apply to all samples** 会用当前设置重算全表。Calculated Conc 由标曲反算，低于 LLOQ 或高于 ULOQ 的结果仍会保留，需要结合 S/N 和准确度自行判断。示例的线性回归为 `ratio = 0.800555 · conc + 0.00798`，r² = 0.9991；Peak Review 用于逐组分复查，Statistics 汇总均值、SD、CV 和准确度。

![A4 标准曲线](images/usage/07-calibration.png)

*图 8：A4 的 9 点标准曲线和质控结果。*

## 收尾

确认后用 **Export Results…** 导出 CSV，用 **Save method…** 保存方法，下次可直接 **Load method…** 复用。**Run Again** 会用当前方法重跑；批量前建议先保存方法。若某个组分需要重算，在 Peak Review 或 Calibration Curve 中修改后点 **Apply to all samples** / **Update Method for Component**。

提示：先上传化合物表并确认 A4、A4-IS 名称正确，再设内标和窗口；标准品与 QC 的划分要在 Finish 前完成。
