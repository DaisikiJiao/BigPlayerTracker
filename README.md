# BigPlayerTracker · 吸筹迹象扫描器 v2

扫描 Binance 现货 USDT 交易对，用平台结构、主动成交方向、量价承接、洗盘收复和可选持仓数据识别疑似吸筹，输出分层名单、证据图和邮件报告。

v2 重写了识别逻辑。原设计稿的 R1/R2/R3 不再逐条一票否决；保留数据质量、流动性、破位下跌、过度拉升和派发风险检查。日线只能识别与吸筹相符的迹象，不能证明庄家身份；评分是证据强度，不是上涨概率。

## 安装与运行

```powershell
.venv\Scripts\pip install -e .[dev]
.venv\Scripts\accdet tui
copy .env.example .env  # 已有 .env 时不要覆盖；SMTP 使用邮箱授权码
.venv\Scripts\accdet test-email
.venv\Scripts\accdet scan --no-email
.venv\Scripts\accdet scan
.venv\Scripts\accdet check ABC/USDT --chart
.venv\Scripts\accdet check ABC/USDT --asof 2026-10-01
.venv\Scripts\accdet check ABC/USDT --csv-dir data/ --chart
```

`scan` 默认昨天的完整 UTC 日线；北京时间 8 点后运行。邮件凭证来自 `.env`，没有候选时默认不发邮件，观察名单随候选一起附在邮件中。所有参数在 [config/default.yaml](config/default.yaml)。

```powershell
.venv\Scripts\accdet scan --no-email --max-symbols 50
.venv\Scripts\accdet scan --symbols ABC/USDT,XYZ/USDT --fresh
.venv\Scripts\accdet scan --no-email --fresh --out out/v2 --asof 2026-11-18
```

输出：`out/<评估日>/report.md`、`summary.csv`、`symbols/*.json`、`charts/*.png`。JSON 包含证据家族、各项得分贡献、未满足条件和数据说明。证据图为价格与平台、每日主动买卖差占成交额比例与累计差额、成交额；有持仓快照时第三联显示集中度。

断点续跑同时核对日期、模型版本和配置指纹；旧版结果或修改配置后的结果会重算。相同日期和配置下行情文件发生变化，需要 `--fresh`。新旧实验可使用不同的 `--out` 目录。

运行时终端会显示数据加载、检测进度、失败原因和报告生成状态。`scan` 的总进度包含复用的结果与失败项，合约扫描逐个显示结果，历史诊断逐个显示截面进度。`scan`、`check` 和 `futures` 可加 `-v` 查看详细日志。现货扫描可用 `--log-file out/scan.log` 将日志同时追加到 UTF-8 文件。

`data.requests_per_second` 控制单次运行对每个 Binance API 主机的请求频率。永续资金费率和历史持仓量另有各自的请求间隔。收到 `429` 时，本次运行暂停该主机的请求并遵守 `Retry-After`。收到 `418` 时，本次运行停止向该主机发请求。Binance 按出口 IP 计额度，同一出口 IP 上的其他进程也会占用额度。

## 交互式终端（TUI）

在终端运行 `accdet tui`，可选择现货扫描、永续扫描或单币检测。任务在后台运行，可以随时切换到日志或浏览历史结果。打开界面时可直接查看本地历史扫描，提交任务时才请求行情。单币检测也可以指定本地日线目录。

- `F2` 打开任务表单，`F5` 运行当前任务。现货邮件通知默认关闭，可在表单勾选。
- `F3` 查看结果。可选择历史扫描、搜索交易对，或按等级、状态和「有充提数据」筛选。用方向键选择交易对，切换「概览」「交易所充提」「持仓与借币」查看详情，按 `F6` 展开或收起详情。
- 「交易所充提」显示最近完整 UTC 日和连续 7 日的充提、净流出与余额。可对所选币种补查外部数据。历史评估日读取归档，最近完整日的实时请求可能消耗 Nansen 积分。补查后可切回扫描快照。
- `F4` 查看当前任务的进度、日志和失败原因。任务完成后按 `Ctrl+Q` 退出。

默认在 `out` 下发现历史结果并保存新任务的产物。`--out` 可指定其他目录，`--config` 可指定 YAML 文件，`-v` 可显示详细日志。

## 如何判定

| 维度 | 主要证据 | 基础权重 |
| --- | --- | --- |
| 止跌/平台结构 | 10–120 日多窗口箱体、方向效率、价格漂移、波动收敛、低点守住 | 25 |
| 量价承接 | 卖压下收盘守强、收盘位置资金流指标 CMF、成交量方向背离、缩量回落 | 25 |
| 主动成交方向 | 买卖差/成交额、近 7 日相对历史基线改善、买方持续性 | 20 |
| 相对位置 | 365 日稳健高低区间的位置，降低单根插针影响 | 10 |
| 持仓集中度 | 清洗后的前 10 持仓变化，仅提供快照时生效 | 10 |
| 洗盘收复 | 近期放量急跌、收复、至少 3 天后续主动买盘 | 7 |
| 市值/活跃度 | 小市值、休眠后放量，只提供少量辅助分 | 3 |

缺失维度按比例移除权重。平台与波动收敛合并为一个结构证据家族；CMF、成交量方向和卖压承接合并为一个量价家族，避免重复计算证据数量。小市值和单纯处于低位不计入独立确认。

| 等级 | 条件 |
| --- | --- |
| 强证据 | 总分 ≥ 72，至少有结构及两个其他证据家族，基本检查全部通过 |
| 候选 | 总分 ≥ 58，有结构及至少一个其他证据家族，基本检查全部通过 |
| 观察 | 总分 ≥ 45，有初步证据，尚未满足候选条件；仍需通过基本数据和风险检查 |
| 出货风险 | 高位主动卖压伴随走弱、放量长上影后卖压且未收复，或显著集中度下降 |

缺少主动成交数据时可保留量价观察，但除非有集中度增持证据，不升级为候选。稳健位置超过 85% 时仅接受有平台依据的初始突破；7 日涨幅超过 25% 或 30 日超过 50% 时暂不入选。近 14 日跌幅超过 12% 或继续破位也不会入选。

`2 × taker_buy_quote − quote_volume` 是主动买卖差。挂单承接主动卖盘时，这个数值可能为负；因此不再要求累计正值、100 万美元或固定市值比例。Binance 字段含义见[官方行情文档](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/market)。

默认排除稳定币、包装资产、杠杆代币、bStocks，以及 RWUSD 等不适用资产。[RWUSD 官方说明](https://www.binance.com/en/support/faq/detail/62626eed1296460eaa5c0f8e70085389)将其定义为收益产品。另检查最近 30 日成交额中位数、价格活动、日线缺口和低波动，减少锚定产品或无量交易对误报。手动 `check` 不进行 bStocks 标签请求，需自行确认资产类型。

阶段只按可见平台/止跌窗口长度描述；持续时间不等于庄家建仓时长，也不推断“即将启动”。具体取舍见 [docs/MODEL_V2.md](docs/MODEL_V2.md)。

## 历史截面诊断

新增离线 `evaluate`，使用已经缓存的日线，逐个截断历史日期，再检查之后的涨跌。不优化阈值，不执行交易。

```powershell
.venv\Scripts\accdet evaluate --scan-dir out/v2/2026-11-18 --start 2026-08-12 --end 2026-11-04 --horizon 14 --step-days 14 --out out/validation/v2-14d
```

`--scan-dir` 读取 `summary.csv` 作为固定币池；`--csv-dir` 默认 `cache/ohlcv`，支持 `SYMBOL.csv` 和 `SYMBOL_1d.csv`。输出逐币逐日的 `observations.csv` 和按等级汇总的 `validation.md`，包括未来平均/中位涨跌、上涨比例、相对同日币池的超额。

首次 14 日诊断覆盖 2026-08-12 至 2026-11-04 的 7 个截面、233 个当前币种，1534 个有效样本。强证据样本平均 +0.22%、候选 +3.43%、观察 +4.79%、未入选 -3.07%。**证据等级没有呈现收益单调关系，不能把高分等同于更高收益。** 固定币池存在幸存者偏差，同一币种重复出现，未计成本；这些结果是诊断，不是可盈利策略的证明。历史市值加分关闭，避免把今天的市值倒灌给历史。

## 每日定时

在终端运行 `run_scan.bat` 可实时查看进度，日志同时追加到 `out/scan.log`。任务计划程序也可调用该批处理，例如：

```powershell
schtasks /Create /TN "AccDetScan" /TR "%CD%\run_scan.bat" /SC DAILY /ST 08:30
```

## 验证

```powershell
.venv\Scripts\python -m pytest -q -p no:cacheprovider --basetemp=.test-tmp
```

测试覆盖主动买盘吸筹、被动承接、小额买盘、派发、洗盘、慢跌误判、初始突破、高位趋势、无量/锚定价格、缺失与非法数据、未来数据隔离、历史诊断、配置变更后的缓存失效，以及报告、邮件和图表。

## USDT 永续合约

运行 `.venv\Scripts\accdet futures` 扫描交易中的 USDT 加密永续合约。交易对来自合约列表，包含只有合约的品种。用 `--symbols BTCUSDT,ETHUSDT` 指定交易对。每次运行评估最近完整的 UTC 四小时收盘，结果写入 `out/futures/<收盘时间>/summary.csv`。相同收盘时间再次运行会覆盖该目录的汇总，可用 `--out` 指定其他目录。

以过去 24 小时为窗口。按合约数量计算 OI 增幅，比较价格涨跌、主动买卖差占成交额的比例以及期间结算费率之和。初始偏多条件为 OI 至少增加 5%，价格变化在 −3% 到 +8%，主动买卖差至少 +1.5%。累计费率超过 +0.1% 且增仓时优先标记多头拥挤。这组经验阈值尚未做合约历史回测。

可选参数 `--holders-dir data/holders` 读取外部清洗后的链上快照。例如 `1000BONKUSDT_holders.csv` 应对应 BONK 的链与代币地址，并使用合约交易代码命名。必需列为 `date,top10_pct`，占比按 0–100 记录，供应量口径和地址过滤规则应一致。剔除交易所、桥、池子和锁仓地址。程序取最近已结束 UTC 日的可用快照（容许滞后两天），与至少 30 天前的参考快照比较。偏多候选若前十持仓上升至少 1 个百分点，标记链上佐证，下降至少 3 个百分点则转为分歧观察。链上快照由使用者提供。

## 启动前观察

```powershell
.\run_scan.bat --no-email
.\.venv\Scripts\accdet.exe context --symbols USDT
```

`context` 可手动查询指定币种的数据。现货、永续和单币检测先用行情筛选，随后只对建仓候选自动查询 Nansen 和 Binance 杠杆借币利率。现货范围包含「候选」和「强证据」，按评分从高到低核验。永续范围为「偏多建仓候选」，包含经本地持仓快照标记为链上佐证或分歧的候选。

现货报告、逐币 JSON、CSV 和终端详情展示交叉验证数据，永续在 CSV 和终端详情展示。现货候选仍处在平台期且出现持续异常净流出时，报告会加上「启动前观察」标记。持仓变化和借币利率异常单独展示，供人工复核。

| 数据 | 配置和口径 |
| --- | --- |
| 交易所充提和余额 | 在现有 `.env` 中填写 `NANSEN_API_KEY`，接口消耗 Nansen 积分。按配置的链和代币地址读取已标记交易所地址集合的流量，输出最近完整 UTC 日及连续 7 日的充提和净流出。正数表示净流出。默认允许落后评估日一天。7 日净流出至少达到期初交易所余额的 0.5%，日均超过前 30 日的第 90 百分位、至少 4 日为净流出且期末余额下降，才标记为异常。地址标签和内部调仓可能影响估算。 [Nansen Flows](https://docs.nansen.ai/api/token-god-mode/flows) |
| 前十大持仓 | 同样使用 Nansen。默认每个 UTC 日记一次快照，按已知交易所、桥、池子和锁仓等标签过滤，可在 `excluded_holders` 补充地址。积累约 30 天后才报告占比变化。持仓标签覆盖有限，报告中的范围以配置的链为准。 [Nansen Holders](https://docs.nansen.ai/api/token-god-mode/holders) |
| Binance 杠杆借币利率 | 在现有 `.env` 中填入 `BINANCE_MARGIN_API_KEY` 和 `BINANCE_MARGIN_API_SECRET`，使用只读 HMAC 密钥。按基础币种取指定 VIP 等级的历史日利率，同时显示简单年化 APR。有至少 14 个历史日时，APR 较前 30 日中位数上升至少 1 个百分点且达到历史波动阈值，才标记异常。 [Binance Margin API](https://developers.binance.com/en/docs/catalog/core-trading-margin-trading/api/rest-api/borrow-repay) |

`market_context.assets` 中手动确认的链和代币地址优先，自动确认的映射保存在 `config/asset_mappings`。现货和永续入选的候选只有在缺少映射时才读取 Binance 资产目录。目录只保留资产代码和公开网络元数据，缓存 24 小时，供新候选共享。

多链币优先选择 Binance 默认充提网络，把它作为常用链的参考。默认网络无法查询时，采用唯一可查询的网络，或多个可查询网络中唯一同时开放充提的网络。结果记录所选网络和选择依据。多个网络并列或所选网络的地址冲突时，结果显示待确认；可在 `market_context.assets` 指定已核实的映射。 [Binance 资产网络接口](https://developers.binance.com/docs/wallet/capital/all-coins-info)

合约名称与现货代币不一致时，可在 `aliases` 映射到基础币种，例如将 `1000BONK` 映射到 `BONK`。Binance 杠杆利率按候选的基础币种查询，实际覆盖由 Binance 返回的数据决定。用 `context --symbols USDT` 可单查 USDT 借币利率。逐币 JSON、CSV 和 TUI 详情会显示识别出的链、地址和来源。

归档写入 `cache/market_context`。每天运行现货扫描或 `context` 可积累数据。现货指定历史评估日、`context --asof` 和 `evaluate` 从归档读取相应时点可见的数据。历史对照按同一截面、原始等级比较触发与未触发的资产，同时展示完整未来日线内涨幅达到阈值的比例。默认评估时点是 UTC 日线收盘后 60 分钟，未来表现从评估日后第二天开盘计。首次采集前的截面会缺少外部数据，回放排除这些缺失样本。
