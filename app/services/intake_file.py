"""Bounded, in-memory CSV and XLSX intake. Never opens the application database."""
from __future__ import annotations

import csv
import datetime
import io
import json
import os
import subprocess
import sys
import zipfile

MAX_FILE = 8 * 1024 * 1024
MAX_ARCHIVE = 32 * 1024 * 1024
MAX_ROWS = 5000
MAX_COLS = 50
MAX_TEXT = 500_000
MAX_PHYSICAL_ROWS = 100_000


class CellError(ValueError):
    """仅包含位置和固定说明，不包括单元格原值。"""


def read_sheet(raw: bytes, filename: str, *, text_headers=()) -> list[tuple[int, list[str]]]:
    """Read one table in an isolated process; return physical source row numbers."""
    if not isinstance(raw, bytes) or not raw:
        raise ValueError('文件为空或格式无效')
    if len(raw) > MAX_FILE:
        raise ValueError('文件超过 8 MB')
    if not isinstance(filename, str):
        raise ValueError('文件类型无效')
    extension = os.path.splitext(filename)[1].lower()
    if extension not in ('.csv', '.xlsx'):
        raise ValueError('仅支持 CSV 和 XLSX 文件')
    try:
        result = subprocess.run(
            [sys.executable, '-I', '-B', __file__, extension, json.dumps(list(text_headers))], input=raw,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20,
            env={'PATH': os.environ.get('PATH', ''), 'LANG': 'C.UTF-8',
                 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'},
            check=False,
        )
        if result.returncode or len(result.stdout) > 3_500_000:
            raise ValueError('文件无法解析或超过处理限制')
        response = json.loads(result.stdout)
        if 'error' in response:
            raise ValueError(response['error'])
        return [(number, values) for number, values in response['rows']]
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise ValueError('文件无法解析或超过处理限制') from None


def _accept(rows, number, values, total):
    if len(values) > MAX_COLS:
        raise ValueError('表格超过 50 列')
    if not any(value.strip() for value in values):
        return total
    rows.append((number, values))
    if len(rows) > MAX_ROWS + 1:
        raise ValueError('表格超过 5000 数据行')
    total += sum(len(value) for value in values)
    if total > MAX_TEXT:
        raise ValueError('表格内容超过处理长度限制')
    return total


def _csv(raw):
    try:
        content = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            content = raw.decode('gb18030')
        except UnicodeDecodeError:
            raise ValueError('CSV 编码无效') from None
    csv.field_size_limit(200_000)
    reader = csv.reader(io.StringIO(content, newline=''), strict=True)
    rows = []
    previous = 0
    total = 0
    for row in reader:
        start = previous + 1
        previous = reader.line_num
        if previous > MAX_PHYSICAL_ROWS:
            raise ValueError('表格超过处理行数限制')
        total = _accept(rows, start, row, total)
    return rows


def _xlsx(raw, text_headers):
    import openpyxl
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 2000 or sum(item.file_size for item in entries) > MAX_ARCHIVE:
            raise ValueError('文件解压后超过处理限制')
        if any(item.flag_bits & 1 or (item.file_size > 1_000_000 and item.file_size > max(item.compress_size, 1) * 200) for item in entries):
            raise ValueError('文件加密或压缩比例异常')
    book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
    try:
        if len(book.sheetnames) != 1 or len(book.worksheets) != 1:
            raise ValueError('XLSX 必须仅含一个工作表')
        sheet = book.worksheets[0]
        # Do not trust the producer's dimension metadata, which can omit cells.
        sheet.reset_dimensions()
        rows = []
        total = 0
        for index, cells in enumerate(sheet.iter_rows(), 1):
            if index > MAX_PHYSICAL_ROWS:
                raise ValueError('表格超过处理行数限制')
            if len(cells) > MAX_COLS:
                raise ValueError('表格超过 50 列')
            values = []
            for column, cell in enumerate(cells, 1):
                if cell.data_type in ('f', 'e'):
                    raise CellError(f'第 {index} 行 · 第 {column} 列含公式或错误值，请改为实际值。')
                value = cell.value
                if (rows and column <= len(rows[0][1]) and rows[0][1][column-1].strip() in text_headers
                        and value is not None and not isinstance(value, str)):
                    raise CellError(f'第 {index} 行 · 第 {column} 列编号须以文本保存，请核对前导零后重填。')
                if value is None:
                    values.append('')
                elif isinstance(value, datetime.datetime):
                    values.append(value.date().isoformat() if value.time() == datetime.time() else value.isoformat())
                elif isinstance(value, (datetime.date, datetime.time)):
                    values.append(value.isoformat())
                else:
                    values.append(str(value))
            if rows and len(values) < len(rows[0][1]):
                values.extend([''] * (len(rows[0][1]) - len(values)))
            total = _accept(rows, index, values, total)
        return rows
    finally:
        book.close()


def _main():
    try:
        if os.name == 'posix':
            import resource
            resource.setrlimit(resource.RLIMIT_AS, (1024 * 1024 * 1024, 1024 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
        raw = sys.stdin.buffer.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE:
            raise ValueError('文件超过 8 MB')
        rows = _csv(raw) if sys.argv[1] == '.csv' else _xlsx(raw, set(json.loads(sys.argv[2])))
        print(json.dumps({'rows': rows}, ensure_ascii=False, allow_nan=False))
    except CellError as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
    except ValueError as exc:
        # Only explicitly raised messages are safe; parser exceptions may expose cells.
        safe = {'CSV 编码无效', '表格超过 50 列', '表格超过 5000 数据行',
                '表格内容超过处理长度限制', '表格超过处理行数限制',
                '文件解压后超过处理限制', '文件加密或压缩比例异常',
                'XLSX 必须仅含一个工作表', '工作表包含公式或错误单元格', '文件超过 8 MB'}
        message = str(exc) if str(exc) in safe else '文件无法解析或超过处理限制'
        print(json.dumps({'error': message}, ensure_ascii=False))
    except Exception:
        print(json.dumps({'error': '文件无法解析或超过处理限制'}, ensure_ascii=False))


if __name__ == '__main__':
    _main()
