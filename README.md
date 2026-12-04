# 掌柜智库

面向产品手册和操作说明的中文知识库问答应用。将 PDF 或 Markdown 导入知识库后，可以用自然语言查询操作步骤。回答可引用资料标题并展示相关图片。项目包含独立的导入和问答服务，以及本地数据库的 Docker Compose 配置。

## 界面截图

### 文档导入

在导入页选择或拖入文件，展开任务卡片查看处理阶段。

![掌柜智库文档导入页](docs/screenshots/import.png)

### 知识库问答

在问答页输入问题，可开启流式输出并查看处理进度。

![掌柜智库问答页](docs/screenshots/chat.png)

## 工作流程

- **导入。** FastAPI 接收文件，LangGraph 调度解析、图片处理、切片和向量生成。MinIO 保存原文件及图片，Milvus 保存切片和向量。启用 Neo4j 后，图谱关系会关联到原始切片。
- **检索。** 系统识别问题中的型号，按问题召回切片。普通向量检索、HyDE、图谱检索和可用的联网搜索提供候选资料，经排名融合和重排后交给模型生成回答。
- **展示。** 问答支持同步 JSON 和 SSE 流式输出，MongoDB 保存会话记录。引用的 MinIO 图片在展示时生成临时访问地址。

## 快速开始

### 1. 准备环境

- Python 3.12、Git 和 uv。Windows 启动脚本使用 Python 3.12。
- Docker Desktop 或 Docker Engine，带 Docker Compose。首次执行会拉取数据库镜像。
- 一个可用的 OpenAI 兼容模型接口。PDF 云端解析另外需要 MinerU，联网搜索另外需要支持相应功能的百炼凭据。
- 预留本地模型缓存空间。BGE-M3 和重排序模型首次加载时会下载权重，CPU 首次查询可能较慢。

```powershell
git clone https://github.com/zuokanchaoluo/shopkeeper-knowledge-base.git
cd shopkeeper-knowledge-base
Copy-Item .env.example .env
```

### 2. 填写本机配置

| 用途 | 配置项 | 说明 |
| --- | --- | --- |
| 对话和资料理解 | `OPENAI_BASE_URL`、`LLM_DEFAULT_MODEL`、`OPENAI_API_KEY` | 填写服务商提供的兼容地址、模型 ID 和 Key |
| 文档图片理解 | `VL_MODEL`、`IMAGE_SUMMARY_RPM` | 使用同一兼容接口上可调用的视觉模型，可按额度调整请求速率 |
| PDF 云端解析 | `MINERU_BASE_URL`、`MINERU_API_TOKEN`、`MINERU_WAIT_SECONDS` | 需要导入 PDF 时配置。模板等待时间为 600 秒 |
| 联网搜索 | `MCP_DASHSCOPE_BASE_URL`、`MCP_DASHSCOPE_API_KEY` | 使用百炼联网搜索时配置 |
| Milvus | `MILVUS_URL`、`MILVUS_TOKEN` | Compose 默认使用本机 19530 端口，按服务鉴权配置 Token |
| MongoDB | `MONGO_LOCAL_USER`、`MONGO_LOCAL_PASSWORD`、`MONGO_URL` | 使用 Compose 时填初始化密码，并让连接串携带相同账号和密码及 `authSource=admin` |
| MinIO | `MINIO_ENDPOINT`、`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY` | Compose 默认使用本机 9000 端口。使用 HTTPS 时设置 `MINIO_SECURE=true` |
| Neo4j | `NEO4J_USERNAME`、`NEO4J_PASSWORD`、`NEO4J_ENABLED` | Compose 启动需要密码。需要图谱入库和检索时启用图谱 |
| 本地模型 | `BGE_M3_PATH`、`BGE_RERANKER_LARGE` | 可填模板中的模型 ID 或已有权重目录 |

带 `_ENV` 后缀的配置填写系统变量名，供项目从该变量读取对应密钥。所有值以实际服务商和本地部署为准。可在 MinerU 的 API 管理页申请解析 Token。 [MinerU API 管理](https://mineru.net/apiManage/docs?openApplyModal=true)

### 3. 启动服务

Windows 下双击 `start-project.cmd`，或在 PowerShell 运行：

```powershell
.\start-project.cmd
```

也可以在项目根目录手动准备依赖和容器：

```bash
uv sync --locked --python 3.12
docker compose up -d --wait
docker compose ps
```

分别在两个终端运行：

```bash
uv run uvicorn app.import_process.api.file_import_service:app --host 127.0.0.1 --port 8000
uv run uvicorn app.query_process.api.query_service:app --host 127.0.0.1 --port 8001
```

按 `Ctrl+C` 停止应用。数据库容器可用 `docker compose stop` 停止，数据保存在 Docker 命名卷中。

### 4. 导入并提问

1. 在导入页上传仓库附带的 [演示 Markdown](docs/demo-device.md)，或上传你有权使用的产品手册。等待任务完成。
2. 打开问答页，提问「示例设备 ZK-01 怎么进入配对模式？」。勾选“流式输出”可观察阶段进度。
3. 任务发生可恢复错误时，展开任务卡片查看原因，点击“继续导入”重试原任务。

- [本机导入页](http://127.0.0.1:8000/import.html)
- [本机问答页](http://127.0.0.1:8001/chat.html)

## 接口与目录

| 服务 | 路径 | 用途 |
| --- | --- | --- |
| 导入 | `POST /upload` | 通过 multipart 的 `files` 字段上传文件 |
| 导入 | `GET /status/{task_id}` | 查询阶段和任务状态 |
| 导入 | `POST /retry/{task_id}` | 继续等待或失败的任务 |
| 问答 | `POST /query` | 发送 `query`，可选 `session_id` 和 `is_stream` |
| 问答 | `GET /stream/{session_id}` | 接收 SSE 进度和答复 |
| 问答 | `GET /history/{session_id}` · `DELETE /history/{session_id}` | 读取或清理对应会话 |
| 问答 | `GET /health` | 检查问答服务 |

```text
app/import_process/   文档导入接口、界面和流程
app/query_process/    问答接口、界面和检索流程
app/clients/          数据库和对象存储客户端
app/conf/             环境配置读取
app/lm/               模型、向量和重排客户端
prompts/              模型提示词
scripts/              本机启动脚本
docs/                 演示文档和界面截图
```

## 排查问题

| 现象 | 排查方法 |
| --- | --- |
| 页面无法打开 | 查看 `logs/startup`，检查 8000、8001 端口和容器健康状态 |
| 数据库鉴权失败 | 核对 `.env` 与数据库初始化时使用的凭据。MongoDB 连接串需要正确的鉴权库 |
| PDF 长时间等待 | 展开任务日志，确认是否还在等待 MinerU。扫描件需要云端解析结果 |
| 问答未引用本地资料 | 确认导入任务已完成，先带上准确型号提问，再检查切片召回和重排日志 |
| 首次导入或查询较慢 | 看日志确认 BGE-M3 与重排序模型是否仍在下载或加载 |

Windows 可在服务停止时运行 `.\start-project.cmd --check` 检查两个页面的 HTTP 响应。仓库仅内附脱敏的配置模板和虚构设备演示资料。本机配置、原始手册、缓存、日志和导入结果保存在本地。

## 模块讲解

### 批量文档导入

**是什么？** 导入页支持同时选择多个 PDF 或 Markdown。页面按队列处理文件，同时最多提交两个导入任务。

**为什么？** MinerU 会对集中提交返回 HTTP 429。PDF 解析完成后还要下载结果 ZIP，这一步也可能因系统代理中断。

**怎么做？** 在 8000 端口的导入页选中文件并保持页面打开。“排队中”表示文件还没上传。服务会控制提交间隔，遇到 HTTP 429 冷却后重试，通过 HTTPS 直连下载结果，并在连接中断时重试下载。失败原因会自动展开显示。遇到 MinerU 返回的页数限制时，按章节拆分该 PDF 后再导入。

### 文件校验与导入续跑

**是什么？** 上传入口校验 PDF 和 Markdown 格式。失败或等待中的任务可以按原任务号继续，并复用已有的 Markdown、图片摘要、切片或向量。

**为什么？** 云端排队和数据库重连可能发生在不同步骤。保存解析任务号及阶段产物可以省去重复上传、图片识别和向量生成。

**怎么做？** 在任务卡片点击“继续导入”。Milvus 写入前会检查连接并有限次重连。MinerU 超过 `MINERU_WAIT_SECONDS` 仍无结果时，含文字层的 PDF 从本地提取正文和嵌入图片，扫描页继续等待云端结果。导入日志会注明所用解析方式。

### Markdown 图片处理

**是什么？** 处理 Markdown 实际引用的本地图片。视觉模型逐张生成摘要，原图上传到 MinIO，摘要和访问地址写回 Markdown。

**为什么？** 图片摘要可被检索，访问地址用于展示原图。插图多的手册需要多次调用视觉模型，导入页用已处理张数说明实时进度。

**怎么做？** 复用视觉模型客户端和请求限速工具。多个文件共享 `IMAGE_SUMMARY_RPM`，最多同时发出四个图片请求。任务目录保存已成功的图片摘要，从已有 Markdown 恢复任务时会复用这些摘要。单张摘要请求失败时使用默认描述，其他图片继续处理。

### 本地向量模型

**是什么？** BGE-M3 把商品名和文档切片转换为稠密向量和稀疏向量，供 Milvus 检索。

**为什么？** 首次使用仓库名加载模型时需要下载权重。模型还在准备时，导入日志会显示“BGE-M3 模型准备和主体向量生成”。

**怎么做？** 将 `BGE_M3_PATH` 指向已下载的本地模型目录并重启服务。导入任务共享同一进程中加载好的模型。任务结束后可继续通过原任务 ID 查询结果。

### 检索未指定型号的问题

**是什么？** 问题只提到商品品类时，系统根据完整问题检索本地文档。

**为什么？** 操作说明常以具体型号入库，问题里没有型号时也能按内容找到对应章节。

**怎么做？** 同一套普通向量和 HyDE 检索按问题召回切片。文件标题中唯一匹配的型号可以对齐到入库商品名。确认型号时使用商品名过滤，没有指定型号时检索整个集合。重排保留靠前的本地切片作为参考，回答注明使用的本地文档标题和适用型号。

### 图谱入库

**是什么？** 在 Milvus 回填切片 ID 后，从手册片段抽取实体关系，关联到原始切片。

**为什么？** 图谱保留关系和出处，回答时仍可回查原文。同一商品重新导入时，新关系和旧关系在同一个 Neo4j 事务内替换。

**怎么做？** 启用 Neo4j 并导入文档。导入节点复用现有 LLM 客户端和提示词加载器，按批抽取关系，逐条核对引用是否来自切片原文，再写入 Neo4j。遇到请求超时或结果格式错误时会拆小当前批次重试。Milvus 和 Neo4j 各自提交，继续失败任务时会核对已入库切片并复用已成功的图谱批次。

### 图谱检索与融合

**是什么？** Neo4j 根据商品名和问题找出切片 ID，Milvus 返回这些切片的正文，RRF 与普通向量和 HyDE 的召回结果进行融合。

**为什么？** 多条链路可能找到同一切片。按统一 ID 去重并累加排名得分，可以保留它在不同来源中的匹配信号。

**怎么做？** 查询已导入图谱的商品。知识库有可检索内容时，主图等待四路搜索，然后执行融合和重排。图谱关闭或暂时不可用时，其他检索分支仍可工作。空库或本地检索不可用时，流程直接使用联网结果生成答案，并跳过本地向量和重排模型。

### 问答错误和图片

**是什么？** 问答接口明确返回查询流程错误，MinIO 图片在返回前生成临时访问链接。

**为什么？** 前端需要区分真实的查询失败和成功回复。图片的原始链接可以长期入库，临时链接可以随展示请求重新生成。

**怎么做？** 非流式请求发生流程异常时返回 HTTP 500，流式请求收到 SSE 错误事件。只有配置的 MinIO 图片目录会生成签名链接，原始文件按存储桶权限访问。

**历史图片展示** 同一对象的原始链接和签名链接只展示一次，优先使用服务生成的签名链接。普通图片的查询参数用于区分不同内容。
