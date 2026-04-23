#!/bin/bash
# Push to VYNKATESH95/Data-Intelligence-Product without affecting comprinno account
# Usage: ./scripts/git-push.sh [branch]

BRANCH="${1:-main}"
REPO="VYNKATESH95/Data-Intelligence-Product"
TOKEN_FILE="$HOME/.dil-token"

# Check token file exists
if [ ! -f "$TOKEN_FILE" ]; then
  echo "❌ Token file not found: $TOKEN_FILE"
  echo ""
  echo "Setup (one-time):"
  echo "  echo 'YOUR_GITHUB_PAT' > ~/.dil-token"
  echo "  chmod 600 ~/.dil-token"
  exit 1
fi

TOKEN=$(cat "$TOKEN_FILE")
REMOTE_URL="https://VYNKATESH95:${TOKEN}@github.com/${REPO}.git"

# Temporarily set remote, push, then restore
ORIGINAL_REMOTE=$(git remote get-url origin 2>/dev/null)

git remote set-url origin "$REMOTE_URL"
echo "🚀 Pushing to $REPO ($BRANCH)..."
git push -u origin "$BRANCH"
RESULT=$?

# Restore original remote (so token isn't stored in git config)
if [ -n "$ORIGINAL_REMOTE" ]; then
  git remote set-url origin "$ORIGINAL_REMOTE"
else
  git remote set-url origin "git@github.com:${REPO}.git"
fi

if [ $RESULT -eq 0 ]; then
  echo "✅ Pushed successfully to $BRANCH"
else
  echo "❌ Push failed"
fi
