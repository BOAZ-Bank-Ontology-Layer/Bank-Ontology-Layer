"""평가 결과 정리: run_eval.py가 저장한 결과 파일로 비교 표(마크다운)와 그래프(PNG)를 만듦 (issues.md 지영 #6).

실행 (레포 루트, 로컬 Python + matplotlib. DB·LLM 필요 없음)
  python eval/report.py eval/results/abc_20261130_073357.json

결과 파일과 같은 폴더에 저장함
  <결과파일>_report.md        조건별 정답률·비용 표, 함정 태그별 정답률 표
  <결과파일>_summary.png      조건별 정답률 / 질문당 입력 토큰 / 질문당 소요 시간
  <결과파일>_tags.png         함정 태그별 정답률
  <결과파일>_heatmap.png      발표용 함정별 정답률 히트맵 (HEATMAP_ROWS의 행만)
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402

# 조건별 색 (세 그래프에서 같은 조건은 같은 색)
COLORS = {"A": "#257de0", "B": "#f47230", "C": "#00b894"}
LABELS = {"A": "A 스키마만", "B": "B 정의 문서", "C": "C 온톨로지 레이어"}
TEXT, SUBTLE, GRID = "#191919", "#666666", "#e5e5e5"
# 도구 유형 태그(questions.yaml tags 첫 값)와 대조군은 함정이 아니라 표에서 따로 묶음
TOOL_TAGS = ["metric", "search", "link"]
# 발표 슬라이드(평가) 함정 표와 같은 행·이름 (태그 → 표시 이름)
HEATMAP_ROWS = [
    ("코드값", "코드값 (IN/OUT, A/D/C)"),
    ("명의인", "명의인 (대리인 제외)"),
    ("시스템거래", "시스템 거래 (이자·수수료 제외)"),
    ("취소", "취소 거래 제외"),
    ("금액방향", "금액 방향 (출금은 빼기)"),
    ("날짜", "날짜 형식"),
    ("대조군", "함정 없는 대조군"),
]
# 순차 색 (0% 연함 → 100% 진함, 한 가지 색상)
HEAT_LOW, HEAT_HIGH = "#cce3fd", "#0e3d7e"


def use_korean_font() -> None:
    installed = {f.name for f in font_manager.fontManager.ttflist}
    for name in ["Malgun Gothic", "AppleGothic", "Noto Sans CJK KR", "NanumGothic"]:
        if name in installed:
            plt.rcParams["font.family"] = name
            break
    plt.rcParams["axes.unicode_minus"] = False


def avg(rs: list[dict], key: str) -> float:
    values = [r[key] for r in rs if r.get(key) is not None]
    return sum(values) / len(values) if values else 0.0


def stats(records: list[dict], conditions: list[str]) -> dict:
    out = {}
    for c in conditions:
        rs = [r for r in records if r["condition"] == c]
        by_q = defaultdict(list)
        for r in rs:
            by_q[r["id"]].append(r["correct"])
        out[c] = {
            "ok": sum(r["correct"] for r in rs), "n": len(rs),
            "all_runs_ok": sum(all(v) for v in by_q.values()), "questions": len(by_q),
            **{k: avg(rs, k) for k in ["latency_s", "llm_calls", "tool_calls", "prompt_tokens", "completion_tokens"]},
        }
    return out


def tag_stats(records: list[dict], conditions: list[str]) -> dict:
    by_tag: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        for tag in r["tags"]:
            by_tag[tag][r["condition"]].append(r["correct"])
    return {tag: {c: (sum(v) / len(v), len(v) // len(set(rr["run"] for rr in records))) for c, v in per.items()}
            for tag, per in by_tag.items()}


def write_markdown(path: Path, meta: dict, st: dict, tags: dict, conditions: list[str]) -> None:
    lines = [
        f"# 평가 결과 ({meta['started_at']}, 모델 {meta['model']}, 조건별 {meta['runs']}회)",
        "",
        "## 조건별 정답률과 비용 (평균은 질문 1개 기준)",
        "",
        "| 조건 | 정답률 | 3회 모두 정답인 문항 | 소요 시간 | LLM 호출 | 도구 호출 | 입력 토큰 | 출력 토큰 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in conditions:
        s = st[c]
        lines.append(
            f"| {LABELS[c]} | {s['ok'] / s['n']:.0%} ({s['ok']}/{s['n']}) | {s['all_runs_ok']}/{s['questions']} "
            f"| {s['latency_s']:.2f}초 | {s['llm_calls']:.1f}회 | {s['tool_calls']:.1f}회 "
            f"| {s['prompt_tokens']:,.0f} | {s['completion_tokens']:,.0f} |"
        )
    lines += [
        "",
        "도구 호출 수는 LLM이 고른 도구만 셈 (C 에이전트가 시작할 때 자동으로 부르는 describe_ontology 제외).",
        "",
        "## 태그별 정답률",
        "",
        "| 태그 | 문항 수 | " + " | ".join(LABELS[c] for c in conditions) + " |",
        "| --- | --- | " + " | ".join("---" for _ in conditions) + " |",
    ]
    for tag in ordered_tags(tags):
        per = tags[tag]
        count = next(iter(per.values()))[1]
        lines.append(f"| {tag} | {count} | " + " | ".join(f"{per[c][0]:.0%}" for c in conditions if c in per) + " |")
    lines += ["", "태그 정의는 eval/questions.yaml 상단 주석 참고 (metric·search·link는 C에서 쓰는 도구 유형, 대조군은 함정 없는 문항)."]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ordered_tags(tags: dict) -> list[str]:
    traps = [t for t in tags if t not in TOOL_TAGS and t != "대조군"]
    return traps + [t for t in TOOL_TAGS if t in tags] + (["대조군"] if "대조군" in tags else [])


def style(ax) -> None:
    for side in ["top", "right", "left"]:
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=SUBTLE, length=0)
    ax.yaxis.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def plot_summary(path: Path, st: dict, conditions: list[str]) -> None:
    panels = [
        ("정답률", lambda s: s["ok"] / s["n"] * 100, lambda v: f"{v:.0f}%", 100),
        ("질문당 입력 토큰", lambda s: s["prompt_tokens"], lambda v: f"{v:,.0f}", None),
        ("질문당 소요 시간 (초)", lambda s: s["latency_s"], lambda v: f"{v:.1f}초", None),
    ]
    fig, axes = plt.subplots(1, 3, figsize=(12, 4.2))
    x = range(len(conditions))
    for ax, (title, get, fmt, top) in zip(axes, panels):
        values = [get(st[c]) for c in conditions]
        ax.bar(x, values, width=0.5, color=[COLORS[c] for c in conditions])
        ymax = top or max(values) * 1.15
        ax.set_ylim(0, ymax * 1.08)
        for i, v in zip(x, values):
            ax.text(i, v + ymax * 0.02, fmt(v), ha="center", va="bottom", color=TEXT, fontsize=11)
        ax.set_xticks(list(x), [LABELS[c] for c in conditions], color=TEXT, fontsize=10)
        ax.set_title(title, loc="left", color=TEXT, fontsize=12, pad=10)
        style(ax)
    fig.tight_layout()
    fig.savefig(path, dpi=200, facecolor="white")
    plt.close(fig)


def plot_tags(path: Path, tags: dict, conditions: list[str]) -> None:
    names = [t for t in ordered_tags(tags) if t not in TOOL_TAGS]
    fig, ax = plt.subplots(figsize=(12, 4.6))
    width = 0.8 / len(conditions)
    for k, c in enumerate(conditions):
        xs = [i + (k - (len(conditions) - 1) / 2) * width for i in range(len(names))]
        values = [tags[t].get(c, (0, 0))[0] * 100 for t in names]
        ax.bar(xs, values, width=width * 0.85, color=COLORS[c], label=LABELS[c])
        if c == "A":  # B·C는 모두 100%라 A 값만 표시함
            for xv, v in zip(xs, values):
                ax.text(xv, v + 2, f"{v:.0f}%", ha="center", va="bottom", color=TEXT, fontsize=9)
    ax.set_xticks(range(len(names)), names, color=TEXT, fontsize=10)
    ax.set_ylim(0, 112)
    ax.set_yticks([0, 25, 50, 75, 100], ["0%", "25%", "50%", "75%", "100%"])
    ax.set_title("태그별 정답률", loc="left", color=TEXT, fontsize=12, pad=10)
    ax.legend(frameon=False, ncol=len(conditions), loc="upper left", bbox_to_anchor=(0, 1.0), labelcolor=TEXT)
    style(ax)
    fig.tight_layout()
    fig.savefig(path, dpi=200, facecolor="white")
    plt.close(fig)


def plot_heatmap(path: Path, tags: dict, conditions: list[str]) -> None:
    from matplotlib.colors import LinearSegmentedColormap

    rows = [(tag, label) for tag, label in HEATMAP_ROWS if tag in tags]
    values = [[tags[tag].get(c, (0, 0))[0] * 100 for c in conditions] for tag, _ in rows]
    cmap = LinearSegmentedColormap.from_list("acc", [HEAT_LOW, HEAT_HIGH])
    fig, ax = plt.subplots(figsize=(7.5, 0.62 * len(rows) + 1.2))
    ax.imshow(values, cmap=cmap, vmin=0, vmax=100, aspect="auto")
    for i, row in enumerate(values):
        for j, v in enumerate(row):
            ax.text(j, i, f"{v:.0f}%", ha="center", va="center", fontsize=12,
                    color="white" if v >= 50 else TEXT)
    # 칸 사이 흰 간격
    ax.set_xticks([j - 0.5 for j in range(1, len(conditions))], minor=True)
    ax.set_yticks([i - 0.5 for i in range(1, len(rows))], minor=True)
    ax.grid(which="minor", color="white", linewidth=3)
    ax.tick_params(which="both", length=0)
    ax.set_xticks(range(len(conditions)), [LABELS[c] for c in conditions], color=TEXT, fontsize=11)
    ax.xaxis.tick_top()
    ax.set_yticks(range(len(rows)), [label for _, label in rows], color=TEXT, fontsize=11)
    for side in ax.spines.values():
        side.set_visible(False)
    ax.set_title("함정별 정답률", loc="left", color=TEXT, fontsize=12, pad=34)
    fig.tight_layout()
    fig.savefig(path, dpi=200, facecolor="white")
    plt.close(fig)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 1
    src = Path(sys.argv[1])
    data = json.loads(src.read_text(encoding="utf-8"))
    meta, records = data["meta"], data["records"]
    if not meta.get("finished"):
        print("주의: 끝까지 실행되지 않은 결과 파일임 (meta.finished = false)")
    conditions = [c for c in meta["conditions"] if any(r["condition"] == c for r in records)]

    use_korean_font()
    st, tags = stats(records, conditions), tag_stats(records, conditions)
    stem = src.with_suffix("")
    outputs = [Path(f"{stem}_report.md"), Path(f"{stem}_summary.png"), Path(f"{stem}_tags.png"),
               Path(f"{stem}_heatmap.png")]
    write_markdown(outputs[0], meta, st, tags, conditions)
    plot_summary(outputs[1], st, conditions)
    plot_tags(outputs[2], tags, conditions)
    plot_heatmap(outputs[3], tags, conditions)
    for p in outputs:
        print(f"저장: {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
