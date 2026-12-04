# 系统库
import os
import json
import sys
import time
import requests
import zipfile
import shutil
from pathlib import Path
from threading import Lock
from uuid import UUID

# 项目内部库
from app.import_process.agent.state import ImportGraphState, create_default_state
from app.import_process.task_progress import save_task_progress, write_task_json
from app.utils.format_utils import format_state
from app.utils.task_utils import add_running_task, add_done_task, remove_running_task, set_task_result
from app.conf.mineru_config import mineru_config
from app.core.logger import logger  # 统一日志工具

# MinerU配置（缓存配置信息）
MINERU_BASE_URL = mineru_config.base_url
MINERU_API_TOKEN = mineru_config.api_key

_SUBMIT_LOCK = Lock()
_next_submit_time = 0.0
_SUBMIT_INTERVAL = 1.3
_RATE_LIMIT_COOLDOWN = 65


class MineruImportError(RuntimeError):
    """可直接展示给用户的 MinerU 导入错误。"""


class MineruPendingError(MineruImportError):
    """已上传的云端任务尚未返回解析结果。"""


class _MineruBatchFailed(MineruImportError):
    """云端给出了终态失败，重试时可以重新提交文件。"""


def _request_upload_link(url: str, headers: dict, payload: dict) -> requests.Response:
    global _next_submit_time

    # 本机多个导入任务共享提交间隔。429 表示申请未被接受，可以冷却后重试。
    for _ in range(2):
        with _SUBMIT_LOCK:
            delay = _next_submit_time - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            _next_submit_time = time.monotonic() + _SUBMIT_INTERVAL

        response = requests.post(url, headers=headers, json=payload, timeout=30)
        if response.status_code != 429:
            return response
        logger.warning("[获取上传链接] MinerU 限流，暂停提交后重试")
        with _SUBMIT_LOCK:
            _next_submit_time = max(_next_submit_time, time.monotonic() + _RATE_LIMIT_COOLDOWN)
        response.close()

    raise MineruImportError("MinerU 提交过于频繁（HTTP 429），请稍后重新导入。")


def step_1_validate_paths(state):
    """
    步骤1：校验PDF文件路径和输出目录
    核心职责：参数非空校验 | PDF文件有效性校验 | 输出目录自动创建
    返回：合法的PDF文件Path对象、输出目录Path对象
    异常：ValueError(参数缺失)、FileNotFoundError(文件无效)
    """
    log_prefix = "[step_1_validate_paths] "
    pdf_path = state.get("pdf_path", "").strip()
    local_dir = state.get("local_dir", "").strip()

    # 参数非空校验
    if not pdf_path:
        raise ValueError(f"{log_prefix}工作流状态缺失有效参数：pdf_path，当前值：{repr(pdf_path)}")
    if not local_dir:
        raise ValueError(f"{log_prefix}工作流状态缺失有效参数：local_dir，当前值：{repr(local_dir)}")

    # 转换为Path对象统一处理路径
    pdf_path_obj = Path(pdf_path)
    output_dir_obj = Path(local_dir)

    # PDF文件有效性校验（存在且为文件，非目录）
    if not pdf_path_obj.exists():
        raise FileNotFoundError(f"{log_prefix}PDF文件不存在，绝对路径：{pdf_path_obj.absolute()}")
    if not pdf_path_obj.is_file():
        raise FileNotFoundError(f"{log_prefix}指定路径非文件（是目录），绝对路径：{pdf_path_obj.absolute()}")

    # 确保输出目录存在，不存在则递归创建
    if not output_dir_obj.exists():
        logger.info(f"{log_prefix}输出目录不存在，自动创建：{output_dir_obj.absolute()}")
        output_dir_obj.mkdir(parents=True, exist_ok=True)

    return pdf_path_obj, output_dir_obj


def step_2_upload_and_poll(pdf_path_obj: Path, output_dir_obj: Path):
    """
    步骤2：上传PDF至MinerU并轮询解析任务状态
    核心流程：配置校验 → 获取上传链接 → 文件上传（含重试） → 任务轮询（直至完成/失败/超时）
    参数：pdf_path_obj-已校验的PDF Path对象；output_dir_obj-输出目录Path对象
    返回：解析结果ZIP包下载链接full_zip_url
    异常：ValueError(配置缺失)、RuntimeError(请求/上传失败)、TimeoutError(任务超时)
    """
    # 前置配置校验，拦截无效配置
    if not MINERU_BASE_URL or not MINERU_API_TOKEN:
        raise ValueError("MinerU配置缺失：请在.env中正确配置MINERU_BASE_URL和MINERU_API_TOKEN")
    logger.info(f"[配置校验] MinerU基础配置加载成功，开始处理文件：{pdf_path_obj.name}")

    # 构造请求头（符合HTTP规范，Bearer鉴权）
    request_headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {MINERU_API_TOKEN}"
    }
    checkpoint = output_dir_obj / "mineru-batch.json"
    try:
        batch_id = str(UUID(json.loads(checkpoint.read_text(encoding="utf-8"))["batch_id"]))
        logger.info("继续查询已上传的 MinerU 任务 {}", batch_id)
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        batch_id = _submit_pdf(pdf_path_obj, request_headers)
        write_task_json(checkpoint, {"batch_id": batch_id})
    try:
        return _poll_mineru(batch_id, request_headers)
    except _MineruBatchFailed:
        checkpoint.unlink(missing_ok=True)
        raise


def _submit_pdf(pdf_path_obj: Path, request_headers: dict) -> str:
    # 1. 调用批量接口，获取上传Signed URL和任务batch_id
    url_get_upload = f"{MINERU_BASE_URL}/file-urls/batch"
    req_data = {
        "files": [{"name": pdf_path_obj.name}],
        "model_version": "vlm"  # 官方推荐解析模型
    }
    logger.debug(f"[获取上传链接] 调用接口：{url_get_upload}，请求参数：{req_data}")
    resp = _request_upload_link(url_get_upload, request_headers, req_data)

    # 响应校验：先验HTTP状态，再验业务返回码
    if resp.status_code != 200:
        raise RuntimeError(f"[获取上传链接] 网络请求失败，状态码：{resp.status_code}，响应内容：{resp.text}")

    resp_data = resp.json()
    if resp_data["code"] != 0:
        raise RuntimeError(f"[获取上传链接] API业务错误，返回数据：{resp_data}")

    # 提取核心数据：上传链接和任务唯一标识
    signed_url = resp_data["data"]["file_urls"][0]
    batch_id = resp_data["data"]["batch_id"]
    logger.info(f"[获取上传链接] 成功，batch_id：{batch_id}，上传链接已生成")

    # 2. 读取PDF二进制数据，准备上传
    logger.info(f"[文件上传] 开始读取PDF文件：{pdf_path_obj.name}")
    with open(pdf_path_obj, "rb") as f:
        file_data = f.read()

    # 创建Session（复用TCP连接，禁用代理避免签名验证失败）
    upload_session = requests.Session()
    upload_session.trust_env = False

    try:
        # 首次上传：自动识别文件类型
        put_resp = upload_session.put(url=signed_url, data=file_data, timeout=60)
        # 重试逻辑：首次失败则强制指定PDF的Content-Type
        if put_resp.status_code != 200:
            logger.warning(f"[文件上传] 首次上传失败（状态码：{put_resp.status_code}），强制指定PDF类型重试")
            pdf_headers = {"Content-Type": "application/pdf"}
            put_resp = upload_session.put(url=signed_url, data=file_data, headers=pdf_headers, timeout=60)
            # 重试仍失败则抛出异常
            if put_resp.status_code != 200:
                raise RuntimeError(f"[文件上传] 重试后仍失败，状态码：{put_resp.status_code}，响应内容：{put_resp.text}")
        logger.info(f"[文件上传] 成功，文件{pdf_path_obj.name}已存入云存储")
    except Exception as e:
        raise RuntimeError(f"[文件上传] 网络异常导致上传失败，错误信息：{str(e)}")
    finally:
        # 无论成败，关闭Session释放网络连接，避免资源泄漏
        upload_session.close()
    return batch_id


def _poll_mineru(batch_id: str, request_headers: dict) -> str:
    poll_url = f"{MINERU_BASE_URL}/extract-results/batch/{batch_id}"
    start_time = time.monotonic()
    timeout_seconds = max(1, int(os.getenv("MINERU_WAIT_SECONDS") or "600"))
    poll_interval = 3      # 轮询间隔3秒（平衡查询频率和服务端压力）
    logger.info(f"[任务轮询] 开始监控任务状态，batch_id：{batch_id}，最大超时：{timeout_seconds}s")

    while True:
        # 超时检查：超过最大时间直接终止轮询
        elapsed_time = time.monotonic() - start_time
        if elapsed_time >= timeout_seconds:
            raise MineruPendingError("MinerU 暂未返回解析结果，稍后可继续查询已上传的任务。")

        # 发起轮询请求，短超时10秒，异常则重试
        try:
            poll_resp = requests.get(url=poll_url, headers=request_headers, timeout=10)
        except Exception as e:
            logger.warning(f"[任务轮询] 网络请求异常，{poll_interval}秒后重试：{str(e)}")
            time.sleep(poll_interval)
            continue

        # 处理HTTP响应错误：5xx服务端繁忙则重试，其他错误直接抛出
        if poll_resp.status_code != 200:
            if poll_resp.status_code == 404:
                raise _MineruBatchFailed("MinerU 任务已失效，可以重新提交解析。")
            if 500 <= poll_resp.status_code < 600:
                logger.warning(f"[任务轮询] 服务端繁忙（状态码：{poll_resp.status_code}），{poll_interval}秒后重试")
                time.sleep(poll_interval)
                continue
            else:
                raise RuntimeError(f"[任务轮询] HTTP请求失败，状态码：{poll_resp.status_code}，响应内容：{poll_resp.text}")

        # 解析轮询结果，校验业务状态
        poll_data = poll_resp.json()
        if poll_data["code"] != 0:
            raise RuntimeError(f"[任务轮询] API业务错误，返回数据：{poll_data}")

        extract_results = poll_data["data"]["extract_result"]
        # 结果暂空，继续轮询
        if not extract_results:
            logger.debug(f"[任务轮询] 结果暂为空，已耗时{int(elapsed_time)}s，继续等待")
            time.sleep(poll_interval)
            continue
        # 解析任务状态，分支处理
        result_item = extract_results[0]
        state_status = result_item["state"]
        # 状态1：任务完成，提取ZIP下载链接
        if state_status == "done":
            logger.info(f"[任务轮询] 解析任务完成！总耗时：{int(elapsed_time)}s，batch_id：{batch_id}")
            full_zip_url = result_item.get("full_zip_url")
            if not full_zip_url:
                raise MineruImportError("MinerU 已解析 PDF，但未返回结果下载链接。")
            return full_zip_url
        # 状态2：任务失败，提取错误信息抛出
        elif state_status == "failed":
            err_msg = result_item.get("err_msg", "未知错误，无具体信息")
            logger.warning(f"[任务轮询] 解析失败，batch_id：{batch_id}，错误信息：{err_msg}")
            if "number of pages exceeds limit" in err_msg and "200 pages" in err_msg:
                raise _MineruBatchFailed("MinerU 拒绝了这份超过 200 页的 PDF。请按章节拆分后再导入。")
            if "retry limit reached" in err_msg:
                raise _MineruBatchFailed("MinerU 多次尝试仍无法解析这份 PDF。请检查文件或重新导出 PDF 后再导入。")
            raise _MineruBatchFailed("MinerU 无法解析这份 PDF，详情见导入服务日志。")
        # 状态3：处理中，实时打印进度（覆盖当前行）
        else:
            logger.debug(
                f"[任务轮询] 处理中（已耗时{int(elapsed_time)}s），状态：{state_status} | 刷新间隔{poll_interval}s",
                end="\r"
            )
            time.sleep(poll_interval)


def _download_result(zip_url: str, zip_save_path: Path) -> None:
    partial_path = zip_save_path.with_suffix(".zip.part")
    with requests.Session() as session:
        # 和预签名上传一样直连结果存储。实测 Windows 系统代理会中断此 CDN 的 TLS 连接。
        session.trust_env = False
        for attempt in range(3):
            try:
                with session.get(zip_url, stream=True, timeout=(10, 90)) as response:
                    if response.status_code in (401, 403, 404, 410):
                        raise MineruImportError(f"MinerU 结果无法访问（HTTP {response.status_code}），请重新导入。")
                    response.raise_for_status()
                    with partial_path.open("wb") as file:
                        for chunk in response.iter_content(chunk_size=256 * 1024):
                            file.write(chunk)
                if not zipfile.is_zipfile(partial_path):
                    raise MineruImportError("MinerU 返回的结果不是有效 ZIP 文件，请重新导入。")
                partial_path.replace(zip_save_path)
                return
            except requests.HTTPError as error:
                status = error.response.status_code
                if status != 429 and not 500 <= status < 600:
                    raise MineruImportError(f"MinerU 结果下载失败（HTTP {status}）。") from None
                logger.warning(f"[结果下载] 第 {attempt + 1} 次下载失败，HTTP {status}")
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as error:
                logger.warning(f"[结果下载] 第 {attempt + 1} 次下载失败，{type(error).__name__}")
            finally:
                partial_path.unlink(missing_ok=True)
            if attempt < 2:
                time.sleep(2 ** (attempt + 1))

    raise MineruImportError("PDF 已解析，但下载 MinerU 结果时连接失败。请稍后重试。")


def step_3_download_and_extract(zip_url: str, output_dir_obj: Path, pdf_stem: str) -> str:
    """
    步骤3：下载MinerU解析结果ZIP包并解压，提取目标MD文件（重命名统一规范）
    核心流程：下载ZIP → 清理旧目录并解压 → 查找MD文件（按优先级） → 重命名统一为PDF同名
    参数：zip_url-ZIP包下载链接；output_dir_obj-输出目录Path；pdf_stem-PDF无后缀纯名称
    返回：最终MD文件的字符串格式绝对路径
    异常：RuntimeError(下载失败)、FileNotFoundError(无MD文件)
    """
    logger.info(f"===== 开始处理[{pdf_stem}]的MinerU解析结果 =====")

    # 1. 下载解析结果ZIP包，失败时重试同一个结果链接
    logger.info("[步骤1/4] 开始下载ZIP包")
    zip_save_path = output_dir_obj / f"{pdf_stem}_result.zip"
    _download_result(zip_url, zip_save_path)
    logger.info(f"[步骤1/4] ZIP包下载成功，保存路径：{zip_save_path}")

    # 2. 清理旧解压目录并解压ZIP包（避免旧文件干扰，为每个PDF创建专属目录）
    logger.info(f"[步骤2/4] 开始解压ZIP包...")
    # MinerU 图片文件名较长，解压目录用固定短名称，避免 Windows 路径超限。
    extract_target_dir = output_dir_obj / "parsed"

    # 清理旧目录，异常则警告不终止
    if extract_target_dir.exists():
        if extract_target_dir.resolve().parent != output_dir_obj.resolve():
            raise MineruImportError("解析目录不在导入任务目录内。")
        try:
            # 递归删除整个目录树，包括目录本身及其所有子目录和文件。
            shutil.rmtree(extract_target_dir)
            logger.info(f"[步骤2/4] 已清理旧的解压目录：{extract_target_dir}")
        except Exception as e:
            logger.warning(f"[步骤2/4] 清理旧目录失败，可能不影响新文件解压：{str(e)}")

    # 重新创建解压目录
    extract_target_dir.mkdir(parents=True, exist_ok=True)

    # 核心解压操作，保留原目录结构
    with zipfile.ZipFile(zip_save_path, 'r') as zip_file_obj:
        zip_file_obj.extractall(extract_target_dir)
    logger.info(f"[步骤2/4] ZIP包解压完成，解压目录：{extract_target_dir}")

    # 3. 递归查找解压目录下所有MD文件（适配子目录结构）
    logger.info(f"[步骤3/4] 开始查找解压目录中的MD文件...")
    md_file_list = list(extract_target_dir.rglob("*.md"))
    if not md_file_list:
        raise FileNotFoundError(f"[步骤3/4] 解压目录中未找到任何.md格式文件：{extract_target_dir}")
    logger.info(f"[步骤3/4] 共找到{len(md_file_list)}个MD文件，按优先级匹配目标文件")

    # 4. 按优先级匹配目标MD文件（同名→full.md→第一个，兜底避免流程中断）
    target_md_file = None
    # 优先级1：与PDF纯名称完全同名的MD文件
    for md_file in md_file_list:
        if md_file.stem == pdf_stem:
            target_md_file = md_file
            logger.info(f"[步骤4/4] 匹配到优先级1目标：与PDF同名的MD文件 {target_md_file.name}")
            break
    # 优先级2：MinerU默认生成的full.md（不区分大小写）
    if not target_md_file:
        for md_file in md_file_list:
            if md_file.name.lower() == "full.md":
                target_md_file = md_file
                logger.info(f"[步骤4/4] 匹配到优先级2目标：MinerU默认文件 {target_md_file.name}")
                break
    # 优先级3：兜底取第一个MD文件
    if not target_md_file:
        target_md_file = md_file_list[0]
        logger.info(f"[步骤4/4] 未匹配到前两级目标，兜底取第一个MD文件 {target_md_file.name}")

    # 重命名MD文件：统一为PDF纯名称，便于后续流程处理（仅不同名时执行）
    if target_md_file.stem != pdf_stem:
        logger.info(f"[步骤4/4] 开始重命名MD文件，统一为PDF同名：{pdf_stem}.md")
        new_md_path = target_md_file.with_name(f"{pdf_stem}.md")
        try:
            # 将磁盘上的文件进行重命名
            target_md_file.rename(new_md_path)
            # 更新变量引用
            target_md_file = new_md_path
            logger.info(f"[步骤4/4] MD文件重命名成功：{pdf_stem}.md")
        except OSError as e:
            logger.warning(f"[步骤4/4] MD文件重命名失败，将使用原文件名继续流程：{str(e)}")

    # 转换为字符串绝对路径返回，适配后续仅支持字符串路径的函数
    final_md_path = str(target_md_file.absolute())
    logger.info(f"===== [{pdf_stem}]解析结果处理完成，最终MD文件路径：{final_md_path} =====")
    return final_md_path

def node_pdf_to_md(state: ImportGraphState) -> ImportGraphState:
    """
    LangGraph工作流节点：PDF转MD核心处理节点
    核心流程：路径校验 → MinerU上传解析 → 结果下载解压 → 读取MD内容并更新工作流状态
    参数：state-工作流状态对象，需包含pdf_path/local_dir/task_id
    返回：更新后的工作流状态，新增md_path/md_content
    """

    # 动态获取函数名避免硬编码
    func_name = sys._getframe().f_code.co_name

    # 节点启动日志，打印当前工作流状态
    logger.debug(f"【{func_name}】节点启动，\n当前工作流状态：{format_state(state)}")

    # 开始：记录节点运行状态
    add_running_task(state["task_id"], func_name)


    try:
        # 步骤1：校验PDF路径和输出目录
        pdf_path_obj, output_dir_obj = step_1_validate_paths(state)

        task_id = state["task_id"]
        set_task_result(task_id, "pdf_detail", "等待 MinerU 返回解析结果")
        save_task_progress(task_id, output_dir_obj)
        try:
            zip_url = step_2_upload_and_poll(pdf_path_obj, output_dir_obj)
            md_path = step_3_download_and_extract(zip_url, output_dir_obj, pdf_path_obj.stem)
            set_task_result(task_id, "pdf_detail", "使用 MinerU 解析结果")
        except MineruPendingError:
            from app.import_process.agent.nodes.local_pdf import extract_text_pdf

            md_path = extract_text_pdf(pdf_path_obj, output_dir_obj)
            if not md_path:
                set_task_result(task_id, "pdf_detail", "MinerU 仍在处理，可继续查询原任务")
                raise
            set_task_result(task_id, "pdf_detail", "MinerU 暂未返回结果，已使用本地文本和图片提取")

        # 更新工作流状态：记录MD文件路径和内容
        state["md_path"] = md_path
        logger.info(f"【{func_name}】MD文件生成成功，路径：{md_path}")

        # 读取MD文件内容，捕获异常仅警告不终止
        state["md_content"] = Path(md_path).read_text(encoding="utf-8")

        logger.info(f"【{func_name}】节点执行完成，更新后工作流状态键：{list(state.keys())}")

    except MineruPendingError:
        logger.info("等待 MinerU 返回解析结果，已保留云端任务号")
        raise
    except Exception as e:
        # 异常日志分级，精准提示配置问题
        logger.error(f"【{func_name}】PDF转MD流程执行失败：{str(e)}", exc_info=True)
        raise  # 抛出异常，终止工作流
    else:
        add_done_task(state["task_id"], func_name)
    finally:
        remove_running_task(state["task_id"], func_name)

    logger.debug(f"【{func_name}】节点执行完成，\n更新后工作流状态：{format_state(state)}")

    return state

if __name__ == "__main__":

    # 单元测试：验证PDF转MD全流程
    logger.info("===== 开始node_pdf_to_md节点单元测试 =====")

    from app.utils.path_util import PROJECT_ROOT
    logger.info(f"测试获取根地址：{PROJECT_ROOT}")

    test_pdf_name = os.path.join("doc", "hak180产品安全手册.pdf")
    test_pdf_path = os.path.join(PROJECT_ROOT, test_pdf_name)

    # 构造测试状态
    test_state = create_default_state(
        task_id="test_pdf2md_task_001",
        pdf_path=test_pdf_path,
        local_dir=os.path.join(PROJECT_ROOT, "output")
    )

    node_pdf_to_md(test_state)

    logger.info("===== 结束node_pdf_to_md节点单元测试 =====")
