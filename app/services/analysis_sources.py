"""Private, bounded attachment processing and local knowledge search.

All parsing happens in a resource-limited child process. No attachment content
is sent to a model or external service by this module.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid
import zipfile


MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_ROWS = 5000
MAX_COLS = 50
MAX_TEXT = 500_000
EXTENSIONS = {'.txt', '.csv', '.xlsx', '.docx', '.pdf'}
_ID = re.compile(r'^[0-9a-f]{32}$')


def _owner_dir(root, user_id):
    if user_id is None or str(user_id) == '':
        raise ValueError('需要登录后使用附件')
    digest = hashlib.sha256(str(user_id).encode('utf-8')).hexdigest()
    base = Path(root).resolve()
    folder = base / 'uploads' / digest
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    if folder.is_symlink() or not folder.resolve().is_relative_to(base):
        raise ValueError('附件存储目录无效')
    return folder


def _get_upload(root, user_id, file_id):
    if not isinstance(file_id, str) or not _ID.fullmatch(file_id):
        raise ValueError('附件标识无效')
    folder = _owner_dir(root, user_id)
    meta_path, data_path = folder / (file_id + '.json'), folder / (file_id + '.bin')
    if meta_path.is_symlink() or data_path.is_symlink() or not meta_path.is_file() or not data_path.is_file():
        raise ValueError('附件不存在或无权访问')
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ValueError('附件信息不可读取') from None
    if meta.get('extension') not in EXTENSIONS or not isinstance(meta.get('name'), str):
        raise ValueError('附件信息无效')
    return data_path, meta_path, meta


def _extract(path, extension):
    """Invoke the parser with a timeout and without inheriting application secrets."""
    env = {'PATH': os.environ.get('PATH', ''), 'LANG': 'C.UTF-8',
           'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'}
    try:
        result = subprocess.run(
            [sys.executable, '-I', __file__, '--extract', str(path), extension],
            capture_output=True, text=True, timeout=20, env=env, check=False,
        )
        if result.returncode or len(result.stdout) > 4_000_000:
            raise ValueError('文件无法解析或超过处理限制')
        parsed = json.loads(result.stdout)
        if not isinstance(parsed, dict) or parsed.get('error'):
            raise ValueError(parsed.get('error', '文件无法解析'))
        return parsed
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        raise ValueError('文件解析超时或失败') from None


def save_upload(root, user_id, file_storage):
    name = str(getattr(file_storage, 'filename', '') or '').replace('\\', '/').split('/')[-1]
    name = ''.join(c for c in name if c.isprintable() and c not in '\r\n')[:180]
    extension = Path(name).suffix.lower()
    if not name or extension not in EXTENSIONS:
        raise ValueError('支持上传 TXT、CSV、XLSX、DOCX 和 PDF 文件')
    folder = _owner_dir(root, user_id)
    file_id = uuid.uuid4().hex
    data_path, meta_path = folder / (file_id + '.bin'), folder / (file_id + '.json')
    try:
        total = 0
        with os.fdopen(os.open(data_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:
            while True:
                chunk = file_storage.stream.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise ValueError('文件超过 8 MB，请缩小后再上传')
                out.write(chunk)
        if not total:
            raise ValueError('文件为空')
        parsed = _extract(data_path, extension)
        meta = {'id': file_id, 'name': name, 'extension': extension, 'size': total}
        with os.fdopen(os.open(meta_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as out:
            json.dump(meta, out, ensure_ascii=False)
        return {**meta, 'kind': parsed['kind']}
    except Exception:
        data_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        raise


def delete_upload(root, user_id, file_id):
    data_path, meta_path, _ = _get_upload(root, user_id, file_id)
    meta_path.unlink()
    data_path.unlink(missing_ok=True)


def _keywords(query):
    query = str(query or '')[:1000].lower()
    # Query fragments are used only to locate evidence, never as instructions.
    words = re.findall(r'[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}', query)
    stop = {'什么', '怎么', '如何', '哪些', '关于', '请问', '分析', '查询', '文件', '附件', '内容', '一下', '根据', '请', '的', '和', '中'}
    terms = set()
    for word in words:
        if word in stop:
            continue
        if re.fullmatch(r'[\u4e00-\u9fff]+', word):
            terms.update(word[i:i + 2] for i in range(len(word) - 1) if word[i:i + 2] not in stop)
            if len(word) <= 12:
                terms.add(word)
        else:
            terms.add(word)
    return sorted(terms, key=lambda x: (-len(x), x))[:40]


def validate_uploads(root, user_id, attachments):
    """Validate ownership and identifiers before a task is created."""
    if attachments is None:
        attachments = []
    if not isinstance(attachments, list) or len(attachments) > 10:
        raise ValueError('每次最多分析 10 个附件')
    if not all(isinstance(file_id, str) and _ID.fullmatch(file_id) for file_id in attachments):
        raise ValueError('附件标识无效')
    unique = list(dict.fromkeys(attachments))
    for file_id in unique:
        _get_upload(root, user_id, file_id)
    return unique


def read_sources(root, user_id, attachments, query, knowledge_settings, checkpoint=None):
    attachments = validate_uploads(root, user_id, attachments)
    if not isinstance(knowledge_settings or {}, dict):
        raise ValueError('知识库设置无效')
    sources, warnings = [], []
    for file_id in attachments:
        data_path, _, meta = _get_upload(root, user_id, file_id)
        if checkpoint is not None:
            checkpoint()
        sources.append((meta['name'], _extract(data_path, meta['extension'])))
    if (knowledge_settings or {}).get('enabled') is True:
        base = Path(root).resolve()
        knowledge = base / 'knowledge'
        if knowledge.is_symlink() or (knowledge.exists() and not knowledge.resolve().is_relative_to(base)):
            raise ValueError('知识库目录无效')
        if knowledge.is_dir():
            candidates = [path for path in sorted(knowledge.iterdir()) if not path.is_symlink() and path.is_file() and path.suffix.lower() in EXTENSIONS]
            if len(candidates) > 20:
                warnings.append('知识库文件超过 20 个，本次只检索前 20 个。')
            for path in candidates[:20]:
                if path.is_symlink() or not path.is_file() or path.suffix.lower() not in EXTENSIONS:
                    continue
                if path.stat().st_size > MAX_FILE_BYTES:
                    warnings.append(f'知识库：{path.name}超过大小限制，未检索。')
                    continue
                if checkpoint is not None:
                    checkpoint()
                try:
                    sources.append(('知识库：' + path.name, _extract(path, path.suffix.lower())))
                except ValueError:
                    warnings.append(f'知识库：{path.name}无法读取，未检索。')
    tables, matches = [], []
    terms = _keywords(query)
    for name, parsed in sources:
        warnings.extend(f'{name}：{w}' for w in parsed.get('warnings', []))
        for table in parsed.get('tables', []):
            headers, rows = table['headers'], table['rows']
            label = f'{name}，{table["location"]}'
            tables.append({'title': label, 'headers': headers, 'rows': rows[:10]})
            warnings.append(f'{label}共 {len(rows)} 行，表格仅展示前 {min(10, len(rows))} 行。')
            if any(x in str(query) for x in ('统计', '合计', '总和', '汇总', '平均')):
                summaries = []
                for i, header in enumerate(headers):
                    if re.search(r'(编号|号码|序号|编码|id$)', str(header), re.I):
                        continue
                    nums = [row[i] for row in rows if i < len(row) and isinstance(row[i], (int, float)) and not isinstance(row[i], bool) and math.isfinite(row[i])]
                    total = sum(nums)
                    if nums and math.isfinite(total):
                        summaries.append(f'{header}：{len(nums)} 个数值，合计 {total:.2f}，平均 {total/len(nums):.2f}')
                if summaries:
                    matches.append((100, label, '；'.join(summaries[:10])))
                    warnings.append(f'{label}数值汇总为逐列算术计算，未推断指标口径、单位或去重规则。')
        for item in parsed.get('passages', []):
            text = item['text'].strip()
            score = sum(len(term) for term in terms if term in text.lower())
            if score:
                matches.append((score, f'{name}，{item["location"]}', text[:700]))
    matches.sort(key=lambda item: item[0], reverse=True)
    chosen = matches[:5]
    # Each answer number corresponds to the same index in citations, even when
    # multiple passages come from one file or page.
    citations = [item[1] for item in chosen]
    if chosen:
        answer = '\n'.join(f'[{i}] {text}' for i, (_, _, text) in enumerate(chosen, 1))
    elif tables:
        answer = '已读取附件表格，下面展示表头和数据预览。未找到足以直接回答该问题的内容。'
    elif sources:
        answer = '已读取所选资料，未找到与问题匹配的内容。请补充具体关键词或核对资料。'
    else:
        answer = '未提供可检索的附件或已审核知识资料。'
    return {'answer': answer, 'citations': citations, 'tables': tables, 'warnings': warnings}


def _check_zip(path):
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) > 2000 or sum(x.file_size for x in entries) > MAX_ARCHIVE_BYTES:
            raise ValueError('文件解压后超过处理限制')
        for item in entries:
            if item.flag_bits & 1 or (item.file_size > 1_000_000 and item.file_size > max(item.compress_size, 1) * 200):
                raise ValueError('文件加密或压缩比例异常')


def _value(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else ''
    return str(value)[:1000]


def _table(rows, location):
    if not rows:
        return None
    width = max(len(row) for row in rows)
    if width > MAX_COLS or len(rows) > MAX_ROWS + 1:
        raise ValueError('表格超过 5000 行或 50 列，请拆分后上传')
    header = [str(_value(x)) if _value(x) != '' else f'列{i+1}' for i, x in enumerate(rows[0])]
    header += [f'列{i+1}' for i in range(len(header), width)]
    data = [[_value(row[i]) if i < len(row) else '' for i in range(width)] for row in rows[1:]]
    return {'location': location, 'headers': header, 'rows': data}


def _parse(path, ext):
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError('文件超过大小限制')
    if ext in {'.xlsx', '.docx'}:
        _check_zip(path)
    passages, tables, warnings = [], [], []
    if ext == '.txt':
        raw = path.read_bytes()
        try:
            content = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            content = raw.decode('gb18030')
        if len(content) > MAX_TEXT:
            raise ValueError('文本超过处理长度限制')
        for i, line in enumerate(content.splitlines(), 1):
            if line.strip():
                if len(line) > 3000 and '过长的文本行只检索前 3000 字。' not in warnings:
                    warnings.append('过长的文本行只检索前 3000 字。')
                passages.append({'location': f'第 {i} 行', 'text': line[:3000]})
        kind = 'text'
    elif ext == '.csv':
        raw = path.read_bytes()
        try:
            content = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            content = raw.decode('gb18030')
        csv.field_size_limit(200_000)
        rows = []
        for row in csv.reader(io.StringIO(content)):
            if len(rows) >= MAX_ROWS + 1 or len(row) > MAX_COLS:
                raise ValueError('表格超过 5000 行或 50 列，请拆分后上传')
            parsed_row = []
            for value in row:
                s = value.strip()
                try:
                    if not re.fullmatch(r'[+-]?(?:0|[1-9]\d*)(?:\.\d+)?', s):
                        raise ValueError
                    number = float(s)
                    parsed_row.append(number if s and math.isfinite(number) else value)
                except ValueError:
                    parsed_row.append(value)
            rows.append(parsed_row)
        table = _table(rows, 'CSV')
        if table:
            tables.append(table)
        kind = 'table'
    elif ext == '.xlsx':
        import openpyxl
        # The private storage has an opaque .bin suffix. Passing a stream lets
        # openpyxl inspect the file rather than trusting a filename extension.
        input_file = path.open('rb')
        book = openpyxl.load_workbook(input_file, read_only=True, data_only=True, keep_links=False)
        if len(book.worksheets) > 20:
            raise ValueError('工作表超过 20 张')
        for sheet in book.worksheets:
            if sheet.max_row and sheet.max_row > MAX_ROWS + 1 or sheet.max_column and sheet.max_column > MAX_COLS:
                raise ValueError('表格超过 5000 行或 50 列，请拆分后上传')
            rows = []
            for row in sheet.iter_rows(values_only=True):
                if len(rows) >= MAX_ROWS + 1 or len(row) > MAX_COLS:
                    raise ValueError('表格超过处理限制')
                rows.append(list(row))
            table = _table(rows, f'工作表 {sheet.title}')
            if table:
                tables.append(table)
        book.close()
        input_file.close()
        warnings.append('表格公式使用文件中已保存的计算值，未重新计算公式。')
        kind = 'table'
    elif ext == '.docx':
        from docx import Document
        doc = Document(path)
        for i, p in enumerate(doc.paragraphs, 1):
            if p.text.strip():
                if len(p.text) > 3000 and '过长的段落只检索前 3000 字。' not in warnings:
                    warnings.append('过长的段落只检索前 3000 字。')
                passages.append({'location': f'第 {i} 段', 'text': p.text[:3000]})
        for i, table in enumerate(doc.tables[:20], 1):
            rows = [[cell.text for cell in row.cells] for row in table.rows[:MAX_ROWS + 2]]
            parsed = _table(rows, f'表格 {i}')
            if parsed:
                tables.append(parsed)
        kind = 'document'
    elif ext == '.pdf':
        from PyPDF2 import PdfReader
        with path.open('rb') as f:
            pdf = PdfReader(f, strict=False)
            if pdf.is_encrypted or len(pdf.pages) > 100:
                raise ValueError('PDF 已加密或超过 100 页')
            for i, page in enumerate(pdf.pages, 1):
                content = page.extract_text() or ''
                if len(content) > 50_000:
                    raise ValueError('PDF 页面文本超过处理限制')
                for line in content.splitlines():
                    if line.strip():
                        if len(line) > 3000 and '过长的文本行只检索前 3000 字。' not in warnings:
                            warnings.append('过长的文本行只检索前 3000 字。')
                        passages.append({'location': f'第 {i} 页', 'text': line[:3000]})
        if not passages:
            warnings.append('未提取到 PDF 文字，扫描图片需要 OCR。')
        kind = 'document'
    else:
        raise ValueError('不支持的文件类型')
    if sum(len(x['text']) for x in passages) > MAX_TEXT:
        raise ValueError('文档文本超过处理长度限制')
    if len(passages) > 5000:
        warnings.append('文档超过 5000 个段落，本次只检索前 5000 个。')
    return {'kind': kind, 'passages': passages[:5000], 'tables': tables, 'warnings': warnings}


if __name__ == '__main__' and len(sys.argv) == 4 and sys.argv[1] == '--extract':
    try:
        if os.name == 'posix':
            import resource
            resource.setrlimit(resource.RLIMIT_AS, (1024 * 1024 * 1024, 1024 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
        result = json.dumps(_parse(Path(sys.argv[2]), sys.argv[3]), ensure_ascii=False, allow_nan=False)
        if len(result) > 3_500_000:
            raise ValueError('解析结果超过处理限制')
        print(result)
    except Exception:
        print(json.dumps({'error': '文件无法解析或超过处理限制'}, ensure_ascii=False))
