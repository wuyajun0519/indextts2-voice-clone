"""Small standard-library multipart/form-data parser for Python 3.9+.

This replaces cgi.FieldStorage, which was removed in Python 3.13.
"""

from email import policy
from email.parser import BytesParser
from io import BytesIO


DEFAULT_MAX_BYTES = 512 * 1024 * 1024


class FormItem:
    def __init__(self, value="", filename="", data=b""):
        self.value = value
        self.filename = filename
        self.file = BytesIO(data)


class MultipartForm:
    def __init__(self):
        self._items = {}

    def add(self, name, item):
        existing = self._items.get(name)
        if existing is None:
            self._items[name] = item
        elif isinstance(existing, list):
            existing.append(item)
        else:
            self._items[name] = [existing, item]

    def __contains__(self, name):
        return name in self._items

    def __getitem__(self, name):
        return self._items[name]

    def keys(self):
        return self._items.keys()

    def getfirst(self, name, default=None):
        item = self._items.get(name)
        if item is None:
            return default
        if isinstance(item, list):
            item = item[0]
        return item.value


def parse_multipart(stream, headers, max_bytes=DEFAULT_MAX_BYTES):
    content_type = str(headers.get("Content-Type", ""))
    if not content_type.lower().startswith("multipart/form-data"):
        raise ValueError("请求不是 multipart/form-data。")
    try:
        content_length = int(headers.get("Content-Length", "0"))
    except (TypeError, ValueError):
        raise ValueError("Content-Length 不合法。")
    if content_length <= 0:
        raise ValueError("上传内容为空。")
    if content_length > max_bytes:
        raise ValueError(f"上传内容超过限制（最大 {max_bytes // 1048576} MB）。")

    body = stream.read(content_length)
    if len(body) != content_length:
        raise ValueError("上传内容不完整。")
    envelope = (
        f"Content-Type: {content_type}\r\n"
        "MIME-Version: 1.0\r\n\r\n"
    ).encode("utf-8") + body
    message = BytesParser(policy=policy.default).parsebytes(envelope)
    if not message.is_multipart():
        raise ValueError("无法解析上传表单。")

    form = MultipartForm()
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename() or ""
        payload = part.get_payload(decode=True) or b""
        if filename:
            form.add(name, FormItem(filename=filename, data=payload))
        else:
            charset = part.get_content_charset() or "utf-8"
            form.add(name, FormItem(value=payload.decode(charset, errors="replace")))
    return form
