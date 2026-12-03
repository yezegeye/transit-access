#!/usr/bin/env bash
# Point the transit-access Lambda function at IMAGE_URI, creating the function
# and its URL on the first run. Prints the URL on stdout. Used by ml.yml:
#
#   IMAGE_URI=<account>.dkr.ecr.<region>.amazonaws.com/transit-access:<sha> \
#   LAMBDA_ROLE_ARN=arn:aws:iam::<account>:role/transit-access-lambda infra/aws/deploy.sh
set -euo pipefail

: "${IMAGE_URI:?}" "${LAMBDA_ROLE_ARN:?}"
NAME=${NAME:-transit-access}
export AWS_PAGER=""

if aws lambda get-function --function-name "$NAME" >/dev/null 2>&1; then
  aws lambda update-function-code --function-name "$NAME" --image-uri "$IMAGE_URI" >/dev/null
else
  aws lambda create-function --function-name "$NAME" --package-type Image \
    --code ImageUri="$IMAGE_URI" --role "$LAMBDA_ROLE_ARN" \
    --architectures x86_64 --memory-size 1024 --timeout 30 >/dev/null
  aws lambda wait function-active-v2 --function-name "$NAME"
fi
aws lambda wait function-updated-v2 --function-name "$NAME"

# The URL is private: auth type AWS_IAM means Lambda rejects (403, unbilled)
# any request not signed by an identity in this account with permission to
# invoke it. Nobody outside the account can run the function or add to the bill.
if aws lambda get-function-url-config --function-name "$NAME" >/dev/null 2>&1; then
  aws lambda update-function-url-config --function-name "$NAME" --auth-type AWS_IAM >/dev/null
else
  aws lambda create-function-url-config --function-name "$NAME" --auth-type AWS_IAM >/dev/null
fi
aws lambda get-function-url-config --function-name "$NAME" --query FunctionUrl --output text
