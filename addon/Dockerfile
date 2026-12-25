FROM alpine:3.20
RUN apk add --no-cache python3 ffmpeg tzdata
WORKDIR /app
COPY server.py config.json /app/
COPY static /app/static
COPY vendor /app/vendor
ENV TZ=Etc/UTC PM_DATA_DIR=/data
CMD ["sh", "-c", "[ -f /data/config.json ] || cp /app/config.json /data/config.json; exec python3 /app/server.py"]
