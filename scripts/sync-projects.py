#!/usr/bin/env python3
"""oekit 四块 GitHub Projects 大盘统一同步。

Projects v2 不会自动跟进 org 的 issue/PR/tag，本脚本补齐：

  #1 Issue 大盘   — org issue → 板；Status=Todo/Done；Kind 按标题细分；Module=所属仓
  #2 版本大盘     — 主模块/嵌套模块独立成行；Latest/Prior=近两版 tag，Parent=嵌套归属
  #3 矩阵健康     — Install/Tag 并排 + Note 诊断；Hygiene（全绿/有漂移/待审计）+ Drift
  #4 PR 审查队列  — org PR → 板；Review=待审/已合入/已关闭；Scope 按 CC 类型

用法：
  python3 scripts/sync-projects.py --apply           # 全量
  python3 scripts/sync-projects.py --apply --only 1  # 只跑 Issue 大盘
  python3 scripts/sync-projects.py --link URL --state open   # 单条即时入板
  python3 scripts/sync-projects.py --refresh-module logx     # 单模块版本+健康刷新
  python3 scripts/sync-projects.py                   # dry-run

环境：
  GH_TOKEN   需 project + read:org
  ORG        默认 oekit
  MATRIX_BASE  可选，本地检出根（健康检查用；缺省只查远端 README）
"""
from __future__ import annotations

import argparse
import ast
import builtins
import datetime
import importlib.util
import json
import tempfile
import time
import os
import re
import subprocess
import sys
from pathlib import Path

ORG = os.environ.get("ORG", "oekit")
PROJECT_ISSUE = 1
PROJECT_VERSION = 2
PROJECT_HEALTH = 3
PROJECT_PR = 4

# 「近期变更」视图的滚动窗口：名字 + 天数（起点 = 今天 - N 天）
RECENT_VIEW_NAME = "近期变更"
RECENT_WINDOW_DAYS = 7

# 钉死的视图配置：项目号 -> {视图名: {"filter": ..., "columns": [字段名, ...]}}
#
# 为什么要有这层：视图的**过滤器**与**可见列**是公开 GraphQL 写得下去的
# （updateProjectV2View 的 filter / configuration{visibleFieldIds}）⇒ 可以脚本自愈，
# UI 上被人手改乱了会被下一轮同步改回来。
#
# 但**分组**（表格视图的 Group by / 看板视图的 Column by）写不了：
# UpdateProjectV2ViewInput 里没有 groupBy 字段 ⇒ 分组只能靠 UI 落盘，
# 脚本这边只能**声明期望值**（见 PINNED_GROUPS），漂移时告警。
#
# 「嵌套模块」= Parent 非空的那些行。
# 旧值 `nested:*` 里的 nested 不是 Projects DSL 的字段名 ⇒ 该视图恒为 0 行。
PINNED_VIEWS: dict[int, dict[str, dict]] = {
    PROJECT_VERSION: {
        "嵌套模块": {"filter": "parent:*"},
    },
    PROJECT_ISSUE: {
        "总览": {"filter": "", "columns": ["Title", "Status", "Kind", "Module", "Created"]},
        "开启": {"filter": "status:Todo", "columns": ["Title", "Kind", "Module", "Created"]},
        "关闭": {"filter": "status:Done", "columns": ["Title", "Kind", "Module", "Closed"]},
        "看板": {"filter": "", "columns": ["Title", "Status", "Kind", "Module"]},
        # 分组视图必须**看得见分组列**（按模块就要有 Module，按类型就要有 Kind）
        "按模块": {"filter": "", "columns": ["Title", "Module", "Status", "Created"]},
        "按类型": {"filter": "", "columns": ["Title", "Kind", "Module", "Created"]},
    },
    # #2 版本大盘：滚动窗口的「近期变更」只钉列、不钉过滤器
    # （过滤器由 roll_recent_changes_view() 每天滚动，写死会打架）。
    PROJECT_VERSION: {
        "总览": {"filter": "", "columns": ["Title", "Layer", "Latest", "Prior", "Parent", "序号"]},
        "嵌套模块": {"filter": "parent:*", "columns": ["Title", "Layer", "Latest", "Prior", "Parent", "序号"]},
        "近期变更": {"columns": ["Title", "Updated", "Layer", "Latest", "Prior"]},
        "按层级": {"filter": "", "columns": ["Title", "Layer", "Latest", "Prior"]},
    },
    PROJECT_HEALTH: {
        "总览": {"filter": "", "columns": ["Title", "Hygiene", "Drift", "Install", "Tag", "Note", "序号"]},
        "有漂移": {"filter": 'hygiene:"有漂移"', "columns": ["Title", "Hygiene", "Drift", "Install", "Tag", "Note", "序号"]},
        "全绿": {"filter": 'hygiene:"全绿"', "columns": ["Title", "Hygiene", "Drift", "Install", "Tag", "序号"]},
        "待审计": {"filter": 'hygiene:"待审计"', "columns": ["Title", "Hygiene", "Drift", "Install", "Tag", "序号"]},
        "看板": {"filter": "", "columns": ["Title", "Hygiene", "Drift", "Install", "Tag", "序号"]},
    },
    PROJECT_PR: {
        "总览": {"filter": "", "columns": ["Title", "Review", "Scope", "Updated"]},
        "待审": {"filter": 'review:"待审"', "columns": ["Title", "Scope", "Updated"]},
        "审阅中": {"filter": 'review:"审阅中"', "columns": ["Title", "Scope", "Updated"]},
        "可合入": {"filter": 'review:"可合入"', "columns": ["Title", "Scope", "Updated"]},
        "已合入": {"filter": 'review:"已合入"', "columns": ["Title", "Scope", "Closed"]},
        "已关闭": {"filter": 'review:"已关闭"', "columns": ["Title", "Scope", "Closed"]},
        "按 Scope": {"filter": "", "columns": ["Title", "Scope", "Review", "Updated"]},
        "看板": {"filter": "", "columns": ["Title", "Review", "Scope"]},
    },
}

# #4 板上的 SOP 备注行：**必须由脚本托管**。
# 它是板上唯一「没有主人」的行——脚本不认它 ⇒ 一旦被删就永远回不来
# （2026-10-27 实测：行序重建之后这行从板上消失了，脚本不认 ⇒ 没人补得回来）。
PR_BOARD_NOTE_TITLE = "（SOP）PR 入队：跨仓 PR 请收进本队列"
PR_BOARD_NOTE_BODY = """跨仓 PR（来自 fork 或别的 org 的仓库）**不会**自动进 org 的大盘同步范围
（`gh search prs --owner oekit` / 按仓枚举都只认 org 自家仓的 PR），必须手动入队，
否则各仓 reviewer 看不到，容易漏审。

入队：
    gh project item-add 4 --owner oekit --url <pr-url>

入队后请确认两列：
- Review = 待审（审阅中 / 需修改 / 可合入 是**人工流转态**，同步脚本不会覆盖它）
- Scope  = 按 conventional commit 类型推导（feat / fix / docs / ci / deps …）

详见 CONTRIBUTING.md「进 PR 审查队列」。"""

# 分组的期望值（Group by / Column by）——**只声明、只告警**，写不了。
# 格式：项目号 -> {视图名: 分组字段名}
PINNED_GROUPS: dict[int, dict[str, str]] = {
    PROJECT_ISSUE: {
        "看板": "Kind",
        "按模块": "Module",
        "按类型": "Kind",
    },
    PROJECT_PR: {
        "看板": "Review",
        "按 Scope": "Scope",
    },
}

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


# GitHub API 的**瞬时**故障特征。
#
# 为什么需要它：入板刷新是**唯一**把「仓库状态」写进看板的通道，而它整轮挂在
# GitHub 的可用性上。实测 2026-10-29 同一夜两个仓各红一次：
#   - oekit/data    run#228：`gh api graphql`（写字段）回 **HTTP 502**
#   - oekit/workflow run#79：`gh api repos/.../tags` 回 **HTTP 504**
#   （「We couldn't respond to your request in time」）
# 两次都是 GitHub 侧的瞬时抖动，**重试一次就好**；但脚本当时**一撞就抛**
# ⇒ 整轮刷新死 ⇒ 版本大盘/矩阵健康停在旧值，直到下一次触发才自愈。
# ⇒ 判据要覆盖两种形态：数字状态码（502/504）与 GitHub 的**自然语言**超时文案。
#
# ⚠️ **只认瞬时**，不能把真错误也重试（404 资源不存在、403 权限不足、
# 认证失败 —— 重试只是白等，还把真信号埋成「重试后仍失败」）。
# ⇒ 404 / 401 / 403 一律**不重试**。
# ---- 瞬时口径：**与 matrix-tools/scripts/ghsafe.py 的 TRANSIENT_RE 对齐** ----
#
# 拆成两段是刻意的（跨仓一致性判据见 scripts/transient_parity.py）：
#   * TRANSIENT_BASE_RE —— **与 ghsafe 逐字节相同**的共享口径。
#     判据直接比两边的字符串是否**逐字节相同**（不是「语义等价」「差不多」）。
#   * TRANSIENT_EXTRA_RE —— 本仓额外认的形态（都是「更该重试」的方向）。
#     ghsafe 未认 ⇒ 这几条上两边判定会不同 ⇒ 已在 TRANSIENT_KNOWN_DIFFS 里钉死。
#
# ⚠️ BASE 里**必须**含 `rate limit`：主配额耗尽的报文是
#    「gh: API rate limit already exceeded for user ID 30000714.」
#    （2026-12-09 实测：12 个仓 main 的「即时入板」全红，红因一致）
#    —— 只认 "secondary rate limit" 会把它判成**非瞬时** ⇒ 不重试、直接红。
TRANSIENT_BASE_RE = (
    r"rate limit|abuse detection|secondary rate|abuse|"
    r"\b5\d\d\b|timed out|timeout|connection reset|connection refused|"
    r"temporarily unavailable|(?:\bunexpected\s+)?\bEOF\b"
)
TRANSIENT_EXTRA_RE = r"couldn't respond to your request in time"
TRANSIENT_RE = re.compile(TRANSIENT_BASE_RE + "|" + TRANSIENT_EXTRA_RE, re.I)

# 跨仓共享用例表：**两份实现（.github 的 sync-projects.py 与 matrix-tools 的
# ghsafe.py）必须给出同一判定**的那些形态。
# 判据：scripts/transient_parity.py 拿这张表去跑两边的实现，逐条比对。
# 表里只放 GitHub 的**真实报文形态**——不写会变的值（URL、ID、仓名都不进表）。
TRANSIENT_SHARED_CASES: list[tuple[str, bool]] = [
    # 主配额耗尽（2026-12-09 真实现场：12 仓 main 的「即时入板」全红，红因一致）
    ("gh: API rate limit already exceeded for user ID 30000714.", True),
    ("gh: API rate limit exceeded for installation ID 12345.", True),
    # 次配额
    ("gh: You have exceeded a secondary rate limit.", True),
    ("gh: You have exceeded a secondary rate limit. Please wait a few minutes before you try again.", True),
    # 滥用检测
    ("gh: abuse detection mechanism triggered", True),
    # 5xx（裸状态码与带 HTTP 前缀两种形态）
    ("gh: HTTP 500", True),
    ("gh: HTTP 502", True),
    ("gh: HTTP 503", True),
    ("gh: HTTP 504", True),
    ("gh: We couldn't respond to your request in time. Sorry about that. (HTTP 504)", True),
    # 超时 / 连接
    ("gh: timed out waiting for response", True),
    ("gh: connection reset by peer", True),
    ("gh: connection refused", True),
    # EOF（两种真实格式都要覆盖）
    ('gh: failed to get run: Get "https://api.github.com/x": EOF', True),
    ("gh: unexpected EOF", True),
    # 真错：必须**不**重试
    ("gh: HTTP 404: Not Found (HTTP 404)", False),
    ("gh: HTTP 401: Bad credentials", False),
    ("gh: HTTP 403: Resource not accessible by integration", False),
    ("gh: HTTP 422: Validation Failed", False),
    ("To get started with GitHub CLI, please run: gh auth login", False),
    ("", False),
]

# 已知的**有意**差异：这两条上两份实现判定不同，方向已钉死。
# 判据要求「差异仍然存在且方向不变」——差异消失了也要红（那时该把它挪进共享表）。
# 每条 = (报文, ghsafe 的判定, sync-projects 的判定)。
TRANSIENT_KNOWN_DIFFS: list[tuple[str, bool, bool]] = [
    # ① GitHub 的自然语言超时文案（不带状态码）：ghsafe 没认 ⇒ 判不瞬时；
    #    本仓认 ⇒ 判瞬时。方向：**更该重试**（多认不会把真错当瞬时）。
    ("gh: We couldn't respond to your request in time. Sorry about that. "
     "Please try resubmitting your request and contact us if the problem persists.",
     False, True),
    # ② 404 报文里混进了 5xx 样数字（GraphQL 报错常回显字段 ID）：
    #    ghsafe 只看 TRANSIENT_RE ⇒ 命中 "500" ⇒ 判瞬时；
    #    本仓多一层「明确不可重试状态码」守卫 ⇒ 判不瞬时。方向：**更保守**。
    ("gh: HTTP 404: Not Found (field 500 not found)", True, False),
]

# 明确**不可重试**的状态码（即便报文里同时出现了别的瞬时特征词）。
# 403 也可能是 secondary rate limit 的一部分，故不硬排除 403，改为看报文。
NON_RETRYABLE_RE = re.compile(r"HTTP\s*(?:400|401|404|422)\b|\bnot found\b", re.I)

# 重试参数：3 次、退避递增（2s / 4s）。
# 3 次够覆盖「GitHub 抖一下」；再多次只是拖长 CI。
GH_TRIES = 3
GH_BACKOFF = 2.0

# 限流类（主配额 / 次配额 / 滥用检测）报文明确要求「等几分钟再试」：
# 实测 2026-12-18 21:17Z（大盘同步 run 50389510285）：
#   `gh: HTTP 403: You have exceeded a secondary rate limit. Please wait a few
#    minutes before you try again. For more on scraping`
# 旧实现用 2s / 4s 退避 ⇒ 6 秒内就重撞两次仍 403 ⇒ 整轮同步红。
# ⇒ 限流类单独给长退避（60s / 120s），其余瞬时故障仍走 GH_BACKOFF（2s / 4s）。
GH_RATE_LIMIT_BACKOFF = 60.0
RATE_LIMIT_RE = re.compile(r"rate limit|secondary rate|abuse detection", re.I)


def _is_rate_limited(detail: str) -> bool:
    return bool(detail) and bool(RATE_LIMIT_RE.search(detail))


def _retry_wait(detail: str, attempt: int) -> float:
    """第 attempt 次（0-based）失败后的等待秒数：限流类走长退避，其余走 GH_BACKOFF。"""
    if _is_rate_limited(detail):
        return GH_RATE_LIMIT_BACKOFF * (attempt + 1)
    return GH_BACKOFF * (attempt + 1)


def _is_transient(detail: str) -> bool:
    """判断 gh 的报错文本是不是**瞬时**故障（该重试）。

    口径与 matrix-tools/scripts/ghsafe.py 的 TRANSIENT_RE **逐条对齐**：
    共享口径（TRANSIENT_BASE_RE）与 ghsafe **逐字节相同**，跨仓一致性由
    scripts/transient_parity.py 核验（不是注释里的承诺，是可核验的事实）。
    """
    if not detail:
        return False
    if NON_RETRYABLE_RE.search(detail):
        return False
    return bool(TRANSIENT_RE.search(detail))


def _gh_run(argv: list[str]) -> str:
    """跑 gh 并返回 stdout；失败时把 **gh 自己的报错** 抛出来。

    原实现是 `check_output(..., stderr=subprocess.PIPE)` ⇒ gh 的真实报错被吞进
    管道，调用方只拿到一句 `returned non-zero exit status 4`，日志里看不到
    「为什么」。实测 2026-10-22：全 org 7 个 dependabot PR 的「即时入板」job
    全红，真实原因是 `To get started with GitHub CLI, please run: gh auth login`
    ——而这句话当时根本不在日志里，只有一个退出码。

    **瞬时故障会重试**（GH_TRIES 次，退避递增）：GitHub 侧抖一下（5xx / 超时）
    不该把整轮看板刷新打死 —— 打死 = 板面停在旧值。
    真错误（404 / 401 / 403）**不重试**，直接抛。
    """
    last_detail = ""
    for i in range(GH_TRIES):
        p = subprocess.run(["gh", *argv], capture_output=True, text=True)
        if p.returncode == 0:
            return p.stdout
        last_detail = (p.stderr or p.stdout or "").strip()
        if not _is_transient(last_detail):
            break
        if i + 1 < GH_TRIES:
            wait = _retry_wait(last_detail, i)
            print(
                f"  · gh 瞬时故障（{last_detail[:120]}），{wait:.0f}s 后重试",
                file=sys.stderr,
            )
            time.sleep(wait)
    raise RuntimeError(
        f"gh {' '.join(argv)} 失败（exit {p.returncode}）："
        f"{last_detail[:800] or '(无输出)'}"
    )


def _gh_out(argv: list[str]) -> str:
    """跑 gh 取 stdout（等价 check_output，但**带瞬时重试**）。

    为什么需要它：脚本里有一批**绕过 `_gh_run`** 的裸 `check_output` 调用
    （列 tag / 读 README / 搜 issue……）。实测 2026-10-29 oekit/workflow run#79
    就是死在 `gh api repos/.../tags` 的 **HTTP 504** 上 —— 那条路径当时
    一点重试都没有 ⇒ 只修 `_gh_run` 修不到它。
    ⇒ 所有 gh 调用统一走这里，瞬时故障一律重试。
    """
    last_detail = ""
    for i in range(GH_TRIES):
        p = subprocess.run(["gh", *argv], capture_output=True, text=True)
        if p.returncode == 0:
            return p.stdout
        last_detail = (p.stderr or p.stdout or "").strip()
        if not _is_transient(last_detail):
            break
        if i + 1 < GH_TRIES:
            wait = _retry_wait(last_detail, i)
            print(
                f"  · gh 瞬时故障（{last_detail[:120]}），{wait:.0f}s 后重试",
                file=sys.stderr,
            )
            time.sleep(wait)
    raise subprocess.CalledProcessError(
        p.returncode, ["gh", *argv], output=p.stdout, stderr=last_detail
    )


def gql(query: str, **variables: str) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        # Int! project number needs typed JSON; everything else stays string
        if k == "number" and str(v).isdigit():
            args += ["-F", f"{k}={v}"]
        else:
            args += ["-f", f"{k}={v}"]
    out = _gh_run(args)
    data = json.loads(out)
    if "errors" in data:
        raise RuntimeError(data["errors"])
    return data["data"]


def gql_tolerant(query: str, variables: dict) -> dict:
    """跑 GraphQL 并**容忍 errors**（只要 data 在就算成功）；带瞬时重试。

    为什么需要：`issue(number:N)` 对一个 **PR** 编号会**报错**
    （"Could not resolve to an Issue"）而不是返回 null ⇒ 同时查 issue 与
    pullRequest 的查询必然带 errors ⇒ 严格版 `gql()` 会把整条查询判失败
    ⇒ PR 一条都读不到（board_query.py 早就踩过同一个坑）。
    ⇒ 这里只认「data 字段在不在」，errors 忽略；data 整个缺失才算读不到。

    ⚠️ `gh api graphql` 带 errors 时**退出码非 0**，但 stdout 里仍有完整 JSON
    ⇒ 不能拿 returncode 判失败，只看 stdout 有没有可解析的 data。
    """
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        is_int = isinstance(v, int) and not isinstance(v, bool)
        args += ["-F", f"{k}={v}"] if is_int else ["-f", f"{k}={v}"]
    last_detail = ""
    for i in range(GH_TRIES):
        p = subprocess.run(["gh", *args], capture_output=True, text=True)
        raw = (p.stdout or "").strip()
        bits = [(p.stderr or "").strip()]
        if raw:
            try:
                doc = json.loads(raw)
            except json.JSONDecodeError:
                doc = None
            if isinstance(doc, dict) and isinstance(doc.get("data"), dict):
                return doc["data"]
            bits.append(json.dumps((doc or {}).get("errors"), ensure_ascii=False)[:300])
        last_detail = " ".join(b for b in bits if b)
        if not _is_transient(last_detail):
            break
        if i + 1 < GH_TRIES:
            wait = _retry_wait(last_detail, i)
            print(
                f"  · gh 瞬时故障（{last_detail[:120]}），{wait:.0f}s 后重试",
                file=sys.stderr,
            )
            time.sleep(wait)
    raise RuntimeError(
        f"gh api graphql 失败（exit {p.returncode}）：{last_detail[:800] or '(无输出)'}"
    )
def gh_json(argv: list[str]) -> object:
    out = _gh_run(argv)
    return json.loads(out) if out.strip() else None


def gh_auth_ready() -> bool:
    """gh 此刻有没有可用凭证。

    **Dependabot 触发的工作流拿不到 repo secret**：GitHub 只把 secret 暴露给
    Dependabot 自己声明的 `dependabot` 命名空间；普通 `pull_request` 触发里
    `secrets.OEKIT_PROJECT_TOKEN` 求值成空串。而 CI 机器上没有 gh 的
    hosts.yml ⇒ gh 完全未认证 ⇒ `gh api` 以 **exit 4** 退出
    （"To get started with GitHub CLI, please run: gh auth login"）。

    实测 2026-10-22：全 org 7 个 dependabot PR 的「即时入板」job 全红，
    人工 PR 全绿。**红是假的**——代价是红色淹没真信号（这正是「门禁要少而致命」
    的反面）。依赖类 PR 本来也不该进人工审查队列，所以正确处置是**跳过**，
    而不是让整条 job 假红。

    注意：token **存在但无效**时这里返回 True —— 那是真的配置错误，应该响亮地红。
    """
    if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        return True
    p = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
    return p.returncode == 0


def is_dependabot_run() -> bool:
    """这次运行是不是 Dependabot 触发的。

    Dependabot 触发的工作流**拿不到仓库 secret** —— GitHub 只把 secret 暴露给
    Dependabot 自己声明的 `dependabot` 命名空间；普通 `pull_request` 触发里
    `secrets.OEKIT_PROJECT_TOKEN` 求值成空串。而 CI 机器上没有 gh 的
    hosts.yml ⇒ gh 完全未认证 ⇒ `gh api` 以 **exit 4** 退出
    （"To get started with GitHub CLI, please run: gh auth login"）。

    实测 2026-10-22：全 org 7 个 dependabot PR 的「即时入板」job 全红，
    人工 PR 全绿。**红是假的**——代价是红色淹没真信号（这正是「门禁要少而致命」
    的反面）。依赖类 PR 本来也不该进人工审查队列，所以正确处置是**跳过**，
    而不是让整条 job 假红。

    判据用 `GITHUB_ACTOR`：Dependabot 开 PR 时 actor 就是 `dependabot[bot]`；
    人工合并后的 push 事件 actor 是合并者（不是 dependabot）⇒ secret 照常可用。
    """
    return os.environ.get("GITHUB_ACTOR") == "dependabot[bot]"


def no_credential_reason() -> str | None:
    """当前进程有没有可用 GitHub 凭证；没有则返回原因（可用返回 None）。

    分两种「没有」——**处置完全不同**：

    - **Dependabot 触发的工作流**：仓库 secret 拿不到（见 is_dependabot_run
      的注释）⇒ 这是**预期内**的 ⇒ 跳过同步，不要让整条 job 假红。
    - **其他运行**却也没凭证：secret 没建 / 没授权 ⇒ 真配置错误 ⇒ 必须响亮地红。
    """
    if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        return None
    if gh_auth_ready():
        return None
    if is_dependabot_run():
        return (
            "Dependabot 触发的工作流拿不到仓库 secret"
            "（GitHub 只把 secret 暴露给 Dependabot 自己声明的 dependabot 命名空间）"
        )
    return "GH_TOKEN / GITHUB_TOKEN 为空，且 gh 本地无凭证"


def parse_github_url(url: str) -> tuple[str, int, str]:
    """→ (repo full name, number, kind) kind in {issues,pull}"""
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/(issues|pull)/(\d+)", url)
    if not m:
        raise ValueError(url)
    kind = "issues" if m.group(2) == "issues" else "pulls"  # REST path
    return m.group(1), int(m.group(3)), kind


# ---------------------------------------------------------------------------
# project primitives
# ---------------------------------------------------------------------------


_BQ = None


def _load_board_query():
    """加载 board_query.py（**权威读路径**：issue/PR 自己的 projectItems）。

    为什么需要它：`projectV2.items` 分页**会漏行**——2026-10-27 实测 #4 板
    实际 1124 行，它只返回 1122 行（漏掉 oekit/pkg#102、#82，而这两条用
    issue 侧 projectItems 查是**在板上的**）⇒ 拿它当「板上全集」会把
    **已在板上的行**当成缺行 ⇒ 每轮同步都去重复添加（"already added"），
    而且这些行的推导列**永远不会被自愈**（脚本压根不知道它们在板上）。
    """
    global _BQ
    if _BQ is not None:
        return _BQ
    import importlib.util

    path = Path(__file__).resolve().parent / "board_query.py"
    spec = importlib.util.spec_from_file_location("board_query", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"加载 {path} 失败")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _BQ = mod
    return _BQ


def authoritative_items(urls: list[str], project_number: int) -> dict[str, dict]:
    """权威复核：这些条目里，哪些**确实**在某块板上。

    返回 {url: {item_id, fields}}；fields 是 {字段名: 单选值}。
    """
    bq = _load_board_query()
    out: dict[str, dict] = {}
    for u in urls:
        m = re.match(r"https://github\.com/([^/]+)/([^/]+)/(?:issues|pull)/(\d+)", u)
        if not m:
            continue
        owner, repo, num = m.group(1), m.group(2), int(m.group(3))
        try:
            items = bq.item_project_items(repo, num, owner=owner)
        except Exception:
            continue  # 读不到 ≠ 不在板上 ⇒ 跳过，不当成缺行
        for it in items:
            if it.get("project_number") != project_number:
                continue
            out[u] = {"item_id": it.get("item_id"), "fields": it.get("fields") or {}}
            break
    return out


def patch_board_by_authoritative(by_url: dict, items: list[dict], project_number: int) -> int:
    """把「`projectV2.items` 漏读、但权威视角确认在板上」的行补进 by_url。

    补进来的行带 item_id 与单选字段值 ⇒
      ① 不会被当成「缺行」重复添加（省掉 "already added" 的噪音与无用写）；
      ② 推导列（Review/Scope/Kind/Module）的漂移**仍然能被自愈**。
    返回补了几条。
    """
    candidates = [it["url"] for it in items if it.get("url") and it["url"] not in by_url]
    if not candidates:
        return 0
    # 复核是逐条发 GraphQL 的 ⇒ 差集太大时别把同步拖垮：
    # 超量的先告警（漏读面太大本身就是异常，该让人知道），只复核前 N 条。
    if len(candidates) > AUTHORITATIVE_MAX:
        print(
            f"  ! 有 {len(candidates)} 行 projectV2.items 没读到（超出复核上限 "
            f"{AUTHORITATIVE_MAX}）⇒ 只复核前 {AUTHORITATIVE_MAX} 条，其余按缺行处理",
            file=sys.stderr,
        )
        candidates = candidates[:AUTHORITATIVE_MAX]
    try:
        info = authoritative_items(candidates, project_number)
    except Exception as exc:
        print(f"  ! 权威复核失败（不阻塞同步）：{str(exc)[:200]}", file=sys.stderr)
        return 0
    for url, it in info.items():
        by_url[url] = {
            "url": url,
            "id": it.get("item_id"),
            "title": "",
            "created": "",
            "state": "",
            "repo": "",
            "fv": it.get("fields") or {},
        }
    if info:
        print(
            f"  · 权威复核：{len(info)} 行 projectV2.items 漏读、但确认在板上（已纳入比对，"
            f"避免重复添加、推导列照常自愈）"
        )
    return len(info)


def load_project(number: int) -> dict:
    """拉全项目字段与条目（items 游标分页，避免 first:100 静默截断）。"""
    fields: dict[str, dict] = {}
    items: list[dict] = []
    pid = None
    cursor: str | None = None
    while True:
        vars_ = {"org": ORG, "number": str(number)}
        if cursor:
            vars_["cursor"] = cursor
        data = gql(
            """
            query($org: String!, $number: Int!, $cursor: String) {
              organization(login: $org) {
                projectV2(number: $number) {
                  id
                  fields(first: 50) {
                    nodes {
                      ... on ProjectV2Field { id name }
                      ... on ProjectV2SingleSelectField {
                        id name
                        options { id name }
                      }
                    }
                  }
                  items(first: 100, after: $cursor) {
                    pageInfo { hasNextPage endCursor }
                    nodes {
                      id
                      type
                      content {
                        ... on Issue { number url state title createdAt
                                       repository { nameWithOwner } }
                        ... on PullRequest { number url state title createdAt
                                             repository { nameWithOwner } }
                        ... on DraftIssue { title body }
                      }
                      fieldValues(first: 50) {
                        nodes {
                          ... on ProjectV2ItemFieldSingleSelectValue {
                            name
                            field {
                              ... on ProjectV2Field { id name }
                              ... on ProjectV2SingleSelectField { id name }
                            }
                          }
                          ... on ProjectV2ItemFieldTextValue {
                            text
                            field {
                              ... on ProjectV2Field { id name }
                              ... on ProjectV2SingleSelectField { id name }
                            }
                          }
                          ... on ProjectV2ItemFieldNumberValue {
                            number
                            field {
                              ... on ProjectV2Field { id name }
                              ... on ProjectV2SingleSelectField { id name }
                            }
                          }
                        }
                      }
                    }
                  }
                }
              }
            }
            """,
            **vars_,
        )
        proj = data["organization"]["projectV2"]
        pid = proj["id"]
        for f in proj["fields"]["nodes"]:
            fields[f["name"]] = f
        for n in proj["items"]["nodes"]:
            content = n.get("content") or {}
            fv = {}
            for x in n.get("fieldValues", {}).get("nodes", []):
                fname = (x.get("field") or {}).get("name")
                if not fname:
                    continue
                if "text" in x and x.get("text") is not None:
                    fv[fname] = x.get("text")
                elif "number" in x and x.get("number") is not None:
                    fv[fname] = x.get("number")
                else:
                    fv[fname] = x.get("name")
            items.append(
                {
                    "id": n["id"],
                    "url": content.get("url"),
                    "title": content.get("title"),
                    "state": content.get("state"),
                    "created": content.get("createdAt"),
                    "body": content.get("body"),
                    "repo": (content.get("repository") or {}).get("nameWithOwner"),
                    "number": content.get("number"),
                    "fv": fv,
                }
            )
        page = proj["items"]["pageInfo"]
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
        if not cursor:
            break
    return {"id": pid, "number": number, "fields": fields, "items": items}


def set_field(pid: str, item_id: str, field_id: str, *, option_id: str | None = None, text: str | None = None, number: float | None = None) -> None:
    if option_id is not None:
        value = f'{{ singleSelectOptionId: "{option_id}" }}'
    elif text is not None:
        esc = text.replace("\\", "\\\\").replace('"', '\\"')
        value = f'{{ text: "{esc}" }}'
    elif number is not None:
        value = f"{{ number: {number} }}"
    else:
        raise ValueError("no value")
    gql(
        f"""
        mutation {{
          updateProjectV2ItemFieldValue(input: {{
            projectId: "{pid}", itemId: "{item_id}", fieldId: "{field_id}",
            value: {value}
          }}) {{ projectV2Item {{ id }} }}
        }}
        """
    )


def set_field_safe(pid: str, item_id: str, field_id: str, **kw) -> bool:
    """写字段，失败只告警不抛错。

    为什么需要「安全版」：**并发重建**时另一轮同步可能正在处理同一批行，
    其中一部分已经被删掉（行重建 = 全删 + 按序重加）⇒ 写字段会 404。
    这种竞态不该把整轮同步打成红；写漏的字段下一轮会被 diff 出来补上（自愈）。

    返回 True=写成功 / False=失败（调用方可统计）。
    """
    try:
        set_field(pid, item_id, field_id, **kw)
        return True
    except Exception as exc:
        print(f"  ! 写字段失败（item {item_id}）：{str(exc)[:200]}")
        return False


def add_url_safe(pid: str, url: str) -> str | None:
    """把一条 issue/PR 加进看板；失败返回 None（不抛错）。

    为什么需要「安全版」：**行重建被打断**后，板上一部分行已经是新的，
    下一轮同步再按快照把它们当「缺失」去加 ⇒ GitHub 回 "already added"
    ⇒ 不容错的话整轮同步会被这一个错误打死（2026-10-25 实测：
    #4 的行序重建被整点同步取消后，重建残留的行让下一轮同步连挂）。
    """
    try:
        return add_url(pid, url)
    except Exception as exc:
        print(f"  ! 入板失败 {url}：{str(exc)[:200]}")
        return None


def add_url(pid: str, url: str) -> str:
    repo, num, kind = parse_github_url(url)
    node = _gh_out(
        ["api", f"repos/{repo}/{kind}/{num}", "--jq", ".node_id"]
    ).strip()
    data = gql(
        f"""
        mutation {{
          addProjectV2ItemById(input: {{ projectId: "{pid}", contentId: "{node}" }}) {{
            item {{ id }}
          }}
        }}
        """
    )
    return data["addProjectV2ItemById"]["item"]["id"]


# ---------- 「已经在板上了」：幂等信号，不是真失败 ----------

# GitHub 对「重复入板」回的是 GraphQL 错误，不是成功。
# 两种措辞都出现过（Projects v2 的文案随时间变过）。
_ALREADY_ON_BOARD_MARKERS = (
    "Content already exists in this project",
    "already added",
)


def is_already_on_board(exc: Exception) -> bool:
    """这个异常是不是「这条已经在板上了」这一**幂等信号**（而不是真失败）。

    为什么需要它：看板写入有**最终一致延迟**，而 `projectV2.items` 的分页读
    **还会漏行** ⇒ 刚加进去的行可能读不到 ⇒ 脚本误判成「不在板上」⇒ 去重复添加
    ⇒ GitHub 回 "Content already exists in this project"。
    ⇒ 这不是错误，是「加过了」⇒ 必须当成成功，否则整轮入板被打死。

    ⚠️ **只认幂等信号，不许变成吞错**：真失败（凭证错 / 权限不足 / 网络故障）
    必须照旧抛出 ⇒ 判据只匹配上面两条文案。
    """
    text = str(exc)
    return any(m in text for m in _ALREADY_ON_BOARD_MARKERS)


def authoritative_item(url: str, project_number: int) -> dict | None:
    """用**权威读路径**查这条在板上的行；不在板上 / 读不到 ⇒ None。

    为什么不用 `projectV2.items`：那份读面**会漏行**，且看板写入有最终一致延迟
    （2026-10-27 实测 #4 板实际 1124 行只读出 1122 行）⇒ 刚加进去的行读不到。
    ⇒ 权威路径是 issue/PR 自己的 `projectItems`，不滞后。

    读不到时返回 None 而不是抛错：**「读不到」≠「不在板上」**——
    调用方据此可以保守地当作「需要添加」；而添加真的失败时还有幂等判定兜底。
    """
    try:
        info = authoritative_items([url], project_number)
    except Exception as exc:
        print(f"  ! 权威复核失败（不阻塞）：{str(exc)[:200]}", file=sys.stderr)
        return None
    it = info.get(url)
    if not it:
        return None
    return {
        "url": url,
        "id": it.get("item_id"),
        "title": "",
        "created": "",
        "state": "",
        "repo": "",
        "fv": it.get("fields") or {},
    }


def opt_map(field: dict | None) -> dict[str, str]:
    if not field:
        return {}
    return {o["name"]: o["id"] for o in field.get("options", [])}


# ---------------------------------------------------------------------------
# 行序维护（#1 Issue 大盘 / #4 PR 审查队列）
# ---------------------------------------------------------------------------
#
# 为什么要单独一节：Projects v2 的行序 = **行的创建序**（items 数组按创建序返回），
# 而公开 API 能写的东西里**没有 Sort by**（实测面板里也存不住），新行又只能追加到
# 末尾 ⇒ 想让「最新的在最上面」，唯一手段是**按目标顺序把行重建**（全删 + 按序重加）。
#
# 代价是硬约束：每行 ≈ 1 删 + 1 加 + N 个推导列写。行数一多（#4 有 1100+ 行），
# 一次重建就能把 GraphQL 的每小时 5000 点配额打穿 ⇒
#   * 行数 ≤ REORDER_MAX_AUTO_ROWS：漂移时**自动重建**（自愈）；
#   * 行数 >  阈值：只告警 + 提示 --reorder，不自动烧配额。
#
# 中断不会丢数据：重建是「先全删、再按序重加」，中途挂掉时缺行会被下一轮同步的
# adds 路径补回；顺序漂移也会被下一轮漂移检测再次发现并重建 ⇒ 幂等、可自愈。

REORDER_MAX_AUTO_ROWS = 500

# 推导列之外、**不写**的字段：Title 是内置标题列（跟着内容走）；
# Status 是 GitHub 自动同步的默认字段（open→Todo / closed→Done），
# 实测 #4 的脚本从写 Status，但板上每一行都有 Status ⇒ 它是自动的。
AUTO_FIELDS = ("Title", "Status")


def _field_writes(fields_meta: dict, pairs: list[tuple[str, str | None]]) -> list[tuple[str, str]]:
    """[(字段名, 值名)] -> [(field_id, option_id)]；模板里没有的字段/值直接跳过。"""
    out: list[tuple[str, str]] = []
    for fname, value in pairs:
        meta = fields_meta.get(fname)
        if not meta or value is None:
            continue
        opts = {o["name"]: o["id"] for o in meta.get("options", [])}
        if value in opts:
            out.append((meta["id"], opts[value]))
    return out


def build_row_plan(
    proj: dict,
    org_items: list[dict],
    want_fields: dict[str, list[tuple[str, str | None]]],
) -> list[dict]:
    """合成「规范序」的行计划。

    org_items    —— org 侧权威清单（url / title / createdAt）。
    want_fields  —— url -> [(字段名, 目标值)]，只列**推导列**（Status 自动同步，不写）。

    板上存在、但 org 清单里没有的行（草稿 SOP 行、跨仓 PR）**原样保留**：
    草稿行钉在最前面，其余按 createdAt 倒序。
    """
    by_url = {it["url"]: it for it in proj["items"] if it.get("url")}
    fields_meta = proj["fields"]
    org_urls: set[str] = set()
    plan: list[dict] = []

    for o in org_items:
        url = o["url"]
        org_urls.add(url)
        board = by_url.get(url)
        plan.append(
            {
                "url": url,
                "title": o.get("title") or (board or {}).get("title") or "",
                "created": o.get("createdAt") or (board or {}).get("created") or "",
                "draft": False,
                "body": "",
                "fields": _field_writes(fields_meta, want_fields.get(url, [])),
            }
        )

    for it in proj["items"]:
        if it.get("url") in org_urls:
            continue
        fv = {k: v for k, v in (it.get("fv") or {}).items() if k not in AUTO_FIELDS}
        plan.append(
            {
                "url": it.get("url"),
                "title": it.get("title") or "",
                "created": it.get("created") or "",
                "draft": not it.get("url"),
                "body": it.get("body") or "",
                "fields": _field_writes(
                    fields_meta, [(k, v) for k, v in fv.items() if isinstance(v, str)]
                ),
            }
        )

    drafts = [p for p in plan if p["draft"]]
    rest = sorted(
        [p for p in plan if not p["draft"]], key=lambda p: p["created"], reverse=True
    )
    return drafts + rest


def row_order_drift(proj: dict, plan: list[dict]) -> bool:
    """板上的实际行序 vs 规范序——不一致即为漂移（需要重建）。"""
    cur = [it.get("url") for it in proj["items"] if it.get("url")]
    want = [p["url"] for p in plan if not p["draft"]]
    return cur != want


def _graphql_raw(query: str) -> dict:
    """跑一条 GraphQL 并返回**原始文档**（容忍 errors）。

    为什么不用 `gql()`：`gh api graphql` 在响应里带 errors 时**退出码非 0**
    （哪怕 data 是全的），而批量场景里「一条坏、其余好」是常态
    （例如某个 issue 号在仓库里不存在）⇒ 不能因为一条坏就把整批丢掉。

    ⚠️ 这里必须**容忍非零退出码**：GraphQL 带 errors 时 gh 仍会返回非 0，
    但 stdout 里是**完整可用**的文档 ⇒ 不能按退出码判失败。
    ⇒ 判据改成「stdout 能不能解析成 JSON」，而**瞬时故障**（5xx / 超时，
    stdout 是 HTML 错误页）由统一重试层按 stderr 识别。
    """
    try:
        out = _gh_out(["api", "graphql", "-f", f"query={query}"])
    except subprocess.CalledProcessError as exc:
        # gh 非零退出但 stdout 可能是**完整可用的 GraphQL 文档**（带 errors）
        # ⇒ 先看 stdout；只有 stdout 也空才是真失败。
        out = (exc.output or "").strip()
        if not out:
            detail = (exc.stderr or "").strip()
            raise RuntimeError(f"gh api graphql 失败：{detail[:300]}") from exc
    if not out.strip():
        raise RuntimeError("gh api graphql 失败：stdout 与 stderr 都为空")
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        # ⚠️ 必须把 stderr **一并带进异常消息**：GitHub 的 500/502 错误页正文
        # 会落在 stdout（⇒ 解析失败），而「是不是瞬时」这个判据要看 stderr。
        # 只带 stdout 的话，上层分不出「GitHub 抖了」与「脚本写错了 query」。
        raise RuntimeError(
            f"gh api graphql 返回非 JSON：{out[:200]}"
        ) from exc


def _graphql_raw_retry(query: str, attempts: int = 3) -> dict:
    """跑一条 GraphQL，**重试瞬时故障**。

    2026-10-26 实测：大批量 mutation 偶尔会收到 GitHub 的 **HTML 错误页**
    （"Hello future GitHubber! I bet you're here to remove those nasty inline styles"
    —— 那是 GitHub 500 页的正文），一次就足以把整个同步 job 打死：
    行序重建跑到一半撞上它 ⇒ job 失败 ⇒ **板上少了 124 行**（删了没加回来）。
    ⇒ 重试 3 次（退避递增），仍失败就抛（调用方决定是跳过还是致命）。
    """
    last: str = ""
    for i in range(attempts):
        try:
            return _graphql_raw(query)
        except Exception as exc:
            last = str(exc)[:200]
            if i + 1 < attempts:
                time.sleep(2 * (i + 1))
    raise RuntimeError(f"gh api graphql 重试 {attempts} 次仍失败：{last}")


def _chunks(seq: list, size: int):
    """按固定大小切块（批量写用）。"""
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


# 一次请求塞多少个 mutation。10 是实测的甜点：再大响应体和单请求耗时都上去了。
BATCH_SIZE = 10

# 权威复核（issue 侧 projectItems）一次复核一条 ⇒ 设个上限，避免漏读面异常大时拖垮同步。
AUTHORITATIVE_MAX = 50


def gql_batch(fields: list[str]) -> tuple[list[dict | None], list[str]]:
    """一次请求发多个 mutation 字段（每个带 alias），返回 (各项结果, 错误说明)。

    为什么必须批量：串行写一次 Projects 的 mutation ≈ 1.0s（CI 实测；本地跨网 ~2s）
    ⇒ 1110 行的行序重建 = 5500+ 次串行写 ≈ 100 分钟，而重建期间看板是「半空」的
    （先全删、再按序重加）⇒ 越快越好。合成 10 个 alias 一发 ⇒ 同样的写量 ~15 分钟。

    **容忍部分失败**：一批里挂 1 个，不该把另外 9 个的成果一起丢掉
    （串行写下一个失败只影响一行）。
    """
    if not fields:
        return [], []
    parts = [f"f{i}: {f}" for i, f in enumerate(fields)]
    query = "mutation {\n" + "\n".join(parts) + "\n}"
    try:
        doc = _graphql_raw_retry(query)
    except Exception as exc:
        # 一批全挂**不致命**：这批的行没写成 ⇒ 下一轮同步按 diff 补回来
        # （行重建是「全删 + 按序重加」，少加的行下一轮会以 adds 的形式补上）。
        print(f"  ! 批量写整批失败（{len(fields)} 条）：{str(exc)[:200]}")
        return [None] * len(fields), [str(exc)[:300]]
    data = doc.get("data") or {}
    errs: list[str] = []
    for e in doc.get("errors") or []:
        errs.append(json.dumps(e, ensure_ascii=False)[:300])
    out: list[dict | None] = []
    for i in range(len(fields)):
        v = data.get(f"f{i}")
        out.append(v if isinstance(v, dict) else None)
    return out, errs


def resolve_content_ids(urls: list[str]) -> list[str | None]:
    """批量把 PR/issue 的 URL 解析成 node id（GraphQL alias，一次 10 个）。

    串行用 REST 解析 = 上千次子进程调用；这里一次请求查 10 个，
    整板重建的解析开销从 ~20 分钟降到 ~2 分钟。
    """
    out: list[str | None] = [None] * len(urls)
    for start in range(0, len(urls), BATCH_SIZE):
        chunk = urls[start : start + BATCH_SIZE]
        parts = []
        for u in chunk:
            try:
                repo, num, kind = parse_github_url(u)
            except ValueError:
                continue
            owner, _, name = repo.partition("/")
            if kind == "pulls":
                parts.append(
                    f'repository(owner: "{owner}", name: "{name}")'
                    f"{{ pullRequest(number: {num}) {{ id }} }}"
                )
            else:
                parts.append(
                    f'repository(owner: "{owner}", name: "{name}")'
                    f"{{ issue(number: {num}) {{ id }} }}"
                )
        if not parts:
            continue
        query = "query {\n" + "\n".join(f"f{i}: {p}" for i, p in enumerate(parts)) + "\n}"
        try:
            doc = _graphql_raw(query)
        except Exception as exc:
            print(f"  ! 批量解析 node id 失败：{str(exc)[:200]}")
            continue
        data = doc.get("data") or {}
        for i, u in enumerate(chunk):
            v = data.get(f"f{i}") or {}
            node = (v.get("pullRequest") or v.get("issue") or {}).get("id")
            out[start + i] = node
    return out


def wait_board_drained(number: int, timeout: int = 900) -> int:
    """等删行**真正生效**再开始加行。

    Projects 的删行是**异步**的：`deleteProjectV2Item` 立刻返回，行还在板上。
    不等就重建 ⇒ **迟到的 delete 会把刚加回去的行一起抹掉**
    （2026-10-27 实测：#4 重建日志写着「1113 行重排（跳过 0）」，几十分钟后
    却有 2 条 PR + 1 条草稿行在板上消失、行序也悄悄错位 —— 迟到的 delete 干的）。

    ⇒ 删完轮询 `totalCount`，等它真的降下来（趋近 0）再加行。
    返回等到的最终行数。
    """
    deadline = time.time() + timeout
    last = -1
    while time.time() < deadline:
        n = project_item_count(number)
        if n != last:
            print(f"  … 等待删行生效：板上还剩 {n} 行")
            last = n
        if n <= 0:
            print("  ✓ 板上已排空，开始按序回填")
            return 0
        time.sleep(5)
    print(f"  ! 等待删行生效超时（板上还剩 {last} 行）——继续回填")
    return last


def project_item_count(number: int) -> int:
    """板上的行数（一次轻量查询；totalCount 与实际分页数一致 ✓）。"""
    data = gql(
        """
        query($number: Int!) {
          organization(login: "oekit") {
            projectV2(number: $number) { items(first: 1) { totalCount } }
          }
        }
        """,
        number=str(number),
    )
    items = data["organization"]["projectV2"]["items"]
    return int(items.get("totalCount") or 0)


def rebuild_rows(pid: str, number: int, board_items: list[dict], plan: list[dict]) -> tuple[int, int]:
    """按 plan 重建看板行：先全删，再按序重加，最后回填推导列。

    **必须批量**：串行写一次 Projects 的 mutation ≈ 1.0s（CI 实测），
    1110 行的重建 = 5500+ 次串行写 ≈ 100 分钟；而重建期间看板是「半空」的
    （先全删、再按序重加）⇒ 越快越好。批量（10 个 alias 一发）后 ~15 分钟。

    返回 (成功行数, 跳过行数)。跳过 = 内容已被删掉（重加时 404），
    这类行本来就不该留在板上，跳过不影响其余行的顺序。
    """
    # 1) 先把板上的行删干净（批量）
    del_fields = [
        f'deleteProjectV2Item(input: {{projectId: "{pid}", itemId: "{it["id"]}"}})'
        "{ clientMutationId }"
        for it in board_items
    ]
    for chunk in _chunks(del_fields, BATCH_SIZE):
        gql_batch(chunk)
    # 删行是异步的 ⇒ 必须等板面真的排空再回填，否则迟到的 delete 会抹掉刚加的行
    wait_board_drained(number)

    drafts = [r for r in plan if r["draft"]]
    rest = [r for r in plan if not r["draft"]]
    ok = 0
    skipped = 0

    # 2) 草稿行先建（正文带换行 ⇒ 走 GraphQL 变量，塞不进批量）
    for r in drafts:
        try:
            iid = add_draft(pid, r["title"], r["body"])
        except Exception as exc:
            skipped += 1
            print(f"  ! 重建跳过 {r.get('title')}：{str(exc)[:200]}")
            continue
        for fid, oid in r["fields"]:
            set_field_safe(pid, iid, fid, option_id=oid)
        ok += 1

    # 3) 其余按规范序批量加（node id 也批量解析，省掉上千次 REST 子进程）
    node_ids = resolve_content_ids([r["url"] for r in rest])
    added: list[tuple[dict, str]] = []
    for start in range(0, len(rest), BATCH_SIZE):
        chunk = rest[start : start + BATCH_SIZE]
        ids = node_ids[start : start + BATCH_SIZE]
        fields = []
        for row, nid in zip(chunk, ids):
            if not nid:
                continue
            fields.append(
                f'addProjectV2ItemById(input: {{projectId: "{pid}", contentId: "{nid}"}})'
                "{ item { id } }"
            )
        if not fields:
            for row, nid in zip(chunk, ids):
                if not nid:
                    skipped += 1
                    print(f"  ! 重建跳过 {row.get('url')}：内容解析不到 node id")
            continue
        res, errs = gql_batch(fields)
        for (row, nid), r in zip([(c, n) for c, n in zip(chunk, ids) if n], res):
            item = (r or {}).get("item") or {}
            iid = item.get("id")
            if not iid:
                skipped += 1
                print(f"  ! 重建跳过 {row.get('url')}：入板失败")
                continue
            added.append((row, iid))
        for e in errs:
            print(f"  ! 批量入板报错：{e}")

    # 4) 推导列回填（批量）
    writes = []
    for row, iid in added:
        for fid, oid in row["fields"]:
            writes.append((iid, fid, oid))
    for chunk in _chunks(writes, BATCH_SIZE):
        gql_batch(
            [
                f'updateProjectV2ItemFieldValue(input: {{projectId: "{pid}", itemId: "{iid}", '
                f'fieldId: "{fid}", value: {{singleSelectOptionId: "{oid}"}}}})'
                "{ projectV2Item { id } }"
                for iid, fid, oid in chunk
            ]
        )
    ok += len(added)
    return ok, skipped


def maintain_row_order(
    proj: dict,
    plan: list[dict],
    apply: bool,
    force: bool = False,
) -> bool:
    """行序自愈入口：漂移 ⇒ 重建。返回是否真的重建了。"""
    if not row_order_drift(proj, plan):
        return False
    n = len(proj["items"])
    if not (force or n <= REORDER_MAX_AUTO_ROWS):
        print(
            f"  ! 行序漂移（{n} 行 > 自动重建阈值 {REORDER_MAX_AUTO_ROWS}）——"
            "不自动重建以免打穿配额；需要时手工跑 --reorder"
        )
        return False
    if not apply:
        print(f"  ! 行序漂移：将按 createdAt 倒序重建 {n} 行（dry-run，未写入）")
        return False
    print(f"  ! 行序漂移：按 createdAt 倒序重建 {n} 行")
    ok, skipped = rebuild_rows(proj["id"], proj["number"], proj["items"], plan)
    print(f"  ✓ 重建完成：{ok} 行重排（跳过 {skipped}）")
    return True


# ---------------------------------------------------------------------------
# Issue 大盘
# ---------------------------------------------------------------------------

# (pattern, kind, weight) — 打分制，避免单关键词误伤（如「错误变体」被裸「误」判成 Bug）
KIND_SIGNALS: list[tuple[re.Pattern[str], str, int]] = [
    # ---- Bug（只收“已经坏了”的表述，不收“提议防 X”）----
    (re.compile(r"fix\(|\[fix\]|\[bug\]", re.I), "Bug", 5),
    (re.compile(
        r"不存在|静默|崩溃|越权|泄露|泄漏|泄进|矛盾|陷阱|绕过|折叠"
        r"|撞车|被重打|双.*编码|签名错误|全体折叠|直连可绕过|仍写|仍是"
        r"|全部 panic|均 panic|全 panic",
        re.I,
    ), "Bug", 4),
    (re.compile(r"误标|误导|误判|误用|误报|错误输出|错误文本|渲染为 \{\}", re.I), "Bug", 3),
    (re.compile(r"残留|过期|不去重|重复执行|破坏不变量|只读约定未声明", re.I), "Bug", 2),
    # ---- Enhancement ----
    (re.compile(
        r"建议|支持|提供|增强|诉求|选项|变体|模式|门禁|防护|钩子|特性|扩展"
        r"|已就绪|选择器|可否|能否|无法|官方化|采纳|产品化|评估|复用|三态|探测"
        r"|缺[一-鿿]|缺[A-Z]|^缺|——缺|缺「|缺声明|缺返回|缺单边|缺联动|缺链接|缺能力",
        re.I,
    ), "Enhancement", 3),
    (re.compile(r"\[feature\]|\[feat\]|\[缺能力\]|增加.*校验|增加.*门禁|增加.*检查", re.I), "Enhancement", 3),
    # ---- Refactor ----
    (re.compile(r"归位|拆出|拆子包|拆嵌套|下线|收编|迁至|迁到|去 hertz 化|逐字节相同|两份|无人引用", re.I), "Refactor", 3),
    # ---- Docs ----
    (re.compile(
        r"\[(docs|migration|readme|godoc|llms|site|llms\.txt)([/\]])"
        r"|指南|文档化|未文档化|文档站|文档缺|README|CONTRIBUTING|AGENTS|llms\.txt",
        re.I,
    ), "Docs", 4),
    (re.compile(r"注释把|注释错误|注释写|godoc|文档示例|包文档", re.I), "Docs", 2),
    # ---- Chore ----
    (re.compile(r"\[(chore|deps|ci)\]|报告$|汇总$|矩阵漂移报告", re.I), "Chore", 3),
]


def infer_kind(title: str) -> str:
    """按信号打分归类；同分按 Bug > Enhancement > Refactor > Docs > Chore。"""
    scores = {"Bug": 0, "Enhancement": 0, "Refactor": 0, "Docs": 0, "Chore": 0}
    for pat, kind, weight in KIND_SIGNALS:
        if pat.search(title or ""):
            scores[kind] += weight
    if max(scores.values()) <= 0:
        return "Enhancement"
    for k in ("Bug", "Enhancement", "Refactor", "Docs", "Chore"):
        if scores[k] == max(scores.values()):
            return k
    return "Enhancement"


def infer_module(repo, title: str) -> str | None:
    """从 issue 所在仓推 Module；仓不在矩阵内时看标题前缀，再退回 meta。"""
    name = ""
    if isinstance(repo, dict):
        name = repo.get("name") or (repo.get("nameWithOwner") or "").split("/")[-1]
    elif isinstance(repo, str):
        # 既可能是 oekit/pkg，也可能是 https://github.com/oekit/pkg
        name = repo.rstrip("/").split("/")[-1]
    if name:
        return name
    m = re.match(r"\[([^\]/]+)", title or "")
    if m:
        return m.group(1).strip()
    return "meta"


def org_repos() -> list[str]:
    """org 下的全部仓（full_name 列表）。

    用于「按仓枚举」——`gh search` 有 **1000 条硬上限**，org 级搜索一旦超过
    就会静默截断 ⇒ 只能拆成按仓搜（单仓远不到 1000 条）。
    """
    raw = _gh_out(
        ["api", "--paginate", f"/orgs/{ORG}/repos?per_page=100", "--jq", ".[].full_name"]
    )
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _search_paged(kind: str, repo: str | None, state: str) -> list[dict]:
    """按 state 搜 issue/PR；repo=None 表示整个 org。

    按 createdAt 倒序返回（板子的行序 = 建行顺序 ⇒ 新的必须排在最前）。
    """
    argv = [
        "search", kind,
        "--state", state,
        "--limit", "1000",
        "--sort", "created",
        "--order", "desc",
        "--json", "repository,title,number,url,state,createdAt",
    ]
    if repo:
        argv += ["--repo", repo]
    else:
        argv += ["--owner", ORG]
    batch = json.loads(_gh_out(argv))
    if len(batch) >= 1000:
        print(
            f"  ! search {kind} {repo or ORG} state={state} 命中 1000 上限，可能被截断",
            file=sys.stderr,
        )
    return batch


def _list_repo_items(kind: str, repo: str) -> list[dict]:
    """按仓列 issue/PR（`gh pr/issue list` 走 GraphQL，不受 search 的 30 次/分限额）。

    顺序：**merged 先查** —— closed 里也含 merged，先查 merged 才保得住 MERGED 状态
    （否则合入过的 PR 会被标成「已关闭」）。

    补 repository 字段：`gh search` 的返回里有，`gh pr list` 没有 ⇒
    infer_module() 靠它推 Module 列，缺了会全落 meta。
    """
    is_pr = kind == "prs"
    _, _, name = repo.partition("/")
    states = ("open", "merged", "closed") if is_pr else ("open", "closed")
    out: list[dict] = []
    for st in states:
        cmd = [
            "pr" if is_pr else "issue", "list",
            "--repo", repo,
            "--state", st,
            "--limit", "1000",
            "--json", "number,title,url,createdAt,state",
        ]
        try:
            out += json.loads(_gh_out(cmd))
        except Exception as exc:
            print(f"  ! 列 {repo} 的 {kind} 失败：{str(exc)[:200]}", file=sys.stderr)
    for i in out:
        i["repository"] = {"nameWithOwner": repo, "name": name}
    return out


def _list_org_all(kind: str, skip_pull: bool) -> list[dict]:
    """org 侧的 issue/PR 全集。

    org 级搜索命中 1000 上限时**自动降级为按仓枚举**：
    截断的形态是「最老的那批永远查不到」⇒ 板上永远缺行
    （2026-10-25 实测：#4 的 PR 队列重建后少了 108 行——search 只给出最新的 1000 条）。
    """
    out: list[dict] = []
    seen: set[str] = set()

    def collect(batch: list[dict]) -> None:
        for i in batch:
            if i["url"] in seen:
                continue
            if skip_pull and "/pull/" in i["url"]:
                continue
            seen.add(i["url"])
            out.append(i)

    hit = False
    for state in ("open", "closed"):
        batch = _search_paged(kind, None, state)
        collect(batch)
        if len(batch) >= 1000:
            hit = True
    if not hit:
        out.sort(key=lambda i: i.get("createdAt") or "", reverse=True)
        return out

    print(f"  · {kind} 命中搜索上限 ⇒ 改为按仓枚举取全集", file=sys.stderr)
    out.clear()
    seen.clear()
    for repo in org_repos():
        collect(_list_repo_items(kind, repo))
    out.sort(key=lambda i: i.get("createdAt") or "", reverse=True)
    return out


def list_org_issues() -> list[dict]:
    """org 的全部 issue（不含 PR）。"""
    return _list_org_all("issues", skip_pull=True)


def sync_issue_board(apply: bool, force_reorder: bool = False) -> None:
    print("\n=== #1 Issue 大盘 ===")
    proj = load_project(PROJECT_ISSUE)
    status_opts = opt_map(proj["fields"].get("Status"))
    kind_opts = opt_map(proj["fields"].get("Kind"))
    mod_opts = opt_map(proj["fields"].get("Module"))
    status_id = proj["fields"]["Status"]["id"]
    kind_id = proj["fields"].get("Kind", {}).get("id")
    mod_id = proj["fields"].get("Module", {}).get("id")

    by_url = {i["url"]: i for i in proj["items"] if i["url"]}
    issues = list_org_issues()
    print(f"org issues={len(issues)} board={len(proj['items'])}")
    # `projectV2.items` 会漏行 ⇒ 差集先用权威视角复核，避免把「已在板上的行」
    # 当成缺行（重复添加 + 推导列永远不自愈）
    patch_board_by_authoritative(by_url, issues, PROJECT_ISSUE)

    adds: list[dict] = []
    syncs: list[dict] = []
    for iss in issues:
        # gh search 返回小写 open/closed，GraphQL 是大写 OPEN/CLOSED——统一不敏感比较
        cur_status = (by_url.get(iss["url"]) or {}).get("fv", {}).get("Status")
        want_status = want_issue_status(iss["state"], cur_status)
        want_kind = infer_kind(iss["title"])
        want_mod = infer_module(iss.get("repository", ""), iss["title"])
        if iss["url"] not in by_url:
            adds.append(
                {
                    **iss,
                    "want_status": want_status,
                    "want_kind": want_kind,
                    "want_mod": want_mod,
                }
            )
            continue
        item = by_url[iss["url"]]
        cur_status = item["fv"].get("Status")
        cur_kind = item["fv"].get("Kind")
        cur_mod = item["fv"].get("Module")
        # Kind/Module 是推导列，跟规则走；Status 跟 state 走
        if (
            cur_status != want_status
            or (want_kind and cur_kind != want_kind)
            or (want_mod and cur_mod != want_mod)
        ):
            syncs.append(
                {
                    "id": item["id"],
                    "title": iss["title"],
                    "status": want_status,
                    "kind": want_kind,
                    "mod": want_mod,
                    "cur_kind": cur_kind,
                    "cur_mod": cur_mod,
                }
            )

    for a in adds:
        print(f"  + {a['url']}  {a['want_status']}/{a['want_kind']}/{a['want_mod']}")
    for s in syncs:
        bits = []
        if s["status"]:
            bits.append(s["status"])
        if s["kind"] and s["kind"] != s["cur_kind"]:
            bits.append(f"kind:{s['cur_kind']}→{s['kind']}")
        if s["mod"] and s["mod"] != s["cur_mod"]:
            bits.append(f"mod:{s['cur_mod']}→{s['mod']}")
        print(f"  ~ {s['title'][:48]}  → {'/'.join(bits)}")

    # —— 行序：规范序 = createdAt 倒序（新的在最前）——
    # 漂移时走重建路径（重建里已包含新增行 + 推导列回填，不必再走增量）。
    want_fields = {
        iss["url"]: [
            ("Kind", infer_kind(iss["title"])),
            ("Module", infer_module(iss.get("repository", ""), iss["title"])),
        ]
        for iss in issues
    }
    plan = build_row_plan(proj, issues, want_fields)
    if maintain_row_order(proj, plan, apply, force=force_reorder):
        return

    if not apply:
        print("  (dry-run)")
        return

    # 预检：推导出来的模块名必须在 Module 字段选项里（#67）。
    # 旧实现遇到缺选项时**静默降级写 meta**（日志还打印意图值）⇒ 板上 62 行
    # 永远 meta、审计永远红、同步器永远修不好自己。字段模板与矩阵漂了 ⇒ 报错判红。
    wanted_mods = {a["want_mod"] for a in adds if a.get("want_mod")}
    wanted_mods |= {s["mod"] for s in syncs if s.get("mod")}
    unknown_mods = sorted(wanted_mods - set(mod_opts))
    if unknown_mods:
        print(f"❌ Module 字段缺选项：{unknown_mods} —— 字段模板与矩阵/仓名漂移了")
        print("   修法：给 Project 的 Module 字段补上这些选项（或回滚矩阵改动）；"
              "不许静默降级写 meta（sync-projects #67）")
        raise SystemExit(1)

    def assign(iid: str, status: str, kind: str | None, mod: str | None) -> None:
        if status in status_opts:
            set_field_safe(proj["id"], iid, status_id, option_id=status_opts[status])
        if kind and kind in kind_opts and kind_id:
            set_field_safe(proj["id"], iid, kind_id, option_id=kind_opts[kind])
        if mod and mod in mod_opts and mod_id:
            set_field_safe(proj["id"], iid, mod_id, option_id=mod_opts[mod])

    for a in adds:
        iid = add_url_safe(proj["id"], a["url"])
        if not iid:
            continue
        assign(iid, a["want_status"], a["want_kind"], a["want_mod"])
    for s in syncs:
        assign(s["id"], s["status"], s["kind"], s["mod"])


# ---------------------------------------------------------------------------
# PR 审查队列
# ---------------------------------------------------------------------------

# conventional commit 类型 → Scope（优先于正文关键词）
CC_TYPE_RE = re.compile(
    r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(?:\(|:|!)",
    re.I,
)
CC_TO_SCOPE = {
    "feat": "feat",
    "fix": "fix",
    "docs": "docs",
    "style": "chore",
    "refactor": "refactor",
    "perf": "feat",
    "test": "chore",
    "build": "deps",
    "ci": "ci",
    "chore": "chore",
    "revert": "chore",
}

SCOPE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bdocs?\b|\[docs?\]|文档|README|godoc|llms", re.I), "docs"),
    (re.compile(r"\bfix\b|\[fix\]|修复|bugfix", re.I), "fix"),
    (re.compile(r"\brefactor\b|重构|归位|拆", re.I), "refactor"),
    (re.compile(r"\bci\b|workflow|action|门禁", re.I), "ci"),
    (re.compile(r"\bdeps\b|依赖|dependabot|bump ", re.I), "deps"),
    (re.compile(r"\bchore\b|杂项", re.I), "chore"),
    (re.compile(r"\bfeat\b|特性|新增|支持|增强", re.I), "feat"),
]


def infer_scope(title: str) -> str:
    """Scope：先认 conventional commit 类型，再落关键词，最后 feat。"""
    m = CC_TYPE_RE.match(title or "")
    if m:
        t = m.group(1).lower()
        if t == "chore" and re.search(r"\bdeps\b|dependabot|bump |依赖", title, re.I):
            return "deps"
        return CC_TO_SCOPE.get(t, "chore")
    for pat, scope in SCOPE_RULES:
        if pat.search(title):
            return scope
    return "feat"


def infer_review(state: str) -> str:
    """gh search prs state: open | merged | closed。"""
    s = (state or "").upper()
    if s == "OPEN":
        return "待审"
    if s == "MERGED":
        return "已合入"
    return "已关闭"


# Review 字段的**人工流转态**：PR 还开着时，人会在板上把它挪进这几档。
MANUAL_REVIEW_STATES = ("审阅中", "需修改", "可合入")

# Status 字段的人工态：issue 还开着时，人可以在板上标 In Progress。
MANUAL_STATUS_STATES = ("In Progress",)


def want_issue_status(issue_state: str, cur: str | None) -> str:
    """Status 该取什么值——和 want_review 同一套「脚本 / 人工分权」。

    closed ⇒ Done（终态，脚本说了算）；open ⇒ 人工挪到 In Progress 的不许被冲掉，
    其余落 Todo。
    """
    if (issue_state or "").upper() == "CLOSED":
        return "Done"
    if cur in MANUAL_STATUS_STATES:
        return cur
    return "Todo"


def want_review(pr_state: str, cur: str | None) -> str:
    """Review 该取什么值——分清「脚本说了算」与「人工说了算」。

    - PR 落到终态（merged / closed）⇒ 脚本说了算：已合入 / 已关闭；
    - PR 还开着 ⇒ 人工在板上流转（审阅中 / 需修改 / 可合入），**脚本不能冲掉**；
      只有还没人动过（当前为空）时才落 待审。

    为什么必须这么分：旧实现对**每一行**都写 infer_review(state)
    ⇒ 人工把 PR 挪到「审阅中」，每小时的定时同步就把它打回「待审」，
    人工流转被脚本吃掉（Review 字段有 6 档，脚本只会写 3 档，
    另外 3 档正是人工流转用的）。
    """
    s = (pr_state or "").upper()
    if s in ("MERGED", "CLOSED"):
        return infer_review(s)
    if cur in MANUAL_REVIEW_STATES:
        return cur
    return "待审"


def list_org_prs() -> list[dict]:
    """org 自家仓的全部 PR（跨仓 PR 不在其中，靠事件驱动的 --link 入板）。"""
    return _list_org_all("prs", skip_pull=False)


def ensure_pr_board_note(proj: dict) -> None:
    """确保 #4 板上的 SOP 备注行在。

    这行是**手工行**（Projects 的 draft issue），脚本不认它 ⇒ 丢了就永久没了
    （2026-10-27 实测：行序重建之后它从板上消失，脚本不会补）。
    ⇒ 每轮同步检查一次，缺了就重建。
    位置说明：新建的行只能追加到末尾 ⇒ 想要它在板首，等下次重建（plan 里草稿排最前）。
    """
    if any((it.get("title") or "") == PR_BOARD_NOTE_TITLE for it in proj["items"]):
        return
    print(f"  + SOP 备注行缺失 ⇒ 重建（{PR_BOARD_NOTE_TITLE}）")
    try:
        iid = add_draft(proj["id"], PR_BOARD_NOTE_TITLE, PR_BOARD_NOTE_BODY)
        print(f"  ✓ SOP 备注行已重建：{iid}")
    except Exception as exc:
        print(f"  ! SOP 备注行重建失败：{str(exc)[:200]}")


def sync_pr_board(apply: bool, force_reorder: bool = False) -> None:
    print("\n=== #4 PR 审查队列 ===")
    proj = load_project(PROJECT_PR)
    review_opts = opt_map(proj["fields"].get("Review"))
    scope_opts = opt_map(proj["fields"].get("Scope"))
    review_id = proj["fields"]["Review"]["id"]
    scope_id = proj["fields"].get("Scope", {}).get("id")

    by_url = {i["url"]: i for i in proj["items"] if i["url"]}
    prs = list_org_prs()
    print(f"org prs={len(prs)} board={len(proj['items'])}")
    # `projectV2.items` 会漏行 ⇒ 差集先用权威视角复核，避免把「已在板上的行」
    # 当成缺行（重复添加 + 推导列永远不自愈）
    patch_board_by_authoritative(by_url, prs, PROJECT_PR)
    ensure_pr_board_note(proj)

    adds: list[dict] = []
    syncs: list[dict] = []
    for pr in prs:
        cur_review = (by_url.get(pr["url"]) or {}).get("fv", {}).get("Review")
        want_rev = want_review(pr["state"], cur_review)
        want_scope = infer_scope(pr["title"])
        if pr["url"] not in by_url:
            adds.append({**pr, "want_review": want_rev, "want_scope": want_scope})
            continue
        item = by_url[pr["url"]]
        cur_scope = item["fv"].get("Scope")
        # Review：终态由脚本说了算，在途的人工流转态由人工说了算；Scope 是推导列，跟标题走
        if cur_review != want_rev or (want_scope and cur_scope != want_scope):
            syncs.append(
                {
                    "id": item["id"],
                    "title": pr["title"],
                    "review": want_rev,
                    "scope": want_scope,
                    "cur_scope": cur_scope,
                }
            )

    for a in adds:
        print(f"  + {a['url']}  {a['want_review']}/{a['want_scope']}")
    for s in syncs:
        bits = [s["review"]]
        if s.get("scope") and s["scope"] != s.get("cur_scope"):
            bits.append(f"scope:{s.get('cur_scope')}→{s['scope']}")
        print(f"  ~ {s['title'][:48]}  → {'/'.join(bits)}")

    # —— 行序：规范序 = createdAt 倒序（新的在最前）——
    # #4 有 1100+ 行 ⇒ 一次重建 ≈ 4400 次写，**超过自动阈值**：
    # 漂移时只告警并提示 --reorder（避免每小时定时任务把配额打穿）。
    want_fields = {
        pr["url"]: [
            (
                "Review",
                want_review(
                    pr["state"], (by_url.get(pr["url"]) or {}).get("fv", {}).get("Review")
                ),
            ),
            ("Scope", infer_scope(pr["title"])),
        ]
        for pr in prs
    }
    plan = build_row_plan(proj, prs, want_fields)
    if maintain_row_order(proj, plan, apply, force=force_reorder):
        return

    if not apply:
        print("  (dry-run)")
        return

    def assign(iid: str, review: str, scope: str | None) -> None:
        if review in review_opts:
            set_field_safe(proj["id"], iid, review_id, option_id=review_opts[review])
        if scope and scope in scope_opts and scope_id:
            set_field_safe(proj["id"], iid, scope_id, option_id=scope_opts[scope])

    for a in adds:
        iid = add_url_safe(proj["id"], a["url"])
        if not iid:
            continue
        assign(iid, a["want_review"], a["want_scope"])
    for s in syncs:
        assign(s["id"], s["review"], s["scope"])


# ---------------------------------------------------------------------------
# 版本大盘 + 矩阵健康
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 模块清单：真相源 = matrix-tools/matrix.py（唯一事实源）
# ---------------------------------------------------------------------------
#
# 为什么不能在本文件里手抄一份（2026-10-25 实测踩坑）：
#   本文件原来硬编码 21 个模块，而 matrix.py 早已扩到 24 个（+kitx / +etcdx / +k8s）
#   ⇒ 版本大盘少 3 行主模块，且**每小时的全量同步不会补**（它读的就是这份硬编码
#     清单）。副本漂移的形态是「静默少数据」：看板自己不会报错，只是一直缺行。
#   同理，嵌套模块原来靠**扫 tag**发现 ⇒ 真源已删掉的模块（data/all，目录已删、
#     仓库里还留着 all/v0.1.1 旧 tag）会被当成「活模块」重新建行 ⇒ 陈旧行删不掉，
#     每次全量同步还会把它复活。
#
# 现在：真相源优先从 matrix.py 读（本地工作区 / CI 都可指过去），读不到时用内嵌
# 副本兜底（CI 里只 checkout 了本仓），并且**比对两份是否一致**——不一致就显式
# 告警，把「静默少数据」变成「显式漂移」。
_FALLBACK_MODULES = [
    "pkg", "logx", "concurrency", "core", "authx", "metrics", "tracing",
    "registry", "gormx", "redisx", "etcdx", "data", "httpx", "network",
    "timertask", "middleware", "k8s", "nns", "nns-endpoint", "bootstrap",
    "hertz", "kitex", "workflow",
]

# 嵌套模块：(父仓, 仓内路径) —— 与 matrix.py 的 NESTED_MODULES 同构。
# 注意 kitex 有一条**多层**路径：observability/tracing/instrumentation/kitexotel。
_FALLBACK_NESTED = [
    ("bootstrap", "nacos"), ("bootstrap", "obs"), ("logx", "sink"),
    ("logx", "hlog"), ("logx", "hertzlog"), ("logx", "kitexlog"),
    ("timertask", "redis"), ("nns", "nacos"), ("registry", "nacosimpl"),
    ("registry", "nacos"),
    ("kitex", "observability/tracing/instrumentation/kitexotel"),
    ("kitex", "istio"), ("kitex", "cmd/thrift2openapi"),
    ("tracing", "gormotel"), ("tracing", "redisotel"),
    ("core", "transport/hertzbridge"), ("hertz", "crudh"),
    ("hertz", "validatorh"), ("hertz", "health/redischeck"),
    ("hertz", "render"), ("hertz", "hertzotel"), ("hertz", "hertztracer"),
    ("kitex", "nacosgov"),
]

# 主模块默认 Layer（新行落板时用；嵌套行继承父级）。
# 取自站点 docs/index.md 的「能力层」分组：基础库→基础、数据访问→数据、
# 通信·服务治理→网络/治理、应用引导·框架生态→服务（workflow→工具）。
#
# ⚠️ **kitex-examples 已退出矩阵**（matrix.py 的 MODULES 里没有了）⇒ 从 Layer 表清掉。
# 留着它 ⇒ 一条永远建不出行的幽灵条目（矩阵里没有的模块不该占层位）。
LAYER_BY_MODULE = {
    "pkg": "基础", "concurrency": "基础", "core": "基础", "authx": "基础",
    "logx": "基础", "metrics": "基础", "tracing": "基础",
    "data": "数据", "gormx": "数据", "redisx": "数据", "etcdx": "数据",
    "timertask": "数据",
    "httpx": "网络", "network": "网络",
    "registry": "治理", "nns": "治理", "nns-endpoint": "治理",
    "middleware": "服务", "bootstrap": "服务", "hertz": "服务", "kitex": "服务",
    "k8s": "服务",
    "workflow": "工具",
}


def _matrix_truth_path() -> Path | None:
    """定位 matrix-tools/matrix.py（模块矩阵唯一事实源）。找不到返回 None。

    探测顺序：MATRIX_TOOLS_PATH 环境变量 → 本仓克隆的兄弟目录 → 当前工作目录。
    本仓（oekit/.github）克隆在 <workspace>/.github ⇒ 兄弟目录即
    <workspace>/matrix-tools/matrix.py。
    """
    cands: list[Path] = []
    env = os.environ.get("MATRIX_TOOLS_PATH")
    if env:
        p = Path(env)
        cands.append(p / "matrix.py" if p.is_dir() else p)
    here = Path(__file__).resolve()
    cands.append(here.parents[2] / "matrix-tools" / "matrix.py")
    cands.append(Path.cwd() / "matrix-tools" / "matrix.py")
    cands.append(Path.cwd().parent / "matrix-tools" / "matrix.py")
    for c in cands:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def load_truth() -> tuple[list[str], list[tuple[str, str]], str]:
    """返回 (主模块清单, 嵌套清单[(父仓, 路径)], 来源说明)。

    真相源 = matrix.py；读不到时退回内嵌副本并说明来源（不是静默）。
    """
    path = _matrix_truth_path()
    if path is None:
        return (
            list(_FALLBACK_MODULES),
            list(_FALLBACK_NESTED),
            "内嵌副本（未找到 matrix.py）",
        )
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("oekit_matrix_truth", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        modules = list(mod.MODULES)
        nested = [(n["repo"], n["path"]) for n in mod.NESTED_MODULES]
    except Exception as exc:  # 真相源坏了 ⇒ 用副本兜底，但要说出来
        print(f"::warning::真相源 {path} 读取失败（{exc}）——退回内嵌副本")
        return (
            list(_FALLBACK_MODULES),
            list(_FALLBACK_NESTED),
            f"内嵌副本（{path} 读取失败）",
        )
    if modules != list(_FALLBACK_MODULES) or nested != list(_FALLBACK_NESTED):
        print(
            f"::warning::内嵌副本与真相源 {path} 不一致"
            f"（副本 {len(_FALLBACK_MODULES)} 主/{len(_FALLBACK_NESTED)} 嵌套，"
            f"真相源 {len(modules)} 主/{len(nested)} 嵌套）——以真相源为准；"
            "请把 scripts/sync-projects.py 的 _FALLBACK_* 更新到一致"
        )
    return modules, nested, str(path)


def latest_tags(repo: str) -> list[str]:
    """Return recent root tags, newest first (vX.Y.Z only)."""
    # ⚠️ 这条路径**必须**带瞬时重试：实测 2026-10-29 oekit/workflow run#79
    # 就是死在 `gh api repos/.../tags` 的 **HTTP 504**（"We couldn't respond to
    # your request in time"）上 ⇒ 整轮「刷新版本与健康度」直接红。
    raw = _gh_out(
        ["api", f"repos/{ORG}/{repo}/tags?per_page=100", "--jq", "[.[].name]"]
    )
    tags = json.loads(raw)
    root = [t for t in tags if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    return root


def parse_nested_tag(tag: str) -> tuple[str, str] | None:
    """拆嵌套 tag：<仓内路径>/vX.Y.Z → (路径, 版本)。不是嵌套 tag 返回 None。

    ⚠️ 必须 **rsplit** 而不是 split：嵌套路径可以是多层的
    （kitex 的 observability/tracing/instrumentation/kitexotel）。
    split("/", 1) 会把 path 切成 "observability"、ver 切成
    "tracing/instrumentation/kitexotel/v0.1.0" ⇒ 版本号正则不匹配 ⇒
    这个嵌套模块永远发现不了（2026-10-25 实测：kitexotel 在看板上一直缺行）。
    """
    if "/" not in tag:
        return None
    path, ver = tag.rsplit("/", 1)
    if not re.fullmatch(r"v\d+\.\d+\.\d+", ver):
        return None
    return path, ver


def nested_tags(repo: str) -> dict[str, list[str]]:
    """嵌套模块 tag：<仓内路径>/vX.Y.Z → {路径: [ver, ...] 新→旧}。"""
    raw = _gh_out(
        ["api", f"repos/{ORG}/{repo}/tags?per_page=100", "--jq", "[.[].name]"]
    )
    tags = json.loads(raw)
    out: dict[str, list[str]] = {}
    for t in tags:
        parsed = parse_nested_tag(t)
        if parsed is None:
            continue
        path, ver = parsed
        out.setdefault(path, []).append(ver)

    def key(v: str) -> tuple[int, ...]:
        return tuple(int(x) for x in v.lstrip("v").split("."))

    for p in out:
        out[p].sort(key=key, reverse=True)
    return out


def module_exists(title: str) -> bool:
    """看板行对应的仓（或仓内目录）是否**仍然存在**。

    title 形如 `data`（主模块）或 `data/all`（嵌套模块）。
    用于陈旧行清理：矩阵真源已移除、且仓/路径在 GitHub 上确实没了 ⇒ 才是陈旧行。
    反之（矩阵外的单元，如伞仓 oekit / matrix-tools / .github）一律不动。
    """
    if "/" in title:
        repo, path = title.split("/", 1)
        argv = ["gh", "api", f"repos/{ORG}/{repo}/contents/{path}"]
    else:
        argv = ["gh", "api", f"repos/{ORG}/{title}"]
    # ⚠️ 这里**不能**用「非零退出码 = 不存在」的裸判断：
    # GitHub 抖一下（502/504）时 gh 同样非零退出 ⇒ 会被读成「仓已消失」
    # ⇒ **误删**板上还活着的行（陈旧行清理的下一步就是删它）。
    # ⇒ 瞬时故障重试；仍失败则**抛**（读不到 ≠ 不存在），让本轮跳过清理。
    detail = ""
    for i in range(GH_TRIES):
        p = subprocess.run(argv, capture_output=True, text=True)
        if p.returncode == 0:
            return True
        detail = (p.stderr or p.stdout or "").strip()
        if not _is_transient(detail):
            # 404 = 真的不存在 ⇒ False（**不是** True）。
            # ⚠️ 判据要写「是不是 404」再取反：直接 `return "HTTP 404" in detail`
            #    会把「确实是 404」当成「存在」⇒ 不存在的仓被判成存在
            #    ⇒ 陈旧行清理**永远不生效**（陈旧行永远留着）。
            #    其它错误（403/401）也不该当成「不存在」⇒ 一律 False。
            if "HTTP 404" in detail or "Not Found" in detail:
                return False
            print(f"  ! 探测 {title} 是否存在失败（非 404，也非瞬时）：{detail[:160]}",
                  file=sys.stderr)
            return False
        if i + 1 < GH_TRIES:
            time.sleep(_retry_wait(detail, i))
    raise RuntimeError(
        f"探测 {title} 是否存在失败（瞬时故障重试 {GH_TRIES} 次仍失败）：{detail[:200]}"
    )


def delete_item(pid: str, item_id: str) -> None:
    """删掉看板行（陈旧行清理用）。"""
    gql(
        f"""
        mutation {{
          deleteProjectV2Item(input: {{
            projectId: "{pid}", itemId: "{item_id}"
          }}) {{ clientMutationId }}
        }}
        """
    )


def _view_config(number: int) -> tuple[str, list[dict], dict[str, dict]]:
    """返回 (project id, 视图列表（含可见列）, 字段表 name->field)。

    视图 id 会变，故按**名字**定位，不写死 id。
    注意：读 `ProjectV2View.configuration` 会触发 GitHub 服务端错误，
    所以列要从 `ProjectV2View.fields` 读。
    """
    data = gql(
        """
        query($org: String!, $number: Int!) {
          organization(login: $org) {
            projectV2(number: $number) {
              id
              fields(first: 50) {
                nodes {
                  ... on ProjectV2Field { id name }
                  ... on ProjectV2SingleSelectField {
                    id name
                    options { id name }
                  }
                }
              }
              views(first: 20) {
                nodes {
                  id
                  name
                  filter
                  layout
                  fields(first: 20) {
                    nodes {
                      ... on ProjectV2Field { id name }
                      ... on ProjectV2SingleSelectField { id name }
                    }
                  }
                }
              }
            }
          }
        }
        """,
        org=ORG,
        number=str(number),
    )
    proj = data["organization"]["projectV2"]
    fields = {f["name"]: f for f in proj["fields"]["nodes"]}
    views = [
        {
            "id": v["id"],
            "name": v.get("name"),
            "filter": v.get("filter") or "",
            "layout": v.get("layout"),
            "columns": [n.get("name") for n in v.get("fields", {}).get("nodes", [])],
        }
        for v in proj["views"]["nodes"]
    ]
    return proj["id"], views, fields


def project_views(number: int) -> tuple[str, list[dict]]:
    """返回 (project id, 视图列表)。视图 id 会变，故按**名字**定位，不写死 id。"""
    pid, views, _fields = _view_config(number)
    return pid, views


def roll_recent_changes_view(apply: bool) -> None:
    """滚动「近期变更」视图的过滤窗口：updated:>=<今天 - N 天>。

    Projects 的过滤器 DSL **只认固定日期**——相对日期会被判非法
    （实测 `updated:>=now-7d` ⇒ "Invalid value >=now-7d for updated.
    Fix by using date format YYYY-MM-DD"）。
    ⇒ 窗口必须有人滚，否则视图单调膨胀成「全部行」，「近期变更」名存实亡。

    每轮同步滚一次（日期没变就不写 ⇒ 一天最多一次 API 写）。
    写失败只告警不抛错：视图配置不是看板数据，挂了不该拖垮整轮同步。
    """
    try:
        _pid, views = project_views(PROJECT_VERSION)
    except Exception as exc:
        print(f"  ! 读取视图列表失败（{exc}）——跳过窗口滚动")
        return
    target = next((v for v in views if v.get("name") == RECENT_VIEW_NAME), None)
    if not target:
        print(f"  ! 视图「{RECENT_VIEW_NAME}」不存在——跳过窗口滚动")
        return
    start = (
        datetime.date.today() - datetime.timedelta(days=RECENT_WINDOW_DAYS)
    ).isoformat()
    want = f"updated:>={start}"
    cur = target.get("filter") or ""
    if cur == want:
        return
    print(f"  ~ {RECENT_VIEW_NAME} 窗口：{cur or '(空)'} → {want}")
    if not apply:
        return
    _write_view_filter(target["id"], want)


def sync_pinned_view_configs(apply: bool) -> None:
    """把视图的过滤器与可见列钉死（#1 / #2 / #4）。

    过滤器：语义型视图的值固定（如「嵌套模块」= `parent:*`），写错会让视图恒为
    0 行，而且看板上不报错——只能靠这道钉子兜住。
    旧值 `nested:*` 里的 nested 是个**不存在的字段名**（Projects DSL 里没有 nested）
    ⇒ 「嵌套模块」视图实测恒为空。

    可见列：列序 = 视图里字段的顺序，钉死它可防 UI 上被人手拖乱。

    分组不在这里：Group by / Column by **写不了**（见 PINNED_GROUPS 的说明），
    只在这里声明期望值、漂移时告警。
    """
    for number, spec in PINNED_VIEWS.items():
        try:
            _pid, views, fields = _view_config(number)
        except Exception as exc:
            print(f"  ! 读取 #{number} 视图配置失败（{exc}）——跳过")
            continue
        by_name = {v["name"]: v for v in views}
        for name, want in spec.items():
            v = by_name.get(name)
            if not v:
                print(f"  ! #{number} 视图「{name}」不存在——跳过")
                continue
            want_filter = want.get("filter")
            if want_filter is not None and (v.get("filter") or "") != want_filter:
                print(f"  ~ #{number} {name} 过滤器：{v.get('filter') or '(空)'} → {want_filter}")
                if apply:
                    _write_view_filter(v["id"], want_filter)
            want_cols = want.get("columns")
            if want_cols:
                want_ids = [fields[c]["id"] for c in want_cols if c in fields]
                cur_ids = [fields[c]["id"] for c in v["columns"] if c in fields]
                # 比**集合**而不是序列：实测 visibleFieldIds 写进去的顺序会被 GitHub
                # 按「项目字段顺序」归一（写 [Kind,Title,Module,Status,Created] 读回来
                # 仍是 Title|Status|Created|Kind|Module）⇒ 按序列比对会导致每轮同步
                # 都判定「列不一样」而重写（噪音，且会冲掉 UI 里拖出来的列序）。
                if sorted(cur_ids) != sorted(want_ids):
                    print(f"  ~ #{number} {name} 列：{v['columns']} → {want_cols}")
                    if apply:
                        _write_view_columns(v["id"], want_ids)


def _write_view_columns(view_id: str, field_ids: list[str]) -> None:
    """写视图可见列（顺序即列序）；失败只告警不抛错（视图配置挂了不该拖垮看板同步）。"""
    ids = ", ".join(f'"{i}"' for i in field_ids)
    try:
        gql(
            f"""
            mutation {{
              updateProjectV2View(input: {{
                viewId: "{view_id}",
                configuration: {{ visibleFieldIds: [{ids}] }}
              }}) {{ projectV2View {{ id name }} }}
            }}
            """
        )
    except Exception as exc:
        print(f"  ! 写视图可见列失败（{exc}）——看板数据不受影响，继续")


def check_pinned_groups(apply: bool = False) -> None:
    """分组（Group by / Column by）只能手点，脚本只能**声明期望值**。

    读分组要靠 GraphQL 的 groupByFields —— 实测该字段在所有板上都返回空
    （Projects v2 的公开 API 不暴露视图的分组）⇒ 这里**做不了自动校验**，
    只把期望值打印出来供人工对照（README 里也写了同样的表）。
    apply=True 时不打印，避免每次定时同步都刷一堆没有信息量的日志。
    """
    if apply:
        return
    for number, groups in PINNED_GROUPS.items():
        for name, field in groups.items():
            print(f"  · #{number} 视图「{name}」期望分组：{field}（只能 UI 落盘，脚本无法校验）")


def _write_view_filter(view_id: str, want: str) -> None:
    """写视图过滤器；失败只告警不抛错（视图配置挂了不该拖垮看板同步）。

    过滤器值里**可能带双引号**（单选字段的 DSL 就是 `review:"待审"` 这种写法）
    ⇒ 必须走 **GraphQL 变量**，把值拼进 query 字符串会打成非法语法：
    实测 2026-10-25，#4 的「可合入 / 已关闭」两个视图的过滤器就是这么写失败的
    （报错被截断成 "写视图过滤器失败"，差点被当成配额问题）。
    """
    try:
        gql(
            """
            mutation($filter: String!) {
              updateProjectV2View(input: {
                viewId: "%s", filter: $filter
              }) { projectV2View { id name filter } }
            }
            """
            % view_id,
            filter=want,
        )
    except Exception as exc:
        print(f"  ! 写视图过滤器失败（{exc}）——看板数据不受影响，继续")


def add_draft(pid: str, title: str, body: str = "") -> str:
    """建一行草稿（看板里的手工行）。

    正文与标题走 **GraphQL 变量**：GraphQL 的字符串字面量里不能有裸换行，
    拼进 query 字符串会让整个 mutation 变成 "Expected string or block string,
    but it was malformed" ⇒ 草稿行**建不出来**（2026-10-25 实测：
    #4 的行序重建跑完后，手工行没回来；根因就是这里没转义换行）。
    """
    data = gql(
        """
        mutation($title: String!, $body: String) {
          addProjectV2DraftIssue(input: {
            projectId: "%s", title: $title, body: $body
          }) { projectItem { id } }
        }
        """
        % pid,
        title=title,
        body=body or "",
    )
    return data["addProjectV2DraftIssue"]["projectItem"]["id"]


def remote_install_line(repo: str) -> str | None:
    """README go get line version, fetched from default branch."""
    try:
        # 走 _gh_out（带瞬时重试）而不是裸 check_output：GitHub 抖一下时
        # 裸调用会把版本行静默读成「没有」⇒ 板上安装行被写成空。
        raw = _gh_out(
            [
                "api", f"repos/{ORG}/{repo}/readme",
                "--jq", ".content",
            ]
        )
    except subprocess.CalledProcessError:
        return None
    except RuntimeError:
        # 重试耗尽仍是瞬时故障 ⇒ 读不到 ≠ 事实为空 ⇒ 抛，别把版本行写成空
        raise
    import base64

    text = base64.b64decode(raw).decode("utf-8", "replace")
    m = re.search(rf"github\.com/{ORG}/{re.escape(repo)}@(v[0-9.]+)", text)
    return m.group(1) if m else None


def sync_version_board(apply: bool) -> None:
    """版本矩阵：Title=模块路径，主模块与嵌套模块独立成行。

    嵌套行 title 形如 `logx/hlog`，Parent=父模块名；主模块 Parent 留空。

    行集合 = 矩阵真相源（MODULES + NESTED_MODULES），**不是**扫 tag 发现的：
    扫 tag 会把「真源已删、但仓库还留着旧 tag」的模块（如 data/all）当成活模块，
    于是陈旧行删不掉、每轮全量同步还会把它复活（2026-10-25 实测）。
    """
    print("\n=== #2 版本大盘 ===")
    proj = load_project(PROJECT_VERSION)
    latest_id = proj["fields"]["Latest"]["id"]
    prior_id = proj["fields"]["Prior"]["id"]
    parent_id = proj["fields"].get("Parent", {}).get("id")
    layer_id = proj["fields"].get("Layer", {}).get("id")
    layer_opts = opt_map(proj["fields"].get("Layer"))

    modules, nested, src = load_truth()
    print(f"  真相源：{src}（{len(modules)} 主模块 / {len(nested)} 嵌套模块）")
    missing_layer = [m for m in modules if m not in LAYER_BY_MODULE]
    if missing_layer:
        print(f"  ::warning::以下模块缺 Layer 归属（不会建行/刷层位）：{missing_layer}")

    # Title 一律精确匹配模块路径（历史 `pkg @ v0.7.0` 形式仅兼容读取）
    by_title: dict[str, dict] = {}
    for it in proj["items"]:
        if not it["title"]:
            continue
        key = it["title"].split("@")[0].strip()
        by_title[key] = it

    updates = 0

    def upsert(
        title: str,
        latest: str,
        prior: str,
        parent: str,
        layer: str | None,
        order: float | None = None,
    ) -> None:
        nonlocal updates
        item = by_title.get(title)
        if not item:
            print(f"  + {title}  {latest}/{prior or '-'}  parent={parent or '-'}")
            updates += 1
            if not apply:
                return
            iid = add_draft(proj["id"], title, f"{parent} 嵌套模块" if parent else title)
            by_title[title] = {"id": iid, "fv": {}}
            item = by_title[title]
            if parent and parent_id:
                set_field(proj["id"], iid, parent_id, text=parent)
            if layer and layer_id and layer in layer_opts:
                set_field(proj["id"], iid, layer_id, option_id=layer_opts[layer])
            if latest:
                set_field(proj["id"], iid, latest_id, text=latest)
            if prior:
                set_field(proj["id"], iid, prior_id, text=prior)
            if order is not None and order_id:
                set_field(proj["id"], iid, order_id, number=order)
            return

        cur_l = item["fv"].get("Latest")
        cur_p = item["fv"].get("Prior")
        cur_parent = item["fv"].get("Parent")
        cur_layer = item["fv"].get("Layer")
        cur_order = item["fv"].get("序号")
        need = False
        if cur_l != latest or (prior and cur_p != prior):
            need = True
        if parent_id and (cur_parent or "") != (parent or ""):
            need = True
        # 层位也要能刷新：原来只更 Latest/Prior，层位改了永远刷不上
        if layer_id and layer and layer in layer_opts and (cur_layer or "") != layer:
            need = True
        # 序号（依赖位次）也要能刷新：新增/重排模块后位次会变
        if order is not None and order_id:
            try:
                cur_order_n = float(cur_order) if cur_order is not None else None
            except (TypeError, ValueError):
                cur_order_n = None
            if cur_order_n != order:
                need = True
        if not need:
            return
        print(f"  ~ {title}: {cur_l}/{cur_p} → {latest}/{prior or '-'}  parent={parent or '-'}")
        updates += 1
        if not apply:
            return
        if latest:
            set_field(proj["id"], item["id"], latest_id, text=latest)
        if prior:
            set_field(proj["id"], item["id"], prior_id, text=prior)
        if parent_id:
            set_field(proj["id"], item["id"], parent_id, text=parent or "")
        if layer_id and layer and layer in layer_opts and (cur_layer or "") != layer:
            set_field(proj["id"], item["id"], layer_id, option_id=layer_opts[layer])
        if order is not None and order_id:
            try:
                cur_order_n = float(cur_order) if cur_order is not None else None
            except (TypeError, ValueError):
                cur_order_n = None
            if cur_order_n != order:
                set_field(proj["id"], item["id"], order_id, number=order)

    nested_by_repo: dict[str, list[str]] = {}
    for repo, path in nested:
        nested_by_repo.setdefault(repo, []).append(path)

    # 「序号」= 依赖自底向上的位次（主模块 ×10，嵌套模块跟在父级后 1..9）。
    # 为什么要有这个字段：Projects 的**行序不是创建序**——删行+重建后位置会乱，
    # 新模块也只能追加到末尾（这正是 kitx/etcdx/k8s 当初排在板子末尾的原因）。
    # ⇒ 用一个数值字段承载位次，再在视图里按它排序，顺序才既正确又能长期自愈。
    order_id = proj["fields"].get("序号", {}).get("id")

    for mod_idx, mod in enumerate(modules):
        tags = latest_tags(mod)
        if not tags:
            continue
        latest, prior = tags[0], tags[1] if len(tags) > 1 else ""
        parent_layer = LAYER_BY_MODULE.get(mod) or (by_title.get(mod) or {}).get("fv", {}).get("Layer")
        upsert(
            mod,
            latest,
            prior,
            parent="",
            layer=LAYER_BY_MODULE.get(mod),
            order=float(mod_idx * 10),
        )

        # 嵌套模块独立成行（Layer 继承主模块）
        paths = nested_by_repo.get(mod, [])
        if not paths:
            continue
        nt = nested_tags(mod)
        for j, path in enumerate(paths):
            vers = nt.get(path, [])
            ntitle = f"{mod}/{path}"
            upsert(
                ntitle,
                vers[0] if vers else "",
                vers[1] if len(vers) > 1 else "",
                parent=mod,
                layer=parent_layer,
                order=float(mod_idx * 10 + j + 1),
            )

    # ---- 陈旧行清理 ----
    # 判定：行标题不在真相源里 **且** 对应的仓/目录在 GitHub 上确实不存在。
    # 两个条件缺一不可——矩阵外的单元（伞仓 oekit / matrix-tools / .github 等）
    # 在 GitHub 上是存在的 ⇒ 一律不动，避免误删人工加的行。
    expected_titles = set(modules) | {f"{repo}/{path}" for repo, path in nested}
    for title in sorted(set(by_title) - expected_titles):
        if module_exists(title):
            continue
        item = by_title[title]
        print(f"  - {title}（矩阵真源已无此模块，仓/目录也已不存在）")
        updates += 1
        if apply:
            delete_item(proj["id"], item["id"])

    if not updates:
        print("  all up to date")
    if not apply and updates:
        print("  (dry-run)")


def sync_health_board(apply: bool) -> None:
    """矩阵健康：Install/Tag 并排对照 + Note 诊断 + Hygiene/Drift 汇总 + 依赖位次。"""
    print("\n=== #3 矩阵健康 ===")
    proj = load_project(PROJECT_HEALTH)
    hy_opts = opt_map(proj["fields"].get("Hygiene"))
    hy_id = proj["fields"]["Hygiene"]["id"]
    drift_id = proj["fields"].get("Drift", {}).get("id")
    install_id = proj["fields"].get("Install", {}).get("id")
    tag_id = proj["fields"].get("Tag", {}).get("id")
    note_id = proj["fields"].get("Note", {}).get("id")
    # 「序号」= 依赖位次，与 #2 版本大盘同一口径（主模块 ×10）
    order_id = proj["fields"].get("序号", {}).get("id")

    by_title = {it["title"]: it for it in proj["items"] if it["title"]}
    updates = 0
    modules, _nested, src = load_truth()
    print(f"  真相源：{src}（{len(modules)} 主模块）")
    for mod_idx, mod in enumerate(modules):
        item = by_title.get(mod)
        if not item:
            print(f"  + create row {mod}")
            updates += 1
            if not apply:
                continue
            iid = add_draft(proj["id"], mod, f"{mod} 矩阵健康")
            item = {"id": iid, "fv": {}}
            by_title[mod] = item
        tags = latest_tags(mod)
        latest = tags[0] if tags else ""
        install = remote_install_line(mod) or ""
        if not latest and not install:
            want, drift = "待审计", 0
            note = "无 tag / 无安装行"
        elif latest and not install:
            want, drift = "待审计", 0
            note = f"tag={latest}，README 无 go get 安装行"
        elif latest and install and install != latest:
            want, drift = "有漂移", 1
            note = f"安装行 {install} ≠ 最新 tag {latest}"
        else:
            want, drift = "全绿", 0
            note = f"安装行 = tag = {latest}"

        cur = item["fv"].get("Hygiene")
        cur_drift = item["fv"].get("Drift")
        cur_install = item["fv"].get("Install") or ""
        cur_tag = item["fv"].get("Tag") or ""
        cur_note = item["fv"].get("Note") or ""
        cur_order = item["fv"].get("序号")
        try:
            cur_drift_n = float(cur_drift) if cur_drift is not None else None
        except (TypeError, ValueError):
            cur_drift_n = None
        try:
            cur_order_n = float(cur_order) if cur_order is not None else None
        except (TypeError, ValueError):
            cur_order_n = None
        if (
            cur != want
            or cur_drift_n != float(drift)
            or cur_install != install
            or cur_tag != latest
            or cur_note != note
            or (order_id is not None and cur_order_n != float(mod_idx * 10))
        ):
            print(f"  ~ {mod}: {cur}/{cur_drift} → {want}/{drift}  install={install or '-'} tag={latest or '-'}")
            updates += 1
            if apply:
                if want in hy_opts:
                    set_field(proj["id"], item["id"], hy_id, option_id=hy_opts[want])
                if drift_id is not None:
                    set_field(proj["id"], item["id"], drift_id, number=float(drift))
                if install_id is not None:
                    set_field(proj["id"], item["id"], install_id, text=install)
                if tag_id is not None:
                    set_field(proj["id"], item["id"], tag_id, text=latest)
                if note_id is not None:
                    set_field(proj["id"], item["id"], note_id, text=note)
                if order_id is not None and cur_order_n != float(mod_idx * 10):
                    set_field(proj["id"], item["id"], order_id, number=float(mod_idx * 10))

    # ---- 陈旧行清理（健康大盘是**模块口径**）----
    # 为什么按模块口径清：这块板子的四个字段（Tag/Install/Drift/Hygiene）判的是
    # 「README 安装行 == 最新 tag」，与 matrix-tools/scripts/audit.py 的安装行门禁
    # **同一口径**（那边也是 `for repo in MODULES:`）。
    # 伞仓 / 站点 / 治理仓（oekit / oekit.github.io / .github）不是矩阵模块，
    # 对它们做不出这个判定，且脚本也不刷新它们 ⇒ 永远卡在「待审计 / 无 tag / 无安装行」
    # ⇒ 只是噪音，还会把「待审计」视图刷成 3 条假待办 ⇒ 清掉。
    for title in sorted(set(by_title) - set(modules)):
        item = by_title[title]
        print(f"  - {title}（非矩阵模块，健康大盘按模块口径）")
        updates += 1
        if apply:
            delete_item(proj["id"], item["id"])

    if not updates:
        print("  all up to date")
    if not apply and updates:
        print("  (dry-run)")


# ---------------------------------------------------------------------------
# 即时入板（issue/PR 事件触发，单条快速路径）
# ---------------------------------------------------------------------------


# 「入板一条」需要的**最小读面**：一次 GraphQL 往返同时取
#   ① 项目 id + 字段元数据（field_id / option_id）——写字段要用；
#   ② 这条 issue/PR 自己的 projectItems（**权威读路径**：不滞后、不漏行）。
#
# 为什么合成一次查询：拆成两次就是两次 GraphQL 往返，而「入板一条」的往返
# 预算只有 3 次（见 LINK_BUDGET 与 #72 验收判据）。
#
# ⚠️ 查询里同时挂 issue 与 pullRequest 两个别名：GitHub 里 issue 与 PR 是
# **两种类型**，对 PR 编号查 issue 会**报错**而不是返回 null ⇒ 严格版 gql
# 会把整条查询判失败 ⇒ PR 一条都读不到 ⇒ 这里走容忍 errors 的 gql_tolerant。
Q_LINK_CONTEXT = """query($org: String!, $number: Int!, $owner: String!, $repo: String!, $item: Int!) {
  organization(login: $org) {
    projectV2(number: $number) {
      id
      fields(first: 50) {
        nodes {
          ... on ProjectV2Field { id name }
          ... on ProjectV2SingleSelectField { id name options { id name } }
        }
      }
    }
  }
  repository(owner: $owner, name: $repo) {
    asIssue: issue(number: $item) {
      number
      projectItems(first: 20) {
        nodes {
          id
          project { id number title }
          fieldValues(first: 20) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field { ... on ProjectV2FieldCommon { name } }
              }
            }
          }
        }
      }
    }
    asPR: pullRequest(number: $item) {
      number
      projectItems(first: 20) {
        nodes {
          id
          project { id number title }
          fieldValues(first: 20) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field { ... on ProjectV2FieldCommon { name } }
              }
            }
          }
        }
      }
    }
  }
}"""


def link_context(repo: str, num: int, project_number: int) -> dict:
    """一次 GraphQL 往返取齐「入板一条」需要的读面。

    返回 {"project_id": str, "fields": {字段名: 字段元数据}, "item": {...} | None}
    - item 为 None ⇒ 这条**不在这块板上**（读到了，不是「读不到」）。
    """
    owner, _, name = repo.partition("/")
    data = gql_tolerant(
        Q_LINK_CONTEXT,
        {
            "org": ORG,
            "number": int(project_number),
            "owner": owner,
            "repo": name,
            "item": int(num),
        },
    )
    proj = ((data.get("organization") or {}).get("projectV2")) or {}
    fields = {
        f["name"]: f
        for f in ((proj.get("fields") or {}).get("nodes") or [])
        if isinstance(f, dict) and f.get("name")
    }
    rnode = data.get("repository") or {}
    node = rnode.get("asIssue") or rnode.get("asPR") or {}
    item = None
    for it in ((node.get("projectItems") or {}).get("nodes") or []):
        if not isinstance(it, dict):
            continue
        if ((it.get("project") or {}).get("number")) != project_number:
            continue
        item = {
            "id": it.get("id"),
            "fv": _load_board_query().parse_fields(it.get("fieldValues")),
        }
        break
    return {"project_id": proj.get("id"), "fields": fields, "item": item}


def set_fields_batch(pid: str, item_id: str, writes: list[tuple[str, str, str]]) -> None:
    """一次 GraphQL 往返写多个单选字段（mutation 根字段带别名）。

    为什么不能一条一个 mutation：每条 mutation 一次往返 ⇒「入板一条」要
    3~5 次往返 ⇒ 配额开销随字段数线性增长（2026-12-09 实测 #72）。
    GraphQL 的 mutation 根字段可以带别名 ⇒ 多条字段写合成**一次**请求。

    writes: [(字段名, field_id, option_id), ...]
    """
    if not writes:
        return
    parts = []
    for i, (_fname, field_id, option_id) in enumerate(writes):
        parts.append(
            f'  f{i}: updateProjectV2ItemFieldValue(input: {{'
            f'projectId: "{pid}", itemId: "{item_id}", fieldId: "{field_id}", '
            f'value: {{ singleSelectOptionId: "{option_id}" }}}}) '
            f"{{ projectV2Item {{ id }} }}"
        )
    gql("mutation {\n" + "\n".join(parts) + "\n}")


def link_item(url: str, state: str) -> None:
    """把一条 issue/PR 立刻挂进对应大盘并写字段。state: open|closed|merged。

    ⚠️ **不许全量拉板**（2026-12-09 实测事故，oekit/.github#72）：
    旧写法 `proj = load_project(proj_num)` 会把整块板子**分页拉完**
    （#4 PR 审查队列实测 7829 行 / 79 次 GraphQL 往返 / 79 个配额点 / 226 秒）
    ⇒ 一次入板操作的配额开销随板子行数**线性增长** ⇒ 合并高峰
    （实测 30 分钟内 12 仓 24 个 PR ≈ 48 次入板 ≈ 3800 点）
    把全 org 共享 PAT 的 GraphQL 配额（每小时 5000 点）打穿
    ⇒ 全 org 28 个仓的「即时入板」job 集体红。
    ⇒ 现在只做 **O(1)** 次往返：
      ① 一次查询同时取「项目 id + 字段元数据」与「这条自己的 projectItems」
         （权威读路径，不滞后、不漏行）；
      ② 写字段**一次** mutation 写完（别名并行）；
      ③ 确实不在板上时**才**多一次 add mutation。
    """
    repo, num, kind = parse_github_url(url)  # kind: issues|pulls
    proj_num = PROJECT_PR if kind == "pulls" else PROJECT_ISSUE

    # 取 title 便于 Kind/Scope
    meta = gh_json(["api", f"repos/{repo}/{kind}/{num}"])
    title = (meta or {}).get("title") or ""

    ctx = link_context(repo, num, proj_num)
    proj_id = ctx["project_id"]
    fields = ctx["fields"]
    item = ctx["item"]
    if item:
        iid = item["id"]
        print(f"  = already on board {url}")
    else:
        print(f"  + add {url}")
        try:
            iid = add_url(proj_id, url)
            item = {"url": url, "id": iid, "fv": {}}
        except Exception as exc:
            if not is_already_on_board(exc):
                raise
            # 幂等信号：「已经在板上了」——上一次 link 已经加过，只是读面还没看到。
            # ⇒ 再走一次权威读路径取回行 id；仍读不到就跳过本轮字段刷新
            #   （整点全量同步会把推导列补齐）。
            # ⚠️ **不许在这里抛异常**：那会让全 org 各仓的「即时入板」job 假红
            # （2026-11-02 实测：oekit/oekit run#41383918665，PR「开→合」只隔 5 秒）。
            item = authoritative_item(url, proj_num)
            if not item:
                print(
                    f"  = already on board（读面滞后，跳过字段刷新）{url}",
                    file=sys.stderr,
                )
                return
            iid = item["id"]

    writes: list[tuple[str, str, str]] = []   # (字段名, field_id, option_id)
    if kind == "issues":
        status_opts = opt_map(fields.get("Status"))
        kind_opts = opt_map(fields.get("Kind"))
        mod_opts = opt_map(fields.get("Module"))
        cur_status = (item or {}).get("fv", {}).get("Status")
        want_status = want_issue_status(state, cur_status)
        want_kind = infer_kind(title)
        want_mod = infer_module(repo, title)
        if want_status in status_opts:
            writes.append(("Status", fields["Status"]["id"], status_opts[want_status]))
        if want_kind in kind_opts:
            writes.append(("Kind", fields["Kind"]["id"], kind_opts[want_kind]))
        if want_mod in mod_opts:
            writes.append(("Module", fields["Module"]["id"], mod_opts[want_mod]))
        elif "meta" in mod_opts:
            writes.append(("Module", fields["Module"]["id"], mod_opts["meta"]))
        set_fields_batch(proj_id, iid, writes)
        print(f"  ✓ issue  status={want_status} kind={want_kind} mod={want_mod}  {title[:50]}")
    else:
        review_opts = opt_map(fields.get("Review"))
        scope_opts = opt_map(fields.get("Scope"))
        cur_review = (item or {}).get("fv", {}).get("Review")
        want_rev = want_review(state, cur_review)
        want_scope = infer_scope(title)
        if want_rev in review_opts:
            writes.append(("Review", fields["Review"]["id"], review_opts[want_rev]))
        if want_scope in scope_opts:
            writes.append(("Scope", fields["Scope"]["id"], scope_opts[want_scope]))
        set_fields_batch(proj_id, iid, writes)
        print(f"  ✓ pr     review={want_rev} scope={want_scope}  {title[:50]}")


def refresh_module(mod: str) -> None:
    """事件驱动的单模块刷新：版本矩阵（含嵌套）+ 矩阵健康。

    tag 推送 / README 安装行变更后调用，不等全量轮询。
    不在 MODULES 里的仓（.github / matrix-tools 等治理仓）只吃 issue/PR 入板，不建版本行。
    """
    print(f"\n=== refresh {mod} ===")
    modules, nested_truth, src = load_truth()
    if mod not in modules:
        print(f"  skip (不在矩阵 MODULES: {src})")
        return
    root = latest_tags(mod)
    nested = nested_tags(mod)
    install = remote_install_line(mod) or ""

    # ---- 版本大盘 ----
    proj = load_project(PROJECT_VERSION)
    latest_id = proj["fields"]["Latest"]["id"]
    prior_id = proj["fields"]["Prior"]["id"]
    parent_id = proj["fields"].get("Parent", {}).get("id")
    layer_id = proj["fields"].get("Layer", {}).get("id")
    layer_opts = opt_map(proj["fields"].get("Layer"))
    order_id = proj["fields"].get("序号", {}).get("id")
    by_title = {
        (it["title"] or "").split("@")[0].strip(): it
        for it in proj["items"]
        if it["title"]
    }

    def upsert_version(
        title: str,
        latest: str,
        prior: str,
        parent: str,
        layer: str | None,
        order: float | None = None,
    ) -> None:
        item = by_title.get(title)
        if not item:
            print(f"  + version {title}  {latest}/{prior or '-'}")
            iid = add_draft(proj["id"], title, f"{parent} 嵌套模块" if parent else title)
            by_title[title] = {"id": iid, "fv": {}}
            item = by_title[title]
            if parent and parent_id:
                set_field(proj["id"], iid, parent_id, text=parent)
            if layer and layer_id and layer in layer_opts:
                set_field(proj["id"], iid, layer_id, option_id=layer_opts[layer])
            if latest:
                set_field(proj["id"], iid, latest_id, text=latest)
            if prior:
                set_field(proj["id"], iid, prior_id, text=prior)
            if order is not None and order_id:
                set_field(proj["id"], iid, order_id, number=order)
            return
        cur_l = item["fv"].get("Latest")
        cur_p = item["fv"].get("Prior")
        cur_layer = item["fv"].get("Layer")
        cur_order = item["fv"].get("序号")
        need = cur_l != latest or (bool(prior) and cur_p != prior)
        if layer_id and layer and layer in layer_opts and (cur_layer or "") != layer:
            need = True
        order_n = None
        if order is not None and order_id:
            try:
                order_n = float(cur_order) if cur_order is not None else None
            except (TypeError, ValueError):
                order_n = None
            if order_n != order:
                need = True
        if not need:
            return
        print(f"  ~ version {title}: {cur_l}/{cur_p} → {latest}/{prior or '-'}")
        if latest:
            set_field(proj["id"], item["id"], latest_id, text=latest)
        if prior:
            set_field(proj["id"], item["id"], prior_id, text=prior)
        if layer_id and layer and layer in layer_opts and (cur_layer or "") != layer:
            set_field(proj["id"], item["id"], layer_id, option_id=layer_opts[layer])
        if order is not None and order_id and order_n != order:
            set_field(proj["id"], item["id"], order_id, number=order)

    if root:
        mod_idx = modules.index(mod) if mod in modules else 0
        latest, prior = root[0], root[1] if len(root) > 1 else ""
        upsert_version(
            mod,
            latest,
            prior,
            parent="",
            layer=LAYER_BY_MODULE.get(mod),
            order=float(mod_idx * 10),
        )
        parent_layer = LAYER_BY_MODULE.get(mod) or (by_title.get(mod) or {}).get("fv", {}).get("Layer")
        # 嵌套行按**真相源**列（不是扫 tag 发现的）：矩阵删掉的嵌套模块不该被复活
        nested_paths = [p for r, p in nested_truth if r == mod]
        for j, path in enumerate(nested_paths):
            vers = nested.get(path, [])
            upsert_version(
                f"{mod}/{path}",
                vers[0] if vers else "",
                vers[1] if len(vers) > 1 else "",
                parent=mod,
                layer=parent_layer,
                order=float(mod_idx * 10 + j + 1),
            )

    # tag 推送 = 一次「近期变更」⇒ 顺手把窗口滚到包含今天
    # 2026-10-27 修：这里原写 sync_pinned_view_filters(True)，而函数在 #32 里
    # 已改名成 sync_pinned_view_configs ⇒ 跑到这行 NameError ⇒ 全 org 各模块仓
    # 的「即时入板」job（push / tag 触发的版本大盘刷新）全红。
    sync_pinned_view_configs(True)
    roll_recent_changes_view(True)

    # ---- 矩阵健康 ----
    hproj = load_project(PROJECT_HEALTH)
    hy_opts = opt_map(hproj["fields"].get("Hygiene"))
    hy_id = hproj["fields"]["Hygiene"]["id"]
    drift_id = hproj["fields"].get("Drift", {}).get("id")
    install_id = hproj["fields"].get("Install", {}).get("id")
    tag_id = hproj["fields"].get("Tag", {}).get("id")
    note_id = hproj["fields"].get("Note", {}).get("id")
    hitem = next((it for it in hproj["items"] if it["title"] == mod), None)
    if not hitem:
        print(f"  + health row {mod}")
        hitem = {"id": add_draft(hproj["id"], mod, f"{mod} 矩阵健康"), "fv": {}}

    latest = root[0] if root else ""
    if not latest and not install:
        want, drift, note = "待审计", 0, "无 tag / 无安装行"
    elif latest and not install:
        want, drift, note = "待审计", 0, f"tag={latest}，README 无 go get 安装行"
    elif latest and install and install != latest:
        want, drift, note = "有漂移", 1, f"安装行 {install} ≠ 最新 tag {latest}"
    else:
        want, drift, note = "全绿", 0, f"安装行 = tag = {latest}"

    if want in hy_opts:
        set_field(hproj["id"], hitem["id"], hy_id, option_id=hy_opts[want])
    if drift_id is not None:
        set_field(hproj["id"], hitem["id"], drift_id, number=float(drift))
    if install_id is not None:
        set_field(hproj["id"], hitem["id"], install_id, text=install)
    if tag_id is not None:
        set_field(hproj["id"], hitem["id"], tag_id, text=latest)
    if note_id is not None:
        set_field(hproj["id"], hitem["id"], note_id, text=note)
    print(f"  ✓ health  {want}  install={install or '-'} tag={latest or '-'}")


# ---------------------------------------------------------------------------
# 静态自检：裸名调用引用的名字必须在本文件里绑过
# ---------------------------------------------------------------------------


def _bound_names(stmts: list[ast.stmt], *, deep: bool) -> set[str]:
    """收集这些语句在**本作用域**里绑定的名字。

    deep 的含义只有一个：**要不要进函数/类体**。
      - deep=False（模块层）：只收本层的 def/class/赋值/import/for 目标/with-as/
        except-as/海象 ⇒ 函数体里的名字是局部的，不算模块级绑定；
      - deep=True（任何位置）：连函数体内部的局部绑定一起收 ⇒ 用于
        「本文件任何作用域绑过就算合法」这道宽松判据。

    同层复合语句（if/for/while/with/try）的子句**始终**下探——它们与本句
    处在同一作用域。
    """
    out: set[str] = set()
    for st in stmts:
        out |= _bound_names_of(st, deep=deep)
    return out


def _bound_names_of(node: ast.AST, *, deep: bool) -> set[str]:
    out: set[str] = set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        out.add(node.name)
        if deep:
            out |= _bound_names(node.body, deep=True)
            a = node.args
            for arg in (list(getattr(a, "posonlyargs", [])) + list(a.args)
                        + list(a.kwonlyargs)):
                out.add(arg.arg)
            if a.vararg:
                out.add(a.vararg.arg)
            if a.kwarg:
                out.add(a.kwarg.arg)
        return out
    if isinstance(node, ast.ClassDef):
        # ⚠️ ClassDef **没有** .args（那是 FunctionDef 的属性）⇒
        #    把 ClassDef 与 FunctionDef 混在一起处理会抛 AttributeError。
        #    实测 2026-10-31：给本脚本加一个「类里带 visitor 方法」的检查器时
        #    撞上它 ⇒ selftest 直接崩 ⇒ 整道门禁失效（而不是判红）。
        #    ⇒ 类只贡献**类名**；类体内的名字不进外层作用域（Python 语义如此）。
        out.add(node.name)
        return out
    if isinstance(node, ast.Lambda):
        if deep:
            a = node.args
            for arg in (list(getattr(a, "posonlyargs", [])) + list(a.args)
                        + list(a.kwonlyargs)):
                out.add(arg.arg)
            if a.vararg:
                out.add(a.vararg.arg)
            if a.kwarg:
                out.add(a.kwarg.arg)
        return out
    if isinstance(node, ast.Import):
        for al in node.names:
            out.add((al.asname or al.name).split(".")[0])
        return out
    if isinstance(node, ast.ImportFrom):
        for al in node.names:
            out.add(al.asname or al.name)
        return out
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
        targets = [node.target]
    else:
        targets = []
    for t in targets:
        for x in ast.walk(t):
            if isinstance(x, ast.Name):
                out.add(x.id)
    if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
        out.add(node.target.id)
    if isinstance(node, (ast.For, ast.AsyncFor)):
        for x in ast.walk(node.target):
            if isinstance(x, ast.Name):
                out.add(x.id)
        out |= _bound_names(node.body, deep=deep)
        out |= _bound_names(node.orelse, deep=deep)
        return out
    if isinstance(node, (ast.With, ast.AsyncWith)):
        for item in node.items:
            if item.optional_vars is not None:
                for x in ast.walk(item.optional_vars):
                    if isinstance(x, ast.Name):
                        out.add(x.id)
        out |= _bound_names(node.body, deep=deep)
        return out
    if isinstance(node, ast.Try):
        out |= _bound_names(node.body, deep=deep)
        for h in node.handlers:
            if h.name:
                out.add(h.name)
            out |= _bound_names(h.body, deep=deep)
        out |= _bound_names(node.orelse, deep=deep)
        out |= _bound_names(node.finalbody, deep=deep)
        return out
    if isinstance(node, ast.ExceptHandler):
        if node.name:
            out.add(node.name)
        out |= _bound_names(node.body, deep=deep)
        return out
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        out.update(node.names)
        return out
    if isinstance(node, ast.If):
        out |= _bound_names(node.body, deep=deep)
        out |= _bound_names(node.orelse, deep=deep)
        return out
    if isinstance(node, ast.While):
        out |= _bound_names(node.body, deep=deep)
        out |= _bound_names(node.orelse, deep=deep)
        return out
    return out


def _ast_undefined_name_finds(tree: ast.AST) -> list[str]:
    """扫全文件：裸名调用所引用的名字必须在本文件里绑过（或是 builtin）。

    为什么要有这道门禁：2026-10-25 合入的 #32 把 sync_pinned_view_filters
    改名成 sync_pinned_view_configs，**漏改了一处调用点** ⇒
    脚本编译得过（py_compile 只查语法）、跑到那行才 NameError；而那行在
    「刷新版本大盘」路径上 ⇒ **全 org 每个模块仓的「即时入板」job 都在红**
    （各仓 workflow 都 checkout 本仓 scripts/sync-projects.py 复用）。

    与 _ast_call_site_finds 互补：那道只查「本文件内已定义函数」的参数匹配，
    对「压根不存在的名字」直接跳过 ⇒ 改名/删除造成的 NameError 整类漏网。

    保守优先（宁可漏报不可误报）——误报会让这道门禁恒红，那是比漏报更坏的结果：
      - 只管**裸名调用**（obj.method() 不管）；
      - 名字只要在本文件**任何作用域**被绑过（局部变量也算）就算合法 ⇒
        局部遮蔽场景一律放过；
      - builtin 与模块级 import 算合法。
    """
    module_bound = _bound_names(tree.body, deep=False)
    anywhere_bound = _bound_names(tree.body, deep=True)
    legal = module_bound | anywhere_bound | set(dir(builtins))

    out: list[str] = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        if not isinstance(n.func, ast.Name):   # 方法调用 / 属性调用不管
            continue
        name = n.func.id
        if name not in legal:
            out.append(
                f"第 {n.lineno} 行调用了本文件里不存在的函数 {name}()"
                "（改名/删除漏改调用点 ⇒ 运行到这行才 NameError）"
            )
    return out


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 静态自检：内部调用点的参数是否与被调函数签名一致
# ---------------------------------------------------------------------------


def _ast_signature(fn: ast.FunctionDef) -> dict:
    """把一个函数定义解析成「可校验的签名」。

    要点：
      - 位置参数 = posonlyargs + args；带默认值的那几个是可选的 ⇒ 分成
        required_pos（必填）与 pos_names（全部位置参数名）；
      - 关键字-only 参数（kwonlyargs）单独记，必填的那些不能漏传；
      - 有 *args / **kwargs ⇒ 传入个数可以不定 ⇒ 相应检查必须放宽。
    """
    a = fn.args
    pos = list(getattr(a, "posonlyargs", [])) + list(a.args)
    kwonly = list(a.kwonlyargs)
    return {
        "pos": [p.arg for p in pos],
        "required_pos": len(pos) - len(a.defaults),
        "kwonly": [p.arg for p in kwonly],
        "required_kwonly": [p.arg for p, d in zip(kwonly, a.kw_defaults) if d is None],
        "has_vararg": a.vararg is not None,
        "has_kwarg": a.kwarg is not None,
    }


def _ast_call_errors(call: ast.Call, fname: str, sig: dict) -> list[str]:
    """单个调用点 × 单个签名 ⇒ 错误清单（空 = 匹配）。"""
    errs: list[str] = []
    lineno = call.lineno
    star_pos = any(isinstance(a, ast.Starred) for a in call.args)  # f(*xs)
    npos = len(call.args)
    kws = [k for k in call.keywords if k.arg is not None]
    has_star_kw = any(k.arg is None for k in call.keywords)  # f(**kw)

    # 1) 位置参数个数。注意：**用关键字传的**位置参数也算数
    #    （f("x", flag=True) 与 f("x", True) 一样把两个位置参数填满了），
    #    否则 f(a, b=1) 这类签名会被误判成「少传参数」。
    filled = npos
    for k in kws:
        if k.arg in sig["pos"] and k.arg not in sig["pos"][:npos]:
            filled += 1
    if not star_pos:
        if filled < sig["required_pos"]:
            errs.append(
                f"第 {lineno} 行调用 {fname}() 只传了 {filled} 个位置参数，"
                f"签名至少要 {sig['required_pos']} 个"
            )
        elif npos > len(sig["pos"]) and not sig["has_vararg"]:
            errs.append(
                f"第 {lineno} 行调用 {fname}() 传了 {npos} 个位置参数，"
                f"签名最多收 {len(sig['pos'])} 个（无 *args）"
            )

    # 2) 关键字参数：被调函数没有 **kwargs ⇒ 名字必须对得上、不能重复占位
    given = {k.arg for k in kws}
    if not sig["has_kwarg"]:
        for k in kws:
            if k.arg not in sig["pos"] and k.arg not in sig["kwonly"]:
                errs.append(f"第 {lineno} 行调用 {fname}() 传了未知关键字 {k.arg}")
            if not star_pos and k.arg in sig["pos"][:npos]:
                errs.append(f"第 {lineno} 行调用 {fname}() 的位置参数与关键字 {k.arg} 重复")
    if not has_star_kw:
        for kname in sig["required_kwonly"]:
            if kname not in given:
                errs.append(f"第 {lineno} 行调用 {fname}() 缺少必填关键字参数 {kname}")
    return errs


def _ast_call_site_finds(tree: ast.AST) -> list[str]:
    """扫全文件：所有「本文件内定义函数」的调用点，参数必须与签名对得上。

    为什么要有这道门禁：2026-10-27 实测踩过——改了 rebuild_rows() 的签名、
    漏改调用点 ⇒ 脚本编译得过、跑到那行才 TypeError；而那行恰好在
    「重建看板」中间 ⇒ 板面已经删了一半才发现。

    保守优先（宁可漏报不可误报）：
      - 只看本文件内定义的函数，外部调用一律不管；
      - 同名多定义（局部遮蔽）时，命中任一签名即算通过；
      - 调用点用 *args / **kwargs 展开 ⇒ 该部分个数未知，跳过对应检查；
      - 被调函数带 **kwargs ⇒ 关键字个数不定，不判「多传」。
    """
    sigs: dict[str, list[dict]] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef):
            sigs.setdefault(n.name, []).append(_ast_signature(n))

    out: list[str] = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        fname = getattr(n.func, "id", "")  # 只管裸函数名调用，方法调用不管
        if fname not in sigs:
            continue
        matched = False
        last: list[str] = []
        for sig in sigs[fname]:
            errs = _ast_call_errors(n, fname, sig)
            if not errs:
                matched = True
                break
            last = errs
        if not matched:
            out.extend(last)
    return out


# ---------------------------------------------------------------------------


def _probe_gh_retry(
    stderr: str = "gh: HTTP 502",
    always_fail: str | None = None,
    target: str = "_gh_out",
    repo: str = "probe-repo",
) -> tuple | None:
    """造一个**假 gh** 放进临时目录，真跑一遍目标函数，统计它被调用几次。

    返回 (结果, 调用次数)；若构造失败返回 None。

    为什么不用 mock 打桩：这里要验的是「**进程真的被重新拉起了几次**」——
    只测正则（`_is_transient`）证明不了调用路径真的走了重试。
    假 gh 是 PATH 前置的一个小脚本，靠一个计数文件记录调用次数。

    三种场景：
      - 默认：第 1 次吐 502、第 2 次吐 `OK` ⇒ 期望调用 2 次并成功；
      - stderr=…404：永远吐 404 ⇒ 期望只调用 1 次（真错不重试）；
      - always_fail=…：永远吐该错误 ⇒ 期望调用 GH_TRIES 次并抛错。

    target 选被调函数：
      - `_gh_out`：通用出口（列 tag / 搜 issue / 读 README 等）；
      - `_gh_run`：GraphQL 通道（gql() / gh_json() 都走它）——
        **2026-10-29 oekit/data run#228 死在它的 502 上** ⇒ 必须单独钉住；
      - `latest_tags` / `module_exists`：曾经绕过重试路径的两个真实调用点。
    """
    import os
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="gh-retry-probe-")
    try:
        counter = Path(tmp) / "calls"
        # 假 gh：第一次失败（之后成功）；always_fail 模式下永远失败。
        # 计数文件用 shell 自增（不依赖 gh 本身）。
        # ⚠️ always_fail 必须渲染成**空串**而不是 Python 的 "None"：
        #    f-string 会把 None 写成字符串 "None" ⇒ 判据 `[ -n "None" ]` 恒真
        #    ⇒ 假 gh 永远失败 ⇒ 探针静默测的是「重试耗尽」而不是「重试后成功」。
        fail_always = always_fail or ""
        body = f"""#!/bin/sh
n=0
if [ -f "{counter}" ]; then n=$(cat "{counter}"); fi
n=$((n+1))
echo "$n" > "{counter}"
if [ -n "{fail_always}" ]; then
  echo '{fail_always}' >&2
  exit 1
fi
if [ "$n" = "1" ]; then
  echo '{stderr}' >&2
  exit 1
fi
if [ "$1" = "api" ] && [ "$2" = "graphql" ]; then
  echo '{{"data":{{"ok":true}}}}'
elif echo "$2" | grep -q 'tags'; then
  echo '["v1.2.3"]'
elif echo "$2" | grep -q 'readme'; then
  echo 'eA=='
elif echo "$2" | grep -q '^repos/'; then
  echo '{{"node_id":"NID","content":"eA=="}}'
else
  echo OK
fi
"""
        fake = Path(tmp) / "gh"
        fake.write_text(body, encoding="utf-8")
        fake.chmod(0o755)

        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{tmp}{os.pathsep}{old_path}"
        old_backoff = globals()["GH_BACKOFF"]
        globals()["GH_BACKOFF"] = 0.01      # 别让自测真的睡 6 秒
        raised = False
        out: object = ""
        try:
            if target == "_gh_out":
                out = _gh_out(["api", "probe"])
            elif target == "_gh_run":
                out = _gh_run(["api", "graphql", "-f", "query={x}"])
            elif target == "latest_tags":
                out = latest_tags(repo)
            elif target == "module_exists":
                out = module_exists(repo)
            else:
                return None
        except Exception:
            raised = True
        finally:
            globals()["GH_BACKOFF"] = old_backoff
            os.environ["PATH"] = old_path
        calls = int(counter.read_text().strip()) if counter.exists() else 0
        if always_fail:
            return (raised, calls)
        return (out, calls)
    except Exception:
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _probe_rate_limit_backoff() -> tuple | None:
    """限流类瞬时故障的**长退避**探针（假 gh + 记录 time.sleep 实参）。

    为什么单独一个探针：2026-12-18 21:17Z 实测 `gh search prs` 撞 secondary
    rate limit（报文要求「等几分钟」），旧实现按 GH_BACKOFF 2s/4s 退避 ⇒ 6 秒内
    就判耗尽 ⇒ 整轮「大盘同步」红。这道判据要证明：限流类报文真的等到了
    GH_RATE_LIMIT_BACKOFF（≥60s），而不是走普通短退避。

    假 gh：第 1 次吐 secondary rate limit、第 2 次成功。
    返回 (输出, 调用次数, [每次等待秒数...], 是否抛错)；构造失败返回 None。
    """
    import os
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="gh-ratelimit-probe-")
    try:
        counter = Path(tmp) / "calls"
        body = f"""#!/bin/sh
n=0
if [ -f "{counter}" ]; then n=$(cat "{counter}"); fi
n=$((n+1))
echo "$n" > "{counter}"
if [ "$n" = "1" ]; then
  echo 'gh: HTTP 403: You have exceeded a secondary rate limit. Please wait a few minutes before you try again. For more on scraping' >&2
  exit 1
fi
echo OK
"""
        fake = Path(tmp) / "gh"
        fake.write_text(body, encoding="utf-8")
        fake.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{tmp}{os.pathsep}{old_path}"
        waits: list[float] = []
        real_sleep = time.sleep

        def _fake_sleep(sec: float) -> None:
            waits.append(sec)

        raised = False
        out: object = ""
        try:
            time.sleep = _fake_sleep
            out = _gh_out(["api", "probe"])
        except Exception:
            raised = True
        finally:
            time.sleep = real_sleep
            os.environ["PATH"] = old_path
        calls = int(counter.read_text().strip()) if counter.exists() else 0
        return (out, calls, waits, raised)
    except Exception:
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _probe_module_exists_404() -> object:
    """假 gh 永远吐 404 ⇒ 跑 module_exists ⇒ 回它的**返回值**。

    返回 True/False；构造失败返回 None。

    为什么单独一个探针：404 的语义是「不存在」⇒ 必须回 False。
    这条判据有区分力：把 `return "HTTP 404" in detail` 写成
    「命中 404 就返回 True」⇒ 不存在的仓被判成存在 ⇒ 判据立刻转红。
    """
    import os
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="gh-404-probe-")
    try:
        fake = Path(tmp) / "gh"
        fake.write_text(
            "#!/bin/sh\n"
            "echo 'gh: Not Found (HTTP 404)' >&2\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{tmp}{os.pathsep}{old_path}"
        try:
            return module_exists("no-such-repo-probe")
        except Exception:
            return None
        finally:
            os.environ["PATH"] = old_path
    except Exception:
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _gh_call_sites_without_retry(tree: ast.AST) -> list[str]:
    """找出**绕过重试路径**的 gh 调用点。

    判据：函数体里出现 `subprocess.check_output([...gh...])` 或
    `subprocess.run([...gh...])`（且不在 `_gh_run` / `_gh_out` / `module_exists`
    这三个已自带重试的函数体内）⇒ 报出来。

    为什么需要这道：2026-10-29 的两次红里，有一次（oekit/workflow run#79）
    死在 `latest_tags` 的**裸 check_output** 上 —— 只修 `_gh_run` 根本碰不到它。
    ⇒ 这类「漏网的裸调用」必须被机械地钉住，否则下一个新函数又会绕过。
    """
    findings: list[str] = []
    for owner, node in _iter_functions(tree):
        if owner in _RETRY_SAFE_FUNCS:
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            name = getattr(call.func, "attr", None)
            if name not in ("check_output", "run", "Popen"):
                continue
            argv = _argv_literals(call)
            if argv and argv[0] == "gh":
                findings.append(
                    f"{owner}() 里的 subprocess.{name} 直调 gh（绕过了重试路径）"
                )
    return findings


# 五个自带重试的函数（判据要放行它们自己内部的 subprocess 调用）。
# gql_tolerant 也自带瞬时重试：它必须容忍 GraphQL 的 errors（对 PR 查 issue
# 会报错）⇒ 不能走 _gh_run 那条「退出码非 0 即失败」的通道。
_RETRY_SAFE_FUNCS = {
    "_gh_run", "_gh_out", "module_exists", "gh_auth_ready", "gql_tolerant",
}


def _argv_literals(call: ast.Call) -> list[str] | None:
    """取 subprocess.* 第一个参数（argv 列表）里的字符串字面量。

    非字面量元素记成 "?"——只用于判断 argv[0] 是不是 gh。
    """
    if not call.args:
        return None
    first = call.args[0]
    if not isinstance(first, (ast.List, ast.Tuple)):
        return None
    out: list[str] = []
    for el in first.elts:
        if isinstance(el, ast.Constant) and isinstance(el.value, str):
            out.append(el.value)
        else:
            out.append("?")
    return out


def _iter_functions(tree: ast.AST):
    """逐个产出 (函数名, 函数节点)——含模块层函数与嵌套函数。

    刻意**不用类**：本脚本的「未定义名」检查器把 ClassDef 当 FunctionDef 处理
    （ClassDef 没有 .args）⇒ 类一出现，selftest 就会崩而不是判红
    （2026-10-31 实测）。⇒ 这里用模块层函数实现，不引入类。
    """
    stack: list[str] = []

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                stack.append(child.name)
                yield (child.name, child)
                for item in walk(child):
                    yield item
                stack.pop()
            else:
                for item in walk(child):
                    yield item

    yield from walk(tree)


# ---------------------------------------------------------------------------
# --link 路径的幂等性判据（2026-11-02）
# ---------------------------------------------------------------------------

_LINK_PROBE_URL = "https://github.com/oekit/pkg/pull/113"


def _probe_link_item(
    mod,
    *,
    context_has_row: bool,
    add_error: str | None,
    authoritative_row: bool,
) -> tuple[str, dict]:
    """在 mod 上跑一次 link_item（网络全桩）⇒ 返回 (结果, 调用计数)。

    结果 ∈ {'ok', 'raised'}；调用计数用来断言「到底走了哪条路径」。

    为什么需要它：看板写入有**最终一致延迟**，`projectV2.items` 的分页读还会漏行
    ⇒ PR「开→合」只隔几秒时，第二次 link 读板面可能还看不到刚加进去的那行
    ⇒ 误判成「不在板上」⇒ 去重复添加 ⇒ GitHub 回
    "Content already exists in this project" ⇒ 整轮 link 抛异常、job 红了
    （2026-11-02 实测：oekit/oekit run#41383918665）。
    ⇒ 这道判据必须能**复刻那个现场**，并证明 link 不再因此抛异常。

    ⚠️ 2026-12-10（#72）：实现换成「一次合成读（link_context）」+「一次批量写
    （set_fields_batch）」⇒ 这里要桩的是**新**的接缝。
    继续桩旧接缝（load_project / authoritative_items / set_field）会让判据
    **测不到真实路径**——桩没被调用 ⇒ 计数全是 0 ⇒ 判据变成摆设（假绿）。
    """
    calls = {"add": 0, "set": 0, "auth": 0, "ctx": 0}
    url = _LINK_PROBE_URL

    probe_fields = {
        "Review": {
            "id": "F-REVIEW",
            "options": [{"id": "O-MERGED", "name": "已合入"}],
        },
        "Scope": {
            "id": "F-SCOPE",
            "options": [{"id": "O-FEAT", "name": "feat"}],
        },
    }

    def fake_link_context(repo, num, project_number):
        calls["ctx"] += 1
        item = {"id": "ITEM-1", "fv": {}} if context_has_row else None
        return {"project_id": "PVT_FAKE", "fields": probe_fields, "item": item}

    def fake_gh_json(argv):
        return {"title": "feat(shellx): add POSIX shell quoting primitive"}

    def fake_add_url(pid, u):
        calls["add"] += 1
        if add_error:
            raise RuntimeError(f"gh api graphql 失败（exit 1）：{add_error}")
        return "ITEM-NEW"

    def fake_set_fields_batch(pid, item_id, writes):
        calls["set"] += 1

    def fake_authoritative_item(u, project_number):
        calls["auth"] += 1
        if not authoritative_row:
            return None
        return {"url": u, "id": "ITEM-AUTH", "fv": {"Review": "已合入"}}

    saved = {}
    for name, fn in (
        ("link_context", fake_link_context),
        ("gh_json", fake_gh_json),
        ("add_url", fake_add_url),
        ("set_fields_batch", fake_set_fields_batch),
        ("authoritative_item", fake_authoritative_item),
    ):
        saved[name] = getattr(mod, name)
        setattr(mod, name, fn)
    try:
        mod.link_item(url, "merged")
        result = "ok"
    except Exception:
        result = "raised"
    finally:
        for name, fn in saved.items():
            setattr(mod, name, fn)
    return result, calls


def _link_idempotency_failures(mod) -> list[str]:
    """--link 幂等性判据（可在**任意** module 上跑——变异自证要靠它跑变异体）。"""
    fails: list[str] = []

    # ① 幂等信号判定：认得出幂等信号，且**不把真错当幂等**
    if not mod.is_already_on_board(
        RuntimeError("gh: Content already exists in this project")
    ):
        fails.append("is_already_on_board 没认出「Content already exists in this project」")
    if not mod.is_already_on_board(RuntimeError("already added")):
        fails.append("is_already_on_board 没认出「already added」")
    if mod.is_already_on_board(RuntimeError("gh: Bad credentials")):
        fails.append("is_already_on_board 把真错当成了幂等信号（容错变成了吞错）")

    # ② 已在板上 ⇒ 不重复添加，且要写字段
    res, calls = _probe_link_item(
        mod, context_has_row=True, add_error=None, authoritative_row=True
    )
    if res != "ok":
        fails.append("link_item 在「已在板上」时抛了异常")
    if calls["add"] != 0:
        fails.append("link_item 在「已在板上」时仍去重复添加")
    if calls["set"] == 0:
        fails.append("link_item 在「已在板上」时没写字段 ⇒ PR 的 Review/Scope 刷不上")

    # ③ 现场复刻：读面滞后 + add 撞 already exists + 复核看得到
    #    ⇒ 不许抛，且必须把行 id 取回来并补写字段
    res, calls = _probe_link_item(
        mod,
        context_has_row=False,
        add_error="gh: Content already exists in this project",
        authoritative_row=True,
    )
    if res != "ok":
        fails.append(
            "link_item 在「already exists」时仍抛异常 ⇒ 全 org 各仓的「即时入板」"
            "job 会假红（2026-11-02 实测 oekit/oekit run#41383918665）"
        )
    if calls["auth"] == 0:
        fails.append("link_item 撞 already exists 后没有走权威复核 ⇒ 取不回行 id")
    if calls["set"] == 0:
        fails.append("link_item 在恢复路径上没写字段 ⇒ PR 的 Review/Scope 刷不上")

    # ④ 撞 already exists 且复核也读不到 ⇒ 不许抛（跳过本轮字段刷新即可）
    res, _ = _probe_link_item(
        mod,
        context_has_row=False,
        add_error="gh: Content already exists in this project",
        authoritative_row=False,
    )
    if res != "ok":
        fails.append("link_item 在「already exists 且复核读不到」时仍抛异常 ⇒ 假红")

    # ⑤ 真错仍必须抛（不许把容错变成吞错）
    res, _ = _probe_link_item(
        mod, context_has_row=False, add_error="gh: Bad credentials",
        authoritative_row=False,
    )
    if res != "raised":
        fails.append("link_item 把真错也吞了 ⇒ 容错变成了吞错")

    # ⑥ 全新条目 ⇒ 加进去并写字段
    res, calls = _probe_link_item(
        mod, context_has_row=False, add_error=None, authoritative_row=False
    )
    if res != "ok":
        fails.append("link_item 在新增条目时抛了异常")
    if calls["add"] != 1:
        fails.append(
            f"link_item 新增条目时 add_url 被调 {calls['add']} 次，期望 1 次"
        )
    if calls["set"] == 0:
        fails.append("link_item 新增条目后没写字段")

    return fails


# ------------------------------------------------------------------
# 判据 B：单次 --link 的 GraphQL 往返预算（2026-12-09 实测事故，#72）
# ------------------------------------------------------------------
#
# 为什么要有这道：旧实现为了写**一条**的字段，把整块 #4 PR 审查队列
# （实测 7829 行）分页拉完 ⇒ 79 次 GraphQL 往返 / 79 个配额点 / 226 秒。
# 一次入板的开销随板子行数**线性增长** ⇒ 合并高峰（48 次入板 ≈ 3800 点）
# 把每小时 5000 点的共享配额打穿 ⇒ 全 org 28 个仓的「即时入板」集体红。
#
# 预算：常态（新增 / 已在板上）都不得超过 LINK_BUDGET 次 GraphQL 往返。
LINK_BUDGET = 3
# 「add 撞 already exists」的兜底路径要多读一次（把行 id 取回来）⇒ 4 次。
LINK_BUDGET_RACE = 4

_PROBE_TITLE = "feat(shellx): add POSIX shell quoting primitive"

_PROBE_FIELDS = [
    {"id": "F-STATUS", "name": "Status",
     "options": [{"id": "O-TODO", "name": "Todo"},
                 {"id": "O-PROG", "name": "In Progress"},
                 {"id": "O-DONE", "name": "Done"}]},
    {"id": "F-KIND", "name": "Kind",
     "options": [{"id": "O-FEAT", "name": "feat"},
                 {"id": "O-BUG", "name": "Bug"}]},
    {"id": "F-MOD", "name": "Module",
     "options": [{"id": "O-CORE", "name": "core"},
                 {"id": "O-META", "name": "meta"}]},
    {"id": "F-REVIEW", "name": "Review",
     "options": [{"id": "O-MERGED", "name": "已合入"},
                 {"id": "O-LOOKING", "name": "审阅中"}]},
    {"id": "F-SCOPE", "name": "Scope",
     "options": [{"id": "O-SCOPE", "name": "feat"}]},
]


def _probe_item_nodes(pnum: int, on_board: bool) -> list:
    """探针用的板面条目（权威读路径的形状：project + fieldValues）。"""
    if not on_board:
        return []
    return [{"id": "ITEM-ON-BOARD",
             "project": {"id": "PVT_FAKE", "number": pnum, "title": "fake board"},
             "fieldValues": {"nodes": [{"name": "已合入",
                                        "field": {"name": "Review"}}]}}]


def _probe_link_context(pnum: int, on_board: bool) -> dict:
    """link_context 合成查询的应答（PR 形态：asIssue 为 null，asPR 有数据）。"""
    return {"data": {
        "organization": {"projectV2": {"id": "PVT_FAKE",
                                       "fields": {"nodes": _PROBE_FIELDS}}},
        "repository": {"asIssue": None,
                       "asPR": {"number": 113,
                                "projectItems": {"nodes": _probe_item_nodes(pnum, on_board)}}}}}


def _probe_authoritative(pnum: int, on_board: bool) -> dict:
    """board_query 权威读查询的应答（只有 projectItems，没有 projectV2）。"""
    return {"data": {"repository": {"asIssue": None,
                                    "asPR": {"number": 113,
                                             "projectItems": {"nodes": _probe_item_nodes(pnum, on_board)}}}}}


def _probe_board_page(cursor: str, pnum: int, rows: int, page_size: int = 100) -> dict:
    """旧的 load_project 全量拉板的应答：按游标分页把 rows 行吐完。

    为什么必须能复刻它：**变异自证**要把 link_item 退回全量拉板，
    判据只有在这条路上真的发出 79 次请求，才算证明「有牙齿」。
    """
    page = int(cursor.rsplit("_", 1)[-1]) if cursor else 1
    total_pages = (rows + page_size - 1) // page_size
    nodes = []
    for i in range(page_size):
        idx = (page - 1) * page_size + i
        if idx >= rows:
            break
        nodes.append({
            "id": f"ITEM-{idx}", "type": "ISSUE",
            "content": {"number": idx,
                        "url": f"https://github.com/oekit/pkg/pull/{idx}",
                        "state": "open", "title": f"row {idx}",
                        "createdAt": "2026-01-01T00:00:00Z",
                        "repository": {"nameWithOwner": "oekit/pkg"}},
            "fieldValues": {"nodes": []},
        })
    return {"data": {"organization": {"projectV2": {
        "id": "PVT_FAKE",
        "fields": {"nodes": _PROBE_FIELDS},
        "items": {"pageInfo": {"hasNextPage": page < total_pages,
                               "endCursor": f"cursor_{page + 1}"},
                  "nodes": nodes}}}}}


def _fake_gh_run_factory(*, on_board: bool, board_rows: int = 7829):
    """造一个假的 subprocess.run，模拟 gh 对入板路径各类查询的应答。

    返回 (fake_run, calls)；calls["graphql"] = 发出去的 GraphQL 请求数
    （配额就是按这个计的 ⇒ 必须数**请求数**，不是「函数调用数」）。

    为什么打桩在 subprocess.run 而不是另造一个假 gh 二进制：
    board_query.py 是在 importlib 里加载的，但 subprocess 是**同一个模块对象**
    ⇒ 打桩一次，两边都覆盖。
    """
    calls = {"total": 0, "graphql": 0}

    def _var(args, name):
        for i, a in enumerate(args):
            if a in ("-f", "-F") and i + 1 < len(args):
                k, _, v = args[i + 1].partition("=")
                if k == name:
                    return v
        return ""

    def fake_run(argv, *a, **kw):
        # ⚠️ argv 的形态是 ["gh", "api", "graphql", "-f", "query=..."]——
        #    下标从 gh 起算（早先按 ["api", ...] 算 ⇒ 计数器恒为 0 ⇒ 判据形同虚设）。
        args = list(argv)
        calls["total"] += 1
        is_gh_api = len(args) >= 3 and args[0] == "gh" and args[1] == "api"
        is_gql = is_gh_api and args[2] == "graphql"
        if is_gql:
            calls["graphql"] += 1
        # --- REST：取 title / node_id ---
        if is_gh_api and not is_gql:
            if args[2].startswith("repos/"):
                if "--jq" in args:
                    return subprocess.CompletedProcess(args, 0, "NODE_FAKE", "")
                return subprocess.CompletedProcess(
                    args, 0, json.dumps({"title": _PROBE_TITLE}), "")
            return subprocess.CompletedProcess(args, 0, "{}", "")
        # --- GraphQL ---
        query = _var(args, "query")
        raw_num = _var(args, "number")
        pnum = int(raw_num) if raw_num.isdigit() else 4
        if "items(first: 100" in query:
            return subprocess.CompletedProcess(
                args, 0,
                json.dumps(_probe_board_page(_var(args, "cursor"), pnum, board_rows)), "")
        if "projectV2" in query and "projectItems" in query:
            return subprocess.CompletedProcess(
                args, 0, json.dumps(_probe_link_context(pnum, on_board), ensure_ascii=False), "")
        if "projectItems" in query:
            return subprocess.CompletedProcess(
                args, 0, json.dumps(_probe_authoritative(pnum, on_board), ensure_ascii=False), "")
        if "addProjectV2ItemById" in query:
            return subprocess.CompletedProcess(
                args, 0,
                json.dumps({"data": {"addProjectV2ItemById": {"item": {"id": "ITEM-NEW"}}}}), "")
        return subprocess.CompletedProcess(args, 0, json.dumps({"data": {}}), "")

    return fake_run, calls


def _probe_link_roundtrips(mod, *, on_board: bool, board_rows: int = 7829) -> tuple[int, str]:
    """复刻「板面 7829 行」下的入板路径 ⇒ (GraphQL 往返数, 错误信息)。

    板面行数只影响**旧实现**（它分页拉全板）；新实现不读板面 ⇒ 行数无关。
    """
    import subprocess as _sp

    fake_run, calls = _fake_gh_run_factory(on_board=on_board, board_rows=board_rows)
    old_run = _sp.run
    _sp.run = fake_run
    cur = sys.modules.get(__name__)
    targets = {id(mod): mod}
    if cur is not None:
        targets[id(cur)] = cur
    saved = {}
    for m in targets.values():
        if hasattr(m, "GH_BACKOFF"):
            saved[id(m)] = m.GH_BACKOFF
            m.GH_BACKOFF = 0.01
    err = ""
    try:
        mod.link_item("https://github.com/oekit/pkg/pull/113", "merged")
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    finally:
        _sp.run = old_run
        for m in targets.values():
            if id(m) in saved:
                m.GH_BACKOFF = saved[id(m)]
    return calls["graphql"], err


def _link_quota_failures(mod) -> list[str]:
    """--link 的 GraphQL 往返预算判据（可在**任意** module 上跑——变异自证要靠它跑变异体）。"""
    fails: list[str] = []

    # ① 已在板上（PR「开→合」的典型现场：合入事件先到、板面已有那行）
    calls, err = _probe_link_roundtrips(mod, on_board=True)
    if err:
        fails.append(f"--link（已在板上）跑挂了：{err}")
    if calls > LINK_BUDGET:
        fails.append(
            f"--link（已在板上）用了 {calls} 次 GraphQL 往返，超过预算 {LINK_BUDGET}"
            "——入板开销随板子行数线性增长 ⇒ 合并高峰会打穿共享配额（#72）"
        )

    # ② 新增条目（不在板上 ⇒ 要多一次 add mutation）
    calls, err = _probe_link_roundtrips(mod, on_board=False)
    if err:
        fails.append(f"--link（新增条目）跑挂了：{err}")
    if calls > LINK_BUDGET:
        fails.append(
            f"--link（新增条目）用了 {calls} 次 GraphQL 往返，超过预算 {LINK_BUDGET}"
        )

    return fails


def _ast_function_calls(tree: ast.AST, fname: str, callee: str) -> list[int]:
    """函数 fname 体内调用 callee 的行号列表（静态判据用）。"""
    hits: list[int] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == fname:
            for c in ast.walk(n):
                if isinstance(c, ast.Call) and getattr(c.func, "id", "") == callee:
                    hits.append(c.lineno)
    return hits


def _transient_case_failures(mod) -> list[str]:
    """瞬时口径判据（可在**任意** module 上跑——变异自证要靠它跑变异体）。

    逐条跑共享用例表：主配额耗尽、5xx、超时、EOF 等必须判瞬时；
    404 / 401 / 403 / 422 / 认证失败必须判**不**瞬时。
    """
    fails: list[str] = []
    for text, want in mod.TRANSIENT_SHARED_CASES:
        got = mod._is_transient(text)
        if got != want:
            fails.append(f"_is_transient({text[:60]!r}) = {got}，期望 {want}")
    return fails


def selftest() -> int:
    """离线自测：嵌套 tag 解析 / 真相源装载 / Layer 覆盖 / 副本是否漂移。

    纯静态断言，**不触网**（CI 里没有 gh 凭证也能跑）。
    判据失效必须红——否则这道门禁只是摆设（与 board_query.py --selftest 同思路）。

    这里红起来最有价值的一条是「内嵌副本 vs 真相源」：2026-10-25 之前，
    手抄清单与 matrix.py 漂移（21 vs 24）却没有任何门禁会报，
    代价是版本大盘长期缺 3 行主模块 + 1 行嵌套模块。
    """
    fails: list[str] = []

    # 1) 嵌套 tag 解析：多层路径必须完整保留
    cases = [
        ("hlog/v0.1.4", ("hlog", "v0.1.4")),
        (
            "observability/tracing/instrumentation/kitexotel/v0.1.0",
            ("observability/tracing/instrumentation/kitexotel", "v0.1.0"),
        ),
        ("v0.26.0", None),            # 根 tag 不是嵌套 tag
        ("hlog/notaversion", None),   # 版本号不合规
    ]
    for tag, want in cases:
        got = parse_nested_tag(tag)
        if got != want:
            fails.append(f"parse_nested_tag({tag!r}) = {got!r}，期望 {want!r}")

    # 2) 真相源装载 + Layer 覆盖
    modules, nested, src = load_truth()
    if not modules:
        fails.append("真相源模块清单为空")
    for m in modules:
        if m not in LAYER_BY_MODULE:
            fails.append(f"模块 {m} 缺 Layer 归属（建行会没有层位）")
    for extra in LAYER_BY_MODULE:
        if extra not in modules:
            fails.append(f"Layer 表里的 {extra} 不在模块清单里")
    for repo, path in nested:
        if not path or path.startswith("/") or path.endswith("/") or "//" in path:
            fails.append(f"嵌套项 {repo}/{path} 的仓内路径不合法")
        if repo not in modules:
            fails.append(f"嵌套项 {repo}/{path} 的父仓不在模块清单里")

    # 3) 副本与真相源一致（漂移即红——本次修复的核心不变量）
    if modules != list(_FALLBACK_MODULES) or nested != list(_FALLBACK_NESTED):
        fails.append(
            f"内嵌副本与真相源 {src} 漂移"
            f"（副本 {len(_FALLBACK_MODULES)} 主/{len(_FALLBACK_NESTED)} 嵌套，"
            f"真相源 {len(modules)} 主/{len(nested)} 嵌套）——"
            "请把 _FALLBACK_MODULES / _FALLBACK_NESTED 更新到一致"
        )

    # 4) 行序：规范序 = 草稿钉最前 + createdAt 倒序；漂移检测要能认出「反了」
    fake_fields = {
        "Kind": {"id": "F-KIND", "options": [{"id": "O-BUG", "name": "Bug"}]},
    }
    org_items = [
        {"url": "u1", "title": "old", "createdAt": "2026-10-01T00:00:00Z"},
        {"url": "u2", "title": "new", "createdAt": "2026-10-20T00:00:00Z"},
        {"url": "u3", "title": "mid", "createdAt": "2026-10-10T00:00:00Z"},
    ]
    fake_board = {
        "fields": fake_fields,
        "items": [
            {"id": "i-draft", "url": None, "title": "SOP", "created": None, "body": "b", "fv": {}},
            {"id": "i-new", "url": "u2", "title": "new", "created": "2026-10-20T00:00:00Z", "fv": {}},
            {"id": "i-mid", "url": "u3", "title": "mid", "created": "2026-10-10T00:00:00Z", "fv": {}},
            {"id": "i-old", "url": "u1", "title": "old", "created": "2026-10-01T00:00:00Z", "fv": {}},
        ],
    }
    plan = build_row_plan(fake_board, org_items, {"u1": [("Kind", "Bug")]})
    plan_urls = [p["url"] for p in plan]
    if plan_urls != [None, "u2", "u3", "u1"]:
        fails.append(f"build_row_plan 顺序 = {plan_urls}，期望 [None, 'u2', 'u3', 'u1']")
    row_u1 = next((p for p in plan if p["url"] == "u1"), None)
    if not row_u1 or row_u1["fields"] != [("F-KIND", "O-BUG")]:
        fails.append(f"build_row_plan 没把推导列写成 (field_id, option_id)：{row_u1}")
    if row_order_drift(fake_board, plan):
        fails.append("row_order_drift 对「已经是规范序」误报漂移")
    shuffled = dict(fake_board, items=list(reversed(fake_board["items"])))
    if not row_order_drift(shuffled, plan):
        fails.append("row_order_drift 对「顺序反了」漏报漂移")
    # 草稿行必须钉在最前，且重建时不丢正文
    if not plan[0]["draft"] or plan[0]["body"] != "b":
        fails.append("build_row_plan 没把草稿行钉在最前 / 丢了正文")

    # 5) 视图钉死表：过滤器与列必须字段名齐全（写错的名字会被静默跳过）
    for number, spec in PINNED_VIEWS.items():
        for name, want in spec.items():
            for col in want.get("columns", []):
                if col not in ("Title", "Status", "Kind", "Module", "Created", "Closed",
                               "Review", "Scope", "Updated",
                               # #2 版本大盘 / #3 矩阵健康
                               "序号", "Layer", "Latest", "Prior", "Parent",
                               "Hygiene", "Drift", "Install", "Tag", "Note"):
                    fails.append(f"#{number} 视图「{name}」钉了未知列 {col}")

    # 6) 人工流转态不许被脚本冲掉（Review / Status 都一样）
    review_cases = [
        ("merged", "审阅中", "已合入"),   # 落到终态 ⇒ 脚本说了算
        ("closed", "审阅中", "已关闭"),
        ("open", "审阅中", "审阅中"),     # 在途的人工流转态 ⇒ 原样保留
        ("open", "需修改", "需修改"),
        ("open", "可合入", "可合入"),
        ("open", None, "待审"),          # 没人动过 ⇒ 落待审
        ("open", "待审", "待审"),
    ]
    for state, cur, want in review_cases:
        got = want_review(state, cur)
        if got != want:
            fails.append(f"want_review({state!r}, {cur!r}) = {got!r}，期望 {want!r}")
    status_cases = [
        ("closed", "In Progress", "Done"),
        ("open", "In Progress", "In Progress"),
        ("open", None, "Todo"),
        ("open", "Todo", "Todo"),
    ]
    for state, cur, want in status_cases:
        got = want_issue_status(state, cur)
        if got != want:
            fails.append(f"want_issue_status({state!r}, {cur!r}) = {got!r}，期望 {want!r}")

    # 7) 内部调用点的参数必须与被调函数签名一致（2026-10-27 实测踩过：
    #    改了 rebuild_rows 的签名、漏改调用点 ⇒ 脚本编译得过、跑到那行才 TypeError，
    #    而那行恰好是「重建看板」⇒ CI 红了但板面已经删了一半。静态查一遍最省事）。
    src_text = Path(__file__).read_text(encoding="utf-8")
    try:
        tree = ast.parse(src_text)
    except SyntaxError as exc:
        fails.append(f"脚本自身语法错误：{exc}")
    else:
        for msg in _ast_call_site_finds(tree):
            fails.append(msg)

    # 8) 检查器自身的判据必须成立——「检查器判据失效必须红」，否则这道门禁只是摆设。
    #    8a) 判据用例：合法调用不许报错，非法调用必须报错（防检查器被改松/改坏）；
    #    8b) 文件级反证：把本脚本里 rebuild_rows 的调用点改坏，检查器必须抓住
    #        （复刻 2026-10-27 那次真实事故：漏改调用点 ⇒ 跑到重建才炸）。
    probe_defs = '''
def f(a, b, *, c=1, d):
    return a

def g(a, b=2, *args, **kw):
    return a

def h(a, b, **kw):
    return a
'''
    ok_calls = {
        "f(1, 2, d=3)": "关键字填位置参数 + 必填 kwonly 齐",
        "f(1, b=2, d=3)": "位置+关键字混填",
        "g(1, 2, 3, x=4)": "被调函数带 *args/**kwargs",
        "h(1, 2, x=3)": "被调函数带 **kwargs",
        "f(*xs, d=1)": "调用点用 *args 展开（个数未知 ⇒ 跳过位置检查）",
    }
    bad_calls = {
        "f(1, 2)": "漏传必填 kwonly",
        "f(1)": "少传位置参数",
        "f(1, 2, 3, 4)": "多传位置参数",
        "f(1, 2, d=3, zz=9)": "未知关键字",
    }
    for expr, why in ok_calls.items():
        try:
            ptree = ast.parse(probe_defs + "\n" + expr + "\n")
        except SyntaxError as exc:
            fails.append(f"判据用例 {expr!r} 本身语法错：{exc}")
            continue
        errs = _ast_call_site_finds(ptree)
        if errs:
            fails.append(f"判据用例 {expr!r}（{why}）被误报：{errs[0]}")
    for expr, why in bad_calls.items():
        try:
            ptree = ast.parse(probe_defs + "\n" + expr + "\n")
        except SyntaxError as exc:
            fails.append(f"判据用例 {expr!r} 本身语法错：{exc}")
            continue
        errs = _ast_call_site_finds(ptree)
        if not errs:
            fails.append(f"判据用例 {expr!r}（{why}）漏报——检查器判据失效")

    broken_tree = ast.parse(src_text)
    victim_call = None
    for n in ast.walk(broken_tree):
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "rebuild_rows":
            victim_call = n
            break
    if victim_call is None:
        fails.append("反证样本构造失败：脚本里找不到 rebuild_rows 的调用点")
    else:
        # 直接在 AST 上删掉一个实参 ⇒ 复刻「改了签名、漏改调用点」的现场
        victim_call.args.pop(0)
        berrs = _ast_call_site_finds(broken_tree)
        if not any("rebuild_rows" in e for e in berrs):
            fails.append(
                "反证失败：把 rebuild_rows 调用点改坏后自检没报错——检查器已失效"
            )

    # 9) 未定义名检查（2026-10-25 实测踩过：#32 把 sync_pinned_view_filters
    #    改名成 sync_pinned_view_configs、**漏改一处调用点** ⇒ 脚本编译得过、
    #    跑到那行才 NameError；而那行在「刷新版本大盘」路径上 ⇒ 全 org 每个
    #    模块仓的「即时入板」job 都红（各仓 workflow 都 checkout 本仓脚本复用）。
    #    8a/8b 那道只查「本文件内已定义函数」的参数匹配，对「压根不存在的名字」
    #    直接跳过 ⇒ 改名/删除造成的 NameError 整类漏网，必须另立一道。
    #    9a) 判据用例：合法调用不许报错、未定义名必须报错（防检查器被改松/改坏）
    #    9b) 文件级反证：把本脚本里的函数定义改名（复刻 #32 现场），检查器必须抓住
    undef_ok_probe = """
import os
from pathlib import Path

def defined(a):
    return a

def caller():
    local = 1
    return defined(local) + len("x") + len(str(Path(".")))
"""
    undef_bad_probe = undef_ok_probe + "\nundefined_thing(1)\n"
    # 局部遮蔽：名字在别处绑过 ⇒ 按「宁可漏报」放过（这是判据的边界，要钉住）
    undef_shadow_probe = """
def f():
    g = 1
    return g()
"""
    for label, probe, want_err in (
        ("合法调用", undef_ok_probe, False),
        ("未定义名", undef_bad_probe, True),
        ("局部遮蔽（按宽松判据放过）", undef_shadow_probe, False),
    ):
        try:
            ptree = ast.parse(probe)
        except SyntaxError as exc:
            fails.append(f"未定义名判据用例 {label!r} 本身语法错：{exc}")
            continue
        uerrs = _ast_undefined_name_finds(ptree)
        if want_err and not uerrs:
            fails.append(f"未定义名判据用例 {label!r} 漏报——检查器判据失效")
        if not want_err and uerrs:
            fails.append(f"未定义名判据用例 {label!r} 被误报：{uerrs[0]}")

    # 9b) 文件级反证：改名一个真实函数定义 ⇒ 其调用点变成未定义名 ⇒ 必须报
    renamed_tree = ast.parse(src_text)
    victim_def = None
    for n in ast.walk(renamed_tree):
        if isinstance(n, ast.FunctionDef) and n.name == "sync_pinned_view_configs":
            victim_def = n
            break
    if victim_def is None:
        fails.append("反证样本构造失败：脚本里找不到 sync_pinned_view_configs 的定义")
    else:
        victim_def.name = "sync_pinned_view_configs_RENAMED"
        uerrs = _ast_undefined_name_finds(renamed_tree)
        if not any("sync_pinned_view_configs" in e for e in uerrs):
            fails.append(
                "反证失败：把函数定义改名后未定义名检查没报错——检查器已失效"
            )

    # 10) gh 瞬时故障重试（2026-10-29 实测：oekit/data run#228 撞 HTTP 502、
    #     oekit/workflow run#79 撞 HTTP 504 ⇒ 整轮入板刷新红，板面停在旧值）。
    #     判据必须能区分「瞬时（该重试）」与「真错（不该重试）」。
    #     ⚠️ 光测正则不够——正则对了但**调用路径没走重试**也等于没修 ⇒
    #     这里用**假 gh**（PATH 前置一个脚本）真跑一遍，数它被调用了几次。
    transient_cases = [
        # (gh 报错文本, 期望是否瞬时)
        ("gh: HTTP 502", True),
        ("gh: HTTP 504", True),
        ("gh: HTTP 500", True),
        ("gh: HTTP 503", True),
        # 真实观测到的自然语言超时文案（workflow run#79 的原文）
        ("gh: We couldn't respond to your request in time. Sorry about that. "
         "Please try resubmitting your request and contact us if the problem "
         "persists. (HTTP 504)", True),
        # ⚠️ 永久错误，但正文里**混进了 5xx 样数字**（GitHub 的 GraphQL 报错
        #    常把字段/节点 ID 回显出来）⇒ 必须按「永久」处理，不能重试。
        #    这条是 NON_RETRYABLE_RE 存在的理由：TRANSIENT_RE 里的裸 `\b5\d\d\b`
        #    会命中「500」这个数字 ⇒ 没有 NON_RETRYABLE 兜底就会白等 6 秒。
        ("gh: HTTP 404: Not Found (field 500 not found)", False),
        ("gh: HTTP 404: Not Found (HTTP 404)", False),
        ("gh: HTTP 401: Bad credentials", False),
        ("gh: HTTP 403: Resource not accessible by integration", False),
        ("gh: HTTP 422: Validation Failed", False),
        # 认证失败（dependabot 场景的经典形态）——绝不能重试
        ("To get started with GitHub CLI, please run: gh auth login", False),
        ("", False),
    ]
    for text, want in transient_cases:
        got = _is_transient(text)
        if got != want:
            fails.append(
                f"_is_transient({text[:60]!r}) = {got}，期望 {want}"
            )

    # 10b) 变异验证：**真的重试了**才算修好。
    #      假 gh：第一次吐 502，第二次吐正常 ⇒ 必须成功返回，且被调用 2 次。
    #      ⇒ 退回旧写法（不重试）时，第一次就抛 ⇒ 判据转红。
    #      ⚠️ **每条出口都要单独钉**：2026-10-29 的两次红分别死在
    #      `_gh_run`（data run#228，502）与 `latest_tags`（workflow run#79，504）
    #      —— 只钉其中一条，另一条退回旧写法照样全绿。
    for target in ("_gh_out", "_gh_run", "latest_tags"):
        retry_probe = _probe_gh_retry(target=target)
        if retry_probe is None:
            fails.append(f"重试探针构造失败：无法在临时目录造出假 gh（{target}）")
            continue
        ok_out, calls = retry_probe
        if calls != 2:
            fails.append(
                f"瞬时故障重试探针[{target}]：假 gh 被调用 {calls} 次，期望 2 次"
                "（1 次 = 没重试，重试逻辑没生效）"
            )
        if not ok_out:
            fails.append(f"瞬时故障重试探针[{target}]：重试后没拿到结果")

    # 10c) 反向探针：**真错不该重试**（否则一次 404 要白等 6 秒）。
    #      假 gh 永远吐 404 ⇒ 必须只被调用 1 次并抛错。
    for target in ("_gh_out", "_gh_run", "latest_tags"):
        no_retry_probe = _probe_gh_retry(
            stderr="gh: HTTP 404: Not Found (HTTP 404)", target=target)
        if no_retry_probe is None:
            fails.append(f"重试探针构造失败：无法在临时目录造出假 gh（404/{target}）")
            continue
        _out, calls = no_retry_probe
        if calls != 1:
            fails.append(
                f"非瞬时错误探针[{target}]：假 gh 被调用 {calls} 次，期望 1 次"
                "（真错重试 = 白等，还把真信号埋成重试后仍失败）"
            )

    # 10c2) 限流类瞬时故障必须走**长退避**（2026-12-18 21:17Z 实测：secondary
    #       rate limit 报文要求「Please wait a few minutes before you try again」，
    #       旧实现 2s/4s 退避 ⇒ 立刻重撞仍 403 ⇒ 大盘同步整轮红）。
    rl_probe = _probe_rate_limit_backoff()
    if rl_probe is None:
        fails.append("限流退避探针构造失败：无法在临时目录造出假 gh")
    else:
        _rl_out, _rl_calls, _rl_waits, _rl_raised = rl_probe
        if _rl_raised or (_rl_out or "").strip() != "OK":
            fails.append("限流退避探针：重试后没拿到结果")
        if _rl_calls != 2:
            fails.append(
                f"限流退避探针：假 gh 被调用 {_rl_calls} 次，期望 2 次"
            )
        if not _rl_waits or min(_rl_waits) < GH_RATE_LIMIT_BACKOFF:
            fails.append(
                f"限流退避探针：等待 {_rl_waits!r} 秒，期望 >= {GH_RATE_LIMIT_BACKOFF}s"
                "（对 secondary rate limit 用短退避 = 立刻重撞仍 403）"
            )

    # 10d) 瞬时错误耗尽重试后**必须抛**（不能静默吞掉）——静默吞 = 板面留旧值且无人知晓。
    exhaust_probe = _probe_gh_retry(always_fail="gh: HTTP 502")
    if exhaust_probe is None:
        fails.append("重试探针构造失败：无法在临时目录造出假 gh（耗尽场景）")
    else:
        raised, calls = exhaust_probe
        if not raised:
            fails.append("瞬时错误重试耗尽后没有抛错——失败被静默吞掉了")
        if calls != GH_TRIES:
            fails.append(
                f"瞬时错误重试耗尽：假 gh 被调用 {calls} 次，期望 {GH_TRIES} 次"
            )

    # 10e) module_exists：**瞬时故障不得被读成「仓不存在」**，且
    #      **404 必须被读成「不存在」**（不是「存在」）。
    #      读成不存在 ⇒ 陈旧行清理会**删掉还活着的行**（不可逆）；
    #      读成存在 ⇒ 陈旧行**永远清不掉**（清理功能形同虚设）。
    mod_probe = _probe_gh_retry(always_fail="gh: HTTP 502", target="module_exists")
    if mod_probe is None:
        fails.append("重试探针构造失败：无法在临时目录造出假 gh（module_exists）")
    else:
        raised, calls = mod_probe
        if not raised:
            fails.append(
                "module_exists 把瞬时故障读成了「不存在」——"
                "这会让陈旧行清理删掉还活着的行"
            )

    # 10e2) 404 → 必须返回 False（不存在）。
    #      假 gh 永远吐 404 ⇒ module_exists 必须答 False，**且不能抛**。
    mod404 = _probe_gh_retry(
        stderr="gh: Not Found (HTTP 404)", always_fail="gh: Not Found (HTTP 404)",
        target="module_exists")
    if mod404 is None:
        fails.append("重试探针构造失败：无法在临时目录造出假 gh（module_exists/404）")
    else:
        raised, calls = mod404
        # always_fail 模式探针只回 (raised, calls)；这里另用直接调用核对返回值
        got = _probe_module_exists_404()
        if got is None:
            fails.append("module_exists(404) 探针构造失败")
        elif got is not False:
            fails.append(
                f"module_exists 对 404 返回了 {got!r}，期望 False"
                "（把「不存在」读成「存在」⇒ 陈旧行永远清不掉）"
            )

    # 10f) 静态检查：**不得有绕过重试路径的裸 gh 调用**。
    #      这道是给「以后新写的函数」用的：新增一个用 check_output 直调 gh 的
    #      函数 ⇒ 这里立刻红（否则又是一次「只修了一条出口」的漏网）。
    try:
        _probe_tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    except SyntaxError as exc:
        fails.append(f"脚本自身语法错误（静态检查用）：{exc}")
    else:
        for msg in _gh_call_sites_without_retry(_probe_tree):
            fails.append(msg)

    # 11) --link 路径的**幂等性**（2026-11-02 实测：oekit/oekit run#41383918665）
    #     看板写入有最终一致延迟，`projectV2.items` 的分页读还会漏行 ⇒
    #     PR「开→合」只隔几秒时，第二次 link 读板面可能还看不到刚加进去的那行
    #     ⇒ 误判成「不在板上」⇒ 去重复添加 ⇒ GitHub 回
    #     "Content already exists in this project" ⇒ 整轮 link 抛异常 ⇒
    #     全 org 各仓的「即时入板」job 假红。
    #     判据本身先跑（不是只在「绿的时候」才跑）——红的时候正是最需要它的时候。
    fails.extend(_link_idempotency_failures(sys.modules[__name__]))

    # 11b) 变异自证：把「幂等信号」的容错摘掉 ⇒ 判据必须转红。
    #      否则这道门禁只是摆设——「判据全绿」只说明「绿的时候它会跑」。
    _link_src = Path(__file__).read_text(encoding="utf-8")
    _needle = "            if not is_already_on_board(exc):\n                raise\n"
    if _needle not in _link_src:
        fails.append(
            "变异样本构造失败：找不到 link_item 里的幂等容错片段"
            "（判据与实现的耦合断了 ⇒ 这道门禁已失效）"
        )
    else:
        _mutant_src = _link_src.replace(_needle, "            raise\n", 1)
        try:
            with tempfile.TemporaryDirectory() as _td:
                _mp = Path(_td) / "sync_projects_mutant.py"
                _mp.write_text(_mutant_src, encoding="utf-8")
                _spec = importlib.util.spec_from_file_location(
                    "sync_projects_mutant", _mp)
                _mod = importlib.util.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                _mfails = _link_idempotency_failures(_mod)
        except Exception as exc:
            fails.append(f"变异样本构造/加载失败：{exc}")
        else:
            if not _mfails:
                fails.append(
                    "反证失败：摘掉「already exists」的容错后判据没报错——"
                    "这道门禁没有牙齿（判据失效）"
                )

    # 12) --link 的 GraphQL 往返预算（2026-12-09 实测事故，#72）
    #     判据必须先跑（不是只在「绿的时候」才跑）——红的时候正是最需要它的时候。
    fails.extend(_link_quota_failures(sys.modules[__name__]))

    # 12a) 静态判据：--link 路径**不得**再全量拉板
    #      （load_project 会把整块板子分页拉完 ⇒ 往返数随板子行数线性增长）。
    try:
        _tree12 = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    except SyntaxError as exc:
        fails.append(f"脚本自身语法错误（判据 12a 用）：{exc}")
    else:
        _hits = _ast_function_calls(_tree12, "link_item", "load_project")
        if _hits:
            fails.append(
                f"link_item 体内又出现了 load_project() 调用（第 {_hits} 行）"
                "——那是全量拉板（实测 #4 板 79 次往返）⇒ 判据失效"
            )

    # 12b) 变异自证：把 link_item 退回「全量拉板」⇒ 判据必须转红。
    #      否则这道门禁只是摆设——「判据全绿」只说明「绿的时候它会跑」。
    _src12 = Path(__file__).read_text(encoding="utf-8")
    _needle12 = "    ctx = link_context(repo, num, proj_num)\n"
    if _needle12 not in _src12:
        fails.append(
            "变异样本构造失败：找不到 link_item 里的 link_context 调用片段"
            "（判据与实现的耦合断了 ⇒ 这道门禁已失效）"
        )
    else:
        _mutant12 = _src12.replace(
            _needle12,
            "    _full_board = load_project(proj_num)  # 变异：退回全量拉板\n" + _needle12,
            1,
        )
        try:
            with tempfile.TemporaryDirectory() as _td:
                _mp = Path(_td) / "sync_projects_mutant.py"
                _mp.write_text(_mutant12, encoding="utf-8")
                _bq = Path(__file__).resolve().parent / "board_query.py"
                if _bq.exists():
                    (Path(_td) / "board_query.py").write_text(
                        _bq.read_text(encoding="utf-8"), encoding="utf-8")
                _spec = importlib.util.spec_from_file_location(
                    "sync_projects_mutant", _mp)
                _mod = importlib.util.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                _mfails = _link_quota_failures(_mod)
        except Exception as exc:
            fails.append(f"变异样本构造/加载失败：{exc}")
        else:
            if not _mfails:
                fails.append(
                    "反证失败：把 link_item 退回全量拉板后判据没报错——"
                    "这道门禁没有牙齿（判据失效）"
                )

    # 13) 瞬时口径：主配额耗尽必须判瞬时（2026-12-09 真实现场）
    #     —— 两份实现（sync-projects.py / matrix-tools 的 ghsafe.py）逐条一致，
    #     跨仓那一半由 scripts/transient_parity.py 核验（点名两端）。
    fails.extend(_transient_case_failures(sys.modules[__name__]))
    if not _is_transient(
        "gh: API rate limit already exceeded for user ID 30000714."
    ):
        fails.append(
            "主配额耗尽报文没被判成瞬时 ⇒ 不重试、直接红"
            "（2026-12-09 实测：12 仓 main 的「即时入板」全红，红因一致）"
        )

    # 13b) 变异自证：把 rate limit 从共享口径里抽掉 ⇒ 判据必须转红。
    _src13 = Path(__file__).read_text(encoding="utf-8")
    _needle13 = 'r"rate limit|abuse detection|secondary rate|abuse|"'
    if _needle13 not in _src13:
        fails.append("变异样本构造失败：找不到 TRANSIENT_BASE_RE 的共享口径片段")
    else:
        _mutant13 = _src13.replace(
            _needle13, 'r"abuse detection|secondary rate|abuse|"', 1)
        try:
            with tempfile.TemporaryDirectory() as _td:
                _mp = Path(_td) / "sync_projects_mutant.py"
                _mp.write_text(_mutant13, encoding="utf-8")
                _spec = importlib.util.spec_from_file_location(
                    "sync_projects_mutant", _mp)
                _mod = importlib.util.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                _mfails = _transient_case_failures(_mod)
        except Exception as exc:
            fails.append(f"变异样本构造/加载失败：{exc}")
        else:
            if not _mfails:
                fails.append(
                    "反证失败：把 rate limit 从瞬时口径里抽掉后判据没报错——"
                    "这道门禁没有牙齿（判据失效）"
                )

    for f in fails:
        print(f"FAIL {f}")
    if fails:
        return 1
    print(f"selftest OK（真相源 {src}：{len(modules)} 主模块 / {len(nested)} 嵌套模块）")
    return 0


def _enable_line_buffering() -> None:
    """让 stdout 行缓冲。

    2026-10-25 实测：#4 的行序重建跑到一半被整点同步 cancel 时，
    **CI 日志里只剩第一行**（进程被杀 ⇒ 块缓冲的 stdout 没落盘），
    现场完全看不到「删到第几行、重建到第几行」。
    行缓冲后每个 print 立刻落盘 ⇒ 被 kill 也留得下已经发生的部分。
    """
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass  # stdout 不是 TextIOWrapper（例如被重定向成别的流）时忽略


def main() -> int:
    _enable_line_buffering()
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--only", type=int, choices=[1, 2, 3, 4], help="只跑某块大盘")
    ap.add_argument("--link", metavar="URL", help="即时把单条 issue/PR 挂进大盘")
    ap.add_argument("--state", default="open", help="--link 配套状态：open|closed|merged")
    ap.add_argument(
        "--refresh-module",
        metavar="NAME",
        help="事件驱动：刷新单模块的版本矩阵 + 矩阵健康（tag/README 变更后）",
    )
    ap.add_argument(
        "--selftest",
        action="store_true",
        help="离线自测：嵌套 tag 解析 / 真相源装载 / Layer 覆盖 / 行序规则（不触网）",
    )
    ap.add_argument(
        "--reorder",
        action="store_true",
        help="强制重建看板行序（#1/#4），无视行数阈值——大板子必须手工指定",
    )
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    # 凭证前置检查——**所有**模式都要过这一关（连 dry-run 也会调 API）。
    # 放在最前面是有意的：没有凭证时任何一步都会以 exit 4 崩在 gh 的调用上，
    # 报错还落在最内层，看不出「是没凭证」这件真正的事。
    reason = no_credential_reason()
    if reason is not None:
        if is_dependabot_run():
            print(
                f"::warning::{reason}——跳过看板同步。"
                "依赖类 PR 不进人工审查队列是预期行为；看板对齐由每小时定时任务兜底。"
            )
            return 0
        print(
            f"::error::{reason}——看板同步需要 OEKIT_PROJECT_TOKEN"
            "（scope: project + read:org）"
        )
        return 1

    if args.link:
        link_item(args.link, args.state)
        print("\nOK")
        return 0

    if args.refresh_module:
        refresh_module(args.refresh_module)
        print("\nOK")
        return 0

    only = args.only
    if only in (None, 1):
        sync_issue_board(args.apply, force_reorder=args.reorder)
    if only in (None, 4):
        sync_pr_board(args.apply, force_reorder=args.reorder)
    if only in (None, 2):
        sync_version_board(args.apply)
        roll_recent_changes_view(args.apply)
    if only in (None, 3):
        sync_health_board(args.apply)
    # 视图的过滤器/可见列钉死（三块板统一在这里收口）
    sync_pinned_view_configs(args.apply)
    check_pinned_groups(args.apply)
    print("\nOK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
