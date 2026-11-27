# 策略行业下拉与 K 线训练快捷键

## Context

策略配置的“排除行业 / 仅限行业”目前使用 `Select mode="tags"`，只能手动输入后回车，用户无法直接查看并选择全量行业。K 线训练当前只能点击按钮操作，希望增加便于连续训练的键盘快捷键，并在操作区直接展示说明。

## 实施方案

### 1. 全量行业可搜索下拉

- 在 `quant/api/repository.py` 的 Repository 协议与 `PgRepository` 增加 `list_industries()`，从 `sw_industry_map` 查询非空、去重并排序的 `sw_name`。
- 在 `quant/api/app.py` 增加 `GET /api/industries`，直接返回 `list[str]`，例如 `["银行", "电子"]`；复用现有 API 依赖注入，不复用按交易日聚合的市场分析接口。
- 在 `web/src/pages/StrategyPage.jsx` 初始化行业列表，行业接口失败不阻断原有策略和因子加载。
- 将两个行业控件改为 `mode="multiple" + showSearch + optionFilterProp="label"`，占位提示改为“请选择或搜索行业”，不再允许随意创建文本标签。
- 抽取可测试的行业选项构造函数：合并接口全量行业与当前表单包含/排除值并去重，确保旧策略中已保存、但当前接口未返回的行业不会在编辑时丢失。

### 2. K 线训练快捷键

快捷键固定为：

- `B`：买入，等同点击“买入”，默认全仓。
- `S`：卖出，等同点击“卖出”，默认全部卖出。
- `Enter`：观望。

在 `web/src/pages/KlineTrainingPage.jsx`：

- 抽取可测试的按键解析函数，统一识别大小写 B/S 和 Enter。
- 在训练会话页注册 `window.keydown`，通过 ref 调用最新 `act()`，复用现有 `trainingActionDisabled()`、`pendingRef`、revision 和 409 处理，不复制交易请求逻辑。
- 输入框、文本域、下拉搜索、contenteditable 中不触发；忽略 Ctrl/Meta/Alt 组合键及长按重复事件；复盘、已结束训练和提前结束弹窗打开时不接管按键。
- 仅在当前训练页接受快捷键时 `preventDefault()`，避免 Enter 同时触发聚焦按钮；组件卸载时移除监听。
- 在“训练账户”的买入/卖出/观望按钮上方或下方增加常驻简短说明：“快捷键：B 买入（全仓） · S 卖出（全部） · Enter 观望；输入框内不生效”。按钮文本同时标注对应按键，便于发现。

### 3. 测试

- 后端测试：覆盖 `/api/industries` 返回值、空列表和仓储去重排序查询；更新 FakeRepository。
- `web/src/pages/StrategyPage.test.js`：覆盖行业选项去重、排序及旧值保留。
- `web/src/pages/KlineTrainingPage.test.js`：覆盖 B/S/Enter 映射，以及输入控件、修饰键、重复键的忽略行为；沿用现有交易禁用和请求测试，确保快捷键不会绕过校验。

### 4. 验证

- 运行相关后端 pytest、前端 Vitest、Ruff 与前端生产构建。
- 浏览器验证策略页打开下拉即可看到全量行业，可按中文搜索、多选、保存并重新加载，旧行业值不丢失。
- 浏览器验证训练页快捷键说明可见，B/S/Enter 与按钮行为一致；无持仓卖出、请求 pending、输入框、结束弹窗和复盘页不会误提交。
