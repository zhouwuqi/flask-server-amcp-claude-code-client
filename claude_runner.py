import subprocess
import json
import os
import shutil
import time
import threading
from typing import Optional, Callable


class ClaudeRunResult:
    def __init__(self):
        self.result_text: str = ""
        self.session_id: Optional[str] = None
        self.cost_usd: Optional[float] = None
        self.files_modified: list = []
        self.error: Optional[str] = None
        self.exit_code: int = 0


def _find_claude_binary() -> str:
    """
    尝试定位 claude 二进制，支持 nvm/nodenv 等环境。
    优先用 shutil.which（尊重当前 PATH），找不到再扫描常见固定路径。
    """
    # 1. 先用 shutil.which，覆盖 PATH 中的任何安装方式
    found = shutil.which("claude")
    if found:
        return found

    # 2. 扫描常见固定路径（nvm 需枚举实际存在的 node 版本目录）
    fixed_candidates = [
        "/usr/local/bin/claude",
        "/opt/homebrew/bin/claude",
    ]
    nvm_base = os.path.expanduser("~/.nvm/versions/node")
    if os.path.isdir(nvm_base):
        try:
            for version in sorted(os.listdir(nvm_base), reverse=True):
                p = os.path.join(nvm_base, version, "bin", "claude")
                fixed_candidates.append(p)
        except OSError:
            pass

    for path in fixed_candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path

    return "claude"  # 最后兜底，让系统在运行时报错


CLAUDE_BIN = _find_claude_binary()


def run_claude_sync(
    prompt: str,
    working_dir: str,
    session_id: Optional[str] = None,
    timeout: int = 60,
    allowed_dirs: Optional[list] = None,
) -> ClaudeRunResult:
    """
    同步运行 claude --print，返回 ClaudeRunResult。
    适合快速、短时任务（< timeout 秒）。
    """
    _validate_working_dir(working_dir, allowed_dirs)

    cmd = [CLAUDE_BIN, "--print", "--output-format", "json",
           "--dangerously-skip-permissions"]
    if session_id:
        cmd += ["--continue", session_id]
    cmd += ["-p", prompt]

    res = ClaudeRunResult()
    try:
        proc = subprocess.run(
            cmd,
            cwd=working_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        res.exit_code = proc.returncode
        if proc.returncode != 0:
            res.error = proc.stderr.strip() or f"claude exited with code {proc.returncode}"
            return res

        output = proc.stdout.strip()
        _parse_json_output(output, res)

    except subprocess.TimeoutExpired:
        res.error = f"任务超时（>{timeout}s），建议改用异步接口"
        res.exit_code = -1
    except FileNotFoundError:
        res.error = "未找到 claude 命令，请确认 Claude Code CLI 已安装并在 PATH 中"
        res.exit_code = -2
    except Exception as e:
        res.error = str(e)
        res.exit_code = -3

    return res


def run_claude_async(
    prompt: str,
    working_dir: str,
    on_progress: Callable[[str, list], None],
    on_done: Callable[[ClaudeRunResult], None],
    session_id: Optional[str] = None,
    progress_interval: int = 4,
    timeout: int = 300,
    allowed_dirs: Optional[list] = None,
):
    """
    异步运行 claude --print，通过回调推送进度和结果。
    on_progress(content_so_far, files_modified) 每隔 progress_interval 秒触发一次。
    on_done(result) 在完成或失败后触发。
    """
    _validate_working_dir(working_dir, allowed_dirs)

    def _worker():
        cmd = [CLAUDE_BIN, "--print", "--output-format", "stream-json",
               "--verbose", "--dangerously-skip-permissions"]
        if session_id:
            cmd += ["--continue", session_id]
        cmd += ["-p", prompt]

        res = ClaudeRunResult()
        last_progress_time = time.time()

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=working_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            # 启动一个超时守护线程
            def _kill_on_timeout():
                time.sleep(timeout)
                if proc.poll() is None:
                    proc.kill()
            t_kill = threading.Thread(target=_kill_on_timeout, daemon=True)
            t_kill.start()

            for raw_line in proc.stdout:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                _process_stream_line(raw_line, res)

                # 定时推送进度
                now = time.time()
                if now - last_progress_time >= progress_interval:
                    last_progress_time = now
                    on_progress(res.result_text, list(res.files_modified))

            proc.wait()
            res.exit_code = proc.returncode

            if proc.returncode != 0:
                stderr_out = proc.stderr.read().strip()
                if not res.result_text:
                    res.error = stderr_out or f"claude exited with code {proc.returncode}"

        except FileNotFoundError:
            res.error = "未找到 claude 命令，请确认 Claude Code CLI 已安装并在 PATH 中"
            res.exit_code = -2
        except Exception as e:
            res.error = str(e)
            res.exit_code = -3

        on_done(res)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------------------
# 内部工具函数
# ---------------------------------------------------------------------------

def _validate_working_dir(working_dir: str, allowed_dirs: Optional[list]):
    """
    安全校验：working_dir 必须在白名单前缀范围内。
    使用 os.path.commonpath 而不是 startswith，防止路径穿越：
    例如白名单 /home/user 不应允许 /home/usermalicious。
    """
    real = os.path.realpath(working_dir)
    if not os.path.isdir(real):
        raise ValueError(f"工作目录不存在: {working_dir}")
    if allowed_dirs:
        def _is_under(child: str, parent: str) -> bool:
            parent = os.path.realpath(parent)
            try:
                return os.path.commonpath([child, parent]) == parent
            except ValueError:
                return False  # Windows 跨盘符时 commonpath 抛异常

        if not any(_is_under(real, d) for d in allowed_dirs):
            raise PermissionError(
                f"工作目录 '{working_dir}' 不在允许范围内: {allowed_dirs}"
            )


def _parse_json_output(output: str, res: ClaudeRunResult):
    """解析 claude --output-format json 的单块 JSON 输出"""
    try:
        data = json.loads(output)
        # 标准 claude --print JSON 格式
        if isinstance(data, dict):
            # result 字段存放最终文本
            res.result_text = data.get("result", output)
            res.session_id = data.get("session_id") or data.get("sessionId")
            cost = data.get("cost_usd") or data.get("costUsd")
            if cost is not None:
                res.cost_usd = float(cost)
    except json.JSONDecodeError:
        # 如果不是 JSON，直接作为文本
        res.result_text = output


def _process_stream_line(line: str, res: ClaudeRunResult):
    """
    解析 --output-format stream-json 的每一行事件。
    流式输出每行是一个独立 JSON 对象。
    """
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return

    event_type = event.get("type", "")

    # 文本增量
    if event_type == "content_block_delta":
        delta = event.get("delta", {})
        if delta.get("type") == "text_delta":
            res.result_text += delta.get("text", "")

    # 最终消息，包含 session_id 和 cost
    elif event_type == "message_stop" or event_type == "result":
        res.session_id = (
            event.get("session_id")
            or event.get("sessionId")
            or res.session_id
        )
        cost = event.get("cost_usd") or event.get("costUsd")
        if cost is not None:
            res.cost_usd = float(cost)

    # 工具调用（捕获文件操作）
    elif event_type == "tool_use":
        tool_name = event.get("name", "")
        tool_input = event.get("input", {})
        if tool_name in ("Write", "Edit", "create", "str_replace_editor"):
            path = tool_input.get("file_path") or tool_input.get("path", "")
            if path and path not in res.files_modified:
                res.files_modified.append(path)
