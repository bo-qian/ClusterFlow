"""Scheduler labels must stay readable, immutable and safe for old executions."""

import json
from pathlib import Path
import unittest

import test_workflow as fixtures
from clusterflow import jobs
from clusterflow.cli import make_parser
from clusterflow.naming import readable_label
from clusterflow.snapshot import prepare, verify
from clusterflow.storage import FlowError, digest, execution_path, record, write_json


class NamingTests(unittest.TestCase):
    def setUp(self):
        fixtures.WorkflowTests.setUp(self)

    def test_explicit_label_is_frozen_and_previewed(self):
        data = prepare(self.project, "input.json", label="MODEL_G1_240x160_dt0p01")
        self.assertEqual(data["label"], "MODEL_G1_240x160_dt0p01")
        self.assertEqual(data["job_name"], data["label"])
        self.assertEqual(data["job_comment"], "clusterflow:" + data["execution_id"])
        self.assertEqual(jobs.preview(self.project, data)["job_name"], data["job_name"])
        self.assertNotEqual(data["run_id"], data["label"])
        self.assertEqual(make_parser().parse_args(["prepare", "demo", "--input", "input.json", "--label", data["label"]]).label, data["label"])

    def test_default_label_uses_project_and_input(self):
        data = prepare(self.project, "input.json")
        self.assertEqual(data["label"], "demo_input")

    def test_same_labels_have_distinct_execution_comments(self):
        first = prepare(self.project, "input.json", label="same_case")
        second = prepare(self.project, "input.json", label="same_case")
        self.assertEqual(jobs.job_name(first), jobs.job_name(second))
        self.assertNotEqual(first["job_comment"], second["job_comment"])

    def test_invalid_labels_fail_before_preparation(self):
        for label in ("", "a b", "a\n--other", "a/b", "../case", "-case", "算例", "x" * 65):
            with self.subTest(label=label), self.assertRaises(FlowError):
                prepare(self.project, "input.json", label=label)
        self.assertFalse((Path(self.project["record_root"]) / "executions").exists())

    def test_default_label_has_bounded_portable_name(self):
        label = readable_label(self.project, "inputs/比较 " + "a" * 100 + ".toml")
        self.assertLessEqual(len(label), 64)
        self.assertRegex(label, r"^[A-Za-z0-9][A-Za-z0-9_.-]+$")

    def test_labels_do_not_rewrite_application_input(self):
        source = Path(self.project["local_source"], "input.json")
        source.write_text('{"run_id": "application-owned", "steps": 3}')
        before = source.read_bytes()
        data = prepare(self.project, "input.json", label="readable_name")
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual((execution_path(self.project, data["execution_id"]) / "source/input.json").read_bytes(), before)

    def test_naming_metadata_cannot_be_retagged_after_checks(self):
        for key in ("label", "job_name", "job_comment"):
            data = prepare(self.project, "input.json")
            data[key] = "different"
            with self.subTest(key=key), self.assertRaises(FlowError):
                verify(self.project, data)

    def test_explicit_name_used_in_lost_response_reconciliation(self):
        data = prepare(self.project, "input.json", label="MODEL_time_dt0p1")
        jobs.sync(self.project, data, self.remote)
        self.remote.lose_response = True
        with self.assertRaises(FlowError):
            jobs.submit(self.project, data, self.remote)
        data = record(self.project, data["execution_id"])
        self.remote.other_queued = f"2222|{data['job_name']}|clusterflow:another-execution\n"
        self.remote.other_history = f"2222|{data['job_name']}|/other/job/logs/slurm-%j.out\n"
        jobs.reconcile(self.project, data, self.remote)
        jobs.release(self.project, data, self.remote)
        self.assertEqual(self.remote.name, data["job_name"])
        self.assertEqual(self.remote.submissions, 1)

    def test_accounting_can_reconcile_without_stored_job_comments(self):
        data = prepare(self.project, "input.json", label="MODEL_time_dt0p1")
        jobs.sync(self.project, data, self.remote)
        self.remote.lose_response = True
        with self.assertRaises(FlowError):
            jobs.submit(self.project, data, self.remote)
        data = record(self.project, data["execution_id"])
        self.remote.history_only = True
        self.remote.other_history = f"2222|{data['job_name']}|/other/job/logs/slurm-%j.out\n"
        jobs.reconcile(self.project, data, self.remote)
        self.assertEqual(data["job_id"], "1234")

    def test_same_name_without_execution_evidence_remains_unknown(self):
        data = prepare(self.project, "input.json", label="MODEL_case")
        jobs.sync(self.project, data, self.remote)
        data["state"] = "SUBMIT_UNKNOWN"
        self.remote.other_queued = f"2222|{data['job_name']}|\n"
        self.remote.other_history = f"2222|{data['job_name']}|/different/slurm-%j.out\n"
        with self.assertRaises(FlowError):
            jobs.reconcile(self.project, data, self.remote)
        self.assertNotIn("job_id", data)

    def test_same_name_with_wrong_comment_cannot_cancel_or_release(self):
        data = prepare(self.project, "input.json", label="MODEL_case")
        jobs.sync(self.project, data, self.remote)
        jobs.submit(self.project, data, self.remote)
        self.remote.comment = "clusterflow:another-execution"
        self.remote.state, self.remote.held = "PENDING", True
        with self.assertRaises(FlowError):
            jobs.cancel(self.project, data, self.remote)
        with self.assertRaises(FlowError):
            jobs.release(self.project, data, self.remote)
        self.assertFalse(any(args[0] == "scancel" for args in self.remote.calls))
        self.assertTrue(self.remote.held)

    def test_prefix_collision_cannot_authorize_cancel_or_release(self):
        data = prepare(self.project, "input.json", label="MODEL_case")
        jobs.sync(self.project, data, self.remote)
        jobs.submit(self.project, data, self.remote)
        self.remote.name += "_other"
        with self.assertRaises(FlowError):
            jobs.cancel(self.project, data, self.remote)
        self.remote.state, self.remote.held = "PENDING", True
        with self.assertRaises(FlowError):
            jobs.release(self.project, data, self.remote)
        self.assertFalse(any(args[0] == "scancel" for args in self.remote.calls))

    def test_legacy_record_keeps_historical_cf_name(self):
        data = prepare(self.project, "input.json")
        path = execution_path(self.project, data["execution_id"]) / "manifest.json"
        manifest = json.loads(path.read_text())
        for key in ("label", "job_name", "job_comment"):
            del data[key]
            del manifest[key]
        data["manifest_sha256"] = digest(json.dumps(manifest, sort_keys=True).encode())
        write_json(path, manifest)
        jobs.sync(self.project, data, self.remote)
        jobs.submit(self.project, data, self.remote)
        self.assertEqual(self.remote.name, "cf_" + data["execution_id"])
        self.assertEqual(jobs.job_status(self.remote, data["job_id"])["state"], "RUNNING")
        jobs.cancel(self.project, data, self.remote)
        self.assertEqual(self.remote.state, "CANCELLED")

    def test_previous_short_suffix_record_keeps_name_and_result_path(self):
        data = prepare(self.project, "input.json")
        path = execution_path(self.project, data["execution_id"]) / "manifest.json"
        manifest = json.loads(path.read_text())
        del data["job_comment"], manifest["job_comment"]
        data["job_name"] = manifest["job_name"] = data["label"] + "_" + data["execution_id"].rsplit("_", 1)[1]
        data["manifest_sha256"] = digest(json.dumps(manifest, sort_keys=True).encode())
        write_json(path, manifest)
        jobs.sync(self.project, data, self.remote)
        jobs.submit(self.project, data, self.remote)
        self.assertEqual(self.remote.name, data["job_name"])
        self.remote.comment = ""
        jobs.cancel(self.project, data, self.remote)
        expected = Path(self.project["local_results"], data["run_id"], data["execution_id"])
        self.assertEqual(jobs.result_directory(self.project, data), expected)

    def test_invalid_recorded_name_never_falls_back_to_other_identity(self):
        with self.assertRaises(FlowError):
            jobs.job_name({"execution_id": "old", "job_name": "bad name"})
