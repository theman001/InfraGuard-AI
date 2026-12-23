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
python -c "from core.crypto import require_key; require_key()" || exit 1  # 키 없이 뜨지 않게

# 벡터 DB는 컨테이너 안의 Chroma 서버 하나만 연다 (외부에 열지 않음. docker exec 스크립트도 이 서버를 쓴다).
# 죽으면 다시 띄운다. 컨테이너 수명은 PID 1인 웹 프로세스가 정한다.
keep_alive() {
    while true; do
        "$@"
        echo "[start.sh] $1 종료 (code $?) — 3초 뒤 다시 시작" >&2
        sleep 3
    done
}
keep_alive chroma run --path "${CHROMA_PATH:-/app/data/chroma_db}" --host 127.0.0.1 --port "${CHROMA_PORT:-8000}" &
exec python -m web  # 화면 8501 + /policy API 8090
