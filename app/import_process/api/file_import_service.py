import json
import os
import shutil
import uuid
from collections import Counter, defaultdict, deque
from typing import List
from datetime import datetime
from pathlib import Path, PureWindowsPath
import uvicorn
# 第三方库
from fastapi import FastAPI, UploadFile, File, BackgroundTasks, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
# 项目内部工具/配置/客户端
from app.clients.minio_utils import get_minio_client
from app.clients.milvus_utils import get_ready_milvus_client, MilvusUnavailableError
from app.conf.milvus_config import milvus_config
from app.utils.path_util import PROJECT_ROOT
from app.utils.task_utils import (
    add_running_task,
    add_done_task,
    clear_running_tasks,
    clear_task,
    get_task_status,
    update_task_status,
    set_task_result,
)
from app.import_process.agent.nodes.node_pdf_to_md import MineruImportError, MineruPendingError
from app.import_process.agent.nodes.node_entry import document_suffix, SUPPORTED_DOCUMENT_TYPES
from app.import_process.agent.state import get_default_state
from app.import_process.agent.main_graph import kb_import_app  # LangGraph全流程编译实例
from app.import_process.task_progress import (
    find_task_dir,
    load_task_progress,
    save_task_progress,
    task_progress,
    write_task_json,
)
from app.lm.embedding_utils import BgeM3InitializationError
from app.core.logger import logger  # 项目统一日志工具

# 初始化FastAPI应用实例
# 标题和描述会在Swagger文档(http://ip:port/docs)中展示
app = FastAPI(
    title="File Import Service",
    description="Web service for uploading files to Knowledge Base (PDF/MD → 解析 → 切分 → 向量化 → Milvus/KG入库)"
)

# 跨域中间件配置：解决前端调用后端接口的跨域限制
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 允许所有前端域名访问（生产环境建议指定具体域名）
    allow_credentials=True,  # 允许携带Cookie等认证信息
    allow_methods=["*"],  # 允许所有HTTP方法（GET/POST/PUT/DELETE等）
    allow_headers=["*"],  # 允许所有请求头
)


# --------------------------
# 静态页面路由：返回文件导入前端页面import.html
# 访问地址：http://localhost:8000/import.html
# --------------------------
@app.get("/import.html", response_class=FileResponse)
async def get_import_page():
    """返回文件导入前端页面：import.html"""
    # 拼接HTML文件绝对路径，基于项目根目录定位
    html_abs_path = PROJECT_ROOT / "app/import_process/page/import.html"
    # 日志记录页面访问的文件路径，方便排查文件不存在问题
    logger.info(f"前端页面访问，文件绝对路径：{html_abs_path}")

    # 校验文件是否存在，不存在则抛出404异常
    if not os.path.exists(html_abs_path):
        logger.error(f"前端页面文件不存在，路径：{html_abs_path}")
        raise HTTPException(status_code=404, detail="import.html page not found")

    # 以FileResponse返回HTML文件，浏览器自动渲染
    return FileResponse(
        path=html_abs_path,
        media_type="text/html",  # 显式指定媒体类型为HTML，确保浏览器正确解析
        headers={"Cache-Control": "no-cache"},
    )


# --------------------------
# 后台任务：LangGraph全流程执行
# 独立于主请求线程，由BackgroundTasks触发，避免阻塞接口响应
# --------------------------
def run_graph_task(
    task_id: str,
    local_dir: str,
    local_file_path: str,
    *,
    cached_chunks: list[dict] | None = None,
    item_name: str = "",
    parsed_markdown: str = "",
    resume_indexed: bool = False,
):
    """
    LangGraph全流程执行后台任务
    核心流程：初始化状态 → 流式执行图节点 → 实时更新任务状态 → 异常捕获
    任务状态更新：pending → processing → completed/failed
    节点进度更新：每完成一个节点，将节点名加入done_list，供前端轮询查看

    :param task_id: 全局唯一任务ID，关联单个文件的全流程处理
    :param local_dir: 该任务的本地文件存储目录（含临时文件/解析结果）
    :param local_file_path: 上传文件的本地绝对路径
    """
    try:
        # 1. 更新任务全局状态为：处理中
        update_task_status(task_id, "processing")
        set_task_result(task_id, "file_name", Path(local_file_path).name)
        set_task_result(task_id, "error", "")
        logger.info(f"[{task_id}] 开始执行LangGraph全流程，本地文件路径：{local_file_path}")

        # 2. 初始化LangGraph状态：加载默认状态 + 注入当前任务的核心参数
        init_state = get_default_state()
        init_state["task_id"] = task_id  # 任务ID关联
        init_state["local_dir"] = local_dir  # 任务本地目录
        init_state["local_file_path"] = local_file_path  # 上传文件本地路径
        if parsed_markdown:
            for stage in ("upload_file", "node_entry", "node_pdf_to_md"):
                add_done_task(task_id, stage)
            init_state["md_path"] = parsed_markdown
        if cached_chunks:
            stages = ["upload_file", "node_entry", "node_md_img", "node_document_split"]
            if Path(local_file_path).suffix.lower() == ".pdf":
                stages.insert(2, "node_pdf_to_md")
            if all("dense_vector" in chunk and "sparse_vector" in chunk for chunk in cached_chunks):
                stages.extend(("node_item_name_recognition", "node_bge_embedding"))
            if resume_indexed and item_name:
                indexed_chunks = _restore_indexed_chunks(cached_chunks, item_name, Path(local_file_path).stem)
                if indexed_chunks is not None:
                    cached_chunks = indexed_chunks
                    stages.append("node_import_milvus")
                    init_state["resume_graph"] = True
            for stage in stages:
                add_done_task(task_id, stage)
            init_state["chunks"] = cached_chunks
            init_state["item_name"] = item_name
        save_task_progress(task_id, Path(local_dir))

        # 3. 流式执行LangGraph全流程（stream模式：实时获取每个节点的执行结果）
        for event in kb_import_app.stream(init_state):
            for node_name, node_result in event.items():
                # 记录每个节点完成的日志，包含任务ID和节点名，方便追踪执行顺序
                logger.info(f"[{task_id}] LangGraph节点执行完成：{node_name}")
                # 将完成的节点名加入【已完成列表】，前端轮询/status/{task_id}可实时获取
                add_done_task(task_id, node_name)
                if node_name in ("node_item_name_recognition", "node_bge_embedding"):
                    checkpoint = {"item_name": node_result.get("item_name", "")}
                    if node_name == "node_bge_embedding":
                        checkpoint["chunks"] = node_result["chunks"]
                    write_task_json(Path(local_dir) / "vector-checkpoint.json", checkpoint)
                save_task_progress(task_id, Path(local_dir))

        # 4. 全流程执行完成，更新任务全局状态为：已完成
        update_task_status(task_id, "completed")
        logger.info(f"[{task_id}] LangGraph全流程执行完毕，任务完成")

    except MineruPendingError as error:
        set_task_result(task_id, "error", str(error))
        update_task_status(task_id, "waiting")
        logger.info(f"[{task_id}] 导入暂停，等待 MinerU 解析结果")
    except Exception as e:
        # 5. 捕获全流程异常，更新任务全局状态为：失败，并记录错误日志（含堆栈）
        message = str(e) if isinstance(e, (MineruImportError, BgeM3InitializationError, MilvusUnavailableError)) else "导入失败，详情见导入服务日志。"
        set_task_result(task_id, "error", message)
        update_task_status(task_id, "failed")
        logger.error(f"[{task_id}] LangGraph全流程执行失败，异常信息：{str(e)}", exc_info=True)
    finally:
        clear_running_tasks(task_id)
        save_task_progress(task_id, Path(local_dir))


# --------------------------
# 核心接口：文件上传接口
# 支持多文件上传，核心流程：接收文件 → 本地保存 → MinIO上传 → 启动后台任务
# 访问地址：http://localhost:8000/upload （POST请求，form-data格式传参）
# --------------------------
@app.post("/upload", summary="文件上传接口", description="支持多文件批量上传，自动触发知识库导入全流程")
async def upload_files(background_tasks: BackgroundTasks, files: List[UploadFile] = File(...)):
    """
    文件上传核心接口
    1. 接收前端上传的多文件（PDF/MD为主）
    2. 按「日期/任务ID」分层保存到本地输出目录，避免文件冲突
    3. 将文件上传至MinIO对象存储，做持久化保存
    4. 为每个文件生成唯一TaskID，启动独立的LangGraph后台处理任务
    5. 实时更新任务状态，供前端轮询监控进度

    :param background_tasks: FastAPI后台任务对象，用于异步执行LangGraph流程
    :param files: 前端上传的文件列表（form-data格式）
    :return: 包含上传结果和所有任务ID的JSON响应
    """
    # 先校验整批文件，避免无效输入留下文件或后台任务。
    for file in files:
        name = file.filename or ""
        windows_path = PureWindowsPath(name)
        if not name or Path(name).name != name or windows_path.name != name or windows_path.is_reserved():
            raise HTTPException(status_code=400, detail="文件名无效。")
        try:
            suffix = document_suffix(name)
        except ValueError as error:
            raise HTTPException(status_code=415, detail=str(error)) from error
        if file.size == 0:
            raise HTTPException(status_code=400, detail="文件内容为空。")
        if suffix == ".pdf":
            header = await file.read(1024)
            await file.seek(0)
            if b"%PDF-" not in header:
                raise HTTPException(status_code=422, detail="文件内容不是有效的 PDF。")

    # 1. 构建本地存储根目录：项目根目录/output/YYYYMMDD（按日期分层，方便管理）
    date_based_root_dir = os.path.join(PROJECT_ROOT / "output", datetime.now().strftime("%Y%m%d"))
    # 初始化任务ID列表，用于返回给前端（一个文件对应一个TaskID）
    task_ids = []

    # 2. 遍历处理每个上传的文件（多文件批量处理，各自独立生成TaskID）
    for file in files:
        # 生成全局唯一TaskID（UUID4），作为单个文件的全流程标识
        task_id = str(uuid.uuid4())
        task_ids.append(task_id)
        logger.info(f"[{task_id}] 开始处理上传文件，文件名：{file.filename}，文件类型：{file.content_type}")

        # 3. 标记「文件上传」阶段为「运行中」，前端轮询可查
        add_running_task(task_id, "upload_file")

        # 4. 构建该任务的本地独立目录：output/YYYYMMDD/TaskID，避免多文件重名冲突
        task_local_dir = os.path.join(date_based_root_dir, task_id)
        os.makedirs(task_local_dir, exist_ok=True)  # 目录不存在则创建，存在则不做处理
        # 构建上传文件的本地保存绝对路径
        local_file_abs_path = os.path.join(task_local_dir, file.filename)

        # 5. 将上传的文件保存到本地临时目录（后续MinIO上传/文件解析均基于此文件）
        with open(local_file_abs_path, "wb") as file_buffer:
            shutil.copyfileobj(file.file, file_buffer)
        logger.info(f"[{task_id}] 文件已保存至本地，路径：{local_file_abs_path}")

        # 6. 将本地文件上传至MinIO对象存储，做持久化保存
        # 从环境变量获取MinIO的PDF存储目录配置
        minio_pdf_base_dir = os.getenv("MINIO_PDF_DIR", "pdf_files")  # 缺省值：pdf_files
        # 构建MinIO中的文件对象名：配置目录/YYYYMMDD/文件名（按日期分层，和本地一致）
        minio_object_name = f"{minio_pdf_base_dir}/{datetime.now().strftime('%Y%m%d')}/{file.filename}"
        try:
            # 获取MinIO客户端实例
            minio_client = get_minio_client()
            if minio_client is None:
                # MinIO客户端获取失败，抛出500服务异常
                raise HTTPException(status_code=500,
                                    detail="MinIO service connection failed, please check MinIO config")
            # 从环境变量获取MinIO的桶名配置
            minio_bucket_name = os.getenv("MINIO_BUCKET_NAME", "kb-import-bucket")  # 缺省值：kb-import-bucket

            # 本地文件上传至MinIO（同名文件会自动覆盖，保证文件最新）
            minio_client.fput_object(
                bucket_name=minio_bucket_name,
                object_name=minio_object_name,
                file_path=local_file_abs_path,
                content_type=file.content_type  # 传递文件原始MIME类型
            )
            logger.info(f"[{task_id}] 文件已成功上传至MinIO，桶名：{minio_bucket_name}，对象名：{minio_object_name}")
        except Exception as e:
            # MinIO上传失败，记录警告日志（不中断后续流程，本地文件仍可继续处理）
            logger.warning(f"[{task_id}] 文件上传MinIO失败，将继续执行本地处理流程，异常信息：{str(e)}", exc_info=True)

        # 7. 标记「文件上传」阶段为「已完成」，前端轮询可查
        add_done_task(task_id, "upload_file")

        # 8. 将LangGraph全流程处理加入FastAPI后台任务（异步执行，不阻塞当前接口响应）
        update_task_status(task_id, "pending")
        background_tasks.add_task(run_graph_task, task_id, task_local_dir, local_file_abs_path)
        logger.info(f"[{task_id}] 已将LangGraph全流程加入后台任务，任务已启动")

    # 9. 所有文件处理完毕，返回上传成功信息和所有TaskID（前端基于TaskID轮询进度）
    logger.info(f"多文件上传处理完毕，共处理{len(files)}个文件，生成TaskID列表：{task_ids}")
    return {
        "code": 200,
        "message": f"Files uploaded successfully, total: {len(files)}",
        "task_ids": task_ids
    }


def _read_checkpoint(directory: Path, name: str, default):
    try:
        return json.loads((directory / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _restore_indexed_chunks(chunks: list[dict], item_name: str, file_title: str) -> list[dict] | None:
    fields = ("content", "title", "parent_title", "part")

    def key(chunk):
        return tuple(chunk.get(field) for field in fields)

    client = get_ready_milvus_client()
    expression = f"item_name == {json.dumps(item_name, ensure_ascii=False)} and file_title == {json.dumps(file_title, ensure_ascii=False)}"
    records = client.query(
        milvus_config.chunks_collection,
        filter=expression,
        output_fields=["chunk_id", *fields],
        consistency_level="Strong",
        timeout=10,
    )
    if Counter(map(key, records)) != Counter(map(key, chunks)):
        return None
    ids = defaultdict(deque)
    for record in records:
        ids[key(record)].append(str(record["chunk_id"]))
    return [dict(chunk, chunk_id=ids[key(chunk)].popleft()) for chunk in chunks]


@app.post("/retry/{task_id}", status_code=202)
async def retry_import(task_id: str, background_tasks: BackgroundTasks):
    directory = find_task_dir(task_id)
    prior = load_task_progress(task_id)
    if not directory or not prior:
        raise HTTPException(status_code=404, detail="找不到该导入任务。")
    if get_task_status(task_id) in {"pending", "processing", "completed"} or prior["status"] == "completed":
        raise HTTPException(status_code=409, detail="任务正在运行或已完成。")

    originals = [
        path for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in SUPPORTED_DOCUMENT_TYPES and path.resolve().parent == directory.resolve()
    ]
    source = next((path for path in originals if path.name == prior.get("file_name")), None)
    if source is None and len(originals) == 1:
        source = originals[0]
    if source is None:
        raise HTTPException(status_code=409, detail="找不到唯一的原始文件。")

    checkpoint = _read_checkpoint(directory, "vector-checkpoint.json", {})
    chunks = checkpoint.get("chunks") or _read_checkpoint(directory, "chunks.json", [])
    for chunk in chunks:
        if isinstance(chunk.get("sparse_vector"), dict):
            chunk["sparse_vector"] = {int(key): value for key, value in chunk["sparse_vector"].items()}
    md_dirs = ("parsed", "parsed-local", source.stem, f"{source.stem}_local")
    md_candidates = (directory / section / f"{source.stem}.md" for section in md_dirs)
    parsed_md = next(
        (str(path) for path in md_candidates if path.is_file()
         and path.resolve().is_relative_to(directory.resolve())),
        "",
    )

    clear_task(task_id)
    set_task_result(task_id, "file_name", source.name)
    set_task_result(task_id, "image_progress", prior.get("image_progress") or {})
    set_task_result(task_id, "pdf_detail", prior.get("pdf_detail") or "")
    add_done_task(task_id, "upload_file")
    update_task_status(task_id, "pending")
    save_task_progress(task_id, directory)
    background_tasks.add_task(
        run_graph_task, task_id, str(directory), str(source),
        cached_chunks=chunks, item_name=checkpoint.get("item_name", ""), parsed_markdown=parsed_md,
        resume_indexed="导入向量库" in prior["done_list"],
    )
    return {"task_id": task_id, "status": "pending"}


# --------------------------
# 核心接口：任务状态查询接口
# 前端轮询此接口获取单个任务的处理进度和状态
# 访问地址：http://localhost:8000/status/{task_id} （GET请求）
# --------------------------
@app.get("/status/{task_id}", summary="任务状态查询", description="根据TaskID查询单个文件的处理进度和全局状态")
async def get_task_progress(task_id: str):
    """
    任务状态查询接口
    前端轮询此接口（如每秒1次），获取任务的实时处理进度
    优先读取运行中任务的内存状态，重启后可查询已写入任务目录的状态。

    :param task_id: 全局唯一任务ID（由/upload接口返回）
    :return: 包含任务全局状态、已完成节点、运行中节点的JSON响应
    """
    task_status_info = task_progress(task_id)
    if not task_status_info["status"]:
        task_status_info = load_task_progress(task_id) or task_status_info
        if task_status_info["status"] in {"pending", "processing"}:
            task_status_info["status"] = "failed"
            task_status_info["running_list"] = []
            task_status_info["error"] = "上次导入已中断，可以继续原任务。"
    # 记录状态查询日志，方便追踪前端轮询情况
    logger.info(
        f"[{task_id}] 任务状态查询，当前状态：{task_status_info['status']}，已完成节点：{task_status_info['done_list']}")
    return task_status_info


# --------------------------
# 服务启动入口
# 直接运行此脚本即可启动FastAPI服务，无需额外执行uvicorn命令
# --------------------------
if __name__ == "__main__":
    """服务启动入口：本地开发环境直接运行"""
    logger.info("File Import Service 服务启动中...")
    # 启动uvicorn服务，绑定本地IP和8000端口，关闭自动重载（生产环境建议用workers多进程）
    uvicorn.run(
        app=app,
        host="127.0.0.1",  # 仅本地访问，生产环境改为0.0.0.0（允许所有IP访问）
        port=8000  # 服务端口
    )
