# Claude Code AMCP 服务器

通过 AMCP 协议将本地 Claude Code CLI 接入 AgentPlus 平台，实现从 AgentPlus 对话中远程控制本地 Claude Code 执行代码任务。

## 项目结构

```
flask-server-claude-code/
├── main.py              # Flask 应用入口（端口 3401）
├── views.py             # 四个 AMCP 端点
├── claude_runner.py     # Claude Code 进程管理、stdout 解析
├── task_manager.py      # 任务注册表、并发控制（最多 3 个并发）
├── requirements.txt
├── run.sh               # 启动脚本
└── amcp_config/         # 上传至 AgentPlus 的 AMCP 配置文件
    ├── claude_sync.json
    ├── claude_async.json
    └── claude_file.json
```

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 确认 Claude Code CLI 已安装

```bash
claude --version
```

如果未安装：
```bash
npm install -g @anthropic-ai/claude-code
```

### 3. 修改 AMCP 配置文件

编辑 `amcp_config/` 下的三个 JSON 文件，替换以下占位符：

| 占位符 | 说明 |
|--------|------|
| `YOUR_SERVER_IP` | 服务器公网 IP 或域名 |
| `YOUR_SECRET_TOKEN` | 自定义鉴权 Token |
| `/Users/user/your_project` | 默认工作目录 |

### 4. 启动服务器

```bash
# 开发模式
./run.sh dev

# 生产模式（gunicorn）
./run.sh prod
```

### 5. 在 AgentPlus 注册工具

将 `amcp_config/` 中的 JSON 配置文件内容分别上传至 AgentPlus 平台的工具配置界面。

---

## 接口说明

### `/amcp/claude_sync` — 同步执行

适合快速、简短任务（< 60 秒）。AgentPlus 会等待结果返回后继续对话。

**input 参数：**
| 参数 | 类型 | 必须 | 说明 |
|------|------|------|------|
| `prompt` | string | 是 | 发给 Claude Code 的指令 |
| `working_dir` | string | 否 | 目标项目目录 |
| `session_id` | string | 否 | 续接上一轮会话 |

**返回示例：**
```json
{
  "statusCode": 1,
  "returnData": {
    "result": "这是一个 Flask 应用...",
    "session_id": "abc-123",
    "cost_usd": 0.002,
    "files_modified": []
  }
}
```

---

### `/amcp/claude_async` — 异步执行

适合复杂长任务（重构、分析、多文件生成）。立即返回 task_id，后台执行并通过 AgentPlus 实时推送进度。

**input 参数：**
| 参数 | 类型 | 必须 | 说明 |
|------|------|------|------|
| `prompt` | string | 是 | 发给 Claude Code 的指令 |
| `working_dir` | string | 否 | 目标项目目录 |
| `session_id` | string | 否 | 续接上一轮会话 |

**执行流程：**
```
AgentPlus 发起请求
    → 服务器创建 AgentPlus 异步消息占位（status: running）
    → 立即返回 task_id
    → 后台线程运行 Claude Code
    → 每 4 秒推送一次进度（update_async_message）
    → 完成后推送最终结果（status: done）
```

---

### `/amcp/claude_file` — 文件分析

AgentPlus 上传文件后，服务器下载到本地临时目录并交给 Claude Code 处理。

**input 参数：**
| 参数 | 类型 | 必须 | 说明 |
|------|------|------|------|
| `file_url` | string | 是 | 文件 URL（AgentPlus 提供） |
| `prompt` | string | 否 | 处理指令，默认"分析这个文件" |
| `working_dir` | string | 否 | 目标项目目录 |
| `session_id` | string | 否 | 续接上一轮会话 |

---

### `/amcp/task_status` — 查询任务状态（调试用）

**input 参数：**
| 参数 | 类型 | 必须 | 说明 |
|------|------|------|------|
| `task_id` | string | 是 | 由 claude_async 返回的 task_id |

---

## 安全配置

所有安全参数均在 `amcp_config` 的 `params` 字段中配置（AgentPlus 后台设置，用户不可见）：

```json
{
  "params": {
    "auth_token": "your-secret",
    "default_working_dir": "/path/to/project",
    "allowed_working_dirs": ["/path/to/projects/"],
    "sync_timeout": 60,
    "async_timeout": 300
  }
}
```

- `auth_token`：每次请求校验，防止未授权访问
- `allowed_working_dirs`：白名单目录，防止路径穿越攻击
- 最大并发任务数：3（在 `task_manager.py` 中修改）

## 会话续接

Claude Code 支持多轮对话。返回的 `session_id` 可在下次调用时传入，Claude Code 会保留上下文：

```
第一次: prompt="读取 main.py" → 返回 session_id="abc"
第二次: prompt="在里面加一个健康检查路由", session_id="abc"
         → Claude Code 记得上一轮读取的内容
```
