#!/usr/bin/env python3
"""跨仓一致性判据：「什么算瞬时」在两个仓里必须**逐条一致**。

两端（点名，判据必须说清是哪两端）：
  * oekit/.github/scripts/sync-projects.py —— 看板入板链路的 gh 调用层
  * oekit/matrix-tools/scripts/ghsafe.py —— 矩阵工具链的 gh 读取层

为什么要有这道：2026-12-09 实测，12 个仓 main 的「即时入板」全红，
红因一致是「主配额耗尽」——而两个仓对「什么算瞬时」当时有两套标准
（.github 只认 secondary rate limit、matrix-tools 认 rate limit）
⇒ 同一份故障在两个仓里得到两种处置（一个重试、一个直接红）。
⇒ 这道判据把「口径一致」从注释里的**承诺**变成**可核验的事实**。

判据三件事：
  ① 共享口径的正则**逐字节相同**（不是「语义等价」「差不多」）；
  ② 共享用例表上，两份实现的判定**逐条一致**；
  ③ 已知的**有意**差异（方向已钉死）不得增删——差异消失了也要红
     （那时该把它挪进共享表）。

用法：
  python3 scripts/transient_parity.py --ghsafe <matrix-tools>/scripts/ghsafe.py
  python3 scripts/transient_parity.py --selftest

退出码：0 = 一致；1 = 有分歧；2 = 用法错误/读不到对端（**判不了 ≠ 通过**）。
"""
from __future__ import annotations

import argparse
import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SYNC_DEFAULT = HERE / "sync-projects.py"


def load_module(path: Path, name: str):
    """按文件路径加载一个模块（两个仓的文件名都不是合法模块名 ⇒ 只能这么载）。"""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"加载 {path} 失败")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def compare(sync, ghsafe) -> list[str]:
    """比对两份实现的「什么算瞬时」⇒ 返回分歧清单（空 = 一致）。"""
    problems: list[str] = []
    base = getattr(sync, "TRANSIENT_BASE_RE", None)
    gpat = getattr(ghsafe, "TRANSIENT_RE", None)
    if base is None:
        problems.append("sync-projects.py 里没有 TRANSIENT_BASE_RE（共享口径不见了）")
    if gpat is None:
        problems.append("ghsafe.py 里没有 TRANSIENT_RE")
    if base is not None and gpat is not None and base != gpat.pattern:
        problems.append(
            "共享口径的正则**逐字节不同**：\n"
            f"  oekit/.github/scripts/sync-projects.py TRANSIENT_BASE_RE = {base!r}\n"
            f"  oekit/matrix-tools/scripts/ghsafe.py   TRANSIENT_RE     = {gpat.pattern!r}"
        )
    if gpat is None:
        return problems

    # ② 共享用例表：两边判定必须一致，且等于表里钉死的期望
    for text, want in sync.TRANSIENT_SHARED_CASES:
        gv = bool(gpat.search(text))
        sv = bool(sync._is_transient(text))
        if gv != sv or sv != want:
            problems.append(
                f"共享用例「{text[:64]!r}」两边判定不一致："
                f"ghsafe={gv} sync-projects={sv}（表里钉死 {want}）"
            )

    # ③ 已知的**有意**差异：方向钉死，差异消失也要红
    for text, want_g, want_s in sync.TRANSIENT_KNOWN_DIFFS:
        gv = bool(gpat.search(text))
        sv = bool(sync._is_transient(text))
        if (gv, sv) == (want_g, want_s):
            continue
        if gv == sv:
            problems.append(
                f"已知差异「{text[:64]!r}」已经不成立（两边现在都是 {gv}）"
                "——请把它挪进共享用例表（判据已过时）"
            )
        else:
            problems.append(
                f"已知差异「{text[:64]!r}」的方向变了："
                f"ghsafe={gv}（钉死 {want_g}）sync-projects={sv}（钉死 {want_s}）"
            )
    return problems


def _mutant_ghsafe(src: Path, dst_dir: Path) -> Path:
    """造一份 ghsafe 变异体：把共享口径里的 rate limit 抽掉。"""
    text = src.read_text(encoding="utf-8")
    needle = 'r"rate limit|abuse detection|secondary rate|abuse|"'
    if needle not in text:
        raise RuntimeError("变异样本构造失败：找不到 ghsafe 的共享口径片段")
    dst = dst_dir / "ghsafe_mutant.py"
    dst.write_text(text.replace(needle, 'r"abuse detection|secondary rate|abuse|"', 1),
                   encoding="utf-8")
    return dst


def _mutant_sync(src: Path, dst_dir: Path) -> Path:
    """造一份 sync-projects 变异体：把共享口径改一个字节。"""
    text = src.read_text(encoding="utf-8")
    needle = 'r"rate limit|abuse detection|secondary rate|abuse|"'
    if needle not in text:
        raise RuntimeError("变异样本构造失败：找不到 sync-projects 的共享口径片段")
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / "sync_projects_mutant.py"
    dst.write_text(text.replace(needle, 'r"rate limit|abuse detection|secondary rate|"', 1),
                   encoding="utf-8")
    bq = src.parent / "board_query.py"
    if bq.exists():
        (dst_dir / "board_query.py").write_text(bq.read_text(encoding="utf-8"),
                                                encoding="utf-8")
    return dst


def selftest() -> int:
    """判据自测：证明它**抓得住**自己要防的东西（变异自证）。

    反证两件事：
      ① 对端 ghsafe 少了 rate limit ⇒ 必须判出分歧；
      ② 本仓共享口径被改了一个字节 ⇒ 必须判出「逐字节不同」。
    """
    fails: list[str] = []
    sync = load_module(SYNC_DEFAULT, "sync_projects_under_test")
    ghsafe_path = Path(
        __import__("os").environ.get(
            "OEKIT_GHSAFE_PATH",
            str(HERE.parent.parent / "matrix-tools" / "scripts" / "ghsafe.py"),
        )
    )
    if not ghsafe_path.is_file():
        print(f"selftest 跳过：对端 ghsafe 读不到（{ghsafe_path}）")
        return 2
    ghsafe = load_module(ghsafe_path, "ghsafe_under_test")

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        m_ghsafe = load_module(_mutant_ghsafe(ghsafe_path, td_path), "ghsafe_mutant")
        if not compare(sync, m_ghsafe):
            fails.append(
                "反证失败：对端 ghsafe 抽掉 rate limit 后判据没报错——没有牙齿"
            )
        m_sync = load_module(_mutant_sync(SYNC_DEFAULT, td_path / "sync"), "sync_mutant")
        problems = compare(m_sync, ghsafe)
        if not any("逐字节不同" in p for p in problems):
            fails.append(
                "反证失败：本仓共享口径被改一个字节后判据没报「逐字节不同」——没有牙齿"
            )

    for f in fails:
        print(f"FAIL {f}")
    if fails:
        return 1
    print("transient_parity selftest OK（判据有牙齿）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--ghsafe",
        metavar="PATH",
        help="对端 oekit/matrix-tools/scripts/ghsafe.py 的路径",
    )
    ap.add_argument(
        "--sync",
        metavar="PATH",
        default=str(SYNC_DEFAULT),
        help="本仓 sync-projects.py 的路径（默认同目录）",
    )
    ap.add_argument("--selftest", action="store_true", help="判据自测（变异自证）")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if not args.ghsafe:
        print("用法：--ghsafe <matrix-tools>/scripts/ghsafe.py 或 --selftest",
              file=sys.stderr)
        return 2
    ghsafe_path = Path(args.ghsafe)
    if not ghsafe_path.is_file():
        print(f"::error::读不到对端 ghsafe：{ghsafe_path}——**判不了 ≠ 通过**",
              file=sys.stderr)
        return 2
    sync_path = Path(args.sync)
    if not sync_path.is_file():
        print(f"::error::读不到本仓 sync-projects.py：{sync_path}", file=sys.stderr)
        return 2

    sync = load_module(sync_path, "sync_projects_under_test")
    ghsafe = load_module(ghsafe_path, "ghsafe_under_test")
    problems = compare(sync, ghsafe)
    if problems:
        print("::error::两仓的「什么算瞬时」口径不一致：", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print("瞬时口径一致：oekit/.github/scripts/sync-projects.py ↔ "
          "oekit/matrix-tools/scripts/ghsafe.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
