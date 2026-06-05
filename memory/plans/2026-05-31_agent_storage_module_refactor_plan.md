# Agent 与 Storage 平级模块重构方案

日期：2026-05-31

实施状态：已完成第一轮结构拆分。`storage/` 已迁到仓库根目录；agent catalog、报告规则、service、API router、页面和 Windows 启停脚本已迁到 `agents/`；当前仍暂时通过统一 FastAPI 进程挂载 `/agents`。

## 背景

当前 `/agents` 页面和后端 MVP 已经可运行，但目录边界不正确：agent 相关代码放在 `asset/app/api.py` 内，agent 页面和启动脚本也放在 `asset/` 下；同时 `StorageManager` 位于 `asset/storage/`，但它已经承担 provider 数据、agent run history、资产数据等多领域持久化职责。

这会让 `asset` 变成事实上的总应用容器，后续继续迁移 ai-hedge-fund agent、LLM 对话层、provider 本地数据读取时会越来越难拆分。

## 目标结构

目标是让 `asset`、`agents`、`providers`、`storage` 成为仓库根目录下的平级模块：

```text
alpha_lite/
  asset/
    app/
      api.py
      static/
    domain/
    scripts/
    main.py
  agents/
    app/
      api.py
      static/
        agents.html
    domain/
      catalog.py
      reports.py
      service.py
    scripts/
      start_agents.bat
      stop_agents.bat
    main.py
  providers/
  storage/
    manager.py
    historical_prices.py
    models.py
  tests/
```

## 边界规则

- `asset/` 只负责资产、组合、交易、再平衡和资产页面。
- `agents/` 只负责 agent 页面、agent API、agent 编排、报告生成、对话记录和未来 LLM 接入。
- `providers/` 只负责数据获取、标准化、provider adapter 和 provider registry。
- `storage/` 是共享基础设施，所有领域只能通过共享 storage 接口读写持久化数据。
- `asset` 不能导入 `agents`；`agents` 可以读取共享 `providers` 和 `storage`，但不能依赖 `asset.app.api` 中的函数。
- 运行入口可以共用一个 FastAPI app，也可以拆成两个 app，但领域代码必须先拆干净。

## 当前需要迁移的内容

### 从 `asset/storage/` 迁到根目录 `storage/`

- `asset/storage/manager.py` -> `storage/manager.py`
- `asset/storage/historical_prices.py` -> `storage/historical_prices.py`
- `asset/storage/models.py` -> `storage/models.py`

迁移后统一更新导入：

- `from storage.manager import StorageManager` 继续作为公共导入方式。
- 运行脚本和测试必须保证仓库根目录或 `alpha_lite` 根目录在 `PYTHONPATH` 中。
- 不保留 `asset/storage` 的长期实现副本，避免双写和路径漂移。

### 从 `asset/app/api.py` 拆出 agent 后端

迁移以下内容到 `agents/domain/` 和 `agents/app/api.py`：

- `AgentRunRequest`
- `AGENT_CATALOG`
- `AGENT_DEFAULT_IDS`
- `AGENT_LINE_ITEMS`
- `_normalize_agent_ids`
- `_agent_health_payload`
- `_build_agent_snapshot`
- `_agent_message`
- `_agent_report_message`
- `_agent_run_record_payload`
- `_agent_run_summary`
- `_load_agent_run_or_404`
- `_valuation_agent_report`
- `_fundamentals_agent_report`
- `_ben_graham_agent_report`
- `_warren_buffett_agent_report`
- `_agent_reports`
- `/api/agent/health`
- `/api/agent/run`
- `/api/agent/runs`
- `/api/agent/runs/{run_id}`
- `/agents`

建议拆分为：

- `agents/domain/catalog.py`：agent 元数据、默认 agent 列表、需要的 line items。
- `agents/domain/reports.py`：valuation、fundamentals、Ben Graham、Warren Buffett 的规则报告函数。
- `agents/domain/service.py`：构建 provider snapshot、运行 selected agents、保存和读取 run history。
- `agents/app/api.py`：FastAPI router，只做请求/响应适配。

### 从 `asset/app/static/` 拆出 agent 页面

- `asset/app/static/agents.html` -> `agents/app/static/agents.html`
- `asset/app/api.py` 不再负责返回 agent 页面。
- 如果最终仍由同一个 FastAPI 进程服务页面，根 app 只挂载 agent router，不承载 agent 业务逻辑。

### 从 `asset/scripts/` 拆出 agent 脚本

- `asset/scripts/start_agents.bat` -> `agents/scripts/start_agents.bat`
- `asset/scripts/stop_agents.bat` -> `agents/scripts/stop_agents.bat`
- Windows 脚本从 `alpha_lite` 根目录启动，避免依赖 `asset` 当前工作目录。
- 后续补 macOS 脚本时也放在 `agents/scripts/`。

## 推荐实施顺序

### 第一阶段：先移动共享 storage

1. 新建根目录 `storage/`，移动 `manager.py`、`historical_prices.py`、`models.py`。
2. 更新所有导入，保持公共导入为 `from storage.manager import StorageManager`。
3. 删除或清空 `asset/storage/` 的旧实现，避免同名模块误导。
4. 跑资产、provider、agent 相关测试，确认数据路径和运行时 storage 切换不变。

验收标准：

- `asset`、`providers`、未来 `agents` 都能从根目录 `storage` 导入。
- 现有数据文件位置不变，仍由用户配置的数据根目录决定。
- `runtime-storage`、debug/live 切换、provider 本地持久化和 agent run history 都不丢。

### 第二阶段：拆出 agent 领域逻辑

1. 建立 `agents/domain/catalog.py` 和 `agents/domain/reports.py`。
2. 把四个规则 agent 和 catalog 从 `asset/app/api.py` 移出。
3. 建立 `agents/domain/service.py`，封装 provider snapshot、run history 和多轮 continuation。
4. `asset/app/api.py` 中删除 agent 业务函数，只保留资产相关 API。

验收标准：

- agent 报告函数不再引用 `asset.app.api`。
- agent 服务只依赖 `providers`、`storage` 和自己的 domain 模块。
- 原有 agent 测试迁移到 `tests/test_agent_api_mvp.py` 或同等独立测试文件。

### 第三阶段：拆出 agent API 与页面

1. 建立 `agents/app/api.py`，定义 agent router。
2. 移动 `agents.html` 到 `agents/app/static/`。
3. 根应用启动时挂载 asset router 和 agent router。
4. `asset` 首页可以保留跳转到 `/agents` 的链接，但不直接承载 agent 页面。

验收标准：

- `/agents`、`/api/agent/health`、`/api/agent/run` 仍然可用。
- 页面静态资源路径不依赖 `asset/app/static`。
- agent 页面可独立启动，也可被总 app 挂载。

### 第四阶段：整理启动入口

1. `asset/main.py` 只作为资产应用入口，或改名为总入口时不再位于 `asset/`。
2. 新增 `agents/main.py`，用于单独启动 agent 页面。
3. 如果需要统一入口，新增根目录 `main.py` 或 `app/main.py`，统一挂载 `asset` 和 `agents`。
4. 更新 `install_windows.bat`、`install_mac.command` 和 README 中的启动说明。

验收标准：

- 资产页和 agent 页都能单独启动。
- 非技术用户仍然可以通过脚本打开页面。
- Windows/macOS 脚本不依赖手动切换工作目录。

## 测试与验证

每阶段至少运行：

```powershell
py -m unittest tests.test_asset_api_mvp
py -m py_compile asset/app/api.py asset/main.py
```

拆出 agent 测试后追加：

```powershell
py -m unittest tests.test_agent_api_mvp
py -m py_compile agents/app/api.py agents/domain/catalog.py agents/domain/reports.py agents/domain/service.py agents/main.py storage/manager.py
```

最后做一次页面级手动验证：

- `/` 能打开资产页面。
- `/agents` 能打开 agent 页面。
- 运行 `NVDA` 默认四个 agent 能返回报告。
- agent run history 能写入并从共享 storage 读取。
- runtime storage 路径切换后，asset/provider/agent 都使用同一个当前 storage 根目录。

## 风险点

- 当前 `asset/app/api.py` 同时承担 app 初始化、storage 切换、provider local-first helper、asset API 和 agent API，直接大搬迁容易破坏导入顺序。
- provider local-first helper 目前也在 `asset/app/api.py` 中，agent 拆出后不应继续调用这些私有函数；需要把 provider 本地优先读取封装成共享服务，或在 agent service 内通过 provider registry 和共享 storage 重新实现一层薄封装。
- 启动脚本当前依赖 `asset/main.py`，移动入口前需要先确定是“统一 app”还是“asset/agents 双入口”。
- 测试中 monkeypatch 的对象会随模块迁移改变，需要同步改测试锚点。

## 决策建议

优先选择“共享 storage + 平级 agents + 暂时保留统一 FastAPI 进程”的过渡方案。

理由：

- 用户访问方式不变，`/` 和 `/agents` 仍然在同一个端口。
- 目录边界先清晰，后续是否拆成两个服务可以延后。
- provider 数据和 agent history 仍然使用同一套 runtime storage 配置，不会出现资产页和 agent 页读写不同目录的问题。

第一步应该先迁移 `storage/`，因为它是 asset、provider、agent 的共同依赖；第二步再拆 agent domain，避免 agent 继续挂在 `asset` 的私有 storage 实现上。