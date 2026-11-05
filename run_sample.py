#!/usr/bin/env python3
"""Run a bounded sample through the supplied evaluator without editing it.

Help and --dry-run use only the Python standard library. For a paid run, use
the starter's uv environment and set OPENROUTER_API_KEY outside source control.
The limits bound cases, agent iterations, and requested output size. They are
not a monetary spending cap: input tokens and provider retries also cost money.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any
from uuid import uuid4


ASSIGNMENT_DIR = Path(__file__).resolve().parent
STARTER_DIR = ASSIGNMENT_DIR / "starter"


def bounded_int(minimum: int, maximum: int):
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("must be an integer") from exc
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(
                f"must be between {minimum} and {maximum}"
            )
        return number

    return parse


def model_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise argparse.ArgumentTypeError("provide the model agreed with Mirian")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate a small, explicit sample using the supplied evaluator.",
        epilog=(
            "Run from starter/: uv run python ../run_sample.py --model MODEL "
            "--max-cases 3 --split hard. The API key is read only from "
            "OPENROUTER_API_KEY. Use --dry-run to inspect the selection without "
            "dependencies, a database, a key, or network access."
        ),
    )
    parser.add_argument("--model", required=True, type=model_name)
    parser.add_argument(
        "--max-cases", required=True, type=bounded_int(1, 20),
        help="first N cases from the selected question file; allowed range 1–20",
    )
    parser.add_argument("--split", choices=("easy", "hard"), default="hard")
    parser.add_argument(
        "--prompts-file", type=Path,
        help=("reviewer use: collect answers only. A JSON list of {\"id\", \"prompt\"} objects; "
              "a file with any other field (for example a reference query) is refused. "
              "Writes submissions.json for scoring outside the candidate environment."),
    )
    parser.add_argument(
        "--max-iterations", type=bounded_int(1, 20), default=6,
        help="agent iterations per case (default: 6; range: 1–20)",
    )
    parser.add_argument(
        "--max-output-tokens", type=bounded_int(128, 8192), default=2048,
        help="requested output-token limit per model call (default: 2048)",
    )
    parser.add_argument(
        "--output-dir", type=Path,
        help="new directory for metadata, summary, and evaluator traces",
    )
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


class SettingsObserver:
    """Record the model settings that are actually sent, per agent run.

    The wrapper patches the evaluator's configuration factory, but candidate code
    can construct its own configuration or client. This observer wraps
    ``httpx.Client.send`` and ``httpx.AsyncClient.send`` (the starter's
    OpenRouter client uses the synchronous one, including streaming) and
    ``Agent.run``. Every observed request is attributed to the agent run that was
    executing when it was sent.

    ``comparison_valid`` is true only when every agent run sent at least one
    observed request, every observed request used the agreed model and output
    limit, and every run's configuration matched. A run whose requests all went
    through another HTTP library therefore reads as unverified. A run that mixes
    an observed conforming request with requests through another library cannot
    be detected; reviewers inspect the trace for that case.
    """

    def __init__(self, model: str, max_tokens: int, max_iterations: int) -> None:
        self.expected = {"model": model, "max_tokens": max_tokens, "max_iterations": max_iterations}
        self.requests: list[dict[str, Any]] = []
        self.agent_runs: list[dict[str, Any]] = []
        self.current_run: int | None = None
        self._restore: list[tuple[Any, str, Any]] = []

    def record_request(self, request: Any, transport: str) -> None:
        try:
            body = json.loads(request.content)
        except (AttributeError, TypeError, ValueError):
            return
        if not isinstance(body, dict) or "model" not in body:
            return
        self.requests.append({
            "run": self.current_run,
            "transport": transport,
            "host": getattr(getattr(request, "url", None), "host", None),
            "model": body.get("model"),
            "max_tokens": body.get("max_tokens"),
            "temperature": body.get("temperature"),
        })

    def record_agent(self, agent: Any) -> int:
        config = getattr(agent, "config", None)
        self.agent_runs.append({
            "model": getattr(config, "model", None),
            "max_tokens": getattr(config, "max_tokens", None),
            "max_iterations": getattr(config, "max_iterations", None),
        })
        return len(self.agent_runs)

    def install(self, client_class: Any, agent_class: Any | None, async_client_class: Any | None = None) -> None:
        observer = self
        original_send = client_class.send

        def send(client: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
            observer.record_request(request, "httpx.Client")
            return original_send(client, request, *args, **kwargs)

        client_class.send = send
        self._restore.append((client_class, "send", original_send))
        if async_client_class is not None:
            original_async_send = async_client_class.send

            async def async_send(client: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
                observer.record_request(request, "httpx.AsyncClient")
                return await original_async_send(client, request, *args, **kwargs)

            async_client_class.send = async_send
            self._restore.append((async_client_class, "send", original_async_send))
        if agent_class is not None and hasattr(agent_class, "run"):
            original_run = agent_class.run

            def run(agent: Any, *args: Any, **kwargs: Any) -> Any:
                index = observer.record_agent(agent)
                inner = original_run(agent, *args, **kwargs)
                try:
                    while True:
                        previous, observer.current_run = observer.current_run, index
                        try:
                            event = next(inner)
                        except StopIteration as stop:
                            return stop.value
                        finally:
                            observer.current_run = previous
                        yield event
                finally:
                    inner.close()

            agent_class.run = run
            self._restore.append((agent_class, "run", original_run))

    def uninstall(self) -> None:
        while self._restore:
            owner, name, original = self._restore.pop()
            setattr(owner, name, original)

    def report(self) -> dict[str, Any]:
        reasons: list[str] = []
        if not self.agent_runs:
            reasons.append("framework Agent.run was not observed; per-run settings are unverified")
        if not self.requests:
            reasons.append("no model request was observed through httpx; effective settings are unverified")
        for index, item in enumerate(self.requests, start=1):
            for key in ("model", "max_tokens"):
                if item[key] != self.expected[key]:
                    reasons.append(f"request {index} (run {item['run']}, {item['transport']}): "
                                   f"{key}={item[key]!r}, expected {self.expected[key]!r}")
        per_run = []
        for index, item in enumerate(self.agent_runs, start=1):
            observed = sum(1 for r in self.requests if r["run"] == index)
            per_run.append({**item, "run": index, "observed_requests": observed})
            if observed == 0:
                reasons.append(f"agent run {index}: no model request observed; this run is unverified")
            for key in ("model", "max_tokens", "max_iterations"):
                if item[key] != self.expected[key]:
                    reasons.append(f"agent run {index}: {key}={item[key]!r}, expected {self.expected[key]!r}")
        return {
            "comparison_valid": not reasons,
            "reasons": reasons,
            "expected": self.expected,
            "observed_request_count": len(self.requests),
            "requests_outside_agent_runs": sum(1 for r in self.requests if r["run"] is None),
            "observed_models": sorted({str(r["model"]) for r in self.requests}),
            "observed_max_tokens": sorted({str(r["max_tokens"]) for r in self.requests}),
            "agent_runs": per_run,
            "limit": ("Observes httpx.Client and httpx.AsyncClient requests and framework.agent.Agent runs. "
                      "Requests through another HTTP library are not observed; a run with none observed is "
                      "unverified, but a run that also sends unobserved requests is not detected."),
        }


def load_prompts_only(path: Path) -> list[dict[str, str]]:
    """Load a collect-only question file; refuse anything that could carry an answer."""
    items = json.loads(path.read_bytes())
    if not isinstance(items, list) or not items:
        raise ValueError("a prompts file must be a nonempty JSON list")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {"id", "prompt"}:
            raise ValueError("each prompts-file entry must have exactly the keys id and prompt; "
                             "reference queries never enter the candidate environment")
        if not all(isinstance(item[k], str) and item[k].strip() for k in ("id", "prompt")) or item["id"] in seen:
            raise ValueError("prompts-file ids and prompts must be nonempty strings and ids unique")
        seen.add(item["id"])
    return items


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    eval_file = (
        args.prompts_file.expanduser().resolve()
        if args.prompts_file is not None
        else STARTER_DIR / "evaluation" / "data" / f"evals_{args.split}.json"
    )
    try:
        raw_cases = eval_file.read_bytes()
        cases = load_prompts_only(eval_file) if args.prompts_file is not None else json.loads(raw_cases)
        selected = cases[: args.max_cases]
        prompts = [case["prompt"] for case in selected]
        if not selected:
            raise ValueError("the selected split is empty")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"Cannot read evaluation selection: {exc}", file=sys.stderr)
        return 2

    configuration = {
        "model": args.model,
        "split": args.split if args.prompts_file is None else "collect-only-prompts-file",
        "requested_max_cases": args.max_cases,
        "selected_case_count": len(selected),
        "selection": "first N cases in source order",
        "case_numbers_1_based": list(range(1, len(selected) + 1)),
        "prompts": prompts,
        "eval_file_sha256": hashlib.sha256(raw_cases).hexdigest(),
        "concurrency": 1,
        "max_iterations_per_case": args.max_iterations,
        "max_output_tokens_per_call": args.max_output_tokens,
        "temperature": 0.6,
        "note": "Requested settings. observed_settings.json records what was actually sent.",
        "key_environment_variable": "OPENROUTER_API_KEY",
        "budget_note": (
            "These are work/request-size limits, not a monetary cap. The supplied "
            "client can retry a model request up to five times. Input tokens and "
            "failed or partial attempts may be billed; observed usage can be incomplete. "
            "Use the agreed provider/key spending limit."
        ),
    }
    if args.dry_run:
        print(json.dumps({"dry_run": True, **configuration}, indent=2, ensure_ascii=False))
        return 0

    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        print("Set OPENROUTER_API_KEY before a live run; --dry-run needs no key.", file=sys.stderr)
        return 2
    database = STARTER_DIR / "hecks.duckdb"
    if not database.is_file() or database.stat().st_size == 0:
        print(
            "The extracted starter/hecks.duckdb is missing. Complete the database "
            "bootstrap before the timed exercise.", file=sys.stderr,
        )
        return 2

    # Imports are intentionally deferred so --help/--dry-run do not install or
    # import third-party dependencies. The evaluator still uses its own tools,
    # reference data, query runner, and comparator from the candidate's starter.
    sys.path.insert(0, str(STARTER_DIR))
    try:
        from evaluation import evaluate as evaluator
        from framework import agent as agent_module
        import httpx
        from rich.console import Console
    except ImportError as exc:
        print(
            f"Evaluator dependencies are unavailable ({exc.name}). From starter/, "
            "run uv sync, then use uv run python ../run_sample.py ...",
            file=sys.stderr,
        )
        return 2

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_dir = (
        args.output_dir.expanduser().resolve()
        if args.output_dir is not None
        else ASSIGNMENT_DIR / "runs" / f"sample_{stamp}_{uuid4().hex[:8]}"
    )
    try:
        output_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        print(f"Choose a new writable --output-dir: {exc}", file=sys.stderr)
        return 2
    write_json(output_dir / "configuration.json", configuration)

    # At this pinned revision evaluate_split accepts max_cases but not an LLM
    # config. It constructs OpenRouterConfig through this module binding. Supply
    # a configured factory for this sequential run, then restore the binding.
    # No supplied source file or reference answer is changed.
    original_config_factory = evaluator.OpenRouterConfig
    evaluator.OpenRouterConfig = partial(
        original_config_factory,
        model=args.model,
        max_tokens=args.max_output_tokens,
        max_iterations=args.max_iterations,
        temperature=0.6,
    )
    observer = SettingsObserver(args.model, args.max_output_tokens, args.max_iterations)
    observer.install(httpx.Client, getattr(agent_module, "Agent", None), httpx.AsyncClient)
    console = Console()
    console.print(
        f"Model: {args.model}\nCases: {len(selected)} ({args.split})\n"
        f"Iterations/case: {args.max_iterations}\n"
        f"Output-token limit/call: {args.max_output_tokens}\n"
        f"Run directory: {output_dir}",
        markup=False,
    )
    if args.prompts_file is not None:
        try:
            return collect_answers(args, selected, evaluator, agent_module, observer, output_dir, api_key)
        finally:
            observer.uninstall()
            evaluator.OpenRouterConfig = original_config_factory
    try:
        results = evaluator.evaluate_split(
            tools=evaluator.create_tools(),
            eval_file=eval_file,
            console=console,
            api_key=api_key,
            concurrency=1,
            log_dir=output_dir / "traces",
            max_cases=args.max_cases,
            verbose=args.verbose,
        )
        evaluator.print_summary([results], console, verbose=args.verbose)
        usage = results.total_usage
        observed = observer.report()
        write_json(output_dir / "observed_settings.json", observed)
        summary = {
            "status": "completed",
            "comparison_valid": observed["comparison_valid"],
            "comparison_invalid_reasons": observed["reasons"],
            "total": results.total,
            "passed": results.passed,
            "pass_rate": results.pass_rate,
            "observed_usage": {
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "total_tokens": usage.total_tokens,
                "cases_missing_usage": sum(r.usage is None for r in results.results),
                "complete_billing_record": False,
            },
            "results": [
                {
                    "case_number_1_based": i,
                    "prompt": result.case.prompt,
                    "passed": result.passed,
                    "failure_type": result.failure_type.name,
                    "error": result.error.replace(api_key, "[redacted]") if result.error else None,
                    "submitted_query": result.submitted_query,
                }
                for i, result in enumerate(results.results, start=1)
            ],
        }
        write_json(output_dir / "summary.json", summary)
        if not observed["comparison_valid"]:
            print(
                "Run is NOT comparable: the observed model settings differ from the "
                "requested ones or could not be verified. See observed_settings.json.",
                file=sys.stderr,
            )
            return 3
        return 0 if results.passed == results.total else 1
    except KeyboardInterrupt:
        write_json(output_dir / "summary.json", {"status": "interrupted"})
        print("Run interrupted; inspect any completed traces in the run directory.", file=sys.stderr)
        return 130
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}".replace(api_key, "[redacted]")
        write_json(output_dir / "summary.json", {"status": "failed", "error": detail})
        print(f"Evaluation failed: {detail}", file=sys.stderr)
        return 2
    finally:
        observer.uninstall()
        evaluator.OpenRouterConfig = original_config_factory


def collect_answers(args, selected, evaluator, agent_module, observer, output_dir: Path, api_key: str) -> int:
    """Run the agent on prompts only and record its submitted SQL; never score here.

    The candidate's code runs in this process, so no reference query, expected
    result or scorer may be present. Scoring happens in a separate trusted
    process that reads submissions.json.
    """
    agent = agent_module.Agent(config=evaluator.OpenRouterConfig(api_key=api_key), tools=evaluator.create_tools())
    eval_config = evaluator.EvalConfig(verbose=args.verbose, log_dir=None)
    submissions = []
    for item in selected:
        agent.reset_conversation()
        case = evaluator.EvalCase(prompt=item["prompt"], gold_query="")
        try:
            query, error, _events, usage = evaluator.extract_submitted_answer_from_events(agent, case, eval_config)
        except Exception as exc:  # noqa: BLE001 - one failed case must not stop collection
            query, error, usage = None, f"{type(exc).__name__}: {exc}", None
        submissions.append({
            "id": item["id"],
            "submitted_query": query,
            "error": error.replace(api_key, "[redacted]") if error else None,
            "total_tokens": getattr(usage, "total_tokens", None),
        })
    observed = observer.report()
    write_json(output_dir / "observed_settings.json", observed)
    write_json(output_dir / "submissions.json", {
        "comparison_valid": observed["comparison_valid"],
        "comparison_invalid_reasons": observed["reasons"],
        "model": args.model,
        "submissions": submissions,
    })
    print(f"Collected {len(submissions)} answers in {output_dir / 'submissions.json'}; score them outside this environment.")
    return 0 if observed["comparison_valid"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
