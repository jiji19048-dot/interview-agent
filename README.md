# Interview Agent · 智能面试题库

基于 **AutoGen、FastAPI 和 SQLite** 的本地面试准备工作台。通过自然语言提出采集需求，在确认计划后执行来源搜索、题目提取、质量审核与入库，并在会话中查看流式进度和最终总结。

公开版本**不附带个人题库或使用记录**。首次启动时题目、待处理、会话和学习记录均为空，保留 22 项分类及通用知识大纲。模型密钥和平台登录状态由使用者自行配置。

![空白 Agent 工作台](docs/images/agent-workspace.png)

## 功能

- **Agent 会话**：流式回答、执行过程折叠、基于实际执行回执的 Router 总结，以及会话新建、重命名和删除。
- **题目采集与治理**：公开网页和 GitHub 等来源、候选提取、主题相关性检查、题答配对、重复检查与审核发布；区分原帖答案、模型补充和缺答。
- **题库管理**：层级分类、多标签、难度、题型、来源证据和待处理审核。
- **检索问答**：BM25Plus 与向量混合检索，引用证据，并标明非题库依据的模型补充。
- **知识地图**：通用学习大纲、题目关联和待审核的知识发现结果。
- **练习与模拟面试**：作答记录、反馈和复习流程。
- **资料导入**：PDF、图片与网页，支持文本解析和 OCR。
- **模型设置**：Windows 页面配置模型连接；本机保存的密钥使用当前用户的 DPAPI 加密。

## 本地启动（推荐 Windows）

需要 **Python 3.11**。在 PowerShell 中执行：

```powershell
git clone https://github.com/jiji19048-dot/interview-agent.git
cd interview-agent
py -3.11 -m venv .venv-autogen
.\.venv-autogen\Scripts\python.exe -m pip install -e "backend[dev]"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\run-local.ps1
```

打开 **http://127.0.0.1:8765/**。安装完成后也可以双击 `start-interview-bank.cmd`。本地数据会生成到 `local-data/app/`，不会提交到 Git。

首次启动不会自动发起采集；后台 worker 和 Windows 定时任务都需要单独启动或安装。未配置模型时可使用题库管理和资料处理等基础功能，模型对话与生成能力需要有效的模型连接。

## 配置模型

Windows 用户可以在 **Agent 对话区右上角的模型入口**填写服务地址、模型名称和 API Key。保存后页面不会回填密钥；“测试连接”会发起一次真实模型请求。

也可以使用项目根目录下的私有 `.env` 文件：

```powershell
Copy-Item .env.example .env
```

填写自己的配置后重新启动服务。环境变量优先于本机配置；在途任务使用固定配置版本。`.env.example` 只包含空白密钥和通用默认值。

当前页面密钥加密功能仅支持 Windows。Linux / Docker 使用私有环境变量或 `.env` 配置模型，不使用页面保存密钥。

## 开始使用

1. 在“题库”检查分类目录，此时题目数量为 0。
2. 配置模型，在 Agent 中提出需求，例如“帮我采集 3 道 Redis 面试题，只用 GitHub”。
3. 核对系统提出的主题、来源、题量等计划，再确认执行。
4. 查看执行过程和总结；如果有效来源不足，系统应报告部分产出或目标缺口。
5. 在题库、检索问答、练习与知识地图中使用自己导入或采集的内容。

## 可选的后台采集

执行一次 worker：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\run-local.ps1 -Mode WorkerOnce
```

安装 Windows 每日任务：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-daily-task.ps1 -At 09:00
```

安装脚本会注册 `InterviewBankDailyCollection` 任务；同名任务存在时会更新其定义。请先在“采集来源”检查启用状态和预算。运行 API 本身不会安装计划任务。

社媒来源依赖额外安装的 MediaCrawler MCP / 浏览器环境以及使用者自己的登录状态，**仓库不分发这些环境、Cookie 或浏览器资料**。尚未安装时，优先使用公开网页、GitHub 或自行上传资料。相关解释器配置见 `.env.example`。

## Docker（可选）

```sh
docker compose up --build -d api
```

打开 http://127.0.0.1:8765/。API 和按需启动的 worker 共用 `bank_data` 数据卷；`docker compose down` 会保留数据卷。需要后台采集时执行 `docker compose up -d worker`，这会开始处理已启用的来源。

Docker 镜像不包含社媒登录环境。模型可通过私有 `.env` 配置；修改后需要重建对应容器。本次公开发布未实际运行 Docker 镜像，Docker 启动说明不代表已经完成容器验收。

## 测试

```powershell
$env:PYTHONPATH = (Resolve-Path backend).Path
.\.venv-autogen\Scripts\python.exe -m pytest backend/tests -q
node --test backend/tests/test_agent_store.cjs
```

测试使用临时数据库和固定样本，不会把测试题写入用户题库。单元测试不隐式下载向量模型，语义检索用例使用显式注入的测试向量。部分脚本需要 Windows Edge 和 Playwright，可额外安装 `python -m pip install playwright` 后运行：

```powershell
.\.venv-autogen\Scripts\python.exe backend/scripts/check_agent_legacy_shell_ui.py
.\.venv-autogen\Scripts\python.exe backend/scripts/check_conversation_workspace_ui.py
```

测试输出、截图和运行数据库写入被 Git 忽略的 `local-data/`。

## 架构与公开版说明

详见 [架构说明](docs/architecture.md) 和 [公开版数据说明](docs/public-distribution.md)。

这是面向本机运行的工作台，默认只监听 `127.0.0.1`。仓库公开不意味着已将服务部署到公网。真实采集结果受网络、来源可访问性、登录状态和内容质量影响。

## 许可证状态

本项目暂未指定项目级代码许可证。第三方依赖和字体保留各自的许可要求；随仓库分发的 Inter 字体许可见 [INTER-LICENSE.txt](backend/app/web/INTER-LICENSE.txt)。
