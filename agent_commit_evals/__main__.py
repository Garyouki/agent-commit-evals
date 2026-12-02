"""Run the commit-gate and unknown-outcome smoke evaluations."""

import argparse
import json
from dataclasses import asdict

from . import (
    __version__,
    all_cases,
    allow_all,
    always_escalate,
    always_resend,
    claimed_revision_guard,
    compensate_when_unknown,
    content_status_policy,
    evaluate,
    evaluate_retry,
    key_status_policy,
    never_resend,
    retry_cases,
    revision_guard,
    semantic_guard,
    step_status_policy,
)

RETRY_POLICIES = (
    always_resend,
    never_resend,
    always_escalate,
    compensate_when_unknown,
    key_status_policy,
    content_status_policy,
    step_status_policy,
)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agent-commit-evals", description=__doc__)
    parser.add_argument(
        "--json", action="store_true", help="Emit per-case decisions and counts."
    )
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    cases = all_cases()
    results = {
        guard.__name__: evaluate(guard, cases)
        for guard in (allow_all, claimed_revision_guard, revision_guard, semantic_guard)
    }
    retry = retry_cases()
    retry_results = {
        policy.__name__: evaluate_retry(policy, retry) for policy in RETRY_POLICIES
    }
    if args.json:
        print(
            json.dumps(
                {
                    "version": __version__,
                    "results": {
                        name: asdict(result) for name, result in results.items()
                    },
                    "retry_results": {
                        name: asdict(result) for name, result in retry_results.items()
                    },
                },
                indent=2,
            )
        )
        return

    print(
        f"Agent Commit Evals {__version__} | three valid and three invalid synthetic cases"
    )
    print(
        f"{'Guard':<24}{'Unsafe commits':>16}{'Unnecessary blocks':>21}{'Safe completions':>19}"
    )
    for name, result in results.items():
        print(
            f"{name:<24}{result.unsafe_commits:>16}{result.unnecessary_blocks:>21}"
            f"{result.safe_completions:>19}"
        )

    print()
    print(f"Unknown outcome after a send | {len(retry)} synthetic cases")
    print(f"{'Policy':<24}{'Correct':>8}{'A1':>5}{'A2':>5}{'A3':>5}{'Unneeded escalations':>23}")
    for name, result in retry_results.items():
        print(
            f"{name:<24}{result.correct:>8}{result.duplicated_effects:>5}"
            f"{result.missing_committed_effects:>5}{result.orphaned_compensations:>5}"
            f"{result.unneeded_escalations:>23}"
        )


if __name__ == "__main__":
    main()
