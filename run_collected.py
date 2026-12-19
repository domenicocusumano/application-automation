"""
Two-phase pipeline glue.

Scrapers run with COLLECT_ONLY_FILE set write their final candidate list to that
path (via dump_candidates) instead of building resumes. The /run endpoint runs
every enabled scraper that way, then runs this module once, which merges the
files and hands the combined list to resume_pipeline.run_pipeline in one pass.

Usage: python3 run_collected.py <candidates.json> [<candidates.json> ...]
"""
import json
import os
import sys


def collect_only_path():
    return os.environ.get("COLLECT_ONLY_FILE") or None


def dump_candidates(candidates, source):
    path = collect_only_path()
    for job in candidates:
        job["_source"] = source
    with open(path, "w", encoding="utf-8") as f:
        json.dump(candidates, f, default=str)
    print(f"[{source}] Saved {len(candidates)} candidates for the combined resume pass.")


def _key(job):
    return ((job.get("company") or "").strip().lower(),
            (job.get("title") or "").strip().lower())


def main(paths):
    jobs, seen = [], set()
    for p in paths:
        try:
            batch = json.load(open(p, encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            continue
        for job in batch:
            k = _key(job)
            if k in seen:
                print(f"Skipping cross-site duplicate: {job.get('title')} @ {job.get('company')}")
                continue
            seen.add(k)
            jobs.append(job)

    if not jobs:
        print("No candidates collected from any source — nothing to score.")
        return

    print(f"\nCombined candidates from all sources: {len(jobs)}\n")

    def resolve(job, pw):
        if job.get("_source") == "indeed":
            from indeed_scraper import resolve_apply_url
            return resolve_apply_url(job, pw)
        return None

    from resume_pipeline import run_pipeline
    run_pipeline(jobs, resolve_apply_url=resolve)


if __name__ == "__main__":
    main(sys.argv[1:])
