#!/bin/zsh
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

DATA_DIR="${INDEXTTS2_VOICE_DATA_DIR:-$HOME/Library/Application Support/IndexTTS2 Voice Clone}"
LOG_FILE="$DATA_DIR/voice-clone/mac_app.log"
/bin/mkdir -p "$(dirname "$LOG_FILE")"

find_running_url() {
  for port in {8787..8797}; do
    /usr/bin/curl -fsS "http://127.0.0.1:${port}/api/config" >/dev/null 2>&1
    if [ $? -eq 0 ]; then
      echo "http://127.0.0.1:${port}"
      return 0
    fi
  done
  return 1
}

URL="$(find_running_url)"
if [ -n "$URL" ]; then
  /usr/bin/open "$URL"
  exit 0
fi

/usr/bin/nohup /usr/bin/python3 "$ROOT_DIR/mac_web_app.py" > "$LOG_FILE" 2>&1 &

for i in {1..40}; do
  URL="$(find_running_url)"
  if [ -n "$URL" ]; then
    /usr/bin/open "$URL"
    exit 0
  fi
  /bin/sleep 0.25
done

echo "启动失败，日志：$LOG_FILE"
/usr/bin/open "$LOG_FILE"
read "unused?按回车关闭窗口"
exit 1
