# Solution Document — Stage 1: Data Ingestion

**Project:** Data Foundational Layer — Secure RAG Architecture  
**Author:** Comprinno  
**Stage:** 1 of 4 — Ingestion  
**Version:** 1.0

---

## Table of Contents

1. [Overview](#11-overview)
2. [Data Sources](#12-data-sources)
3. [Modular Lambda Adapters](#13-modular-lambda-adapters)
4. [Data Validation](#14-data-validation)
5. [Document Pre-Processing](#15-document-pre-processing)
6. [S3 Landing Zone Output Format](#16-s3-landing-zone-output-format)
7. [Permission Sync](#17-permission-sync)
8. [Incremental / Delta Loading Strategy](#18-incremental--delta-loading-strategy)
9. [Error Handling](#19-error-handling)
10. [Cost Estimation](#110-cost-estimation)
11. [LangChain Document Loaders Lambda Implementation](#111-langchain-document-loaders-lambda-implementation)
12. [AWS Services Summary](#112-aws-services-summary)

---

## 1.1 Overview

Stage 1 is the ingestion layer of the Secure RAG system. It is responsible for:

- Extracting raw data from heterogeneous sources (S3, Google Drive, SQL databases)
- Validating and deduplicating incoming documents
- Pre-processing documents into a normalized text format
- Persisting processed output to an S3 Landing Zone
- Synchronizing source-level access permissions into a metadata store

The ingestion pipeline is event-driven, serverless, and modular — each data source is handled by an independent Lambda Adapter that uses LangChain document loaders for extraction. AWS Glue handles validation and pre-processing. EventBridge orchestrates permission synchronization.

### Architecture Diagram (Logical)

```
┌──────────────┐   ┌──────────────┐   ┌──────────────┐
│   Amazon S3  │   │ Google Drive │   │ SQL Database  │
└──────┬───────┘   └──────┬───────┘   └──────┬───────┘
       │                  │                   │
       ▼                  ▼                   ▼
┌──────────────────────────────────────────────────────┐
│           Modular Lambda Adapters (LangChain)        │
│   S3 Loader  │  GDrive Loader  │  SQL Loader        │
└──────────────────────┬───────────────────────────────┘
                       │
                       ▼
              ┌─────────────────┐
              │  S3 Raw Bucket  │
              └────────┬────────┘
                       │
                       ▼
         ┌──────────────────────────┐
         │   AWS Glue ETL Pipeline  │
         │  • DQDL Validation       │
         │  • DynamoDB Dedup Check  │
         │  • Textract / Comprehend │
         │  • Text Cleanup          │
         └────────────┬─────────────┘
                      │
                      ▼
            ┌───────────────────┐
            │ S3 Landing Zone   │
            │ (Processed JSON)  │
            └───────────────────┘

┌───────────────────────────────────────────┐
│  Permission Sync (Parallel Path)          │
│  EventBridge → Sync Lambda → DynamoDB    │
└───────────────────────────────────────────┘
```

---

## 1.2 Data Sources

### 1.2.1 Amazon S3

- **Type:** Object storage
- **Supported formats:** PDF, DOCX, TXT, CSV, JSON, HTML
- **Trigger:** S3 Event Notification → Lambda
- **Auth:** IAM role-based access

### 1.2.2 Google Drive

- **Type:** Cloud file storage
- **Supported formats:** Google Docs, PDF, DOCX, Sheets
- **Trigger:** Scheduled EventBridge rule (polling)
- **Auth:** Google Service Account credentials stored in AWS Secrets Manager

### 1.2.3 SQL Databases

- **Type:** Relational databases (PostgreSQL, MySQL, SQL Server)
- **Supported content:** Table rows, views, stored procedure results
- **Trigger:** Scheduled EventBridge rule or on-demand invocation
- **Auth:** Database credentials stored in AWS Secrets Manager; connections via RDS Proxy or VPC

| Source       | Trigger Mechanism       | Auth Method              | Formats                        |
|--------------|-------------------------|--------------------------|--------------------------------|
| Amazon S3    | S3 Event Notification   | IAM Role                 | PDF, DOCX, TXT, CSV, JSON, HTML |
| Google Drive | EventBridge Schedule    | Service Account (Secrets Manager) | Google Docs, PDF, DOCX, Sheets |
| SQL Database | EventBridge / On-demand | DB Credentials (Secrets Manager)  | Table rows, views              |

---

## 1.3 Modular Lambda Adapters

Each data source has a dedicated Lambda function that:

1. Receives a trigger event (S3 notification, EventBridge schedule, or API call)
2. Uses a LangChain document loader to extract content
3. Writes raw extracted documents to the S3 Raw Bucket
4. Publishes metadata to an SQS queue for downstream Glue processing

### Design Principles

- **Single Responsibility:** One Lambda per source type
- **Stateless:** No local state; all state in S3/DynamoDB
- **Idempotent:** Re-processing the same event produces the same result
- **Configurable:** Source-specific settings via environment variables and SSM Parameter Store

### Lambda Configuration

| Lambda Function       | Runtime    | Memory | Timeout | Trigger                |
|-----------------------|------------|--------|---------|------------------------|
| `ingestion-s3-adapter`    | Python 3.12 | 512 MB | 5 min   | S3 Event Notification  |
| `ingestion-gdrive-adapter`| Python 3.12 | 512 MB | 10 min  | EventBridge Schedule   |
| `ingestion-sql-adapter`   | Python 3.12 | 1024 MB| 10 min  | EventBridge / API      |

---

## 1.4 Data Validation

Validation occurs inside the AWS Glue ETL job, combining schema-level quality checks with deduplication.

### 1.4.1 DQDL Rules (Data Quality Definition Language)

AWS Glue Data Quality rules are applied to incoming data:

```python
# Glue Data Quality ruleset definition
ruleset = """
    Rules = [
        ColumnExists "document_id",
        ColumnExists "source",
        ColumnExists "content",
        IsComplete "document_id",
        IsComplete "content",
        ColumnLength "document_id" between 10 and 128,
        ColumnValues "source" in ["s3", "gdrive", "sql"],
        RowCount > 0
    ]
"""
```

Documents failing quality checks are routed to a quarantine S3 prefix and logged to CloudWatch.

### 1.4.2 DynamoDB Deduplication Table

A DynamoDB table tracks previously ingested documents to prevent reprocessing.

**Table:** `ingestion-dedup-tracker`

| Attribute        | Type   | Description                        |
|------------------|--------|------------------------------------|
| `document_hash`  | S (PK) | SHA-256 hash of document content   |
| `document_id`    | S      | Source-specific document identifier|
| `source`         | S      | Origin source (s3/gdrive/sql)      |
| `ingested_at`    | S      | ISO 8601 timestamp                 |
| `ttl`            | N      | TTL epoch for auto-expiry          |

```python
import hashlib
import boto3
from datetime import datetime, timedelta

dynamodb = boto3.resource('dynamodb')
dedup_table = dynamodb.Table('ingestion-dedup-tracker')

def is_duplicate(content: str, document_id: str, source: str) -> bool:
    doc_hash = hashlib.sha256(content.encode()).hexdigest()
    resp = dedup_table.get_item(Key={'document_hash': doc_hash})
    if 'Item' in resp:
        return True
    dedup_table.put_item(Item={
        'document_hash': doc_hash,
        'document_id': document_id,
        'source': source,
        'ingested_at': datetime.utcnow().isoformat(),
        'ttl': int((datetime.utcnow() + timedelta(days=90)).timestamp())
    })
    return False
```

---

## 1.5 Document Pre-Processing

Pre-processing runs inside the Glue ETL job after validation passes.

### 1.5.1 Amazon Textract — OCR & Structure Extraction

Used for scanned PDFs and image-based documents:

- Extracts printed/handwritten text
- Identifies tables, forms, and key-value pairs
- Output: raw text blocks with bounding-box metadata

```python
import boto3

textract = boto3.client('textract')

def extract_text_from_s3(bucket: str, key: str) -> str:
    resp = textract.detect_document_text(
        Document={'S3Object': {'Bucket': bucket, 'Name': key}}
    )
    return '\n'.join(
        block['Text'] for block in resp['Blocks'] if block['BlockType'] == 'LINE'
    )
```

### 1.5.2 Amazon Comprehend — Entity & Language Detection

Used to enrich documents with NLP metadata:

- Detects dominant language
- Extracts named entities (PII, ORG, DATE, etc.)
- Identifies key phrases and sentiment

```python
comprehend = boto3.client('comprehend')

def detect_entities(text: str) -> list:
    resp = comprehend.detect_entities(Text=text[:5000], LanguageCode='en')
    return [
        {'text': e['Text'], 'type': e['Type'], 'score': e['Score']}
        for e in resp['Entities']
    ]

def detect_language(text: str) -> str:
    resp = comprehend.detect_dominant_language(Text=text[:5000])
    return resp['Languages'][0]['LanguageCode']
```

### 1.5.3 Text Cleanup

Normalization steps applied to all extracted text:

1. Strip excessive whitespace and control characters
2. Normalize Unicode (NFC form)
3. Remove headers/footers/page numbers (heuristic-based)
4. Truncate to maximum token limit for downstream embedding

```python
import re
import unicodedata

def clean_text(text: str, max_chars: int = 100000) -> str:
    text = unicodedata.normalize('NFC', text)
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return text[:max_chars].strip()
```

---

## 1.6 S3 Landing Zone Output Format

### Bucket Structure

```
s3://dfl-landing-zone-{account_id}/
├── processed/
│   ├── s3/
│   │   └── {YYYY}/{MM}/{DD}/{document_id}.json
│   ├── gdrive/
│   │   └── {YYYY}/{MM}/{DD}/{document_id}.json
│   └── sql/
│       └── {YYYY}/{MM}/{DD}/{document_id}.json
├── quarantine/
│   └── {source}/{YYYY}/{MM}/{DD}/{document_id}.json
└── raw/
    └── {source}/{YYYY}/{MM}/{DD}/{original_filename}
```

### JSON Output Schema

Each processed document is stored as a single JSON file:

```json
{
  "document_id": "doc-a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "source": "s3",
  "source_uri": "s3://source-bucket/reports/Q4-2024.pdf",
  "content": "Extracted and cleaned text content of the document...",
  "metadata": {
    "title": "Q4 2024 Financial Report",
    "file_type": "pdf",
    "file_size_bytes": 245760,
    "page_count": 12,
    "language": "en",
    "entities": [
      {"text": "Comprinno", "type": "ORGANIZATION", "score": 0.98}
    ],
    "key_phrases": ["quarterly revenue", "operating margin"]
  },
  "permissions": {
    "owner": "finance-team",
    "access_groups": ["finance", "executives"],
    "classification": "confidential"
  },
  "ingestion": {
    "ingested_at": "2024-12-15T08:30:00Z",
    "pipeline_version": "1.0.0",
    "content_hash": "sha256:a3f2b8c1d4e5..."
  }
}
```

---

## 1.7 Permission Sync

Permissions from source systems are synchronized into a DynamoDB metadata table so that downstream RAG retrieval can enforce access control.

### Architecture

```
┌──────────────┐     ┌────────────────┐     ┌──────────────────┐     ┌─────────────────────┐
│ Source System │────▶│  EventBridge   │────▶│   Sync Lambda    │────▶│ DynamoDB Access      │
│ (S3/GDrive/  │     │  (Schedule /   │     │ (permission-sync)│     │ Metadata Table       │
│  SQL)        │     │   Event)       │     │                  │     │                      │
└──────────────┘     └────────────────┘     └──────────────────┘     └─────────────────────┘
```

### EventBridge Rule

```json
{
  "ScheduleExpression": "rate(15 minutes)",
  "Targets": [
    {
      "Arn": "arn:aws:lambda:{region}:{account}:function:permission-sync",
      "Id": "permission-sync-target"
    }
  ]
}
```

### DynamoDB Access Metadata Table

**Table:** `document-access-metadata`

| Attribute        | Type   | Description                              |
|------------------|--------|------------------------------------------|
| `document_id`    | S (PK) | Unique document identifier               |
| `source`         | S (SK) | Source system                            |
| `owner`          | S      | Document owner / creator                 |
| `access_groups`  | SS     | Set of groups with read access           |
| `access_users`   | SS     | Set of individual users with access      |
| `classification` | S      | Data classification (public/internal/confidential/restricted) |
| `last_synced_at` | S      | ISO 8601 timestamp of last sync          |

### Sync Lambda

```python
import boto3
import json
from datetime import datetime

dynamodb = boto3.resource('dynamodb')
table = dynamodb.Table('document-access-metadata')

def handler(event, context):
    source = event.get('source_type', 's3')
    documents = fetch_permission_updates(source)

    with table.batch_writer() as batch:
        for doc in documents:
            batch.put_item(Item={
                'document_id': doc['document_id'],
                'source': source,
                'owner': doc['owner'],
                'access_groups': set(doc.get('access_groups', [])),
                'access_users': set(doc.get('access_users', [])),
                'classification': doc.get('classification', 'internal'),
                'last_synced_at': datetime.utcnow().isoformat()
            })

    return {'synced': len(documents), 'source': source}

def fetch_permission_updates(source: str) -> list:
    """Fetch permission changes from source system since last sync."""
    # Implementation varies per source type
    if source == 's3':
        return _sync_s3_permissions()
    elif source == 'gdrive':
        return _sync_gdrive_permissions()
    elif source == 'sql':
        return _sync_sql_permissions()
    return []
```

---

## 1.8 Incremental / Delta Loading Strategy

To avoid reprocessing the entire corpus on every run, the pipeline uses incremental loading.

### Strategy by Source

| Source       | Delta Mechanism                          | Tracking                              |
|--------------|------------------------------------------|---------------------------------------|
| Amazon S3    | S3 Event Notifications (real-time)       | Event-driven; no polling needed       |
| Google Drive | `modifiedTime` filter on Drive API       | Last sync timestamp in SSM Parameter Store |
| SQL Database | `updated_at` / change tracking column    | High-water mark in DynamoDB           |

### High-Water Mark Pattern (SQL)

```python
import boto3

ssm = boto3.client('ssm')
PARAM_NAME = '/ingestion/sql/last-watermark'

def get_watermark() -> str:
    resp = ssm.get_parameter(Name=PARAM_NAME)
    return resp['Parameter']['Value']

def set_watermark(value: str):
    ssm.put_parameter(Name=PARAM_NAME, Value=value, Overwrite=True)
```

### Google Drive Delta Sync

```python
from datetime import datetime

def get_modified_files(service, folder_id: str, since: str) -> list:
    query = (
        f"'{folder_id}' in parents and "
        f"modifiedTime > '{since}' and trashed = false"
    )
    results = service.files().list(
        q=query, fields="files(id, name, modifiedTime, permissions)"
    ).execute()
    return results.get('files', [])
```

---

## 1.9 Error Handling

### 1.9.1 Dead Letter Queue (DLQ)

Each Lambda Adapter has an associated SQS DLQ for failed invocations.

```
Lambda Adapter ──(on failure after 2 retries)──▶ SQS DLQ
                                                     │
                                                     ▼
                                              CloudWatch Alarm
                                                     │
                                                     ▼
                                                SNS → Email/Slack
```

**DLQ Configuration:**

| Setting                | Value       |
|------------------------|-------------|
| Max Receive Count      | 2           |
| Visibility Timeout     | 300 seconds |
| Message Retention      | 14 days     |
| Redrive Policy         | Enabled     |

### 1.9.2 CloudWatch Alerting

| Alarm                              | Metric                                  | Threshold        | Action          |
|------------------------------------|------------------------------------------|-------------------|-----------------|
| Ingestion Lambda Errors            | `Errors` (Lambda)                        | > 5 in 5 min      | SNS Notification|
| DLQ Message Count                  | `ApproximateNumberOfMessagesVisible`     | > 0               | SNS Notification|
| Glue Job Failure                   | `glue.driver.aggregate.numFailedTasks`   | > 0               | SNS Notification|
| Landing Zone Write Latency         | Custom metric (ms)                       | p99 > 30000 ms    | SNS Notification|

### 1.9.3 Retry Strategy

```python
from aws_lambda_powertools.utilities.batch import BatchProcessor, EventType

processor = BatchProcessor(event_type=EventType.SQS)

# Lambda retries: 2 attempts with exponential backoff
# Glue retries: 1 automatic retry on job failure
# Textract: retry with backoff on ProvisionedThroughputExceededException
```

---

## 1.10 Cost Estimation

Monthly cost estimate for moderate workload (~10,000 documents/month, average 5 pages each).

| Service              | Usage Estimate                     | Unit Cost              | Monthly Est.  |
|----------------------|------------------------------------|------------------------|---------------|
| AWS Lambda           | 30,000 invocations × 10s avg      | $0.20/1M req + compute | ~$15          |
| Amazon S3            | 50 GB storage + 100K requests      | $0.023/GB + $0.005/1K  | ~$5           |
| AWS Glue             | 10 DPU-hours/day                   | $0.44/DPU-hour         | ~$132         |
| Amazon Textract      | 50,000 pages                       | $1.50/1K pages         | ~$75          |
| Amazon Comprehend    | 10,000 requests (5KB avg)          | $0.0001/unit           | ~$5           |
| DynamoDB             | 25 WCU / 25 RCU (on-demand)       | Pay-per-request        | ~$10          |
| Amazon EventBridge   | 50,000 events                      | $1.00/1M events        | ~$1           |
| SQS (DLQ)           | Minimal                            | $0.40/1M requests      | ~$1           |
| CloudWatch           | Logs + 5 alarms                    | $0.30/GB + $0.10/alarm | ~$10          |
| Secrets Manager      | 3 secrets × 10K calls              | $0.40/secret + API     | ~$2           |
| **Total**            |                                    |                        | **~$256/mo**  |

> **Note:** Costs vary by region and actual usage. Use the [AWS Pricing Calculator](https://calculator.aws/) for precise estimates.

---

## 1.11 LangChain Document Loaders Lambda Implementation

### 1.11.1 S3 Document Loader

```python
import os
import json
import boto3
from langchain_community.document_loaders import S3FileLoader

s3 = boto3.client('s3')
output_bucket = os.environ['RAW_BUCKET']

def handler(event, context):
    for record in event['Records']:
        bucket = record['s3']['bucket']['name']
        key = record['s3']['object']['key']

        loader = S3FileLoader(bucket=bucket, key=key)
        documents = loader.load()

        for i, doc in enumerate(documents):
            output_key = f"raw/s3/{key}/{i}.json"
            s3.put_object(
                Bucket=output_bucket,
                Key=output_key,
                Body=json.dumps({
                    'content': doc.page_content,
                    'metadata': doc.metadata,
                    'source': 's3',
                    'source_uri': f"s3://{bucket}/{key}"
                }),
                ContentType='application/json'
            )

    return {'statusCode': 200, 'processed': len(event['Records'])}
```

### 1.11.2 Google Drive Document Loader

```python
import os
import json
import boto3
from langchain_community.document_loaders import GoogleDriveLoader

s3 = boto3.client('s3')
secrets = boto3.client('secretsmanager')
output_bucket = os.environ['RAW_BUCKET']
ssm = boto3.client('ssm')

def handler(event, context):
    creds = json.loads(
        secrets.get_secret_value(SecretId='gdrive-service-account')['SecretString']
    )
    folder_id = os.environ['GDRIVE_FOLDER_ID']

    loader = GoogleDriveLoader(
        folder_id=folder_id,
        service_account_key=creds,
        recursive=True
    )
    documents = loader.load()

    for doc in documents:
        doc_id = doc.metadata.get('id', 'unknown')
        output_key = f"raw/gdrive/{doc_id}.json"
        s3.put_object(
            Bucket=output_bucket,
            Key=output_key,
            Body=json.dumps({
                'content': doc.page_content,
                'metadata': doc.metadata,
                'source': 'gdrive',
                'source_uri': f"https://drive.google.com/file/d/{doc_id}"
            }),
            ContentType='application/json'
        )

    return {'statusCode': 200, 'processed': len(documents)}
```

### 1.11.3 SQL Database Document Loader

```python
import os
import json
import boto3
from langchain_community.document_loaders import SQLDatabaseLoader
from langchain_community.utilities import SQLDatabase

s3 = boto3.client('s3')
secrets = boto3.client('secretsmanager')
output_bucket = os.environ['RAW_BUCKET']

def handler(event, context):
    creds = json.loads(
        secrets.get_secret_value(SecretId=os.environ['DB_SECRET_ID'])['SecretString']
    )
    conn_str = (
        f"postgresql://{creds['username']}:{creds['password']}"
        f"@{creds['host']}:{creds['port']}/{creds['dbname']}"
    )

    db = SQLDatabase.from_uri(conn_str)
    query = event.get('query', os.environ.get('DEFAULT_QUERY', 'SELECT * FROM documents'))

    loader = SQLDatabaseLoader(
        query=query,
        db=db,
        page_content_columns=["content"],
        metadata_columns=["id", "title", "updated_at"]
    )
    documents = loader.load()

    for doc in documents:
        doc_id = doc.metadata.get('id', 'unknown')
        output_key = f"raw/sql/{doc_id}.json"
        s3.put_object(
            Bucket=output_bucket,
            Key=output_key,
            Body=json.dumps({
                'content': doc.page_content,
                'metadata': doc.metadata,
                'source': 'sql',
                'source_uri': f"sql://{creds['host']}/{creds['dbname']}"
            }),
            ContentType='application/json'
        )

    return {'statusCode': 200, 'processed': len(documents)}
```

### 1.11.4 LangChain vs AWS Glue — Comparison

| Aspect                  | LangChain Document Loaders              | AWS Glue Crawlers / ETL              |
|-------------------------|-----------------------------------------|--------------------------------------|
| **Purpose**             | Document content extraction             | Data cataloging & transformation     |
| **Best For**            | Unstructured docs (PDF, DOCX, HTML)     | Structured/semi-structured data (CSV, Parquet, JSON) |
| **Execution**           | Inside Lambda (lightweight)             | Managed Spark cluster (heavy)        |
| **Startup Time**        | Seconds                                 | 1–2 minutes (cold start)            |
| **Cost Model**          | Lambda compute time                     | DPU-hour billing                     |
| **Connector Ecosystem** | 160+ loaders (GDrive, Notion, Slack…)   | JDBC, S3, Kafka, DynamoDB            |
| **Schema Handling**     | Metadata dict (flexible)                | Glue Data Catalog (structured)       |
| **Scalability**         | Per-document (horizontal via Lambda)    | Batch-oriented (vertical via DPUs)   |
| **Use in This Pipeline**| Extraction (Lambda Adapters)            | Validation & Pre-processing (ETL)    |

> **Design Decision:** LangChain loaders handle extraction in Lambda Adapters because of their broad connector support and fast startup. AWS Glue handles validation and transformation because of its native DQDL support and Spark-based processing power.

---

## 1.12 AWS Services Summary

| Service                | Role in Stage 1                                              |
|------------------------|--------------------------------------------------------------|
| AWS Lambda             | Modular adapters for source extraction; permission sync      |
| Amazon S3              | Raw bucket, Landing Zone (processed output), quarantine      |
| AWS Glue               | ETL pipeline — validation (DQDL), dedup, pre-processing      |
| Amazon Textract        | OCR and structure extraction from scanned documents          |
| Amazon Comprehend      | Entity detection, language identification, key phrases       |
| Amazon DynamoDB        | Deduplication tracker; access metadata for permission sync   |
| Amazon EventBridge     | Scheduling (GDrive/SQL polling); permission sync triggers    |
| Amazon SQS             | Dead letter queues for failed Lambda invocations             |
| Amazon SNS             | Alert notifications (email, Slack integration)               |
| AWS Secrets Manager    | Secure storage for GDrive and SQL credentials                |
| AWS SSM Parameter Store| Configuration values, high-water marks for delta loading     |
| Amazon CloudWatch      | Logging, metrics, alarms for operational monitoring          |
| AWS IAM                | Least-privilege roles for all Lambda and Glue components     |

---

*End of Stage 1 Solution Document*
