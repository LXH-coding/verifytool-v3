"""文件类型判定（唯一真相源，自 v1 filekinds.py 迁移）。"""
PDF_EXTS = ("pdf",)
IMAGE_EXTS = ("png", "jpg", "jpeg", "bmp", "tif", "tiff")
TABLE_EXTS = ("xlsx", "xlsm", "xls", "csv")
OCR_EXTS = PDF_EXTS + IMAGE_EXTS


def ext_of(path):
    import os
    return os.path.splitext(str(path))[1].lower().lstrip(".")


def is_ocr_ext(ext):
    return (ext or "").lower().lstrip(".") in OCR_EXTS


def is_ocr(path):
    return is_ocr_ext(ext_of(path))


def is_image(path):
    return ext_of(path) in IMAGE_EXTS


def is_pdf(path):
    return ext_of(path) in PDF_EXTS


def is_table(path):
    return ext_of(path) in TABLE_EXTS


def file_kind(path):
    ext = ext_of(path)
    if ext in TABLE_EXTS:
        return ext
    if ext in IMAGE_EXTS:
        return "image"
    if ext in PDF_EXTS:
        return "pdf"
    return ext or "unknown"
