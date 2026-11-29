"""Streamlit 데모 화면."""

import os
import uuid
from urllib.parse import urlencode

import requests
import streamlit as st

from agent.loop import run_agent
from agent.tools import service_request

API_URL = os.environ.get("ONTOLOGY_API_URL", "http://localhost:8001")
ROLE_LABELS = {"teller": "상담원", "marketer": "마케팅", "manager": "관리자"}


def as_markdown(text: str) -> str:
    """마스킹 값 ***이 마크다운 구분선(<hr>)으로 그려지지 않도록 이스케이프함."""
    return text.replace("***", r"\*\*\*")


def panel_request(method: str, path: str, role: str) -> dict:
    result = service_request(method, path, role, st.session_state.session_id)
    if "detail" in result:
        detail = result["detail"]
        if isinstance(detail, dict):
            detail = detail.get("message")
        raise requests.RequestException(
            detail if isinstance(detail, str) else "서비스 요청을 처리하지 못했습니다."
        )
    return result


def decide_approval(request_id: int, target_id: str, decision: str, role: str) -> None:
    label = "승인" if decision == "approve" else "거절"
    try:
        result = panel_request("POST", f"/approvals/{request_id}/{decision}", role)
    except requests.RequestException as exc:
        st.session_state.approval_feedback = ("error", f"#{request_id} {label} 실패 · {exc}")
        return
    message = f"#{request_id} {label} 완료"
    if change := result.get("change"):
        message += f" · {target_id} {change['from']} → {change['to']}"
    st.session_state.approval_feedback = ("success", message)


def show_approvals(role: str) -> None:
    st.header("승인 대기 목록")
    st.button("승인 목록 새로고침")
    if feedback := st.session_state.pop("approval_feedback", None):
        level, message = feedback
        if level == "success":
            st.success(message)
        else:
            st.error(message)

    try:
        items = panel_request("GET", "/approvals?status=PENDING", role)["items"]
    except requests.RequestException as exc:
        st.error(f"승인 목록을 불러오지 못했습니다. {exc}")
        return

    if not items:
        st.caption("대기 중인 승인 요청이 없습니다.")
    for item in items:
        request_id = item["request_id"]
        st.text(f"#{request_id} · {item['target_id']} · {item['action_type']}")
        if reason := item["params"].get("reason"):
            st.text(reason)
        approve, reject = st.columns(2)
        for column, label, decision in ((approve, "승인", "approve"), (reject, "거절", "reject")):
            column.button(
                label,
                key=f"{decision}_{request_id}",
                on_click=decide_approval,
                args=(request_id, item["target_id"], decision, role),
            )


def trace_title(steps: list[dict], trace_id: str) -> str:
    """실행 기록 펼침 제목. 첫 단계(invoke_agent)에 저장된 질문을 쓰고, 없으면 trace_id."""
    question = next((s.get("output_summary") for s in steps if s["span_type"] == "invoke_agent"), None)
    if not question or question == "에이전트 실행 시작":  # 이 변경 전에 저장된 기록
        return trace_id
    return question if len(question) <= 40 else question[:40] + "…"


def show_traces(role: str) -> None:
    st.subheader("실행 기록")
    query = urlencode({"session_id": st.session_state.session_id})
    try:
        items = panel_request("GET", f"/traces?{query}", role)["items"]
    except requests.RequestException as exc:
        st.error(f"실행 기록을 불러오지 못했습니다. {exc}")
        return

    if not items:
        st.caption("현재 세션에 저장된 실행 기록이 없습니다.")

    traces = {}
    for item in items:
        traces.setdefault(item["trace_id"], []).append(item)

    for trace_id, steps in reversed(list(traces.items())):
        steps = sorted(steps, key=lambda item: item["step"])
        with st.expander(f"{trace_title(steps, trace_id)} · {len(steps)}단계"):
            st.caption(trace_id)
            for step in steps:
                name = step.get("tool_name") or step["span_type"]
                st.text(f"{step['step']}. {name}")
                summary = step.get("output_summary")
                if summary and step["span_type"] != "invoke_agent":  # 질문은 제목에 표시함
                    st.text(summary)
                if decision := step.get("policy_decision"):
                    st.text(f"정책 판정: {decision}")
                if sql := step.get("sql_text"):
                    st.code(sql, language="sql")


st.set_page_config(page_title="Bank Ontology Layer", layout="wide")

if "session_id" not in st.session_state:
    st.session_state.session_id = str(uuid.uuid4())
if "messages" not in st.session_state:
    st.session_state.messages = []

with st.sidebar:
    st.header("설정")
    role = st.selectbox(
        "역할",
        list(ROLE_LABELS),
        format_func=ROLE_LABELS.__getitem__,
    )
    if st.button("세션 초기화"):
        st.session_state.session_id = str(uuid.uuid4())
        st.session_state.messages = []

    try:
        ok = requests.get(f"{API_URL}/health", timeout=3).ok
    except requests.RequestException:
        ok = False
    st.caption(f"Ontology Service: {'연결됨' if ok else '연결 안 됨'}")
    if role == "manager":
        show_approvals(role)

st.title("Bank Ontology Layer")

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(as_markdown(msg["content"]))
        if "agent_role" in msg:
            caption = f"역할: {ROLE_LABELS[msg['agent_role']]}"
            if "tools" in msg:
                tools = " → ".join(msg["tools"]) or "없음"
                caption += f" · 사용한 도구: {tools}"
            st.caption(caption)

show_traces(role)

if question := st.chat_input("은행 데이터에 대해 질문하세요"):
    st.session_state.messages.append({"role": "user", "content": question})
    reply = {"role": "assistant", "agent_role": role}
    with st.spinner("답변을 만드는 중입니다…"):
        try:
            result = run_agent(question, role, st.session_state.session_id)
            answer = result["answer"]
            reply["tools"] = [step["tool"] for step in result["steps"]]
            if not result["trace_saved"]:
                answer += "\n\n일부 실행 기록을 저장하지 못했습니다."
        except requests.RequestException:
            answer = "모델 호출에 실패했습니다. 잠시 후 다시 시도해 주세요."
        except ValueError:
            answer = "모델 응답을 처리하지 못했습니다. LLM 설정을 확인해 주세요."
    reply["content"] = answer
    st.session_state.messages.append(reply)
    st.rerun()
