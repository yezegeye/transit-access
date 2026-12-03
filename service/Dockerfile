# Build from the repository root after ml/train.py has written ml/artifacts/:
#
#   docker build --provenance=false -f service/Dockerfile -t transit-access .
#   docker run -p 8080:8080 transit-access
#
# The same image runs on AWS Lambda: the Lambda Web Adapter extension turns
# Lambda invocations into HTTP requests to uvicorn on port 8080, and does
# nothing when the image runs anywhere else.
FROM python:3.12-slim

COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:0.9.1 /lambda-adapter /opt/extensions/lambda-adapter

WORKDIR /app
COPY service/requirements.txt service/requirements.txt
RUN pip install --no-cache-dir -r service/requirements.txt

COPY service/__init__.py service/app.py service/
# v1: the model ships inside the image, so an image tag pins one model version.
COPY ml/artifacts/model.joblib ml/artifacts/model_meta.json ml/artifacts/tract_features.csv model/

ENV MODEL_DIR=/app/model \
    PORT=8080 \
    AWS_LWA_PORT=8080 \
    AWS_LWA_READINESS_CHECK_PATH=/health \
    PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn service.app:app --host 0.0.0.0 --port ${PORT}"]
