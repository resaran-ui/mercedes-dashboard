FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mbclient/ ./mbclient/

RUN mkdir -p /app/tokens && mkdir -p /app/icon-override
COPY mbclient/static/apple-touch-icon.png /app/icon-override/apple-touch-icon.png

ENV MBCLIENT_STORE=tokens/account.json
ENV MBCLIENT_CRED_STORE=tokens/credentials.json

EXPOSE 8000

CMD ["uvicorn", "mbclient.api:app", "--host", "0.0.0.0", "--port", "8000"]
