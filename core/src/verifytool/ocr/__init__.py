"""本地 OCR 包（RapidOCR PP-OCRv6 + OpenCV 版面几何）。

子模块按需导入：``ocr.engine`` / ``ocr.layout`` / ``ocr.extract`` /
``ocr.long_image`` / ``ocr.source``。本文件不导入任何子模块，避免仅
``import verifytool.ocr`` 时加载 cv2 / numpy / onnxruntime。
"""
