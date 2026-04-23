"""
Path 2: Transit Processing Lambda
G-Drive → In-Memory Processing → Access Tag → EDA → Landing Zone
No raw storage. Everything happens in one Lambda invocation.
"""
import json
import hashlib
import os
import io
import re
import csv
import boto3
from datetime import datetime

s3 = boto3.client('s3')
sm = boto3.client('secretsmanager')

LANDING_BUCKET = os.environ.get('LANDING_BUCKET', 'dfl-gdrive-export-865230233693')
LANDING_PREFIX = 'landing-zone-transit/'
CREDS_SECRET = os.environ.get('CREDS_SECRET', 'google-drive-export/client-credentials')
TOKEN_SECRET = os.environ.get('TOKEN_SECRET', 'google-drive-export/oauth-token')


def get_secret(name):
    res = sm.get_secret_value(SecretId=name)
    return json.loads(res['SecretString'])


def authorize():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds_data = get_secret(CREDS_SECRET)
    token_data = get_secret(TOKEN_SECRET)

    creds = Credentials(
        token=token_data.get('access_token'),
        refresh_token=token_data.get('refresh_token'),
        token_uri='https://oauth2.googleapis.com/token',
        client_id=creds_data['client_id'],
        client_secret=creds_data['client_secret']
    )
    drive = build('drive', 'v3', credentials=creds)
    docs = build('docs', 'v1', credentials=creds)
    return drive, docs, creds


def list_files(drive):
    files = []
    processed_ids = set()

    def scan_folder(folder_id, path=''):
        page_token = None
        while True:
            resp = drive.files().list(
                q=f"'{folder_id}' in parents and trashed=false",
                fields='nextPageToken, files(id, name, mimeType, createdTime, modifiedTime, owners, permissions)',
                pageToken=page_token, pageSize=100
            ).execute()
            for f in resp.get('files', []):
                if f['id'] in processed_ids:
                    continue
                processed_ids.add(f['id'])
                f['path'] = f"{path}/{f['name']}" if path else f['name']
                files.append(f)
                if f.get('mimeType') == 'application/vnd.google-apps.folder':
                    scan_folder(f['id'], f['path'])
            page_token = resp.get('nextPageToken')
            if not page_token:
                break

    scan_folder('root', 'My Drive')
    return files


def extract_content(drive, docs, file):
    """Extract text content in-memory — no S3 storage"""
    mime = file.get('mimeType', '')
    name = file.get('name', '')
    ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''

    if mime == 'application/vnd.google-apps.document':
        doc = docs.documents().get(documentId=file['id']).execute()
        text = ''.join(
            el.get('paragraph', {}).get('elements', [{}])[0].get('textRun', {}).get('content', '')
            for el in doc.get('body', {}).get('content', [])
            if 'paragraph' in el
        )
        return text, 'txt'

    elif mime == 'application/vnd.google-apps.spreadsheet':
        resp = drive.files().export(fileId=file['id'], mimeType='text/csv').execute()
        return resp.decode('utf-8', errors='replace'), 'csv'

    elif mime == 'application/vnd.google-apps.folder':
        return None, None

    else:
        resp = drive.files().get_media(fileId=file['id']).execute()
        content = resp if isinstance(resp, bytes) else resp.encode()

        if ext in ('txt', 'csv', 'json', 'html', 'xml', 'md', 'yaml', 'yml', 'log'):
            return content.decode('utf-8', errors='replace'), ext
        elif ext == 'xlsx':
            return extract_xlsx_inmemory(content), ext
        elif ext == 'pdf':
            return extract_pdf_inmemory(content), ext
        elif ext == 'docx':
            return extract_docx_inmemory(content), ext
        elif ext == 'pptx':
            return extract_pptx_inmemory(content), ext
        elif ext in ('png', 'jpg', 'jpeg'):
            return None, ext
        else:
            try:
                return content.decode('utf-8', errors='replace'), ext
            except:
                return None, ext

    return None, None


def extract_xlsx_inmemory(content):
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
        rows = []
        for sheet in wb.sheetnames:
            ws = wb[sheet]
            for row in ws.iter_rows(values_only=True):
                rows.append(' | '.join(str(c) if c else '' for c in row))
                if len(rows) > 500:
                    break
        wb.close()
        return '\n'.join(rows)
    except:
        return None


def extract_pdf_inmemory(content):
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(content))
        return '\n\n'.join(p.extract_text() or '' for p in reader.pages).strip() or None
    except:
        return None


def extract_pptx_inmemory(content):
    try:
        from pptx import Presentation
        prs = Presentation(io.BytesIO(content))
        texts = []
        for slide in prs.slides:
            for shape in slide.shapes:
                if shape.has_text_frame:
                    texts.append(shape.text_frame.text)
        return '\n\n'.join([t for t in texts if t.strip()]) or None
    except:
        return None


def extract_docx_inmemory(content):
    try:
        import docx
        doc = docx.Document(io.BytesIO(content))
        return '\n'.join(p.text for p in doc.paragraphs if p.text.strip())
    except:
        return None


def access_tag(file):
    """Derive access tags from Drive file metadata"""
    owners = file.get('owners', [])
    perms = file.get('permissions', [])
    owner_email = owners[0].get('emailAddress', '') if owners else ''
    owner_name = owners[0].get('displayName', '') if owners else ''
    access_list = [p.get('emailAddress', '') for p in perms if p.get('emailAddress')]
    access_roles = [f"{p.get('emailAddress','')}:{p.get('role','')}" for p in perms if p.get('emailAddress')]

    org_id = owner_email.split('@')[1].split('.')[0] if '@' in owner_email else ''

    # Dept from file name keywords
    name_lower = file.get('name', '').lower()
    dept_id = 'general'
    dept_keywords = {
        'hr': ['salary', 'employee', 'payroll', 'hiring'],
        'finance': ['revenue', 'financial', 'budget', 'invoice'],
        'engineering': ['api', 'code', 'architecture', 'technical'],
        'security': ['sod', 'audit', 'compliance', 'violation'],
        'marketing': ['campaign', 'brand', 'social', 'marketing'],
        'legal': ['contract', 'agreement', 'nda', 'legal'],
        'operations': ['inventory', 'logistics', 'server', 'operations'],
        'sales': ['customer', 'sales', 'lead', 'contact']
    }
    for dept, kws in dept_keywords.items():
        if any(kw in name_lower for kw in kws):
            dept_id = dept
            break

    return {
        'org_id': org_id,
        'dept_id': dept_id,
        'owner_email': owner_email,
        'owner_name': owner_name,
        'access_list': access_list,
        'access_roles': access_roles
    }


def scan_pii(text):
    pii = []
    sample = (text or '')[:50000]
    if re.search(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b', sample): pii.append('email')
    if re.search(r'\b\d{10}\b', sample): pii.append('phone')
    if re.search(r'\b\d{3}-\d{2}-\d{4}\b', sample): pii.append('ssn')
    if re.search(r'\b\d{4}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{4}\b', sample): pii.append('credit_card')
    return pii


def run_eda(text, ext):
    """Exploratory Data Analysis — in-memory"""
    eda = {'type': ext}

    if ext == 'csv':
        try:
            reader = csv.reader(io.StringIO(text))
            rows = list(reader)
            if len(rows) < 2:
                return eda
            headers = rows[0]
            data = rows[1:]
            eda['row_count'] = len(data)
            eda['column_count'] = len(headers)
            eda['columns'] = []

            for i, h in enumerate(headers):
                vals = [r[i] for r in data if i < len(r) and r[i].strip()]
                nulls = len(data) - len(vals)
                unique = len(set(vals))
                col = {'name': h, 'nulls': nulls, 'unique': unique, 'null_pct': round(nulls / max(len(data), 1) * 100, 1)}

                # Try numeric stats
                nums = []
                for v in vals[:500]:
                    try: nums.append(float(v.replace(',', '')))
                    except: pass

                if len(nums) > len(vals) * 0.5:
                    col['type'] = 'numeric'
                    col['min'] = round(min(nums), 2)
                    col['max'] = round(max(nums), 2)
                    col['mean'] = round(sum(nums) / len(nums), 2)
                    sorted_nums = sorted(nums)
                    col['median'] = round(sorted_nums[len(sorted_nums) // 2], 2)
                    if len(nums) > 1:
                        mean = col['mean']
                        col['std_dev'] = round((sum((x - mean) ** 2 for x in nums) / (len(nums) - 1)) ** 0.5, 2)
                else:
                    col['type'] = 'string'
                    col['top_values'] = [{'value': v, 'count': vals.count(v)} for v in sorted(set(vals), key=vals.count, reverse=True)[:5]]

                eda['columns'].append(col)

            # Duplicate rows
            row_strs = [str(r) for r in data]
            eda['duplicate_rows'] = len(row_strs) - len(set(row_strs))
            eda['completeness'] = round((1 - sum(c['nulls'] for c in eda['columns']) / max(len(data) * len(headers), 1)) * 100, 1)
        except:
            pass

    elif ext in ('txt', 'md', 'log'):
        words = text.split()
        sentences = re.split(r'[.!?]+', text)
        eda['word_count'] = len(words)
        eda['sentence_count'] = len([s for s in sentences if s.strip()])
        eda['avg_word_length'] = round(sum(len(w) for w in words) / max(len(words), 1), 1)
        eda['avg_sentence_length'] = round(len(words) / max(len([s for s in sentences if s.strip()]), 1), 1)
        eda['vocabulary_size'] = len(set(w.lower() for w in words))
        eda['vocabulary_richness'] = round(eda['vocabulary_size'] / max(len(words), 1) * 100, 1)

    elif ext == 'json':
        try:
            data = json.loads(text)
            if isinstance(data, list) and data:
                eda['record_count'] = len(data)
                if isinstance(data[0], dict):
                    eda['fields'] = list(data[0].keys())
                    eda['field_count'] = len(eda['fields'])
            elif isinstance(data, dict):
                eda['fields'] = list(data.keys())
                eda['field_count'] = len(eda['fields'])
        except:
            pass

    return eda


def determine_sensitivity(pii, text):
    if 'ssn' in pii or 'credit_card' in pii:
        return 'restricted'
    if 'email' in pii or 'phone' in pii:
        return 'confidential'
    text_lower = (text or '')[:5000].lower()
    if any(kw in text_lower for kw in ['salary', 'password', 'secret', 'ssn']):
        return 'restricted'
    if any(kw in text_lower for kw in ['internal', 'confidential', 'do not share']):
        return 'confidential'
    return 'internal'


def handler(event, context):
    # Get the requesting user's email (passed from API)
    body = event if isinstance(event, dict) else json.loads(event)
    requesting_user = body.get('user_email', '')
    requesting_team = body.get('user_team', '')
    is_admin = requesting_team == 'admin'

    # Transit path: ensure no raw zone or quarantine files exist (clean transit)
    for prefix in ['google-drive-export/', 'quarantine/']:
        paginator = s3.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=LANDING_BUCKET, Prefix=prefix):
            for obj in page.get('Contents', []):
                s3.delete_object(Bucket=LANDING_BUCKET, Key=obj['Key'])

    drive, docs, creds = authorize()
    files = list_files(drive)

    processed = 0
    skipped = 0
    denied = 0
    results = []

    for file in files:
        if file.get('mimeType') == 'application/vnd.google-apps.folder':
            continue

        name = file.get('name', '')

        # Access check: only process files the user can access
        if requesting_user and not is_admin:
            perms = file.get('permissions', [])
            owners = file.get('owners', [])
            owner_email = owners[0].get('emailAddress', '') if owners else ''
            perm_emails = [p.get('emailAddress', '') for p in perms if p.get('emailAddress')]

            can_access = (
                requesting_user in perm_emails or
                requesting_user == owner_email or
                not perm_emails  # No permissions = public
            )

            if not can_access:
                denied += 1
                continue

        print(f'Transit processing: {name}')

        # Extract in-memory
        text, ext = extract_content(drive, docs, file)
        if not text:
            skipped += 1
            continue

        # Clean text
        text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
        text = re.sub(r'[^\S\n]+', ' ', text)
        text = re.sub(r'\n{3,}', '\n\n', text).strip()

        # Access tagging
        tags = access_tag(file)

        # PII scan
        pii = scan_pii(text)

        # Sensitivity
        sensitivity = determine_sensitivity(pii, text)
        tags['sensitivity'] = sensitivity

        # EDA
        eda = run_eda(text, ext)

        # Content hash
        content_hash = hashlib.sha256(text.encode('utf-8')).hexdigest()

        # Build output
        output = {
            'document_id': content_hash[:12],
            'source_system': 'gdrive',
            'source_id': file.get('id', ''),
            'file_name': name,
            'content_type': ext,
            'content_hash': content_hash,
            'language': 'en',
            'extracted_text': text[:50000],  # Limit for Lambda memory
            'word_count': len(text.split()),
            'char_count': len(text),
            'ingestion_timestamp': datetime.utcnow().isoformat() + 'Z',
            'processing_path': 'transit',
            'source_metadata': {
                'original_id': file.get('id', ''),
                'mime_type': file.get('mimeType', ''),
                'created_time': file.get('createdTime', ''),
                'modified_time': file.get('modifiedTime', '')
            },
            'pii_detected': pii,
            'eda': eda,
            'access_metadata': tags,
            'processing': {
                'status': 'processed',
                'path': 'transit (no raw storage)',
                'pipeline_version': '1.0',
                'processed_at': datetime.utcnow().isoformat() + 'Z'
            }
        }

        # Write directly to Landing Zone
        key = f"{LANDING_PREFIX}{file.get('path', name)}.json"
        s3.put_object(
            Bucket=LANDING_BUCKET,
            Key=key,
            Body=json.dumps(output),
            ContentType='application/json'
        )
        processed += 1
        results.append({
            'file': name, 'type': ext, 'words': output['word_count'],
            'pii': pii, 'eda_type': eda.get('type', ''),
            'sensitivity': sensitivity, 'dept': tags.get('dept_id', ''),
            'chars': output['char_count'], 'eda': eda
        })

    # Generate profiling reports
    generate_profiling(results, skipped, len(files))

    return {
        'statusCode': 200,
        'body': {
            'path': 'transit',
            'user': requesting_user,
            'team': requesting_team,
            'processed': processed,
            'skipped': skipped,
            'denied': denied,
            'total': len(files),
            'results': results
        }
    }


def generate_profiling(results, skipped, total):
    """Generate overall + per-file profiling reports"""
    ts = datetime.utcnow().isoformat() + 'Z'
    type_counts = {}
    sens_counts = {}
    dept_counts = {}
    pii_counts = {}
    total_words = 0
    total_chars = 0
    file_reports = []

    for r in results:
        ext = r.get('type', '?')
        type_counts[ext] = type_counts.get(ext, 0) + 1
        sens = r.get('sensitivity', 'internal')
        sens_counts[sens] = sens_counts.get(sens, 0) + 1
        dept = r.get('dept', 'unknown')
        dept_counts[dept] = dept_counts.get(dept, 0) + 1
        total_words += r.get('words', 0)
        total_chars += r.get('chars', 0)
        for p in r.get('pii', []):
            pii_counts[p] = pii_counts.get(p, 0) + 1

        fr = {
            'file_name': r['file'],
            'file_type': ext,
            'status': 'processed',
            'processing_path': 'transit',
            'word_count': r.get('words', 0),
            'char_count': r.get('chars', 0),
            'data_quality': {
                'completeness': r.get('eda', {}).get('completeness', 100),
                'has_pii': r.get('pii', []),
                'has_duplicates': r.get('eda', {}).get('duplicate_rows', 0) > 0
            },
            'sensitivity': sens,
            'department': dept
        }
        if r.get('eda', {}).get('columns'):
            fr['schema'] = [r['eda']]
        file_reports.append(fr)

    processed_count = len(results)
    report = {
        'report_type': 'data_profiling',
        'processing_path': 'transit',
        'generated_at': ts,
        'pipeline_version': '1.0',
        'summary': {
            'total_files': total,
            'processed': processed_count,
            'quarantined': 0,
            'skipped': skipped,
            'success_rate': f"{(processed_count / max(total, 1) * 100):.1f}%",
            'total_words_ingested': total_words,
            'total_chars_ingested': total_chars
        },
        'data_quality': {
            'avg_word_count': round(total_words / max(processed_count, 1)),
            'avg_char_count': round(total_chars / max(processed_count, 1)),
            'total_words_ingested': total_words,
            'total_chars_ingested': total_chars
        },
        'file_types': type_counts,
        'sensitivity_breakdown': sens_counts,
        'department_breakdown': dept_counts,
        'pii_summary': pii_counts,
        'file_reports': file_reports,
        'processed_files': [r['file'] for r in results],
        'quarantined_files': [],
        'quarantine_reasons': {}
    }

    # Save overall report
    s3.put_object(Bucket=LANDING_BUCKET, Key='profiling-reports/latest.json',
                  Body=json.dumps(report, indent=2), ContentType='application/json')
    s3.put_object(Bucket=LANDING_BUCKET, Key=f'profiling-reports/{datetime.utcnow().strftime("%Y-%m-%dT%H-%M-%S")}.json',
                  Body=json.dumps(report, indent=2), ContentType='application/json')

    # Save per-file reports
    for fr in file_reports:
        fname = fr['file_name'].replace(' ', '_')
        s3.put_object(Bucket=LANDING_BUCKET, Key=f'profiling-reports/files/{fname}.report.json',
                      Body=json.dumps(fr, indent=2), ContentType='application/json')
