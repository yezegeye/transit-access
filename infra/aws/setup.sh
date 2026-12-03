#!/usr/bin/env bash
# One-time AWS setup for deploying the transit access API from GitHub Actions.
# Run it yourself, once, with AWS credentials that can create IAM roles:
#
#   AWS_REGION=us-east-1 GITHUB_REPO=owner/transit-access ALERT_EMAIL=you@example.com \
#     infra/aws/setup.sh
#
# Creates (skipping anything that already exists):
#   - ECR repository  transit-access, keeping the 10 newest images, readable by Lambda
#   - IAM OIDC provider for GitHub Actions (token.actions.githubusercontent.com)
#   - IAM role transit-access-lambda: what the Lambda function runs as (logs only)
#   - IAM role transit-access-deploy: what GitHub Actions assumes via OIDC, only
#     from pushes to main of GITHUB_REPO; may push to that ECR repository and
#     create/update the transit-access Lambda function and call its private URL
#     (for the post-deploy smoke test), nothing else
#   - AWS Budget transit-access-monthly: emails ALERT_EMAIL when the month's
#     actual or forecast spend passes $1 (an alert only; it stops nothing)
# The Lambda function and its private URL are created by the first deploy (ml.yml).
set -euo pipefail

: "${AWS_REGION:?set AWS_REGION, e.g. us-east-1}"
: "${GITHUB_REPO:?set GITHUB_REPO, e.g. owner/transit-access}"
: "${ALERT_EMAIL:?set ALERT_EMAIL, the address for the \$1 budget alert}"
NAME=${NAME:-transit-access}
export AWS_REGION AWS_PAGER=""

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
OIDC_ARN="arn:aws:iam::${ACCOUNT}:oidc-provider/token.actions.githubusercontent.com"
FUNCTION_ARN="arn:aws:lambda:${AWS_REGION}:${ACCOUNT}:function:${NAME}"
REPO_ARN="arn:aws:ecr:${AWS_REGION}:${ACCOUNT}:repository/${NAME}"
echo "account ${ACCOUNT}, region ${AWS_REGION}, repo ${GITHUB_REPO}"

# --- ECR ---------------------------------------------------------------------
if ! aws ecr describe-repositories --repository-names "$NAME" >/dev/null 2>&1; then
  aws ecr create-repository --repository-name "$NAME" \
    --image-scanning-configuration scanOnPush=true >/dev/null
  echo "created ECR repository ${NAME}"
fi
aws ecr put-lifecycle-policy --repository-name "$NAME" --lifecycle-policy-text '{
  "rules": [{"rulePriority": 1, "description": "keep the 10 newest images",
             "selection": {"tagStatus": "any", "countType": "imageCountMoreThan", "countNumber": 10},
             "action": {"type": "expire"}}]}' >/dev/null
aws ecr set-repository-policy --repository-name "$NAME" --policy-text '{
  "Version": "2012-10-17",
  "Statement": [{"Sid": "LambdaPull", "Effect": "Allow",
                 "Principal": {"Service": "lambda.amazonaws.com"},
                 "Action": ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]}]}' >/dev/null

# --- GitHub OIDC provider ------------------------------------------------------
if ! aws iam get-open-id-connect-provider --open-id-connect-provider-arn "$OIDC_ARN" >/dev/null 2>&1; then
  aws iam create-open-id-connect-provider --url https://token.actions.githubusercontent.com \
    --client-id-list sts.amazonaws.com \
    --thumbprint-list 6938fd4d98bab03faadb97b34396831e3780aea1 >/dev/null
  echo "created GitHub OIDC provider"
fi

# --- Lambda execution role -------------------------------------------------------
if ! aws iam get-role --role-name "${NAME}-lambda" >/dev/null 2>&1; then
  aws iam create-role --role-name "${NAME}-lambda" --assume-role-policy-document '{
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                   "Action": "sts:AssumeRole"}]}' >/dev/null
  aws iam attach-role-policy --role-name "${NAME}-lambda" \
    --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
  echo "created role ${NAME}-lambda"
fi
LAMBDA_ROLE_ARN=$(aws iam get-role --role-name "${NAME}-lambda" --query Role.Arn --output text)

# --- Deploy role for GitHub Actions ------------------------------------------------
# GitHub's OIDC token names the repository in its `sub` claim. Repositories
# with immutable subjects use owner and repo IDs (repo:owner@123/name@456),
# which survive renames; others use the plain name. Trust both forms, for
# pushes to main only. The prefix comes from GitHub's API when gh is available.
SUB_PREFIX="repo:${GITHUB_REPO}"
if command -v gh >/dev/null 2>&1; then
  SUB_PREFIX=$(gh api "repos/${GITHUB_REPO}/actions/oidc/customization/sub" \
                 --jq '.sub_claim_prefix // empty' 2>/dev/null || true)
  SUB_PREFIX=${SUB_PREFIX:-repo:${GITHUB_REPO}}
fi
echo "GitHub OIDC subject: ${SUB_PREFIX}:ref:refs/heads/main"
TRUST=$(cat <<JSON
{"Version": "2012-10-17",
 "Statement": [{"Effect": "Allow",
   "Principal": {"Federated": "${OIDC_ARN}"},
   "Action": "sts:AssumeRoleWithWebIdentity",
   "Condition": {
     "StringEquals": {"token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                      "token.actions.githubusercontent.com:sub": [
                        "${SUB_PREFIX}:ref:refs/heads/main",
                        "repo:${GITHUB_REPO}:ref:refs/heads/main"]}}}]}
JSON
)
if aws iam get-role --role-name "${NAME}-deploy" >/dev/null 2>&1; then
  aws iam update-assume-role-policy --role-name "${NAME}-deploy" --policy-document "$TRUST"
else
  aws iam create-role --role-name "${NAME}-deploy" --assume-role-policy-document "$TRUST" >/dev/null
  echo "created role ${NAME}-deploy"
fi
aws iam put-role-policy --role-name "${NAME}-deploy" --policy-name deploy --policy-document "$(cat <<JSON
{"Version": "2012-10-17",
 "Statement": [
  {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
  {"Effect": "Allow", "Resource": "${REPO_ARN}",
   "Action": ["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
              "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage",
              "ecr:GetDownloadUrlForLayer", "ecr:DescribeImages"]},
  {"Effect": "Allow", "Resource": "${FUNCTION_ARN}",
   "Action": ["lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:CreateFunction",
              "lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration",
              "lambda:GetFunctionUrlConfig", "lambda:CreateFunctionUrlConfig",
              "lambda:UpdateFunctionUrlConfig", "lambda:InvokeFunctionUrl",
              "lambda:InvokeFunction"]},
  {"Effect": "Allow", "Action": "iam:PassRole", "Resource": "${LAMBDA_ROLE_ARN}",
   "Condition": {"StringEquals": {"iam:PassedToService": "lambda.amazonaws.com"}}}]}
JSON
)"
DEPLOY_ROLE_ARN=$(aws iam get-role --role-name "${NAME}-deploy" --query Role.Arn --output text)

# --- Budget alert ------------------------------------------------------------------
# Budgets is a global service; its API lives in us-east-1.
if ! aws budgets describe-budget --region us-east-1 --account-id "$ACCOUNT" \
     --budget-name "${NAME}-monthly" >/dev/null 2>&1; then
  aws budgets create-budget --region us-east-1 --account-id "$ACCOUNT" --budget "{
      \"BudgetName\": \"${NAME}-monthly\", \"BudgetType\": \"COST\", \"TimeUnit\": \"MONTHLY\",
      \"BudgetLimit\": {\"Amount\": \"1\", \"Unit\": \"USD\"}}" \
    --notifications-with-subscribers "[
      {\"Notification\": {\"NotificationType\": \"ACTUAL\", \"ComparisonOperator\": \"GREATER_THAN\",
                        \"Threshold\": 100, \"ThresholdType\": \"PERCENTAGE\"},
       \"Subscribers\": [{\"SubscriptionType\": \"EMAIL\", \"Address\": \"${ALERT_EMAIL}\"}]},
      {\"Notification\": {\"NotificationType\": \"FORECASTED\", \"ComparisonOperator\": \"GREATER_THAN\",
                        \"Threshold\": 100, \"ThresholdType\": \"PERCENTAGE\"},
       \"Subscribers\": [{\"SubscriptionType\": \"EMAIL\", \"Address\": \"${ALERT_EMAIL}\"}]}]"
  echo "created \$1/month budget alert to ${ALERT_EMAIL}"
fi

cat <<EOT

Done. Give the workflow these (repository variables, not secrets: none is a credential):

  gh variable set AWS_REGION      --body ${AWS_REGION}
  gh variable set AWS_ROLE_ARN    --body ${DEPLOY_ROLE_ARN}
  gh variable set LAMBDA_ROLE_ARN --body ${LAMBDA_ROLE_ARN}

The next push to main deploys.
EOT
