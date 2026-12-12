"""JSONL 배치 예제. SOLVERKIT_LLM_BASE_URL과 SOLVERKIT_LLM_MODEL을 환경 변수로 설정한다.

    python examples/batch_worker.py jobs.jsonl out/records out/state.json

잡 소스 형식(JSONL 한 줄 = 잡 하나):
    {"id": "job-0001", "messages": [{"role": "user", "content": "..."}], "purpose": "crawl"}

멱등 규약: 성공한 항목만 상태 파일에 완료 표시. 이 스크립트를 주기적으로 다시 돌려도
완료분은 건너뛰고(전송 0회) 실패분만 재시도한다 — 오프라인 재개 스케줄러에 그대로 붙는다.
"""
from __future__ import annotations

import sys
from pathlib import Path

# 저장소에서 실행할 때는 브리지와 같은 소스를 쓰고, 외부에서는 설치한 패키지를 쓴다.
source = Path(__file__).resolve().parents[1] / "src" / "llm_batch"
if (source / "solverkit").is_dir():
    sys.path.insert(0, str(source))

from solverkit.classify import OpenAICompatProvider, ProviderConfig
from solverkit.ledger import JsonlLedger
from solverkit.queue import BatchRunner, items_from_jsonl


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__)
        return 2
    jobs_path, ledger_dir, state_path = argv[1], argv[2], argv[3]
    provider = OpenAICompatProvider(ProviderConfig.from_env(), ledger=JsonlLedger(ledger_dir))
    if not provider.configured:
        print("프로바이더 미구성: SOLVERKIT_LLM_BASE_URL/SOLVERKIT_LLM_MODEL(또는 레거시)을 설정하라")
        return 2
    runner = BatchRunner(provider, state_path=state_path)
    items = items_from_jsonl(jobs_path)
    print("잡 %d건(완료분 자동 제외)" % len(items))
    results = runner.run_offline(items)
    ok = sum(1 for r in results if r.ok and not r.skipped)
    skipped = sum(1 for r in results if r.skipped)
    failed = [r for r in results if not r.ok and not r.skipped]
    print("성공 %d · 건너뜀 %d · 실패 %d" % (ok, skipped, len(failed)))
    for row in failed[:10]:
        print("  실패 %s: %s" % (row.id, row.error))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
