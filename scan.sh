#!/usr/bin/env bash
# =============================================================================
# scan.sh - 基于“纯真代理IP库”批量扫描代理，并保存到本地数据库
#
# 原理：
#   1. 把 纯真代理IP库.txt 中每行 (起始IP 结束IP 备注) 转成 `start-end` 形式
#      的 IP 段（scan 子命令的 ip_segs 支持 `a-b` 区间与单个 IP）。
#   2. 将 IP 段分批，逐批调用本项目 `scan` 子命令并发探测可用代理。
#   3. 扫描结果写入同一个 SQLite 数据库（--db，默认 proxy.db）。
#
# 注意：纯真代理IP库覆盖整个 IPv4 地址空间（约 42.9 亿个 IP），直接
# 全量扫描不现实。请通过下方 MAX_IPS / CIDR 前缀等参数限定扫描范围。
# =============================================================================
set -euo pipefail

# ---------------- 仓库根目录（脚本所在目录） ----------------
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

# ---------------- 可配置项（按需修改或用环境变量覆盖） ----------------
IPDB_7Z="${IPDB_7Z:-doc/纯真代理IP库.7z}"   # 7z 压缩包路径（相对仓库根）
IPDB_TXT="${IPDB_TXT:-}"                      # 已解压的 txt 路径；留空则自动从 7z 解压
WORK_DIR="${WORK_DIR:-.tmp_scan}"             # 中间文件目录
MAX_IPS="${MAX_IPS:-0}"                       # 0=不限；否则最多扫描多少个 IP（建议先小量试跑）
PORTS="${PORTS:-8080,3128,1080,8888,108,8000}" # 扫描端口，逗号分隔，支持 a-b 区间
PROTO="${PROTO:-http}"                        # 代理协议：http/https/socks4/socks5/socks5h
THREADS="${THREADS:-100}"                     # 并发线程数
TIMEOUT="${TIMEOUT:-6}"                       # 单个请求超时（秒）
URL="${URL:-https://www.baidu.com}"           # 可用性检测站点
DB="${DB:-proxy.db}"                          # 结果数据库文件
BATCH="${BATCH:-800}"                         # 每次 scan 调用的 IP 段数量（命令行长度限制）
CLI_ENV="${CLI_ENV:-}"                         # 显式指定命令行入口（如 "python -m BookerProxyTool"）；留空自动探测
# =============================================================================

log() { printf '[scan.sh] %s\n' "$*" >&2; }
die() { log "错误: $*"; exit 1; }

# ---------------- 探测命令行入口 ----------------
CLI=()   # 命令行入口，数组形式（可能含多个词，如 python -m BookerProxyTool）
if [[ -n "${CLI_ENV:-}" ]]; then
    # 允许用 CLI_ENV 显式指定，按空格拆分
    read -r -a CLI <<< "$CLI_ENV"
elif python -c 'import BookerProxyTool' 2>/dev/null; then
    CLI=(python -m BookerProxyTool)
elif command -v BookerProxyTool >/dev/null 2>&1; then
    CLI=(BookerProxyTool)
else
    die "未找到 BookerProxyTool 命令行入口。请先安装项目依赖（pip install -e .），或设置 CLI_ENV 环境变量。"
fi
log "使用 CLI: ${CLI[*]}"

# ---------------- 探测 7z ----------------
SEVENZ=""
for cand in 7z 7za "/d/Program Files/7z/7z" "/d/Program Files/Nox/bin/7za"; do
    if command -v "$cand" >/dev/null 2>&1 || [[ -x "$cand" ]]; then
        SEVENZ="$cand"; break
    fi
done

# ---------------- 确保 txt 可用 ----------------
mkdir -p "$WORK_DIR"
if [[ -z "$IPDB_TXT" ]]; then
    IPDB_TXT="$WORK_DIR/纯真代理IP库.txt"
fi
if [[ ! -f "$IPDB_TXT" ]]; then
    if [[ -z "$SEVENZ" || ! -f "$IPDB_7Z" ]]; then
        die "找不到 IP 库文件 $IPDB_TXT，且无法从 7z 解压（7z=$SEVENZ, 包=$IPDB_7Z）。"
    fi
    log "从 7z 解压 IP 库到 $IPDB_TXT ..."
    "$SEVENZ" e -y -o"$WORK_DIR" "$IPDB_7Z" >/dev/null
    # 7z 解压后文件名可能与存档内不一致，再找一遍 txt
    if [[ ! -f "$IPDB_TXT" ]]; then
        FOUND=$(find "$WORK_DIR" -maxdepth 1 -iname '*.txt' | head -n1)
        if [[ -z "$FOUND" ]]; then
            die "7z 解压后未找到 .txt 文件。"
        fi
        IPDB_TXT="$FOUND"
    fi
fi
log "IP 库文件: $IPDB_TXT"

# ---------------- 转换为 `start-end` IP 段列表（GBK 编码） ----------------
RANGES_FILE="$WORK_DIR/ranges.txt"
: > "$RANGES_FILE"

log "解析 IP 库，生成 IP 段列表（MAX_IPS=${MAX_IPS:-无限制}）..."
python - "$IPDB_TXT" "$RANGES_FILE" "$MAX_IPS" <<'PY'
import sys, ipaddress

def is_ip(s):
    try:
        ipaddress.ip_address(s); return True
    except ValueError:
        return False

src, dst, max_ips = sys.argv[1], sys.argv[2], int(sys.argv[3])
total_rows = 0
total_ips = 0
written_rows = 0
written_ips = 0
truncated = False

with open(src, 'r', encoding='gbk', errors='replace') as fin, \
     open(dst, 'w', encoding='utf-8') as fout:
    for line in fin:
        parts = line.split()
        if len(parts) < 2 or not is_ip(parts[0]) or not is_ip(parts[1]):
            continue
        total_rows += 1
        a = int(ipaddress.ip_address(parts[0]))
        b = int(ipaddress.ip_address(parts[1]))
        if a > b:
            a, b = b, a
        n = b - a + 1
        total_ips += n
        if max_ips > 0 and written_ips + n > max_ips:
            truncated = True
            break
        fout.write(f"{parts[0]}-{parts[1]}\n")
        written_rows += 1
        written_ips += n

sys.stderr.write(
    f"库中有效行 {total_rows}，覆盖 IP {total_ips:,}；"
    f"写入 {written_rows} 个 IP 段，共 {written_ips:,} 个 IP"
    + ("（已截断）" if truncated else "")
    + "\n"
)
PY

if [[ ! -s "$RANGES_FILE" ]]; then
    die "未生成任何 IP 段，请检查 IP 库或 MAX_IPS 设置。"
fi

RANGE_COUNT=$(wc -l < "$RANGES_FILE")
log "共 $RANGE_COUNT 个 IP 段，每批 $BATCH 个，约需 $(( (RANGE_COUNT + BATCH - 1) / BATCH )) 次 scan 调用。"

# ---------------- 分批调用 scan 子命令 ----------------
BATCH_FILE="$WORK_DIR/batch.txt"
n=0
batch_no=0
total_ok=0

while IFS= read -r range_line || [[ -n "$range_line" ]]; do
    [[ -z "$range_line" ]] && continue
    printf '%s\n' "$range_line" >> "$BATCH_FILE"
    n=$((n + 1))

    if [[ $n -lt $BATCH ]]; then
        continue
    fi

    batch_no=$((batch_no + 1))
    log "第 $batch_no 批：扫描 $n 个 IP 段 ..."
    mapfile -t RANGES < "$BATCH_FILE"
    "${CLI[@]}" scan "${RANGES[@]}" \
        -p "$PORTS" --proto "$PROTO" -t "$THREADS" \
        --timeout "$TIMEOUT" -u "$URL" --db "$DB" >&2 || \
        log "警告：第 $batch_no 批 scan 退出非零码，继续下一批"
    : > "$BATCH_FILE"
    n=0
done < "$RANGES_FILE"

# 处理最后一批不足的部分
if [[ -s "$BATCH_FILE" ]]; then
    batch_no=$((batch_no + 1))
    n=$(wc -l < "$BATCH_FILE")
    log "第 $batch_no 批（尾批）：扫描 $n 个 IP 段 ..."
    mapfile -t RANGES < "$BATCH_FILE"
    "${CLI[@]}" scan "${RANGES[@]}" \
        -p "$PORTS" --proto "$PROTO" -t "$THREADS" \
        --timeout "$TIMEOUT" -u "$URL" --db "$DB" >&2 || \
        log "警告：尾批 scan 退出非零码"
fi

log "全部完成。结果已保存到数据库：$DB"
log "查看入库代理：  python -c \"from BookerProxyTool import db
with db.get_session('$DB') as s:
    print('总数', db.count_proxies(s))
    [print(p.ip, p.port, p.latency) for p in list(db.all_proxies(s))[:20]]\""
