# Data Agent

**Timebox: 4 hours**, setup excluded. A 45-minute review call follows.

`starter/` is a tool-using agent that answers questions about a warehouse by submitting SQL through `submit_answer`. Right now that is its only tool. Make it answer correctly, using the schema, the data and the business rules in `starter/evaluation/data/guides/`, and show the improvement with measurements.

## Setup

Python 3.13+, `uv`, and your own OpenRouter API key.

```sh
python3 bootstrap_data.py            # downloads and checks the database (about 270 MB)
cd starter && uv sync
uv run interactive --help
uv run python ../run_sample.py --model <model> --max-cases 3 --split hard --dry-run
uv run python ../run_sample.py --model <model> --max-cases 3 --split hard
```

Set `OPENROUTER_API_KEY` in your environment, never in a file or command argument. `run_sample.py` limits cases and tokens, but it is not a spending cap. It records the model settings actually sent; if they differ from the ones you asked for, it marks the run as not comparable. Send all model calls through `httpx`.

## Rules

- Register new tools in both `interactive.py` and `evaluation/evaluate.py`. Do not change how the evaluator scores.
- Do not hard-code questions, answers or reference SQL, and do not let the agent read the evaluation files.
- The ten example questions are for development. You will be scored on new questions as well.

## Submit

Commit your code and tests to this repository, with a short `SUBMISSION.md`: time spent, commands, model and settings, before/after results, cost, one remaining failure and your next experiment, and how you used AI. AI tools are allowed; you must be able to explain and change your code in the review. Do not publish your solution. Licence terms for the included code are in `starter/LICENSE`.

**Scoring:** query correctness 30%, schema, data and guidance tools 25%, evaluation and non-overfitting 20%, failure handling and reproducibility 10%, code clarity 10%, communication and ownership 5%.
