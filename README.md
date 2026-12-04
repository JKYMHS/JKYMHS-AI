# JKYMHS-AI

어디갈래 AI 서버. Spring이 고른 후보로 여행 코스를 짜고(`POST /v1/courses`), 장소 정보 보강 배치를 돌립니다. 정책과 설계는 [`docs/`](docs/)를 봅니다.

## 로컬 실행

[uv](https://docs.astral.sh/uv/)와 Python 3.12가 필요합니다.

```sh
uv sync                      # 의존성 설치 (.venv)
cp .env.example .env         # 설정값 채우기 (비밀값은 커밋하지 않음)
uv run uvicorn app.main:app --reload --port 8000 --http h11   # h11: Spring 호출에 필요
# http://localhost:8000/docs
```

API 문서(`/docs`, `/redoc`, `/openapi.json`)는 `DOCS_ENABLED=true`일 때만 열립니다(기본값 `false`).

## 검사와 테스트

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy app alembic tests
uv run pytest
```

## DB 마이그레이션

`ai` 스키마는 Alembic으로 관리합니다([`docs/DB.md`](docs/DB.md) 3, 6장). 접속 정보는 `.env`의 `AI_DB_*`에서 읽고, `alembic_version`도 `ai` 스키마에 생깁니다. `AI_DB_NAME`이 `ai`가 아니거나 `JKYMHS_DB_NAME`과 같으면 실행을 거부합니다.

연결 풀은 워커마다 `AI_DB_POOL_SIZE + AI_DB_MAX_OVERFLOW`(기본 3 + 2)입니다. `UVICORN_WORKERS`를 늘리면 합계가 AI 계정의 `MAX_USER_CONNECTIONS 10`(DB.md 6)을 넘지 않게 줄입니다.

```sh
uv run alembic upgrade head          # 최신으로 적용
uv run alembic downgrade -1          # 한 단계 되돌리기 (base: 전부 삭제)
uv run alembic check                 # 모델과 DB 차이 확인 (차이가 없어야 함)
uv run alembic upgrade head --sql    # DB에 접속하지 않고 SQL만 출력
```

모델(`app/db/models.py`)을 바꾸면 `uv run alembic revision --autogenerate -m "<요약>"`로 초안을 만들고 검토한 뒤 커밋합니다. 로컬 검증에는 임시 MySQL을 씁니다.

```sh
docker run -d --rm --name ai-mysql -e MYSQL_ROOT_PASSWORD=test -e MYSQL_DATABASE=ai -p 127.0.0.1:33306:3306 mysql:8.4
AI_DB_HOST=127.0.0.1 AI_DB_PORT=33306 AI_DB_USER=root AI_DB_PASSWORD=test uv run alembic upgrade head
docker stop ai-mysql
```

## 서버 배포 (Docker Compose)

처음 한 번:

```sh
./scripts/init_env.sh                                    # 물어보는 값을 넣으면 .env가 생김
docker compose build
docker compose run --rm ai-server alembic upgrade head   # ai 스키마 테이블 생성
docker compose up -d
docker compose ps                                        # healthy면 정상
```

새 버전 배포:

```sh
git pull
docker compose build
docker compose run --rm ai-server alembic upgrade head   # 새 마이그레이션이 없으면 아무 일도 하지 않음
docker compose up -d
```

- 설정을 바꾸려면 `.env`를 고치고 `docker compose up -d`를 다시 실행합니다.
- 로그는 `docker compose logs -f`로 봅니다.
- 포트 8000은 `AI_BIND_ADDR`(기본 `127.0.0.1`)에만 열립니다. Spring이 다른 서버에 있으면 이 서버의 내부 IP를 넣습니다.
- 워커 수는 `UVICORN_WORKERS`(기본 2)로 정합니다.

## 배치와 평가

서버에서는 `docker compose run --rm ai-server`를 앞에 붙입니다. 콘텐츠 테이블 SELECT 권한이 필요합니다([`docs/DB.md`](docs/DB.md) 6장).

```sh
python -m app.batch.profiles --region 종로구 --dry-run   # 대상 수와 예상 비용만
python -m app.batch.profiles --region 종로구             # 장소 설명 만들기 (비용 발생)
python -m app.eval.courses --requests 20 --dry-run       # Claude 없이 확인
python -m app.eval.courses --requests 20                 # 코스 품질 측정 (비용 발생)
```
