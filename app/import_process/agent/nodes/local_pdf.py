"""当云端排队时，从含文字层的 PDF 提取 Markdown 和嵌入图片。"""

import re
from pathlib import Path

import pymupdf

from app.core.logger import logger


def extract_text_pdf(pdf: Path, output_dir: Path) -> str | None:
    target = output_dir / "parsed-local"
    found_text = False
    try:
        with pymupdf.open(pdf) as document:
            if document.needs_pass or not document.page_count:
                return None
            for page in document:
                text = re.sub(r"\s+", "", page.get_text())
                if len(text) < 12 and (page.get_images() or page.get_drawings()):
                    return None
                if len(text) < 60 and any(
                    (pymupdf.Rect(image["bbox"]) & page.rect).get_area() >= .6 * page.rect.get_area()
                    for image in page.get_image_info()
                ):
                    return None

            images_dir = target / "images"
            images_dir.mkdir(parents=True, exist_ok=True)
            sections = [f"# {pdf.stem}"]
            for page in document:
                blocks = page.get_text("dict", sort=True)["blocks"]
                sections.append(f"## 第 {page.number + 1} 页")
                for index, block in enumerate(blocks):
                    if block["type"] == 0:
                        paragraph = "\n".join("".join(span["text"] for span in line["spans"]) for line in block["lines"]).strip()
                        if paragraph:
                            found_text |= bool(re.search(r"\w", paragraph))
                            sections.append(paragraph)
                    elif block["type"] == 1:
                        ext = block["ext"].lower()
                        image_data = block["image"]
                        if ext not in {"jpg", "jpeg", "png", "gif", "bmp", "webp"}:
                            image_data = pymupdf.Pixmap(image_data).tobytes("png")
                            ext = "png"
                        filename = f"page-{page.number + 1}-{index}.{ext}"
                        (images_dir / filename).write_bytes(image_data)
                        sections.append(f"![第 {page.number + 1} 页插图](images/{filename})")
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning("本地 PDF 提取失败（{}）", type(error).__name__)
        return None

    if not found_text:
        return None
    md = target / f"{pdf.stem}.md"
    tmp = md.with_suffix(".tmp")
    tmp.write_text("\n\n".join(sections), encoding="utf-8")
    tmp.replace(md)
    return str(md)
