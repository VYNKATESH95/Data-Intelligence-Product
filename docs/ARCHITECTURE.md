# Architecture & Design Decisions

## Overview

The DIL is a 4-stage pipeline. Stage 1 (Ingestion) is fully implemented with two processing paths.

## Why Two Paths?

| Decision | Reasoning |
|----------|-----------|
| **Path 1 (Storage)** | Full ETL with raw file preservation. Needed for audit trails, reprocessing, and OCR (easyocr for images). Uses Glue for heavy processing. |
| **Path 2 (Transit)** | Fast, in-memory processing. No raw storage = lower cost, faster turnaround. User-scoped — only processes files the user has access to. |

## Data Flow

### S3 Prefix Layout
```
dfl-gdrive-export-<ACCOUNT_ID>/
├── google-drive-export/       # Raw Zone (Path 1 only)
├── landing-zone/              # Processed JSON (Path 1)
├── landing-zone-transit/      # Processed JSON (Path 2)
├── quarantine/                # Failed/unsupported files
├── profiling-reports/
│   ├── latest.json            # Most recent overall report
│   ├── <timestamp>.json       # Historical reports
│   └── files/                 # Per-file reports
└── glue-scripts/              # Glue ETL script
```

### Processed File Schema (Landing Zone JSON)
```json
{
  "file_name": "Customer_Contacts.csv",
  "file_type": "csv",
  "processing_path": "transit",
  "extracted_text": "...",
  "word_count": 27,
  "char_count": 156,
  "content_hash": "sha256:...",
  "pii_detected": ["email", "phone"],
  "access_metadata": {
    "owner": "<email>",
    "access_list": ["<email1>", "<email2>"],
    "org_id": "comprinno",
    "dept_id": "sales",
    "sensitivity": "confidential"
  },
  "eda": {
    "type": "tabular",
    "row_count": 10,
    "column_count": 7,
    "completeness": 100.0,
    "columns": [
      {"name": "Contract_Value", "type": "numeric", "min": 2800000, "max": 6500000, "mean": 4160000}
    ]
  },
  "processing": {
    "status": "processed",
    "processing_path": "transit",
    "pipeline_version": "1.0",
    "processed_at": "2026-04-08T08:54:11Z"
  }
}
```

## Authentication & Authorization

```
User → Cognito (USER_PASSWORD_AUTH) → JWT
JWT → API Gateway (JWT Authorizer) → Lambda
Lambda → Decode JWT → Extract email + team
Lambda → Filter S3 files by access rules
```

### Access Control Matrix

| Check | Order | Logic |
|-------|-------|-------|
| Admin bypass | 1st | `team == 'admin'` → see all |
| Restricted block | 2nd | `sensitivity == 'restricted'` → deny non-admin |
| Access list | 3rd | User email in file's `access_list` |
| Team match | 4th | File's `dept_id` matches user's team |
| Owner match | 5th | User is the file owner |

## Why These Technologies?

| Choice | Why | Alternatives Considered |
|--------|-----|------------------------|
| Lambda + Glue (not Step Functions) | Simple two-step pipeline, no orchestration needed yet | Step Functions adds complexity for 2 steps |
| S3 (not RDS) | Unstructured data, variable schemas, cost-effective | RDS requires fixed schema |
| Cognito (not custom auth) | Managed, JWT-native, integrates with API Gateway | Custom auth = more code to maintain |
| EventBridge (not S3 notifications) | Richer filtering, multiple targets, easier to manage | S3 notifications are simpler but less flexible |
| Google Drive REST API (not AppFlow) | Direct control, no marketplace connectors needed | AppFlow has limited G-Drive support |
| DynamoDB (not S3 metadata) | Fast hash lookups for dedup | S3 head-object is slower for batch checks |

## Future Stages

### Stage 2: Enrichment
- Auto-classification using Bedrock/Comprehend
- Smart tagging beyond folder-based rules
- Embeddings generation for RAG

### Stage 3: Retrieval
- Vector DB (OpenSearch Serverless or Pinecone)
- Semantic search API
- RAG integration with Bedrock Claude

### Stage 4: Guardrails
- PII masking before retrieval
- Output validation
- Audit logging
- Compliance reporting
