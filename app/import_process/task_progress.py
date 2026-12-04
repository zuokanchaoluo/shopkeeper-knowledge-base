"""导入任务的内存进度与本地快照。"""

import json
import uuid
from pathlib import Path

from app.core.logger import logger
from app.utils.path_util import PROJECT_ROOT
from app.utils.task_utils import get_done_task_list, get_running_task_list, get_task_result, get_task_status


def task_progress(task_id: str) -> dict:
    return {
        "code": 200,
        "task_id": task_id,
        "status": get_task_status(task_id),
        "done_list": get_done_task_list(task_id),
        "running_list": get_running_task_list(task_id),
        "error": get_task_result(task_id, "error"),
        "image_progress": get_task_result(task_id, "image_progress", {}),
        "pdf_detail": get_task_result(task_id, "pdf_detail"),
        "file_name": get_task_result(task_id, "file_name"),
    }


def write_task_json(path: Path, value: dict) -> None:
    temporary_file = path.with_suffix(".tmp")
    temporary_file.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temporary_file.replace(path)


def save_task_progress(task_id: str, local_dir: Path) -> None:
    try:
        write_task_json(local_dir / "task-status.json", task_progress(task_id))
    except OSError as error:
        logger.warning(f"[{task_id}] 无法保存导入进度：{error}")


def find_task_dir(task_id: str) -> Path | None:
    try:
        if str(uuid.UUID(task_id)) != task_id:
            return None
    except ValueError:
        return None

    root = (PROJECT_ROOT / "output").resolve()
    for directory in root.glob(f"*/{task_id}"):
        if directory.is_dir() and directory.resolve().is_relative_to(root):
            return directory
    return None


def load_task_progress(task_id: str) -> dict | None:
    directory = find_task_dir(task_id)
    if directory is not None:
        try:
            return json.loads((directory / "task-status.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            logger.warning(f"[{task_id}] 无法读取导入进度：{error}")
    return None
