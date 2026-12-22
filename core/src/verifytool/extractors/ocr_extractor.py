"""OCR 抽取器注册入口（本地 RapidOCR → Extraction）。

函数体内延迟导入 ``ocr.extract``：避免导入 ``verifytool.extractors`` 时就加载
cv2 / numpy / onnxruntime（表格/Excel 路径与无 OCR 依赖环境不受影响）。
"""
from __future__ import annotations

from ..registry import EXTRACTORS


@EXTRACTORS.register("ocr")
def extract_ocr(path, cfg=None, dpi=300, progress=None, should_cancel=None):
    from ..ocr.extract import extract_pdf
    return extract_pdf(path, dpi=dpi, cfg=cfg, progress=progress,
                       should_cancel=should_cancel)
