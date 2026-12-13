FROM python:3.12-slim
WORKDIR /app
COPY election-news/collector.py election-news/reshet_server.py election-news/kan_public.py ./
RUN useradd --system --uid 10001 app
USER app
EXPOSE 3000
CMD ["python","-u","reshet_server.py"]
