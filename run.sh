#!/bin/bash
# 启动 Claude Code AMCP 服务器
# 用法: ./run.sh [dev|prod]

MODE=${1:-dev}
PORT=3401

# 加载 nvm/nodenv 等工具，确保 claude 命令可用
export NVM_DIR="$HOME/.nvm"
[ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"

# 检查 claude 命令
if ! command -v claude &> /dev/null; then
    echo "错误: 未找到 claude 命令，请先安装 Claude Code CLI"
    echo "  npm install -g @anthropic-ai/claude-code"
    exit 1
fi

echo "Claude Code 版本: $(claude --version 2>/dev/null || echo '未知')"

if [ "$MODE" = "prod" ]; then
    echo "以 gunicorn 生产模式启动，端口 $PORT ..."
    # worker-class gthread + threads 4：
    #   - 单 worker 保证 task_manager 内存单例一致
    #   - 4 线程允许同步接口并发，不阻塞异步接口的进度回调
    #   - timeout 需大于 sync_timeout（默认 60s）
    gunicorn -w 1 \
        --worker-class gthread \
        --threads 4 \
        -b 0.0.0.0:$PORT \
        --timeout 120 \
        --graceful-timeout 30 \
        --keep-alive 5 \
        --log-level info \
        main:app
else
    echo "以 Flask 开发模式启动，端口 $PORT ..."
    python main.py
fi
