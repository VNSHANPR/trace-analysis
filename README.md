# Remote Trace Analysis with Databricks SDK

Analyzes MLflow experiment traces for systematic quality issues using a Foundation Model
via the Databricks SDK. No Spark or SQL warehouse needed.

## Usage

```bash
# Authenticate (if not already done)
databricks auth login --host https://your-workspace.cloud.databricks.com

# Run
python trace_analysis.py

# With custom experiment ID and save report
python trace_analysis.py --experiment-id 1234567890 --output report.md
```

## Output

[`report.md`](report.md) is a sample report produced by this script — 30 traces analyzed,
grouped into systematic issues by root cause with severity, category, and affected traces.
