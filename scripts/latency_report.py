"""Print the README latency table (Markdown) from real calls in the database.

    docker compose exec api python -m scripts.latency_report [call_id ...]
"""

import math
import os
import statistics
import sys

import psycopg

# (column, start mark, end mark). The first four add up to the total.
STAGES = [
    ("Speech end → STT final", "user_stopped_at", "stt_final_at"),
    ("STT final → LLM first token", "stt_final_at", "llm_first_token_at"),
    ("LLM first token → TTS first audio", "llm_first_token_at", "tts_first_audio_at"),
    ("TTS first audio → published", "tts_first_audio_at", "audio_published_at"),
    ("**Total**", "user_stopped_at", "audio_published_at"),
    ("_Turn-detection wait (part of column 2)_", "stt_final_at", "llm_started_at"),
]


def percentile(values: list[int], p: float) -> int:
    """Nearest-rank percentile: always a value that was actually measured."""
    return sorted(values)[max(0, math.ceil(p * len(values)) - 1)]


def main() -> None:
    call_ids = sys.argv[1:] or None
    columns = ", ".join(
        f"round(extract(epoch FROM ({end} - {start})) * 1000)::int" for _, start, end in STAGES
    )
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        rows = conn.execute(
            f"""SELECT call_id, {columns} FROM turn_latencies
                 WHERE %(ids)s::uuid[] IS NULL OR call_id = ANY(%(ids)s::uuid[])
                 ORDER BY user_stopped_at NULLS LAST""",
            {"ids": call_ids},
        ).fetchall()

    complete = [row for row in rows if all(value is not None for value in row[1:])]
    print(f"{len(complete)} complete turns, {len(rows) - len(complete)} incomplete ", end="")
    print("(for example, interrupted before any audio). All times in ms.\n")
    if not complete:
        return

    print("| Turn | Call | " + " | ".join(name for name, _, _ in STAGES) + " |")
    print("|---|---|" + "---:|" * len(STAGES))
    for number, row in enumerate(complete, 1):
        print(f"| {number} | `{str(row[0])[:8]}` | " + " | ".join(map(str, row[1:])) + " |")
    by_stage = list(zip(*(row[1:] for row in complete)))
    medians = [str(round(statistics.median(values))) for values in by_stage]
    p95s = [str(percentile(list(values), 0.95)) for values in by_stage]
    print("| **Median** | | " + " | ".join(medians) + " |")
    print("| **p95** | | " + " | ".join(p95s) + " |")


if __name__ == "__main__":
    main()
