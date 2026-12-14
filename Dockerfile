# syntax=docker/dockerfile:1
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE} AS build
WORKDIR /build
RUN python -m venv /opt/memoramum && python -m venv /opt/build
ENV PATH="/opt/memoramum/bin:${PATH}"
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && /opt/build/bin/pip install --no-cache-dir setuptools==80.9.0 wheel==0.45.1
COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN /opt/build/bin/pip wheel --no-cache-dir --no-build-isolation --no-deps --wheel-dir /wheels . \
    && pip install --no-cache-dir --no-deps /wheels/memoramum-*.whl \
    && pip check

FROM ${PYTHON_IMAGE} AS runtime
# Apply Debian point fixes published since the Python image was built.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get -y upgrade \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 10001 memoramum \
    && useradd --system --uid 10001 --gid memoramum --no-create-home memoramum
COPY --from=build /opt/memoramum /opt/memoramum
ENV PATH="/opt/memoramum/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
USER 10001:10001
EXPOSE 8385 8386
CMD ["memoramum-api"]
