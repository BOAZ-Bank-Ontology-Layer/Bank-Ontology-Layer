# Bank Ontology Layer

AI 에이전트를 위한 은행 데이터 온톨로지 레이어 — BOAZ 27기 미니 프로젝트
팀원: 염지인, 이수민, 임지영

LLM 에이전트가 DB에 직접 SQL을 쓰지 않고, 온톨로지 레이어가 제공하는 도구로만 데이터를 조회·수정하도록 만드는 프로젝트임. 비즈니스 용어·코드값·조인 경로는 `ontology/ontology.yaml`에 한 번만 정의하고, 역할별 마스킹과 액션 승인은 서비스 계층에서 처리함.

프로젝트 페이지: https://boaz-bank-ontology-layer.github.io/Bank-Ontology-Layer/

```
app (Streamlit) → agent (LLM 도구 호출) → service (Ontology Service, FastAPI) → db (PostgreSQL)
```

자세한 설계는 [`docs/design.md`](docs/design.md) 참고.

## 주요 기능

| 기능 | 내용 |
| --- | --- |
| 정의 기반 조회 | 에이전트는 객체·필터·링크·지표 이름만 고르고, SQL은 `ontology.yaml` 정의대로 서비스가 생성함 (코드값·날짜 형식·명의인 조건·취소 거래 제외 자동 적용) |
| 역할별 정책 | 마케팅 역할은 고객 이름(PII)이 `***`로 마스킹되고, 이름을 조건으로 한 검색도 403으로 차단됨 |
| 액션 승인 | 계좌 지급정지는 관리자만 요청 가능하고, 승인 대기 → 사이드바에서 승인 → 실행 순서로 처리됨 (중복·상태 충돌은 409) |
| 실행 기록 | 질문마다 도구 호출, 생성 SQL, 정책 판정(ALLOW/MASK/BLOCK)을 저장하고 화면에서 확인 |
| 기동 시 검증 | 정의 문법·참조 무결성, 실제 DB의 테이블·컬럼·타입과의 정합성을 검사하고 틀리면 기동 중단 |

## 결과

같은 질문 27개를 세 가지 방식으로 3회씩 실행해 정답률을 비교함 (`eval/`, 모델 gpt-6-luna).

| 조건 | LLM에게 주는 것 | SQL 작성 | 정답률 | 질문당 입력 토큰 | 질문당 소요 시간 |
| --- | --- | --- | --- | --- | --- |
| A | 테이블 구조 | LLM | 35% (28/81) | 343 | 1.6초 |
| B | 테이블 구조 + 정의 문서 | LLM | 100% (81/81) | 1,191 | 1.6초 |
| C | 온톨로지 도구 | Ontology Service | 100% (81/81) | 4,195 | 3.3초 |

A는 코드값·명의인·시스템 거래·금액 방향 함정이 있는 문항을 모두 틀림 (예: 활성 고객 165명 → 278명, 9월 순입금액 389,638,000원 → 0원). SQL 오류는 0건으로, 틀린 값이 오류 없이 나옴. B는 정의 문서를 읽은 LLM이 SQL을 직접 쓰는 방식이고, C는 정의대로 서비스가 SQL을 만들어 81회 모두 서비스 결과에 정답이 있었으며 역할별 정책·승인·실행 기록을 함께 제공함. 대신 C는 질문당 LLM 호출(2.1회)과 입력 토큰이 더 많음. 태그별 결과와 그래프는 [`eval/README.md`](eval/README.md) 참고.

---
## 발표 자료

| 자료 | 파일 |
| --- | --- |
| 발표자료 (PDF) | [bank-ontology-layer-slides.pdf](docs/presentation/bank-ontology-layer-slides.pdf) |
| 시연 영상 | [bank-ontology-layer-demo.mp4](docs/presentation/bank-ontology-layer-demo.mp4) |

## 실행 방법

사전 준비: [Docker Desktop](https://www.docker.com/products/docker-desktop/) 설치 후 실행

Windows (PowerShell)

```powershell
git clone https://github.com/Yumjiin/bank-ontology-layer.git
cd bank-ontology-layer
copy .env.example .env
docker compose up --build
```

macOS / Linux

```bash
git clone https://github.com/Yumjiin/bank-ontology-layer.git
cd bank-ontology-layer
cp .env.example .env
docker compose up --build
```

| 접속 | 주소 |
| --- | --- |
| 데모 화면 | http://localhost:8502 |
| API 문서 (Swagger) | http://localhost:8001/docs |

| 작업 | 명령 |
| --- | --- |
| 종료 | `docker compose down` |
| DB 데이터까지 초기화 | `docker compose down -v` |

LLM을 사용하는 기능(채팅, 평가)은 `.env`에 아래 두 값을 채워야 동작함. `.env`는 Git에 올라가지 않음.

```
LLM_MODEL=gpt-6-luna
LLM_API_KEY=sk-...
```

---

## 점검과 평가

`docker compose up` 실행 중인 상태에서 실행함.

| 작업 | 명령 | 비고 |
| --- | --- | --- |
| 서비스 테스트 | `docker compose run --rm service pytest` | 단위·API 테스트 |
| 정답 대조 | `DATABASE_URL=postgresql://bank:bank@localhost:5433/bank python eval/check_layer.py` | 평가 질문 27개를 이상적인 도구 호출로 실행해 정답과 비교 (로컬 Python 필요) |
| 시연 시나리오 점검 | `docker compose exec app python app/check_demo.py` | 시나리오 10개, LLM 없이 |
| 시연 시나리오 점검 (LLM) | `docker compose exec app python app/check_demo.py --llm` | 답변의 핵심 값·마스킹까지 확인 |
| A·B·C 평가 | `docker compose run --rm eval` | 조건별 3회, `--final`이면 `eval/results/`에 저장. 표·그래프는 `python eval/report.py <결과 파일>` |

시나리오 점검과 시연은 계좌 상태를 실제로 바꾸므로, 다시 하기 전에 `docker compose down -v`로 초기화함. 자세한 순서는 [`docs/demo-check.md`](docs/demo-check.md) 참고.

---

## 폴더 구조

| 경로 | 내용 | 담당 |
| --- | --- | --- |
| `ontology/ontology.yaml` | 객체·속성·링크·지표·액션·역할 정의 | 구조: 지인 / 내용: 지영 |
| `data/` | DB 스키마, 목데이터 생성·적재(seed) | 지영 |
| `service/` | Ontology Service (FastAPI) | 지인 |
| `agent/` | LLM 도구 정의, 에이전트 루프, 실행 기록 | 수민 |
| `app/` | Streamlit 데모 화면 | 수민 |
| `eval/` | 평가 질문셋, A/B/C 비교 평가 | 지영 |
| `docs/` | 설계서, API 계약, 응답 예시, 시연 점검 가이드, 작업 목록 | 공통 |

---

## 팀

| 이름 | 파트 |
| --- | --- |
| 지인 | 시스템 (온톨로지 구조, Ontology Service, Docker, 통합) |
| 지영 | 데이터·온톨로지 정의·평가 |
| 수민 | 에이전트·데모·시연 |

---

## 협업 규칙

### 브랜치

| 브랜치 | 용도 |
| --- | --- |
| `main` | 항상 `docker compose up`으로 실행 가능한 상태 유지, 직접 push 금지 |
| `feat/<파트>-<기능>` | 기능 개발 후 PR로 병합 (예: `feat/data-seed`, `feat/agent-tools`) |

작업 순서

```bash
git checkout main
git pull
git checkout -b feat/data-seed
# 작업 후
git add .
git commit -m "feat: 목데이터 seed 적재 추가"
git push -u origin feat/data-seed
# GitHub에서 PR 생성 → 리뷰 후 병합
```

### 커밋 메시지

| 타입 | 용도 |
| --- | --- |
| feat | 새 기능 |
| fix | 버그 수정 |
| refactor | 동작 유지, 구조 개선 |
| style | 줄 맞춤·공백 등 동작과 무관한 수정 |
| docs | README 등 문서 |
| test | 테스트 추가·수정 |
| chore | 빌드 설정, 라이브러리 추가, 폴더 정리 |