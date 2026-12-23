#!/bin/sh
# root로 시작했으면 볼륨 소유자(root 소유면 10001)로 내려가 다시 실행한다.
if [ "$(id -u)" = "0" ]; then
    uid=$(stat -c %u /app/db)
    gid=$(stat -c %g /app/db)
    [ "$uid" = "0" ] && uid=10001
    [ "$gid" = "0" ] && gid=$uid
    chown "$uid:$gid" /app/data
    chown -R "$uid:$gid" /app/db /app/data/chroma_db /app/.cache || exit 1
    export HOME=/tmp USER=app LOGNAME=app
    exec setpriv --reuid="$uid" --regid="$gid" --clear-groups /bin/sh "$0" "$@"
fi
# uvicorn(FastAPI)을 백그라운드로 먼저 기동 후 streamlit을 포그라운드로 실행.
# streamlit이 PID 1이 되어 컨테이너 수명을 관리한다.
python -c "from core.crypto import require_key; require_key()" || exit 1  # 키 없이 뜨지 않게
# API와 Streamlit이 벡터 DB를 공유하므로 Chroma 서버를 먼저 띄운다 (외부에 열지 않음).

# 죽으면 다시 띄운다. 컨테이너 수명은 PID 1인 streamlit이 정한다.
keep_alive() {
    while true; do
        "$@"
        echo "[start.sh] $1 종료 (code $?) — 3초 뒤 다시 시작" >&2
        sleep 3
    done
}
keep_alive chroma run --path "${CHROMA_PATH:-/app/data/chroma_db}" --host 127.0.0.1 --port "${CHROMA_PORT:-8000}" &
keep_alive uvicorn api.main:app --host 0.0.0.0 --port 8090 --workers 1 &
exec streamlit run app/main.py \
     --server.port=8501 \
     --server.address=0.0.0.0 \
     --server.headless=true \
     --server.fileWatcherType=none
