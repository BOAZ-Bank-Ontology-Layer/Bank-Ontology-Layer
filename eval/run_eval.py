"""조건 A·B·C 평가 자동화 (design.md 9장, eval/README.md).

같은 질문셋을 세 조건으로 실행해 정답(questions.yaml의 answer)과 비교함.
- 조건 A: 질문 + 테이블 구조 → LLM이 SQL 작성, DB에서 실행한 결과를 채점
- 조건 B: 질문 + 테이블 구조 + 정의 문서 → LLM이 SQL 작성, DB에서 실행한 결과를 채점
- 조건 C: 에이전트(agent/loop.py의 run_agent)가 온톨로지 도구로 답함 → 최종 답변 문장을 채점
A·B 프롬프트 형식은 발표 데모(data/reference/generate_mock_data.py의 write_prompts)를 따르고,
A·B 채점은 발표 데모의 data/reference/check_answer.py와 같음 (1행 1열이면 그 값, 아니면 행 전체를 == 비교).
C 채점은 시연 점검(app/check_demo.py --llm)처럼 답변에 정답 값이 들어 있는지 확인함 (answer_matches 참고).

실행 (레포 루트)
  docker compose run --rm eval                         # A·B·C 각 3회
  docker compose run --rm eval --conditions C          # 일부 조건만
  docker compose run --rm eval --ids q01 q02 --runs 1  # 일부 문항만
  docker compose run --rm eval --dry-run               # LLM 대신 정답 SQL로 A·B 채점기 확인 (모두 정답이어야 함)
  docker compose run --rm eval --final                 # 발표에 쓸 최종 실행

결과 저장 위치
  eval/runs/     리허설·테스트 실행 (기본, git에 올리지 않음)
  eval/results/  --final로 실행한 최종 결과 (git에 올림)

필요한 환경변수 (.env): DATABASE_URL, LLM_MODEL, LLM_API_KEY (C는 ONTOLOGY_API_URL도 사용)
정답은 seed 적재 직후 기준이므로, 시연 등으로 데이터가 바뀌었다면 docker compose down -v 후 실행함.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import psycopg
import yaml

EVAL_DIR = Path(__file__).resolve().parent
QUESTIONS_PATH = EVAL_DIR / "questions.yaml"
DEFINITIONS_PATH = EVAL_DIR.parent / "data" / "reference" / "semantic_definitions.yaml"
RUNS_DIR = EVAL_DIR / "runs"        # 리허설·테스트 실행 결과 (.gitignore)
RESULTS_DIR = EVAL_DIR / "results"  # 최종 결과 (git에 올림)

# 원천 테이블 5개만 제공 (시스템 테이블 action_request, agent_trace 제외, 발표 데모 DDL과 같은 범위)
SOURCE_TABLES = ["brnc", "cust", "acct", "acct_rel", "txn"]

# 세 조건이 같은 날짜 맥락을 받도록, 조건 C 시스템 프롬프트(agent/loop.py)의 날짜 문장을 그대로 사용함
COMMON_HEADER = "기준 연도는 2026년입니다. 연도 없이 3분기를 묻는 경우 2026-07-01부터 2026-09-30까지입니다."

# 발표 원본 정의 문서에는 등급이 없음. q12(VIP)를 조건 B에서 공정하게 비교하기 위해 프롬프트에서만 덧붙임
GRADE_DEFINITION = """추가 정의 (발표 원본 정의 문서에 없는 항목)
codes:
  cust_grd_cd:
    "01": VIP
    "02": 일반"""

TAIL = "위 질문에 답하는 PostgreSQL SQL 쿼리 하나만 작성하세요. 설명 없이 SQL만 출력하세요."

# 429(요청 제한)·5xx·네트워크 오류 재시도 횟수. A·B는 openai 라이브러리의 max_retries(지수 백오프)를 씀,
# C는 에이전트가 requests로 호출하므로 run_c에서 같은 횟수만큼 질문 단위로 다시 실행함
MAX_RETRIES = 5

# 조건 C의 역할. teller는 마스킹·차단이 없어(ontology.yaml roles) 권한 영향 없이 정답률만 잼
# (design.md 시연 시나리오 1·2도 teller)
ROLE_C = "teller"


# ---------------------------------------------------------------
# 프롬프트
# ---------------------------------------------------------------

def get_dsn() -> str:
    dsn = os.environ.get("DATABASE_URL", "postgresql://bank:bank@db:5432/bank")
    return dsn.replace("postgresql+psycopg://", "postgresql://")


def schema_ddl(conn: psycopg.Connection) -> str:
    """실제 DB에서 원천 테이블의 컬럼·타입·PK·FK만 뽑아 CREATE TABLE 형식으로 만듦.

    schema.sql을 그대로 주지 않는 이유: 코드값 의미가 주석으로 적혀 있어 조건 A에 정의가 새어 나감.
    """
    blocks = []
    for table in SOURCE_TABLES:
        columns = conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
            (table,),
        ).fetchall()
        primary_key = [row[0] for row in conn.execute(
            "SELECT kcu.column_name FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema "
            "WHERE tc.table_schema = 'public' AND tc.table_name = %s AND tc.constraint_type = 'PRIMARY KEY' "
            "ORDER BY kcu.ordinal_position",
            (table,),
        )]
        foreign_keys = dict(conn.execute(
            "SELECT kcu.column_name, ccu.table_name || '(' || ccu.column_name || ')' "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema "
            "JOIN information_schema.constraint_column_usage ccu "
            "  ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema "
            "WHERE tc.table_schema = 'public' AND tc.table_name = %s AND tc.constraint_type = 'FOREIGN KEY'",
            (table,),
        ).fetchall())
        lines = [
            f"    {name} {dtype.upper()}" + (f" REFERENCES {foreign_keys[name]}" if name in foreign_keys else "")
            for name, dtype in columns
        ]
        lines.append(f"    PRIMARY KEY ({', '.join(primary_key)})")
        blocks.append(f"CREATE TABLE {table} (\n" + ",\n".join(lines) + "\n);")
    return "\n".join(blocks)


def build_prompt(condition: str, schema: str, definitions: str, question: str) -> str:
    parts = [COMMON_HEADER, "", "다음은 은행 데이터베이스(PostgreSQL)의 스키마입니다.", "", schema, ""]
    if condition == "B":
        parts += ["다음은 이 데이터베이스의 데이터 정의 문서입니다.", "", definitions, GRADE_DEFINITION, ""]
    parts += [f"질문: {question}", "", TAIL]
    return "\n".join(parts) + "\n"


# ---------------------------------------------------------------
# LLM 호출과 SQL 실행·채점
# ---------------------------------------------------------------

def ask_llm(client, model: str, prompt: str) -> tuple[str, dict]:
    """(답변 텍스트, 토큰 사용량)을 반환함. 요청 옵션은 조건 C(agent/llm.py)와 같게 맞춤."""
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        reasoning_effort="none",
    )
    usage = {
        "prompt_tokens": response.usage.prompt_tokens if response.usage else None,
        "completion_tokens": response.usage.completion_tokens if response.usage else None,
    }
    return response.choices[0].message.content or "", usage


class LLMUsageMeter:
    """조건 C용: agent.llm 모듈이 쓰는 requests만 감싸서 LLM 응답의 usage를 합산함.

    에이전트 코드(agent/llm.py, agent/loop.py)는 수정하지 않음. 한 질문에서 LLM을 여러 번 부르므로
    호출 수와 토큰을 질문 단위로 더함 (질문마다 reset).
    """

    def __init__(self, llm_module):
        self._real = llm_module.requests
        llm_module.requests = self  # agent.llm 안의 requests.post만 이 객체를 거치게 됨
        self.reset()

    def reset(self) -> None:
        self.calls, self.prompt_tokens, self.completion_tokens = 0, 0, 0

    def post(self, *args, **kwargs):
        response = self._real.post(*args, **kwargs)
        self.calls += 1
        try:
            usage = response.json().get("usage") or {}
        except ValueError:
            usage = {}
        self.prompt_tokens += usage.get("prompt_tokens") or 0
        self.completion_tokens += usage.get("completion_tokens") or 0
        return response

    def __getattr__(self, name):  # requests의 나머지 기능(예외 클래스 등)은 그대로 전달
        return getattr(self._real, name)


def extract_sql(text: str) -> str:
    """코드 블록 표시를 벗겨냄 (check_answer.py의 처리와 같음)."""
    sql = text.strip().strip("`")
    if sql.lower().startswith("sql"):
        sql = sql[3:]
    return sql.strip()


def run_sql(conn: psycopg.Connection, sql: str):
    """SQL을 실행해 (값, 오류)를 반환함. 1행 1열이면 그 값, 아니면 행 전체 (check_answer.py의 run과 같음)."""
    try:
        rows = conn.execute(sql).fetchall()
        return (rows[0][0] if len(rows) == 1 and len(rows[0]) == 1 else rows), None
    except psycopg.Error as e:
        return None, f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
    finally:
        conn.rollback()  # 읽기 전용이지만 매 문항 실행 후 상태를 되돌림


def open_readonly(dsn: str) -> psycopg.Connection:
    """LLM이 쓴 SQL을 안전하게 실행하기 위한 연결: 읽기 전용 + 문장당 시간 제한."""
    conn = psycopg.connect(dsn)
    conn.execute("SET default_transaction_read_only = on")
    conn.execute("SET statement_timeout = '10s'")
    conn.commit()
    return conn


# ---------------------------------------------------------------
# 조건 C: 에이전트 실행과 답변 채점
# ---------------------------------------------------------------

# 답변 속 숫자 하나. 앞뒤가 영문·숫자·'-'·'.'이면 숫자로 보지 않음
# (C00003, 110-000001, 2026-09-30, 3.9억 같은 ID·날짜·소수의 일부를 정답 숫자로 잘못 세지 않도록)
NUMBER = re.compile(r"(?<![0-9A-Za-z.\-])\d+(?![0-9A-Za-z.\-])")


def korean_forms(n: int) -> list[str]:
    """억·만 단위로 쓴 같은 값 (예: 389638000 → 3억8963만8000, 3억8963만8천). 어림값(약 3.9억)은 포함하지 않음."""
    eok, rest = divmod(n, 10**8)
    man, il = divmod(rest, 10**4)
    if not eok and not man:
        return []
    head = (f"{eok}억" if eok else "") + (f"{man}만" if man else "")
    if not il:
        return [head]
    forms = [head + str(il)]
    if il % 1000 == 0:
        forms.append(head + f"{il // 1000}천")
    return forms


def answer_matches(text: str, gold) -> bool:
    """에이전트 답변에 정답 값이 들어 있는지 (시연 점검 app/check_demo.py --llm의 방식: 공백·쉼표 무시하고 포함 여부).

    - 문자열 정답(계좌번호, 지점명 등): 공백·쉼표를 뺀 답변에 그대로 들어 있으면 정답
    - 숫자 정답: 답변 속 숫자 중 하나가 정답과 같으면 정답. 자릿수 쉼표(389,638,000)와
      억·만 단위 표기(3억 8,963만 8,000원)는 같은 값이므로 인정하고, 어림값(약 3.9억)은 오답
      단순 포함 비교를 쓰지 않는 이유: 정답 3이 "C00003"이나 "2026-09-30" 속 숫자와도 맞아버림
    """
    plain = re.sub(r"[\s,]", "", text or "")
    if isinstance(gold, str):
        return re.sub(r"[\s,]", "", gold) in plain
    digits = re.sub(r"(?<=\d),(?=\d{3})", "", text or "")  # 자릿수 쉼표만 제거 (공백은 숫자 경계로 남김)
    if any(int(m) == gold for m in NUMBER.findall(digits)):
        return True
    return any(re.search(re.escape(form) + r"(?!\d)", plain) for form in korean_forms(gold))


def tool_has_answer(steps: list[dict], gold) -> bool:
    """도구 결과(서비스 응답)에 정답 값이 있었는지. 오답 원인 구분용 참고 기록
    (있었는데 틀림 → LLM이 결과를 잘못 옮김, 없었음 → 도구 선택·인자 문제. eval/check_layer.py의 구분과 같은 취지)."""
    def walk(value) -> bool:
        if isinstance(value, dict):
            return any(walk(v) for v in value.values())
        if isinstance(value, list):
            return any(walk(v) for v in value)
        if isinstance(value, bool) or value is None:
            return False
        return str(value) == str(gold)

    return any(walk(s["output"]) for s in steps if s.get("tool") != "describe_ontology")


def wait_for_service(requests_module, timeout_s: int = 60) -> None:
    """C 시작 전에 Ontology Service가 응답할 때까지 기다림 (compose의 depends_on은 컨테이너 시작만 보장함).

    서비스가 안 떠 있으면 에이전트가 도구 오류를 받은 채 답해 오답으로 기록되므로, 평가를 시작하지 않음.
    """
    url = os.getenv("ONTOLOGY_API_URL", "http://localhost:8001").rstrip("/") + "/health"
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if requests_module.get(url, timeout=5).json().get("status") == "ok":
                return
        except (requests_module.RequestException, ValueError):
            pass
        if time.monotonic() > deadline:
            sys.exit(f"Ontology Service에 연결할 수 없음 ({url}). docker compose up 상태 확인")
        time.sleep(2)


def run_c(run_agent, requests_module, meter: "LLMUsageMeter", question: str, session_id: str) -> tuple[dict, int]:
    """에이전트를 실행해 (결과, 시도 횟수)를 반환함. 429·5xx·네트워크 오류(requests 예외)면 기다렸다가 질문을 처음부터 다시 실행함.

    에이전트(agent/llm.py)는 재시도가 없어 여기서 감쌈. 평가 질문은 조회만 하므로 다시 실행해도 데이터가 바뀌지 않음.
    토큰·LLM 호출 수는 성공한 시도만 셈 (A·B도 openai 라이브러리가 재시도해 응답 1개의 usage만 남는 것과 맞춤).
    """
    for attempt in range(1, MAX_RETRIES + 2):
        meter.reset()
        try:
            return run_agent(question, ROLE_C, session_id), attempt
        except requests_module.RequestException as e:
            if attempt > MAX_RETRIES:
                raise
            wait = min(2 ** attempt, 30)
            print(f"  LLM 요청 실패 ({type(e).__name__}), {wait}초 후 다시 시도 ({attempt}/{MAX_RETRIES})")
            time.sleep(wait)
    raise AssertionError("unreachable")


# ---------------------------------------------------------------
# 실행과 결과 정리
# ---------------------------------------------------------------

def pad(text: str, width: int) -> str:
    """한글은 화면에서 2칸을 차지하므로 표시 폭 기준으로 공백을 채움."""
    shown = sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)
    return text + " " * max(width - shown, 0)


def summarize(records: list[dict], conditions: list[str]) -> None:
    def avg(rs: list[dict], key: str) -> float:
        values = [r[key] for r in rs if r.get(key) is not None]
        return sum(values) / len(values) if values else 0.0

    print("\n[조건별 정답률과 비용]  (평균은 질문 1개 기준)")
    for cond in conditions:
        rs = [r for r in records if r["condition"] == cond]
        ok = sum(r["correct"] for r in rs)
        print(f"  {cond}: {ok}/{len(rs)} ({ok / len(rs):.0%})"
              f"  소요 {avg(rs, 'latency_s'):.2f}초"
              f"  LLM 호출 {avg(rs, 'llm_calls'):.1f}회  도구 호출 {avg(rs, 'tool_calls'):.1f}회"
              f"  입력 토큰 {avg(rs, 'prompt_tokens'):,.0f}  출력 토큰 {avg(rs, 'completion_tokens'):,.0f}")

    print("\n[태그별 정답률]  (태그 정의는 questions.yaml 상단 주석 참고)")
    by_tag: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        for tag in r["tags"]:
            by_tag[tag][r["condition"]].append(r["correct"])
    for tag, per_cond in by_tag.items():
        cells = "  ".join(
            f"{cond} {sum(v) / len(v):.0%}" for cond in conditions if (v := per_cond.get(cond))
        )
        print(f"  {pad(tag, 10)} {cells}")


def main() -> int:
    parser = argparse.ArgumentParser(description="조건 A·B·C 평가")
    parser.add_argument("--conditions", nargs="+", choices=["A", "B", "C"], help="기본: A B C (--dry-run이면 A B)")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--ids", nargs="+", help="일부 문항만 실행 (예: q01 q02)")
    parser.add_argument("--dry-run", action="store_true", help="LLM 대신 정답 SQL로 A·B 채점기 확인")
    parser.add_argument("--final", action="store_true", help="최종 결과로 eval/results/에 저장 (기본은 eval/runs/)")
    args = parser.parse_args()
    if args.conditions is None:
        args.conditions = ["A", "B"] if args.dry_run else ["A", "B", "C"]
    if args.dry_run and "C" in args.conditions:
        # C의 LLM 없는 확인은 eval/check_layer.py(이상적인 도구 호출로 정답 대조)가 맡음
        parser.error("--dry-run은 A·B만 지원함. C는 eval/check_layer.py로 확인")

    questions = yaml.safe_load(QUESTIONS_PATH.read_text(encoding="utf-8"))["questions"]
    if args.ids:
        questions = [q for q in questions if q["id"] in args.ids]
    definitions = DEFINITIONS_PATH.read_text(encoding="utf-8")

    client, model = None, "dry-run"
    if not args.dry_run:
        from openai import OpenAI  # dry-run에서는 필요 없음
        model = os.environ["LLM_MODEL"]
        client = OpenAI(api_key=os.environ["LLM_API_KEY"], max_retries=MAX_RETRIES)

    run_agent = meter = requests = None
    if "C" in args.conditions:
        # 에이전트 코드는 수정 없이 그대로 불러씀 (레포 루트의 agent 패키지)
        sys.path.insert(0, str(EVAL_DIR.parent))
        import requests  # noqa: F811
        import agent.llm
        from agent.loop import run_agent
        meter = LLMUsageMeter(agent.llm)
        wait_for_service(requests)

    conn = open_readonly(get_dsn())
    schema = schema_ddl(conn)
    conn.rollback()

    # 결과 파일은 시작할 때 정하고 문항마다 다시 저장함 (중간에 멈춰도 그때까지 결과가 남음)
    if args.final and args.dry_run:
        print("--final은 --dry-run과 함께 쓸 수 없어 eval/runs/에 저장함")
    out_dir = RESULTS_DIR if args.final and not args.dry_run else RUNS_DIR
    out_dir.mkdir(exist_ok=True)
    prefix = "dryrun" if args.dry_run else "".join(args.conditions).lower()  # 예: abc, c
    out = out_dir / f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}.json"
    meta = {"started_at": datetime.now().isoformat(timespec="seconds"), "model": model,
            "conditions": args.conditions, "runs": args.runs, "dry_run": args.dry_run,
            "common_header": COMMON_HEADER, "role_c": ROLE_C if "C" in args.conditions else None,
            "finished": False}
    records = []

    def save() -> None:
        out.write_text(json.dumps({"meta": meta, "records": records},
                                  ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    print(f"결과 파일: {out.relative_to(EVAL_DIR.parent)} (문항마다 저장)")
    for cond in args.conditions:
        for run in range(1, args.runs + 1):
            for q in questions:
                if cond == "C":
                    session_id = f"eval-c{run}-{q['id']}-{uuid.uuid4().hex[:8]}"  # 질문마다 새 세션
                    t0 = time.perf_counter()
                    result, attempts = run_c(run_agent, requests, meter, q["question"], session_id)
                    latency = time.perf_counter() - t0
                    steps = result["steps"]
                    correct = answer_matches(result["answer"], q["answer"])
                    records.append({
                        "condition": cond, "run": run, "id": q["id"], "tags": q["tags"],
                        "answer": q["answer"], "value": result["answer"], "correct": correct, "error": None,
                        "sql": "\n\n".join(s["output"]["sql"] for s in steps if s["output"].get("sql")) or None,
                        "latency_s": round(latency, 3),
                        # 도구 호출 수: LLM이 고른 도구 호출만 셈 (run_agent가 시작할 때 자동으로 부르는 describe_ontology 제외)
                        "llm_calls": meter.calls, "tool_calls": len(steps),
                        "prompt_tokens": meter.prompt_tokens, "completion_tokens": meter.completion_tokens,
                        "tool_has_answer": tool_has_answer(steps, q["answer"]), "attempts": attempts,
                        "trace_id": result.get("trace_id"),
                        "steps": [{"tool": s["tool"], "input": s["input"], "output": s["output"]} for s in steps],
                    })
                    save()
                    print(f"{cond} {run}회 {q['id']} {'O' if correct else 'X'}  답변={result['answer']!r:.60}"
                          f"  정답={q['answer']!r}  도구 {len(steps)}회")
                    continue

                prompt = build_prompt(cond, schema, definitions, q["question"])
                t0 = time.perf_counter()
                if args.dry_run:
                    raw, usage = q["answer_sql"], {"prompt_tokens": 0, "completion_tokens": 0}
                else:
                    raw, usage = ask_llm(client, model, prompt)
                latency = time.perf_counter() - t0
                sql = extract_sql(raw)
                value, error = run_sql(conn, sql)
                correct = error is None and value == q["answer"]
                records.append({
                    "condition": cond, "run": run, "id": q["id"], "tags": q["tags"],
                    "answer": q["answer"], "value": value, "correct": correct, "error": error,
                    "sql": sql, "latency_s": round(latency, 3),
                    "llm_calls": 0 if args.dry_run else 1, "tool_calls": 0, **usage,
                })
                save()
                mark = "O" if correct else "X"
                print(f"{cond} {run}회 {q['id']} {mark}  결과={value!r:.40}  정답={q['answer']!r}"
                      + (f"  ({error})" if error else ""))
    conn.close()

    summarize(records, args.conditions)

    meta["finished"] = True  # 끝까지 실행됐는지 표시 (중간에 멈춘 파일은 False로 남음)
    save()
    print(f"\n결과 저장: {out.relative_to(EVAL_DIR.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
