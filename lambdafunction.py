from decimal import Decimal, ROUND_HALF_UP
import json
import os
import uuid
from datetime import datetime, timezone
import boto3

HOURS_PER_MONTH = Decimal("730")

#intializes cost / hour of EC2 instances
EC2_HOURLY_RATES = {
    "t2.micro": Decimal("0.0116"),
    "t3.micro": Decimal("0.0104"),
    "t3.small": Decimal("0.0208"),
    "t3.medium": Decimal("0.0416"),
    "m5.large": Decimal("0.096"),
    "c5.large": Decimal("0.085"),
}

#initializes cost / GB of EBS 
EBS_MONTHLY_PER_GB = {
    "gp3": Decimal("0.08"),
    "gp2": Decimal("0.10"),
    "io1": Decimal("0.125"),
    "st1": Decimal("0.045"),
    "sc1": Decimal("0.015"),
}

#rounding decimal to the tenth
def q_money(val: Decimal, places: str = "0.01") -> Decimal:
    return val.quantize(Decimal(places), rounding=ROUND_HALF_UP)

#lookup hourly rate of an instance type
def estimate_ec2_hourly(instance_type: str) -> Decimal:
    return EC2_HOURLY_RATES.get(instance_type, Decimal("0.0208"))

#lookup cost of EBS instance by GB used
def estimate_ebs_monthly(volume_type: str, size_gb: int) -> Decimal:
    rate = EBS_MONTHLY_PER_GB.get(volume_type, Decimal("0.08"))
    return q_money(rate * Decimal(max(int(size_gb or 0), 0)), "0.01")

#calculates hours in decimals 
def elapsed_hours_decimal(start_dt, now_dt) -> Decimal:
    if not start_dt:
        return Decimal("0.0")
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    hours = max(
        Decimal(str((now_dt - start_dt).total_seconds())) / Decimal("3600"),
        Decimal("0"),
    )
    return hours.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)

#parse JSON request from the Gateway events
def parse_body(event: dict) -> dict:
    raw_body = event.get("body") if isinstance(event, dict) else None
    if not raw_body:
        return {}
    if isinstance(raw_body, dict):
        return raw_body
    try:
        return json.loads(raw_body)
    except (json.JSONDecodeError, TypeError):
        return {}

#build JSON response from the request
def json_response(payload: dict, status_code: int = 200) -> dict:
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
        },
        "body": json.dumps(payload, default=str),
    }

#loads past termination instances from dynamoDB
def fetch_termination_history(table, limit: int = 25) -> list:
    resp = table.scan()
    items = resp.get("Items", [])
    while "LastEvaluatedKey" in resp:
        resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))

    history_items = [
        item for item in items
        if item.get("action") == "terminate"
        or int(item.get("terminated_count") or 0) > 0
        or len(item.get("terminated") or []) > 0
    ]
    history_items.sort(
        key=lambda x: str(x.get("timestamp") or x.get("scanned_at") or ""),
        reverse=True,
    )

    trimmed = []
    for item in history_items[:limit]:
        trimmed.append({
            "scan_id": item.get("scan_id"),
            "timestamp": item.get("timestamp") or item.get("scanned_at"),
            "dry_run": bool(item.get("dry_run", True)),
            "terminated_count": int(item.get("terminated_count") or 0),
            "terminated": item.get("terminated") or [],
            "terminated_instances": item.get("terminated_instances") or [],
            "deleted_volumes": item.get("deleted_volumes") or [],
            "terminated_details": item.get("terminated_details") or [],
            "skipped": item.get("skipped") or [],
            "skipped_count": int(item.get("skipped_count") or 0),
        })
    return trimmed

#main handler for requests and scheduled scans
def lambda_handler(event, context):
    event = event or {}
    region = os.environ.get("AWS_REGION", "us-east-1")
    table_name = os.environ.get("TABLE_NAME", "CloudJanitorTable")
    env_dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"
  #checks if execution came from EventBridge
    is_eventbridge_schedule = (
        isinstance(event, dict)
        and "requestContext" not in event
        and "httpMethod" not in event
        and "rawPath" not in event
    )

    http_info = event.get("requestContext", {}).get("http", {})
    method = (http_info.get("method") or event.get("httpMethod") or "GET").upper()
    raw_path = (event.get("rawPath") or event.get("path") or "/api/scan").lower()
    query_params = event.get("queryStringParameters") or {}
    body = {} if is_eventbridge_schedule else parse_body(event)

    dynamodb = boto3.resource("dynamodb", region_name=region)
    table = dynamodb.Table(table_name)

    is_history_request = (
        not is_eventbridge_schedule
        and method == "GET"
        and ("/history" in raw_path or str(query_params.get("history", "")).lower() in ("1", "true"))
    )
    if is_history_request:
        try:
            history = fetch_termination_history(table)
            return json_response({"history": history, "count": len(history)})
        except Exception as exc:
            return json_response({"error": f"Failed to load history: {exc}"}, status_code=500)

    is_terminate_action = (not is_eventbridge_schedule) and ((method == "POST") or ("terminate" in raw_path))

    if "dry_run" in body and isinstance(body["dry_run"], bool):
        dry_run = body["dry_run"]
    else:
        dry_run = env_dry_run

    ec2 = boto3.client("ec2", region_name=region)

    now = datetime.now(timezone.utc)
    resources = []
    candidate_instance_ids = []
    candidate_volume_ids = []
    skipped_ids = []

    # 1. Scan active (non-terminated, non-shutting-down) EC2 instances
    reservations = ec2.describe_instances().get("Reservations", [])
    for res in reservations:
        for inst in res.get("Instances", []):
            state = inst.get("State", {}).get("Name", "unknown")
            if state in ("terminated", "shutting-down"):
                continue

            inst_id = inst["InstanceId"]
            inst_type = inst.get("InstanceType", "unknown")
            tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
            tag_name = (tags.get("Name") or "").strip()
            display_name = tag_name if tag_name else inst_id

            tag_val = str(tags.get("CloudJanitor") or "").strip().lower()
            is_protected = tag_val == "keep"
            is_flagged = (state in ("running", "stopped")) and (not is_protected) and (tag_val == "temp")

            if is_protected:
                skipped_ids.append(inst_id)
            elif is_flagged:
                candidate_instance_ids.append(inst_id)

            guardrail_label = "protected" if is_protected else "flagged"

            hourly = (
                q_money(estimate_ec2_hourly(inst_type), "0.00001")
                if state == "running"
                else Decimal("0.00000")
            )
            monthly = q_money(hourly * HOURS_PER_MONTH, "0.01")

            hours_running = elapsed_hours_decimal(inst.get("LaunchTime"), now)

            resources.append({
                "id": inst_id,
                "name": display_name,
                "spec": inst_type,
                "service": "EC2",
                "state": state,
                "hours_running": hours_running,
                "uptime": f"{hours_running} hrs",
                "hourly_rate": hourly,
                "hourly_cost": hourly,
                "monthly_est": monthly,
                "monthly_cost": monthly,
                "protected": is_protected,
                "flagged": is_flagged,
                "guardrail": guardrail_label,
            })

    # 2. Scan unattached ("available") EBS volumes
    volumes = ec2.describe_volumes(
        Filters=[{"Name": "status", "Values": ["available"]}]
    ).get("Volumes", [])

    for vol in volumes:
        vol_id = vol["VolumeId"]
        vol_type = vol.get("VolumeType", "gp3")
        size_gb = int(vol.get("Size", 0))
        tags = {t["Key"]: t["Value"] for t in vol.get("Tags", [])}
        tag_name = (tags.get("Name") or "").strip()
        display_name = tag_name if tag_name else vol_id

        tag_val = str(tags.get("CloudJanitor") or "").strip().lower()
        is_protected = tag_val == "keep"
        is_flagged = (not is_protected) and (tag_val == "temp")

        if is_protected:
            skipped_ids.append(vol_id)
        elif is_flagged:
            candidate_volume_ids.append(vol_id)

        guardrail_label = "protected" if is_protected else "flagged"

        monthly = estimate_ebs_monthly(vol_type, size_gb)
        hourly = q_money(monthly / HOURS_PER_MONTH, "0.00001")

        create_time = vol.get("CreateTime")
        if create_time:
            vol_hours = elapsed_hours_decimal(create_time, now)
            ebs_runtime = f"{vol_hours} hrs (unattached)"
        else:
            ebs_runtime = "unattached"

        resources.append({
            "id": vol_id,
            "name": display_name,
            "spec": f"{size_gb}GB {vol_type}",
            "service": "EBS",
            "state": "available",
            "hours_running": ebs_runtime,
            "uptime": ebs_runtime,
            "hourly_rate": hourly,
            "hourly_cost": hourly,
            "monthly_est": monthly,
            "monthly_cost": monthly,
            "protected": is_protected,
            "flagged": is_flagged,
            "guardrail": guardrail_label,
        })

    requested_ids = body.get("resource_ids")
    if isinstance(requested_ids, list) and requested_ids:
        allowed_set = set(requested_ids)
        candidate_instance_ids = [i for i in candidate_instance_ids if i in allowed_set]
        candidate_volume_ids = [v for v in candidate_volume_ids if v in allowed_set]

    terminated_instances = []
    deleted_volumes = []

  #terminate will be ran if envoked and dry_run = false
    if is_terminate_action and not dry_run:
        if candidate_instance_ids:
            ec2.terminate_instances(InstanceIds=candidate_instance_ids)
            terminated_instances = candidate_instance_ids
        for vol_id in candidate_volume_ids:
            ec2.delete_volume(VolumeId=vol_id)
            deleted_volumes.append(vol_id)

    terminated_all = terminated_instances + deleted_volumes

  #collect all information from the terminated resources
    resource_by_id = {r["id"]: r for r in resources}
    terminated_details = [] #empty list
    for rid in terminated_all:
        meta = resource_by_id.get(rid, {})
        terminated_details.append({
            "id": rid,
            "name": meta.get("name") or rid,
            "service": meta.get("service") or ("EBS" if rid.startswith("vol-") else "EC2"),
            "hours_running": meta.get("hours_running", "N/A"),
        })

    flagged_items = [r for r in resources if r["flagged"]]
    protected_items = [r for r in resources if r["protected"]]
  #for EC2 instance
    hourly_burn = q_money(
        sum((r["hourly_rate"] for r in flagged_items), Decimal("0.0000")),
        "0.0001",
    )#for EBS
    monthly_cost = q_money(
        sum((r["monthly_est"] for r in flagged_items), Decimal("0.01")) if flagged_items else Decimal("0.00"),
        "0.01",
    )

  #displayed the summary information
    summary = {
        "flagged_count": len(flagged_items),
        "protected_count": len(protected_items),
        "hourly_burn": hourly_burn,
        "monthly_cost": monthly_cost,
        "projected_monthly_waste": monthly_cost,
        "potential_savings": monthly_cost,
        "action": "terminate" if is_terminate_action else "scan",
        "terminated_count": len(terminated_all),
    }

  #saving summary information to the dynamoDB
    now_iso = now.isoformat()
    scan_id = str(uuid.uuid4())
    record = {
        "scan_id": scan_id,
        "timestamp": now_iso,
        "scanned_at": now_iso,
        "mode": "cloud",
        "trigger": "eventbridge" if is_eventbridge_schedule else "http",
        "action": "terminate" if is_terminate_action else "scan",
        "dry_run": dry_run,
        "memory_mb": int(context.memory_limit_in_mb) if context else 128,
        "total_active_instances": sum(1 for r in resources if r["id"].startswith("i-")),
        "candidate_count": len(candidate_instance_ids) + len(candidate_volume_ids),
        "skipped_count": len(skipped_ids),
        "terminated_count": len(terminated_all),
        "candidates": candidate_instance_ids + candidate_volume_ids,
        "skipped": skipped_ids,
        "terminated": terminated_all,
        "terminated_instances": terminated_instances,
        "deleted_volumes": deleted_volumes,
        "terminated_details": terminated_details,
        "summary": summary,
        "resources": resources,
    }

    table.put_item(Item=record)
    return json_response(record)
