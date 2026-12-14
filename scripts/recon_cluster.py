"""Reconnaissance script 5: cluster the 500 marketing_requests questions via an LLM with disk sha256 caching."""
import csv
import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from pathlib import Path

import httpx
from dotenv import load_dotenv

CACHE_DIR = Path("scripts/.recon_cache")
OUT_JSON = Path("scripts/recon_taxonomy.json")

TAXONOMY_LABELS = [
    "cost_per_outcome",
    "max_confirmed_outcomes",
    "net_value",
    "test_pricing_or_deadline",
    "creative_edit_or_new_brief",
    "peer_benchmark",
    "language_or_localization",
    "pending_or_cutoff_trap",
    "cap_or_capacity_binding",
    "ab_test_interpretation",
    "zero_outcome_or_fallback",
    "visual_or_video_inspection",
]


def _sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def call_llm_cached(provider: str, model: str, api_key: str, base_url: str, prompt: str) -> dict:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = _sha256(json.dumps({"provider": provider, "model": model, "prompt": prompt}, sort_keys=True))
    cache_file = CACHE_DIR / f"{key}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text(encoding="utf-8"))

    for attempt in range(4):
        try:
            if provider == "gemini":
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
                body = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
                }
                resp = httpx.post(url, json=body, timeout=45.0)
                resp.raise_for_status()
                data = resp.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"]
            else:
                url = f"{base_url.rstrip('/')}/chat/completions"
                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                body = {
                    "model": model,
                    "temperature": 0.0,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "user", "content": prompt}],
                }
                resp = httpx.post(url, headers=headers, json=body, timeout=45.0)
                resp.raise_for_status()
                data = resp.json()
                text = data["choices"][0]["message"]["content"]
            parsed = json.loads(text)
            cache_file.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
            return parsed
        except Exception as exc:
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError("unreachable")


def main() -> None:
    load_dotenv()
    provider = os.getenv("LLM_PROVIDER", "").strip().lower()
    model = os.getenv("AGENT_MODEL") or os.getenv("LLM_MODEL") or ""
    if not provider:
        if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
            provider = "gemini"
        elif os.getenv("OPENAI_API_KEY"):
            provider = "openai"
        elif os.getenv("OPENROUTER_API_KEY"):
            provider = "openrouter"

    api_key = (
        os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("OPENROUTER_API_KEY")
        or ""
    )
    base_url = os.getenv("OPENAI_BASE_URL") or (
        "https://openrouter.ai/api/v1" if provider == "openrouter" else "https://api.openai.com/v1"
    )

    if not api_key or not model:
        print("BLOCKED: Missing API key or model env var (.env). Set GEMINI_API_KEY/OPENAI_API_KEY/OPENROUTER_API_KEY and AGENT_MODEL (or LLM_MODEL).")
        raise SystemExit(2)

    with open("dataset/marketing_requests.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    all_results = []
    batch_size = 25
    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        items = [
            {
                "case_id": r["case_id"],
                "objective": r["objective"],
                "has_outcome_value": bool(r["outcome_value_usd"]),
                "question": r["question"],
            }
            for r in batch
        ]
        prompt = (
            "Classify each marketing request into a primary_type and a list of applicable tags from:\n"
            f"{json.dumps(TAXONOMY_LABELS)}\n"
            "Return JSON object: {\"items\": [{\"case_id\": str, \"primary_type\": str, \"tags\": [str]}]}.\n"
            f"Requests:\n{json.dumps(items, ensure_ascii=False)}"
        )
        res = call_llm_cached(provider, model, api_key, base_url, prompt)
        all_results.extend(res.get("items", []))

    OUT_JSON.write_text(json.dumps(all_results, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

    tag_counts = Counter()
    tag_examples = defaultdict(list)
    by_id = {r["case_id"]: r["question"] for r in rows}
    for item in all_results:
        for t in set(item.get("tags", [])) | {item.get("primary_type", "")}:
            if not t:
                continue
            tag_counts[t] += 1
            if len(tag_examples[t]) < 2:
                tag_examples[t].append((item["case_id"], by_id.get(item["case_id"], "")[:120]))

    print("LLM TAXONOMY COUNTS:")
    for t, c in tag_counts.most_common():
        print(f"  {t}: {c} | examples={tag_examples[t]}")


if __name__ == "__main__":
    main()
