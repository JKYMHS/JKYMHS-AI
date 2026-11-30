# 프롬프트

LLM 프롬프트를 버전별 파일로 둡니다 ([TRD 5.8](../docs/TRD.md#58-프롬프트-관리)). 실제 프롬프트 내용은 각 작업(코스 구성은 T3-3, 보강 배치는 T2-2)에서 추가합니다.

## 파일 이름

```
{이름}.v{버전}.txt      예: compose.v1.txt, compose.v2.txt, profile.v1.txt
```

- 이름: 영어 소문자·숫자·`_` (`compose`, `profile`).
- 버전: 영문·숫자·`_`·`-`, 20자 이내. 파일 이름에는 `v`를 붙이고, 설정값에는 붙이지 않습니다(`PROMPT_COMPOSE_VERSION=2` → `compose.v2.txt`). 이 값이 그대로 `ai_call_logs.prompt_version`에 남습니다.
- 인코딩: UTF-8. 빈 파일은 오류입니다.

## 내용

- 파일에는 **바뀌지 않는 부분**만 둡니다: 역할, 규칙, 출력 형식 설명, 예시. LLM 호출의 시스템 프롬프트로 보냅니다.
- 요청마다 바뀌는 부분(조건, 후보 목록, 직전 위반 목록)은 코드가 만들어 사용자 메시지로 뒤에 붙입니다. 고정 부분이 앞에 같은 모양으로 오므로 프롬프트 캐싱 대상이 됩니다(TRD 5.3). 파일 안에 날짜·요청 ID처럼 매번 바뀌는 값을 넣지 않습니다(캐시가 깨짐).
- 출력 JSON 형식은 호출할 때 Pydantic 스키마(구조화 출력)로도 강제합니다. 파일의 형식 설명은 스키마와 어긋나지 않게 씁니다.
- 사용자 식별 정보와 출발지 좌표는 넣지 않습니다(TRD 8).

## 고칠 때

- 이미 배포한 버전 파일은 고치지 않고 **새 버전 파일**을 만듭니다. 기록(`ai_call_logs.prompt_version`)과 내용이 어긋나지 않게 하기 위해서입니다.
- 새 버전은 회귀 평가(TRD 9)를 돌려 통과율·응답 시간이 나빠지지 않을 때만 설정값을 바꿉니다. PR에는 바꾸기 전과 후 결과를 나란히 적습니다(CONTRIBUTING.md).
- 로더(`app/llm/prompts.py`)는 프로세스 안에서 캐시하므로, 파일을 바꾸면 서버를 다시 시작해야 반영됩니다.

## 읽기

```python
from app.config import get_settings
from app.llm.prompts import get_prompt_loader

prompt = get_prompt_loader().load_configured("compose", get_settings())  # PROMPT_COMPOSE_VERSION
prompt.text  # 시스템 프롬프트로 보낼 내용
prompt.version  # generate_json(prompt_version=...)에 넘길 값
```
