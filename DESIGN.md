# Radeon Cloud MCP 服务 — 开发方案（定稿）

> 依据：**[Radeon Cloud 中文文档](https://amd-aim.github.io/radeon-cloud-docs/zh-cn/api/overview/)（首要参考）** 与[英文站](https://amd-aim.github.io/radeon-cloud-docs/)（同构，65 个文件一一对应）；源码克隆于 `tmp/radeon-cloud-docs/`，文档更新至 2026-12-01。
> 目标：把 AMD Radeon Cloud 平台能力封装为 MCP 服务 `radeon-cloud-mcp`，**核心是 GPU Notebook 实例的部署、管理、操作与训练**（rcc CLI 生命周期 + asyncssh 远程执行/后台训练任务/SFTP 传输），附带 Token Factory 免费推理工具；**部署到 ModelScope MCP 广场（可托管部署）**，发布社区后按「AMD GPU × 魔搭联合激励计划 2.0」申请开发者积分；同时支持本地 stdio 接入 DSH。
>
> 已确认决策：范围 = Phase 1（Token Factory）+ Phase 2（GPU 实例管理）；技术栈 = 参考 ModelScope 托管 MCP 的通行实现（Python + FastMCP，uvx/stdio 托管，env 注入凭证）；暂无 rc- key，先 mock 开发与单测。
>
> 连通性已验证（2026-12-01，本机）：`GET https://developer.amd.com.cn/radeon/api/v1/models` 无凭证 → `401 {"detail":"Login required"}`，与文档错误形状一致。

---

## 1. 平台调研结论

### 1.1 平台组成（四块 API，凭证互不通用）

| 部分 | 能力 | 凭证 | Base URL |
|---|---|---|---|
| **Token Factory** | 平台托管模型推理，免费、免开机、按日配额（pts 点数） | `rc-` + 48 hex（Bearer 或 `x-api-key`） | `https://developer.amd.com.cn/radeon/api/v1`（**仅中国站**） |
| **Model service** | 自己实例上的 vLLM（Deploy type: Model API），请求原样透传 | 实例卡片上的 `sk-` key（每次启动新生成） | 实例卡片给出，形如 `https://jupyter.anruicloud.com/inference/<instance-id>/v1` |
| **Platform API** | 控制台后端：实例 / 模板 / 账户 | **仅浏览器 session cookie**，脚本拿不到 | `https://developer.amd.com.cn/radeon` 或 `https://radeon-global.anruicloud.com` |
| **Radeon Cloud CLI** | 实例全生命周期、积分、资源目录、SSH key | `rcc_` token（`rcc auth login` 浏览器设备授权；外部注入用 `RCC_TOKEN` env） | CLI 内部调用 `/api/cli/...` |

关键结论：
- **推理类工具走 Token Factory HTTP API**（`rc-` key），这是唯一对脚本友好的推理入口。
- **实例管理不能走 Platform API**（只认浏览器 session）；官方指定的脚本化途径是 **`rcc` CLI**（pip 包 `amd-oneclick-sdk`，PyPI 现有 1.1.1），支持 `--output json`、明确退出码（0/1/2/5/130）、`--idempotency-key` 幂等重试。MCP 封装实例管理 = 子进程调用 `rcc` 并解析 JSON。
- 每账户**同时只能有 1 个实例**，实例命令都不带 instance ID。
- 实例按小时消耗 credits（1 credit/GPU/小时，ready 后 1–2 分钟内扣首小时）；Token Factory 消耗独立的每日 pts 配额（00:00 北京时间重置），二者无关。
- 控制台入口：<https://developer.amd.com.cn/radeon/>（中国站，AMD AI 开发者计划账号，可用魔搭账号登录）。

### 1.2 Token Factory 端点清单

| 端点 | 说明 |
|---|---|
| `GET /v1/models` | 模型目录（id、模态、context_length、supported_parameters、pricing、json_output 等）。**不是** OpenAI 的 model 对象（无 `object`/`owned_by`）。目录会变动，须运行时解析，建议缓存几分钟 |
| `GET /v1/models/utilization[/{model}]` | 模型负载 0–100 / state（idle/busy/full/unknown）。仅中国站有数据；约 10s 刷新、5s 缓存；负载仅供展示，不代表会不会被限流 |
| `POST /v1/chat/completions` | OpenAI 兼容聊天。网关按白名单重建请求体：**未列参数被静默丢弃**（`stop`/`seed`/`logprobs`/`top_k`/`min_p` 等）；`thinking`/`reasoning.enabled` 直接 400 |
| `POST /v1/messages` | Anthropic Messages 兼容（`max_tokens` 必填；`thinking.budget_tokens` 被拒，用 `output_config.effort`） |
| `POST /v1/messages/count_tokens` | token 估算（网关自己的 tokenizer，仅供 sizing） |
| `GET /v1/usage` | 配额与用量：rpm_limit、daily_cost_*（字段名带 `_usd` 但实为 pts）、today/last_30_days/all_time/by_model；`?include_recent=true` 带明细 |
| `POST /v1/ocr` | **MinerU2.5-Pro** 文档 OCR：PDF/图片（URL 或 data: URL）→ 逐页 Markdown；按页计费；整篇解析完才返回，需长超时 |
| `POST /v1/audio/speech` | **OmniVoice** TTS：文本 ≤4096 字符 → 音频字节（wav/mp3/opus/flac/pcm，24kHz 单声道）；支持预设音色 / 文字描述 / `ref_audio` 克隆（≤30s，配 `ref_text`）；请求体 <5MB；**权重 CC-BY-NC 非商用**，需署名 |
| `POST /v1/systemone` | **Clef / d3 / d3-flash** 决策模型：`state`（文本或 JSON）+ `questions`（choice/noul/score 三型）→ 每个选项的概率；可带图片/视频（data: URL，体 <5MB，单题 ≤32768 token）；不生成文本 |

所有路径 `/api/v1/...` 与 `/v1/...` 等价。

### 1.3 必须内建的模型差异（网关/模板坑）

- **system 消息**：全模型通吃的形状 = 单条 `system` 置于 index 0。`developer` 角色仅部分模型接受（Qwen3.8-27B、GLM-5.3-Flash、MiniCPM5-2B 会报错）→ 客户端默认归一化 `developer`→`system` 并前置。
- **reasoning_effort 档位不通用**：`high` 在 Qwen3.8-27B 上 400，`xhigh` 在 GLM-5.3-Flash 上 422；**`low`/`medium` 是已验证模型的交集**。Qwen3.8-27B 只收 `low/medium/xhigh`，GLM-5.3-Flash 只收 `low/medium/high`。
- **默认思考行为不一**：Qwen3.8-27B / Qwen3.8-Flash-Next / Inkling-2-Mini / GLM-5.3-Flash / MiMo-V2.6-Flash 不传参数也思考，且思考消耗同一 `max_tokens` 预算（预算小会返回空 content）；MiMo 无法关闭思考。MiniCPM-V-4.7 系列与 Gemma-4-31B-IT 用 `chat_template_kwargs.enable_thinking` 开启。
- **思考文本**在 `choices[0].message.reasoning`（不是 `reasoning_content`）；思考 token 数读 `usage.completion_tokens_details.reasoning_tokens`（Qwen3.8-27B 旧部署缺该对象、MiMo 恒 0）。
- **图像输入**仅部分模型支持（DeepSeek-V4.1-Flash、Qwen3.8-27B、Inkling-2-Mini、MiMo、MiniCPM-V 系列、Gemma-4-31B-IT），`content` 数组放 `image_url` part（可 data: URL）。
- 全模型支持 `response_format: json_object` 与 `tools`/`tool_choice`。
- 模型 ID ≠ 卡片标题 ≠ `name`（如 `Gemma-4-31B-IT` vs "Gemma 4 31B"），以 `GET /v1/models` 的 `id` 为准。

### 1.4 限流 / 错误 / 超时

- 限流双层：平台准入（每 key RPM≈30、并发≈8、每模型/进程/全局并发）+ 网关计量（每账户 RPM≈20 滑动窗、每日 pts 上限）。**数值因账户而异，从 `/v1/usage` 与响应头读取，不要硬编码。**
- 每个成功响应带 `X-RateLimit-*` 头（剩余 RPM、每日配额、重置时间）。
- `429` 带 `Retry-After`（并发限约 15–22s；长 prompt 并发限 30s：Qwen3.8-Flash-Next ≥128K、Inkling-2-Mini ≥64K 每 key/账户同时只跑 1 条）。**按状态码 429 分支并遵守 Retry-After，不要只信 code**；两层限流器 code 不同、body 嵌套不同。
- 错误体三种形状：OpenAI `{"error":{...}}`；平台包裹 `{"detail":{"error":{...}}}` 或 `{"detail":"文本"}`；`/v1/messages` 用 Anthropic `{"type":"error","error":{...}}`。解析顺序：`body.error` → `body.detail.error` → `body.detail`。
- 重试策略：仅 429/502/503 重试，遵守 Retry-After + 指数退避抖动；其余 4xx 不重试。客户端并发用信号量（≤8）主动约束。
- 超时：非流式约 10 分钟被平台掐断；流式总时长可达约 30 分钟（10 分钟是 chunk 间隔上限）→ **长生成内部用 stream 聚合**。OCR 长文档同样需要大超时。
- 未知模型名 → 400 `Requested model <name> not supported`（不是 404）。

### 1.5 条款约束

Token Factory 是**免费试用/开发服务，禁止生产用途与转售**；OmniVoice 音频**非商用**且需附 Boson/Meta 署名。README 与相关工具描述中必须写明。

---

## 2. MCP 服务设计（定稿）

### 2.1 技术栈与形态（对齐 ModelScope 托管 MCP 通行实现）

参考 ModelScope MCP 广场托管服务的实现方式（FastMCP 案例：[train-ticket-mcp](https://pypi.org/project/train-ticket-mcp/)、[thiter-mcp](https://pypi.org/project/thiter-mcp/)；官方教程：[使用FastMCP自主创建MCP并部署至魔搭MCP广场](https://developer.aliyun.com/article/1666892)；平台说明：[MCP广场简介](https://www.modelscope.cn/docs/mcp/intro)）：

- **Python + 官方 `mcp` SDK 2.x（MCPServer，原 FastMCP）+ httpx + asyncssh**；`pyproject.toml` 打包，console script `radeon-cloud-mcp`。
- **双传输**：`stdio`（默认；ModelScope 托管经 `uvx` 拉起、DSH 本地直连）+ `streamable-http`（自托管/本地联调，`--transport http --port 8000`）。
- **配置全走环境变量**（ModelScope 服务详情页注入，令牌不落代码）：

| env | 必填 | 说明 |
|---|---|---|
| `RADEON_API_KEY` | Phase 1 必填 | `rc-` key，Token Factory 全部工具 |
| `RADEON_BASE_URL` | 否 | 默认 `https://developer.amd.com.cn/radeon/api/v1` |
| `RCC_TOKEN` | Phase 2 托管模式必填 | `rcc_` token；本地模式可改用 `rcc auth login` 的登录态 |
| `RADEON_OUTPUT_DIR` | 否 | 音频/OCR 图片落盘目录（默认 `./radeon-output`；托管容器内为临时盘） |
| `RADEON_MCP_AUTH_FILE` | 否 | 本地 JSON 凭证文件（600），env 优先；仿 colab-mcp |

- 依赖：`mcp>=1.2`、`httpx`；`amd-oneclick-sdk`（提供 `rcc`，Phase 2 子进程封装）。

### 2.2 工具清单

#### Phase 1：Token Factory（serverName: `radeon`）

| 工具 | 映射 | 输入要点 | 输出要点 |
|---|---|---|---|
| `list_models` | `GET /v1/models` | 可选过滤：名称子串/vision/free | 精简目录（id、context、模态、思考默认、档位、价格 pts）+ 矩阵提示；缓存 5 min |
| `model_load` | `GET /v1/models/utilization[/{model}]` | 可选 model | utilization/state/partial/sampled_at；注明"负载≠限流" |
| `chat` | `POST /v1/chat/completions` | model、messages 或 prompt+system 便捷形、temperature、max_tokens、reasoning_effort、response_format、tools、images（路径/URL/data URL） | content 与 reasoning 分离、finish_reason、usage 明细、剩余配额头、归一化警告；**内部 stream 聚合**防 10 min 掐断；自动 developer→system 前置、档位预校验 |
| `usage` | `GET /v1/usage` | include_recent | 配额/用量/重置时间；明确 pts 非货币 |
| `ocr` | `POST /v1/ocr` | document：URL/本地路径（→data URL）、pages、include_image_base64 | 逐页 Markdown + pages_processed；图片可选落盘/内联 |
| `speech` | `POST /v1/audio/speech` | input ≤4096 字符、voice/instructions/ref_audio+ref_text、response_format（默认 mp3 省体积）、speed、language、seed、return_base64 | 音频落盘返回路径；远程客户端可 `return_base64=true` 取 data URL；描述注明非商用与署名 |
| `decide` | `POST /v1/systemone` | model（Clef/d3/d3-flash）、state（str/JSON）、questions（choice/noul/score）、images/videos | answers（选项+概率+confidence）、usage；体 <5MB 预检；提示"用概率而非仅 top 答案" |

#### Phase 2：实例部署/管理/操作/训练（核心）

生命周期封装 `rcc --output json`（退出码 0/1/2/5/130 语义化）；实例内操作经 **asyncssh**（纯 Python，托管容器无需系统 ssh）。

| 工具 | 映射 | 备注 |
|---|---|---|
| `credits_status` | `rcc status` | 账户+积分+实例一览 |
| `catalog_list` | `rcc catalog list [--kind]` | environment/resource_pool/resource_template；"可列出≠有空闲 GPU" |
| `instance_create` | `rcc instance create --env --pod-type --resource-template [--use-pvc] [--no-wait] [--no-ssh]` | 自动 `--idempotency-key`；默认等待 ready 且 **ssh=true**；exit 5（本地等待超时）不取消创建→转 status 跟进；**按小时扣 credits** 醒目警示 |
| `instance_status` | `rcc instance status` | exit 0 ≠ 健康，读 JSON 状态；含 ssh_host/port/username |
| `instance_logs` | `rcc instance logs` | 启动事件+容器日志 |
| `instance_delete` | `rcc instance delete --yes` | **破坏性**：要求显式 `confirm=true`；临时 workspace 随实例删除，持久 /workspace 保留 |
| `instance_connect` | `rcc instance open --print` / `ssh --print` | Jupyter 一次性短时效链接=敏感信息；返回文本，远程可用 |
| `instance_add_key` | `rcc instance add-key [--identity-file]` | 上传公钥（仅本地模式有意义）；**公钥只对上传后创建的实例生效** |
| `cli_health` | `rcc doctor` + `rcc auth status` | 诊断安装/登录/连通；托管模式验证 RCC_TOKEN 首选 |
| `instance_exec` | SSH `conn.run` / `setsid sh -c … &` | **实例内执行命令**；`background=true` 脱离会话跑训练等长任务，写 pid/exit/log 文件；前台超时上限 600s；输出截断 100K 字符 |
| `instance_job` | SSH kill -0 / tail / kill -TERM→-KILL（进程组） | 后台任务 status（运行态+退出码）/ logs（tail）/ stop |
| `instance_transfer` | SFTP put/get（递归） | 训练脚本/数据上传、checkpoint 下载；托管模式 local 为容器路径 |
| `instance_gpu_status` | SSH `rocm-smi` | 利用率/显存/温度/功耗 |

SSH 凭证：本地 `RADEON_SSH_IDENTITY`（默认尝试 ~/.ssh/id_ed25519 等）；托管 `SSH_PRIVATE_KEY`（内容注入→600 临时文件）。主机密钥校验默认关闭（实例 host/port 随启动变化），`RADEON_SSH_KNOWN_HOSTS` 可启用。

### 2.3 架构

```
radeon-cloud-mcp/
├── DESIGN.md / README.md / .gitignore
├── pyproject.toml            # mcp>=2.3、httpx、amd-oneclick-sdk、asyncssh；[project.scripts]
├── src/radeon_cloud_mcp/
│   ├── server.py             # MCPServer 入口；--transport stdio|http；RadeonError→ToolError
│   ├── config.py             # env > auth.json(600)；站点/输出目录/SSH 凭证
│   ├── errors.py             # 错误体归一化（error / detail.error / detail / Anthropic）
│   ├── client.py             # httpx 异步：信号量8 + RPM pacing + Retry-After退避 + 配额头 + SSE聚合
│   ├── model_matrix.py       # 模型差异矩阵 + chat 请求归一化（system/developer/档位）
│   ├── files.py              # 路径→data URL、5MB 预检、产出落盘
│   ├── ssh.py                # asyncssh：连接/前台执行/setsid后台任务/SFTP/rocm-smi
│   ├── tools_tf.py           # Phase 1（7 工具）
│   └── tools_instance.py     # Phase 2（13 工具：rcc 生命周期 + SSH 操作/训练）
├── tests/                    # pytest + httpx.MockTransport + 子进程/SSH mock + MCPServer 直调（70 项）
├── scripts/smoke_live.py     # 真实冒烟（已配 key，Phase 1 已通过）
├── scripts/smoke_stdio.py    # stdio JSON-RPC 端到端冒烟（已通过）
├── docs/modelscope-deploy.md # 托管部署指南（PyPI+uvx / GitHub 快速创建）+ 积分申请清单
└── modelscope/service-config.json  # 创建服务时的 mcpServers 配置示例
```

横切设计：
- **凭证**：env 优先，其次 `~/.config/radeon-cloud-mcp/auth.json`（600）；绝不写入日志/返回体。
- **限流自治**：并发信号量 8；RPM 从 `/v1/usage` 动态读取（缓存 60s）并 pacing；429/502/503 按 Retry-After+抖动退避（≤4 次重试）；其余 4xx 直接结构化报错。
- **长任务**：chat 内部 `stream:true` 聚合；OCR/speech 大超时（默认 600s）；DSH 侧 `toolCallTimeoutMs≈660000`。
- **文件进出（托管模式适配）**：输入支持 URL/data URL/本地路径（路径仅本地模式有效）；产出音频默认落盘返回路径，`return_base64=true` 时返回 data URL 供远程客户端使用（推荐 mp3 控制体积）；OCR 图片默认不内联。
- **无 key 行为**：工具返回结构化 setup 提示（仿 colab-mcp），不崩溃；工具列表始终可加载。
- **站点**：默认中国站；Global 站无 Token Factory（utilization 恒 503，不重试）。

### 2.4 错误与结果规范

- 工具失败返回 MCP `isError` + 结构化文本：HTTP status、归一化 code/message、Retry-After、建议动作（"模型已下架→重新 list_models"、"配额耗尽→等待 daily_reset_at"、"401→检查 RADEON_API_KEY"）。
- chat 成功结果附带 finish_reason、usage 明细、响应头剩余配额（让 agent 自主节流）。
- rcc 退出码语义：0=命令完成（仍需读 JSON 状态）、1=服务/网络错误、2=用法/认证错误、5=本地等待超时（服务端仍在创建）、130=用户中断。

### 2.5 ModelScope 托管部署（主发布形态）

平台机制（[MCP广场简介](https://www.modelscope.cn/docs/mcp/intro)）：托管服务运行于**用户级隔离环境**；使用者在服务详情页填入 env（KEY/TOKEN）后获得**专属 SSE URL（敏感，勿泄漏）**；可在详情页"工具测试"与 [MCP 实验场](https://modelscope.cn/mcp/playground) 联调。

两条创建路径（参考 [train-ticket-mcp](https://pypi.org/project/train-ticket-mcp/)、[thiter-mcp](https://pypi.org/project/thiter-mcp/)）：
1. **GitHub 快速创建**：仓库推 GitHub → modelscope.cn/mcp「创建 MCP」→ 来源填仓库 URL → 托管类型「可托管部署」→ 平台生成 `https://mcp.api-inference.modelscope.net/<id>/sse` 或 `/mcp`。
2. **自定义创建（PyPI + uvx，推荐）**：`uv build` + `uv publish` 发布到 PyPI → 创建页选「自定义创建」+「可托管部署」→ 服务配置填：

```json
{
  "mcpServers": {
    "radeon": {
      "command": "uvx",
      "args": ["radeon-cloud-mcp"],
      "env": {
        "RADEON_API_KEY": "rc-你的key",
        "RCC_TOKEN": "rcc_你的token（可选，启用实例管理）"
      }
    }
  }
}
```

托管模式注意：
- **RCC_TOKEN 必须与 RCC_URL 成对**（SDK 源码 `rcc_config.resolve_connection_info` 强制：env token 无匹配 URL 时拒绝"猜测发送目标"）。`RCC_URL=https://developer.amd.com.cn/radeon`；本服务在注入 RCC_TOKEN 时自动补全 RCC_URL（从 RADEON_BASE_URL 推导）。
- **RCC_TOKEN 获取**：本地 `pip install amd-oneclick-sdk && rcc auth login`（无浏览器机器 `--no-browser`，把打印的一次性链接在可信设备打开授权）后，读 `~/.radeon-cloud/config.json` 当前账户的 `token` 字段。token 是否绑定设备/IP 需实测（`cli_health` 验证）。
- **SSH 私钥**：托管容器无本地密钥 → `SSH_PRIVATE_KEY` 注入私钥内容（600 临时文件）；公钥须提前上传且**先于实例创建**。容器文件系统为临时盘：落盘音频仅经 `return_base64` 才有远程意义；asyncssh 纯 Python 实现，不依赖系统 ssh。
- 每用户隔离环境各自注入自己的 key → 配额/积分各算各的，符合平台"使用权与责任归属用户个人"的规则。

### 2.6 DSH 本地接入

以 configuration-only bundle 插入 `@deepseek-ai/dsh-mcp-client`：`serverName: radeon`、`transport: stdio`、`command` 指向本仓库虚拟环境中的 `radeon-cloud-mcp` 入口，`toolCallTimeoutMs` 建议 660000。凭证经 env 或 auth.json 注入，不写入 patch。启用后调用 `mcp__radeon__list_models` 验证。

### 2.7 验证计划

1. 单测（mock，无需 key）：错误体归一化、429/502/503 退避、system/developer 归一化、档位预校验、data URL 转换与 5MB 预检、rcc 退出码映射与幂等键、MCP 内存客户端端到端 tools/list + tools/call。
2. 无 key 冒烟：stdio 启动、工具列表完整、缺 key 时返回 setup 提示。
3. 真实冒烟（待用户配 key）：`scripts/smoke_live.py`：list_models → usage → chat（low 档）→ model_load；Phase 2 先 `cli_health`。

### 2.8 社区发布与开发者积分申请清单（激励计划 2.0）

规则来源：[AMD GPU x 魔搭联合激励计划 2.0（知乎镜像）](https://zhuanlan.zhihu.com/p/2088690610823812756)、[魔搭活动页](https://modelscope.cn/events/247/)（微信原文有验证码，未能直接抓取）：

- [ ] 注册 AMD AI 开发者计划（可用魔搭账号登录 <https://developer.amd.com.cn/>），完善信息领 100 积分；申请加入「AMD开发者中心」组织时**附 AMD 开发者账号 ID**。
- [ ] MCP 服务发布到魔搭 MCP 广场（可托管部署），详情页写清用法、env 配置、工具说明。
- [ ] 发布配套**原创实践 blog 或 notebook**（围绕 AMD GPU / Radeon Cloud / 本 MCP 的使用），携带标签 **「AMD GPU激励计划」**。
- [ ] 过审后每篇 **125 积分**，每个魔搭 ID 最多 3 篇（累计 375）；同一内容不得重复申领/同时领 GPU 时长与积分。
- [ ] 积分兑换：<https://developer.amd.com.cn/points/redeem>（1 积分=1 小时，每日≤20 积分）→ 得长券串 → Radeon Cloud「Credits & Usage → Redeem credits」兑换（券 30 天内有效，credits 90 天有效）。
- [ ] 合规：Token Factory 免费试用/开发用途、禁转售；OmniVoice 非商用+署名；托管 SSE URL 与 key 不外泄。

### 2.9 实测记录（2026-12-01，真实 key）

- 单测 70 项全过（mock HTTP/子进程/SSH）；stdio 与 streamable-http 双传输端到端冒烟通过（initialize/tools/list 20 工具/tools/call/isError 结构化提示）。
- `list_models`：**15 个模型**，含文档矩阵未收录的 `Hy4-flash`（未知模型走保守归一化，验证"运行时目录为准"策略）；MiniCPM-V-4.7-1B 实测 ctx=200000（文档 262144，以运行时为准）。
- `usage`：该账户 `rpm_limit=60`（≠文档典型 20/30，验证"从响应头动态学习"策略）；每日配额仅 **5 pts**；chat 一次约 2e-5 pts。
- `chat`（DeepSeek-V4-Flash, reasoning_effort=low）：内部流式聚合正常，content/reasoning 分离，`usage.completion_tokens_details.reasoning_tokens=30`，配额头采集正常。
- `model_load`：正常返回 idle/busy/full（实测 DeepSeek-V4.1-Flash 与 GLM-5.3-Flash 为 full）。
- 无凭证探测：`GET /v1/models` → `401 {"detail":"Login required"}`（平台包裹形状，归一化已覆盖）。
- rcc SDK 源码核实：状态目录 `~/.radeon-cloud/config.json`（`RCC_CONFIG_DIR` 可覆写）；`RCC_TOKEN` 须配 `RCC_URL`（或 legacy `AMD_ONECLICK_TOKEN/URL`）；显式 `-A` 账户忽略 env token。
- **Phase 2 只读实测通过**（2026-12-01，用户授权 rcc 登录后）：`cli_health` doctor 全绿（service HTTP 200、token valid、instance_create/status/logs/delete 能力齐备，API v1 契约）；`credits_status` credits=4、无当前实例；`catalog_list` 资源池 `one-click`、规格 `resource-16c55g1u`（1GPU·16C·55G）、Base 镜像 ROCm 7.2.4/Python 3.12/PyTorch 2.10.0；账户 `ssh_configured=false`（需先 add-key）。
- **打包与托管路径验证**：`python -m build` 产出 wheel+sdist；`uvx --from <wheel> radeon-cloud-mcp` 隔离环境启动、MCP initialize 握手通过；uvx 环境内 `rcc --version`=1.1.1（托管依赖链成立）。
- **用户决策（2026-12-01）**：暂不创建测试实例（保留 4 credits）；创建→exec→训练→传输→销毁全链路留待用户日后自行验证（单测已覆盖，scripts/smoke_instance.py 提供只读检查）。
- **ModelScope 托管全链路验证通过（2026-12-01）**：服务 [KamisatoAyaka/AMD-Radeon-MCP](https://modelscope.cn/mcp/servers/KamisatoAyaka/AMD-Radeon-MCP)（Hosted）；PyPI 0.1.0→0.1.1；托管冒烟（scripts/smoke_hosted.py，原始 JSON-RPC，protocolVersion 2025-06-18）：initialize/20 工具/list_models 15 模型/chat 真实推理/cli_health（rcc 1.1.1 于 FC 容器 Python 3.13.3，doctor exit 0）/credits_status（真实账户返回）全部通过。**RCC_TOKEN 跨设备（托管容器）有效性确认**。
- 托管踩坑（已写入部署指南）：① GitHub 快速创建要求 README 含 mcpServers 配置块；② 平台部署缓存包版本，发新版需钉住 args 版本并删除旧部署实例重连（仅重置服务沿用配置快照）；③ 0.1.0 在 FC 容器找不到 rcc 二进制（PATH 无依赖脚本），0.1.1 增加 `python -c amd_oneclick_sdk.cli:main` 回退修复；④ 魔搭网关走旧协议握手，mcp 2.x SDK 默认新信封被拒，客户端须用 2025-06-18。
- 待验证：实例全链路真实输出（用户暂缓）；SSH_PRIVATE_KEY 托管注入（未测）。

### 2.10 风险与对策

| 风险 | 对策 |
|---|---|
| 模型目录/档位随时间变动 | 运行时解析目录；矩阵仅作提示，400/422 透传后端原文并建议重查 |
| 无 key 无法实测 | mock 单测 + 无 key 冒烟先行；交付 smoke_live.py 待配 key |
| RCC_TOKEN 在托管容器的有效性未验证 | cli_health 诊断工具 + 部署指南标注"待实测"；失败时 Phase 2 降级为仅本地模式 |
| rcc CLI 行为随版本变化 | 锁定 `--output json` 契约；依赖版本下限约束 |
| 实例操作扣费/破坏性 | create/delete 描述醒目警示；delete 强制 confirm；不做自动销毁 |
| Python 3.14 依赖兼容 | venv 实测安装；必要时放宽 requires-python |

## 3. 参考

- 文档站（首要参考）：<https://amd-aim.github.io/radeon-cloud-docs/zh-cn/api/overview/>；英文站：<https://amd-aim.github.io/radeon-cloud-docs/>；源码：<https://github.com/AMD-AIM/radeon-cloud-docs>（本地 `tmp/radeon-cloud-docs/`，含 zh-cn）
- 控制台：<https://developer.amd.com.cn/radeon/>
- ModelScope：[MCP广场简介](https://www.modelscope.cn/docs/mcp/intro)、[MCP 广场](https://modelscope.cn/mcp)、[FastMCP 部署教程](https://developer.aliyun.com/article/1666892)、[train-ticket-mcp](https://pypi.org/project/train-ticket-mcp/)、[thiter-mcp](https://pypi.org/project/thiter-mcp/)
- 激励计划：[知乎镜像](https://zhuanlan.zhihu.com/p/2088690610823812756)、[魔搭活动页](https://modelscope.cn/events/247/)、[开发者计划文档](https://amd-aim.github.io/radeon-cloud-docs/guides/developer-program/)
- 既有接入范例：`colab-mcp/`（DSH stdio MCP bundle 模式）