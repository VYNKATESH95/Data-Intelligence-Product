# Solution Document — Stage 2: Enrichment & Classification

| Field             | Value                                      |
|-------------------|--------------------------------------------|
| **Document ID**   | SD-STAGE2-001                              |
| **Version**       | 1.0                                        |
| **Status**        | Draft                                      |
| **Owner**         | Data Platform Engineering                  |
| **Last Updated**  | 2025-01-15                                 |

---

## 2.1 Overview

Stage 2 receives clean, validated documents from the S3 Landing Zone (output of Stage 1) and performs enrichment, classification, chunking, embedding generation, and vector indexing. The pipeline produces retrieval-ready vector embeddings with embedded access metadata, enabling pre-filtered semantic search across the knowledge base.

### Objectives

- Classify incoming documents via AI (unstructured) or rule-based logic (structured)
- Register all processed assets in the AWS Glue Data Catalog
- Chunk documents using LangChain's `RecursiveCharacterTextSplitter` with access metadata embedded per chunk
- Generate vector embeddings using Amazon Bedrock Titan Embeddings
- Index embeddings into Vector DBs (OpenSearch Serverless, Aurora pgvector) with access control metadata for pre-filtered retrieval

### Input / Output

| Direction | Location                                      | Format                        |
|-----------|-----------------------------------------------|-------------------------------|
| Input     | `s3://dfl-landing-zone/{source}/{date}/`      | PDF, DOCX, CSV, JSON, Parquet |
| Output    | Glue Data Catalog (metadata)                  | Hive-compatible tables        |
| Output    | OpenSearch Serverless / Aurora pgvector        | knn_vector embeddings         |
| Output    | `s3://dfl-enriched-zone/{source}/{date}/`     | Enriched JSON + chunks        |

---

## 2.2 Architecture Flow

```
┌─────────────────────────────────────────────────────────────────────────┐
│                         S3 Landing Zone                                 │
│              s3://dfl-landing-zone/{source}/{date}/                     │
└──────────────────────────┬──────────────────────────────────────────────┘
                           │ S3 Event Notification
                           ▼
                ┌─────────────────────┐
                │  Scenario Check     │
                │  Lambda             │
                │  (Routing Logic)    │
                └────────┬────────────┘
                         │
              ┌──────────┴──────────┐
              │                     │
              ▼                     ▼
   ┌───────────────────┐ ┌───────────────────┐
   │ Scenario A:       │ │ Scenario B:       │
   │ AI Classification │ │ Metadata Mapping  │
   │ (Bedrock Claude)  │ │ (Rule-Based)      │
   │ [Unstructured]    │ │ [Structured]       │
   └────────┬──────────┘ └────────┬──────────┘
            │                     │
            └──────────┬──────────┘
                       ▼
            ┌─────────────────────┐
            │ Glue Data Catalog   │
            │ Registration        │
            └────────┬────────────┘
                     ▼
            ┌─────────────────────┐
            │ Chunking            │
            │ (LangChain RCTS)    │
            │ + Access Metadata   │
            └────────┬────────────┘
                     ▼
            ┌─────────────────────┐
            │ Embedding Gen       │
            │ (Bedrock Titan)     │
            └────────┬────────────┘
                     ▼
            ┌─────────────────────┐
            │ Vector DB Indexing  │
            │ (OpenSearch / Aurora│
            │  pgvector)          │
            └─────────────────────┘
```

### Step-by-Step Flow

| Step | Component                | Action                                                        |
|------|--------------------------|---------------------------------------------------------------|
| 1    | S3 Event                 | New object lands in Landing Zone, triggers EventBridge rule   |
| 2    | Scenario Check Lambda    | Inspects file extension + metadata, routes to Scenario A or B |
| 3a   | Scenario A Lambda        | Sends content to Bedrock Claude for AI classification         |
| 3b   | Scenario B Lambda        | Applies regex/rule-based metadata mapping                     |
| 4    | Glue Registration        | Creates/updates table in Glue Data Catalog                    |
| 5    | Chunking Lambda          | Splits document with RCTS, embeds access metadata per chunk   |
| 6    | Embedding Lambda         | Calls Bedrock Titan Embed, produces 1536-dim vectors          |
| 7    | Indexing Lambda          | Writes vectors + metadata to OpenSearch / Aurora pgvector     |

---

## 2.3 Scenario Check Lambda (Routing Logic)

The Scenario Check Lambda inspects each incoming object's file extension and S3 metadata tags to determine whether it should be routed to AI classification (Scenario A — unstructured) or rule-based metadata mapping (Scenario B — structured).

### Routing Rules

| Condition                              | Route      |
|----------------------------------------|------------|
| Extension in `.pdf`, `.docx`, `.txt`   | Scenario A |
| Extension in `.csv`, `.json`, `.parquet` | Scenario B |
| S3 tag `doc_type=structured`           | Scenario B |
| S3 tag `doc_type=unstructured`         | Scenario A |
| Fallback (unknown)                     | Scenario A |

### Code

```python
import json
import boto3
import os

s3 = boto3.client("s3")
lambda_client = boto3.client("lambda")

UNSTRUCTURED_EXT = {".pdf", ".docx", ".txt", ".doc", ".pptx"}
STRUCTURED_EXT = {".csv", ".json", ".parquet", ".xlsx"}

SCENARIO_A_ARN = os.environ["SCENARIO_A_LAMBDA_ARN"]
SCENARIO_B_ARN = os.environ["SCENARIO_B_LAMBDA_ARN"]


def handler(event, context):
    bucket = event["detail"]["bucket"]["name"]
    key = event["detail"]["object"]["key"]
    ext = os.path.splitext(key)[1].lower()

    # Check S3 object tags first
    tags = s3.get_object_tagging(Bucket=bucket, Key=key)
    tag_map = {t["Key"]: t["Value"] for t in tags["TagSet"]}

    if tag_map.get("doc_type") == "structured":
        scenario = "B"
    elif tag_map.get("doc_type") == "unstructured":
        scenario = "A"
    elif ext in STRUCTURED_EXT:
        scenario = "B"
    else:
        scenario = "A"  # default fallback

    target_arn = SCENARIO_A_ARN if scenario == "A" else SCENARIO_B_ARN
    payload = {"bucket": bucket, "key": key, "scenario": scenario, "tags": tag_map}

    lambda_client.invoke(
        FunctionName=target_arn,
        InvocationType="Event",
        Payload=json.dumps(payload),
    )

    return {"statusCode": 200, "scenario": scenario, "key": key}
```

---

## 2.4 Scenario A — AI Classification (Bedrock Claude)

For unstructured documents (PDFs, DOCX, free-text), the pipeline sends extracted text to Amazon Bedrock Claude to classify the document into a taxonomy and extract key metadata.

### Classification Taxonomy

| Category          | Sub-Categories                                |
|-------------------|-----------------------------------------------|
| Financial         | Earnings Report, SEC Filing, Audit, Invoice   |
| Legal             | Contract, NDA, Compliance, Regulation         |
| Technical         | Architecture Doc, API Spec, Runbook, RFC      |
| HR                | Policy, Benefits, Onboarding, Performance     |
| General           | Memo, Correspondence, Presentation            |

### Classification Prompt

```text
You are a document classification engine. Analyze the following document text
and return a JSON object with these fields:
- category: one of [Financial, Legal, Technical, HR, General]
- sub_category: the most specific sub-category
- confidence: float 0.0-1.0
- summary: one-sentence summary
- entities: list of key named entities found
- language: detected language code (e.g. "en")

Document text:
{document_text}

Respond ONLY with valid JSON.
```

### Code

```python
import json
import boto3

bedrock = boto3.client("bedrock-runtime")
s3 = boto3.client("s3")


def classify_document(text: str) -> dict:
    prompt = f"""You are a document classification engine. Analyze the following document text
and return a JSON object with these fields:
- category: one of [Financial, Legal, Technical, HR, General]
- sub_category: the most specific sub-category
- confidence: float 0.0-1.0
- summary: one-sentence summary
- entities: list of key named entities found
- language: detected language code (e.g. "en")

Document text:
{text[:10000]}

Respond ONLY with valid JSON."""

    response = bedrock.invoke_model(
        modelId="anthropic.claude-3-haiku-20240307-v1:0",
        body=json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": prompt}],
        }),
    )
    result = json.loads(response["body"].read())
    return json.loads(result["content"][0]["text"])


def handler(event, context):
    bucket, key = event["bucket"], event["key"]
    obj = s3.get_object(Bucket=bucket, Key=key)
    text = obj["Body"].read().decode("utf-8", errors="replace")

    classification = classify_document(text)

    # Write enriched metadata back to S3
    enriched_key = key.replace("landing-zone", "enriched-zone")
    s3.put_object(
        Bucket="dfl-enriched-zone",
        Key=f"{enriched_key}.classification.json",
        Body=json.dumps({**classification, "source_key": key, "scenario": "A"}),
    )

    return {"classification": classification, "bucket": bucket, "key": key}
```

---

## 2.5 Scenario B — Metadata Mapping (Rule-Based)

For structured documents (CSV, JSON, Parquet), classification is performed via deterministic regex patterns and field-name heuristics. No AI model invocation is required.

### Rule Definitions

| Pattern (Regex on filename/fields)       | Category   | Sub-Category    |
|------------------------------------------|------------|-----------------|
| `(invoice\|billing\|payment)`            | Financial  | Invoice         |
| `(earnings\|revenue\|10-[KQ])`          | Financial  | Earnings Report |
| `(contract\|agreement\|terms)`           | Legal      | Contract        |
| `(employee\|hr\|onboard)`               | HR         | Onboarding      |
| `(api\|schema\|endpoint)`               | Technical  | API Spec        |
| `(log\|metric\|trace)`                  | Technical  | Runbook         |

### Code

```python
import re
import json
import boto3

s3 = boto3.client("s3")

RULES = [
    (r"(invoice|billing|payment)", "Financial", "Invoice"),
    (r"(earnings|revenue|10-[KQ])", "Financial", "Earnings Report"),
    (r"(contract|agreement|terms)", "Legal", "Contract"),
    (r"(employee|hr|onboard)", "HR", "Onboarding"),
    (r"(api|schema|endpoint)", "Technical", "API Spec"),
    (r"(log|metric|trace)", "Technical", "Runbook"),
]


def classify_structured(key: str, fields: list[str] = None) -> dict:
    search_text = key.lower()
    if fields:
        search_text += " " + " ".join(f.lower() for f in fields)

    for pattern, category, sub_cat in RULES:
        if re.search(pattern, search_text):
            return {"category": category, "sub_category": sub_cat, "confidence": 0.95}

    return {"category": "General", "sub_category": "Unknown", "confidence": 0.5}


def handler(event, context):
    bucket, key = event["bucket"], event["key"]

    # Extract field names for JSON/CSV
    fields = []
    if key.endswith(".json"):
        obj = s3.get_object(Bucket=bucket, Key=key)
        data = json.loads(obj["Body"].read())
        fields = list(data[0].keys()) if isinstance(data, list) else list(data.keys())
    elif key.endswith(".csv"):
        obj = s3.get_object(Bucket=bucket, Key=key, Range="bytes=0-2048")
        header = obj["Body"].read().decode().split("\n")[0]
        fields = [f.strip() for f in header.split(",")]

    classification = classify_structured(key, fields)

    s3.put_object(
        Bucket="dfl-enriched-zone",
        Key=f"{key}.classification.json",
        Body=json.dumps({**classification, "source_key": key, "scenario": "B"}),
    )

    return {"classification": classification, "bucket": bucket, "key": key}
```

---

## 2.6 Glue Data Catalog Registration

After classification, each document is registered in the AWS Glue Data Catalog for discoverability, lineage tracking, and downstream query access via Athena.

### Database Structure

```
Database: dfl_enriched_catalog
├── Table: documents_financial
├── Table: documents_legal
├── Table: documents_technical
├── Table: documents_hr
└── Table: documents_general
```

### Table Schema

```python
import boto3

glue = boto3.client("glue")

TABLE_SCHEMA = {
    "Name": "documents_financial",
    "DatabaseName": "dfl_enriched_catalog",
    "StorageDescriptor": {
        "Columns": [
            {"Name": "document_id", "Type": "string", "Comment": "Unique document identifier"},
            {"Name": "source_key", "Type": "string", "Comment": "S3 source object key"},
            {"Name": "category", "Type": "string", "Comment": "Primary classification category"},
            {"Name": "sub_category", "Type": "string", "Comment": "Sub-classification"},
            {"Name": "confidence", "Type": "double", "Comment": "Classification confidence score"},
            {"Name": "summary", "Type": "string", "Comment": "One-line document summary"},
            {"Name": "entities", "Type": "array<string>", "Comment": "Extracted named entities"},
            {"Name": "language", "Type": "string", "Comment": "ISO language code"},
            {"Name": "access_level", "Type": "string", "Comment": "Access control level"},
            {"Name": "department", "Type": "string", "Comment": "Owning department"},
            {"Name": "chunk_count", "Type": "int", "Comment": "Number of chunks produced"},
            {"Name": "created_at", "Type": "timestamp", "Comment": "Processing timestamp"},
        ],
        "Location": "s3://dfl-enriched-zone/financial/",
        "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
        "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
        "SerdeInfo": {"SerializationLibrary": "org.openx.data.jsonserde.JsonSerDe"},
    },
    "TableType": "EXTERNAL_TABLE",
    "Parameters": {"classification": "json", "has_encrypted_data": "true"},
}


def register_document(doc_meta: dict):
    db = "dfl_enriched_catalog"
    table = f"documents_{doc_meta['category'].lower()}"

    # Ensure database exists
    try:
        glue.create_database(DatabaseInput={"Name": db})
    except glue.exceptions.AlreadyExistsException:
        pass

    # Ensure table exists
    try:
        schema = {**TABLE_SCHEMA, "Name": table}
        schema["StorageDescriptor"]["Location"] = f"s3://dfl-enriched-zone/{doc_meta['category'].lower()}/"
        glue.create_table(DatabaseName=db, TableInput=schema)
    except glue.exceptions.AlreadyExistsException:
        pass

    # Add partition for date-based organization
    glue.create_partition(
        DatabaseName=db,
        TableName=table,
        PartitionInput={
            "Values": [doc_meta["date"]],
            "StorageDescriptor": {
                **TABLE_SCHEMA["StorageDescriptor"],
                "Location": f"s3://dfl-enriched-zone/{doc_meta['category'].lower()}/{doc_meta['date']}/",
            },
        },
    )
```

---

## 2.7 Chunking Strategy

Documents are split using LangChain's `RecursiveCharacterTextSplitter` (RCTS). Access metadata is embedded directly into each chunk so that vector search results carry authorization context without requiring a secondary lookup.

### Chunking Parameters

| Parameter      | Value | Rationale                                          |
|----------------|-------|----------------------------------------------------|
| `chunk_size`   | 1000  | Balances context window with retrieval granularity  |
| `chunk_overlap`| 200   | Preserves cross-boundary context                   |
| Separators     | `["\n\n", "\n", ". ", " "]` | Respects document structure          |

### Access Metadata Embedding

Each chunk is augmented with a metadata envelope containing:

| Field            | Source                     | Purpose                          |
|------------------|----------------------------|----------------------------------|
| `document_id`    | Generated UUID             | Trace back to source document    |
| `access_level`   | S3 tag / classification    | Pre-filter by clearance level    |
| `department`     | S3 tag / classification    | Pre-filter by department         |
| `category`       | Classification output      | Faceted search                   |
| `chunk_index`    | Sequential integer         | Ordering / reassembly            |
| `source_key`     | S3 object key              | Lineage                          |

### Code

```python
import uuid
import json
import boto3
from langchain.text_splitter import RecursiveCharacterTextSplitter

s3 = boto3.client("s3")

splitter = RecursiveCharacterTextSplitter(
    chunk_size=1000,
    chunk_overlap=200,
    separators=["\n\n", "\n", ". ", " "],
)


def chunk_document(text: str, classification: dict, tags: dict) -> list[dict]:
    doc_id = str(uuid.uuid4())
    chunks = splitter.split_text(text)

    return [
        {
            "chunk_id": f"{doc_id}_{i}",
            "document_id": doc_id,
            "text": chunk,
            "metadata": {
                "access_level": tags.get("access_level", "internal"),
                "department": tags.get("department", "general"),
                "category": classification.get("category", "General"),
                "sub_category": classification.get("sub_category", "Unknown"),
                "chunk_index": i,
                "source_key": classification.get("source_key", ""),
            },
        }
        for i, chunk in enumerate(chunks)
    ]


def handler(event, context):
    bucket, key = event["bucket"], event["key"]
    classification = event["classification"]
    tags = event.get("tags", {})

    obj = s3.get_object(Bucket=bucket, Key=key)
    text = obj["Body"].read().decode("utf-8", errors="replace")

    chunks = chunk_document(text, classification, tags)

    # Persist chunks to enriched zone
    s3.put_object(
        Bucket="dfl-enriched-zone",
        Key=f"{key}.chunks.json",
        Body=json.dumps(chunks),
    )

    return {"chunk_count": len(chunks), "document_id": chunks[0]["document_id"]}
```

---

## 2.8 Embedding Generation (Bedrock Titan)

Each chunk is passed to Amazon Bedrock Titan Embeddings V2 to produce a 1024-dimensional vector representation.

### Model Configuration

| Parameter        | Value                                    |
|------------------|------------------------------------------|
| Model ID         | `amazon.titan-embed-text-v2:0`           |
| Dimensions       | 1024                                     |
| Max input tokens | 8192                                     |
| Normalize        | `true`                                   |

### Code

```python
import json
import boto3

bedrock = boto3.client("bedrock-runtime")


def generate_embedding(text: str) -> list[float]:
    response = bedrock.invoke_model(
        modelId="amazon.titan-embed-text-v2:0",
        body=json.dumps({"inputText": text, "dimensions": 1024, "normalize": True}),
    )
    return json.loads(response["body"].read())["embedding"]


def handler(event, context):
    chunks = event["chunks"]

    for chunk in chunks:
        chunk["embedding"] = generate_embedding(chunk["text"])

    return {"chunks_with_embeddings": chunks}
```

> **Batch optimization**: For production workloads, batch chunks in groups of 10–25 per Lambda invocation and use Step Functions Map state for parallelism.

---

## 2.9 Vector DB Indexing

### OpenSearch Serverless — Index Schema

The index uses the `nmslib` engine with `cosinesimil` space for knn_vector search, with access metadata fields mapped as keywords for pre-filtered retrieval.

```json
{
  "settings": {
    "index": {
      "knn": true,
      "knn.algo_param.ef_search": 512
    }
  },
  "mappings": {
    "properties": {
      "chunk_id":      { "type": "keyword" },
      "document_id":   { "type": "keyword" },
      "text":          { "type": "text" },
      "embedding": {
        "type":      "knn_vector",
        "dimension": 1024,
        "method": {
          "name":       "hnsw",
          "space_type": "cosinesimil",
          "engine":     "nmslib",
          "parameters": { "ef_construction": 512, "m": 16 }
        }
      },
      "access_level":  { "type": "keyword" },
      "department":    { "type": "keyword" },
      "category":      { "type": "keyword" },
      "sub_category":  { "type": "keyword" },
      "chunk_index":   { "type": "integer" },
      "source_key":    { "type": "keyword" }
    }
  }
}
```

### Indexing Code

```python
import json
import boto3
from opensearchpy import OpenSearch, RequestsHttpConnection
from requests_aws4auth import AWS4Auth

session = boto3.Session()
creds = session.get_credentials()
region = "us-east-1"

auth = AWS4Auth(creds.access_key, creds.secret_key, region, "aoss", session_token=creds.token)

client = OpenSearch(
    hosts=[{"host": "<opensearch-endpoint>", "port": 443}],
    http_auth=auth,
    use_ssl=True,
    connection_class=RequestsHttpConnection,
)

INDEX_NAME = "dfl-document-vectors"


def index_chunks(chunks: list[dict]):
    body = []
    for chunk in chunks:
        body.append(json.dumps({"index": {"_index": INDEX_NAME, "_id": chunk["chunk_id"]}}))
        body.append(json.dumps({
            "chunk_id": chunk["chunk_id"],
            "document_id": chunk["document_id"],
            "text": chunk["text"],
            "embedding": chunk["embedding"],
            **chunk["metadata"],
        }))

    client.bulk(body="\n".join(body) + "\n")
```

### Pre-Filtered Retrieval Query

This query performs knn vector search scoped to only documents the requesting user has access to, using a `bool` filter applied before the approximate nearest neighbor search:

```json
{
  "size": 5,
  "query": {
    "bool": {
      "filter": [
        { "term": { "access_level": "confidential" } },
        { "term": { "department": "finance" } }
      ],
      "must": [
        {
          "knn": {
            "embedding": {
              "vector": [0.12, -0.03, 0.88, "... (1024 dims)"],
              "k": 5
            }
          }
        }
      ]
    }
  },
  "_source": ["chunk_id", "document_id", "text", "category", "access_level", "department"]
}
```

> **Pre-filtering** ensures that the knn search only considers vectors matching the access control predicates, preventing unauthorized document chunks from appearing in results regardless of semantic similarity.

---

## 2.10 Cost Estimation

Monthly cost estimates based on **10,000 documents/month**, average 5 pages each, producing ~50,000 chunks.

| Service                        | Unit                  | Quantity     | Unit Cost       | Monthly Est.  |
|--------------------------------|-----------------------|--------------|-----------------|---------------|
| Lambda (Scenario Check)        | Invocations           | 10,000       | $0.20/1M        | $0.01         |
| Lambda (Classification)        | 256MB × 10s avg       | 10,000       | $0.0000133/GB-s | $0.34         |
| Lambda (Chunking + Embedding)  | 512MB × 15s avg       | 10,000       | $0.0000133/GB-s | $1.02         |
| Bedrock Claude Haiku (input)   | 1K tokens × 10K docs  | 10M tokens   | $0.25/1M        | $2.50         |
| Bedrock Claude Haiku (output)  | 200 tokens × 10K docs | 2M tokens    | $1.25/1M        | $2.50         |
| Bedrock Titan Embed V2         | 1K tokens × 50K chunks| 50M tokens   | $0.02/1M        | $1.00         |
| OpenSearch Serverless (2 OCU)  | OCU-hours             | 1,440 hrs    | $0.24/OCU-hr    | $345.60       |
| S3 (Enriched Zone)             | Storage               | ~5 GB        | $0.023/GB       | $0.12         |
| Glue Data Catalog              | Objects stored        | 10,000       | $1.00/100K      | $0.10         |
| **Total**                      |                       |              |                 | **~$353.19**  |

> **Note**: OpenSearch Serverless has a minimum of 2 OCUs (indexing + search), which dominates cost at low volumes. For cost-sensitive workloads, consider Aurora pgvector as an alternative.

### Cost Optimization Strategies

- Use OpenSearch Serverless auto-scaling to reduce OCU-hours during off-peak
- Batch embedding calls to minimize Lambda cold starts
- Use Bedrock Claude Haiku (not Sonnet) for classification to reduce token costs
- Enable S3 Intelligent-Tiering on the enriched zone

---

## 2.11 AWS Services Summary

| Service                     | Role                                          | Configuration                          |
|-----------------------------|-----------------------------------------------|----------------------------------------|
| Amazon S3                   | Landing Zone input, Enriched Zone output       | SSE-S3 encryption, lifecycle policies  |
| AWS Lambda                  | Routing, classification, chunking, embedding   | Python 3.12, 256–512 MB, 5 min timeout|
| Amazon EventBridge          | S3 event routing to Scenario Check Lambda      | Rule on `s3://dfl-landing-zone`        |
| Amazon Bedrock (Claude)     | AI classification of unstructured documents    | Claude 3 Haiku, on-demand             |
| Amazon Bedrock (Titan)      | Vector embedding generation                    | Titan Embed Text V2, 1024 dims        |
| AWS Glue Data Catalog       | Metadata registry, schema management           | External tables, JSON SerDe            |
| Amazon OpenSearch Serverless| Vector storage, knn search, pre-filtered retrieval | AOSS collection, 2 OCU min         |
| Amazon Aurora (pgvector)    | Alternative vector DB for cost-sensitive loads  | db.r6g.large, pgvector extension       |
| AWS Step Functions          | Pipeline orchestration across stages            | Express workflow, Map state for batches|
| AWS IAM                     | Least-privilege access across all services      | Per-Lambda execution roles             |
| Amazon CloudWatch           | Logging, metrics, alarms                        | Lambda logs, custom metrics            |

---

*End of Document — SD-STAGE2-001 v1.0*
