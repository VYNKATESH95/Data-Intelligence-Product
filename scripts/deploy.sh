#!/bin/bash
# Deploy Google Drive to S3 Lambda
# Run this from the repo/Data_Foundational_Layer directory

set -e

REGION="ap-south-1"
FUNCTION_NAME="google-drive-to-s3-export"
ROLE_ARN="arn:aws:iam::<ACCOUNT_ID>:role/<LAMBDA_ROLE_NAME>"
S3_BUCKET="<YOUR_S3_BUCKET>"

# Step 1: Store secrets (run once)
# First run google-drive-to-s3.js locally to get token.json, then:
#
# aws secretsmanager create-secret \
#   --name google-drive-export/oauth-token \
#   --secret-string file://~/.config/google-docs-mcp/token.json \
#   --region $REGION
#
# aws secretsmanager create-secret \
#   --name google-drive-export/client-credentials \
#   --secret-string '{"client_id":"<ID>","client_secret":"<SECRET>"}' \
#   --region $REGION

# Step 2: Install deps and package
echo "Installing dependencies..."
npm ci --omit=dev

echo "Packaging Lambda..."
zip -r function.zip handler.mjs node_modules/ package.json

# Step 3: Create or update Lambda
if aws lambda get-function --function-name $FUNCTION_NAME --region $REGION 2>/dev/null; then
  echo "Updating existing Lambda..."
  aws lambda update-function-code \
    --function-name $FUNCTION_NAME \
    --zip-file fileb://function.zip \
    --region $REGION
else
  echo "Creating new Lambda..."
  aws lambda create-function \
    --function-name $FUNCTION_NAME \
    --runtime nodejs20.x \
    --handler handler.handler \
    --zip-file fileb://function.zip \
    --role $ROLE_ARN \
    --timeout 900 \
    --memory-size 512 \
    --environment "Variables={S3_BUCKET_NAME=$S3_BUCKET,CREDS_SECRET=google-drive-export/client-credentials,TOKEN_SECRET=google-drive-export/oauth-token}" \
    --region $REGION
fi

echo "Done!"
