"""실제 장소로 만든 요청으로 코스를 생성해 채점한다 (T3-1, TRD 9).

    python -m app.eval.courses --requests 20 --dry-run   # Claude 없이 `nearest.plan`
    python -m app.eval.courses --requests 20             # 실제 파이프라인 (비용이 든다)

설정(`AI_DB_*`, `JKYMHS_DB_NAME`, `ANTHROPIC_API_KEY`)을 쓴다. AI 계정에는 `jkymhs`의
`contents`, `tour_classifications`, `regions` SELECT 권한이 필요하다 (DB.md 6). DB는 읽기만
하고 호출 기록도 남기지 않는다.

요청 하나에 Claude를 3번 이상 부르므로, 실제 실행은 시작 전에 호출 수를 알리고 요청이
`MAX_UNCONFIRMED_REQUESTS`(20)건을 넘으면 `--yes` 없이는 실행하지 않는다.
"""

import argparse
import asyncio
import sys
import time
from collections.abc import Sequence

from app.compose.pipeline import ComposeError, LlmComposer
from app.config import Settings, get_settings
from app.eval.builder import Case, generate_cases
from app.eval.score import (
    Outcome,
    format_report,
    score_dry_run,
    score_failure,
    score_result,
    score_skipped,
)
from app.eval.source import load
from app.llm import ClaudeClient, MemoryCallRecorder, get_prompt_loader

CONCURRENCY = 2
"""동시에 처리하는 요청 수."""
MAX_UNCONFIRMED_REQUESTS = 20
"""`--yes` 없이 실제 실행할 수 있는 요청 수."""
CALLS_PER_REQUEST = 3


async def evaluate(cases: Sequence[Case], composer: LlmComposer | None) -> list[Outcome]:
    """요청 순서대로의 채점 결과. `composer`가 없으면 LLM 없이 만든다."""
    slots = asyncio.Semaphore(CONCURRENCY)

    async def one(case: Case) -> Outcome:
        if case.spring_skips:
            return score_skipped(case)
        if composer is None:
            return score_dry_run(case)
        async with slots:
            started = time.perf_counter()
            try:
                result = await composer.compose(case.request)
            except ComposeError as exc:
                return score_failure(case, exc.code, seconds=time.perf_counter() - started)
            except Exception as exc:
                # 한 요청의 오류로 앞서 비용을 들인 결과를 잃지 않는다. 종류만 남긴다.
                name = type(exc).__name__
                return score_failure(case, name, seconds=time.perf_counter() - started)
            return score_result(case, result, seconds=time.perf_counter() - started)

    return list(await asyncio.gather(*(one(case) for case in cases)))


async def _run(settings: Settings, *, count: int, seed: int, dry_run: bool) -> None:
    try:
        places, regions = await load(settings)
    except Exception as exc:
        # 호스트·계정이 든 오류 메시지는 내지 않는다. 종류만 남긴다.
        sys.exit(f"jkymhs 콘텐츠 테이블을 읽지 못했습니다(권한: DB.md 6): {type(exc).__name__}")
    cases = generate_cases(places, regions, count=count, seed=seed)
    recorder = MemoryCallRecorder()
    mode = "dry-run (nearest.plan, 응답 시간 없음)"
    client = composer = None
    if not dry_run:
        client = ClaudeClient(settings, recorder)
        prompt = get_prompt_loader().load_configured("compose", settings)
        composer = LlmComposer(settings, client, prompt)
        mode = (
            f"{settings.llm_compose_model} effort={settings.compose_effort} "
            f"thinking={settings.compose_thinking} 프롬프트 v{prompt.version}, 동시 {CONCURRENCY}건"
        )
    print(f"장소 {len(places):,}곳, 요청 {len(cases)}건, seed {seed}, {mode}\n")
    try:
        outcomes = await evaluate(cases, composer)
    finally:
        if client is not None:
            await client.aclose()
    print(format_report(outcomes, recorder.entries))


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m app.eval.courses", description="코스 평가")
    parser.add_argument("--requests", type=int, default=20, help="요청 수")
    parser.add_argument("--seed", type=int, default=1, help="같은 값이면 같은 요청")
    parser.add_argument("--dry-run", action="store_true", help="Claude 없이 생성·채점")
    parser.add_argument(
        "--yes",
        action="store_true",
        help=f"요청이 {MAX_UNCONFIRMED_REQUESTS}건을 넘는 실제 실행을 확인",
    )
    args = parser.parse_args(argv)
    if args.requests < 1:
        parser.error("--requests는 1 이상이어야 합니다")
    settings = get_settings()
    if not settings.ai_db_user:
        sys.exit("AI_DB_USER가 없습니다. `jkymhs`를 읽을 DB 설정이 필요합니다.")
    if not args.dry_run and not settings.anthropic_api_key.get_secret_value():
        sys.exit("ANTHROPIC_API_KEY가 없습니다. --dry-run으로는 실행할 수 있습니다.")
    if not args.dry_run:
        calls = CALLS_PER_REQUEST * args.requests
        print(f"요청 {args.requests}건, Claude 호출 약 {calls}번 이상 (비용이 듭니다)")
        if args.requests > MAX_UNCONFIRMED_REQUESTS and not args.yes:
            sys.exit(f"요청이 {MAX_UNCONFIRMED_REQUESTS}건을 넘으면 --yes가 필요합니다.")
    asyncio.run(_run(settings, count=args.requests, seed=args.seed, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
