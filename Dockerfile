FROM python:3.13-slim
WORKDIR /srv
COPY app/ app/
ENV PORT=8000 DB_PATH=/data/booking.db
VOLUME ["/data"]
EXPOSE 8000
CMD ["python", "app/server.py"]
