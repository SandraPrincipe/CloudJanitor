# CloudJanitor
cloud application that scans, label, display, and terminate possible flagged EC2 instances. 

# CloudJanitor

A serverless AWS cost-governance and automated resource cleanup dashboard built for **CS446: Introduction to Cloud Computing** (`us-east-1`).

## Overview
CloudJanitor continuously monitors active EC2 instances and unattached EBS volumes, applies tag-based guardrails (`CloudJanitor=keep` vs. `CloudJanitor=temp`), estimates hourly burn and monthly waste, and supports safe batch termination of flagged resources.

## Repository Structure
- `README.md` — Project overview, architecture details, and setup notes
- `index.html` — Static frontend dashboard UI (hosted on Amazon S3)
- `lambda_function.py` — AWS Lambda backend (`CloudJanitorFunction`) for scanning, tagging guardrails, cost calculation, termination, and DynamoDB logging *(rename if your `.py` file uses a different filename)*

## AWS Architecture (`us-east-1`)
- **Frontend:** Amazon S3 (`cloudjanitor-ui`) serving `index.html` with a 30-second auto-refresh toggle
- **API Layer:** Amazon API Gateway (`cb0f51l6a9`) routing scan, history, and terminate HTTP requests
- **Compute:** AWS Lambda (`CloudJanitorFunction`, Python)
- **Database:** Amazon DynamoDB (`CloudJanitorTable`) storing scan snapshots and termination history
- **Automation & Security:** Amazon EventBridge (`CloudJanitorScanSchedule` running at `rate(1 minute)`) and least-privilege IAM roles

## Tag Guardrails & Safety Controls
- **`CloudJanitor=keep`:** Marked as `protected` and excluded from automated or batch termination
- **`CloudJanitor=temp`:** Marked as `flagged` and eligible for cleanup when **Terminate Flagged** is triggered
- **`Dry Run` (`true` / `false`):** When `true`, scans and logs simulated actions without deleting AWS resources; live EC2 termination and EBS deletion require `Dry Run` set to `false`

## Usage
1. Deploy `lambda_function.py` to **AWS Lambda** (`CloudJanitorFunction`) in `us-east-1` with environment variables `TABLE_NAME=CloudJanitorTable` and `DRY_RUN=true` (or `false` for live cleanup).
2. Connect API Gateway (`cb0f51l6a9`) and EventBridge (`CloudJanitorScanSchedule`, `rate(1 minute)`) to `CloudJanitorFunction`.
3. Host `index.html` in Amazon S3 (`cloudjanitor-ui`) configured with your API Gateway endpoint URL.
4. Open the dashboard in a browser, enable **Auto-refresh (30s)**, and click **Terminate Flagged** when ready to clean up flagged resources.
