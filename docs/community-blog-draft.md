# 把 AMD Radeon Cloud 装进 MCP：免费 GPU 部署、训练与推理的一条龙实践

## 一、背景：Radeon Cloud 是什么

[AMD Radeon Cloud](https://developer.amd.com.cn/radeon/) 是 AMD AI 开发者计划中文站提供的云端 GPU 平台：浏览器里开一台 ROCm-ready 的 Radeon GPU 实例（JupyterLab / SSH），外加一个 **Token Factory**——平台托管的免费模型推理服务（OpenAI 兼容 API，DeepSeek、Qwen、GLM、MiniCPM、Gemma 等十余个模型，还有 OCR、TTS、决策模型）。

它的账号体系与魔搭打通（可用魔搭账号登录），算力靠**开发者积分**兑换：注册完善信息送 100 积分，1 积分 = 1 GPU 小时，每日最多兑 20 积分。参加魔搭 × AMD 激励计划发布原创实践还能再赚积分——本文就是这么来的。

平台能力分散在四套 API 里（Token Factory / 实例上的模型服务 / 控制台 Platform API / rcc CLI），凭证互不通用（`rc-` / `sk-` / 浏览器 session / `rcc_`），限流、错误形状、模型差异各有坑。手工对接成本高——这正是 MCP（Model Context Protocol）擅长的场景：**把平台能力封装成标准工具，让任意 Agent 直接调用**。

## 二、radeon-cloud-mcp：20 个工具覆盖部署、管理、操作、训练

我用 Python + 官方 MCP SDK（2.x）+ httpx + asyncssh 实现了 [radeon-cloud-mcp](https://github.com/amwangfan/amd-radeon-mcp)（已发布 [PyPI](https://pypi.org/project/radeon-cloud-mcp/)，并托管在[魔搭 MCP 广场](https://modelscope.cn/mcp/servers/KamisatoAyaka/AMD-Radeon-MCP)），支持 stdio（魔搭 uvx 托管 / 本地客户端）与 streamable-http 双传输，凭证全部环境变量注入。

**GPU 实例组（核心，13 个工具）**：

| 阶段 | 工具 | 说明 |
|---|---|---|
| 部署 | `credits_status` `catalog_list` `instance_create` | 查余额→选镜像/资源池/规格→创建（自动幂等键，防重复创建） |
| 管理 | `instance_status` `instance_logs` `instance_delete` `instance_connect` `cli_health` | 状态/日志/销毁（强制 confirm）/Jupyter 链接/诊断 |
| 操作 | `instance_exec` `instance_gpu_status` | SSH 在实例内执行命令；rocm-smi 看 GPU |
| 训练 | `instance_exec(background=true)` `instance_job` `instance_transfer` | setsid 脱离会话跑长任务；status/logs/stop 跟进；SFTP 传脚本/数据/checkpoint |

**Token Factory 组（免费推理，7 个工具）**：`list_models` `model_load` `chat` `usage` `ocr` `speech` `decide`。

### 实测：免费推理开箱即用

配好 `rc-` key 后真实调用（2026-12-01）：

```text
list_models → 15 个模型（DeepSeek-V4-Flash、Qwen3.8-27B、GLM-5.3-Flash、
              MiniCPM-V-4.7、Gemma-4-31B-IT、Hy4-flash、OCR/TTS/决策模型…）
usage       → rpm_limit=60，每日配额 5 pts（点数非货币，北京时间 00:00 重置）
chat(model="DeepSeek-V4-Flash", prompt="用一句话介绍 ROCm。", reasoning_effort="low")
  → content: ROCm是AMD推出的开源GPU计算平台，专为高性能计算和人工智能应用提供
             基于ROCm（Radeon Open Compute）的编程模型与工具链。
  → reasoning 分离返回，reasoning_tokens=30，本次消耗约 0.00002 pts
```

一次 chat 消耗不到万分之一个点——每日 5 pts 配额足够几百次调用，做开发验证完全免费。

### 实测：实例链路只读检查

rcc 登录后（`rcc auth login --no-browser` 打印一次性链接，任意设备浏览器授权）：

```text
cli_health     → service reachable HTTP 200，token valid，
                 instance_create/status/logs/delete 能力全部可用
credits_status → credits=4，当前无实例
catalog_list   → 资源池 one-click；规格 resource-16c55g1u（1 GPU·16核·55GB，1 credit/小时）；
                 Base 镜像：ROCm 7.2.4 · Python 3.12 · PyTorch 2.10.0
```

创建→操作→训练→销毁的完整链路逻辑由 87 项单元测试覆盖（SSH 引用、后台任务 pid/退出码解析、进程组停止、SFTP、幂等创建等）；推理与实例管理链路已在魔搭托管端端到端跑通（见第五节）。上面的训练流水线在真实实例上可按步骤直接复现。

## 三、训练工作流：从脚本到 checkpoint

MCP 工具组合出的典型训练流水线（Agent 可自主编排）：

```text
1. credits_status                          # 余额 ≥ 1 小时？
2. catalog_list(kind="environment")        # 选 PyTorch/ROCm 镜像
3. instance_add_key                        # 首次：上传 SSH 公钥（只对之后创建的实例生效！）
4. instance_create(env="Base", pod_type="one-click",
                   resource_template="resource-16c55g1u", use_pvc=true)
5. instance_status                         # 等 ready=true（通常 <1 分钟）
6. instance_transfer("upload", "train.py", "/workspace/train.py")
7. instance_exec("pip install -r /workspace/requirements.txt", timeout_sec=300)
8. instance_exec("python /workspace/train.py --epochs 10", background=true)
   → {pid: 4242, log_file: "/root/radeon-jobs/job-….log"}
9. instance_job("logs", pid=4242, log_file=…, tail=50)   # 轮询训练日志
   instance_gpu_status()                                 # rocm-smi 看利用率
10. instance_transfer("download", "/workspace/checkpoint.pt", "./checkpoint.pt")
11. instance_delete(confirm=true)          # 停止计费；持久 /workspace 保留
```

工程细节（都踩过或从源码/文档核实过）：

- **后台任务用 setsid 脱离会话**：SSH 断连不杀训练；pid/退出码/日志落文件，`instance_job` 按进程组 TERM→KILL。
- **计费红线**：实例 ready 后 1–2 分钟内扣首小时，余额耗尽实例直接被删——持久数据一定放 `/workspace`（`use_pvc=true`），不用立即销毁。
- **每账户同时只有 1 个实例**，所有实例命令不带 ID；创建带幂等键，本地等待超时（exit 5）≠ 创建失败，转 status 跟进。

## 四、平台差异的坑与对策（封装价值所在）

直接调 API 会遇到的坑，服务内建处理：

1. **错误体三种形状**：网关 OpenAI 形 `{"error":…}`、平台包裹 `{"detail":{"error":…}}` 或 `{"detail":"文本"}`、Anthropic 形。按 `error → detail.error → detail` 顺序归一化，429 一律遵守 `Retry-After`（两层限流器 code 不同，别只信 code）。
2. **限流数值因账户而异**：文档典型 RPM 20/30，我的账户实测 60——从每个响应的 `X-RateLimit-*` 头动态学习，客户端信号量 + RPM pacing 主动节流。
3. **模型档位不通用**：`reasoning_effort=high` 在 Qwen3.8-27B 上 400，`xhigh` 在 GLM-5.3-Flash 上 422；跨模型安全值只有 `low`/`medium`。思考文本在 `message.reasoning`（不是 `reasoning_content`）。
4. **system 消息形状**：全模型通吃 = 单条 `system` 置首；`developer` 角色部分模型拒绝——自动归一化。
5. **网关静默丢参数**：`stop`/`seed`/`logprobs`/`top_k` 等不在白名单的参数被丢弃且无报错；需要它们就自己在实例上起 vLLM（Model API 部署类型，请求原样透传）。
6. **目录会变**：实测已有文档未收录的新模型（Hy4-flash）——运行时解析 `GET /v1/models`，不硬编码。
7. **长生成防掐断**：非流式约 10 分钟被平台结束；chat 工具内部 `stream:true` 聚合，对外仍是一次完整结果。
8. **rcc 的隐藏约束**（源码核实）：`RCC_TOKEN` 必须与 `RCC_URL` 成对注入，否则拒绝"猜测发送目标"；凭证存 `~/.radeon-cloud/config.json`。

## 五、部署到魔搭 MCP 广场（可托管部署）

两条路径（详见仓库 docs/modelscope-deploy.md）：

**路径 A：PyPI + uvx（推荐）**——`python -m build && twine upload dist/*` 发布后，在 [modelscope.cn/mcp](https://modelscope.cn/mcp) 创建服务（自定义创建 + 可托管部署），配置：

```json
{
  "mcpServers": {
    "radeon": {
      "command": "uvx",
      "args": ["radeon-cloud-mcp"],
      "env": {
        "RADEON_API_KEY": "rc-...",
        "RCC_TOKEN": "rcc_...",
        "RCC_URL": "https://developer.amd.com.cn/radeon",
        "SSH_PRIVATE_KEY": ""
      }
    }
  }
}
```

**路径 B：GitHub 快速创建**——仓库推 GitHub，创建页填仓库 URL。

提交后平台生成专属 SSE 地址（`https://mcp.api-inference.modelscope.net/<id>/sse`），在详情页「工具测试」或 [MCP 实验场](https://modelscope.cn/mcp/playground) 直接对话体验。**专属 URL 含凭证上下文，勿公开。**

托管模式三个注意点：

- 容器是临时盘：音频产出用 `speech(return_base64=true)` 回传（建议 mp3）；OCR 返回 Markdown 文本不受影响。
- SSH 用纯 Python asyncssh，容器无需 openssh；私钥经 env 注入写 600 临时文件；**公钥要先于实例创建上传**，建议固定一对密钥。
- 每用户隔离环境各注入各的 key，配额/积分各算各的。

我已本地验证 uvx 从 wheel 隔离环境拉起：依赖解析、MCP 握手、rcc 1.1.1 可用全部通过。托管端实测也跑通了：魔搭部署后通过专属 URL 调用 list_models（15 模型）、chat 真实推理、cli_health（rcc 在函数计算容器内正常）、credits_status（RCC_TOKEN 跨设备有效）全部成功。踩坑两枚：README 必须含 mcpServers 配置块否则解析失败；平台会缓存包版本，发新版要钉住版本号并删除旧部署实例重连。

## 六、积分路线（亲测流程）

1. [developer.amd.com.cn](https://developer.amd.com.cn/) 注册（魔搭账号可登录）→ 完善信息 +100 积分；申请加入「AMD开发者中心」组织时附上 AMD 开发者账号 ID；
2. 魔搭发布 AMD GPU 相关原创实践（本文），带「AMD GPU激励计划」标签 → 过审 +125 积分/篇（≤3 篇）；
3. [兑取算力](https://developer.amd.com.cn/points/redeem)：1 积分=1 小时，每日≤20 → 得长券串；
4. Radeon Cloud「Credits & Usage → Redeem credits」粘贴全串 → credits 到账（券 30 天有效，credits 90 天有效）。

## 参考

- [Radeon Cloud 中文文档](https://amd-aim.github.io/radeon-cloud-docs/zh-cn/api/overview/)
- [ModelScope MCP 广场](https://modelscope.cn/mcp) / [MCP广场简介](https://www.modelscope.cn/docs/mcp/intro)
- [AMD GPU × 魔搭联合激励计划 2.0](https://zhuanlan.zhihu.com/p/2088690610823812756) / [活动页](https://modelscope.cn/events/247/)
- [AMD AI 开发者计划](https://developer.amd.com.cn/developer-program-intro)