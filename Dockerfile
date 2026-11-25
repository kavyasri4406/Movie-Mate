# Movie Shelf: one small Python server that serves the app and stores accounts.
FROM python:3.12-slim
WORKDIR /app
COPY . .
ENV DATA_DIR=/data PORT=8766
RUN mkdir -p /data
EXPOSE 8766
CMD ["python3", "server.py"]
