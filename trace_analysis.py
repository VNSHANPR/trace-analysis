#!/usr/bin/env python3
"""
Remote Trace Analysis with Databricks SDK

Analyzes MLflow experiment traces for systematic quality issues using
a Foundation Model via the Databricks SDK. No Spark or SQL warehouse needed.

Usage:
    # Authenticate (if not already done)
    databricks auth login --host https://your-workspace.cloud.databricks.com

    # Run
    python trace_analysis.py

    # With custom experiment ID and save report
    python trace_analysis.py --experiment-id 1234567890 --output report.md
"""

import argparse
import json
import sys
from datetime import datetime

import requests
from databricks.sdk import WorkspaceClient


# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_EXPERIMENT_ID = "3019202809116494"
MODEL_ENDPOINT = "databricks-meta-llama-3-3-70b-instruct"
MAX_TRACES = 50
MAX_TRACES_TO_ANALYZE = 30  # Limit sent to LLM for token budget


# ─────────────────────────────────────────────────────────────────────────────
# Trace fetching via REST API (bypasses MLflow artifact store auth issues)
# ─────────────────────────────────────────────────────────────────────────────
def fetch_traces_via_rest(host, headers, experiment_id, max_results=50):
    """
    Fetch traces using the MLflow REST API directly.
    Avoids the artifact-store credential exchange that fails with OAuth.
    Returns a list of trace info dicts with metadata (includes inputs/outputs).
    """
    url = f"{host}/api/2.0/mlflow/traces"
    params = {
        "experiment_ids": experiment_id,
        "max_results": max_results,
    }
    resp = requests.get(url, headers=headers, params=params)
    resp.raise_for_status()
    data = resp.json()
    return data.get("traces", [])


def fetch_single_trace(host, headers, trace_id):
    """
    Fetch a single trace's full data (including spans) via REST API.
    """
    url = f"{host}/api/2.0/mlflow/traces/{trace_id}"
    resp = requests.get(url, headers=headers)
    resp.raise_for_status()
    return resp.json()


# ─────────────────────────────────────────────────────────────────────────────
# Trace extraction
# ─────────────────────────────────────────────────────────────────────────────
def extract_trace_summary(trace_info):
    """Extract user input, agent output, and assessments from REST API trace data."""
    user_input = ""
    agent_output = ""

    # Build metadata dict from the list of {key, value} entries
    request_metadata = {}
    for meta in trace_info.get("request_metadata", []):
        request_metadata[meta.get("key", "")] = meta.get("value", "")

    # Prefer the clean preview fields (mlflow.trace.request / mlflow.trace.response)
    user_input = request_metadata.get("mlflow.trace.request", "")
    agent_output = request_metadata.get("mlflow.trace.response", "")

    # Fallback: parse full structured inputs if previews are empty
    if not user_input:
        trace_inputs_str = request_metadata.get("mlflow.traceInputs", "")
        if trace_inputs_str:
            try:
                trace_inputs = json.loads(trace_inputs_str)
                if isinstance(trace_inputs, dict):
                    request = trace_inputs.get("request", trace_inputs)
                    if isinstance(request, dict):
                        input_msgs = request.get("input", [])
                        if isinstance(input_msgs, list):
                            for msg in input_msgs:
                                if isinstance(msg, dict) and msg.get("role") == "user":
                                    user_input = str(msg.get("content", ""))
                                    break
            except (json.JSONDecodeError, TypeError):
                user_input = trace_inputs_str[:500]

    if not agent_output:
        trace_outputs_str = request_metadata.get("mlflow.traceOutputs", "")
        if trace_outputs_str:
            try:
                trace_outputs = json.loads(trace_outputs_str)
                if isinstance(trace_outputs, dict):
                    output_items = trace_outputs.get("output", [])
                    if isinstance(output_items, list):
                        for item in output_items:
                            if isinstance(item, dict) and item.get("type") == "message":
                                content_list = item.get("content", [])
                                if isinstance(content_list, list):
                                    for c in content_list:
                                        if isinstance(c, dict) and c.get("type") == "output_text":
                                            agent_output = c.get("text", "")[:1500]
                                            break
            except (json.JSONDecodeError, TypeError):
                agent_output = trace_outputs_str[:1500]

    # Get status, duration, and ID using correct field names from REST API
    status = trace_info.get("status", "UNKNOWN")
    duration_ms = trace_info.get("execution_time_ms")
    trace_id = trace_info.get("request_id", "")

    return {
        "trace_id": trace_id,
        "status": status,
        "duration_ms": duration_ms,
        "user_input": user_input[:500],
        "agent_output": agent_output[:1500],
        "assessments": {},
    }


# ─────────────────────────────────────────────────────────────────────────────
# Analysis
# ─────────────────────────────────────────────────────────────────────────────
def build_analysis_prompt(trace_summaries, max_traces):
    """Build the LLM prompt with serialized trace data."""
    trace_text_blocks = []
    for i, ts in enumerate(trace_summaries[:max_traces]):
        block = f"""--- TRACE {i + 1} ---
Trace ID: {ts['trace_id']}
Status: {ts['status']}
Duration: {ts['duration_ms']}ms
User Input: {ts['user_input']}
Agent Output: {ts['agent_output'][:800]}
Assessments: {json.dumps(ts['assessments'], indent=None)}
"""
        trace_text_blocks.append(block)

    all_traces_text = "\n".join(trace_text_blocks)

    return f"""Analyze these traces for systematic issues. Cover response quality \
(correctness, relevance, adherence to instructions, safety) as well as errors and latency. \
A trace can complete without errors and still be low quality — inspect the actual inputs and \
outputs, do not judge on status alone. Report the most important issues grouped by root cause.

For each issue found, report:
- Issue Name (short, specific)
- Severity: High / Medium / Low
- Category: Correctness | Relevance | Adherence | Safety | Execution | Latency
- Description: What is happening from the user's perspective
- Root Cause: The specific component or behavior responsible
- Affected Traces: List trace numbers affected
- Trace Count: How many traces impacted

Here are the traces:

{all_traces_text}
"""


def call_llm(host, headers, prompt, model_endpoint):
    """Call the Foundation Model via REST API (avoids SDK type issues)."""
    url = f"{host}/serving-endpoints/{model_endpoint}/invocations"
    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an expert AI/ML engineer analyzing agent traces for "
                    "quality issues. Output your analysis as well-structured Markdown."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 4096,
    }
    resp = requests.post(url, headers=headers, json=payload)
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"]


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="Analyze MLflow traces for quality issues")
    parser.add_argument(
        "--experiment-id",
        default=DEFAULT_EXPERIMENT_ID,
        help=f"MLflow experiment ID (default: {DEFAULT_EXPERIMENT_ID})",
    )
    parser.add_argument(
        "--model",
        default=MODEL_ENDPOINT,
        help=f"Model serving endpoint name (default: {MODEL_ENDPOINT})",
    )
    parser.add_argument(
        "--max-traces",
        type=int,
        default=MAX_TRACES,
        help=f"Max traces to retrieve (default: {MAX_TRACES})",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Save report to this file path (e.g., report.md)",
    )
    args = parser.parse_args()

    # --- Initialize Databricks SDK (uses `databricks auth login` credentials) ---
    print("Initializing Databricks SDK...")
    w = WorkspaceClient()
    host = w.config.host.rstrip("/")
    auth_headers = w.config.authenticate()  # Resolves OAuth token
    print(f"  Connected to: {host}")
    print(f"  User: {w.current_user.me().user_name}")

    # --- Pull traces via REST API (bypasses MLflow artifact store) ---
    print(f"\nPulling traces from experiment {args.experiment_id}...")
    trace_infos = fetch_traces_via_rest(
        host=host,
        headers=auth_headers,
        experiment_id=args.experiment_id,
        max_results=args.max_traces,
    )

    print(f"  Retrieved: {len(trace_infos)} traces")
    if trace_infos:
        statuses = [t.get("status", "?") for t in trace_infos]
        status_counts = {}
        for s in statuses:
            status_counts[s] = status_counts.get(s, 0) + 1
        print(f"  Status distribution: {status_counts}")

        durations = [t.get("execution_time_ms") for t in trace_infos if t.get("execution_time_ms")]
        if durations:
            print(f"  Avg duration: {sum(durations) / len(durations):.0f}ms")

    # --- Extract content ---
    print("\nExtracting trace content...")
    trace_summaries = [extract_trace_summary(t) for t in trace_infos]
    print(f"  Extracted {len(trace_summaries)} summaries")

    # Show a sample
    if trace_summaries:
        sample = trace_summaries[0]
        print(f"  Sample input: {sample['user_input'][:80]}...")
        print(f"  Sample output: {sample['agent_output'][:80]}...")

    # --- Build prompt and call LLM ---
    n_analyze = min(len(trace_summaries), MAX_TRACES_TO_ANALYZE)
    print(f"\nAnalyzing {n_analyze} traces with {args.model}...")
    prompt = build_analysis_prompt(trace_summaries, MAX_TRACES_TO_ANALYZE)
    report = call_llm(host, auth_headers, prompt, args.model)
    print(f"  Report generated ({len(report)} chars)")

    # --- Output ---
    print("\n" + "=" * 80)
    print("SYSTEMATIC TRACE ANALYSIS REPORT")
    print("=" * 80 + "\n")
    print(report)

    # Save to file if requested
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write("# Trace Analysis Report\n")
            f.write(f"Generated: {datetime.now().isoformat()}\n")
            f.write(f"Experiment: {args.experiment_id}\n")
            f.write(f"Traces analyzed: {n_analyze}\n\n")
            f.write(report)
        print(f"\nReport saved to: {args.output}")


if __name__ == "__main__":
    main()
