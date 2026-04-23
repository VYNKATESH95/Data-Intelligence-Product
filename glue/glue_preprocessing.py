import os
import json
import hashlib
import boto3
from datetime import datetime

s3 = boto3.client('s3')
dynamodb = boto3.resource('dynamodb')

RAW_BUCKET = os.environ.get('RAW_BUCKET', 'dfl-gdrive-export-865230233693')
RAW_PREFIX = 'google-drive-export/'
LANDING_PREFIX = 'landing-zone/'
QUARANTINE_PREFIX = 'quarantine/'
DEDUP_TABLE = 'dfl-dedup-table'

TEXT_TYPES = {'txt', 'csv', 'json', 'html', 'xlsx', 'md', 'xml', 'yaml', 'yml', 'log', 'rtf'}
DOC_TYPES = {'docx', 'pptx', 'xls', 'pdf', 'msg', 'eml'}
IMAGE_TYPES = {'png', 'jpg', 'jpeg'}
SUPPORTED_TYPES = TEXT_TYPES | DOC_TYPES | IMAGE_TYPES


def get_ext(key):
    return key.rsplit('.', 1)[-1].lower() if '.' in key else ''


def get_source_metadata(bucket, key):
    head = s3.head_object(Bucket=bucket, Key=key)
    meta = head.get('Metadata', {})
    return {
        'original_id': meta.get('original-id', ''),
        'mime_type': meta.get('mime-type', ''),
        'created_time': meta.get('created-time', ''),
        'modified_time': meta.get('modified-time', ''),
        'file_size': head['ContentLength'],
        'last_modified': head['LastModified'].isoformat(),
        'owner_email': meta.get('owner-email', ''),
        'owner_name': meta.get('owner-name', ''),
        'access_list': [x for x in meta.get('access-list', '').split(';') if x],
        'access_roles': [x for x in meta.get('access-roles', '').split(';') if x]
    }


def compute_hash(content):
    if isinstance(content, str):
        return hashlib.sha256(content.encode('utf-8')).hexdigest()
    return hashlib.sha256(content).hexdigest()


def install_pkg(*pkgs):
    import subprocess
    subprocess.check_call(['pip', 'install', '-q'] + list(pkgs), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def detect_encoding(raw_bytes):
    """Detect file encoding"""
    try:
        install_pkg('chardet')
        import chardet
        result = chardet.detect(raw_bytes[:10000])
        return result.get('encoding', 'utf-8') or 'utf-8'
    except:
        return 'utf-8'


def clean_text(text):
    """Clean extracted text — remove control chars, extra whitespace"""
    import re
    if not text:
        return text
    # Remove control characters except newline/tab
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
    # Normalize whitespace (collapse multiple spaces, keep newlines)
    text = re.sub(r'[^\S\n]+', ' ', text)
    # Remove excessive blank lines
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def scan_pii(text):
    """Scan text for PII patterns — works on all file types"""
    import re
    if not text:
        return []
    pii = []
    sample = text[:50000]  # Scan first 50K chars
    if re.search(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b', sample):
        pii.append('email')
    if re.search(r'\b\d{10}\b', sample):
        pii.append('phone')
    if re.search(r'\b\d{3}-\d{2}-\d{4}\b', sample):
        pii.append('ssn')
    if re.search(r'\b\d{4}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{4}\b', sample):
        pii.append('credit_card')
    if re.search(r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b', sample):
        pii.append('ip_address')
    return pii


def detect_csv_schema(text):
    """Detect schema from CSV content"""
    import csv, io
    try:
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        if len(rows) < 2:
            return None
        headers = rows[0]
        data_rows = rows[1:]
        columns = []
        for i, h in enumerate(headers):
            values = [r[i] for r in data_rows if i < len(r)]
            non_null = [v for v in values if v.strip()]
            nulls = len(values) - len(non_null)
            unique = len(set(non_null))
            # Type detection
            col_type = 'string'
            if non_null:
                sample = non_null[:100]
                try:
                    [float(v) for v in sample]
                    col_type = 'number'
                except:
                    pass
            columns.append({
                'name': h or f'col_{i}',
                'type': col_type,
                'nulls': nulls,
                'unique': unique,
                'null_pct': round(nulls / max(len(values), 1) * 100, 1)
            })
        total_cells = len(data_rows) * len(headers)
        total_nulls = sum(c['nulls'] for c in columns)
        return [{
            'sheet': 'csv',
            'columns': columns,
            'total_rows': len(data_rows),
            'total_columns': len(headers),
            'duplicate_rows': len(data_rows) - len(set(str(r) for r in data_rows)),
            'data_quality': {
                'completeness': round((1 - total_nulls / max(total_cells, 1)) * 100, 1),
                'has_pii': scan_pii(text),
                'has_duplicates': len(data_rows) != len(set(str(r) for r in data_rows))
            }
        }]
    except:
        return None


def detect_json_schema(text):
    """Detect schema from JSON content"""
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            keys = [{'name': k, 'type': type(v).__name__, 'value_preview': str(v)[:50]} for k, v in data.items()]
            return [{'sheet': 'json', 'columns': keys, 'total_rows': 1, 'total_columns': len(keys),
                     'duplicate_rows': 0, 'data_quality': {'completeness': 100.0, 'has_pii': scan_pii(text), 'has_duplicates': False}}]
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            keys = list(set(k for item in data[:100] for k in item.keys()))
            columns = [{'name': k, 'type': 'mixed', 'nulls': sum(1 for item in data if k not in item), 'unique': len(set(str(item.get(k, '')) for item in data)),
                         'null_pct': round(sum(1 for item in data if k not in item) / max(len(data), 1) * 100, 1)} for k in keys]
            return [{'sheet': 'json_array', 'columns': columns, 'total_rows': len(data), 'total_columns': len(keys),
                     'duplicate_rows': 0, 'data_quality': {'completeness': round((1 - sum(c['nulls'] for c in columns) / max(len(data) * len(keys), 1)) * 100, 1),
                                                           'has_pii': scan_pii(text), 'has_duplicates': False}}]
    except:
        return None


def get_doc_metadata(bucket, key, ext):
    """Extract document-specific metadata"""
    meta = {}
    try:
        if ext == 'pdf':
            install_pkg('pypdf')
            from pypdf import PdfReader
            import io
            obj = s3.get_object(Bucket=bucket, Key=key)
            reader = PdfReader(io.BytesIO(obj['Body'].read()))
            meta['page_count'] = len(reader.pages)
            info = reader.metadata
            if info:
                meta['pdf_author'] = str(info.get('/Author', ''))
                meta['pdf_title'] = str(info.get('/Title', ''))
        elif ext == 'docx':
            install_pkg('python-docx')
            import docx, io
            obj = s3.get_object(Bucket=bucket, Key=key)
            doc = docx.Document(io.BytesIO(obj['Body'].read()))
            props = doc.core_properties
            meta['docx_author'] = props.author or ''
            meta['docx_title'] = props.title or ''
            meta['paragraph_count'] = len(doc.paragraphs)
        elif ext == 'pptx':
            install_pkg('python-pptx')
            from pptx import Presentation
            import io
            obj = s3.get_object(Bucket=bucket, Key=key)
            prs = Presentation(io.BytesIO(obj['Body'].read()))
            meta['slide_count'] = len(prs.slides)
        elif ext == 'html':
            install_pkg('beautifulsoup4')
            from bs4 import BeautifulSoup
            obj = s3.get_object(Bucket=bucket, Key=key)
            soup = BeautifulSoup(obj['Body'].read().decode('utf-8', errors='replace'), 'html.parser')
            meta['html_title'] = soup.title.string if soup.title else ''
            meta_desc = soup.find('meta', attrs={'name': 'description'})
            meta['html_description'] = meta_desc['content'] if meta_desc else ''
            meta['heading_count'] = len(soup.find_all(['h1', 'h2', 'h3']))
    except:
        pass
    return meta


def extract_text(bucket, key, ext):
    if ext in ('txt', 'csv', 'json', 'md', 'log', 'yaml', 'yml'):
        obj = s3.get_object(Bucket=bucket, Key=key)
        raw = obj['Body'].read()
        enc = detect_encoding(raw)
        return clean_text(raw.decode(enc, errors='replace'))
    elif ext == 'html':
        return extract_html(bucket, key)
    elif ext == 'xml':
        return extract_xml(bucket, key)
    elif ext == 'rtf':
        return extract_rtf(bucket, key)
    elif ext == 'xlsx':
        text, _ = extract_text_from_excel(bucket, key)
        return text
    elif ext == 'xls':
        return extract_xls(bucket, key)
    elif ext == 'pdf':
        return extract_pdf(bucket, key)
    elif ext == 'docx':
        return extract_docx(bucket, key)
    elif ext == 'pptx':
        return extract_pptx(bucket, key)
    elif ext == 'msg':
        return extract_msg(bucket, key)
    elif ext == 'eml':
        return extract_eml(bucket, key)
    elif ext in IMAGE_TYPES:
        return extract_text_from_image(bucket, key, ext)
    return None


def auto_tag(text, key, ext, source_meta, pii_flags, schema):
    """Auto-derive org_id, dept_id, sensitivity, content_category from metadata + content"""
    import re

    tags = {
        'org_id': '',
        'dept_id': '',
        'sensitivity': 'internal',
        'content_category': 'document'
    }

    # 1. org_id from owner email domain
    email = source_meta.get('owner_email', '')
    if email and '@' in email:
        tags['org_id'] = email.split('@')[1].split('.')[0]

    # 2. dept_id from folder path
    relative = key.replace(RAW_PREFIX, '')
    parts = relative.split('/')
    # Skip "My Drive" and file name, use first meaningful folder
    folders = [p for p in parts[1:-1] if p] if len(parts) > 2 else []
    if folders:
        tags['dept_id'] = folders[0]

    # 3. dept_id refinement from filename + content keywords
    fname = parts[-1].lower() if parts else ''
    content_lower = (text[:5000] if text else '').lower()

    dept_keywords = {
        'legal': ['contract', 'agreement', 'nda', 'non-disclosure', 'clause', 'governing law', 'jurisdiction', 'enforceable', 'binding', 'intellectual property', 'indemnity', 'liability'],
        'operations': ['inventory', 'supply chain', 'logistics', 'warehouse', 'shipping', 'procurement', 'shipment', 'supply', 'purchase order'],
        'hr': ['salary', 'employee', 'payroll', 'compensation', 'hiring', 'onboarding', 'leave', 'attendance', 'joining_date', 'employee_id'],
        'finance': ['revenue', 'financial', 'budget', 'invoice', 'expense', 'profit', 'loss', 'accounting', 'forecast', 'fiscal', 'net profit'],
        'security': ['sod', 'sod violation', 'firewall', 'vulnerability', 'tcode', 'segregation of duties', 'access control', 'penetration'],
        'marketing': ['campaign', 'brand', 'social media', 'seo', 'engagement', 'leads', 'lead generation', 'conversion', 'click rate'],
        'engineering': ['api', 'source code', 'deploy', 'architecture', 'database', 'lambda', 'endpoint', 'sdk', 'runtime', 'serverless'],
        'sales': ['customer', 'contact', 'client', 'deal', 'account', 'crm', 'prospect', 'pipeline', 'contract_value', 'customer_id'],
    }

    # Score each dept by number of keyword matches — highest wins
    dept_scores = {}
    for dept, keywords in dept_keywords.items():
        score = sum(1 for kw in keywords if kw in fname or kw in content_lower)
        if score > 0:
            dept_scores[dept] = score

    if dept_scores:
        tags['dept_id'] = max(dept_scores, key=dept_scores.get)
    elif not tags['dept_id']:
        tags['dept_id'] = 'general'

    # 4. sensitivity from PII + content
    all_pii = list(pii_flags) if pii_flags else []
    if schema:
        for s in schema:
            dq = s.get('data_quality', {})
            all_pii.extend(dq.get('has_pii', []))

    if 'ssn' in all_pii or 'credit_card' in all_pii:
        tags['sensitivity'] = 'restricted'
    elif 'email' in all_pii or 'phone' in all_pii:
        tags['sensitivity'] = 'confidential'
    elif any(kw in content_lower for kw in ['salary', 'password', 'secret', 'private', 'ssn']):
        tags['sensitivity'] = 'restricted'
    elif any(kw in content_lower for kw in ['internal', 'confidential', 'do not share']):
        tags['sensitivity'] = 'confidential'
    else:
        tags['sensitivity'] = 'internal'

    # 5. content_category from filename pattern
    category_patterns = {
        'report': r'report|summary|analysis|overview',
        'log': r'log|trace|debug|monitor',
        'data': r'data|export|dump|extract|list',
        'config': r'config|setting|env|yaml|yml',
        'email': r'msg|eml|mail',
        'presentation': r'pptx|slide|deck',
        'spreadsheet': r'xlsx|xls|csv',
        'code': r'\.py$|\.js$|\.ts$|\.java$',
        'document': r'doc|pdf|txt|md|rtf'
    }

    for cat, pattern in category_patterns.items():
        if re.search(pattern, fname):
            tags['content_category'] = cat
            break

    return tags


def extract_html(bucket, key):
    try:
        install_pkg('beautifulsoup4')
        from bs4 import BeautifulSoup
        obj = s3.get_object(Bucket=bucket, Key=key)
        html = obj['Body'].read().decode('utf-8', errors='replace')
        soup = BeautifulSoup(html, 'html.parser')
        for tag in soup(['script', 'style', 'nav', 'footer', 'header']):
            tag.decompose()
        return clean_text(soup.get_text(separator='\n', strip=True))
    except Exception as e:
        print(f'  HTML extraction failed: {e}')
        return None


def extract_xml(bucket, key):
    try:
        import xml.etree.ElementTree as ET
        obj = s3.get_object(Bucket=bucket, Key=key)
        root = ET.fromstring(obj['Body'].read())
        texts = [t.strip() for t in root.itertext() if t.strip()]
        return '\n'.join(texts)
    except Exception as e:
        print(f'  XML extraction failed: {e}')
        return None


def extract_rtf(bucket, key):
    try:
        install_pkg('striprtf')
        from striprtf.striprtf import rtf_to_text
        obj = s3.get_object(Bucket=bucket, Key=key)
        return rtf_to_text(obj['Body'].read().decode('utf-8', errors='replace'))
    except Exception as e:
        print(f'  RTF extraction failed: {e}')
        return None


def extract_pdf(bucket, key):
    try:
        install_pkg('pypdf')
        from pypdf import PdfReader
        import io
        obj = s3.get_object(Bucket=bucket, Key=key)
        reader = PdfReader(io.BytesIO(obj['Body'].read()))
        text = '\n\n'.join([page.extract_text() or '' for page in reader.pages])
        return text.strip() if text.strip() else None
    except Exception as e:
        print(f'  PDF extraction failed: {e}')
        return None


def extract_docx(bucket, key):
    try:
        install_pkg('python-docx')
        import docx
        import io
        obj = s3.get_object(Bucket=bucket, Key=key)
        doc = docx.Document(io.BytesIO(obj['Body'].read()))
        return '\n'.join([p.text for p in doc.paragraphs if p.text.strip()])
    except Exception as e:
        print(f'  DOCX extraction failed: {e}')
        return None


def extract_pptx(bucket, key):
    try:
        install_pkg('python-pptx')
        from pptx import Presentation
        import io
        obj = s3.get_object(Bucket=bucket, Key=key)
        prs = Presentation(io.BytesIO(obj['Body'].read()))
        texts = []
        for slide in prs.slides:
            for shape in slide.shapes:
                if shape.has_text_frame:
                    texts.append(shape.text_frame.text)
        return '\n\n'.join([t for t in texts if t.strip()])
    except Exception as e:
        print(f'  PPTX extraction failed: {e}')
        return None


def extract_xls(bucket, key):
    try:
        install_pkg('xlrd')
        import xlrd
        import io
        obj = s3.get_object(Bucket=bucket, Key=key)
        wb = xlrd.open_workbook(file_contents=obj['Body'].read())
        texts = []
        for sheet in wb.sheets():
            rows = []
            for r in range(min(sheet.nrows, 1000)):
                rows.append(','.join([str(sheet.cell_value(r, c)) for c in range(sheet.ncols)]))
            texts.append(f'--- Sheet: {sheet.name} ---\n' + '\n'.join(rows))
        return '\n\n'.join(texts)
    except Exception as e:
        print(f'  XLS extraction failed: {e}')
        return None


def extract_msg(bucket, key):
    try:
        install_pkg('extract-msg')
        import extract_msg
        import io, tempfile, os
        obj = s3.get_object(Bucket=bucket, Key=key)
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.msg')
        tmp.write(obj['Body'].read())
        tmp.close()
        msg = extract_msg.Message(tmp.name)
        text = f"From: {msg.sender}\nTo: {msg.to}\nSubject: {msg.subject}\nDate: {msg.date}\n\n{msg.body}"
        os.unlink(tmp.name)
        return text
    except Exception as e:
        print(f'  MSG extraction failed: {e}')
        return None


def extract_eml(bucket, key):
    try:
        import email
        from email import policy
        obj = s3.get_object(Bucket=bucket, Key=key)
        msg = email.message_from_bytes(obj['Body'].read(), policy=policy.default)
        body = msg.get_body(preferencelist=('plain', 'html'))
        content = body.get_content() if body else ''
        text = f"From: {msg['from']}\nTo: {msg['to']}\nSubject: {msg['subject']}\nDate: {msg['date']}\n\n{content}"
        return text
    except Exception as e:
        print(f'  EML extraction failed: {e}')
        return None


def extract_text_from_excel(bucket, key):
    """Full Excel preprocessing: schema detection, quality analysis, structured output"""
    try:
        import subprocess
        subprocess.check_call(['pip', 'install', '-q', 'openpyxl'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        import openpyxl
        import io
        import re

        obj = s3.get_object(Bucket=bucket, Key=key)
        wb = openpyxl.load_workbook(io.BytesIO(obj['Body'].read()), read_only=True)

        sheets_data = []
        all_text_parts = []

        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                continue

            # 1. Header extraction
            headers = [str(h) if h else f'col_{i}' for i, h in enumerate(rows[0])]
            data_rows = rows[1:]
            total_rows = len(data_rows)

            # 2. Data type detection + null analysis
            columns_meta = []
            for col_idx, header in enumerate(headers):
                values = [r[col_idx] for r in data_rows if col_idx < len(r)]
                non_null = [v for v in values if v is not None and str(v).strip() != '']
                nulls = len(values) - len(non_null)
                unique = len(set(str(v) for v in non_null))

                # Type detection
                col_type = 'string'
                if non_null:
                    sample = non_null[:100]
                    if all(isinstance(v, (int, float)) for v in sample):
                        col_type = 'number'
                    elif all(hasattr(v, 'strftime') for v in sample):
                        col_type = 'date'
                    elif all(isinstance(v, bool) for v in sample):
                        col_type = 'boolean'

                columns_meta.append({
                    'name': header,
                    'type': col_type,
                    'nulls': nulls,
                    'unique': unique,
                    'null_pct': round(nulls / max(len(values), 1) * 100, 1)
                })

            # 3. Duplicate detection
            row_strings = [str(r) for r in data_rows]
            duplicate_count = len(row_strings) - len(set(row_strings))

            # 4. PII scanning (simple pattern check)
            pii_flags = []
            all_text = ' '.join(str(v) for r in data_rows[:500] for v in r if v)
            if re.search(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b', all_text):
                pii_flags.append('email')
            if re.search(r'\b\d{10}\b', all_text):
                pii_flags.append('phone')
            if re.search(r'\b\d{3}-\d{2}-\d{4}\b', all_text):
                pii_flags.append('ssn')

            # 5. Quality metrics
            total_cells = total_rows * len(headers)
            total_nulls = sum(c['nulls'] for c in columns_meta)
            completeness = round((1 - total_nulls / max(total_cells, 1)) * 100, 1)

            sheet_info = {
                'sheet': sheet_name,
                'columns': columns_meta,
                'total_rows': total_rows,
                'total_columns': len(headers),
                'duplicate_rows': duplicate_count,
                'data_quality': {
                    'completeness': completeness,
                    'has_pii': pii_flags,
                    'has_duplicates': duplicate_count > 0
                }
            }
            sheets_data.append(sheet_info)

            # 6. Row-level text (key-value format, first 500 rows)
            for row in data_rows[:500]:
                parts = [f'{headers[i]}: {row[i]}' for i in range(min(len(headers), len(row))) if row[i] is not None]
                if parts:
                    all_text_parts.append(' | '.join(parts))

        wb.close()

        text = '\n'.join(all_text_parts)
        return text, sheets_data

    except Exception as e:
        print(f'  Excel extraction failed for {key}: {e}')
        return None, None


def extract_text_from_image(bucket, key, ext):
    """Extract text from images using easyocr (pure Python, no system deps)"""
    try:
        import subprocess
        subprocess.check_call(['pip', 'install', '-q', 'easyocr'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        import easyocr
        import io

        obj = s3.get_object(Bucket=bucket, Key=key)
        img_bytes = obj['Body'].read()

        if ext == 'pdf':
            return None  # PDF needs poppler, skip for now

        reader = easyocr.Reader(['en'], gpu=False, verbose=False)
        results = reader.readtext(img_bytes)
        text = '\n'.join([r[1] for r in results])
        return text.strip() if text.strip() else None
    except Exception as e:
        print(f'  OCR failed for {key}: {e}')
        return None


def eda_analyze(text, ext, schema):
    """Exploratory Data Analysis — basic stats, distribution, outliers, correlation."""
    import math
    from collections import Counter

    eda = {}

    # Only run on structured data (CSV, XLSX, JSON)
    if ext not in ('csv', 'xlsx', 'json') or not text:
        return eda

    # Parse rows
    lines = text.strip().split('\n')
    if len(lines) < 2:
        return eda

    # Try to parse as delimited data
    if ext == 'csv':
        sep = ','
    elif ext == 'xlsx':
        sep = ' | '
    else:
        return eda

    rows = []
    headers = None
    for i, line in enumerate(lines[:1000]):
        parts = [p.strip() for p in line.split(sep)]
        if i == 0 and ext == 'csv':
            headers = parts
            continue
        if ext == 'xlsx' and ':' in parts[0]:
            # key: value format — extract values
            parsed = {}
            for p in parts:
                if ': ' in p:
                    k, v = p.split(': ', 1)
                    parsed[k.strip()] = v.strip()
            if not headers:
                headers = list(parsed.keys())
            rows.append(list(parsed.values()))
        else:
            rows.append(parts)

    if not headers or not rows:
        return eda

    # Build column data
    col_data = {}
    for ci, h in enumerate(headers):
        vals = [r[ci] for r in rows if ci < len(r) and r[ci] not in (None, '', 'None')]
        col_data[h] = vals

    # Basic statistics for numeric columns
    stats = {}
    numeric_cols = {}
    for h, vals in col_data.items():
        nums = []
        for v in vals:
            try:
                nums.append(float(str(v).replace(',', '')))
            except (ValueError, TypeError):
                pass
        if len(nums) >= 3:
            nums_sorted = sorted(nums)
            n = len(nums)
            mean = sum(nums) / n
            variance = sum((x - mean) ** 2 for x in nums) / n
            std = math.sqrt(variance) if variance > 0 else 0
            median = nums_sorted[n // 2] if n % 2 else (nums_sorted[n // 2 - 1] + nums_sorted[n // 2]) / 2
            stats[h] = {
                'count': n, 'mean': round(mean, 2), 'median': round(median, 2),
                'min': round(nums_sorted[0], 2), 'max': round(nums_sorted[-1], 2),
                'std': round(std, 2)
            }
            numeric_cols[h] = nums

    eda['basic_statistics'] = stats

    # Value distribution — top 5 per column
    distribution = {}
    for h, vals in col_data.items():
        if len(vals) > 0:
            top = Counter(vals).most_common(5)
            distribution[h] = [{'value': str(v), 'count': c} for v, c in top]
    eda['value_distribution'] = distribution

    # Outlier detection — IQR method on numeric columns
    outliers = {}
    for h, nums in numeric_cols.items():
        nums_sorted = sorted(nums)
        n = len(nums_sorted)
        q1 = nums_sorted[n // 4]
        q3 = nums_sorted[3 * n // 4]
        iqr = q3 - q1
        lower = q1 - 1.5 * iqr
        upper = q3 + 1.5 * iqr
        out = [x for x in nums if x < lower or x > upper]
        if out:
            outliers[h] = {'count': len(out), 'lower_bound': round(lower, 2), 'upper_bound': round(upper, 2), 'examples': [round(x, 2) for x in out[:5]]}
    eda['outliers'] = outliers

    # Correlation — Pearson between numeric columns
    correlation = {}
    num_keys = list(numeric_cols.keys())
    for i in range(len(num_keys)):
        for j in range(i + 1, len(num_keys)):
            a_key, b_key = num_keys[i], num_keys[j]
            a, b = numeric_cols[a_key], numeric_cols[b_key]
            min_len = min(len(a), len(b))
            if min_len < 3:
                continue
            a, b = a[:min_len], b[:min_len]
            mean_a, mean_b = sum(a) / min_len, sum(b) / min_len
            num = sum((a[k] - mean_a) * (b[k] - mean_b) for k in range(min_len))
            den_a = math.sqrt(sum((x - mean_a) ** 2 for x in a))
            den_b = math.sqrt(sum((x - mean_b) ** 2 for x in b))
            if den_a > 0 and den_b > 0:
                corr = round(num / (den_a * den_b), 3)
                correlation[f'{a_key} ↔ {b_key}'] = corr
    eda['correlation'] = correlation

    return eda


def detect_language(text):
    if not text or len(text.strip()) < 10:
        return 'unknown'
    # Simple heuristic — can be replaced with Comprehend later
    return 'en'


def process_file(bucket, key):
    ext = get_ext(key)

    if ext not in SUPPORTED_TYPES:
        quarantine(bucket, key, f'unsupported type: {ext}')
        return 'quarantined'

    source_meta = get_source_metadata(bucket, key)

    if source_meta['file_size'] == 0:
        quarantine(bucket, key, 'empty file')
        return 'quarantined'

    if ext == 'xlsx':
        text, schema = extract_text_from_excel(bucket, key)
        if not text:
            quarantine(bucket, key, 'Excel extraction failed')
            return 'quarantined'
    else:
        text = extract_text(bucket, key, ext)
        schema = None
        if not text:
            quarantine(bucket, key, f'Text extraction failed for {ext}')
            return 'quarantined'
        # Schema detection for CSV and JSON
        if ext == 'csv':
            schema = detect_csv_schema(text)
        elif ext == 'json':
            schema = detect_json_schema(text)

    # PII scan on all types (XLSX already has it in schema)
    pii_flags = scan_pii(text) if ext != 'xlsx' else []

    # Document-specific metadata
    doc_meta = get_doc_metadata(bucket, key, ext)

    # Auto-tagging
    auto_tags = auto_tag(text, key, ext, source_meta, pii_flags, schema)

    content_hash = compute_hash(text)

    # Dedup check
    table = dynamodb.Table(DEDUP_TABLE)
    existing = table.get_item(Key={'content_hash': content_hash}).get('Item')
    if existing:
        print(f'  Skipped (duplicate of {existing.get("source_key", "unknown")})')
        return 'skipped'

    language = detect_language(text)

    # Derive folder path for lineage
    relative_path = key.replace(RAW_PREFIX, '')
    folder_path = '/'.join(relative_path.split('/')[:-1])
    file_name = relative_path.split('/')[-1]

    output = {
        'document_id': content_hash[:12],
        'source_system': 'gdrive',
        'source_key': key,
        'file_name': file_name,
        'folder_path': folder_path,
        'content_type': ext,
        'content_hash': content_hash,
        'language': language,
        'extracted_text': text,
        'word_count': len(text.split()),
        'char_count': len(text),
        'ingestion_timestamp': datetime.utcnow().isoformat() + 'Z',
        'source_metadata': {
            'original_id': source_meta['original_id'],
            'mime_type': source_meta['mime_type'],
            'created_time': source_meta['created_time'],
            'modified_time': source_meta['modified_time'],
            'file_size': source_meta['file_size']
        },
        'schema': schema,
        'pii_detected': pii_flags,
        'document_metadata': doc_meta,
        'access_metadata': {
            'org_id': auto_tags['org_id'],
            'dept_id': auto_tags['dept_id'],
            'sensitivity': auto_tags['sensitivity'],
            'content_category': auto_tags['content_category'],
            'owner_email': source_meta['owner_email'],
            'owner_name': source_meta['owner_name'],
            'access_list': source_meta['access_list'],
            'access_roles': source_meta['access_roles']
        },
        'processing': {
            'status': 'processed',
            'processing_path': 'storage',
            'pipeline_version': '1.0',
            'processed_at': datetime.utcnow().isoformat() + 'Z'
        },
        'eda': eda_analyze(text, ext, schema)
    }

    landing_key = LANDING_PREFIX + relative_path + '.json'
    s3.put_object(
        Bucket=bucket,
        Key=landing_key,
        Body=json.dumps(output),
        ContentType='application/json'
    )

    # Record in dedup table
    table = dynamodb.Table(DEDUP_TABLE)
    table.put_item(Item={
        'content_hash': content_hash,
        'source_key': key,
        'file_name': file_name,
        'ingested_at': datetime.utcnow().isoformat() + 'Z'
    })

    return 'processed'


def quarantine(bucket, key, reason):
    relative_path = key.replace(RAW_PREFIX, '')
    quarantine_key = QUARANTINE_PREFIX + relative_path
    s3.copy_object(Bucket=bucket, Key=quarantine_key, CopySource={'Bucket': bucket, 'Key': key})
    s3.put_object(
        Bucket=bucket,
        Key=quarantine_key + '.error.json',
        Body=json.dumps({
            'reason': reason,
            'original_key': key,
            'timestamp': datetime.utcnow().isoformat() + 'Z'
        }),
        ContentType='application/json'
    )


def generate_profiling_report(file_stats):
    type_counts = {}
    status_counts = {'processed': 0, 'quarantined': 0}
    total_size = 0
    total_words = 0
    total_chars = 0
    quarantine_reasons = {}
    processed_files = []
    quarantined_files = []
    file_reports = []

    for f in file_stats:
        ext = f['ext']
        type_counts[ext] = type_counts.get(ext, 0) + 1
        total_size += f['size']

        # Per-file report
        file_report = {
            'file_name': f['key'].split('/')[-1],
            'source_key': f['key'],
            'file_type': ext,
            'file_size': f['size'],
            'file_size_readable': f'{f["size"]/1024:.1f} KB' if f['size'] > 1024 else f'{f["size"]} B',
            'status': f['status']
        }

        if f['status'] == 'processed':
            status_counts['processed'] += 1
            total_words += f.get('word_count', 0)
            total_chars += f.get('char_count', 0)
            processed_files.append(f['key'])

            file_report['word_count'] = f.get('word_count', 0)
            file_report['char_count'] = f.get('char_count', 0)
            file_report['schema'] = f.get('schema', None)

            # Quality summary per file
            if f.get('schema'):
                for sheet in f['schema']:
                    dq = sheet.get('data_quality', {})
                    file_report['data_quality'] = {
                        'completeness': dq.get('completeness', 0),
                        'has_pii': dq.get('has_pii', []),
                        'has_duplicates': dq.get('has_duplicates', False),
                        'total_rows': sheet.get('total_rows', 0),
                        'total_columns': sheet.get('total_columns', 0),
                        'duplicate_rows': sheet.get('duplicate_rows', 0)
                    }
            else:
                file_report['data_quality'] = {
                    'completeness': 100.0 if f.get('word_count', 0) > 0 else 0,
                    'has_pii': [],
                    'has_duplicates': False
                }
        else:
            status_counts['quarantined'] += 1
            reason = f.get('reason', 'unknown')
            quarantine_reasons[reason] = quarantine_reasons.get(reason, 0) + 1
            quarantined_files.append({'key': f['key'], 'reason': reason})
            file_report['quarantine_reason'] = reason

        file_reports.append(file_report)

    total = len(file_stats)
    report = {
        'report_type': 'data_profiling',
        'generated_at': datetime.utcnow().isoformat() + 'Z',
        'pipeline_version': '1.0',
        'summary': {
            'total_files': total,
            'processed': status_counts['processed'],
            'quarantined': status_counts['quarantined'],
            'success_rate': f"{(status_counts['processed']/total*100):.1f}%" if total else '0%',
            'total_size_bytes': total_size,
            'total_size_readable': f"{total_size/1024:.1f} KB" if total_size < 1048576 else f"{total_size/1048576:.1f} MB"
        },
        'data_quality': {
            'avg_word_count': round(total_words / max(status_counts['processed'], 1)),
            'avg_char_count': round(total_chars / max(status_counts['processed'], 1)),
            'total_words_ingested': total_words,
            'total_chars_ingested': total_chars
        },
        'file_types': type_counts,
        'quarantine_reasons': quarantine_reasons,
        'file_reports': file_reports,
        'processed_files': processed_files,
        'quarantined_files': quarantined_files
    }

    # Save overall report
    s3.put_object(Bucket=RAW_BUCKET, Key='profiling-reports/latest.json',
                  Body=json.dumps(report, indent=2), ContentType='application/json')
    ts = datetime.utcnow().strftime('%Y-%m-%dT%H-%M-%S')
    s3.put_object(Bucket=RAW_BUCKET, Key=f'profiling-reports/{ts}.json',
                  Body=json.dumps(report, indent=2), ContentType='application/json')

    # Save per-file reports
    for fr in file_reports:
        fname = fr['file_name'].replace(' ', '_')
        s3.put_object(Bucket=RAW_BUCKET, Key=f'profiling-reports/files/{fname}.report.json',
                      Body=json.dumps(fr, indent=2), ContentType='application/json')

    return report


def main():
    import sys
    # Support per-user prefix via Glue job arguments
    user_prefix = ''
    for i, arg in enumerate(sys.argv):
        if arg == '--user_prefix' and i + 1 < len(sys.argv):
            user_prefix = sys.argv[i + 1]

    scan_prefix = RAW_PREFIX + user_prefix
    print(f'Scanning prefix: {scan_prefix}')

    paginator = s3.get_paginator('list_objects_v2')
    pages = paginator.paginate(Bucket=RAW_BUCKET, Prefix=scan_prefix)

    file_stats = []
    processed = quarantined = skipped = 0

    for page in pages:
        for obj in page.get('Contents', []):
            key = obj['Key']
            if key.endswith('/'):
                continue

            ext = get_ext(key)
            size = obj['Size']
            print(f'Processing: {key}')
            result = process_file(RAW_BUCKET, key)
            print(f'  -> {result}')

            stat = {'key': key, 'ext': ext, 'size': size, 'status': result}

            if result == 'skipped':
                skipped += 1
                continue
            elif result == 'processed':
                processed += 1
                relative_path = key.replace(RAW_PREFIX, '')
                landing_key = LANDING_PREFIX + relative_path + '.json'
                try:
                    landing_obj = s3.get_object(Bucket=RAW_BUCKET, Key=landing_key)
                    doc = json.loads(landing_obj['Body'].read())
                    stat['word_count'] = doc.get('word_count', 0)
                    stat['char_count'] = doc.get('char_count', 0)
                    stat['schema'] = doc.get('schema', None)
                except:
                    stat['word_count'] = 0
                    stat['char_count'] = 0
            else:
                quarantined += 1
                if ext not in SUPPORTED_TYPES:
                    stat['reason'] = f'unsupported type: {ext}'
                elif size == 0:
                    stat['reason'] = 'empty file'
                elif ext in IMAGE_TYPES:
                    stat['reason'] = 'needs OCR - textract not enabled'
                else:
                    stat['reason'] = 'extraction failed'

            file_stats.append(stat)

    # Generate profiling report
    report = generate_profiling_report(file_stats)
    print(f'\nDone: processed={processed}, quarantined={quarantined}, skipped={skipped}')
    print(f'Profiling report saved to: profiling-reports/latest.json')
    print(json.dumps(report['summary'], indent=2))


if __name__ == '__main__':
    main()
