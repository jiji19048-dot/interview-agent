import argparse
import json
from pathlib import Path

from app.agent.intent_evals import evaluate_file
from app.llm.client import configured_model


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate Agent intent routing")
    parser.add_argument("--fallback", action="store_true", help="Evaluate without a model")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--per-intent", type=int, default=None)
    args = parser.parse_args()
    model = None if args.fallback else configured_model()
    if model is None and not args.fallback:
        parser.error("DeepSeek is not configured; use --fallback for the rule-only baseline")
    path = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "agent_intent_cases.json"
    print(json.dumps(evaluate_file(path, model, limit=args.limit, per_intent=args.per_intent),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
