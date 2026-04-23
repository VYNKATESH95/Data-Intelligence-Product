# Stage 3 — Secure Retrieval

## 3.1 Overview

Stage 3 implements the secure, access-controlled retrieval pipeline. When a user submits a query, the system authenticates via Cognito, enforces document-level access policies through pre-filtered vector search, double-checks access permissions, assembles a grounded prompt with citations, and invokes Amazon Bedrock Claude for generation.

Key principles:

- Zero-trust: every request is authenticated and authorized at multiple layers
- Zero-time logic: retrieval and access checks happen inline with no deferred authorization
- Least privilege: users only see documents matching their org, department, and role
- Grounded generation: LLM responses include citation references to source chunks

---

## 3.2 Architecture Flow

```
User Query
    │
    ▼
┌──────────────┐
│   Cognito    │──► JWT (org_id, dept_id, roles)
│   Auth       │
└──────┬───────┘
       │
       ▼
┌──────────────┐
│ API Gateway  │──► Validates JWT, extracts claims
│  (REST API)  │
└──────┬───────┘
       │
       ▼
┌───────────────────────┐
│ Policy Enforcement    │
│ Lambda                │
│  ├─ Extract claims    │
│  ├─ Pre-filtered      │
│  │  vector search     │
│  ├─ Double-check      │
│  │  access match      │
│  ├─ Assemble prompt   │
│  │  with citations    │
│  └─ Call Bedrock      │
└───────────────────────┘
       │
       ▼
┌──────────────┐
│ Amazon       │
│ Bedrock      │──► Claude Sonnet response
│ (Claude)     │
└──────────────┘
       │
       ▼
  Response with citations
  returned to user
```

| Step | Component | Action |
|------|-----------|--------|
| 1 | Cognito | Authenticate user, issue JWT with `org_id`, `dept_id`, `roles` |
| 2 | API Gateway | Validate JWT signature, forward claims to Lambda |
| 3 | Policy Enforcement Lambda | Extract access metadata from JWT claims |
| 4 | OpenSearch Serverless | Pre-filtered kNN vector search scoped to user's access |
| 5 | Policy Enforcement Lambda | Double-check each returned chunk against user claims |
| 6 | Policy Enforcement Lambda | Assemble prompt with context chunks and citation refs |
| 7 | Amazon Bedrock | Generate response via Claude Sonnet |
| 8 | API Gateway | Return cited response to user |

---

## 3.3 Cognito Authentication

### User Pool Configuration

Amazon Cognito User Pool issues JWTs containing custom claims that encode the user's organizational access metadata.

| Claim | Type | Example | Purpose |
|-------|------|---------|---------|
| `custom:org_id` | String | `org-acme-001` | Organization-level scoping |
| `custom:dept_id` | String | `dept-engineering` | Department-level scoping |
| `custom:roles` | String (CSV) | `analyst,reviewer` | Role-based access filtering |
| `sub` | String | `uuid` | Unique user identifier |
| `email` | String | `<email>` | User identity |

### Cognito User Pool IaC (CDK)

```python
from aws_cdk import aws_cognito as cognito

user_pool = cognito.UserPool(self, "RAGUserPool",
    sign_in_aliases=cognito.SignInAliases(email=True),
    custom_attributes={
        "org_id": cognito.StringAttribute(mutable=True),
        "dept_id": cognito.StringAttribute(mutable=True),
        "roles": cognito.StringAttribute(mutable=True),
    },
)

client = user_pool.add_client("RAGAppClient",
    auth_flows=cognito.AuthFlow(user_srp=True),
    id_token_validity=Duration.hours(1),
)
```

### JWT Token Structure

```json
{
  "sub": "a]1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "email": "<email>",
  "custom:org_id": "org-acme-001",
  "custom:dept_id": "dept-engineering",
  "custom:roles": "analyst,reviewer",
  "iss": "https://cognito-idp.<region>.amazonaws.com/<user-pool-id>",
  "aud": "<app-client-id>",
  "exp": 1700000000
}
```

---

## 3.4 API Gateway Configuration

API Gateway acts as the entry point, validating the Cognito JWT before forwarding to the Policy Enforcement Lambda.

### CDK Configuration

```python
from aws_cdk import aws_apigateway as apigw

api = apigw.RestApi(self, "RAGApi",
    rest_api_name="SecureRAGApi",
    deploy_options=apigw.StageOptions(
        stage_name="prod",
        throttling_rate_limit=100,
        throttling_burst_limit=50,
    ),
)

authorizer = apigw.CognitoUserPoolsAuthorizer(self, "RAGAuthorizer",
    cognito_user_pools=[user_pool],
    identity_source="method.request.header.Authorization",
)

query_resource = api.root.add_resource("query")
query_resource.add_method("POST",
    apigw.LambdaIntegration(policy_enforcement_lambda),
    authorizer=authorizer,
    authorization_type=apigw.AuthorizationType.COGNITO,
)
```

### Request/Response Contract

**Request:**
```json
POST /query
Authorization: Bearer <id_token>
Content-Type: application/json

{
  "query": "What is our Q3 revenue forecast?",
  "max_results": 5
}
```

**Response:**
```json
{
  "answer": "Based on the documents, the Q3 revenue forecast is...",
  "citations": [
    {"ref": "[1]", "source": "Q3_Forecast.pdf", "chunk_id": "chunk-abc-001", "page": 12},
    {"ref": "[2]", "source": "Revenue_Model.xlsx", "chunk_id": "chunk-def-002", "page": 3}
  ]
}
```

---

## 3.5 Policy Enforcement Lambda

This Lambda is the core of Stage 3. It extracts JWT claims, performs a pre-filtered vector search against OpenSearch scoped to the user's access metadata, double-checks every returned chunk, builds a cited prompt, and calls Bedrock.

```python
import json
import boto3
from opensearchpy import OpenSearch, RequestsHttpConnection, AWSV4SignerAuth

bedrock = boto3.client("bedrock-runtime")
session = boto3.Session()
credentials = session.get_credentials()
region = session.region_name
auth = AWSV4SignerAuth(credentials, region, "aoss")

os_client = OpenSearch(
    hosts=[{"host": "<opensearch-endpoint>", "port": 443}],
    http_auth=auth,
    use_ssl=True,
    connection_class=RequestsHttpConnection,
)

EMBEDDING_MODEL_ID = "amazon.titan-embed-text-v2:0"
LLM_MODEL_ID = "anthropic.claude-3-sonnet-20240229-v1:0"
INDEX_NAME = "rag-vectors"
TOKEN_LIMIT = 4096


def get_embedding(text):
    resp = bedrock.invoke_model(
        modelId=EMBEDDING_MODEL_ID,
        body=json.dumps({"inputText": text}),
    )
    return json.loads(resp["body"].read())["embedding"]


def extract_claims(event):
    claims = event["requestContext"]["authorizer"]["claims"]
    return {
        "org_id": claims["custom:org_id"],
        "dept_id": claims["custom:dept_id"],
        "roles": [r.strip() for r in claims["custom:roles"].split(",")],
        "sub": claims["sub"],
    }


def pre_filtered_search(query_vector, claims, k=5):
    """kNN search with access metadata pre-filter."""
    body = {
        "size": k,
        "query": {
            "knn": {
                "embedding": {
                    "vector": query_vector,
                    "k": k,
                    "filter": {
                        "bool": {
                            "must": [
                                {"term": {"access.org_id": claims["org_id"]}},
                            ],
                            "should": [
                                {"term": {"access.dept_id": claims["dept_id"]}},
                                {"terms": {"access.roles": claims["roles"]}},
                                {"term": {"access.visibility": "all"}},
                            ],
                            "minimum_should_match": 1,
                        }
                    },
                }
            }
        },
        "_source": [
            "text", "source", "chunk_id", "page",
            "access.org_id", "access.dept_id", "access.roles", "access.visibility",
        ],
    }
    return os_client.search(index=INDEX_NAME, body=body)


def double_check_access(hit, claims):
    """Second-layer verification: confirm chunk access matches user claims."""
    access = hit["_source"].get("access", {})
    if access.get("org_id") != claims["org_id"]:
        return False
    if access.get("visibility") == "all":
        return True
    if access.get("dept_id") == claims["dept_id"]:
        return True
    if set(access.get("roles", [])) & set(claims["roles"]):
        return True
    return False


def build_prompt(query, chunks):
    """Assemble system prompt with numbered citation context."""
    context_parts = []
    token_count = 0
    for i, chunk in enumerate(chunks, 1):
        ref = f"[{i}] (Source: {chunk['source']}, Page: {chunk['page']})"
        block = f"{ref}\n{chunk['text']}"
        est_tokens = len(block.split()) + 10
        if token_count + est_tokens > TOKEN_LIMIT:
            break
        context_parts.append(block)
        token_count += est_tokens

    context = "\n\n".join(context_parts)
    system = (
        "You are a secure enterprise assistant. Answer ONLY using the provided context. "
        "Cite sources using [n] references. If the context is insufficient, say so."
    )
    user_msg = f"Context:\n{context}\n\nQuestion: {query}"
    return system, user_msg, chunks[: len(context_parts)]


def call_bedrock(system, user_msg):
    resp = bedrock.invoke_model(
        modelId=LLM_MODEL_ID,
        body=json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 1024,
            "temperature": 0.1,
            "system": system,
            "messages": [{"role": "user", "content": user_msg}],
        }),
    )
    return json.loads(resp["body"].read())["content"][0]["text"]


def handler(event, context):
    body = json.loads(event["body"])
    query = body["query"]
    k = body.get("max_results", 5)

    # 1. Extract access claims
    claims = extract_claims(event)

    # 2. Pre-filtered vector search
    query_vector = get_embedding(query)
    results = pre_filtered_search(query_vector, claims, k)

    # 3. Double-check access on each hit
    verified = []
    for hit in results["hits"]["hits"]:
        if double_check_access(hit, claims):
            src = hit["_source"]
            verified.append({
                "text": src["text"],
                "source": src["source"],
                "chunk_id": src["chunk_id"],
                "page": src.get("page", "N/A"),
            })

    if not verified:
        return {
            "statusCode": 200,
            "body": json.dumps({
                "answer": "No accessible documents found for your query.",
                "citations": [],
            }),
        }

    # 4. Build prompt with citations
    system, user_msg, used_chunks = build_prompt(query, verified)

    # 5. Call Bedrock
    answer = call_bedrock(system, user_msg)

    citations = [
        {"ref": f"[{i+1}]", "source": c["source"], "chunk_id": c["chunk_id"], "page": c["page"]}
        for i, c in enumerate(used_chunks)
    ]

    return {
        "statusCode": 200,
        "body": json.dumps({"answer": answer, "citations": citations}),
    }
```

---

## 3.6 Double-Check Access Match — Two-Layer Security

The retrieval pipeline enforces access control at two independent layers to ensure zero data leakage:

### Layer 1 — OpenSearch Pre-Filter (Query-Time)

The kNN search includes a `filter` clause that restricts candidate vectors before similarity scoring:

- `must`: chunk `org_id` matches user's `org_id`
- `should` (min 1): chunk `dept_id` matches, OR user holds a matching role, OR chunk is marked `visibility: all`

This ensures OpenSearch never returns vectors the user shouldn't see.

### Layer 2 — Lambda Post-Filter (Application-Time)

After OpenSearch returns results, `double_check_access()` re-verifies every chunk in application code:

| Check | Logic |
|-------|-------|
| Org match | `chunk.org_id == user.org_id` (hard requirement) |
| Visibility | If `all`, grant access immediately |
| Dept match | `chunk.dept_id == user.dept_id` |
| Role match | Intersection of `chunk.roles` and `user.roles` is non-empty |

### Why Two Layers?

| Concern | Layer 1 (OpenSearch) | Layer 2 (Lambda) |
|---------|---------------------|------------------|
| Performance | Reduces search space before kNN scoring | Negligible overhead |
| Defense in depth | Handles normal filtering | Catches edge cases, index lag, or filter bugs |
| Auditability | Implicit in query | Explicit, loggable per-chunk decision |
| Trust boundary | Infrastructure-level | Application-level |

If either layer denies access, the chunk is excluded. This guarantees that a misconfiguration in one layer cannot leak data.

---

## 3.7 Prompt Assembly & Context Builder

### Strategy

1. Chunks are numbered `[1]`, `[2]`, etc. with source metadata
2. A token budget (`TOKEN_LIMIT = 4096`) caps context size
3. The system prompt instructs the LLM to cite using `[n]` references and refuse to answer beyond provided context

### System Prompt

```
You are a secure enterprise assistant. Answer ONLY using the provided context.
Cite sources using [n] references. If the context is insufficient, say so.
```

### Token Limit Management

```python
def build_prompt(query, chunks):
    context_parts = []
    token_count = 0
    for i, chunk in enumerate(chunks, 1):
        ref = f"[{i}] (Source: {chunk['source']}, Page: {chunk['page']})"
        block = f"{ref}\n{chunk['text']}"
        est_tokens = len(block.split()) + 10
        if token_count + est_tokens > TOKEN_LIMIT:
            break
        context_parts.append(block)
        token_count += est_tokens

    context = "\n\n".join(context_parts)
    system = (
        "You are a secure enterprise assistant. Answer ONLY using the provided context. "
        "Cite sources using [n] references. If the context is insufficient, say so."
    )
    user_msg = f"Context:\n{context}\n\nQuestion: {query}"
    return system, user_msg, chunks[: len(context_parts)]
```

### Example Assembled Prompt

```
Context:
[1] (Source: Q3_Forecast.pdf, Page: 12)
Revenue projections indicate a 15% increase in Q3 based on current pipeline...

[2] (Source: Revenue_Model.xlsx, Page: 3)
The model assumes a 5% churn rate with 20% upsell on enterprise accounts...

Question: What is our Q3 revenue forecast?
```

---

## 3.8 LLM — Amazon Bedrock Configuration

### Model Selection

| Parameter | Value | Rationale |
|-----------|-------|-----------|
| Model | `anthropic.claude-3-sonnet-20240229-v1:0` | Balance of quality, speed, and cost |
| Temperature | `0.1` | Near-deterministic for factual enterprise answers |
| Max Tokens | `1024` | Sufficient for detailed answers with citations |
| API Version | `bedrock-2023-05-31` | Current Anthropic Bedrock API |

### Invocation Code

```python
def call_bedrock(system, user_msg):
    resp = bedrock.invoke_model(
        modelId="anthropic.claude-3-sonnet-20240229-v1:0",
        body=json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 1024,
            "temperature": 0.1,
            "system": system,
            "messages": [{"role": "user", "content": user_msg}],
        }),
    )
    return json.loads(resp["body"].read())["content"][0]["text"]
```

### Bedrock Access Setup

Ensure model access is enabled in the Bedrock console for:
- `amazon.titan-embed-text-v2:0` (embeddings)
- `anthropic.claude-3-sonnet-20240229-v1:0` (generation)

---

## 3.9 Cost Estimation

Estimated monthly costs for ~10,000 queries/month:

| Service | Unit | Est. Usage | Est. Cost/Month |
|---------|------|------------|-----------------|
| Cognito | MAU | 500 users | ~$2.75 (first 50K free tier) |
| API Gateway | Requests | 10,000 | ~$0.035 |
| Lambda | Invocations + Duration | 10,000 × ~3s | ~$0.50 |
| OpenSearch Serverless | OCU-hours | 2 OCU baseline | ~$350 |
| Bedrock — Titan Embed v2 | Input tokens | ~5M tokens | ~$0.10 |
| Bedrock — Claude Sonnet | Input + Output tokens | ~20M in / ~5M out | ~$100 |
| **Total** | | | **~$454/month** |

> Note: OpenSearch Serverless dominates cost. For lower-volume workloads, consider provisioned OpenSearch or alternative vector stores. Refer to the [AWS Pricing Calculator](https://calculator.aws/) for precise estimates.

---

## 3.10 AWS Services Summary

| Service | Role in Stage 3 | Key Configuration |
|---------|----------------|-------------------|
| Amazon Cognito | User authentication, JWT issuance | Custom claims: `org_id`, `dept_id`, `roles` |
| Amazon API Gateway | Request routing, JWT validation, throttling | Cognito authorizer, 100 req/s rate limit |
| AWS Lambda | Policy enforcement, orchestration | Python 3.12, 512MB memory, 30s timeout |
| Amazon OpenSearch Serverless | Pre-filtered kNN vector search | AOSS collection, vector index with access metadata |
| Amazon Bedrock — Titan Embed v2 | Query embedding | 1024-dim vectors |
| Amazon Bedrock — Claude 3 Sonnet | Response generation | Temperature 0.1, 1024 max tokens |
| Amazon CloudWatch | Logging and monitoring | Lambda logs, API Gateway access logs |
| AWS IAM | Service-to-service authorization | Least-privilege roles per Lambda |
