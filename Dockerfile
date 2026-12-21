FROM python:3.13-slim
WORKDIR /app
RUN useradd --create-home bot && mkdir /state && chown bot /state
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir ".[crypto,web]"
COPY config ./config
USER bot
ENTRYPOINT ["ats", "--state", "/state"]
CMD ["status"]
