# Setup Guide

Step-by-step guide to recreate the entire DIL infrastructure from scratch.

## Prerequisites

- AWS Account with admin access
- AWS CLI configured
- Google Cloud project with Drive API enabled
- Google OAuth 2.0 credentials (Desktop app type)
- Node.js 20+ and Python 3.12+

## 1. S3 Buckets

### Data Bucket
```bash
aws s3 mb s3://dfl-gdrive-export-<ACCOUNT_ID> --region ap-south-1

# Enable encryption
aws s3api put-bucket-encryption --bucket dfl-gdrive-export-<ACCOUNT_ID> \
  --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'

# Block public access
aws s3api put-public-access-block --bucket dfl-gdrive-export-<ACCOUNT_ID> \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

# Enable versioning
aws s3api put-bucket-versioning --bucket dfl-gdrive-export-<ACCOUNT_ID> \
  --versioning-configuration Status=Enabled
```

### Dashboard Bucket (Static Website)
```bash
aws s3 mb s3://dfl-dashboard-<ACCOUNT_ID> --region ap-south-1
aws s3 website s3://dfl-dashboard-<ACCOUNT_ID> --index-document index.html

# Public read policy for static hosting
aws s3api put-bucket-policy --bucket dfl-dashboard-<ACCOUNT_ID> --policy '{
  "Version":"2012-10-17",
  "Statement":[{
    "Sid":"PublicRead","Effect":"Allow","Principal":"*",
    "Action":"s3:GetObject",
    "Resource":"arn:aws:s3:::dfl-dashboard-<ACCOUNT_ID>/*"
  }]
}'
```

## 2. Secrets Manager

Store Google OAuth credentials:
```bash
# Client credentials
aws secretsmanager create-secret --name google-drive-export/client-credentials \
  --secret-string '{"client_id":"<GOOGLE_CLIENT_ID>","client_secret":"<GOOGLE_CLIENT_SECRET>","redirect_uris":["urn:ietf:wg:oauth:2.0:oob"]}' \
  --region ap-south-1

# OAuth token (obtain via Google OAuth flow first)
aws secretsmanager create-secret --name google-drive-export/oauth-token \
  --secret-string '{"access_token":"<TOKEN>","refresh_token":"<REFRESH_TOKEN>","token_uri":"https://oauth2.googleapis.com/token","expiry":"<EXPIRY>"}' \
  --region ap-south-1
```

## 3. DynamoDB

```bash
aws dynamodb create-table --table-name dfl-dedup-table \
  --attribute-definitions AttributeName=content_hash,AttributeType=S \
  --key-schema AttributeName=content_hash,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST --region ap-south-1

# Enable PITR
aws dynamodb update-continuous-backups --table-name dfl-dedup-table \
  --point-in-time-recovery-specification PointInTimeRecoveryEnabled=true \
  --region ap-south-1
```

## 4. IAM Role

```bash
# Create role
aws iam create-role --role-name dfl-gdrive-lambda-role \
  --assume-role-policy-document '{
    "Version":"2012-10-17",
    "Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]
  }'

# Attach policies (see iam/iam-policy.json for full policy)
aws iam put-role-policy --role-name dfl-gdrive-lambda-role \
  --policy-name dfl-gdrive-lambda-policy \
  --policy-document file://iam/iam-policy.json
```

Required permissions:
- S3: GetObject, PutObject, DeleteObject, ListBucket
- Secrets Manager: GetSecretValue
- DynamoDB: GetItem, PutItem, DeleteItem, Scan
- Glue: StartJobRun, GetJobRun
- Lambda: InvokeFunction
- CloudWatch Logs: CreateLogGroup, CreateLogStream, PutLogEvents
- EventBridge: PutRule, PutTargets

## 5. Cognito

```bash
# Create user pool
aws cognito-idp create-user-pool --pool-name dfl-users \
  --auto-verified-attributes email \
  --schema '[{"Name":"email","Required":true},{"Name":"custom:team","Mutable":true,"AttributeDataType":"String"}]' \
  --region ap-south-1

# Create app client (note the ClientId)
aws cognito-idp create-user-pool-client \
  --user-pool-id <POOL_ID> \
  --client-name dfl-dashboard \
  --explicit-auth-flows ALLOW_USER_PASSWORD_AUTH ALLOW_REFRESH_TOKEN_AUTH \
  --region ap-south-1

# Create users
aws cognito-idp admin-create-user --user-pool-id <POOL_ID> \
  --username <EMAIL> \
  --user-attributes Name=email,Value=<EMAIL> Name=custom:team,Value=admin \
  --temporary-password <TEMP_PASSWORD> --region ap-south-1
```

Teams: `admin`, `security`, `engineering`, `finance`, `hr`, `marketing`, `sales`, `operations`, `legal`

## 6. Lambda Functions

### G-Drive Export (Path 1)
```bash
cd lambdas/gdrive-export && npm install && zip -r function.zip .
aws lambda create-function --function-name google-drive-to-s3-export \
  --runtime nodejs20.x --handler handler.handler \
  --role arn:aws:iam::<ACCOUNT_ID>:role/dfl-gdrive-lambda-role \
  --zip-file fileb://function.zip \
  --timeout 900 --memory-size 512 \
  --environment "Variables={CREDS_SECRET=google-drive-export/client-credentials,TOKEN_SECRET=google-drive-export/oauth-token,S3_BUCKET_NAME=dfl-gdrive-export-<ACCOUNT_ID>}" \
  --region ap-south-1
```

### Transit Processor (Path 2)
```bash
cd /tmp && mkdir transit-pkg && cd transit-pkg
pip install google-api-python-client google-auth openpyxl pypdf python-docx python-pptx -t .
cp lambdas/transit/transit_processor.py .
zip -r function.zip .
aws lambda create-function --function-name dfl-transit-processor \
  --runtime python3.12 --handler transit_processor.handler \
  --role arn:aws:iam::<ACCOUNT_ID>:role/dfl-gdrive-lambda-role \
  --zip-file fileb://function.zip \
  --timeout 900 --memory-size 1024 \
  --environment "Variables={LANDING_BUCKET=dfl-gdrive-export-<ACCOUNT_ID>,CREDS_SECRET=google-drive-export/client-credentials,TOKEN_SECRET=google-drive-export/oauth-token}" \
  --region ap-south-1
```

### API Handler
```bash
zip api_handler.zip lambdas/api/api_handler.py
aws lambda create-function --function-name dfl-api \
  --runtime python3.12 --handler api_handler.handler \
  --role arn:aws:iam::<ACCOUNT_ID>:role/dfl-gdrive-lambda-role \
  --zip-file fileb://api_handler.zip \
  --timeout 120 --memory-size 256 \
  --environment "Variables={LANDING_BUCKET=dfl-gdrive-export-<ACCOUNT_ID>}" \
  --region ap-south-1
```

### Glue Trigger
```bash
# Small bridge Lambda that starts the Glue job
aws lambda create-function --function-name dfl-glue-trigger \
  --runtime python3.12 --handler index.handler \
  --role arn:aws:iam::<ACCOUNT_ID>:role/dfl-gdrive-lambda-role \
  --zip-file fileb://glue-trigger.zip \
  --timeout 30 --memory-size 128 --region ap-south-1
```

## 7. Glue ETL Job

```bash
# Upload script
aws s3 cp glue/glue_preprocessing.py s3://dfl-gdrive-export-<ACCOUNT_ID>/glue-scripts/

# Create job
aws glue create-job --name dfl-preprocessing \
  --role dfl-glue-preprocessing-role \
  --command '{"Name":"pythonshell","ScriptLocation":"s3://dfl-gdrive-export-<ACCOUNT_ID>/glue-scripts/glue_preprocessing.py","PythonVersion":"3.9"}' \
  --default-arguments '{"--additional-python-modules":"openpyxl,easyocr,beautifulsoup4,pypdf,python-docx,python-pptx,xlrd,striprtf,extract-msg,chardet"}' \
  --max-capacity 1.0 --timeout 60 --max-retries 1 \
  --glue-version "3.0" --region ap-south-1
```

## 8. API Gateway

```bash
# Create HTTP API
aws apigatewayv2 create-api --name dfl-api \
  --protocol-type HTTP --region ap-south-1

# Add Cognito JWT authorizer
aws apigatewayv2 create-authorizer --api-id <API_ID> \
  --authorizer-type JWT --name cognito-auth \
  --identity-source '$request.header.Authorization' \
  --jwt-configuration '{"Audience":["<COGNITO_CLIENT_ID>"],"Issuer":"https://cognito-idp.ap-south-1.amazonaws.com/<POOL_ID>"}'

# Add routes (all point to dfl-api Lambda)
# GET /api/files/raw, GET /api/files/landing, GET /api/files/quarantine
# POST /api/pipeline/trigger, POST /api/pipeline/transit
# GET /api/pipeline/status, GET /api/analytics, GET /api/health

# CORS
aws apigatewayv2 update-api --api-id <API_ID> \
  --cors-configuration '{"AllowOrigins":["http://dfl-dashboard-<ACCOUNT_ID>.s3-website.ap-south-1.amazonaws.com"],"AllowMethods":["GET","POST","OPTIONS"],"AllowHeaders":["authorization","content-type"]}'
```

## 9. EventBridge Rules

```bash
# Auto-trigger Glue when files land in Raw Zone
aws events put-rule --name dfl-s3-to-glue-trigger \
  --event-pattern '{"source":["aws.s3"],"detail-type":["Object Created"],"detail":{"bucket":{"name":["dfl-gdrive-export-<ACCOUNT_ID>"]},"object":{"key":[{"prefix":"google-drive-export/"}]}}}' \
  --region ap-south-1

aws events put-targets --rule dfl-s3-to-glue-trigger \
  --targets '[{"Id":"glue-trigger","Arn":"arn:aws:lambda:ap-south-1:<ACCOUNT_ID>:function:dfl-glue-trigger"}]' \
  --region ap-south-1
```

## 10. Deploy Dashboard

```bash
aws s3 cp frontend/index.html s3://dfl-dashboard-<ACCOUNT_ID>/ --content-type text/html
```

Dashboard URL: `http://dfl-dashboard-<ACCOUNT_ID>.s3-website.ap-south-1.amazonaws.com`

## Verification

1. Login to dashboard with Cognito credentials
2. Run Path 2 (Transit) — should process G-Drive files
3. Check Landing Zone — processed JSON files should appear
4. Check Profiling Reports — overall + per-file reports
5. Run Path 1 (Storage) — files go to Raw Zone, Glue auto-triggers
