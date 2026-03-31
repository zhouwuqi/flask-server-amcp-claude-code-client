import threading
import time
import uuid
from typing import Optional
from enum import Enum


class TaskStatus(str, Enum):
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"


class TaskRecord:
    def __init__(self, task_id: str, prompt: str, working_dir: str):
        self.task_id = task_id
        self.prompt = prompt
        self.working_dir = working_dir
        self.status: TaskStatus = TaskStatus.RUNNING
        self.created_at: float = time.time()
        self.updated_at: float = time.time()
        self.result_text: str = ""
        self.session_id: Optional[str] = None
        self.cost_usd: Optional[float] = None
        self.files_modified: list = []
        self.error: Optional[str] = None
        # 关联的后台线程（可用于 join）
        self.thread: Optional[threading.Thread] = None

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "result_text": self.result_text,
            "session_id": self.session_id,
            "cost_usd": self.cost_usd,
            "files_modified": self.files_modified,
            "error": self.error,
        }


class TaskManager:
    """
    全局任务注册表，负责：
    - 分配 task_id
    - 并发数控制（信号量）
    - 任务生命周期管理
    - 过期任务自动清理
    """

    def __init__(self, max_concurrent: int = 3, ttl_seconds: int = 3600):
        self._tasks: dict[str, TaskRecord] = {}
        self._lock = threading.Lock()
        self._semaphore = threading.Semaphore(max_concurrent)
        self._ttl = ttl_seconds
        # 启动清理守护线程
        self._start_cleanup_thread()

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    def create_task(self, prompt: str, working_dir: str) -> TaskRecord:
        task_id = str(uuid.uuid4())
        record = TaskRecord(task_id=task_id, prompt=prompt, working_dir=working_dir)
        with self._lock:
            self._tasks[task_id] = record
        return record

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        with self._lock:
            return self._tasks.get(task_id)

    def acquire_slot(self, timeout: float = 5.0) -> bool:
        """申请一个并发执行槽，失败（并发已满）返回 False"""
        return self._semaphore.acquire(timeout=timeout)

    def release_slot(self):
        self._semaphore.release()

    def update_progress(self, record: TaskRecord, content: str, files: list):
        with self._lock:
            record.result_text = content
            record.files_modified = list(files)
            record.updated_at = time.time()

    def mark_done(self, record: TaskRecord, result_text: str,
                  session_id: Optional[str], cost_usd: Optional[float],
                  files_modified: list):
        with self._lock:
            record.result_text = result_text
            record.session_id = session_id
            record.cost_usd = cost_usd
            record.files_modified = files_modified
            record.status = TaskStatus.DONE
            record.updated_at = time.time()
        self.release_slot()

    def mark_error(self, record: TaskRecord, error: str):
        with self._lock:
            record.error = error
            record.status = TaskStatus.ERROR
            record.updated_at = time.time()
        self.release_slot()

    def list_tasks(self) -> list:
        with self._lock:
            return [r.to_dict() for r in self._tasks.values()]

    # ------------------------------------------------------------------
    # 内部清理
    # ------------------------------------------------------------------

    def _cleanup_expired(self):
        now = time.time()
        with self._lock:
            expired = [
                tid for tid, rec in self._tasks.items()
                if rec.status in (TaskStatus.DONE, TaskStatus.ERROR)
                and (now - rec.updated_at) > self._ttl
            ]
            for tid in expired:
                del self._tasks[tid]

    def _start_cleanup_thread(self):
        def _loop():
            while True:
                time.sleep(600)  # 每 10 分钟清理一次
                self._cleanup_expired()

        t = threading.Thread(target=_loop, daemon=True)
        t.start()


class ChatSessionStore:
    """
    维护 AgentPlus chatid → Claude Code session_id 的映射。
    让同一个 AgentPlus 对话中的多次调用自动续接同一个 Claude Code 会话，
    用户无需手动传递 session_id。
    TTL 默认 24 小时，防止无限积累。
    """

    def __init__(self, ttl_seconds: int = 86400):
        self._store: dict[str, tuple[str, float]] = {}  # chatid -> (session_id, updated_at)
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
        self._start_cleanup_thread()

    def get(self, chatid: str) -> Optional[str]:
        if not chatid:
            return None
        with self._lock:
            entry = self._store.get(chatid)
            if entry is None:
                return None
            session_id, updated_at = entry
            if time.time() - updated_at > self._ttl:
                del self._store[chatid]
                return None
            return session_id

    def set(self, chatid: str, session_id: str):
        if not chatid or not session_id:
            return
        with self._lock:
            self._store[chatid] = (session_id, time.time())

    def clear(self, chatid: str):
        """手动清除某个 chat 的会话，下次从新开始"""
        with self._lock:
            self._store.pop(chatid, None)

    def _start_cleanup_thread(self):
        def _loop():
            while True:
                time.sleep(3600)
                now = time.time()
                with self._lock:
                    expired = [
                        cid for cid, (_, updated_at) in self._store.items()
                        if now - updated_at > self._ttl
                    ]
                    for cid in expired:
                        del self._store[cid]

        threading.Thread(target=_loop, daemon=True).start()


# 全局单例
task_manager = TaskManager(max_concurrent=3, ttl_seconds=3600)
chat_session_store = ChatSessionStore(ttl_seconds=86400)
