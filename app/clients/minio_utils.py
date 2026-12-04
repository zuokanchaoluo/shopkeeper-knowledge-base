"""首次使用时连接配置的 MinIO 存储桶。"""

from functools import lru_cache
from urllib.parse import quote, unquote, urlsplit

from minio import Minio
from minio.error import S3Error

from app.conf.minio_config import minio_config
from app.core.logger import logger


@lru_cache(maxsize=1)
def get_minio_client() -> Minio:
    settings = minio_config
    if not all((settings.endpoint, settings.access_key, settings.secret_key, settings.bucket_name)):
        raise ValueError("请配置 MINIO_ENDPOINT、MINIO_ACCESS_KEY、MINIO_SECRET_KEY 和 MINIO_BUCKET_NAME。")
    client = Minio(
        settings.endpoint, access_key=settings.access_key, secret_key=settings.secret_key,
        secure=settings.minio_secure,
    )
    if not client.bucket_exists(settings.bucket_name):
        try:
            client.make_bucket(settings.bucket_name)
        except S3Error as error:
            if error.code != "BucketAlreadyOwnedByYou":
                raise
    return client


def object_url(object_name: str) -> str:
    scheme = "https" if minio_config.minio_secure else "http"
    return f"{scheme}://{minio_config.endpoint}/{minio_config.bucket_name}/{quote(object_name.lstrip('/'))}"


def image_urls_for_display(urls: list[str]) -> list[str]:
    """为本站 MinIO 图片签名，保留持久化记录中的原始链接。"""
    prefix = f"/{minio_config.bucket_name}/{minio_config.minio_img_dir.strip('/')}/"
    result = []
    for url in urls:
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https"):
            continue
        if parts.netloc == minio_config.endpoint and parts.path.startswith(prefix):
            object_name = unquote(parts.path.split("/", 2)[2])
            try:
                url = get_minio_client().presigned_get_object(minio_config.bucket_name, object_name)
            except Exception as error:
                logger.warning("无法签发知识库图片链接（{}）", type(error).__name__)
                continue
        result.append(url)
    return result
