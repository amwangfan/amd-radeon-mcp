# 部署到 ModelScope MCP 广场（可托管部署）

目标：把 `radeon-cloud-mcp` 发布为魔搭托管 MCP 服务，获得 7×24 云端端点，供任意 MCP 客户端（魔搭 MCP 实验场、Cherry Studio、Claude Code、DSH 等）连接；随后发布社区实践内容，按「AMD GPU × 魔搭联合激励计划 2.0」申请开发者积分。

平台机制参考：[MCP广场简介](https://www.modelscope.cn/docs/mcp/intro)、[FastMCP 自主创建教程](https://developer.aliyun.com/article/1666892)、托管案例 [train-ticket-mcp](https://pypi.org/project/train-ticket-mcp/)（GitHub 快速创建）与 [thiter-mcp](https://pypi.org/project/thiter-mcp/)（PyPI + uvx）。

## 0. 前置条件

| 项 | 说明 |
|---|---|
| 魔搭账号 | modelscope.cn 注册/登录 |
| AMD 开发者计划账号 | [developer.amd.com.cn](https://developer.amd.com.cn/)（可用魔搭账号登录）；Radeon Cloud 控制台首次进入自动关联 |
| `RADEON_API_KEY` | 控制台 [Token Factory](https://developer.amd.com.cn/radeon/tokenfactory) 页「Your API key」卡片复制（`rc-` 开头） |
| `RCC_TOKEN`（可选） | 启用实例部署/管理/操作/训练。本地 `pip install amd-oneclick-sdk && rcc auth login` 后，从 `~/.radeon-cloud/config.json` 取当前账户 `token` 字段（`rcc_` 开头） |
| SSH 私钥（可选） | 实例内执行命令/训练需要。本地模式用 `~/.ssh/id_ed25519`；托管模式把私钥内容注入 `SSH_PRIVATE_KEY` |

⚠️ `RCC_TOKEN` 必须与 `RCC_URL=https://developer.amd.com.cn/radeon` **成对配置**（rcc 源码强制校验，拒绝单独猜测发送目标）。

## 1. 路径 A：PyPI + uvx（推荐，thiter-mcp 模式）

1. 构建并发布到 PyPI（需 PyPI 账号与 API Token）：
   ```bash
   pip install build twine
   python -m build                 # 生成 dist/*.whl 与 *.tar.gz
   twine upload dist/*             # 或 uv build && uv publish --token <PyPI Token>
   ```
2. 打开 <https://modelscope.cn/mcp/servers/create?template=customize>：
   - 创建类型：**自定义创建**
   - 英文名称：`radeon-cloud`（成为服务 ID 一部分）
   - 托管类型：**可托管部署**
3. 服务配置粘贴 [../modelscope/service-config.json](../modelscope/service-config.json)（`command: uvx`，`args: ["radeon-cloud-mcp"]`），env 按平台提示填写。
4. 提交后平台生成专属访问地址：`https://mcp.api-inference.modelscope.net/<你的ID>/sse` 或 `/mcp`（可设长期有效）。

## 2. 路径 B：GitHub 快速创建（train-ticket-mcp 模式）

1. 把本仓库推到 GitHub（公开仓库；`.gitignore` 已排除凭证/输出目录，**确认无任何密钥入库**）。
2. modelscope.cn/mcp →「创建 MCP」→ 创建类型 **GitHub 快速创建** → 托管类型 **可托管部署** → 来源地址填仓库 URL。
3. 按平台提示补全启动配置（平台要求 Python 入口；本包 console script 为 `radeon-cloud-mcp`，默认 stdio）。
4. 提交后同样生成专属 SSE/`/mcp` 地址。

## 3. 连接与验证

1. 服务详情页填入环境变量（`RADEON_API_KEY` 等）→ 点「连接」→ 获得**你的专属 SSE URL**。
   ⚠️ 该 URL 是敏感信息（含你的凭证上下文），勿对外泄漏。
2. 详情页「工具测试」逐个验证，或到 [MCP 实验场](https://modelscope.cn/mcp/playground) 粘贴 SSE 配置对话体验。
3. 建议验证顺序：
   ```text
   cli_health          # rcc 安装/登录/连通（托管模式先验证 RCC_TOKEN+RCC_URL）
   credits_status      # 账户与余额
   catalog_list        # 可用镜像/资源池/规格
   list_models         # Token Factory 目录（验证 RADEON_API_KEY）
   chat(model="DeepSeek-V4-Flash", prompt="你好", reasoning_effort="low")
   instance_create → instance_status → instance_exec("rocm-smi") → instance_delete(confirm=true)
   ```

## 4. 托管模式注意事项

- **文件系统是临时盘**：`speech`/`ocr` 落盘文件仅容器内可见；远程取音频用 `speech(return_base64=true)`（建议 mp3 控制体积），OCR 直接返回 Markdown 文本不受影响。
- **SSH 不依赖系统 ssh 客户端**：本服务用纯 Python `asyncssh`，托管容器无需 openssh。私钥经 `SSH_PRIVATE_KEY` 注入后写入 600 临时文件使用。
- **SSH 公钥须先于实例创建上传**：公钥只对上传之后创建的实例生效。托管模式建议固定使用一对密钥（私钥注入 env，公钥提前在本地 `rcc instance add-key` 上传），避免容器重建后失联。
- **每账户同时仅 1 个实例**；实例按小时扣 credits（1 credit/GPU/小时），`instance_delete(confirm=true)` 才停止计费。
- **主机密钥校验默认关闭**（实例 host/port 随启动变化）；可用 `RADEON_SSH_KNOWN_HOSTS` 启用。
- 托管环境为用户级隔离：每个使用者注入自己的 key/token，配额与积分各算各的，符合平台"使用权与责任归属用户个人"规则。
- Token Factory 仅中国站；每日 pts 配额 00:00（北京时间）重置，`usage` 工具可查。

## 5. 社区发布与开发者积分（激励计划 2.0）

规则来源：[AMD GPU x 魔搭联合激励计划 2.0](https://zhuanlan.zhihu.com/p/2088690610823812756)、[魔搭活动页](https://modelscope.cn/events/247/)。

1. 注册 AMD AI 开发者计划并完善信息（+100 积分）；申请加入「AMD开发者中心」组织时**务必附 AMD 开发者账号 ID**（高频漏填，无则不予通过）。
2. 在魔搭发布**原创实践 blog 或 notebook**（围绕 AMD GPU / Radeon Cloud / 本 MCP 的部署、训练、推理实践），携带标签 **「AMD GPU激励计划」**。
3. 过审后每篇 **125 积分**，每个魔搭 ID 最多 3 篇（累计 375）；审核通过邮件通知；优质内容可获官方专栏推荐。
4. 同一内容不能同时领 GPU 时长与积分，不能在新旧活动重复申领。
5. 积分兑换算力：<https://developer.amd.com.cn/points/redeem>（1 积分=1 小时，每日≤20 积分）→ 复制长券串 → Radeon Cloud「Credits & Usage → Redeem credits」（券 30 天内有效，credits 到账后 90 天有效）。

配套实践素材建议（可作为 blog/notebook 骨架）：
- 用本 MCP 在 Radeon Cloud 上从零部署 PyTorch ROCm 实例并跑通一个训练任务（create → upload → exec background → job logs → download → delete 全链路）。
- 用 Token Factory 工具做免费推理/OCR/TTS/决策的组合示例。
- ModelScope 托管部署踩坑记（RCC_TOKEN+RCC_URL 成对、SSH 公钥时序、临时盘与 base64 回传）。

## 6. 故障排查

| 现象 | 处理 |
|---|---|
| 工具返回 `not_configured` | 详情页 env 未填或未生效；重新连接 |
| `HTTP 401` | `rc-` key 错误/已轮换；Token Factory 页重新复制 |
| rcc `exit 2` | `RCC_TOKEN`/`RCC_URL` 未成对或 token 失效；本地重新 `rcc auth login` 取新 token |
| SSH `permission_denied` | 公钥晚于实例创建上传 → 销毁重建；或私钥与公钥不配对 |
| `HTTP 429` | 限流/每日配额；服务已自动按 Retry-After 退避，持续失败用 `usage` 查剩余 |
| `400 Requested model ... not supported` | 目录变动；`list_models(refresh=true)` 重新解析 |
| 创建后一直 not ready | `instance_logs` 看调度事件；大镜像/模型下载需数分钟 |
| GitHub 快速创建"解析失败" | README.md 根目录必须含 ```json {"mcpServers": {...}}``` 服务配置块 |
| 发新版后托管仍是旧代码 | 平台部署会缓存包版本：在服务配置把 args 钉住版本（如 `radeon-cloud-mcp==0.1.1`），**删除旧部署实例**（我的MCP部署服务页）后重新连接；仅"重置服务"可能沿用创建时的配置快照 |
| 托管端 `未找到 rcc CLI`（≤0.1.0） | 升级到 ≥0.1.1：rcc 解析增加 `python -c amd_oneclick_sdk.cli:main` 回退，不依赖 PATH |
| mcp 2.x SDK 客户端连托管报协议错误 | 魔搭网关走旧协议握手；客户端用 protocolVersion 2025-06-18（参考 scripts/smoke_hosted.py） |