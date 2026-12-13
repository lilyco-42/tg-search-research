#!/usr/bin/env bash
# 一键部署 tgsearch（Rust 静态二进制）到板子。
#
# 设计前提：**板子不做编译**。本机交叉编译 aarch64-musl，只把 6.5 MiB 的
# 静态二进制和数据传过去。板子的 SD 卡只有 7.1 GiB，装 Rust toolchain
# 要 527 MiB，纯属浪费；而且交叉编译 43 秒，比板子本地编译快一个数量级。
#
# 用法：
#   ./deploy.sh                # 全量：编译 + 传二进制/前端/数据 + 重建索引 + 重启
#   ./deploy.sh --ui-only      # 只更新前端
#   ./deploy.sh --binary-only  # 只更新二进制（改排序逻辑时用）
#   ./deploy.sh --data         # 同时同步 tgsearch.db（采集中有更新时）
#   ./deploy.sh --thumbs       # 顺带同步缩略图缓存
set -euo pipefail

BOARD="${BOARD:-radxa@192.168.10.165}"
REMOTE="${REMOTE:-\$HOME/tgs}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
TARGET="aarch64-unknown-linux-musl"
BIN="$ROOT/rust/target/$TARGET/release/tgsearch"
DATA="${DATA:-$HOME/tgdata}"

say() { printf '\033[36m▸ %s\033[0m\n' "$*"; }
ok()  { printf '\033[32m✓ %s\033[0m\n' "$*"; }
warn(){ printf '\033[33m! %s\033[0m\n' "$*"; }

UI_ONLY=0
BIN_ONLY=0
SYNC_DATA=0
SYNC_THUMBS=0
for a in "$@"; do
  case "$a" in
    --ui-only)     UI_ONLY=1 ;;
    --binary-only) BIN_ONLY=1 ;;
    --data)        SYNC_DATA=1 ;;
    --thumbs)      SYNC_THUMBS=1 ;;
    -h|--help)     sed -n '2,18p' "$0"; exit 0 ;;
    *) warn "未知参数 $a" ;;
  esac
done

# ---------- 1. 前端 ----------
if [[ $UI_ONLY -eq 1 || ( $BIN_ONLY -eq 0 && $SYNC_DATA -eq 0 ) ]]; then
  say "构建前端"
  ( cd "$ROOT/web" && bunx tsc --noEmit && bun run build ) >/dev/null
  ok "前端：$(du -sh "$ROOT/web/dist" | cut -f1)"
fi

# ---------- 2. 二进制 ----------
if [[ $UI_ONLY -eq 0 ]]; then
  say "交叉编译 $TARGET"
  ( cd "$ROOT/rust" && cargo zigbuild --release --target "$TARGET" 2>&1 \
      | grep -E '^error' -A4 && exit 1 || true )
  [[ -f "$BIN" ]] || { echo "编译失败：$BIN 不存在"; exit 1; }
  ok "二进制 $(du -h "$BIN" | cut -f1)（静态链接）"
fi

say "准备远端目录"
ssh "$BOARD" "mkdir -p $REMOTE/{web,index,thumbs}"

# ---------- 3. 传前端 ----------
if [[ $UI_ONLY -eq 1 || ( $BIN_ONLY -eq 0 && $SYNC_DATA -eq 0 ) ]]; then
  say "同步前端"
  ssh "$BOARD" "rm -rf $REMOTE/web && mkdir -p $REMOTE/web"
  scp -qr "$ROOT"/web/dist/* "$BOARD:$REMOTE/web/"
  ok "前端已传输"
fi

# ---------- 4. 传二进制 ----------
if [[ $UI_ONLY -eq 0 ]]; then
  say "同步二进制"
  # 先停服务再覆盖：运行中的可执行文件不能被 scp 覆盖（ETXTBSY）
  ssh "$BOARD" "pkill -9 -x tgsearch 2>/dev/null || true; sleep 1; rm -f $REMOTE/tgsearch"
  scp -q "$BIN" "$BOARD:$REMOTE/tgsearch"
  ssh "$BOARD" "chmod +x $REMOTE/tgsearch"
  ok "二进制已传输"
fi

# ---------- 5. 数据 ----------
if [[ $SYNC_DATA -eq 1 ]]; then
  say "同步元数据库"
  # 用 sqlite3 backup 取一致快照，避免拷到半写状态
  SNAP="$(mktemp -d)/snap.db"
  python3 - "$DATA/tgsearch.db" "$SNAP" <<'PY'
import sqlite3, sys
s = sqlite3.connect(sys.argv[1]); d = sqlite3.connect(sys.argv[2])
s.backup(d); d.close(); s.close()
PY
  rsync -az --info=progress2 "$SNAP" "$BOARD:$REMOTE/tgsearch.db" | tail -1
  rm -rf "$(dirname "$SNAP")"
  ok "数据已传输"
fi

if [[ $SYNC_THUMBS -eq 1 ]]; then
  say "同步缩略图"
  rsync -a --include="*.jpg" --exclude="*" \
    "$DATA/thumbs/" "$BOARD:$REMOTE/thumbs/"
  ok "缩略图 $(ssh "$BOARD" "ls $REMOTE/thumbs | wc -l") 张"
fi

# ---------- 6. 重建索引 ----------
if [[ $BIN_ONLY -eq 0 && $SYNC_DATA -eq 1 ]] || [[ $UI_ONLY -eq 0 && $SYNC_DATA -eq 0 ]]; then
  say "重建索引（板子上执行）"
  ssh "$BOARD" "cd $REMOTE && TGSEARCH_DB=\$HOME/tgs/tgsearch.db \
    TGSEARCH_INDEX=\$HOME/tgs/index ./tgsearch index --rebuild 2>&1 | tail -2"
fi

# ---------- 7. 重启 ----------
say "重启服务"
ssh "$BOARD" "pkill -9 -x tgsearch 2>/dev/null || true; sleep 1
  cd $REMOTE
  export TGSEARCH_DB=\$HOME/tgs/tgsearch.db \
         TGSEARCH_INDEX=\$HOME/tgs/index \
         TGSEARCH_WEB=\$HOME/tgs/web \
         TGSEARCH_CACHE=\$HOME/tgs/thumbs \
         TGSEARCH_PORT=8080
  setsid nohup ./tgsearch serve > ~/tgs/serve.log 2>&1 < /dev/null &
  sleep 3
  curl -s --max-time 5 http://127.0.0.1:8080/api/health"

echo
IP=$(ssh "$BOARD" 'hostname -I' | awk '{print $1}')
ok "部署完成 → http://$IP:8080/"
