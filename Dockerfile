FROM python:3.12-slim AS base
RUN useradd --create-home --uid 10001 eol
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY sim ./sim
COPY config ./config
RUN pip install --no-cache-dir .
USER eol
EXPOSE 8443
# certificates are mounted from a secret at /certs; Mongo URL from the environment
ENTRYPOINT ["eol", "serve", "--tls-dir", "/certs"]
CMD ["--mongo", "mongodb://mongo:27017/eol"]
