# Data Intelligence Layer (DIL)

A secure, serverless RAG data pipeline on AWS that collects, validates, preprocesses, and organizes client data from Google Drive — making it AI-ready.

Built by [Comprinno Technologies](https://comprinno.net) (AWS Partner).

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                        Google Drive                               │
└──────────────────────────┬───────────────────────────────────────┘
                           │
          ┌────────────────┴────────────────┐
          │                                 │
    Path 1 (Storage)                  Path 2 (Transit)
          │                                 │
    Lambda (Node.js)                  Lambda (Python)
    → S3 Raw Zone                     → In-Memory Processing
    → EventBridge                     → Text Extraction
    → Glue ETL                        → PII Scan + EDA
    → Landing Zone                    → Landing Zone Transit
    → Quarantine                      → Profiling Reports
    → Profiling Reports                    │
          │                                 │
          └────────────────┬────────────────┘
                           │
                    API Gateway (JWT)
                           │
                    Dashboard (S3 Static)
```

## Two Processing Paths

| Feature | Path 1 (Storage) | Path 2 (Transit) |
|---------|------------------|-------------------|
| Raw file storage | ✅ S3 Raw Zone | ❌ In-memory only |
| Processing engine | AWS Glue ETL | Lambda |
| EDA | Basic metadata | Full column stats |
| User-scoped | No | ✅ Only user's files |
| Auto-cleans raw zone | No | ✅ Yes |
| `processing_path` tag | `storage` | `transit` |

## Preprocessing (16 Steps)

- Text extraction (14 file types: PDF, DOCX, PPTX, XLSX, CSV, JSON, HTML, XML, MD, YAML, TXT, RTF, MSG, EML)
- Encoding detection, text cleaning, PII scanning (email, phone, SSN, credit card, IP)
- Schema detection, document metadata, content hashing (SHA-256)
- Auto-tagging: org_id, dept_id, sensitivity, content_category
- Access metadata from Drive permissions
- EDA: column stats, distributions, completeness (Path 2)
- Profiling reports: overall + per-file (both paths)

## Tech Stack

| Component | Technology |
|-----------|-----------|
| Ingestion | Lambda (Node.js 20.x + Python 3.12) |
| ETL | AWS Glue (Python Shell, Glue 3.0) |
| Storage | S3 (SSE, versioning, public access blocked) |
| Auth | Cognito (JWT) + API Gateway HTTP API |
| Dedup | DynamoDB |
| Secrets | AWS Secrets Manager |
| Monitoring | CloudWatch (13 alarms) |
| Dashboard | S3 Static Website |
| Data Catalog | AWS Glue Catalog |

## Project Structure

```
├── lambdas/
│   ├── gdrive-export/     # Path 1: G-Drive → S3 Raw Zone (Node.js)
│   ├── transit/           # Path 2: G-Drive → In-Memory → Landing (Python)
│   ├── api/               # API backend for dashboard (Python)
│   └── glue-trigger/      # EventBridge → Glue bridge
├── glue/                  # Glue ETL preprocessing script
├── frontend/              # Dashboard UI (static HTML)
├── docs/                  # Setup guide, API docs, architecture
├── architecture/          # Diagrams + solution documents (Stage 1-4)
├── iam/                   # IAM policies
└── scripts/               # Deployment scripts
```

## Quick Start

See [docs/SETUP.md](docs/SETUP.md) for full infrastructure setup.

See [docs/API.md](docs/API.md) for API endpoint documentation.

## Security

- S3 encryption (SSE) + versioning + public access blocked
- DynamoDB point-in-time recovery
- Secrets Manager for all OAuth credentials (env vars, no hardcoding)
- Cognito JWT auth on all API endpoints
- Team-based data isolation (admin bypass, access_list, team match)
- PII detection + sensitivity auto-tagging
- 13 CloudWatch alarms for errors and DLQ depth

## Roadmap

| Stage | Status |
|-------|--------|
| Stage 1: Ingestion | ✅ Live |
| Stage 2: Enrichment | 🔲 Planned |
| Stage 3: Retrieval | 🔲 Planned |
| Stage 4: Guardrails | 🔲 Planned |

## License

Proprietary — Comprinno Technologies
