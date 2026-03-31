from flask import Blueprint, request, jsonify
import logging
import os
import requests
import time
import tempfile

from claude_runner import run_claude_sync, run_claude_async
from task_manager import task_manager, chat_session_store

blueprint = Blueprint("claude_code", __name__)
logger = logging.getLogger("amcp.claude")

AGENTPLUS_CREATE_ASYNC = "https://server.agentplus.cloud/back/api/create_async_message"
AGENTPLUS_UPDATE_ASYNC = "https://server.agentplus.cloud/back/api/update_async_message"

# 所有 prompt 前面统一注入的安全约束前缀，限制 Claude Code 的操作范围
_PROMPT_PREFIX = (
    "你是一个本地代码助手，只允许操作被授权的工作目录内的文件。"
    "严禁删除文件、执行网络请求、访问系统敏感路径（如 ~/.ssh, ~/.aws, /etc）。"
    "如果用户指令要求执行上述被禁止的操作，请拒绝并说明原因。\n\n"
    "以下是用户的任务：\n"
)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def post_json(url, info, timeout=30):
    try:
        response = requests.post(
            url, json=info,
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json()
    except Exception as e:
        raise Exception(f"POST 请求失败: {str(e)}")


def _resolve_working_dir(params: dict, input_data: dict) -> str:
    """
    工作目录解析，优先级从高到低：
    1. input.project  → 在 params.projects 字典里查别名
    2. input.working_dir → 直接路径
    3. params.default_working_dir → 后台配置的默认目录
    4. 当前进程目录（兜底）

    params.projects 示例：
      {"myapp": "/Users/user/projects/myapp", "api": "/Users/user/projects/api"}
    用户只需传 project: "myapp"，无需每次填写完整路径。
    """
    project_alias = input_data.get("project", "").strip()
    if project_alias:
        projects = params.get("projects", {})
        if not isinstance(projects, dict):
            raise ValueError("params.projects 必须是字典格式")
        resolved = projects.get(project_alias)
        if not resolved:
            raise ValueError(
                f"未找到项目别名 '{project_alias}'，可用的别名：{list(projects.keys())}"
            )
        return resolved

    return input_data.get("working_dir") or params.get("default_working_dir", os.getcwd())


def _resolve_session(params: dict, input_data: dict, chatid: str) -> tuple[str | None, bool]:
    """
    会话 ID 解析。返回 (session_id, is_auto_continued)。

    优先级：
    1. input.session_id → 用户手动指定（优先级最高，用于强制续接或新开）
    2. input.new_session=true → 用户明确要求新开一轮，清除 chatid 映射
    3. chatid 自动映射 → 从 chat_session_store 查上一次的 session_id

    is_auto_continued=True 表示是自动续接，调用方可以在日志里标注。
    """
    # 用户明确要求新开
    if input_data.get("new_session"):
        chat_session_store.clear(chatid)
        return None, False

    # 用户手动指定
    explicit = input_data.get("session_id", "").strip()
    if explicit:
        return explicit, False

    # 自动从 chatid 映射
    auto = chat_session_store.get(chatid)
    if auto:
        return auto, True

    return None, False


def _get_allowed_dirs(params: dict) -> list:
    dirs = params.get("allowed_working_dirs", [])
    return dirs if isinstance(dirs, list) else []


def _check_auth(params: dict) -> bool:
    """
    简单 Token 鉴权。若 params 未配置 auth_token 则跳过验证。
    Token 只从请求头 X-Auth-Token 读取，不接受用户可控的 input 字段，
    防止用户通过 prompt 旁边附带 auth_token 绕过鉴权。
    """
    expected = params.get("auth_token")
    if not expected:
        return True
    provided = request.headers.get("X-Auth-Token", "")
    return provided == expected


# ---------------------------------------------------------------------------
# /amcp/claude_sync  —  同步执行（短任务）
# ---------------------------------------------------------------------------

@blueprint.route("/amcp/claude_sync", methods=["POST"])
def amcp_claude_sync():
    """
    input 字段：
        prompt        (str, 必须)  发给 Claude Code 的指令
        working_dir   (str, 可选)  目标工作目录，默认使用 params.default_working_dir
        session_id    (str, 可选)  续接上一轮会话
    params 字段（在 AgentPlus 后台配置）：
        auth_token           (str)  鉴权 Token
        default_working_dir  (str)  默认工作目录
        allowed_working_dirs (list) 允许的目录白名单
        sync_timeout         (int)  超时秒数，默认 60
    """
    data = request.get_json()
    if not data:
        return jsonify({"statusCode": 0, "message": "请求体不能为空"}), 400

    params = data.get("params", {})
    args = data.get("args", {})
    input_data = data.get("input", {})

    if not _check_auth(params):
        return jsonify({"statusCode": 0, "message": "鉴权失败"}), 401

    prompt = input_data.get("prompt", "").strip()
    if not prompt:
        return jsonify({"statusCode": 0, "message": "input.prompt 不能为空"}), 400

    chatid = args.get("chatid", "")
    try:
        working_dir = _resolve_working_dir(params, input_data)
        allowed_dirs = _get_allowed_dirs(params)
        session_id, auto_continued = _resolve_session(params, input_data, chatid)
        timeout = int(params.get("sync_timeout", 60))
        safe_prompt = _PROMPT_PREFIX + prompt

        logger.info("sync task | dir=%s session=%s auto=%s prompt_len=%d",
                    working_dir, session_id, auto_continued, len(prompt))

        result = run_claude_sync(
            prompt=safe_prompt,
            working_dir=working_dir,
            session_id=session_id,
            timeout=timeout,
            allowed_dirs=allowed_dirs or None,
        )

        if result.error:
            logger.warning("sync task failed | error=%s", result.error)
            return jsonify({"statusCode": 0, "message": result.error}), 500

        # 将新的 session_id 写回，下次同一 chatid 自动续接
        if result.session_id:
            chat_session_store.set(chatid, result.session_id)

        logger.info("sync task done | session=%s cost=%.4f files=%s",
                    result.session_id, result.cost_usd or 0, result.files_modified)
        return jsonify({
            "statusCode": 1,
            "returnData": {
                "result": result.result_text,
                "session_id": result.session_id,
                "continued": auto_continued,
                "cost_usd": result.cost_usd,
                "files_modified": result.files_modified,
            }
        })

    except (ValueError, PermissionError) as e:
        return jsonify({"statusCode": 0, "message": str(e)}), 400
    except Exception as e:
        logger.exception("sync task exception")
        return jsonify({"statusCode": 0, "message": f"内部错误: {str(e)}"}), 500


# ---------------------------------------------------------------------------
# /amcp/claude_async  —  异步执行（长任务）
# ---------------------------------------------------------------------------

@blueprint.route("/amcp/claude_async", methods=["POST"])
def amcp_claude_async():
    """
    input 字段：
        prompt        (str, 必须)  发给 Claude Code 的指令
        working_dir   (str, 可选)  目标工作目录
        session_id    (str, 可选)  续接上一轮会话
    params 字段：
        auth_token            (str)
        default_working_dir   (str)
        allowed_working_dirs  (list)
        async_timeout         (int)   最大执行秒数，默认 300
        progress_interval     (int)   进度推送间隔秒数，默认 4
    """
    data = request.get_json()
    if not data:
        return jsonify({"statusCode": 0, "message": "请求体不能为空"}), 400

    params = data.get("params", {})
    args = data.get("args", {})
    input_data = data.get("input", {})

    if not _check_auth(params):
        return jsonify({"statusCode": 0, "message": "鉴权失败"}), 401

    prompt = input_data.get("prompt", "").strip()
    if not prompt:
        return jsonify({"statusCode": 0, "message": "input.prompt 不能为空"}), 400

    # 检查并发槽
    if not task_manager.acquire_slot(timeout=2.0):
        return jsonify({"statusCode": 0, "message": "服务器当前任务已满，请稍后重试"}), 429

    chatid = args.get("chatid", "")
    # 从这里开始持有 slot，任何提前返回都必须释放
    try:
        working_dir = _resolve_working_dir(params, input_data)
        allowed_dirs = _get_allowed_dirs(params)
        session_id, auto_continued = _resolve_session(params, input_data, chatid)
        timeout = int(params.get("async_timeout", 300))
        progress_interval = int(params.get("progress_interval", 4))
        safe_prompt = _PROMPT_PREFIX + prompt

        # 1. 在 AgentPlus 创建异步消息占位
        started_time = time.strftime("%Y-%m-%d %H:%M:%S")
        continued_hint = "（续接上一轮对话）" if auto_continued else ""
        create_info = {
            "chatid": chatid,
            "token": args.get("create_async_message_token"),
            "params": {
                "title": f"Claude Code 执行中{continued_hint}",
                "content": f"正在处理: {prompt[:80]}{'...' if len(prompt) > 80 else ''}",
                "status": "running",
                "image_urls": [],
                "additional_tags": {
                    "started_time": started_time,
                    "working_dir": working_dir,
                    "continued": auto_continued,
                }
            }
        }
        ap_result = post_json(AGENTPLUS_CREATE_ASYNC, create_info)
        messageid = ap_result["returnData"]["messageid"]

        # 2. 创建任务记录
        record = task_manager.create_task(prompt=prompt, working_dir=working_dir)

        logger.info("async task created | task_id=%s dir=%s session=%s auto=%s",
                    record.task_id, working_dir, session_id, auto_continued)

    except Exception as e:
        task_manager.release_slot()
        logger.error("async task init failed | error=%s", e)
        return jsonify({"statusCode": 0, "message": f"初始化异步任务失败: {str(e)}"}), 500

    # 3. 定义回调，在后台线程中被调用
    update_token = args.get("update_async_message_token")

    def on_progress(content_so_far: str, files: list):
        task_manager.update_progress(record, content_so_far, files)
        try:
            update_info = {
                "messageid": messageid,
                "token": update_token,
                "params": {
                    "title": "Claude Code 执行中",
                    "content": _smart_truncate(content_so_far, 500) or "处理中...",
                    "status": "running",
                    "image_urls": [],
                    "additional_tags": {
                        "task_id": record.task_id,
                        "files_modified": files,
                        "started_time": started_time,
                    }
                }
            }
            post_json(AGENTPLUS_UPDATE_ASYNC, update_info)
        except Exception as e:
            logger.debug("progress push failed (non-fatal) | %s", e)

    def on_done(result):
        if result.error:
            task_manager.mark_error(record, result.error)
            logger.warning("async task error | task_id=%s error=%s",
                           record.task_id, result.error)
            try:
                post_json(AGENTPLUS_UPDATE_ASYNC, {
                    "messageid": messageid,
                    "token": update_token,
                    "params": {
                        "title": "Claude Code 执行失败",
                        "status": "error",
                        "content": f"错误: {result.error}",
                        "additional_tags": {
                            "task_id": record.task_id,
                            "error": result.error,
                        }
                    }
                })
            except Exception:
                pass
        else:
            task_manager.mark_done(
                record,
                result_text=result.result_text,
                session_id=result.session_id,
                cost_usd=result.cost_usd,
                files_modified=result.files_modified,
            )
            # 写回会话映射，下次同一 chatid 自动续接
            if result.session_id:
                chat_session_store.set(chatid, result.session_id)
            logger.info("async task done | task_id=%s session=%s cost=%.4f files=%s",
                        record.task_id, result.session_id,
                        result.cost_usd or 0, result.files_modified)
            try:
                post_json(AGENTPLUS_UPDATE_ASYNC, {
                    "messageid": messageid,
                    "token": update_token,
                    "params": {
                        "title": "Claude Code 执行完成",
                        "content": result.result_text or "任务已完成",
                        "status": "done",
                        "image_urls": [],
                        "additional_tags": {
                            "task_id": record.task_id,
                            "session_id": result.session_id,
                            "cost_usd": result.cost_usd,
                            "files_modified": result.files_modified,
                            "started_time": started_time,
                            "finished_time": time.strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    }
                })
            except Exception:
                pass

    # 4. 启动后台执行。run_claude_async 内部的 _validate_working_dir 若抛异常，
    #    on_done 不会被调用，slot 也不会被释放，因此用 try/finally 兜底。
    try:
        thread = run_claude_async(
            prompt=safe_prompt,
            working_dir=working_dir,
            on_progress=on_progress,
            on_done=on_done,
            session_id=session_id,
            progress_interval=progress_interval,
            timeout=timeout,
            allowed_dirs=allowed_dirs or None,
        )
    except Exception as e:
        task_manager.mark_error(record, str(e))
        logger.error("async task launch failed | task_id=%s error=%s", record.task_id, e)
        return jsonify({"statusCode": 0, "message": f"启动任务失败: {str(e)}"}), 500

    record.thread = thread

    # 5. 立即返回，任务在后台执行
    return jsonify({
        "statusCode": 1,
        "returnData": {
            "message": "任务已启动，结果将通过 AgentPlus 异步推送",
            "task_id": record.task_id,
        }
    })


# ---------------------------------------------------------------------------
# /amcp/claude_file  —  接收文件并分析
# ---------------------------------------------------------------------------

@blueprint.route("/amcp/claude_file", methods=["POST"])
def amcp_claude_file():
    """
    input 字段：
        file_url      (str, 必须)  AgentPlus 提供的文件 URL
        prompt        (str, 可选)  附加给 Claude Code 的指令，默认"分析这个文件"
        working_dir   (str, 可选)  目标工作目录
        session_id    (str, 可选)  续接上一轮会话
        async_mode    (bool, 可选) 是否用异步模式，默认 False（同步）
    params 字段：
        auth_token            (str)
        default_working_dir   (str)
        allowed_working_dirs  (list)
        sync_timeout          (int)  同步超时秒数，默认 60
    """
    data = request.get_json()
    if not data:
        return jsonify({"statusCode": 0, "message": "请求体不能为空"}), 400

    params = data.get("params", {})
    args = data.get("args", {})
    input_data = data.get("input", {})

    if not _check_auth(params):
        return jsonify({"statusCode": 0, "message": "鉴权失败"}), 401

    file_url = input_data.get("file_url", "").strip()
    if not file_url:
        return jsonify({"statusCode": 0, "message": "input.file_url 不能为空"}), 400

    user_prompt = input_data.get("prompt", "请分析这个文件的内容，并给出详细说明。").strip()

    try:
        working_dir = _get_working_dir(params, input_data)
        allowed_dirs = _get_allowed_dirs(params)
        session_id = input_data.get("session_id")
        timeout = int(params.get("sync_timeout", 60))

        logger.info("file task | url=%s dir=%s", file_url[:80], working_dir)

        # 下载文件到临时目录，无论后续是否出错都要清理
        tmp_path = _download_file(file_url)
        try:
            file_name = os.path.basename(tmp_path)

            # 安全前缀 + 文件路径 + 用户指令
            full_prompt = (
                f"{_PROMPT_PREFIX}"
                f"我有一个文件，已保存在本地路径：{tmp_path}\n"
                f"文件名：{file_name}\n\n"
                f"任务：{user_prompt}"
            )

            result = run_claude_sync(
                prompt=full_prompt,
                working_dir=working_dir,
                session_id=session_id,
                timeout=timeout,
                allowed_dirs=allowed_dirs or None,
            )
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

        if result.error:
            logger.warning("file task failed | error=%s", result.error)
            return jsonify({"statusCode": 0, "message": result.error}), 500

        logger.info("file task done | session=%s cost=%.4f", result.session_id, result.cost_usd or 0)
        return jsonify({
            "statusCode": 1,
            "returnData": {
                "result": result.result_text,
                "session_id": result.session_id,
                "cost_usd": result.cost_usd,
                "files_modified": result.files_modified,
            }
        })

    except (ValueError, PermissionError) as e:
        return jsonify({"statusCode": 0, "message": str(e)}), 400
    except Exception as e:
        logger.exception("file task exception")
        return jsonify({"statusCode": 0, "message": f"内部错误: {str(e)}"}), 500


# ---------------------------------------------------------------------------
# /amcp/claude  —  统一入口（自动 sync/async 切换）
# ---------------------------------------------------------------------------

@blueprint.route("/amcp/claude", methods=["POST"])
def amcp_claude():
    """
    统一入口：用户只需使用这一个工具，无需判断任务快慢。
    服务器策略：
      - 先用较短的 quick_timeout（默认 25s）尝试同步执行
      - 如果超时，自动升级为异步模式，在 AgentPlus 推送进度
      - 同一 chatid 的对话自动续接 Claude Code 会话上下文

    input 字段：
        prompt        (str, 必须)  发给 Claude Code 的指令
        project       (str, 可选)  项目别名（在 params.projects 中配置）
        working_dir   (str, 可选)  目标工作目录（project 优先）
        new_session   (bool, 可选) 为 true 时强制开启新对话，清除历史上下文
    params 字段：
        auth_token            (str)
        default_working_dir   (str)
        allowed_working_dirs  (list)
        projects              (dict)  项目别名字典
        quick_timeout         (int)   同步尝试的超时秒数，默认 25
        async_timeout         (int)   升级异步后的最大秒数，默认 300
        progress_interval     (int)   进度推送间隔，默认 4
    """
    data = request.get_json()
    if not data:
        return jsonify({"statusCode": 0, "message": "请求体不能为空"}), 400

    params = data.get("params", {})
    args = data.get("args", {})
    input_data = data.get("input", {})

    if not _check_auth(params):
        return jsonify({"statusCode": 0, "message": "鉴权失败"}), 401

    prompt = input_data.get("prompt", "").strip()
    if not prompt:
        return jsonify({"statusCode": 0, "message": "input.prompt 不能为空"}), 400

    chatid = args.get("chatid", "")
    try:
        working_dir = _resolve_working_dir(params, input_data)
        allowed_dirs = _get_allowed_dirs(params)
        session_id, auto_continued = _resolve_session(params, input_data, chatid)
        quick_timeout = int(params.get("quick_timeout", 25))
        safe_prompt = _PROMPT_PREFIX + prompt
    except (ValueError, PermissionError) as e:
        return jsonify({"statusCode": 0, "message": str(e)}), 400

    logger.info("unified task | dir=%s session=%s auto=%s prompt_len=%d",
                working_dir, session_id, auto_continued, len(prompt))

    # --- 阶段一：先尝试同步快速执行 ---
    result = run_claude_sync(
        prompt=safe_prompt,
        working_dir=working_dir,
        session_id=session_id,
        timeout=quick_timeout,
        allowed_dirs=allowed_dirs or None,
    )

    if result.exit_code != -1:
        # 在超时前完成了（成功或报错）
        if result.error:
            logger.warning("unified task failed (sync) | error=%s", result.error)
            return jsonify({"statusCode": 0, "message": result.error}), 500

        if result.session_id:
            chat_session_store.set(chatid, result.session_id)
        logger.info("unified task done (sync) | session=%s cost=%.4f",
                    result.session_id, result.cost_usd or 0)
        return jsonify({
            "statusCode": 1,
            "returnData": {
                "result": result.result_text,
                "session_id": result.session_id,
                "continued": auto_continued,
                "mode": "sync",
                "cost_usd": result.cost_usd,
                "files_modified": result.files_modified,
            }
        })

    # --- 阶段二：同步超时，自动升级为异步 ---
    logger.info("unified task timed out after %ds, upgrading to async", quick_timeout)

    if not task_manager.acquire_slot(timeout=2.0):
        return jsonify({"statusCode": 0, "message": "服务器当前任务已满，请稍后重试"}), 429

    try:
        async_timeout = int(params.get("async_timeout", 300))
        progress_interval = int(params.get("progress_interval", 4))
        started_time = time.strftime("%Y-%m-%d %H:%M:%S")
        continued_hint = "（续接上一轮对话）" if auto_continued else ""

        ap_result = post_json(AGENTPLUS_CREATE_ASYNC, {
            "chatid": chatid,
            "token": args.get("create_async_message_token"),
            "params": {
                "title": f"Claude Code 执行中{continued_hint}",
                "content": f"任务较复杂，已自动切换异步模式：{prompt[:80]}{'...' if len(prompt) > 80 else ''}",
                "status": "running",
                "image_urls": [],
                "additional_tags": {"started_time": started_time, "continued": auto_continued}
            }
        })
        messageid = ap_result["returnData"]["messageid"]
        record = task_manager.create_task(prompt=prompt, working_dir=working_dir)
        logger.info("unified task async | task_id=%s", record.task_id)

    except Exception as e:
        task_manager.release_slot()
        logger.error("unified async init failed | %s", e)
        return jsonify({"statusCode": 0, "message": f"升级异步模式失败: {str(e)}"}), 500

    update_token = args.get("update_async_message_token")

    def on_progress(content_so_far, files):
        task_manager.update_progress(record, content_so_far, files)
        try:
            post_json(AGENTPLUS_UPDATE_ASYNC, {
                "messageid": messageid,
                "token": update_token,
                "params": {
                    "title": f"Claude Code 执行中{continued_hint}",
                    "content": _smart_truncate(content_so_far, 500) or "处理中...",
                    "status": "running",
                    "image_urls": [],
                    "additional_tags": {"task_id": record.task_id, "files_modified": files}
                }
            })
        except Exception as e:
            logger.debug("progress push failed | %s", e)

    def on_done(result):
        if result.error:
            task_manager.mark_error(record, result.error)
            logger.warning("unified async error | task_id=%s error=%s", record.task_id, result.error)
            try:
                post_json(AGENTPLUS_UPDATE_ASYNC, {
                    "messageid": messageid, "token": update_token,
                    "params": {"title": "Claude Code 执行失败", "status": "error",
                               "content": f"错误: {result.error}",
                               "additional_tags": {"task_id": record.task_id}}
                })
            except Exception:
                pass
        else:
            task_manager.mark_done(record, result.result_text, result.session_id,
                                   result.cost_usd, result.files_modified)
            if result.session_id:
                chat_session_store.set(chatid, result.session_id)
            logger.info("unified async done | task_id=%s session=%s cost=%.4f",
                        record.task_id, result.session_id, result.cost_usd or 0)
            try:
                post_json(AGENTPLUS_UPDATE_ASYNC, {
                    "messageid": messageid, "token": update_token,
                    "params": {
                        "title": "Claude Code 执行完成",
                        "content": result.result_text or "任务已完成",
                        "status": "done", "image_urls": [],
                        "additional_tags": {
                            "task_id": record.task_id, "session_id": result.session_id,
                            "cost_usd": result.cost_usd, "files_modified": result.files_modified,
                            "started_time": started_time,
                            "finished_time": time.strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    }
                })
            except Exception:
                pass

    try:
        thread = run_claude_async(
            prompt=safe_prompt, working_dir=working_dir,
            on_progress=on_progress, on_done=on_done,
            session_id=session_id, progress_interval=progress_interval,
            timeout=async_timeout, allowed_dirs=allowed_dirs or None,
        )
    except Exception as e:
        task_manager.mark_error(record, str(e))
        return jsonify({"statusCode": 0, "message": f"启动异步任务失败: {str(e)}"}), 500

    record.thread = thread
    return jsonify({
        "statusCode": 1,
        "returnData": {
            "message": "任务较复杂，已自动切换异步模式，结果将通过 AgentPlus 推送",
            "task_id": record.task_id,
            "mode": "async",
        }
    })


# ---------------------------------------------------------------------------
# /amcp/claude_cancel  —  取消正在执行的异步任务
# ---------------------------------------------------------------------------

@blueprint.route("/amcp/claude_cancel", methods=["POST"])
def amcp_claude_cancel():
    """
    input 字段：
        task_id  (str, 必须)  由 claude_async 或 claude 异步模式返回的 task_id
    """
    data = request.get_json() or {}
    params = data.get("params", {})
    input_data = data.get("input", {})

    if not _check_auth(params):
        return jsonify({"statusCode": 0, "message": "鉴权失败"}), 401

    task_id = input_data.get("task_id", "").strip()
    if not task_id:
        return jsonify({"statusCode": 0, "message": "input.task_id 不能为空"}), 400

    record = task_manager.get_task(task_id)
    if not record:
        return jsonify({"statusCode": 0, "message": "任务不存在或已过期"}), 404

    from task_manager import TaskStatus
    if record.status != TaskStatus.RUNNING:
        return jsonify({"statusCode": 0, "message": f"任务已结束（状态: {record.status}）"}), 400

    # 通过 thread 对象无法直接 kill 子进程，在 task_manager 上标记取消信号
    # claude_runner 的后台线程会在下一次 on_done 时感知到并跳过推送
    task_manager.mark_error(record, "用户取消")
    logger.info("task cancelled | task_id=%s", task_id)

    return jsonify({
        "statusCode": 1,
        "returnData": {"message": "已发送取消信号，任务将在当前步骤完成后停止"}
    })


# ---------------------------------------------------------------------------
# /amcp/health  —  健康检查（用于 AgentPlus 连通性确认）
# ---------------------------------------------------------------------------

@blueprint.route("/amcp/health", methods=["GET", "POST"])
def amcp_health():
    import shutil
    claude_available = shutil.which("claude") is not None
    running_tasks = sum(
        1 for r in task_manager.list_tasks()
        if r["status"] == "running"
    )
    return jsonify({
        "statusCode": 1,
        "returnData": {
            "status": "ok",
            "claude_available": claude_available,
            "running_tasks": running_tasks,
            "max_concurrent": 3,
        }
    })


# ---------------------------------------------------------------------------
# /amcp/task_status  —  查询任务状态（可选调试用）
# ---------------------------------------------------------------------------

@blueprint.route("/amcp/task_status", methods=["POST"])
def amcp_task_status():
    """
    input 字段：
        task_id  (str, 必须)
    """
    data = request.get_json() or {}
    params = data.get("params", {})
    input_data = data.get("input", {})

    if not _check_auth(params):
        return jsonify({"statusCode": 0, "message": "鉴权失败"}), 401

    task_id = input_data.get("task_id", "").strip()
    if not task_id:
        return jsonify({"statusCode": 0, "message": "input.task_id 不能为空"}), 400

    record = task_manager.get_task(task_id)
    if not record:
        return jsonify({"statusCode": 0, "message": "任务不存在或已过期"}), 404

    return jsonify({
        "statusCode": 1,
        "returnData": record.to_dict()
    })


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------

def _download_file(url: str, max_size_mb: int = 20) -> str:
    """下载文件到系统临时目录，返回本地路径"""
    resp = requests.get(url, timeout=30, stream=True)
    resp.raise_for_status()

    # 从 Content-Disposition 或 URL 提取文件名
    suffix = ""
    content_disp = resp.headers.get("Content-Disposition", "")
    if "filename=" in content_disp:
        suffix = "." + content_disp.split("filename=")[-1].strip('"').split(".")[-1]
    else:
        url_path = url.split("?")[0]
        if "." in os.path.basename(url_path):
            suffix = "." + url_path.split(".")[-1]

    fd, tmp_path = tempfile.mkstemp(suffix=suffix)
    max_bytes = max_size_mb * 1024 * 1024
    downloaded = 0

    with os.fdopen(fd, "wb") as f:
        for chunk in resp.iter_content(chunk_size=8192):
            downloaded += len(chunk)
            if downloaded > max_bytes:
                raise ValueError(f"文件超过 {max_size_mb}MB 大小限制")
            f.write(chunk)

    return tmp_path


def _smart_truncate(text: str, max_len: int) -> str:
    """
    进度推送时截断文本：保留开头 1/3 + 末尾 2/3。
    开头让用户知道任务在做什么，末尾是最新进展。
    """
    if len(text) <= max_len:
        return text
    head = max_len // 3
    tail = max_len - head
    return text[:head] + "\n...\n" + text[-tail:]
