"""Parse local files into editable text only. No watchlist writes."""

import base64
import io
import json
import os
import re
import zipfile

from quant.llm.client import ChatClient
from quant.watchlist.importer import HEADER_TOKENS


def spreadsheet(data: bytes) -> list[str]:
    import defusedxml
    from openpyxl import load_workbook

    if not defusedxml or not zipfile.is_zipfile(io.BytesIO(data)):
        raise ValueError("无效工作簿")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(item.file_size for item in archive.infolist()) > 20_000_000:
            raise ValueError("工作簿解压后过大")
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        sheet = workbook.active
        if sheet is None:
            return []
        rows = sheet.iter_rows(max_col=40, max_row=2001, values_only=True)
        column = None
        result = []
        for row in rows:
            fields = [str(value).strip() if value is not None else "" for value in row]
            if not any(fields):
                continue
            if column is None:
                header = [re.sub(r"[\s_]+", "", value.lower()) for value in fields]
                for label in [
                    "股票代码",
                    "证券代码",
                    "代码",
                    "symbol",
                    "tscode",
                    "code",
                    "股票名称",
                    "证券名称",
                    "名称",
                    "name",
                ]:
                    if label in header:
                        column = header.index(label)
                        break
                if column is not None:
                    continue
                if len([value for value in fields if value]) != 1:
                    raise ValueError("多列工作表必须提供证券代码或名称列")
                column = next(index for index, value in enumerate(fields) if value)
            value = fields[column]
            if value and value.lower() not in HEADER_TOKENS:
                result.append(value.zfill(6) if value.isdigit() else value)
        return result
    finally:
        workbook.close()


def screenshot(data: bytes, kind: str) -> list[str]:
    model = os.getenv("QUANT_OLLAMA_VISION_MODEL")
    if not model:
        raise ValueError("未配置本地截图识别模型")
    signature = b"\x89PNG\r\n\x1a\n" if kind == "png" else b"\xff\xd8\xff"
    if not data.startswith(signature):
        raise ValueError("图片格式无效")
    url = f"data:image/{kind};base64," + base64.b64encode(data).decode()
    response = ChatClient(
        api_key="local", base_url="http://127.0.0.1:11434/v1", model=model
    ).complete(
        [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": '仅提取可见六位证券代码，不推测。JSON 格式 {"codes":["000001"]}',
                    },
                    {"type": "image_url", "image_url": {"url": url}},
                ],
            }
        ],
        temperature=0,
        json_mode=True,
    )
    payload = json.loads(response.text)
    codes = payload.get("codes") if isinstance(payload, dict) else None
    if not isinstance(codes, list) or not all(
        isinstance(code, str) and re.fullmatch("[0-9]{6}", code) for code in codes
    ):
        raise ValueError("无法识别可靠的证券代码")
    return codes


def preview(kind: str, encoded: str) -> str:
    data = base64.b64decode(encoded, validate=True)
    if not 0 < len(data) <= 4_000_000:
        raise ValueError("文件为空或超过 4 MB")
    items = spreadsheet(data) if kind == "xlsx" else screenshot(data, kind)
    text = "\n".join(dict.fromkeys(items))
    if not text or len(text) > 20000:
        raise ValueError("没有可导入候选或内容过长")
    return text
