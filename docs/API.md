# API Documentation

Base URL: `https://<API_ID>.execute-api.ap-south-1.amazonaws.com`

All endpoints require `Authorization: Bearer <JWT>` header from Cognito.

## Endpoints

### Files

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/files/raw` | List raw zone files (Path 1 only) |
| GET | `/api/files/landing` | List landing zone files (merged: storage + transit) |
| GET | `/api/files/quarantine` | List quarantine files |
| GET | `/api/files/view?key=<s3_key>` | Get file content / presigned URL |

### Pipeline

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/pipeline/trigger` | Run Path 1 (G-Drive → Raw → Glue → Landing) |
| POST | `/api/pipeline/transit` | Run Path 2 (G-Drive → In-Memory → Landing Transit) |
| GET | `/api/pipeline/status` | Get Glue job run status |
| GET | `/api/pipeline/schedule` | Get EventBridge schedule status |

### Analytics

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/analytics` | Get profiling report data |

### Health

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/health` | Health check + authenticated user info |

---

## Data Isolation

Responses are filtered based on the authenticated user:

- **Admin**: Sees all files
- **Non-admin**: Sees only files where:
  - User email is in the file's `access_list`, OR
  - File's `dept_id` matches user's team, OR
  - User is the file owner
- **Restricted sensitivity**: Blocked for non-admin users

## Response: GET /api/files/landing

```json
{
  "files": [
    {
      "key": "landing-zone-transit/My Drive/DFL_Test/demo-files/Sales/Customer_Contacts.csv.json",
      "size": 3900,
      "last_modified": "2026-04-08T08:54:51+00:00",
      "processing_path": "transit"
    }
  ],
  "count": 14,
  "storage_count": 7,
  "transit_count": 7,
  "user": "<email>",
  "team": "<team>",
  "audit": {
    "granted": 14,
    "denied": 0
  }
}
```

## Response: POST /api/pipeline/transit

```json
{
  "status": "completed",
  "path": "transit",
  "user": "<email>",
  "result": {
    "statusCode": 200,
    "body": {
      "path": "transit",
      "user": "<email>",
      "processed": 7,
      "skipped": 1,
      "denied": 0,
      "total": 17,
      "results": [
        {
          "file": "Customer_Contacts.csv",
          "type": "csv",
          "words": 27,
          "pii": ["email", "phone"],
          "eda_type": "tabular"
        }
      ]
    }
  }
}
```

## Response: GET /api/health

```json
{
  "status": "healthy",
  "user_email": "<email>",
  "user_team": "<team>",
  "auth_method": "cognito_jwt"
}
```

## Authentication

JWT is obtained via Cognito `USER_PASSWORD_AUTH` flow:

```bash
aws cognito-idp initiate-auth \
  --auth-flow USER_PASSWORD_AUTH \
  --client-id <CLIENT_ID> \
  --auth-parameters USERNAME=<EMAIL>,PASSWORD=<PASSWORD> \
  --region ap-south-1
```

Use the `IdToken` from the response as the Bearer token.
