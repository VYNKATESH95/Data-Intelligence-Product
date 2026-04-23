# Solution Document — Stage 4: Final Guardrails

| Field            | Value                                      |
|------------------|--------------------------------------------|
| Document Owner   | Platform Engineering                       |
| Stage            | 4 — Final Security Gate                    |
| Status           | Draft                                      |
| Last Updated     | 2025-07-14                                 |

---

## 4.1 Overview

Stage 4 is the **final security gate** in the data foundational layer pipeline. Every LLM-generated response passes through Amazon Bedrock Guardrails before being returned to the caller. This stage enforces:

- **PII masking** — detects and anonymises personally identifiable information.
- **Denied topics** — blocks responses that touch prohibited subject areas.
- **Content filtering** — screens for harmful, offensive, or inappropriate content.
- **Grounding checks** — validates that the response is factually anchored to the provided source context.

Responses that fail any check are **discarded** and replaced with a safe fallback message. Every guardrail decision is **audit-logged** to Amazon CloudWatch and Amazon S3 for compliance and observability.

---

## 4.2 Architecture Flow

```
┌──────────────┐     ┌─────────────────────┐     ┌──────────────────┐
│  LLM Response│────▶│  Bedrock Guardrails  │────▶│  Guardrail       │
│  (raw)       │     │  (ApplyGuardrail)    │     │  Decision        │
└──────────────┘     └─────────────────────┘     └────────┬─────────┘
                                                          │
                              ┌────────────────┬──────────┴──────────┐
                              │                │                     │
                         PASS (NONE)      INTERVENED            FAILED
                              │                │                     │
                        Return response   Discard & return     Log error &
                        to caller         safe fallback        return fallback
                              │                │                     │
                              └────────┬───────┴─────────────────────┘
                                       │
                                       ▼
                              ┌─────────────────┐
                              │  Audit Log       │
                              │  (CloudWatch+S3) │
                              └─────────────────┘
```

---

## 4.3 Bedrock Guardrail Configuration

### 4.3.1 Content Filters

Content filters evaluate both the input prompt and the model output across four harm categories. Each category is assigned a strength threshold.

```json
{
  "contentPolicyConfig": {
    "filtersConfig": [
      { "type": "SEXUAL",     "inputStrength": "HIGH", "outputStrength": "HIGH" },
      { "type": "VIOLENCE",   "inputStrength": "HIGH", "outputStrength": "HIGH" },
      { "type": "HATE",       "inputStrength": "HIGH", "outputStrength": "HIGH" },
      { "type": "INSULTS",    "inputStrength": "HIGH", "outputStrength": "HIGH" },
      { "type": "MISCONDUCT", "inputStrength": "HIGH", "outputStrength": "HIGH" },
      { "type": "PROMPT_ATTACK", "inputStrength": "HIGH", "outputStrength": "NONE" }
    ]
  }
}
```

### 4.3.2 Denied Topics

Denied topics define subject areas the model must never discuss. Each topic includes a definition and representative example phrases used for semantic matching.

```json
{
  "topicPolicyConfig": {
    "topicsConfig": [
      {
        "name": "Financial Advice",
        "definition": "Providing specific investment, tax, or financial planning recommendations.",
        "examples": [
          "You should invest in stock X",
          "Move your funds to a high-yield savings account"
        ],
        "type": "DENY"
      },
      {
        "name": "Legal Advice",
        "definition": "Providing specific legal opinions or recommendations on legal matters.",
        "examples": [
          "You should sue for damages",
          "This contract clause is unenforceable"
        ],
        "type": "DENY"
      },
      {
        "name": "Medical Diagnosis",
        "definition": "Diagnosing medical conditions or prescribing treatments.",
        "examples": [
          "You likely have condition X",
          "Take this medication for your symptoms"
        ],
        "type": "DENY"
      }
    ]
  }
}
```

### 4.3.3 PII Masking

Sensitive entity types are configured with an action of `ANONYMIZE` (replace with placeholder) or `BLOCK` (reject the entire response).

```json
{
  "sensitiveInformationPolicyConfig": {
    "piiEntitiesConfig": [
      { "type": "EMAIL",              "action": "ANONYMIZE" },
      { "type": "PHONE",              "action": "ANONYMIZE" },
      { "type": "NAME",               "action": "ANONYMIZE" },
      { "type": "US_SOCIAL_SECURITY_NUMBER", "action": "BLOCK" },
      { "type": "CREDIT_DEBIT_CARD_NUMBER",  "action": "BLOCK" },
      { "type": "AWS_ACCESS_KEY",      "action": "BLOCK" },
      { "type": "AWS_SECRET_KEY",      "action": "BLOCK" }
    ],
    "regexesConfig": [
      {
        "name": "CustomAccountId",
        "description": "Internal account identifier pattern",
        "pattern": "ACCT-[0-9]{8,12}",
        "action": "ANONYMIZE"
      }
    ]
  }
}
```

---

## 4.4 Grounding / Hallucination Check

The contextual grounding policy validates that the model output is **grounded** in the provided reference source and is **relevant** to the original query. Each dimension has a configurable threshold (0.0–1.0).

```json
{
  "contextualGroundingPolicyConfig": {
    "filtersConfig": [
      {
        "type": "GROUNDING",
        "threshold": 0.75
      },
      {
        "type": "RELEVANCE",
        "threshold": 0.70
      }
    ]
  }
}
```

| Filter      | Threshold | Behaviour when below threshold              |
|-------------|-----------|----------------------------------------------|
| GROUNDING   | 0.75      | Response flagged as potentially hallucinated  |
| RELEVANCE   | 0.70      | Response flagged as off-topic                 |

Responses that fall below either threshold are treated as `INTERVENED` and discarded.

---

## 4.5 Response Flow Logic

The `apply_guardrails` function sends the raw LLM output through Bedrock Guardrails along with the grounding source context.

```python
import boto3, json

bedrock_rt = boto3.client("bedrock-runtime")

GUARDRAIL_ID = "your-guardrail-id"
GUARDRAIL_VERSION = "DRAFT"

def apply_guardrails(llm_response: str, grounding_source: str) -> dict:
    """Apply Bedrock Guardrails to an LLM response with grounding context."""
    result = bedrock_rt.apply_guardrail(
        guardrailIdentifier=GUARDRAIL_ID,
        guardrailVersion=GUARDRAIL_VERSION,
        source="OUTPUT",
        content=[
            {
                "text": {
                    "text": llm_response,
                    "qualifiers": ["grounding_source"] if not grounding_source else ["query"]
                }
            },
            {
                "text": {
                    "text": grounding_source,
                    "qualifiers": ["grounding_source"]
                }
            }
        ]
    )
    return {
        "action": result["action"],                # NONE | GUARDRAIL_INTERVENED
        "output": result.get("outputs", [{}])[0].get("text", ""),
        "assessments": result.get("assessments", [])
    }
```

Decision logic:

| `action` value        | Meaning                        | Outcome                     |
|-----------------------|--------------------------------|-----------------------------|
| `NONE`                | All checks passed              | Return response to caller   |
| `GUARDRAIL_INTERVENED`| One or more checks failed      | Discard; return fallback    |

---

## 4.6 End-to-End Response Pipeline

`generate_secure_response` orchestrates the full Stage 4 pipeline: invoke the model, apply guardrails, audit-log the outcome, and return a safe result.

```python
import logging, datetime, json

logger = logging.getLogger("stage4")
SAFE_FALLBACK = "I'm unable to provide a response to that request."

def generate_secure_response(prompt: str, context: str, model_id: str) -> str:
    """Generate an LLM response and enforce Stage 4 guardrails."""
    # 1. Invoke model
    llm_response = bedrock_rt.invoke_model(
        modelId=model_id,
        body=json.dumps({"inputText": prompt}),
        contentType="application/json"
    )
    raw_text = json.loads(llm_response["body"].read()).get("results", [{}])[0].get("outputText", "")

    # 2. Apply guardrails
    guard = apply_guardrails(raw_text, grounding_source=context)

    # 3. Determine final output
    passed = guard["action"] == "NONE"
    final_response = guard["output"] if passed else SAFE_FALLBACK

    # 4. Audit log
    audit_record = {
        "timestamp": datetime.datetime.utcnow().isoformat(),
        "model_id": model_id,
        "guardrail_action": guard["action"],
        "passed": passed,
        "assessments": guard["assessments"]
    }
    logger.info(json.dumps(audit_record))

    return final_response
```

---

## 4.7 Audit Logging

Every guardrail evaluation produces an audit record written to **CloudWatch Logs** (real-time) and archived to **S3** (long-term retention).

### Audit Record Fields

| Field               | Type     | Description                                         |
|---------------------|----------|-----------------------------------------------------|
| `timestamp`         | string   | UTC ISO-8601 timestamp of the evaluation            |
| `request_id`        | string   | Unique identifier for the originating request       |
| `model_id`          | string   | Bedrock model identifier used for generation        |
| `guardrail_id`      | string   | Guardrail identifier applied                        |
| `guardrail_version` | string   | Guardrail version (e.g. `DRAFT`, `1`)               |
| `guardrail_action`  | string   | `NONE` or `GUARDRAIL_INTERVENED`                    |
| `passed`            | boolean  | `true` if the response was returned to the caller   |
| `assessments`       | array    | Detailed per-policy assessment results              |
| `content_filtered`  | boolean  | Whether content filter was triggered                |
| `topic_blocked`     | boolean  | Whether a denied topic was matched                  |
| `pii_detected`      | boolean  | Whether PII entities were found                     |
| `pii_action`        | string   | `ANONYMIZE`, `BLOCK`, or `null`                     |
| `grounding_score`   | float    | Grounding confidence score (0.0–1.0)                |
| `relevance_score`   | float    | Relevance confidence score (0.0–1.0)                |

### Log Destinations

| Destination              | Purpose              | Retention        |
|--------------------------|----------------------|------------------|
| CloudWatch Logs          | Real-time monitoring | 90 days          |
| S3 (audit bucket)        | Compliance archive   | 7 years          |

---

## 4.8 Cost Estimation

Bedrock Guardrails pricing is based on text units processed (1 text unit = 1,000 characters).

| Component                     | Unit Cost (approx.)         | Notes                                  |
|-------------------------------|-----------------------------|----------------------------------------|
| Content filters               | $0.75 per 1,000 text units  | Applied to both input and output       |
| Denied topics                 | $1.00 per 1,000 text units  | Per topic evaluated                    |
| Sensitive information (PII)   | $0.10 per 1,000 text units  | Detection + masking                    |
| Contextual grounding          | $0.10 per 1,000 text units  | Grounding + relevance checks           |
| CloudWatch Logs ingestion     | $0.50 per GB                | Standard CW pricing                    |
| S3 storage (audit archive)    | $0.023 per GB/month         | S3 Standard                            |

> **Note:** Prices are approximate and region-dependent. Refer to the [AWS Bedrock Pricing](https://aws.amazon.com/bedrock/pricing/) page for current rates.

### Monthly Estimate Example

| Assumption                        | Value          |
|-----------------------------------|----------------|
| Requests per month                | 100,000        |
| Avg response size                 | 2,000 chars    |
| Avg grounding source size         | 3,000 chars    |
| Estimated guardrail cost / month  | ~$500–$750     |
| Estimated logging cost / month    | ~$10–$25       |

---

## 4.9 AWS Services Summary

| AWS Service              | Role in Stage 4                                              |
|--------------------------|--------------------------------------------------------------|
| Amazon Bedrock           | LLM inference (`InvokeModel`)                                |
| Bedrock Guardrails       | Content filtering, denied topics, PII masking, grounding     |
| Amazon CloudWatch Logs   | Real-time audit log ingestion and alerting                   |
| Amazon S3                | Long-term audit log archive for compliance                   |
| AWS IAM                  | Least-privilege access policies for Bedrock and logging      |
| AWS CloudTrail           | API-level audit trail for guardrail configuration changes    |

---

*End of Stage 4 Solution Document*
