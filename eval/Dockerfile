FROM python:3.12-slim

WORKDIR /app
COPY eval/requirements.txt eval/requirements.txt
RUN pip install --no-cache-dir -r eval/requirements.txt

COPY eval/ eval/
COPY data/reference/semantic_definitions.yaml data/reference/semantic_definitions.yaml
# 조건 C는 에이전트 코드를 그대로 불러씀 (app/Dockerfile과 같은 방식)
COPY agent/ agent/
ENV PYTHONPATH=/app
ENTRYPOINT ["python", "eval/run_eval.py"]
