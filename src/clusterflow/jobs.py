"""Snapshot transfer, guarded Slurm operations and verifiable result retrieval."""

import csv
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import uuid

from .snapshot import expand, verify
from .storage import FlowError, digest, execution_path, lock, record, relative_path, save_record
from .naming import execution_comment, recorded_job_name


def checked(remote, arguments):
    code, output, _ = remote.exec(arguments)
    if code:
        raise FlowError(f"Remote {arguments[0]} failed (exit {code}); no success assumed.")
    return output


def resources(remote):
    output = checked(remote, ["sinfo", "-N", "-h", "-o", "%N|%P|%t|%c|%m|%G"])
    return [dict(zip(("node", "partition", "state", "cpus", "memory_mb", "gres"), row.split("|"))) for row in output.splitlines() if row.strip()]


def gpu_capacity(gres, gpu_type=None):
    """Configured whole-device capacity, not current availability or VRAM."""
    total = 0
    for match in re.finditer(r"(?:^|,)gpu(?::([^:,()]+))?:(\d+)(?:\([^)]*\))?", gres or ""):
        if gpu_type is None or match.group(1) == gpu_type:
            total += int(match.group(2))
    return total


def inspect_resources(remote, config):
    rows = resources(remote)
    partition = config.get("partition")
    nodes = config.get("nodelist")
    candidates = [row for row in rows if (not partition or row.get("partition", "").rstrip("*") == partition)]
    if nodes:
        if any(c in nodes for c in "[],"):
            raise FlowError("First beta accepts a single literal nodelist node; leave it unset for scheduler selection.")
        candidates = [row for row in candidates if row.get("node") == nodes]
    healthy = [row for row in candidates if not any(bad in row.get("state", "").lower() for bad in ("down", "drain", "fail", "maint", "resv", "unk"))]
    cpus_per_task = config.get("cpus_per_task", 1)
    node_count = config.get("nodes")
    tasks = config.get("tasks", node_count or 1)
    memory = config.get("memory_mb", 0)
    healthy = [row for row in healthy if int(row.get("cpus", "0")) >= cpus_per_task and int(row.get("memory_mb", "0")) >= memory]
    if config.get("gpus_per_node"):
        healthy = [row for row in healthy if gpu_capacity(row.get("gres"), config.get("gpu_type")) >= config["gpus_per_node"]]
    # A task's CPUs must fit on one node. Count whole task slots on distinct
    # nodes in one partition; multiplying one node's capacity invents nodes
    # and rejects valid heterogeneous allocations.
    partitions = {}
    for row in healthy:
        partitions.setdefault(row.get("partition", "").rstrip("*"), {}).setdefault(row["node"], row)
    suitable = []
    for members in partitions.values():
        slots = sorted((int(row["cpus"]) // cpus_per_task for row in members.values()), reverse=True)
        if len(slots) < (node_count or 1) or sum(slots[:node_count]) < tasks:
            continue
        suitable.extend(members.values())
    if not suitable:
        raise FlowError("No healthy node set matches configured partition/node/CPU/memory/GPU capacity. No submission was made; inspect resources before submitting.")
    return suitable


def preview(project, data):
    manifest = verify(project, data)
    return {"execution_id": data["execution_id"], "label": data.get("label"), "job_name": job_name(data), "remote_code": data["remote_code"], "remote_run": data["remote_run"], "files": list(manifest["files"]), "bytes": sum(info["size"] for info in manifest["files"].values()), "deletions": [], "shared_tree_overwrites": False, "code_mode": data.get("code_mode", "snapshot"), "remote_input": input_location(data), "source_frozen": data.get("code_mode") != "remote"}


def sync(project, data, remote):
    manifest = verify(project, data)
    if data.get("code_mode") == "remote":
        return sync_inputs(project, data, remote)
    root = str(PurePosixPath(data["remote_code"]).parent)
    owner = (data["manifest_sha256"] + "\n").encode()
    marker = root + "/SNAPSHOT_SHA256"
    if remote.exists(root):
        if not remote.exists(marker) or remote.read(marker) != owner:
            raise FlowError("Remote artifact already exists without matching ownership; refusing to overwrite.")
    else:
        remote.mkdirs(root)
        remote.write(marker, owner)
    source = execution_path(project, data["execution_id"]) / "source"
    for rel, info in manifest["files"].items():
        target = data["remote_code"] + "/" + rel
        if remote.exists(target):
            if digest(remote.read(target)) != info["sha256"]:
                raise FlowError(f"Remote snapshot conflict: {rel}; no file was overwritten.")
        else:
            remote.write(target, (source / rel).read_bytes(), mode=0o555 if info["executable"] else 0o444)
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode()
    if not remote.exists(root + "/manifest.json"):
        remote.write(root + "/manifest.json", manifest_bytes, mode=0o444)
    elif remote.read(root + "/manifest.json") != manifest_bytes:
        raise FlowError("Remote manifest conflicts with the local checked artifact.")
    remote.seal(data["remote_code"])
    if not remote.exists(root + "/READY"):
        remote.write(root + "/READY", owner, mode=0o444)
    data["state"] = "SYNCED"
    save_record(project, data, "synced")
    return data


def input_location(data):
    return (data["remote_run"] + "/inputs/" if data.get("code_mode") == "remote" else data["remote_code"] + "/") + data["input"]


def remote_identity(remote, code):
    # Evidence only: mutable/untracked files are not a reproducible source snapshot.
    result = {}
    for label, args in (("commit", ["rev-parse", "HEAD"]), ("status", ["status", "--short"]), ("diff", ["diff", "--binary", "HEAD"])):
        command = ["bash", "-c", 'set -o pipefail; git -C "$1" diff --binary HEAD | sha256sum', "clusterflow-identity", code] if label == "diff" else ["git", "-C", code, *args]
        status, out, err = remote.exec(command)
        result[label] = {"exit_code": status, "sha256": digest(out.encode())} if label == "diff" else {"exit_code": status, "output": out}
    return result


def verify_required_source(project, data, remote):
    manifest = verify(project, data)
    selected = manifest.get("required_source", {})
    mismatches = []
    for rel, expected in selected.items():
        path = data["remote_code"] + "/" + rel
        if not remote.exists(path) or digest(remote.read(path)) != expected["sha256"]:
            mismatches.append(rel)
    data["required_source_check"] = {"configured": bool(selected), "checked_files": list(selected), "mismatches": mismatches}
    if mismatches:
        save_record(project, data, "required_source_mismatch", files=mismatches)
        raise FlowError("Required remote code differs from the selected local version: " + ", ".join(mismatches) + ". Review/synchronize the selected code and recheck before submission; input-only mode does not upload code.")


def sync_inputs(project, data, remote):
    verify(project, data)
    data["state"] = "PREPARED"
    save_record(project, data, "remote_validation_started")
    checked(remote, ["test", "-d", data["remote_code"]])
    verify_required_source(project, data, remote)
    path = input_location(data)
    payload = (execution_path(project, data["execution_id"]) / "source" / data["input"]).read_bytes()
    if remote.exists(path):
        if remote.read(path) != payload:
            raise FlowError("Remote input conflict; refusing to overwrite.")
    else:
        remote.mkdirs(str(PurePosixPath(path).parent))
        remote.write(path, payload, mode=0o444)
    mapping = {"code": data["remote_code"], "input": path, "run": data["remote_run"], "tasks": str(project["resources"].get("tasks", 1))}
    args = [expand(value, mapping) for value in data["project_config"]["remote_check_command"]]
    status, out, err = remote.exec(args)
    directory = execution_path(project, data["execution_id"])
    (directory / "remote-check.stdout.log").write_text(out, encoding="utf-8")
    (directory / "remote-check.stderr.log").write_text(err, encoding="utf-8")
    if status or remote.read(path) != payload:
        raise FlowError("Remote input validation failed or modified input; no submission prepared.")
    data["check"] = {"argv": args, "exit_code": 0, "stage": "remote_passed"}
    data["remote_identity"] = remote_identity(remote, data["remote_code"])
    data["state"] = "SYNCED"
    save_record(project, data, "input_synced_and_checked", remote_identity=data["remote_identity"])
    return data


def batch_script(data):
    project = data["project_config"]
    mapping = {"code": data["remote_code"], "run": data["remote_run"], "input": input_location(data), "tasks": str(project["resources"].get("tasks", 1))}
    env = {"PYTHONDONTWRITEBYTECODE": "1", "CLUSTERFLOW_RUN_DIR": mapping["run"], "CLUSTERFLOW_INPUT": mapping["input"], "CLUSTERFLOW_RUN_ID": data["run_id"], "CLUSTERFLOW_EXECUTION_ID": data["execution_id"], **project["environment"]}
    lines = ["#!/bin/bash", "set -euo pipefail", "umask 077", "printf 'ClusterFlow job=%s host=%s\\n' \"${SLURM_JOB_ID:-unknown}\" \"$(hostname)\"", "date -u"]
    lines += ["export " + name + "=" + shlex.quote(expand(value, mapping)) for name, value in env.items()]
    lines += ["cd " + shlex.quote(mapping["code"]), "exec " + shlex.join([expand(value, mapping) for value in project["command"]])]
    return ("\n".join(lines) + "\n").encode()


def job_name(data):
    return recorded_job_name(data)


def identity_matches(details, data):
    name = re.search(r"(?:^|\s)JobName=(\S+)", details)
    if name is None or name.group(1) != job_name(data):
        return False
    if "job_comment" not in data:
        return True
    comment = re.search(r"(?:^|\s)Comment=(\S+)", details)
    return comment is not None and comment.group(1) == data["job_comment"]


def scheduler_stdout(data):
    return data["remote_run"] + "/logs/slurm-%j.out"


def job_status(remote, job):
    if not re.fullmatch(r"\d+", str(job)):
        raise FlowError("Invalid job ID.")
    code, output, _ = remote.exec(["squeue", "-h", "-j", str(job), "-o", "%i|%T|%R|%M|%l"])
    if code == 0 and output.strip():
        rows = [line.split("|") for line in output.splitlines() if line.strip()]
        return {"job_id": str(job), "source": "squeue", "rows": rows, "state": rows[0][1]}
    code, output, _ = remote.exec(["sacct", "-X", "-n", "-P", "-j", str(job), "--format=JobIDRaw,State,ExitCode,Elapsed,Timelimit"])
    if code:
        return {"job_id": str(job), "state": "UNKNOWN", "source": "accounting_unavailable", "rows": []}
    rows = [line.split("|") for line in output.splitlines() if line.strip() and line.split("|")[0] == str(job)]
    return {"job_id": str(job), "source": "sacct", "rows": rows, "state": rows[0][1] if rows else "UNKNOWN"}


def release(project, data, remote):
    job = data.get("job_id")
    if not job:
        raise FlowError("No confirmed job ID; reconcile first.")
    # Failure leaves a known held job; callers must not submit it again.
    details = checked(remote, ["scontrol", "show", "job", "-o", job])
    if not identity_matches(details, data):
        raise FlowError("Job identity does not match this execution; refusing to release.")
    if not re.search(r"JobState=PENDING\b", details) or "JobHeldUser" not in details:
        raise FlowError("Only this execution's user-held pending job can be released.")
    if data["project_config"]["resources"].get("time") in ("0", 0) and "TimeLimit=UNLIMITED" not in details:
        raise FlowError("Requested unlimited time was not effective. Job remains held for inspection.")
    data["scheduler_details"] = details.strip()
    checked(remote, ["scontrol", "release", job])
    data["state"] = "SUBMITTED"
    save_record(project, data, "released", job_id=job)
    return data


def submit(project, data, remote):
    if data.get("job_id") or data["state"] in ("SUBMITTING", "SUBMIT_UNKNOWN", "HELD", "SUBMITTED"):
        raise FlowError("This execution was already attempted. Inspect/reconcile/release it; never blindly resubmit.")
    if data["state"] != "SYNCED":
        raise FlowError("Synchronize the verified snapshot before submitting.")
    # Revalidate every remote source byte; READY alone does not prove immutability.
    manifest = verify(project, data)
    for rel, info in manifest["files"].items():
        target = input_location(data) if data.get("code_mode") == "remote" else data["remote_code"] + "/" + rel
        if digest(remote.read(target)) != info["sha256"]:
            raise FlowError("Remote source changed since sync; submission stopped.")
    if data.get("parent_execution"):
        parent = record(project, data["parent_execution"])
        if not parent.get("job_id") or job_status(remote, parent["job_id"])["state"].split()[0] not in ("COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY", "NODE_FAIL", "PREEMPTED"):
            raise FlowError("Parent must be a confirmed terminal job before continuation.")
    if data.get("code_mode") == "remote":
        verify_required_source(project, data, remote)
        observed = remote_identity(remote, data["remote_code"])
        if observed != data.get("remote_identity"):
            raise FlowError("Remote Git evidence changed since validation; sync/check again before submission.")
        data["source_guarantee"] = "Existing mutable remote code; Git evidence only, not a frozen source snapshot."
    config = data["project_config"]["resources"]
    data["resource_check"] = inspect_resources(remote, config)
    remote.mkdirs(data["remote_run"] + "/logs")
    script_path = data["remote_run"] + "/submit.sh"
    script = batch_script(data)
    if not remote.exists(script_path):
        remote.write(script_path, script, mode=0o500)
    elif remote.read(script_path) != script:
        raise FlowError("Remote launch script conflicts with this execution.")
    arguments = ["sbatch", "--hold", "--parsable", "--job-name=" + job_name(data),
                 "--comment=" + execution_comment(data["execution_id"]),
                 "--chdir=" + data["remote_code"], "--output=" + scheduler_stdout(data),
                 "--error=" + data["remote_run"] + "/logs/slurm-%j.err"]
    options = {"partition": "partition", "account": "account", "tasks": "ntasks", "nodes": "nodes", "cpus_per_task": "cpus-per-task", "memory_mb": "mem", "nodelist": "nodelist", "time": "time"}
    for key, option in options.items():
        if key in config:
            value = str(config[key]) + ("M" if key == "memory_mb" else "")
            arguments.append("--" + option + "=" + value)
    if config.get("gpus_per_node"):
        gpu = "gpu:" + ((config["gpu_type"] + ":") if config.get("gpu_type") else "") + str(config["gpus_per_node"])
        arguments.append("--gres=" + gpu)
    arguments.append(script_path)
    data["state"] = "SUBMITTING"
    save_record(project, data, "submission_started")
    try:
        code, output, _ = remote.exec(arguments)
        if code:
            data["state"] = "SUBMIT_REJECTED"
            save_record(project, data, "submission_rejected", exit_code=code)
            raise FlowError("sbatch rejected the request. Inspect the configuration and prepare a new execution.")
        job = output.strip().split(";")[0]
        if not re.fullmatch(r"\d+", job):
            raise FlowError("No unambiguous job ID was returned.")
        data["job_id"] = job
        data["state"] = "HELD"
        save_record(project, data, "job_accepted", job_id=job)
    except Exception:
        if data["state"] != "SUBMIT_REJECTED" and not data.get("job_id"):
            data["state"] = "SUBMIT_UNKNOWN"
            save_record(project, data, "submission_response_unknown")
        raise
    return release(project, data, remote)


def reconcile(project, data, remote):
    if data.get("job_id"):
        return {"record": data, "status": job_status(remote, data["job_id"])}
    if data["state"] not in ("SUBMITTING", "SUBMIT_UNKNOWN"):
        raise FlowError("This execution has no ambiguous submission to reconcile.")
    name = job_name(data)
    comment = data.get("job_comment")
    queue_format = "%i|%j|%k" if comment is not None else "%i|%j"
    history_format = "JobIDRaw,JobName%100,StdOut%4096" if comment is not None else "JobIDRaw,JobName%100"
    queued = checked(remote, ["squeue", "-h", "--name", name, "-o", queue_format])
    code, history, _ = remote.exec(["sacct", "-X", "-n", "-P", "--starttime", data["created"][:10],
                                    "--name", name, "--format=" + history_format])
    matches = set()
    for source, output in (("queue", queued), ("accounting", history if code == 0 else "")):
        for line in output.splitlines():
            parts = line.strip().split("|", 2)
            if len(parts) < 2 or parts[1] != name or not re.fullmatch(r"\d+", parts[0]):
                continue
            job = parts[0]
            if comment is None:
                matches.add(job)
            elif len(parts) == 3:
                stdout = scheduler_stdout(data)
                valid = (comment,) if source == "queue" else (stdout, stdout.replace("%j", job))
                if parts[2] in valid:
                    matches.add(job)
    if len(matches) != 1:
        raise FlowError("Submission remains ambiguous (zero or multiple matches). Do not resubmit; inspect the scheduler with the administrator.")
    data["job_id"] = matches.pop()
    data["state"] = "HELD_OR_OBSERVED"
    save_record(project, data, "reconciled", job_id=data["job_id"])
    return {"record": data, "status": job_status(remote, data["job_id"])}


def cancel(project, data, remote):
    if not data.get("job_id"):
        raise FlowError("No confirmed job ID to cancel.")
    details = checked(remote, ["scontrol", "show", "job", "-o", data["job_id"]])
    if not identity_matches(details, data):
        raise FlowError("Job identity changed; cancellation refused.")
    checked(remote, ["scancel", data["job_id"]])
    save_record(project, data, "cancellation_requested", job_id=data["job_id"])
    return {"requested": True, "job_id": data["job_id"], "note": "Cancellation requested, not yet confirmed."}


def result_directory(project, data):
    results = Path(project["local_results"])
    if "job_comment" not in data:
        return results / data["run_id"] / data["execution_id"]
    job = data.get("job_id")
    if job is None:
        return execution_path(project, data["execution_id"]) / "downloads"
    if not re.fullmatch(r"\d+", job):
        raise FlowError("Invalid recorded Slurm job ID.")
    case = data["created"][:10].replace("-", "") + "_" + job_name(data).rstrip(".")
    return results / case / job


def download(project, data, remote, groups=None, max_bytes=64 * 1024 * 1024, remote_dir=None):
    base = remote_dir or data["remote_run"]
    requested = groups or ["inputs", "input", "data", "logs", "log"]
    directory = result_directory(project, data)
    transfers = []
    used = 0

    def collect(path, rel):
        nonlocal used
        for item in remote.list(path):
            name = item.filename
            if name in (".", "..") or "/" in name or "\\" in name or any(c in name for c in "\n\r\x00:"):
                raise FlowError("Unsafe remote filename in result listing.")
            child, relative = path + "/" + name, rel + "/" + name
            if stat.S_ISLNK(item.st_mode):
                raise FlowError("Result symlinks are not followed.")
            if stat.S_ISDIR(item.st_mode):
                collect(child, relative)
            elif stat.S_ISREG(item.st_mode):
                used += item.st_size
                if used > max_bytes:
                    raise FlowError("Download limit exceeded; request explicit groups and a larger --max-mb if needed.")
                payload = remote.read(child, max_bytes)
                if len(payload) != item.st_size:
                    raise FlowError("Remote result changed during transfer; retry after the writer settles.")
                destination = directory / relative
                if any(parent.is_symlink() for parent in (destination, *destination.parents)):
                    raise FlowError("Local download path contains a symlink.")
                destination.parent.mkdir(parents=True, exist_ok=True)
                temporary = destination.with_name(destination.name + ".part-" + uuid.uuid4().hex)
                with temporary.open("xb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, destination)
                transfers.append({"path": relative, "bytes": len(payload), "sha256": digest(payload)})

    for group in requested:
        group = relative_path(group)
        if remote.exists(base + "/" + group):
            collect(base + "/" + group, group)
    save_record(project, data, "downloaded", remote_directory=base, files=transfers)
    return {"directory": str(directory), "files": transfers, "bytes": used}


def progress(project, data):
    directory = result_directory(project, data)
    if "job_comment" in data and not directory.exists():
        directory = execution_path(project, data["execution_id"]) / "downloads"
    result = []
    for path in sorted(directory.rglob("*.csv")) if directory.exists() else []:
        if path.stat().st_size > 64 * 1024 * 1024:
            continue
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            last = None
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    continue
                try:
                    if "Step" in row:
                        float(row["Step"])
                except (ValueError, TypeError):
                    continue
                last = row
            if last:
                result.append({"path": str(path.relative_to(directory)), "latest_complete_row": last})
    return result
