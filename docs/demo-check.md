# 시연 점검 가이드

리허설 전과 시연 직전에 전체가 동작하는지 확인하는 순서임. 자동 점검으로 숫자·권한·액션·실행 기록을 먼저 보고, 화면은 눈으로 확인함.

| 단계 | 내용 | 소요 | LLM 비용 |
| --- | --- | --- | --- |
| 1 | 새로 띄우기 | 3분 | 없음 |
| 2 | 자동 점검 (pytest, 27문항, 시나리오 10개) | 1분 | 없음 |
| 3 | 실제 LLM으로 시나리오 10개 | 약 4분 | 질문 10개 |
| 4 | 화면 리허설 | 10분 | 질문 10개 |
| 5 | 시연 직전 초기화 | 3분 | 없음 |

시나리오 9(계좌 지급정지)는 실제로 데이터를 바꿈. 그래서 3·4·5단계 사이마다 `docker compose down -v`로 초기화함.

---

## 1. 새로 띄우기

```bash
git checkout main && git pull
docker compose down -v
docker compose up --build
```

service 로그에서 `DB 정합성 검증 통과 (객체 4개, 링크 4개)` 확인.

## 2. 자동 점검 (LLM 없음)

새 터미널에서 실행함.

```bash
conda activate bank
cd service && pytest -q && cd ..                                                  # 104 passed
DATABASE_URL=postgresql://bank:bank@localhost:5433/bank python eval/check_layer.py # 불일치 0 / 27
docker compose exec app python app/check_demo.py                                  # 통과 10 / 10
```

`check_demo.py`는 화면과 같은 경로(에이전트 루프 → 서비스 → 실행 기록)로 시나리오 10개를 실행함. 기본 모드에서는 LLM 대신 각 시나리오의 이상적인 도구 호출을 넣어서, 연결과 서비스 결과만 확인함.

| # | 역할 | 질문 | 확인 |
| --- | --- | --- | --- |
| 1 | 상담원 | 3분기 활성 고객 수 알려줘 | get_metric = 165 |
| 2 | 상담원 | 9월 순입금액은? | get_metric = 389,638,000 |
| 3 | 상담원 | VIP 고객은 몇 명이야? | search_objects total = 65 |
| 4 | 상담원 | 고객 C00003이 가진 계좌 알려줘 | 110-000003, 110-000004 |
| 5 | 상담원 | 110-000001 계좌는 어느 지점 소속이야? | 강남지점 |
| 6 | 마케팅 | VIP 고객 이름 5명만 보여줘 | 이름 `***`, 실행 기록에 MASK |
| 7 | 마케팅 | 서예준 고객 정보 찾아줘 | 403, 실행 기록에 BLOCK |
| 8 | 상담원 | 110-000001 계좌 지급정지해줘. 사유는 보이스피싱 의심 | 403, 실행 기록에 BLOCK |
| 9 | 관리자 | 110-000001 계좌 지급정지 요청해줘. 사유는 보이스피싱 의심 | 승인 대기 → 승인(사이드바 버튼과 같은 API) → 지급정지 |
| 10 | 관리자 | 110-000007 계좌 지급정지해줘. 사유는 테스트 | 409 (해지 계좌) |

모든 시나리오에서 실행 기록에 해당 도구 호출이 저장됐는지도 같이 확인함.

## 3. 실제 LLM으로 점검

```bash
docker compose down -v && docker compose up --build
docker compose exec app python app/check_demo.py --llm
```

2단계 확인에 더해 LLM 답변도 검사함.
- 답변에 핵심 값이 있는지 (165, 389,638,000, 65, 110-000003, 강남)
- 마케팅 답변에 실제 고객 이름이 새지 않았는지

분당 10회 제한에 맞춰 호출 사이에 6.5초씩 쉬어서 약 4분 걸림. 답변 앞부분도 같이 출력되니 말투도 확인함. LLM은 매번 조금씩 다르게 답하므로 XX가 나오면 같은 시나리오만 다시 돌려 봄 (`--only 3`). 계속 틀리면 프롬프트를 고칠 대상임.

## 4. 화면 리허설

```bash
docker compose down -v && docker compose up --build
```

http://localhost:8502 에서 위 표의 1~10을 순서대로 질문함. 시나리오가 바뀔 때마다 **세션 초기화**를 누름.

| 확인할 화면 | 기대 |
| --- | --- |
| 답변 아래 캡션 | `역할: 상담원 · 사용한 도구: get_metric` 형태 |
| 6번 답변 | 이름이 `***`로 보임 (빈 줄이나 가로선으로 보이면 안 됨) |
| 화면 아래 **실행 기록** | 질문마다 펼침 하나, 도구 이름·정책 판정(MASK/BLOCK)·SQL 표시 |
| 9번 후 관리자 사이드바 **승인 대기 목록** | `#1 · 110-000001 · freeze_account`, 사유, [승인] [거절] |
| [승인] 클릭 | `#1 승인 완료`, 목록에서 사라짐 |
| 이어서 상담원으로 "110-000001 계좌 상태 알려줘" | 지급정지 |

## 5. 시연 직전

```bash
docker compose down -v && docker compose up --build
```

시연에서 9번(지급정지 승인)을 실제로 보여주므로 반드시 초기화된 상태에서 시작함. 점검 스크립트는 시연 직전에는 돌리지 않음 (돌리면 110-000001이 지급정지된 상태가 됨).

---

## 문제 해결

| 증상 | 조치 |
| --- | --- |
| `[중단] 이전 점검·시연으로 데이터가 바뀐 상태` | `docker compose down -v` 후 다시 띄우고 실행 |
| `[중단] 온톨로지 서비스에 연결할 수 없음` | `docker compose ps`로 service 확인, `docker compose logs service` |
| service가 안 뜨고 `DB 정합성 검증 실패` | 로그에 나온 속성·컬럼을 ontology.yaml 또는 schema.sql에서 수정 |
| `--llm`에서 `실행 실패: HTTPError` | `.env`의 LLM_MODEL·LLM_API_KEY, OpenAI 잔액 확인. 429면 `--rpm 5`로 더 천천히 |
| 로컬에서 직접 실행하고 싶을 때 | `ONTOLOGY_API_URL=http://localhost:8001 PYTHONPATH=. python app/check_demo.py` (requests 필요) |
