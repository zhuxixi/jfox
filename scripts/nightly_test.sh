#!/usr/bin/env bash
# 夜间全量测试 cronjob（GitHub #263）：每周二 09:00 由系统 crontab 触发。
# 跑全量 pytest，失败自动开/复用带 nightly-test-failure label 的 GitHub issue。
# 设计文档：docs/superpowers/specs/2026-07-28-nightly-fulltest-design.md
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REAL_HOME="$HOME"
LOG_DIR="$REAL_HOME/.jfox-nightly-test"
LOCK_FILE="/tmp/jfox-nightly-test.lock"
BACKUP_STATE="$REAL_HOME/.jfox-backup/state.json"
REPO_SLUG="zhuxixi/jfox"
ISSUE_LABEL="nightly-test-failure"
mkdir -p "$LOG_DIR"

DRY_RUN=0
KEEP_WORKTREE=0
NIGHTLY_REF=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --keep-worktree) KEEP_WORKTREE=1; shift ;;
    --ref)
      [[ $# -ge 2 ]] || { echo "--ref 需要参数" >&2; exit 2; }
      NIGHTLY_REF="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,5p' "$0" >&2
      echo "Usage: $0 [--dry-run] [--keep-worktree] [--ref <git-ref>]" >&2
      echo "  --dry-run        跳过真实 pytest，用人造失败验证 issue 流程" >&2
      echo "  --keep-worktree  跑完不删 worktree（调试）" >&2
      echo "  --ref <git-ref>  调试模式：测指定 ref 而非 origin/main（跳过备份检查、失败不提 issue）" >&2
      exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

# crontab 环境极简，显式补 PATH（gh/uv/git 都在 ~/.local/bin 等）
export PATH="$REAL_HOME/.local/bin:$REAL_HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin"
command -v git >/dev/null || { echo "ERROR: git 缺失"; exit 3; }
command -v uv  >/dev/null || { echo "ERROR: uv 缺失";  exit 3; }
command -v gh  >/dev/null || echo "WARN: gh 缺失，失败时只能写本地告警，无法提 issue"

# flock 单飞（仿 ~/.zima/scripts/md_review_gate.py）
exec 9>"$LOCK_FILE"
flock -n 9 || { echo "SKIP: 另一个 nightly_test 正在跑"; exit 0; }

log() { printf '[%s] %s\n' "$(date '+%F %T %z')" "$*"; }

# --- 前置：备份检查（#338）---
if [[ "$DRY_RUN" -eq 1 || -n "$NIGHTLY_REF" ]]; then
  log "调试模式（DRY_RUN/--ref）：跳过备份检查"
else
  if python3 "$REPO_ROOT/scripts/nightly_test_helpers.py" check-backup "$BACKUP_STATE"; then
    log "今日备份已确认，继续"
  else
    log "SKIP: 今日备份未确认（state=$BACKUP_STATE）"
    exit 0
  fi
fi

# --- 核心流程（Task 4 实现）---
run_tests() {
  # 建 fresh worktree（基于 origin/main，绝不 checkout 本地 main）
  local ts; ts="$(date +%s)"
  # NOTE: wt/sandbox 故意不写 local —— cleanup EXIT trap 在 run_tests 返回后
  # 才触发（脚本退出时），local 变量届时已出栈，set -u 下会报 unbound variable。
  # 预置空串：worktree add 成功后、mktemp 之前若失败（set -e 提前退出），
  # trap 调 cleanup 时 sandbox 仍为空，空值守卫会跳过 rm，避免泄漏已建的 worktree。
  wt=""
  sandbox=""

  # 清理函数（无论成败都跑）；空值守卫保证部分初始化下也安全
  cleanup() {
    if [[ "$KEEP_WORKTREE" -eq 1 ]]; then
      log "保留 worktree: $wt（沙箱: $sandbox）"
    else
      if [[ -n "$wt" ]]; then
        git -C "$REPO_ROOT" worktree remove --force "$wt" 2>/dev/null || true
      fi
      if [[ -n "$sandbox" ]]; then
        rm -rf "$sandbox"
      fi
    fi
  }

  wt="$LOG_DIR/worktree-$ts"
  git -C "$REPO_ROOT" fetch -q origin main
  local ref="${NIGHTLY_REF:-origin/main}"
  git -C "$REPO_ROOT" worktree add -q --detach "$wt" "$ref"
  # worktree 已落盘，立即布防 EXIT trap：之后的 mktemp 若失败（set -e 退出），
  # cleanup 仍会回收已添加的 worktree，杜绝泄漏窗口。
  trap cleanup EXIT

  # 换假 HOME 沙箱，但 HF 缓存指回真实路径（避免重下 bge-m3 ~2GB）
  sandbox="$(mktemp -d "$LOG_DIR/home-XXXXXX")"
  local real_hf="$REAL_HOME/.cache/huggingface"

  log "worktree=$wt sandbox=$sandbox"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    # 人造失败输出（验证 issue 流程用）；不真跑 pytest
    echo "==== dry-run 人造失败 ===="
    echo "FAILED tests/unit/test_nightly_test_helpers.py::test_extract_failures_parses_nodeids - FakeError: dry-run"
    echo "FAILED tests/unit/test_nightly_test_helpers.py::test_compute_signature_order_invariant - FakeError: dry-run"
    echo "===== 2 failed in 0.01s ====="
    return 1
  fi

  # 在 worktree 内、假 HOME 下跑全量测试
  (
    cd "$wt"
    export HOME="$sandbox"
    # 假 HOME 下 uv/git/HF 的缓存与全局配置指回真实路径：
    # 否则沙箱里空 ~/.cache/uv 会让 uv 每次 cron 重下 Python 工具链与包缓存，
    # 空 ~/.gitconfig 会让任何 git 调用丢配置，空 HF 缓存会重下 bge-m3 ~2GB。
    export UV_CACHE_DIR="$REAL_HOME/.cache/uv"
    export UV_PYTHON_INSTALL_DIR="$REAL_HOME/.local/share/uv/python"
    export GIT_CONFIG_GLOBAL="$REAL_HOME/.gitconfig"
    if [[ -d "$real_hf" ]]; then
      export HF_HOME="$real_hf"
    else
      log "WARN: HF cache $real_hf 不存在，测试可能重下 bge-m3"
    fi
    # 守 lockfile，不漂移依赖；#519 拆出 [embed] 后全量测试须显式装（#559）
    uv sync --frozen --extra dev --extra embed
    # #559 fail-fast：embed 组件缺失立即失败，避免 9 个误导性测试失败 + 垃圾 issue
    if ! uv run --no-sync python scripts/nightly_test_helpers.py check-embed-env; then
      log "ERROR: 全量环境缺 embed 组件——检查 uv sync 是否带 --extra embed（#519/#559）"
      exit 4
    fi
    # 防御性提升 cron 环境的 FD 软上限（默认 1024，#683），不替代代码级句柄回收。
    # 仅当当前软上限低于目标值时才上调，避免反向拉低原本高于 65536 的环境上限。
    local soft_nofile hard_nofile target_nofile
    soft_nofile="$(ulimit -Sn 2>/dev/null || echo "")"
    hard_nofile="$(ulimit -Hn 2>/dev/null || echo "")"
    if [[ "$hard_nofile" == "unlimited" ]]; then
      target_nofile=65536
    elif [[ "$hard_nofile" =~ ^[0-9]+$ ]] && (( hard_nofile > 1024 )); then
      target_nofile=$(( hard_nofile < 65536 ? hard_nofile : 65536 ))
    else
      target_nofile=""
    fi
    if [[ -n "$target_nofile" && "$soft_nofile" =~ ^[0-9]+$ ]] && (( soft_nofile < target_nofile )); then
      ulimit -Sn "$target_nofile" 2>/dev/null || true
    fi
    uv run pytest tests/ -v --tb=short -ra
  )
}

# --- 失败分支（Task 5 实现）---
report_failure() {
  # $1 = pytest 输出文件路径
  local pytest_log="$1"
  local today; today="$(date '+%F')"
  local ts; ts="$(date '+%s')"

  # 算签名 + 首个失败 + 失败数（helpers CLI）
  local sig_line sig first count
  sig_line="$(python3 "$REPO_ROOT/scripts/nightly_test_helpers.py" signature <"$pytest_log")"
  sig="${sig_line%%	*}"
  first="$(printf '%s' "$sig_line" | cut -f2)"
  count="$(printf '%s' "$sig_line" | cut -f3)"

  # issue body（截断 traceback，避免巨型 issue）
  local body="$LOG_DIR/issue-body-$ts.md"
  {
    echo "## #263 夜间全量测试失败"
    echo
    echo "- 日期: $today"
    echo "- commit: \`$(git -C "$REPO_ROOT" rev-parse --short origin/main)\`"
    echo "- 失败签名: \`$sig\`（首个失败: \`$first\`，共 $count 个）"
    echo
    echo "## 失败的 test（前 10）"
    python3 "$REPO_ROOT/scripts/nightly_test_helpers.py" failure-lines 10 <"$pytest_log" || true
    echo
    echo "## traceback 摘要（截断）"
    python3 "$REPO_ROOT/scripts/nightly_test_helpers.py" traceback 200 8192 <"$pytest_log" || true
    echo
    echo "---"
    echo "完整日志: \`$pytest_log\`（本机）。由 \`scripts/nightly_test.sh\` 自动提交。"
  } >"$body"

  # gh 不可用 → 降级写本地
  if ! command -v gh >/dev/null; then
    log "WARN: gh 缺失，失败摘要写到 $body（未提 GitHub issue）"
    return 0
  fi
  if ! gh auth status >/dev/null 2>&1; then
    log "WARN: gh 未认证，失败摘要写到 $body（未提 GitHub issue）"
    return 0
  fi

  # 确保 label 存在
  gh label create "$ISSUE_LABEL" --repo "$REPO_SLUG" --color D73B3B \
    --description "夜间全量测试（#263）自动失败" --force >/dev/null 2>&1 || true

  # 去重决策：查 open issue 的 title 里有没有同签名
  local decision action num
  decision="$(gh issue list --repo "$REPO_SLUG" --label "$ISSUE_LABEL" \
                --state open --json number,title --limit 50 \
              | python3 "$REPO_ROOT/scripts/nightly_test_helpers.py" decide "$sig")"
  action="${decision%%	*}"
  num="$(printf '%s' "$decision" | cut -f2)"

  if [[ "$action" == "comment" && -n "$num" ]]; then
    log "复用 issue #$num（同签名 $sig）追加评论"
    gh issue comment "$num" --repo "$REPO_SLUG" --body-file "$body"
  else
    log "新开 issue（签名 $sig）"
    gh issue create --repo "$REPO_SLUG" \
      --title "nightly-test 失败 $today [sig:$sig]" \
      --label "$ISSUE_LABEL" --body-file "$body"
  fi
}

# --- 主流程 ---
PYTEST_OUT="$LOG_DIR/pytest-$(date +%s).log"
if run_tests >"$PYTEST_OUT" 2>&1; then
  log "测试通过"
  rm -f "$PYTEST_OUT"
  exit 0
else
  rc=$?
  if [[ "$rc" -eq 4 ]]; then
    log "环境失败 (rc=4)，不提 issue——原因见上方日志"
    exit 4
  fi
  if [[ -n "$NIGHTLY_REF" ]]; then
    log "--ref 调试模式：失败不提 issue（完整日志: $PYTEST_OUT）"
    exit 1
  fi
  log "测试失败 (rc=$rc)，提 issue"
  report_failure "$PYTEST_OUT" || log "WARN: 提 issue 失败，见本地告警"
  exit 1
fi
