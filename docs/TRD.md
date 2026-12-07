# 어디갈래 AI 파트 TRD

| 항목 | 내용 |
|---|---|
| 버전 | v0.2 (초안) |
| 작성일 | 2026-11-26 |
| 범위 | AI 서버: `POST /v1/courses`, 장소 정보 보강 배치, 기록·평가 |
| 기준 | Spring 추천 구현 `JKYMHS/JKYMHS-Backend` `develop` (운영 배포 2026-11-18). 계약 원본은 `domain/recommendation/client/ai/AiCourseRequest.java`, `AiCourseResponse.java` |
| 함께 볼 문서 | [`PRD.md`](PRD.md), [`DB.md`](DB.md), [`TASKS.md`](TASKS.md) |

> 표기: **[확정]** 결정됨 · **[미결]** 결정 대기 · **[제안]** 구현 전 확인 · **[건의]** Spring에 요청할 사항
>
> 계약이 이 문서와 Spring 코드에서 다르면 **Spring 코드가 기준**입니다. 계약을 바꾸려면 Spring 담당과 먼저 합의합니다.

---

## 1. 아키텍처

### 1.1 전체 구조

```
                 115 컨테이너 (Spring·MySQL·Redis)                              AI 서버 전용 컨테이너
┌──────┐ HTTPS ┌──────────────────────────────────────────────┐  내부망      ┌───────────────────────────┐
│  FE  │──────▶│ Spring Boot 4.1.1 (Java 21)                    │─────────────▶│ AI 서버 (FastAPI)           │
│      │◀ poll─│ 접수·횟수 → 후보 → [AI 호출] → 검증·재요청       │  POST        │ POST /v1/courses           │
└──────┘       │ → 기본 코스 → 시각·경로·식사 → Redis 결과 24h    │  /v1/courses │ 보강 정보 조회 → Claude      │
               │ 추천 실행기 4–8, 대기열 50, 작업 제한 25초        │  Bearer      │ → 자체 점검·보정 → 응답       │
               └───────────────┬──────────────────────────────┘              │ 배치: 설명문·태그·임베딩       │
                               │                                              └──────┬──────────────┬─────┘
                               ▼                                                     │              ▼
            ┌───────────── MySQL 8 (jkymhs, ai) · Redis ──────────────┐◀──────────────┘       Claude API
            │ jkymhs: Spring 소유. AI는 콘텐츠 view만 읽음 (DB.md)        │   ai 스키마 읽기·쓰기 (Sonnet 5.5)
            └──────────────────────────────────────────────────────┘
```

### 1.2 담당 [확정]

| 구성 요소 | 하는 일 | 하지 않는 일 |
|---|---|---|
| Spring | 요청 접수, 횟수, 진행 상태, 후보 고르기, AI 호출, 검증과 1회 재요청, 기본 추천 코스, 시각·경로·식사 칸, 결과 보관(Redis), 일정 저장 | 코스 구성 |
| AI 서버 | 코스 구성(`POST /v1/courses`), 응답 전 자체 점검·보정, 장소 정보 보강 배치, 호출 기록 | 후보 고르기, 최종 검증, 기본 코스, 경로, 결과 보관, 사용자 데이터 조회 |

### 1.3 기술 스택

| 구분 | 선택 | 상태 |
|---|---|---|
| 언어·서버 | Python 3.12, FastAPI, Uvicorn, `asyncio` | [확정] |
| 오케스트레이션 | 프레임워크 없음(LangGraph·LangChain 쓰지 않음). 일반 async 코드 | [확정] |
| LLM SDK | 공식 `anthropic` Python SDK 1.x의 `AsyncAnthropic` | [확정 2026-12-01] |
| LLM | 코스 구성: Claude Sonnet 5.5(`claude-sonnet-5-5`), effort `medium`. 장소 설명문 배치: 같은 모델·effort. 모델 ID와 effort는 설정값 | [확정 2026-12-01] Gemini에서 변경 |
| 임베딩 | **KURE-v1**(`nlpai-lab/KURE-v1`, MIT, BGE-M3를 한국어로 추가 학습, 5.68억 파라미터, 1024차원)을 115 서버에서 직접 실행. API 비용 없음, 데이터가 외부로 나가지 않음. Anthropic은 임베딩 모델을 제공하지 않음. 메모리 약 2.2GB(fp32), 경량화(int8 ONNX)하면 약 0.6–1GB(추정, 실측 필요). 서버 메모리가 부족하면 장소 임베딩은 개발 PC에서 만들어 넣고 서버는 요청마다 조건 문장만 임베딩 | 모델 [확정 2026-12-01]. 5단계를 할지는 결정 3 |
| DB | SQLAlchemy 2.x(async) + `asyncmy`, 마이그레이션 Alembic(`ai` 스키마만) | [제안] |
| 배포 | Docker Compose, Spring·MySQL과 분리한 전용 컨테이너. Spring이 내부망 IP로 호출 | [확정 2026-12-04] |

---

## 2. DB

DB 설계의 기준은 [`DB.md`](DB.md)입니다. 요약:

| 항목 | 규칙 |
|---|---|
| `jkymhs`(Spring) | AI는 쓰지 않습니다. 배치는 콘텐츠 view(`ai_content_source`)만 읽습니다 [건의]. view가 생기기 전에는 콘텐츠 테이블 SELECT 권한으로 대신합니다 |
| 사용자 데이터 | 요청 본문으로만 받습니다. 사용자 테이블은 읽지 않습니다 |
| `ai` 스키마 | `place_profiles`, `place_embeddings`, `course_outputs`, `ai_call_logs`, `ai_call_daily_stats`, `batch_watermarks`, `batch_runs` |

---

## 3. 계약: `POST /v1/courses`

### 3.1 공통

| 항목 | 값 | 출처 |
|---|---|---|
| 주소 | `{AI_BASE_URL}/v1/courses` (예: `http://<AI 서버 내부 IP>:8000`) | `HttpAiCourseClient` |
| 인증 | `Authorization: Bearer {AI_API_KEY}`. 키가 다르면 401 | `HttpAiCourseClient` |
| 형식 | `application/json` 요청·응답. 시각 `"HH:mm"`, 날짜 `"YYYY-MM-DD"` | `AiCourseRequest` |
| Spring 대기 한도 | 20초(`ai.timeout`). 넘으면 기본 추천 코스 | `application.yml` |
| Spring 작업 전체 한도 | 25초(`recommendation.deadline`). 넘으면 재요청과 외부 경로 조회를 건너뜀 | `application.yml` |
| 재요청 | 검증 위반이 있으면 `violations`를 채워 1회 다시 호출 | `RecommendationWorker` |
| 오류 응답 | 4xx·5xx·형식 오류는 모두 Spring이 기본 추천 코스로 대신함. 사용자는 실패 화면을 보지 않음 | `HttpAiCourseClient` |

### 3.2 요청

```json
{
  "requestId": 123,
  "conditions": {
    "startDate": "2026-12-20", "endDate": "2026-12-21", "startTime": "10:00",
    "companion": "kids",              // alone·couple·friends·kids·parents
    "childAgeGroup": "ELEMENTARY",    // INFANT·ELEMENTARY·TEEN 또는 null
    "pace": "relaxed",                // relaxed·packed
    "indoor": false,
    "timeOfDay": "morning",           // early·morning·afternoon. 둘째 날부터의 시작 시간대
    "origin": {"lat": 37.5701, "lng": 126.9832}   // 첫날 출발지
  },
  "profile": { "topCategories": [ {"lcls2": "VE01", "score": 0.82} ] },   // 최대 5개. 신호 없으면 빈 배열
  "candidates": [
    { "contentId": 126508, "name": "국립민속박물관", "lat": 37.5817, "lng": 126.9791,
      "category": "박물관", "io": "INDOOR",
      "openTime": "09:00", "closeTime": "18:00", "lastEntryTime": "17:00",
      "restDays": ["MON"],            // 빈 배열 = 쉬는 날 없음, null = 모름
      "eventStartDate": null, "eventEndDate": null,   // 축제일 때만
      "required": false }
  ],
  "rules": {
    "courses": 3,
    "placesPerDay": {"min": 1, "max": 2},   // 여유 2–3·알참 4–5, 아이 동반이면 하나씩 줄임
    "lunch": "11:30-13:30", "dinner": "17:30-19:30",
    "noPlaceAfter": "20:00"           // 아이 동반일 때만, 아니면 null
  },
  "violations": []                    // 재요청일 때만 채워짐 (한국어 문장)
}
```

- `candidates`는 Spring 점수 높은 순 최대 40곳 + 꼭 포함 장소입니다. 축제는 `openTime`·`closeTime`에 행사 시작·종료 시각이 들어옵니다.
- `origin`은 거리 계산에만 씁니다. LLM 프롬프트에 넣지 않고, 저장하거나 로그에 남기지 않습니다.

### 3.3 응답

```json
{
  "courses": [
    { "title": "인기 명소 코스",
      "summary": "아이와 함께 실내 전시 중심으로 둘러보는 코스",
      "days": [
        { "dayNumber": 1,
          "items": [ {"contentId": 126508, "stayMinutes": 90, "reason": "아이와 체험하기 좋은 실내 전시"} ] }
      ] }
  ]
}
```
- `stayMinutes`가 비었거나 이상하면 Spring이 90분으로 바꿉니다.
- 식사 칸, 시각, 이동은 응답에 넣지 않습니다. Spring이 붙입니다.

### 3.4 Spring 검증 규칙 (`CourseValidator`)

AI 서버의 자체 점검(5.4)은 이 규칙을 그대로 따릅니다.

| # | 규칙 | 위반 문장 예 |
|---|---|---|
| 1 | 코스 수 = `rules.courses` | "코스는 3개가 필요합니다." |
| 2 | 각 코스에 `days`가 있고 `dayNumber` 1–N이 하루씩 | "코스 1: dayNumber는 1~2이 한 번씩 있어야 합니다." |
| 3 | 하루 장소 수가 `placesPerDay` 범위 | "코스 2: 2일차 장소는 2~3곳이어야 합니다 (4곳)." |
| 4 | 후보에 있는 장소만 | "코스 1: 후보에 없는 장소입니다: 999" |
| 5 | 한 코스 안에서 중복 없음 | "코스 1: 같은 장소가 두 번 들어갔습니다: 126508" |
| 6 | 꼭 포함 장소가 모든 코스에 | "코스 3: 꼭 포함할 장소가 빠졌습니다: 264337" |
| 7 | 축제는 기간 안의 날에만 | "코스 1: 축제 2830는 2026-12-21에 열리지 않습니다." |
| 8 | 쉬는 요일에 넣지 않음 | "코스 2: 126508는 2026-12-21(MONDAY)에 쉽니다." |
| 9 | 아이 동반이면 20:00 전에 끝남 | "코스 1: 아이와 가는 일정은 20:00 전에 끝나야 합니다: …" |
| 10 | 방문 시각이 영업시간 안. 시각은 Spring 경로 추정(`RouteService.estimate`)으로 계산 | "코스 1: 126508 방문 시각 17:40~19:10이 영업시간 09:00~18:00 밖입니다." |

꼭 포함 장소는 7·8·10번 검사에서 빠집니다.

### 3.5 계약 건의 [건의]

| # | 건의 | 이유 |
|---|---|---|
| 1 | `conditions.accessibleOnly` 추가 | 이동 편의 토글이 지금 추천에 쓰이지 않음 |
| 2 | `reason` 최대 40자 명시 | 응답 크기·지연 감소 |
| 3 | 코스 1–3개 응답 허용 (규칙 1 완화) | 일부 코스만 실패해도 전체가 기본 코스로 바뀌지 않게 |
| 4 | 시각 계산 방식 공유: `RouteService.estimate`의 식, 첫날 출발·둘째 날 시작 시각, 식사 칸이 시간표에 들어가는 방식 | AI 자체 점검이 Spring과 같은 시각을 계산해야 규칙 10을 미리 지킬 수 있음 |
| 5 | (결정 3) `profile.recentContentIds` | 임베딩 기반 개인화 |
| 6 | (나중에) `POST /v1/candidates/rank` | 인기 점수가 0인 동안 후보 풀 재정렬 |
| 8 | `candidates[]`에 분류 코드 `lcls2` 추가 | 취향 상위 분류(`topCategories`)는 `lcls2` 코드인데 후보에는 소분류 이름(`category`)만 있어, 코스 3(덜 알려진·취향 위주)에 취향을 반영할 수 없음 (T3-5에서 발견) |
| 7 | 후보 수가 `placesPerDay.min × 일수`보다 적으면 `min`을 낮춰 보내기 | Spring은 후보가 "일수 × 2곳" 이상이면 AI를 부름. 예: 당일·알찬 페이스(`packed`, 하루 4–5곳)에 후보 3곳이면 AI 코스도 기본 코스도 규칙 3을 지킬 수 없음 (T1-4에서 발견) |

**계약 해석 확인 사항** (T1-2에서 정함, T0-3에서 Spring 담당과 확인)
- `restDays`는 `MON`–`SUN` 일곱 값만 받습니다(Spring `RecommendationWorker`가 요일 이름 앞 3글자를 보냄).
- 응답의 `title`, `summary`, `reason`은 AI가 항상 채웁니다(Spring은 null을 허용).
- 요청의 nullable 필드는 키가 빠져도 null로 읽습니다(Jackson과 같음).
- enum 값(`companion`, `pace`, `timeOfDay`, `io`, `childAgeGroup`)은 정해진 값만 받습니다. 모르는 값이 오면 422가 되어 기본 추천 코스로 바뀌므로, Spring이 값을 추가하기 전에 알려 달라고 요청합니다.

---

## 4. AI 서버의 다른 API

| API | 용도 |
|---|---|
| `GET /health` | 프로세스 상태와 설정 확인(`llm_configured`, `api_key_configured`). `AI_DB_USER`가 있으면 DB 연결(`db`)도 확인합니다. 인증 없음. `HEALTH_ALLOWED_HOSTS`에 없는 주소에는 모든 메서드에 404. 하나라도 실패하면 본문 `status`가 `degraded`이고 HTTP는 200 |

---

## 5. 코스 구성 파이프라인

### 5.1 흐름

```python
async def compose_courses(req: AiCourseRequest) -> AiCourseResponse:
    deadline = now() + 18s                                    # Spring 대기 한도 20초보다 먼저 응답
    places = await enrich(req.candidates)                     # ai.place_profiles를 contentId로 조회
    themes = ["popular", "relaxed", "hidden"]                 # 코스 1·2·3의 성격 (PRD 3.4)
    drafts = await gather_with_deadline(                      # 코스 3개를 동시에 생성
        [compose_one(req, places, t) for t in themes], timeout=12s)
    drafts = await retry_missing(drafts, req, places, deadline)   # 실패한 코스만, 시간이 남으면 1회
    if any(d is None for d in drafts):
        raise ComposeFailed                                   # 503 → Spring이 기본 코스
    courses = [repair(d, req) for d in drafts]                # 자체 점검·보정 (5.4)
    courses = diversify(courses, req)                         # 코스 사이 겹침 줄이기 (5.5)
    courses = sanitize_reasons(courses, places)               # 추천 이유 검사 (5.6)
    record_output(req, courses)                               # ai.course_outputs, ai_call_logs
    return AiCourseResponse(courses=courses)
```

### 5.2 보강 정보 (`enrich`)
- `ai.place_categories`(분류 코드)와 `ai.place_profiles`(설명, 체류 시간)를 `contentId` 목록으로 한 번에 조회합니다(최대 41건, 상한 0.5초). 읽지 못하면 보강 정보 없이 코스를 짭니다.
- 설명이 있는 장소의 추천 이유는 설명에 있는 사실로, 없는 장소는 이름·분류·실내 여부와 여행 조건만으로 씁니다.
- `profile.topCategories`(점수가 양수인 것)에 드는 분류의 장소에 `취향 = Y`를 표시합니다.

### 5.3 LLM 호출 (`compose_one`)

| 항목 | 값 |
|---|---|
| 모델 | 설정값 `LLM_COMPOSE_MODEL` (기본 `claude-sonnet-5-5`) |
| effort | `COMPOSE_EFFORT`=`medium` (`output_config.effort`) |
| thinking | `COMPOSE_THINKING`=`between_tools`(기본, 사실상 끔. effort `high` 이하에서만). 2026-12-04 측정: `adaptive`는 3–4일 코스가 12초를 넘겨 모두 실패, effort `low`로 낮춰도 실패, `between_tools`+`medium`은 8건 모두 성공(최대 7.2초). Sonnet 5.5는 `{"type": "disabled"}`가 400 |
| 금지 | 샘플링 인자(`temperature` 등), assistant prefill, forced `tool_choice`(모두 Sonnet 5.5에서 400) |
| 거절 | `stop_reason == "refusal"`이면 INVALID. `LLM_REFUSAL_FALLBACK`이면 서버 쪽 fallback(`fallbacks: "default"`)으로 다른 모델이 이어받음. fallback이 응답 시간을 늘리는지 측정 |
| 캐싱 | 고정 시스템 프롬프트에 `cache_control`. `usage.cache_read_input_tokens`로 적중 확인. Sonnet 5.5의 최소 캐시 길이보다 짧으면 캐시되지 않음 |
| 구조화 출력 | `messages.parse()`(또는 `output_config.format`)로 코스 1개 Pydantic 모델을 검증 |
| `max_tokens` | 8,000. thinking 토큰이 포함되므로 작게 잡으면 잘림. 실측 후 조정 |
| 타임아웃 | 호출당 12초. 동시 호출 제한(세마포어) 대기 시간을 포함합니다 |
| 동시 호출 | 요청당 3개. 세마포어는 프로세스(uvicorn 워커)마다 `LLM_CONCURRENCY`=12개, 워커 2개 합쳐 24개(Spring 실행기 8 × 3) |
| SDK 자동 동작 | `max_retries=0`으로 SDK 자동 재시도를 끕니다(18초 한도를 지키기 위해). 재시도 여부는 파이프라인이 정합니다 |
| 프롬프트 | 고정 부분(역할, 규칙, 출력 형식, 예시)을 앞에, 바뀌는 부분(조건, 후보, 위반 목록)을 뒤에. 암묵적 캐싱 대상 |
| 재요청 | `violations`가 있으면 "직전 응답이 어긴 규칙" 절로 넣음 |

**후보 입력 형식** (토큰을 줄이기 위해 한 줄씩)
```
id|이름|분류|실내외|영업|방문가능일|필수|출발지순위|묶음|취향|체류|설명
126508|국립민속박물관|박물관|실내|09:00-18:00(입장 17:00까지)|1,3|N|3|A1|Y|40-70|맷돌 돌리기 체험을 할 수 있다.
```
- 쉬는 요일과 축제 기간은 **방문할 수 있는 일차**로, 좌표는 **출발지에서 가까운 순위와 묶음 기호**(글자 = 지역, 숫자까지 같으면 2km 안)로 미리 계산해 넣습니다. LLM이 날짜와 거리를 계산하지 않게 합니다.
- 사용자 ID, 출발지 좌표는 넣지 않습니다.

**코스 1개 출력 스키마**
```json
{"title": "string", "summary": "string",
 "days": [{"dayNumber": 1, "items": [{"contentId": 0, "stayMinutes": 0, "reason": "string"}]}]}
```

### 5.4 자체 점검과 보정 (`repair`)

3.4의 규칙 1–10을 `app/rules/course_rules.py`로 검사합니다. 규칙 10의 시각 계산(`CourseTimeline`)과 이동 추정(`RouteService.estimate`)은 Spring `develop` 코드를 그대로 옮긴 것입니다(T3-2). Spring이 이 식이나 시각 상수를 바꾸면 따라 고칩니다(3.5 건의 4는 변경 시 알려 달라는 요청으로 바뀜).

구현은 `app/compose/repair.py`, 한 코스 검사는 `app/rules`의 `check_course`·`CourseChecker`(`validate`와 같은 판정·문장)입니다.

| 순서 | 위반 | 보정 |
|---|---|---|
| 1 | 일차 구성(규칙 2) | 일차 1–N이 하루씩 있게 맞춤. 이 단계 뒤에 숨어 있던 위반이 드러날 수 있음 |
| 2 | 후보에 없는 장소, 중복 | 제거 |
| 3 | 꼭 포함 누락 | 모든 일차 중 위반이 가장 적고, 그다음 이동이 가장 적게 느는 위치에 삽입. 넣어서 위반이 늘면 넣지 않음(Spring 재요청에 맡김) |
| 4 | 쉬는 요일, 축제 기간 밖 | 다른 날로 이동 → 비슷한 후보로 교체 → 둘 다 안 되면 **제거**(꼭 포함 장소는 제거하지 않고, 제거로 위반이 늘면 하지 않음) [확정 2026-12-01] |
| 5 | 하루 장소 수 초과 | 꼭 포함이 아닌 장소 중 점수가 낮은 것을 다른 날로 이동하거나 제거 |
| 6 | 하루 장소 수 부족 | 가까운 미사용 후보 추가, 또는 다른 날의 여유 장소를 옮겨 옴(둘 중 나은 쪽) |
| 7 | 영업시간 밖 | 체류 시간 단축(하한 `REPAIR_MIN_STAY_MIN`, 원래 하한보다 짧은 체류는 늘리지 않음) → 같은 날 순서 교체 → 교체 |
| 8 | 아이 동반 20시 초과 | 체류 시간 단축 또는 마지막 장소 제거 |

- 각 단계는 위반 수가 줄거나 같을 때만 채택합니다. 꼭 포함 장소는 어떤 단계에서도 지우지 않습니다.
- 시간 상한 `REPAIR_BUDGET_MS`(150ms)를 넘으면 그때까지 가장 좋은 결과를 돌려줍니다.
- 보정해도 위반이 남으면 그대로 돌려줍니다. Spring이 위반 목록으로 재요청합니다.
- 측정(합성 요청 2000건·코스 6000개, Spring 실제 하루 장소 수 범위): 첫 검증 통과율 코스별 6.2%→92.9%, 응답별 0.2%→83.5%. 4일·하루 4–5곳·후보 41곳에서 코스 하나 p95 15.6ms.

### 5.5 코스 사이 겹침 (`diversify`)
겹침 = 두 코스에서 꼭 포함 장소를 뺀 장소 중 겹친 수 ÷ 둘 중 장소가 적은 쪽의 수. `COURSE_OVERLAP_MAX`(0.5)를 넘으면, 뒤 코스의 겹친 장소를 그 코스의 성격(`config/course_themes.json`)에 맞고 다른 코스에서 덜 쓰인 후보로 바꿉니다. 교체할 때마다 그 코스만 다시 검사해 위반이 늘면 되돌립니다. 겹침 한도 50%는 [확정 2026-12-01]입니다(PRD 3.4). 후보가 부족해 바꿀 장소가 없으면 그대로 둡니다.

### 5.6 추천 이유 검사 (`sanitize_reasons`)
- 추천 이유가 비었거나 `REASON_MAX_CHARS`(40자)를 넘거나 금지 표현(`config/reason_rules.json`: 가격·금액, 할인, 무료·공짜, 주차, 예약, 영업시간·시각, 휴관, 최상급 표현 등)이 있으면 그 장소만 기본 문장("{분류} · {동행}에게 추천")으로 바꿉니다.
- 코스 제목은 `TITLE_MAX_CHARS`(20자), 요약은 `SUMMARY_MAX_CHARS`(60자)로 같은 검사를 합니다. Spring은 지금 요약(`summary`)을 쓰지 않습니다(`PlannedCourse`에 제목과 일차만 남김).
- 바꾼 수는 로그(`courses composed`의 `reasons_replaced`)에 남깁니다.

### 5.7 시간 예산

| 단계 | 목표 | 상한 |
|---|---|---|
| 요청 검증·보강 조회 | 0.1초 | 0.5초 |
| LLM 3개 동시 호출 | 4–7초 | 12초 |
| 실패 코스 재생성(필요할 때만) | – | 남은 시간 안에서 |
| 자체 점검·보정·겹침·이유 | 0.1초 | 0.5초 |
| **합계** | **약 5–8초** | **18초** |

Spring 쪽에서는 첫 호출과 재요청을 합쳐 25초 안에 들어와야 하므로, 첫 호출이 10초 안에 끝나야 재요청 여유가 생깁니다.

### 5.8 프롬프트 관리
- 프롬프트는 `prompts/` 폴더에 버전을 붙인 파일로 둡니다(예: `compose.v1.txt`).
- 쓰는 버전은 설정값(`PROMPT_COMPOSE_VERSION`)으로 고르고 `ai_call_logs.prompt_version`에 남깁니다.
- 바꾸면 회귀 평가(9장)를 돌리고, 통과율과 응답 시간이 나빠지지 않을 때만 배포합니다.

---

## 6. 오류 처리

| 상황 | AI 서버 응답 | Spring 처리 |
|---|---|---|
| 인증 키 없음·불일치 | 401 `{"code": "UNAUTHORIZED"}`. 서버에 `AI_API_KEY`가 없으면 인증이 필요한 요청(`/v1/*`)은 모두 401. 본문을 읽기 전에 인증을 먼저 확인 | 기본 추천 코스 |
| 요청 형식 오류 | 422 `{"code": "INVALID_REQUEST"}` | 기본 추천 코스 |
| 후보가 없음 | 422 `{"code": "NO_CANDIDATES"}` | 기본 추천 코스 (Spring이 먼저 걸러서 정상 흐름에서는 없음) |
| LLM 시간 초과·오류·한도 초과(429·529)·거절로 코스를 다 못 만듦 | 503 `{"code": "LLM_UNAVAILABLE"}` | 기본 추천 코스 |
| 18초 초과 | 503 `{"code": "DEADLINE"}` | 기본 추천 코스 |
| 그 밖의 오류 | 500 `{"code": "INTERNAL"}` | 기본 추천 코스 |
| 없는 경로·허용하지 않는 메서드 | 404 `NOT_FOUND`·405 `METHOD_NOT_ALLOWED`, 같은 `{code, message}` 형식 | – |

`ANTHROPIC_API_KEY`가 없으면 LLM 없이 가까운 순으로 코스를 만듭니다(로컬 개발·연동 확인용).

오류 본문에 내부 정보를 넣지 않습니다. 모든 요청의 `requestId`를 로그로 남깁니다.

---

## 7. 장소 정보 보강 배치

### 7.1 흐름

`python -m app.batch.profiles [--region 종로구] [--limit N] [--dry-run | --categories-only]`

1. 콘텐츠 테이블에서 관광지·축제를 읽고 `lcls2`를 `place_categories`에 복사합니다(소개글이 없는 장소도 포함).
2. **소개글(`overview`)이 있고 삭제되지 않은 장소만** 설명을 만듭니다. 소개글이 없으면 지어낼 위험만 있어 만들지 않습니다.
3. 원문과 프롬프트 버전의 해시(`source_hash`)가 같으면 다시 만들지 않습니다. 3만 행 규모라 시각 워터마크로 좁히지 않습니다. 모델이나 출력 형식을 바꿀 때도 프롬프트 버전을 올려야 다시 만들어집니다. 삭제되었거나 소개글이 없어진 장소의 설명은 지웁니다.
4. Claude Message Batches API(50% 할인)로 500곳씩 만들고, 묶음마다 `place_profiles`와 `ai_call_logs`에 저장합니다.
5. `batch_runs`에 실행 기록을 남깁니다. 실패한 장소는 다음 실행에서 다시 처리합니다. 실행 중인 배치가 있으면 새로 시작하지 않습니다. 묶음 하나가 실패해도 다음 묶음으로 넘어가고, 연속 2개가 실패하면 멈춥니다. 기다리는 중에 멈추면 그 묶음을 취소합니다(이미 처리된 만큼은 과금되고, 다음 실행에서 다시 보냄).

### 7.2 설명문
- 소개글에 있는 사실만 담은 200자 안팎의 글, 태그(DB.md 3.1), 짧게·보통 머무는 시간.
- 가격·영업시간·예약·주차처럼 바뀌는 정보와 "최고의" 같은 평가는 넣지 않습니다.
- 원문은 프롬프트의 데이터 영역(`<source>` … `</source>`)에만 넣고, 그 안의 지시는 따르지 않게 합니다.
- 2026-12-04 시험 5곳: 모두 성공(1분), 지어낸 내용과 지시문 주입 없음.

### 7.3 운영

| 항목 | 규칙 |
|---|---|
| 실행 시각 | 새벽 3–5시 |
| 처리량 | 처음 1회는 대상 지역 전체(종로구로 PoC), 이후 변경분만 |
| 재시도 | 실패한 콘텐츠만 다음 실행에서 |
| 측정 | 생성 성공률, 개요 없는 장소 비율, 태그 분포 |

---

## 8. 보안과 개인정보

| 항목 | 규칙 |
|---|---|
| 서버 간 인증 | `Authorization: Bearer {AI_API_KEY}`. 외부 접근 차단은 배포에서 보장합니다: 포트 8000을 내부망 주소(`AI_BIND_ADDR`)에만 엽니다. 앱은 `/health`에만 주소 제한을 둡니다 |
| API 문서 | `/docs`·`/redoc`·`/openapi.json`은 `DOCS_ENABLED=false`(기본)에서 꺼짐. 로컬 개발에서만 켬 |
| DB 권한 | `ai` 스키마 전체, `jkymhs`는 콘텐츠 view(또는 콘텐츠 테이블) SELECT만 (DB.md 6) |
| LLM 계정 | Anthropic API 조직 계정의 키로만 호출. 키는 환경 변수 |
| LLM에 보내지 않는 것 | 사용자 식별 정보, 출발지 좌표 |
| 출발지 좌표 | 메모리에서 거리 계산에만 씀. 저장·로그 금지 |
| 기록 | 프롬프트·응답 원문은 저장하지 않음. `course_outputs`에는 장소 ID·순서·체류 시간만 |
| 비밀값 | 환경 변수로 주입. 저장소에 넣지 않음 |

---

## 9. 테스트와 평가

| 종류 | 내용 |
|---|---|
| 단위 테스트 | 자체 점검 규칙 1–10, 보정, 겹침 줄이기, 추천 이유 검사, 후보 입력 형식 |
| 계약 테스트 | Spring의 `AiCourseRequest`·`AiCourseResponse` 예시 JSON으로 요청·응답 왕복. Spring 저장소의 계약이 바뀌면 실패하게 함 |
| 평가셋 | 운영 DB 콘텐츠로 만든 요청 수백 건(지역·기간·동행·페이스·꼭 포함 조합). Spring `CourseValidator` 규칙을 그대로 옮긴 검사기로 채점 |
| 지표 | 첫 응답 검증 통과율, 보정 비율, 코스 사이 겹침, 추천 이유 대체율, p50·p95 응답 시간, 토큰 |
| 회귀 | 프롬프트·모델·설정을 바꿀 때마다 같은 평가셋으로 비교 |
| 부하 | 동시 8건(Spring 실행기 최대)에서 p95 |

**평가 실행**: `python -m app.eval.courses --requests 20 [--dry-run] [--seed N]`. 운영 DB의 장소로 Spring과 같은 조건·순서의 요청을 만들어 채점합니다. 사용자 데이터를 읽지 않으므로 인기·취향·여행 스타일 점수는 빠집니다. 통과율의 분모에는 생성 실패를 넣고, Spring이 AI를 부르지 않는 요청과 후보가 모자란 요청은 뺍니다.

---

## 10. 배포, 운영, 관측

| 항목 | 내용 |
|---|---|
| 배포 | Docker 이미지 하나(API와 배치 공용)를 `compose.yaml`로 실행. Spring·MySQL과 다른 전용 컨테이너(2코어, 메모리 2GB, 디스크 10GB)이며 AI 서버 메모리 한도는 1GB. Spring은 `AI_BASE_URL=http://<AI 서버 내부 IP>:8000`. 절차는 README |
| 프로세스 | Uvicorn 워커 2개 [제안]. `--http h11`로 실행: 기본값(httptools)은 Spring의 HTTP/2 전환 요청에서 본문을 잃어 422가 됨 |
| LLM 한도 | Anthropic 조직의 사용 등급별 분당 요청·토큰 한도가 동시 24호출을 감당하는지 확인. 429·529면 해당 코스 실패로 처리 |
| 예산 | 월 예산 80%에 알림 |
| 추적 | `requestId`를 모든 로그와 `ai_call_logs`에 기록 |
| 지표 | 단계별 지연, 실패율, 첫 응답 통과율(Spring 재요청 비율), 토큰·비용 |
| 알림 | 전날 LLM 호출 오류율 5% 초과, 코스 구성 p95 12초 초과(`course_outputs`의 요청 전체 시간. 코스를 못 만든 요청은 오류율로만 잡힘), 이번 달 비용이 예산 80% 이상. 호출 20건 미만인 날은 오류율·p95 알림 없음. 단가는 `config/llm_prices.json` |
| 보관 | `ai_call_logs`·`course_outputs` 90일, 일별 집계 계속 |
| 매일 작업 | `compose.yaml`의 `daily` 서비스가 04:00 KST에 `python -m app.batch.daily`(전날 집계 → 90일 지난 기록 삭제 → 알림). 특정 날 다시 집계: `--date YYYY-MM-DD` |

---

## 11. 설정값

| 키 | 기본값 |
|---|---|
| `AI_API_KEY` | (비밀값) |
| `ANTHROPIC_API_KEY` | (비밀값) |
| `LOG_LEVEL` | `INFO` |
| `AI_DB_HOST` / `AI_DB_PORT` / `AI_DB_USER` / `AI_DB_PASSWORD` | `localhost` / 3306 / – / (비밀값) |
| `AI_DB_NAME` / `JKYMHS_DB_NAME` | `ai` / `jkymhs` |
| `AI_BIND_ADDR` | `127.0.0.1`. `compose.yaml`이 포트 8000을 여는 주소. 서버에서는 내부망 IP |
| `HEALTH_ALLOWED_HOSTS` | `127.0.0.1,::1` (쉼표 구분, CIDR 허용) |
| `DOCS_ENABLED` | `false` |
| `AI_DB_POOL_SIZE` / `AI_DB_MAX_OVERFLOW` | 3 / 1 (워커 2개 × 4 = 8. 계정 최대 연결 10 중 2개는 배치·매일 작업용) |
| `LLM_COMPOSE_MODEL` / `LLM_BATCH_MODEL` | `claude-sonnet-5-5` / `claude-sonnet-5-5` |
| `COMPOSE_EFFORT` / `BATCH_EFFORT` | `medium` / `medium` |
| `COMPOSE_THINKING` | `between_tools` (`adaptive`·`between_tools`) |
| `LLM_REFUSAL_FALLBACK` | `true` |
| `COMPOSE_DEADLINE_SEC` | 18 |
| `COMPOSE_CALL_TIMEOUT_SEC` | 12 |
| `COMPOSE_MAX_OUTPUT_TOKENS` | 8000 (Claude는 thinking 토큰이 이 한도에 포함) |
| `LLM_CONCURRENCY` | 12 (프로세스당) |
| `COURSE_OVERLAP_MAX` | 0.5 |
| `REASON_MAX_CHARS` | 40 |
| `TITLE_MAX_CHARS` / `SUMMARY_MAX_CHARS` | 20 / 60 |
| `REPAIR_MIN_STAY_MIN` | 30 (보정 때 체류 시간 하한) |
| `REPAIR_BUDGET_MS` | 150 (코스 하나 보정의 시간 상한) |
| `PROMPT_COMPOSE_VERSION` | `2` (최신 검증 버전) |
| `PROMPT_PROFILE_VERSION` | `1` |
| `UVICORN_WORKERS` | 2 |
| `LLM_MONTHLY_BUDGET_USD` | (팀 결정) |
| `ALERT_WEBHOOK_URL` | 비어 있음 (비밀값). Slack 형식 `{"text": ...}`로 보냄. 비어 있으면 로그만 |
| `EMBED_MODEL` / `EMBED_DIM` | `nlpai-lab/KURE-v1` / 1024 (5단계에서 사용) |

코스 성격 설명, 금지 표현, 기본 문장 템플릿은 코드가 아닌 설정 파일에 둡니다.

---

## 12. 개발 순서

작업 순서와 완료 기준은 [`TASKS.md`](TASKS.md)에서 관리합니다.

---

## 13. 미결 사항

| # | 항목 | 영향 |
|---|---|---|
| 1 | 코스 구성 방식(LLM 중심 / 최적화 엔진 + LLM 이유) | 5.3–5.5 |
| 2 | 개인화 방식(임베딩 사용 여부), 계약 건의 5 | 7.1 ④, 3.5 |
| 3 | Anthropic API 키·조직 한도 확인, KURE-v1을 돌릴 서버 메모리(T0-6) | 1.3, 10, 11 |
| 4 | 계약 건의(3.5) 수용 여부, 특히 4번(시각 계산 방식 공유) | 5.4 |
| 5 | AI 배치용 view 제공 여부 | 2, DB.md |
| 6 | (해결 2026-12-04) 배포 위치와 사양: 전용 컨테이너 | 10 |
| 7 | 상세 정보 수집 범위 | 7.2 |
| 8 | LLM 월 예산 | 10 |
