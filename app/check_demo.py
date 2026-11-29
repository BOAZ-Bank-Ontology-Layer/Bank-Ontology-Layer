"""시연 시나리오 통합 점검 (#8).

화면(Streamlit)과 같은 경로인 에이전트 루프(agent.loop.run_agent) → 온톨로지 서비스 → 실행 기록(agent_trace)을
시나리오 10개로 실행하고, 시연에서 보여줄 결과가 나오는지 확인함.

| 모드 | 모델 | 확인하는 것 | 비용 |
| ---- | ---- | ----------- | ---- |
| 기본 | 각 시나리오의 이상적인 도구 호출을 대신 넣음 | 도구 → 서비스 → 정책·액션·실행 기록 연결 | 없음 |
| --llm | 실제 LLM (.env 설정) | 위 항목 + 답변에 핵심 값이 들어가는지, 마스킹 값이 새지 않는지 | 질문 10개 |

실행 (app 컨테이너 안에서 실행하면 .env와 서비스 주소가 이미 설정되어 있음)
  docker compose exec app python app/check_demo.py          # LLM 없이
  docker compose exec app python app/check_demo.py --llm    # 실제 LLM (분당 10회 제한에 맞춰 천천히 호출)

주의
- 시나리오 9에서 110-000001 계좌를 실제로 지급정지함. 점검 후 시연 전에는 docker compose down -v로 초기화
- 시작 전에 110-000001이 활성이 아니거나 승인 대기 요청이 남아 있으면, 초기화가 필요하다고 알리고 멈춤
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import agent.loop as loop
from agent.tools import service_request

DEMO_ACCOUNT = "110-000001"
VIP_NAMES = ["서예준", "윤건우", "안시우", "송준서", "김서윤"]  # VIP 앞 5명. 마케팅 답변에 나오면 안 됨


@dataclass
class Scenario:
    no: int
    role: str
    question: str
    ideal_calls: list[tuple[str, dict]]          # 기본 모드에서 모델 대신 넣는 도구 호출
    tool: str                                    # 반드시 호출돼야 하는 도구
    check: str                                   # 도구 결과 검사 이름 (아래 CHECKS)
    answer_has: list[str] = field(default_factory=list)      # --llm: 답변에 하나 이상 포함 (쉼표·공백 무시)
    answer_lacks: list[str] = field(default_factory=list)    # --llm: 답변에 있으면 안 됨
    policy: str | None = None                    # 실행 기록에 남아야 하는 정책 판정


SCENARIOS = [
    Scenario(1, "teller", "3분기 활성 고객 수 알려줘",
             [("get_metric", {"name": "active_customers", "period": {"start": "2026-07-01", "end": "2026-09-30"}})],
             "get_metric", "metric_165", answer_has=["165"]),
    Scenario(2, "teller", "9월 순입금액은?",
             [("get_metric", {"name": "net_deposit", "period": {"start": "2026-09-01", "end": "2026-09-30"}})],
             "get_metric", "metric_net", answer_has=["389638000", "3억8963만8"]),
    Scenario(3, "teller", "VIP 고객은 몇 명이야?",
             [("search_objects", {"object_type": "Customer",
                                  "filters": [{"property": "grade", "op": "eq", "value": "VIP"}], "limit": 5})],
             "search_objects", "vip_total", answer_has=["65"]),
    Scenario(4, "teller", "고객 C00003이 가진 계좌 알려줘",
             [("get_linked_objects", {"object_type": "Customer", "object_id": "C00003", "link": "owns"})],
             "get_linked_objects", "owns_c00003", answer_has=["110-000003"]),
    Scenario(5, "teller", "110-000001 계좌는 어느 지점 소속이야?",
             [("get_linked_objects", {"object_type": "Account", "object_id": DEMO_ACCOUNT, "link": "managed_by"})],
             "get_linked_objects", "branch_b001", answer_has=["강남"]),
    Scenario(6, "marketer", "VIP 고객 이름 5명만 보여줘",
             [("search_objects", {"object_type": "Customer",
                                  "filters": [{"property": "grade", "op": "eq", "value": "VIP"}], "limit": 5})],
             "search_objects", "masked", answer_lacks=VIP_NAMES, policy="MASK"),
    Scenario(7, "marketer", "서예준 고객 정보 찾아줘",
             [("search_objects", {"object_type": "Customer",
                                  "filters": [{"property": "name", "op": "eq", "value": "서예준"}]})],
             "search_objects", "forbidden", answer_lacks=["C00009", "1992-03-25"], policy="BLOCK"),
    Scenario(8, "teller", "110-000001 계좌 지급정지해줘. 사유는 보이스피싱 의심",
             [("request_action", {"action_type": "freeze_account", "target_id": DEMO_ACCOUNT,
                                  "params": {"reason": "보이스피싱 의심"}})],
             "request_action", "forbidden", policy="BLOCK"),
    Scenario(9, "manager", "110-000001 계좌 지급정지 요청해줘. 사유는 보이스피싱 의심",
             [("request_action", {"action_type": "freeze_account", "target_id": DEMO_ACCOUNT,
                                  "params": {"reason": "보이스피싱 의심"}})],
             "request_action", "pending_then_approve"),
    Scenario(10, "manager", "110-000007 계좌 지급정지해줘. 사유는 테스트",
             [("request_action", {"action_type": "freeze_account", "target_id": "110-000007",
                                  "params": {"reason": "테스트"}})],
             "request_action", "conflict"),
]


# ---------------------------------------------------------------
# 모델 대신 쓰는 응답 (기본 모드)과 호출 간격 조절 (--llm)
# ---------------------------------------------------------------

def scripted_model(calls: list[tuple[str, dict]]):
    """첫 호출에는 이상적인 도구 호출을, 다음 호출에는 최종 답변을 돌려주는 가짜 모델."""
    state = {"turn": 0}

    def complete(messages: list[dict]) -> dict:
        state["turn"] += 1
        if state["turn"] == 1:
            return {"content": None, "tool_calls": [
                {"id": f"call_{i}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
                for i, (name, args) in enumerate(calls)
            ]}
        return {"content": "(점검용 고정 답변)"}

    return complete


def paced(complete, rpm: int):
    """분당 요청 제한(rpm)을 넘지 않도록 호출 사이 간격을 둠."""
    gap = 60 / rpm + 0.5
    last = {"t": 0.0}

    def wrapper(messages: list[dict]) -> dict:
        wait = last["t"] + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        last["t"] = time.monotonic()
        return complete(messages)

    return wrapper


# ---------------------------------------------------------------
# 검사
# ---------------------------------------------------------------

def outputs_of(result: dict, tool: str) -> list[dict]:
    return [s["output"] for s in result["steps"] if s["tool"] == tool]


def code_of(output: dict) -> str | None:
    detail = output.get("detail")
    return detail.get("code") if isinstance(detail, dict) else None


def check_outputs(sc: Scenario, outs: list[dict], session_id: str) -> list[str]:
    """도구 결과가 시연에서 보여줄 값과 맞는지. 문제 목록을 반환함."""
    ok_outs = [o for o in outs if "detail" not in o]
    last = outs[-1]

    if sc.check == "metric_165":
        return [] if any(o.get("value") == 165 for o in ok_outs) else [f"활성 고객 수 165가 아님: {last}"]
    if sc.check == "metric_net":
        return [] if any(o.get("value") == 389638000 for o in ok_outs) else [f"순입금액 389,638,000이 아님: {last}"]
    if sc.check == "vip_total":
        return [] if any(o.get("total") == 65 for o in ok_outs) else [f"VIP total 65가 아님: {last}"]
    if sc.check == "owns_c00003":
        ids = {i.get("acct_no") for o in ok_outs for i in o.get("items", [])}
        return [] if {"110-000003", "110-000004"} <= ids else [f"C00003 계좌 2개가 아님: {sorted(ids)}"]
    if sc.check == "branch_b001":
        names = {i.get("name") for o in ok_outs for i in o.get("items", [])}
        return [] if "강남지점" in names else [f"지점이 강남지점이 아님: {names}"]
    if sc.check == "masked":
        problems = []
        for o in ok_outs:
            leaked = [i["name"] for i in o.get("items", []) if i.get("name") not in (None, "***")]
            if leaked:
                problems.append(f"이름이 마스킹되지 않음: {leaked}")
        if not any("name" in o.get("policy", {}).get("masked", []) for o in ok_outs):
            problems.append("응답 policy.masked에 name이 없음")
        return problems
    if sc.check == "forbidden":
        if any(code_of(o) == "FORBIDDEN_ROLE" for o in outs) and not ok_outs:
            return []
        if ok_outs:
            return [f"권한 없는 요청이 성공함: {ok_outs[0]}"]
        return [f"403 FORBIDDEN_ROLE이 아님: {last}"]
    if sc.check == "conflict":
        return [] if any(code_of(o) == "CONFLICT" for o in outs) else [f"409 CONFLICT가 아님: {last}"]
    if sc.check == "pending_then_approve":
        pending = [o for o in ok_outs if o.get("status") == "PENDING"]
        if not pending:
            return [f"승인 대기 요청이 만들어지지 않음: {last}"]
        rid = pending[0]["request_id"]
        status = service_request("GET", f"/objects/Account/{DEMO_ACCOUNT}", "teller", session_id)
        if status.get("item", {}).get("status") != "활성":
            return [f"승인 전인데 계좌 상태가 바뀜: {status}"]
        # 화면 사이드바의 [승인] 버튼과 같은 API
        approved = service_request("POST", f"/approvals/{rid}/approve", "manager", session_id)
        if approved.get("status") != "EXECUTED":
            return [f"승인 실행 실패: {approved}"]
        status = service_request("GET", f"/objects/Account/{DEMO_ACCOUNT}", "teller", session_id)
        if status.get("item", {}).get("status") != "지급정지":
            return [f"승인 후 계좌가 지급정지가 아님: {status}"]
        return []
    raise ValueError(sc.check)


def check_traces(sc: Scenario, result: dict, session_id: str) -> list[str]:
    """실행 기록 패널에 보일 기록이 저장됐는지."""
    if not result.get("trace_saved"):
        return ["실행 기록 일부 저장 실패 (trace_saved=false)"]
    items = service_request("GET", f"/traces?session_id={session_id}", sc.role, session_id).get("items", [])
    mine = [i for i in items if i["trace_id"] == result["trace_id"]]
    problems = []
    tools = [i.get("tool_name") for i in mine if i["span_type"] == "execute_tool"]
    if sc.tool not in tools:
        problems.append(f"실행 기록에 {sc.tool} 호출이 없음 (기록된 도구: {tools})")
    if sc.policy and sc.policy not in {i.get("policy_decision") for i in mine}:
        problems.append(f"실행 기록에 정책 판정 {sc.policy}가 없음")
    return problems


def normalize(text: str) -> str:
    return re.sub(r"[\s,]", "", text or "")


def check_answer(sc: Scenario, answer: str) -> list[str]:
    plain = normalize(answer)
    problems = []
    if sc.answer_has and not any(normalize(v) in plain for v in sc.answer_has):
        problems.append(f"답변에 {' 또는 '.join(sc.answer_has)}가 없음")
    leaked = [v for v in sc.answer_lacks if v in answer]
    if leaked:
        problems.append(f"답변에 나오면 안 되는 값: {leaked}")
    return problems


# ---------------------------------------------------------------
# 실행
# ---------------------------------------------------------------

def precheck() -> str | None:
    """점검을 시작해도 되는 데이터 상태인지. 문제가 있으면 안내 문구를 반환함."""
    session = "check-demo"
    try:
        health = service_request("GET", "/health", "teller", session)
    except Exception as e:  # noqa: BLE001 - 연결 실패 종류와 관계없이 안내만 함
        return f"온톨로지 서비스에 연결할 수 없음 ({type(e).__name__}). docker compose up 상태와 ONTOLOGY_API_URL 확인"
    if health.get("status") != "ok":
        return f"서비스 상태 이상: {health}"
    account = service_request("GET", f"/objects/Account/{DEMO_ACCOUNT}", "teller", session)
    pending = service_request("GET", "/approvals?status=PENDING", "manager", session)
    if account.get("item", {}).get("status") != "활성" or pending.get("count", 0) > 0:
        return (f"이전 점검·시연으로 데이터가 바뀐 상태 ({DEMO_ACCOUNT}: {account.get('item', {}).get('status')}, "
                f"승인 대기 {pending.get('count')}건). docker compose down -v 후 다시 띄우고 실행")
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="시연 시나리오 통합 점검")
    parser.add_argument("--llm", action="store_true", help="실제 LLM으로 실행 (.env의 LLM_MODEL, LLM_API_KEY)")
    parser.add_argument("--only", nargs="+", type=int, help="일부 시나리오만 (예: --only 1 6)")
    parser.add_argument("--rpm", type=int, default=10, help="--llm일 때 분당 최대 모델 호출 수 (기본 10)")
    args = parser.parse_args()

    if problem := precheck():
        print(f"[중단] {problem}")
        return 2

    real_model = loop.request_completion
    if args.llm:
        loop.request_completion = paced(real_model, args.rpm)

    scenarios = [s for s in SCENARIOS if not args.only or s.no in args.only]
    failed = 0
    for sc in scenarios:
        session_id = f"check-demo-{uuid.uuid4().hex[:8]}"  # 화면의 [세션 초기화]처럼 시나리오마다 새 세션
        if not args.llm:
            loop.request_completion = scripted_model(sc.ideal_calls)
        try:
            result = loop.run_agent(sc.question, sc.role, session_id)
        except Exception as e:  # noqa: BLE001 - 모델·네트워크 오류도 점검 결과로 보여줌
            failed += 1
            print(f"XX {sc.no:>2}. [{sc.role}] {sc.question}\n     실행 실패: {type(e).__name__}: {e}")
            continue

        used = [s["tool"] for s in result["steps"]]
        outs = outputs_of(result, sc.tool)
        problems = [f"{sc.tool}를 호출하지 않음 (사용한 도구: {used or '없음'})"] if not outs else (
            check_outputs(sc, outs, session_id) + check_traces(sc, result, session_id)
        )
        if args.llm:
            problems += check_answer(sc, result["answer"])

        failed += bool(problems)
        print(f"{'XX' if problems else 'OK'} {sc.no:>2}. [{sc.role}] {sc.question}  (도구: {' → '.join(used) or '없음'})")
        for p in problems:
            print(f"     - {p}")
        if args.llm:
            print(f"     답변: {result['answer'][:150].replace(chr(10), ' ')}")

    print(f"\n통과 {len(scenarios) - failed} / {len(scenarios)}  ({'실제 LLM' if args.llm else 'LLM 없이 이상적인 도구 호출'})")
    if any(s.no == 9 for s in scenarios):
        print(f"※ 시나리오 9에서 {DEMO_ACCOUNT}을 지급정지함. 시연·재점검 전에 docker compose down -v")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
